# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Bake Worker.

Laeuft in einem HINTERGRUND-Blender auf einer Kopie der Szene:
    blender -b copy.blend --python bake_worker.py -- config.json

Pipeline:
  1. Renderbare Objekte einsammeln, schwere Meshes reduzieren (Poly-Budget)
  2. In Toepfe teilen:  lm (Lightmap) | vcl/vcc (Licht pro Vertex) | metal (reines PBR-Metall) | glass
     Dichte, kleinteilige Meshes (Besteck, Stoffe, Deko) bekommen ihr Licht PRO VERTEX: sie
     wuerden sonst tausende Mini-UV-Inseln erzeugen, deren Raender den Atlas auffressen.
  3. lm-Objekte zu n Atlas-Gruppen joinen, eigene Lightmap-UV (Smart UV Project)
  4. Cycles-Bake pro Gruppe: Albedo (nur fuer prozedurale Materialien), Roughness, Licht
  5. GLB schreiben: PBR-Materialien + Lightmap (extras.lm) bzw. Vertex-Licht (extras.vl + COLOR_0)

Das Licht wird NUR als diffuse Bestrahlung gebacken (Diffuse Direct+Indirect ohne
Farbe). Glanz/Spiegelung bleibt Echtzeit im Viewer -> Metalle bleiben Metalle.
"""
import bpy, bmesh, sys, os, json, time, math, struct, gzip
import numpy as np

WORKER_VERSION = '0.5'
T0 = time.time()


def emit(step, msg, pct=None):
    print('DH_PROGRESS ' + json.dumps({'step': step, 'msg': msg, 'pct': pct, 't': round(time.time() - T0, 1)}), flush=True)


def load_cfg():
    cfg = {
        'out': '', 'work_dir': '',
        'lm_res': 1024,          # Lightmap-Aufloesung pro Atlas
        'n_atlas': 1,            # Anzahl Atlanten
        'albedo_scale': 1,       # Albedo-Atlas = lm_res * albedo_scale
        'samples': 16,           # Cycles-Samples fuer den Licht-Bake
        'denoise': True,
        'device': 'CPU',         # 'CPU' | 'GPU'
        'poly_budget': 400000,   # Dreiecke gesamt (0 = unbegrenzt)
        'margin': 2,             # Bake-Margin in Pixeln
        'jpeg_quality': 92,
        'max_tex': 2048,         # Bildtexturen maximal
        'scene_mode': 'INTERIOR',  # INTERIOR: Raeume erkennen (Aufloesung + feste Probes) | EXTERIOR | BOTH: gleichmaessig, mitlaufende Probe
        'max_mirrors': 3,        # Planar-Spiegel (Material heisst Spiegel/Mirror), jede kostet ein zusaetzliches Rendern
        'interior_focus': True,  # Raeume erkennen: Aufloesung dorthin, wo man hinschauen kann; Aussen/Ungesehenes minimal
        'seeds': [],             # zusaetzliche Standpunkte [x, y, z] (Blender-Koordinaten), z. B. die Startansicht
        'vertex_density': 1000,  # ab so vielen Dreiecken pro m2 -> Licht pro Vertex statt Lightmap (0 = aus)
        'gzip': True,
    }
    if '--' in sys.argv:
        p = sys.argv[sys.argv.index('--') + 1]
        cfg.update(json.load(open(p, 'r', encoding='utf-8')))
    return cfg


# --------------------------------------------------------------------------- Szene

def renderable_objects(view_layer):
    """Alles was F12 rendern wuerde (Kamera-Icon), unabhaengig vom Augen-Icon."""
    out, seen = [], set()

    def walk(lc):
        if lc.exclude or lc.collection.hide_render:
            return
        for o in lc.collection.objects:
            if o.name in seen or o.hide_render:
                continue
            seen.add(o.name); out.append(o)
        for c in lc.children:
            walk(c)
    walk(view_layer.layer_collection)
    return out


def deselect_all():
    for o in bpy.context.view_layer.objects:
        try: o.select_set(False)
        except Exception: pass


def activate(ob):
    deselect_all()
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob


def tri_count(me):
    return max(0, len(me.loops) - 2 * len(me.polygons))


def world_area(o):
    me = o.data; n = len(me.polygons)
    if n == 0: return 0.0
    a = np.empty(n, dtype=np.float32); me.polygons.foreach_get('area', a)
    s = o.matrix_world.to_scale()
    return float(a.sum()) * abs(s.x * s.y * s.z) ** (2.0 / 3.0)


def decimate(o, ratio):
    me = o.data
    bm = bmesh.new(); bm.from_mesh(me)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5)      # unverschweisste Rhino-Meshes erst verschweissen
    bm.to_mesh(me); bm.free()
    m = o.modifiers.new('dh_dec', 'DECIMATE')
    m.decimate_type = 'COLLAPSE'; m.ratio = max(0.001, min(1.0, ratio)); m.use_collapse_triangulate = True
    dg = bpy.context.evaluated_depsgraph_get(); dg.update()
    new = bpy.data.meshes.new_from_object(o.evaluated_get(dg))
    o.modifiers.remove(m)
    old = o.data; o.data = new
    try: bpy.data.meshes.remove(old)
    except Exception: pass
    n = len(new.polygons)
    if n:
        new.polygons.foreach_set('use_smooth', np.ones(n, dtype=bool))
        try: new.set_sharp_from_angle(angle=math.radians(35))
        except Exception: pass


def apply_poly_budget(objs, budget, min_faces=300):
    tris = np.array([tri_count(o.data) for o in objs], dtype=np.float64)
    area = np.array([max(1e-6, world_area(o)) for o in objs], dtype=np.float64)
    total = float(tris.sum())
    if not budget or total <= budget:
        return int(total), int(total), 0

    def capped(D):
        return np.minimum(tris, np.maximum(min_faces, D * area))
    lo, hi = 1.0, 1e9
    for _ in range(60):                       # Dichte-Deckel D (Dreiecke pro m2) suchen
        mid = math.sqrt(lo * hi)
        if capped(mid).sum() > budget: hi = mid
        else: lo = mid
    cap = capped(lo); n = 0
    for o, t, c in zip(objs, tris, cap):
        if t > 0 and c / t < 0.9:
            try: decimate(o, c / t); n += 1
            except Exception as e: emit('warn', 'decimate %s: %s' % (o.name, e))
    after = sum(tri_count(o.data) for o in objs)
    return int(total), int(after), n


# ----------------------------------------------------------------------- Materialien

def pin(node, *names):
    for n in names:
        s = node.inputs.get(n)
        if s is not None: return s
    return None


def val(sock, default):
    if sock is None or sock.is_linked: return default
    v = sock.default_value
    try: return [float(x) for x in v]
    except TypeError: return float(v)


def principled_of(mat):
    nt = getattr(mat, 'node_tree', None)
    if not nt: return None, None
    out = next((n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output), None)
    if out is None: out = next((n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL'), None)
    if out is None or not out.inputs['Surface'].is_linked: return None, None
    sh = out.inputs['Surface'].links[0].from_node
    return (sh if sh.type == 'BSDF_PRINCIPLED' else None), sh


MAT_CACHE = {}


def mat_info(mat):
    """-> dict(cls, bucket, base, metallic, rough, rough_linked, emis, alpha, image)
    cls:  'glass' | 'flat' | 'image' | 'atlas'      bucket: 'lm' | 'metal' | 'glass'"""
    key = mat.name
    if key in MAT_CACHE: return MAT_CACHE[key]
    info = {'cls': 'flat', 'base': [0.8, 0.8, 0.8], 'metallic': 0.0, 'rough': 0.5, 'rough_linked': False,
            'emis': None, 'alpha': 1.0, 'image': None, 'name': mat.name}
    pr, sh = principled_of(mat)
    if pr is None:
        if sh is not None and sh.type == 'BSDF_GLASS':
            info['cls'] = 'glass'
        elif sh is not None:
            info['cls'] = 'atlas'                       # Node-Gruppe / anderer Shader -> Albedo backen
        else:
            c = getattr(mat, 'diffuse_color', (0.8, 0.8, 0.8, 1))
            info['base'] = [c[0], c[1], c[2]]
    else:
        bc = pin(pr, 'Base Color'); me = pin(pr, 'Metallic'); ro = pin(pr, 'Roughness')
        al = pin(pr, 'Alpha'); tr = pin(pr, 'Transmission Weight', 'Transmission')
        es = pin(pr, 'Emission Strength'); ec = pin(pr, 'Emission Color', 'Emission')
        info['metallic'] = val(me, 0.0)
        info['rough_linked'] = bool(ro is not None and ro.is_linked)
        info['rough'] = val(ro, 0.5)
        info['alpha'] = val(al, 1.0)
        nm = mat.name.lower()
        if val(tr, 0.0) > 0.5 or (info['alpha'] < 0.9 and ('glas' in nm or 'window' in nm or 'fenster' in nm)):
            info['cls'] = 'glass'
        elif bc is not None and bc.is_linked:
            src = bc.links[0].from_node
            plain = False
            if src.type == 'TEX_IMAGE' and src.image is not None and src.image.size[0] > 0:
                v = src.inputs['Vector']
                if not v.is_linked: plain = True
                else:
                    l = v.links[0]
                    plain = (l.from_node.type == 'UVMAP') or (l.from_node.type == 'TEX_COORD' and l.from_socket.name == 'UV')
            if plain: info['cls'] = 'image'; info['image'] = src.image; info['base'] = [1, 1, 1]
            else: info['cls'] = 'atlas'
        else:
            b = val(bc, [0.8, 0.8, 0.8, 1]); info['base'] = [b[0], b[1], b[2]]
        # (fast) schwarze Diffusfarbe: die Flaeche zeigt kein diffuses Licht, nur Spiegelung
        try:
            if bc is not None and bc.is_linked and bc.links[0].from_node.type == 'RGB':
                c = bc.links[0].from_node.outputs[0].default_value; info['dark'] = max(c[0], c[1], c[2]) < 0.02
            elif bc is not None and not bc.is_linked:
                info['dark'] = max(info['base']) < 0.02
        except Exception: pass
        st = val(es, 0.0)
        if st > 0 and ec is not None and not ec.is_linked:
            c = val(ec, [1, 1, 1, 1])
            if max(c[0], c[1], c[2]) > 0: info['emis'] = ([c[0], c[1], c[2]], st)
    if info['cls'] == 'glass': info['bucket'] = 'glass'
    elif (info['cls'] == 'flat' and info['metallic'] >= 0.9 and not info['rough_linked']
          and info['emis'] is None and info['alpha'] >= 0.99): info['bucket'] = 'metal'
    else: info['bucket'] = 'lm'
    MAT_CACHE[key] = info
    return info


PROC_TEX = ('TEX_NOISE', 'TEX_VORONOI', 'TEX_WAVE', 'TEX_MAGIC', 'TEX_GRADIENT', 'TEX_CHECKER', 'TEX_BRICK',
            'TEX_MUSGRAVE', 'TEX_GABOR')


def freeze_texcoords(objs):
    """Object- und Generated-Koordinaten haengen an Ursprung/Bounding-Box des Objekts und wuerden
    sich beim Joinen aendern (prozedurale Texturen verrutschen/verzerren). Darum VOR dem Join pro
    Vertex als Attribut speichern (dh_obj / dh_gen) und die Materialien darauf umverdrahten."""
    for o in objs:
        me = o.data; nv = len(me.vertices)
        if nv == 0: continue
        co = np.empty(nv * 3, dtype=np.float32); me.vertices.foreach_get('co', co)
        a = me.attributes.get('dh_obj') or me.attributes.new('dh_obj', 'FLOAT_VECTOR', 'POINT')
        a.data.foreach_set('vector', co)
        loc = np.array(me.texspace_location, dtype=np.float32); size = np.maximum(np.array(me.texspace_size, dtype=np.float32), 1e-9)
        gen = (co.reshape(-1, 3) - (loc - size)) / (2.0 * size)
        b = me.attributes.get('dh_gen') or me.attributes.new('dh_gen', 'FLOAT_VECTOR', 'POINT')
        b.data.foreach_set('vector', np.ascontiguousarray(gen, dtype=np.float32).ravel())
    seen = set(); n_re = 0

    def attr_node(tree, name):
        an = tree.nodes.new('ShaderNodeAttribute'); an.attribute_type = 'GEOMETRY'; an.attribute_name = name
        return an.outputs['Vector']

    def walk(tree):
        nonlocal n_re
        for n in list(tree.nodes):
            if n.type == 'GROUP' and n.node_tree is not None:
                if n.node_tree.name not in seen:
                    seen.add(n.node_tree.name); walk(n.node_tree)
            elif n.type == 'TEX_COORD' and n.object is None:
                for out_name, attr in (('Object', 'dh_obj'), ('Generated', 'dh_gen')):
                    o = n.outputs.get(out_name)
                    if o is None or not o.is_linked: continue
                    src = attr_node(tree, attr)
                    for l in list(o.links):
                        to = l.to_socket; tree.links.remove(l); tree.links.new(src, to); n_re += 1
            elif n.type in PROC_TEX:
                v = n.inputs.get('Vector')
                if v is not None and not v.is_linked:              # unverbunden = implizit Generated
                    tree.links.new(attr_node(tree, 'dh_gen'), v); n_re += 1
    for m in {m for o in objs for m in o.data.materials if m is not None and m.node_tree}:
        walk(m.node_tree)
    return n_re


def ensure_materials(o, default):
    me = o.data
    for sl in o.material_slots:                     # Objekt-verlinkte Slots -> an die Daten haengen
        if sl.link == 'OBJECT':
            m = sl.material; sl.link = 'DATA'; sl.material = m
    if len(me.materials) == 0: me.materials.append(default)
    for i, m in enumerate(me.materials):
        if m is None: me.materials[i] = default


def normalize_uv(me):
    uvl = me.uv_layers
    keep = None
    if len(uvl): keep = next((l for l in uvl if l.active_render), uvl[0]).name
    for n in [l.name for l in uvl if l.name != keep]:
        uvl.remove(uvl[n])
    if len(uvl) == 0: uvl.new(name='UV0')
    else: uvl[0].name = 'UV0'


def used_infos(o):
    me = o.data; n = len(me.polygons)
    if n == 0: return []
    mi = np.empty(n, dtype=np.int32); me.polygons.foreach_get('material_index', mi)
    nm = len(me.materials)
    return [mat_info(me.materials[min(int(i), nm - 1)]) for i in np.unique(mi)]


def used_buckets(o):
    return {x['bucket'] for x in used_infos(o)}


def final_bucket(o, vertex_density):
    """Material-Topf + Entscheidung Lightmap vs. Vertex-Licht (nach Mesh-Dichte)."""
    infos = used_infos(o)
    b = infos[0]['bucket'] if infos else 'lm'
    if b != 'lm' or not vertex_density: return b
    if tri_count(o.data) / max(1e-6, world_area(o)) < vertex_density: return 'lm'
    if any(x['cls'] == 'atlas' and x['metallic'] >= 0.9 for x in infos): return 'lm'   # prozedurales Metall braucht den Albedo-Atlas
    return 'vcc' if any(x['cls'] == 'atlas' for x in infos) else 'vcl'


def split_by_material(o):
    activate(o)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.separate(type='MATERIAL')
    bpy.ops.object.mode_set(mode='OBJECT')
    return [x for x in bpy.context.view_layer.objects if x.select_get()] or [o]


def join(objs, name, coll):
    me = bpy.data.meshes.new(name); base = bpy.data.objects.new(name, me); coll.objects.link(base)
    bpy.context.view_layer.update()
    deselect_all()
    for o in objs: o.select_set(True)
    base.select_set(True); bpy.context.view_layer.objects.active = base
    bpy.ops.object.join()
    activate(base)
    try: bpy.ops.object.material_slot_remove_unused()
    except Exception: pass
    return base


# ---------------------------------------------------------------------------- Baking

# ------------------------------------------------------------------ Raum-Erkennung
# Idee (wie "Importance Volume" in Unreal / "Scale in Lightmap" in Unity, nur automatisch):
#   1. Von den Kameras aus den begehbaren Raum auf Augenhoehe fluten (Waende/Glas stoppen).
#   2. Von jedem Standpunkt Strahlen in alle Richtungen (durch Glas hindurch): fuer jede Flaeche
#      die kleinste Entfernung merken, aus der man sie sehen kann.
#   3. Texeldichte ~ 1/Entfernung. Nie Gesehenes (Untergeschoss, Aussenseiten) bekommt fast nichts.
IMP_D_REF = 1.5      # bis zu dieser Entfernung volle Aufloesung
IMP_S_FAR = 0.2      # gesehene Flaechen nie kleiner als 20 % (linear)
IMP_S_MIN = 0.03     # nie gesehene Flaechen: 3 % linear = ~1/1000 der Flaeche
IMP_GLASS = 4.0      # Flaechen hinter Glas zaehlen, als waeren sie 4x so weit weg
IMP_DARK = 0.4       # Flaechen mit schwarzer Diffusfarbe: 40 % der Aufloesung


def subdivide_large_faces(objs, cell=2.0, min_area=6.0):
    """Sehr grosse Flaechen (Bodenplatten, Grundriss-Ebenen, lange Waende) in ~2-m-Stuecke schneiden.
    Die Sichtbarkeit wird pro Flaeche gemessen: ohne Teilung bekaeme eine 240-m2-Ebene volle Aufloesung,
    sobald ein einziger Quadratmeter davon sichtbar ist."""
    from mathutils import Vector
    n_obj = 0
    for o in objs:
        me = o.data; n = len(me.polygons)
        if n == 0: continue
        area = np.empty(n, dtype=np.float64); me.polygons.foreach_get('area', area)
        sv = o.matrix_world.to_scale(); k = abs(sv.x * sv.y * sv.z) ** (2.0 / 3.0)
        if float(area.max()) * k < min_area: continue
        M = o.matrix_world; Mi = M.inverted(); Mt = M.to_3x3().transposed()
        bb = [M @ Vector(c) for c in o.bound_box]
        bm = bmesh.new(); bm.from_mesh(me)
        for ax in range(3):
            lo = min(v[ax] for v in bb); hi = max(v[ax] for v in bb)
            x = math.floor(lo / cell) * cell + cell
            while x < hi - 1e-4:
                co_w = Vector((0.0, 0.0, 0.0)); co_w[ax] = x
                no_w = Vector((0.0, 0.0, 0.0)); no_w[ax] = 1.0
                no_l = (Mt @ no_w)
                if no_l.length > 1e-12:
                    bmesh.ops.bisect_plane(bm, geom=bm.verts[:] + bm.edges[:] + bm.faces[:], dist=1e-5,
                                           plane_co=Mi @ co_w, plane_no=no_l.normalized())
                x += cell
        bm.to_mesh(me); bm.free(); me.update(); n_obj += 1
    return n_obj


IMP_S_OUT = 0.06     # gesehen, aber ausserhalb der Raeume (draussen / Nebenraum durch die Tuer): 6 % linear
FOCUS_CTX = {}       # BVH + Raeume der Raum-Erkennung (fuer Probes und Spiegel)


def interior_importance(buckets, seeds, markers, stats):
    """Raeume finden und pro Flaeche bestimmen, wie viel Lightmap-Aufloesung sie braucht.

    Raum = begehbare Flaeche (Augenhoehe: Boden darunter, Decke darueber, Waende/Glas stoppen), die
    zusaetzlich in ~2,3 m Hoehe zusammenhaengt. Dort stoppen Tuerstuerze - ein Raum endet also an der
    Tuer, auch wenn man hindurchgehen kann; Moebel trennen dagegen nicht.
    Mit Markern zaehlen NUR die Raeume, in denen ein Marker steht. Alles ausserhalb der Raeume
    (draussen, Nebenraeume) wird hart heruntergestuft, auch wenn man es durch Tuer/Fenster sieht."""
    from collections import deque
    from mathutils.bvhtree import BVHTree
    t0 = time.time()
    order = [(b, o) for b in ('lm', 'vcl', 'vcc', 'metal', 'glass') for o in buckets[b]]
    verts = []; polys = []; spans = []; glass_spans = []
    lo = np.array([1e18] * 3); hi = np.array([-1e18] * 3)
    for b, o in order:
        me = o.data; nv = len(me.vertices); npoly = len(me.polygons)
        start = len(polys)
        if nv and npoly:
            co = np.empty(nv * 3, dtype=np.float64); me.vertices.foreach_get('co', co)
            M = np.array(o.matrix_world, dtype=np.float64)
            co = co.reshape(-1, 3) @ M[:3, :3].T + M[:3, 3]
            lo = np.minimum(lo, co.min(axis=0)); hi = np.maximum(hi, co.max(axis=0))
            off = len(verts); verts.extend(co.tolist())
            polys.extend([tuple(v + off for v in pl.vertices) for pl in me.polygons])
            if b == 'glass': glass_spans.append((start, npoly))
        spans.append((start, npoly if (nv and npoly) else 0))
    if not polys or not seeds: return None
    bvh = BVHTree.FromPolygons(verts, polys, all_triangles=False, epsilon=0.0)
    ray = bvh.ray_cast
    glass = [False] * len(polys)
    for st, n in glass_spans: glass[st:st + n] = [True] * n
    N4 = ((1, 0), (-1, 0), (0, 1), (0, -1))

    # 1. begehbare Flaeche fluten (Raster 40 cm, eine Schicht pro Geschoss)
    g = 0.4; cells = {}; queue = deque()

    def key_of(pt): return (int(round(pt[0] / g)), int(round(pt[1] / g)), int(round(pt[2] / 2.0)))
    for sd in seeds:
        k = key_of(sd)
        if k not in cells: cells[k] = (k[0] * g, k[1] * g, float(sd[2])); queue.append(k)
    xlo, ylo, xhi, yhi = lo[0] - 1.0, lo[1] - 1.0, hi[0] + 1.0, hi[1] + 1.0
    head = {}                                            # freie Hoehe ueber der Augenhoehe
    while queue and len(cells) < 8000:
        k = queue.popleft(); x, y, z = cells[k]
        for dx, dy in N4:
            nk = (k[0] + dx, k[1] + dy, k[2])
            if nk in cells: continue
            nx, ny = nk[0] * g, nk[1] * g
            if not (xlo <= nx <= xhi and ylo <= ny <= yhi): continue
            if ray((x, y, z), (dx, dy, 0.0), g)[2] is not None: continue          # Wand, Glas oder Moebel im Weg
            if ray((nx, ny, z), (0.0, 0.0, -1.0), 3.0)[2] is None: continue        # kein Boden darunter -> draussen
            up = ray((nx, ny, z), (0.0, 0.0, 1.0), 15.0)
            if up[2] is None: continue                                              # keine Decke darueber -> draussen
            cells[nk] = (nx, ny, z); head[nk] = up[3]; queue.append(nk)

    # 2. Raeume: Zusammenhang in ~2,3 m Hoehe (Tuerstuerze trennen)
    def lift(k):
        return min(0.9, max(0.2, head.get(k, 0.9) - 0.15))
    comp = {}; rooms = []
    for k0 in cells:
        if k0 in comp: continue
        rid = len(rooms); comp[k0] = rid; members = [k0]; q = deque([k0])
        while q:
            k = q.popleft(); x, y, z = cells[k]; zl = z + lift(k)
            for dx, dy in N4:
                nk = (k[0] + dx, k[1] + dy, k[2])
                if nk not in cells or nk in comp: continue
                h = min(zl, cells[nk][2] + lift(nk))
                if ray((x, y, h), (dx, dy, 0.0), g)[2] is not None: continue       # Sturz/Wand trennt die Raeume
                comp[nk] = rid; members.append(nk); q.append(nk)
        rooms.append(members)

    def nearest_cell(pt):
        k = key_of(pt)
        if k in cells: return k
        return min(cells, key=lambda c: (cells[c][0] - pt[0]) ** 2 + (cells[c][1] - pt[1]) ** 2 + (cells[c][2] - pt[2]) ** 2)
    # Mit Markern zaehlen nur deren Raeume; sonst alle Raeume ab ~3 m2 (kleine Reste gehoeren zum Flur o. ae.)
    if markers: keep = sorted({comp[nearest_cell(m)] for m in markers})
    else:
        keep = [i for i, r in enumerate(rooms) if len(r) >= 20] or [max(range(len(rooms)), key=lambda i: len(rooms[i]))]
    in_room = [k for i in keep for k in rooms[i]]
    foot = set()                                         # Grundflaeche der Raeume, um ~0,8 m erweitert (Waende gehoeren dazu)
    for k in in_room:
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-2, -1, 0, 1, 2): foot.add((k[0] + dx, k[1] + dy))
    FOCUS_CTX.update(bvh=bvh, cells=cells, g=g, rooms=[rooms[i] for i in keep], head=head)

    pts = [cells[k] for k in in_room] + [tuple(float(c) for c in sd) for sd in (markers or seeds)]
    max_vp = 400
    if len(pts) > max_vp:
        step = len(pts) / float(max_vp); pts = [pts[int(i * step)] for i in range(max_vp)]

    # 3. Sichtbarkeit: kleinste Seh-Entfernung pro Flaeche (1e6 = gesehen, liegt aber ausserhalb der Raeume)
    D = 1500; ga = math.pi * (3.0 - math.sqrt(5.0)); dirs = []
    for i in range(D):
        zz = 1.0 - 2.0 * (i + 0.5) / D; r = math.sqrt(max(0.0, 1.0 - zz * zz))
        dirs.append((math.cos(ga * i) * r, math.sin(ga * i) * r, zz))
    dmin = [1e9] * len(polys); ig = 1.0 / g
    for o0 in pts:
        for d in dirs:
            o = o0; acc = 0.0
            for _ in range(4):                                   # bis zu 3 Glasscheiben durchdringen
                loc, _n, idx, dist = ray(o, d)
                if idx is None: break
                if glass[idx]:
                    acc += dist + 2e-3; o = (loc[0] + d[0] * 2e-3, loc[1] + d[1] * 2e-3, loc[2] + d[2] * 2e-3); continue
                if (int(round(loc[0] * ig)), int(round(loc[1] * ig))) not in foot: t = 1e6
                else:
                    t = acc + dist
                    if acc > 0.0: t *= IMP_GLASS                # im Raum, aber hinter einer Glaswand
                if t < dmin[idx]: dmin[idx] = t
                break

    # 4. Gewicht pro Flaeche als Attribut an die Lightmap-Objekte (ueberlebt Join + Verschweissen)
    weighted = {}; a_tot = a_seen = a_out = a_w = 0.0
    for (b, o), (st, n) in zip(order, spans):
        if b != 'lm' or n == 0: continue
        me = o.data
        d = np.array(dmin[st:st + n], dtype=np.float64); hit = d < 1e5; out = (d >= 1e5) & (d < 1e8)
        sc_ = np.where(hit, np.clip(IMP_D_REF / np.maximum(d, 1e-3), IMP_S_FAR, 1.0), np.where(out, IMP_S_OUT, IMP_S_MIN))
        area = np.empty(n, dtype=np.float64); me.polygons.foreach_get('area', area)
        sv = o.matrix_world.to_scale(); area *= abs(sv.x * sv.y * sv.z) ** (2.0 / 3.0)
        if hit.any() and area.sum() < 2.0: sc_ = np.maximum(sc_, IMP_S_FAR)      # kleines, teils gesehenes Objekt: nichts fast weglassen
        # schwarze Diffusfarbe (z. B. polierter Boden): Lightmap und Albedo sind dort ohnehin schwarz,
        # nur die Roughness zaehlt -> deutlich weniger Aufloesung noetig
        dark = [bool(m is not None and mat_info(m).get('dark')) for m in me.materials]
        if any(dark):
            mi = np.empty(n, dtype=np.int32); me.polygons.foreach_get('material_index', mi)
            dk = np.array(dark, dtype=bool)[np.clip(mi, 0, len(dark) - 1)]
            sc_ = np.where(dk, np.maximum(sc_ * IMP_DARK, IMP_S_MIN), sc_)
        at = me.attributes.get('dh_imp') or me.attributes.new('dh_imp', 'FLOAT', 'FACE')
        at.data.foreach_set('value', sc_.astype(np.float32))
        w = float((area * sc_ * sc_).sum()); weighted[o.name] = w
        a_tot += float(area.sum()); a_seen += float(area[hit].sum()); a_out += float(area[out].sum()); a_w += w
    stats['focus'] = {'cells': len(cells), 'rooms_found': len(rooms), 'rooms_used': len(keep),
                      'room_m2': [round(len(rooms[i]) * g * g, 1) for i in keep], 'markers': len(markers),
                      'viewpoints': len(pts), 'rays': len(pts) * D,
                      'area_m2': round(a_tot, 1), 'seen_m2': round(a_seen, 1), 'outside_seen_m2': round(a_out, 1),
                      'weighted_m2': round(a_w, 1), 's': round(time.time() - t0, 1)}
    return weighted


def room_probes(markers):
    """Feste Reflection-Probes. Mit Markern: genau dort (mehrere Marker im selben Raum teilen ihn
    sich). Sonst eine pro Raum, an der Stelle mit dem groessten Abstand zu den Waenden."""
    from collections import deque
    cells = FOCUS_CTX.get('cells') or {}; rooms = FOCUS_CTX.get('rooms') or []
    if not cells or not rooms: return []
    ray = FOCUS_CTX['bvh'].ray_cast; g = FOCUS_CTX['g']
    N4 = ((1, 0), (-1, 0), (0, 1), (0, -1))
    out = []

    def add(c, pts):
        xs = [q[0] for q in pts] or [c[0]]; ys = [q[1] for q in pts] or [c[1]]
        dn = ray(c, (0.0, 0.0, -1.0), 20.0); up = ray(c, (0.0, 0.0, 1.0), 30.0)
        z0 = c[2] - (dn[3] if dn[2] is not None else 1.5); z1 = c[2] + (up[3] if up[2] is not None else 2.5)
        pad = g * 0.75
        out.append({'pos': [round(float(v), 3) for v in c], 'cells': len(pts),
                    'min': [round(min(xs) - pad, 3), round(min(ys) - pad, 3), round(z0, 3)],
                    'max': [round(max(xs) + pad, 3), round(max(ys) + pad, 3), round(z1, 3)]})

    for members in rooms:
        mset = set(members); pts = [cells[k] for k in members]
        mine = [m for m in markers if min(members, key=lambda k: (cells[k][0] - m[0]) ** 2 + (cells[k][1] - m[1]) ** 2 + (cells[k][2] - m[2]) ** 2)
                and (int(round(m[0] / g)), int(round(m[1] / g)), int(round(m[2] / 2.0))) in mset]
        if markers and not mine:                             # Marker steht knapp neben dem Raster -> naechstgelegenen nehmen
            mine = [m for m in markers if min(((cells[k][0] - m[0]) ** 2 + (cells[k][1] - m[1]) ** 2) for k in members) < (2 * g) ** 2]
        if mine:
            groups = [[] for _ in mine]
            for pt in pts:
                i = min(range(len(mine)), key=lambda j: (pt[0] - mine[j][0]) ** 2 + (pt[1] - mine[j][1]) ** 2)
                groups[i].append(pt)
            for m, grp in zip(mine, groups): add(tuple(float(v) for v in m), grp)
            continue
        if markers: continue
        clear = {}; front = deque()                        # Abstand zur naechsten Wand (in Zellen)
        for k in members:
            if any((k[0] + dx, k[1] + dy, k[2]) not in mset for dx, dy in N4): clear[k] = 1; front.append(k)
        while front:
            k = front.popleft()
            for dx, dy in N4:
                nk = (k[0] + dx, k[1] + dy, k[2])
                if nk in mset and nk not in clear: clear[nk] = clear[k] + 1; front.append(nk)
        add(cells[max(members, key=lambda q: clear.get(q, 0))], pts)
    return out


def find_mirrors(buckets, max_mirrors=3):
    """Spiegel finden: Material heisst 'Spiegel'/'Mirror' UND die Flaeche ist eben und mindestens
    30 x 30 cm. Flaechen in derselben Ebene (mehrere Spiegel nebeneinander) teilen sich EINE
    Planar-Spiegelung. Ein Spiegel-Material auf einer Figur faellt durch (nicht eben / zu klein)."""
    from mathutils import Vector
    faces = []
    for b in buckets:
        for o in buckets[b]:
            me = o.data
            idx = {i for i, m in enumerate(me.materials) if m is not None and ('spiegel' in m.name.lower() or 'mirror' in m.name.lower())}
            if not idx: continue
            M = o.matrix_world; N = M.to_3x3().inverted().transposed()
            for pl in me.polygons:
                if pl.material_index in idx and pl.area > 1e-8:
                    faces.append(([M @ me.vertices[v].co for v in pl.vertices], (N @ pl.normal).normalized(), pl.area))
            if len(faces) > 60000: return []                 # Spiegel-Material auf etwas Hochaufgeloestem
    if not faces: return []
    clusters = []                                            # Ebenen: [n, d, faces]
    for vs, n, a in faces:
        d = n.dot(vs[0]); hit = None
        for c in clusters:
            dp = c[0].dot(n)
            if abs(dp) > 0.9995 and abs(c[1] - (d if dp > 0 else -d)) < 0.01: hit = c; break
        if hit is None:
            if len(clusters) > 400: return []                # sehr viele Ebenen = gekruemmt, kein Spiegel
            hit = [n.copy(), d, []]; clusters.append(hit)
        hit[2].append((vs, a))
    cells = list((FOCUS_CTX.get('cells') or {}).values())
    cand = []
    for n, d, fl in clusters:
        u = n.orthogonal().normalized(); v = n.cross(u).normalized()
        if abs(n.z) < 0.9:                                   # an der Wand: u waagerecht, v nach oben
            u = Vector((0.0, 0.0, 1.0)).cross(n).normalized(); v = n.cross(u).normalized()
        pts = [(q.dot(u), q.dot(v)) for vs, _a in fl for q in vs]
        x0 = min(q[0] for q in pts); x1 = max(q[0] for q in pts); y0 = min(q[1] for q in pts); y1 = max(q[1] for q in pts)
        w = x1 - x0; h = y1 - y0; area = sum(a for _vs, a in fl)
        if area < 0.09 or min(w, h) < 0.3: continue          # kleiner als 30 x 30 cm
        org = u * ((x0 + x1) / 2) + v * ((y0 + y1) / 2) + n * d
        cand.append({'n': n, 'u': u, 'v': v, 'org': org, 'w': w, 'h': h, 'area': area, 'faces': fl})
    cand.sort(key=lambda c: -c['area'])
    picked = []
    for c in cand:
        # Vorder-/Rueckseite derselben Spiegelplatte (parallel, wenige cm Abstand) nur einmal nehmen
        dup = next((q for q in picked if abs(q['n'].dot(c['n'])) > 0.999 and abs((c['org'] - q['org']).dot(q['n'])) < 0.06
                    and abs((c['org'] - q['org']).dot(q['u'])) < (q['w'] + c['w']) / 2 and abs((c['org'] - q['org']).dot(q['v'])) < (q['h'] + c['h']) / 2), None)
        if dup is not None: dup.setdefault('alt', []).append(c); continue
        if len(picked) < max_mirrors: picked.append(c)
    out = []
    for c in picked:
        # Welche Seite zeigt in den Raum? Dort, wo die begehbaren Zellen liegen (sonst Flaechennormale)
        best = c
        front = sum(1 if (Vector(q) - c['org']).dot(c['n']) > 0 else -1 for q in cells) if cells else 1
        sign = 1.0 if front >= 0 else -1.0
        for alt in c.get('alt', []):                         # die raumseitige der beiden Platten-Seiten nehmen
            if (alt['org'] - best['org']).dot(c['n']) * sign > 0: best = alt
        n = c['n'] * sign; u = best['u']; v = n.cross(u).normalized(); org = best['org']
        tris = []
        for vs, _a in best['faces']:
            q = [((p_ - org).dot(u), (p_ - org).dot(v)) for p_ in vs]
            for i in range(1, len(q) - 1):
                for x, y in (q[0], q[i], q[i + 1]): tris.extend((round(x, 4), round(y, 4)))
        if len(tris) > 6 * 4000:                             # zu fein unterteilt -> Rechteck
            hw, hh = best['w'] / 2, best['h'] / 2
            tris = [-hw, -hh, hw, -hh, hw, hh, -hw, -hh, hw, hh, -hw, hh]
        out.append({'origin': [round(x, 4) for x in org], 'u': [round(x, 5) for x in u], 'v': [round(x, 5) for x in v],
                    'n': [round(x, 5) for x in n], 'size': [round(best['w'], 3), round(best['h'], 3)], 'tris': tris})
    return out


def apply_importance(ob, res, margin_px):
    """UV-Inseln nach ihrem Gewicht skalieren und neu packen -> Texel wandern zu den sichtbaren Flaechen."""
    me = ob.data
    at = me.attributes.get('dh_imp')
    if at is None or at.domain != 'FACE': return 0
    from bpy_extras import mesh_utils
    npoly = len(me.polygons); nl = len(me.loops)
    imp = np.empty(npoly, dtype=np.float32); at.data.foreach_get('value', imp)
    lay = me.uv_layers['LM']; me.uv_layers.active = lay
    uv = np.empty(nl * 2, dtype=np.float32)
    try: lay.uv.foreach_get('vector', uv)
    except Exception: lay.data.foreach_get('uv', uv)
    uv = uv.reshape(-1, 2)
    ls = np.empty(npoly, dtype=np.int64); me.polygons.foreach_get('loop_start', ls)
    lt = np.empty(npoly, dtype=np.int64); me.polygons.foreach_get('loop_total', lt)
    area = np.empty(npoly, dtype=np.float64); me.polygons.foreach_get('area', area)
    n_small = 0

    def scale(faces, sc_):
        idx = np.concatenate([np.arange(ls[i], ls[i] + lt[i]) for i in faces])
        c = uv[idx].mean(axis=0); uv[idx] = c + (uv[idx] - c) * sc_

    for isl in mesh_utils.mesh_linked_uv_islands(me):
        pidx = np.asarray(isl, dtype=np.int64); v = imp[pidx]
        seen = v > IMP_S_FAR + 0.01
        # Insel entlang der Sichtbarkeitsgrenze trennen: der gesehene Teil bleibt gross, der Rest
        # (nie gesehen / nur durch Glas) wird als eigene Mini-Insel abgespalten
        if seen.any() and (~seen).any() and float(area[pidx[~seen]].sum()) > 0.25:
            sa = float(v[seen].max()); sb = float(v[~seen].max())
            if sa < 0.999: scale(pidx[seen].tolist(), sa)
            scale(pidx[~seen].tolist(), sb); n_small += 1
            continue
        sc_ = float(v.max())                               # sonst: Insel so gross wie ihre wichtigste Flaeche es braucht
        if sc_ >= 0.999: continue
        scale(isl, sc_); n_small += 1
    try: lay.uv.foreach_set('vector', uv.ravel())
    except Exception: lay.data.foreach_set('uv', uv.ravel())
    me.update()
    activate(ob)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    m = float(margin_px) / float(res)
    try: bpy.ops.uv.pack_islands(rotate=True, scale=True, margin_method='FRACTION', margin=m, shape_method='AABB')
    except TypeError: bpy.ops.uv.pack_islands(rotate=True, margin=m)
    bpy.ops.object.mode_set(mode='OBJECT')
    return n_small


def weld(ob, dist=1e-4):
    """Unverschweisste (Rhino-)Meshes verschweissen: ohne gemeinsame Vertices waere JEDE Flaeche
    eine eigene UV-Insel. Harte Kanten bleiben ueber den Winkel erhalten."""
    me = ob.data
    bm = bmesh.new(); bm.from_mesh(me)
    n0 = len(bm.verts)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist)
    n1 = len(bm.verts)
    bm.to_mesh(me); bm.free(); me.update()
    try: me.set_sharp_from_angle(angle=math.radians(35))
    except Exception: pass
    return n0, n1


def unwrap_lightmap(ob, res, margin_px):
    me = ob.data
    lm = me.uv_layers.new(name='LM', do_init=False)
    me.uv_layers.active = lm
    me.uv_layers['UV0'].active_render = True          # Materialien sampeln weiter UV0
    activate(ob)
    try: bpy.context.scene.tool_settings.use_uv_select_sync = True
    except Exception: pass
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    m = float(margin_px) / float(res)
    try:      # exakter Rand in UV-Einheiten (= Pixel), sonst frisst der Rand bei vielen Inseln den Atlas
        bpy.ops.uv.smart_project(angle_limit=math.radians(66), margin_method='FRACTION', island_margin=m,
                                 area_weight=0.0, correct_aspect=True, scale_to_bounds=False)
    except TypeError:
        bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=m,
                                 area_weight=0.0, correct_aspect=True, scale_to_bounds=False)
    bpy.ops.object.mode_set(mode='OBJECT')


def set_bake_image(mats, img):
    for m in mats:
        try:
            if not m.node_tree: m.use_nodes = True
        except Exception: pass
        nt = m.node_tree
        n = nt.nodes.get('DH_BAKE')
        if n is None:
            n = nt.nodes.new('ShaderNodeTexImage'); n.name = 'DH_BAKE'
        n.image = img
        for x in nt.nodes: x.select = False
        n.select = True; nt.nodes.active = n


def zero_metallic(mats):
    """Fuer den Albedo-Bake: Metallic=0, sonst ist der Diffuse-Color-Pass bei Metall schwarz."""
    saved = []
    for m in mats:
        nt = m.node_tree
        if not nt: continue
        for n in nt.nodes:
            if n.type != 'BSDF_PRINCIPLED': continue
            s = n.inputs.get('Metallic')
            if s is None: continue
            src = s.links[0].from_socket if s.is_linked else None
            saved.append((nt, s, src, s.default_value))
            if s.is_linked: nt.links.remove(s.links[0])
            s.default_value = 0.0
    return saved


def restore_metallic(saved):
    for nt, s, src, v in saved:
        s.default_value = v
        if src is not None: nt.links.new(src, s)


def bake(ob, kind, margin):
    activate(ob)
    kw = dict(margin=margin, margin_type='EXTEND', use_clear=True, uv_layer='LM',
              target='IMAGE_TEXTURES', save_mode='INTERNAL')
    if kind == 'albedo': bpy.ops.object.bake(type='DIFFUSE', pass_filter={'COLOR'}, **kw)
    elif kind == 'rough': bpy.ops.object.bake(type='ROUGHNESS', **kw)
    else: bpy.ops.object.bake(type='DIFFUSE', pass_filter={'DIRECT', 'INDIRECT'}, **kw)


def bake_vertex(ob, combined, two_sided=True):
    """Licht pro Vertex backen (Face-Corner-Farbattribut, HDR). combined=True: inkl. Materialfarbe.
    two_sided: zusaetzlich die Rueckseite backen und pro Ecke die hellere Seite nehmen. Cycles
    rendert beidseitig, daher fallen umgedrehte Normalen (haeufig bei importierten Assets) im
    Render nie auf - beim Backen waere so ein Objekt aber schwarz."""
    me = ob.data
    weld(ob)
    pf = {'DIRECT', 'INDIRECT', 'COLOR'} if combined else {'DIRECT', 'INDIRECT'}
    nl = len(me.loops)

    def run(name):
        attr = me.color_attributes.new(name, 'FLOAT_COLOR', 'CORNER')
        me.color_attributes.active_color = attr
        try: me.color_attributes.render_color_index = [x.name for x in me.color_attributes].index(name)
        except Exception: pass
        activate(ob)
        bpy.ops.object.bake(type='DIFFUSE', pass_filter=pf, target='VERTEX_COLORS')

    run('DH_VC')
    if two_sided:
        me.flip_normals()                       # Eckdaten wandern mit -> nach dem Zurueckdrehen wieder deckungsgleich
        run('DH_VC_BACK')
        me.flip_normals()
        fa = np.empty(nl * 4, dtype=np.float32); me.color_attributes['DH_VC'].data.foreach_get('color', fa)
        ba = np.empty(nl * 4, dtype=np.float32); me.color_attributes['DH_VC_BACK'].data.foreach_get('color', ba)
        fa = np.nan_to_num(fa.reshape(-1, 4)); ba = np.nan_to_num(ba.reshape(-1, 4))
        use_back = ba[:, :3].sum(axis=1) > fa[:, :3].sum(axis=1)
        fa[use_back] = ba[use_back]
        me.color_attributes['DH_VC'].data.foreach_set('color', fa.ravel())
        me.color_attributes.remove(me.color_attributes['DH_VC_BACK'])
        return float(use_back.mean())
    return 0.0


def read_pixels(img):
    w, h = img.size
    a = np.empty(w * h * 4, dtype=np.float32); img.pixels.foreach_get(a)
    return a.reshape(h, w, 4)


def fill_holes(rgb, mask):
    """Push-Pull: ungebackene Texel aus der Umgebung fuellen (nie schwarze Loecher)."""
    c = (rgb * mask[..., None]).astype(np.float32); w = mask.astype(np.float32)
    levels = [(c, w)]
    while c.shape[0] > 1 or c.shape[1] > 1:
        H, W = c.shape[0], c.shape[1]
        if H % 2: c = np.concatenate([c, np.zeros((1, W, c.shape[2]), np.float32)], 0); w = np.concatenate([w, np.zeros((1, W), np.float32)], 0); H += 1
        if W % 2: c = np.concatenate([c, np.zeros((H, 1, c.shape[2]), np.float32)], 1); w = np.concatenate([w, np.zeros((H, 1), np.float32)], 1); W += 1
        c = c.reshape(H // 2, 2, W // 2, 2, -1).sum(axis=(1, 3)); w = w.reshape(H // 2, 2, W // 2, 2).sum(axis=(1, 3))
        levels.append((c, w))
    cur = levels[-1][0] / np.maximum(levels[-1][1][..., None], 1e-8)
    for c, w in reversed(levels[:-1]):
        up = np.repeat(np.repeat(cur, 2, axis=0), 2, axis=1)[:c.shape[0], :c.shape[1]]
        wm = w[..., None]
        cur = np.where(wm > 0, c / np.maximum(wm, 1e-8), up)
    return cur


def oidn_denoise(rgb, work):
    """Lightmap entrauschen (OpenImageDenoise ueber den Compositor). Cycles entrauscht beim
    Backen NICHT - ohne diesen Schritt sind Lightmaps mit wenig Samples fleckig.
    rgb: HxWx3 float32 linear/HDR, Loecher bereits gefuellt. Gibt bei Fehlern rgb zurueck."""
    h, w = rgb.shape[0], rgb.shape[1]
    src = scn = tree = res = None
    out = os.path.join(work, 'dh_denoise.exr')
    try:
        src = bpy.data.images.new('dh_dn_src', w, h, alpha=False, float_buffer=True)
        rgba = np.ones((h, w, 4), dtype=np.float32); rgba[..., :3] = rgb
        src.pixels.foreach_set(rgba.ravel()); src.update()
        scn = bpy.data.scenes.new('dh_dn')
        cam = bpy.data.objects.new('dh_dn_cam', bpy.data.cameras.new('dh_dn_cam')); scn.collection.objects.link(cam); scn.camera = cam
        r = scn.render
        r.resolution_x = w; r.resolution_y = h; r.resolution_percentage = 100
        r.use_compositing = True; r.use_sequencer = False; r.filepath = out; r.use_file_extension = False
        r.image_settings.file_format = 'OPEN_EXR'; r.image_settings.color_mode = 'RGB'; r.image_settings.color_depth = '32'
        try: r.engine = 'CYCLES'; scn.cycles.device = 'CPU'; scn.cycles.samples = 1     # kein OpenGL noetig (Cloud-Container)
        except Exception: pass
        if hasattr(scn, 'compositing_node_group'):                    # Blender 5.x
            tree = bpy.data.node_groups.new('dh_dn', 'CompositorNodeTree'); scn.compositing_node_group = tree
            tree.interface.new_socket(name='Image', in_out='OUTPUT', socket_type='NodeSocketColor')
            outn = tree.nodes.new('NodeGroupOutput')
        else:                                                         # Blender 4.x
            scn.use_nodes = True; tree = scn.node_tree
            for n in list(tree.nodes): tree.nodes.remove(n)
            outn = tree.nodes.new('CompositorNodeComposite')
        im = tree.nodes.new('CompositorNodeImage'); im.image = src
        dn = tree.nodes.new('CompositorNodeDenoise')
        try: dn.use_hdr = True
        except Exception:
            try: dn.inputs['HDR'].default_value = True
            except Exception: pass
        tree.links.new(im.outputs[0], dn.inputs[0]); tree.links.new(dn.outputs[0], outn.inputs[0])
        if os.path.exists(out): os.remove(out)
        bpy.ops.render.render(write_still=True, scene=scn.name)
        res = bpy.data.images.load(out)
        a = np.empty(w * h * res.channels, dtype=np.float32); res.pixels.foreach_get(a)
        a = a.reshape(h, w, res.channels)[..., :3]
        if not np.isfinite(a).all() or float(a.max()) <= 0.0: raise RuntimeError('empty result')
        return np.ascontiguousarray(a), True
    except Exception as e:
        emit('warn', 'denoise failed: %s' % e)
        return rgb, False
    finally:
        for blk, coll in ((res, bpy.data.images), (src, bpy.data.images), (scn, bpy.data.scenes)):
            try:
                if blk is not None: coll.remove(blk)
            except Exception: pass
        try:
            if tree is not None and tree.name in bpy.data.node_groups: bpy.data.node_groups.remove(tree)
        except Exception: pass


def render_world(sc, work, width=1024):
    """Die Blender-Welt (HDRI/Himmel) als Equirect-Panorama rendern. Der Viewer zeigt sie als
    Hintergrund und spiegelt sie - so sieht 'draussen' aus wie im Blender-Render.
    Orientierung passend zu three.js: Bildmitte = +X, nach rechts Richtung -Y, oben = +Z."""
    if sc.world is None: return None
    from mathutils import Matrix
    scn = cam = cd = res = None
    out = os.path.join(work, 'dh_world.exr')
    try:
        scn = bpy.data.scenes.new('dh_world'); scn.world = sc.world
        r = scn.render; r.engine = 'CYCLES'
        scn.cycles.device = sc.cycles.device; scn.cycles.samples = 16
        try: scn.cycles.use_denoising = False; scn.cycles.use_adaptive_sampling = False
        except Exception: pass
        cd = bpy.data.cameras.new('dh_pano'); cd.type = 'PANO'
        try: cd.panorama_type = 'EQUIRECTANGULAR'
        except Exception: cd.cycles.panorama_type = 'EQUIRECTANGULAR'
        cam = bpy.data.objects.new('dh_pano', cd); scn.collection.objects.link(cam); scn.camera = cam
        cam.matrix_world = Matrix(((0, 0, -1, 0), (-1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 0, 1)))
        r.resolution_x = width; r.resolution_y = width // 2; r.resolution_percentage = 100
        r.film_transparent = False; r.use_compositing = False; r.use_sequencer = False
        r.filepath = out; r.use_file_extension = False
        r.image_settings.file_format = 'OPEN_EXR'; r.image_settings.color_mode = 'RGB'; r.image_settings.color_depth = '32'
        if os.path.exists(out): os.remove(out)
        bpy.ops.render.render(write_still=True, scene=scn.name)
        res = bpy.data.images.load(out)
        w, h = res.size
        a = np.empty(w * h * res.channels, dtype=np.float32); res.pixels.foreach_get(a)
        a = np.nan_to_num(a.reshape(h, w, res.channels)[..., :3], nan=0.0, posinf=LM_K, neginf=0.0)
        return np.ascontiguousarray(a)
    except Exception as e:
        emit('warn', 'world panorama failed: %s' % e); return None
    finally:
        for blk, coll in ((res, bpy.data.images), (scn, bpy.data.scenes), (cam, bpy.data.objects), (cd, bpy.data.cameras)):
            try:
                if blk is not None: coll.remove(blk)
            except Exception: pass


LM_C = 256.0     # Lightmap-Kodierung: y = log2(1 + C*L) / log2(1 + C*K)  (gleichmaessige ~3%-Stufen ueber 12 Blenden)
LM_K = 16.0      # Maximalwert (E/pi). Alles darueber ist nach dem Tonemapping ohnehin weiss.


def lm_encode(L, rng):
    y = np.log2(1.0 + LM_C * np.clip(L, 0.0, LM_K)) / math.log2(1.0 + LM_C * LM_K)
    y = y + (rng.random(y.shape, dtype=np.float32) - 0.5) / 255.0          # Dither gegen Banding
    return np.clip(y, 0.0, 1.0)


def srgb_oetf(x):
    x = np.clip(x, 0.0, 1.0)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1.0 / 2.4) - 0.055)


def save_jpeg(rgb, path, quality, colorspace='sRGB'):
    """rgb: HxWx3 float 0..1, bereits in Datei-Kodierung."""
    h, w = rgb.shape[0], rgb.shape[1]
    img = bpy.data.images.new('dh_out', w, h, alpha=False, float_buffer=False)
    try: img.colorspace_settings.name = colorspace
    except Exception: pass
    rgba = np.ones((h, w, 4), dtype=np.float32); rgba[..., :3] = np.clip(rgb, 0, 1)
    img.pixels.foreach_set(rgba.ravel())
    img.filepath_raw = path; img.file_format = 'JPEG'
    try: img.save(filepath=path, quality=quality)
    except TypeError: img.save()
    bpy.data.images.remove(img)
    return open(path, 'rb').read()


def export_image_texture(image, max_tex, work_dir, quality):
    tmp = image.copy()
    w, h = tmp.size
    s = min(1.0, float(max_tex) / float(max(w, h)))
    if s < 1.0: tmp.scale(max(1, int(w * s)), max(1, int(h * s)))
    path = os.path.join(work_dir, 'tex_%d.jpg' % abs(hash(image.name)))
    tmp.filepath_raw = path; tmp.file_format = 'JPEG'
    try: tmp.save(filepath=path, quality=quality)
    except TypeError: tmp.save()
    bpy.data.images.remove(tmp)
    return open(path, 'rb').read()


# ------------------------------------------------------------------------------- GLB

class Glb:
    def __init__(self):
        self.bin = bytearray(); self.views = []; self.accessors = []
        self.images = []; self.textures = []; self.materials = []; self.meshes = []; self.nodes = []
        self.samplers = [{'magFilter': 9729, 'minFilter': 9987, 'wrapS': 10497, 'wrapT': 10497},   # 0: Bildtextur (repeat, mipmaps)
                         {'magFilter': 9729, 'minFilter': 9729, 'wrapS': 33071, 'wrapT': 33071}]   # 1: Atlas (clamp, ohne Mips)
        self.ext_used = set()

    def _view(self, data, target=None):
        while len(self.bin) % 4: self.bin.append(0)
        off = len(self.bin); self.bin.extend(data)
        v = {'buffer': 0, 'byteOffset': off, 'byteLength': len(data)}
        if target: v['target'] = target
        self.views.append(v); return len(self.views) - 1

    def accessor(self, arr, typ, target, minmax=False):
        ct = {np.dtype('float32'): 5126, np.dtype('uint32'): 5125}[arr.dtype]
        a = {'bufferView': self._view(arr.tobytes(), target), 'componentType': ct, 'count': int(arr.shape[0]), 'type': typ}
        if minmax:
            a['min'] = [float(x) for x in arr.min(axis=0)]; a['max'] = [float(x) for x in arr.max(axis=0)]
        self.accessors.append(a); return len(self.accessors) - 1

    def texture(self, jpeg_bytes, sampler):
        self.images.append({'bufferView': self._view(jpeg_bytes), 'mimeType': 'image/jpeg'})
        self.textures.append({'source': len(self.images) - 1, 'sampler': sampler})
        return len(self.textures) - 1

    def finish(self, extras):
        j = {'asset': {'version': '2.0', 'generator': 'Dreihoch Blender Bake ' + WORKER_VERSION},
             'scene': 0, 'scenes': [{'nodes': list(range(len(self.nodes))), 'extras': extras}],
             'nodes': self.nodes, 'meshes': self.meshes, 'materials': self.materials,
             'accessors': self.accessors, 'bufferViews': self.views, 'buffers': [{'byteLength': 0}]}
        if self.textures:
            j['textures'] = self.textures; j['images'] = self.images; j['samplers'] = self.samplers
        if self.ext_used: j['extensionsUsed'] = sorted(self.ext_used)
        while len(self.bin) % 4: self.bin.append(0)
        j['buffers'][0]['byteLength'] = len(self.bin)
        js = json.dumps(j, separators=(',', ':')).encode('utf-8')
        while len(js) % 4: js += b' '
        total = 12 + 8 + len(js) + 8 + len(self.bin)
        return b''.join([struct.pack('<4sII', b'glTF', 2, total), struct.pack('<I4s', len(js), b'JSON'), js,
                         struct.pack('<I4s', len(self.bin), b'BIN\x00'), bytes(self.bin)])


def mesh_arrays(ob):
    me = ob.data
    me.calc_loop_triangles()
    nt = len(me.loop_triangles); nl = len(me.loops)
    tl = np.empty(nt * 3, dtype=np.int32); me.loop_triangles.foreach_get('loops', tl)
    tm = np.empty(nt, dtype=np.int32); me.loop_triangles.foreach_get('material_index', tm)
    lv = np.empty(nl, dtype=np.int32); me.loops.foreach_get('vertex_index', lv)
    co = np.empty(len(me.vertices) * 3, dtype=np.float32); me.vertices.foreach_get('co', co)
    M = np.array(ob.matrix_world, dtype=np.float64)
    co = (co.reshape(-1, 3).astype(np.float64) @ M[:3, :3].T + M[:3, 3]).astype(np.float32)
    cn = np.empty(nl * 3, dtype=np.float32)
    try: me.corner_normals.foreach_get('vector', cn)
    except Exception:
        me.calc_normals_split(); me.loops.foreach_get('normal', cn)
    N = np.linalg.inv(M[:3, :3]).T
    cn = cn.reshape(-1, 3).astype(np.float64) @ N.T
    cn = (cn / np.maximum(np.linalg.norm(cn, axis=1, keepdims=True), 1e-12)).astype(np.float32)
    uvs = {}
    for l in me.uv_layers:
        a = np.empty(nl * 2, dtype=np.float32)
        try: l.uv.foreach_get('vector', a)
        except Exception: l.data.foreach_get('uv', a)
        a = a.reshape(-1, 2).copy(); a[:, 1] = 1.0 - a[:, 1]          # glTF: V nach unten
        uvs[l.name] = a
    col = None
    attr = me.color_attributes.get('DH_VC')
    if attr is not None:
        c = np.empty(nl * 4, dtype=np.float32); attr.data.foreach_get('color', c)
        c = np.nan_to_num(c.reshape(-1, 4)[:, :3], nan=0.0, posinf=0.0, neginf=0.0)
        # Ecken, die sich Vertex UND Normale teilen (glatte Flaeche), mitteln -> entrauscht + verschweissbar
        q = np.round(cn * 127.0).astype(np.int64) + 128
        key = lv.astype(np.int64) * 16777216 + q[:, 0] * 65536 + q[:, 1] * 256 + q[:, 2]
        _, inv = np.unique(key, return_inverse=True)
        cnt = np.maximum(np.bincount(inv), 1).astype(np.float32)
        col = np.stack([np.bincount(inv, weights=c[:, k]) / cnt for k in range(3)], axis=1)[inv].astype(np.float32)
        col = np.clip(col, 0.0, 64.0)
    return {'tl': tl.reshape(-1, 3), 'tm': tm, 'lv': lv, 'co': co, 'cn': cn, 'uv': uvs, 'col': col}


_PRIMES = np.array([73856093, 19349663, 83492791, 2654435761, 40503, 2246822519, 3266489917, 668265263,
                    374761393, 1274126177, 2870177450012600261, 11400714785074694791], dtype=np.uint64)


def add_primitive(glb, A, slot, uv_names, color=False):
    sel = (A['tm'] == slot)
    if not sel.any(): return None
    loops = A['tl'][sel].ravel()
    cols = [A['co'][A['lv'][loops]], A['cn'][loops]] + [A['uv'][n][loops] for n in uv_names]
    if color: cols.append(A['col'][loops])
    data = np.ascontiguousarray(np.hstack(cols).astype(np.float32)) + np.float32(0.0)     # -0.0 -> 0.0
    bits = data.view(np.uint32).astype(np.uint64)
    with np.errstate(over='ignore'):
        h = (bits * _PRIMES[:bits.shape[1]]).sum(axis=1, dtype=np.uint64)
    _, first, inv = np.unique(h, return_index=True, return_inverse=True)                # Vertices verschweissen
    v = data[first]
    attrs = {'POSITION': glb.accessor(np.ascontiguousarray(v[:, 0:3]), 'VEC3', 34962, True),
             'NORMAL': glb.accessor(np.ascontiguousarray(v[:, 3:6]), 'VEC3', 34962)}
    for i in range(len(uv_names)):
        attrs['TEXCOORD_%d' % i] = glb.accessor(np.ascontiguousarray(v[:, 6 + 2 * i: 8 + 2 * i]), 'VEC2', 34962)
    if color:
        o = 6 + 2 * len(uv_names)
        attrs['COLOR_0'] = glb.accessor(np.ascontiguousarray(v[:, o:o + 3]), 'VEC3', 34962)        # HDR-Licht (E/pi), linear
    idx = glb.accessor(inv.astype(np.uint32).reshape(-1), 'SCALAR', 34963)
    return {'attributes': attrs, 'indices': idx, 'mode': 4}, int(v.shape[0]), int(loops.shape[0] // 3)


def gltf_material(glb, info, extra=None, base_tex=None, base_uv=0, mr_tex=None, mr_uv=0, lm=None):
    pbr = {'baseColorFactor': [info['base'][0], info['base'][1], info['base'][2], float(info['alpha'])],
           'metallicFactor': float(info['metallic']), 'roughnessFactor': float(info['rough'])}
    if base_tex is not None:
        pbr['baseColorTexture'] = {'index': base_tex, 'texCoord': base_uv}
        pbr['baseColorFactor'] = [1, 1, 1, float(info['alpha'])]
    if mr_tex is not None:
        pbr['metallicRoughnessTexture'] = {'index': mr_tex, 'texCoord': mr_uv}; pbr['roughnessFactor'] = 1.0
    m = {'name': info['name'], 'pbrMetallicRoughness': pbr, 'doubleSided': True}
    if info['alpha'] < 0.99: m['alphaMode'] = 'BLEND'
    if info['emis'] is not None:
        col, st = info['emis']
        m['emissiveFactor'] = [min(1.0, col[0]), min(1.0, col[1]), min(1.0, col[2])]
        if st != 1.0:
            m['extensions'] = {'KHR_materials_emissive_strength': {'emissiveStrength': float(min(st, 20.0))}}
            glb.ext_used.add('KHR_materials_emissive_strength')
    ex = dict(extra or {})
    if lm is not None: ex['lm'] = lm
    if ex: m['extras'] = ex
    glb.materials.append(m); return len(glb.materials) - 1


# ------------------------------------------------------------------------------ Main

def main():
    cfg = load_cfg()
    sc = bpy.context.scene; vl = bpy.context.view_layer
    work = cfg['work_dir'] or os.path.dirname(cfg['out']); os.makedirs(work, exist_ok=True)
    res = int(cfg['lm_res']); margin = int(cfg['margin'])
    stats = {'worker': WORKER_VERSION}

    # --- Cycles
    sc.render.engine = 'CYCLES'
    sc.cycles.device = 'CPU'
    if cfg['device'] == 'GPU':
        try:
            prefs = bpy.context.preferences.addons['cycles'].preferences
            for t in (cfg.get('gpu_types') or ('OPTIX', 'CUDA', 'HIP', 'METAL', 'ONEAPI')):
                try: devs = prefs.get_devices_for_type(t)
                except Exception: devs = []
                if devs:
                    prefs.compute_device_type = t
                    for d in prefs.devices: d.use = (d.type == t)
                    sc.cycles.device = 'GPU'; stats['gpu'] = '%s: %s' % (t, ', '.join(d.name for d in devs)); break
            if sc.cycles.device != 'GPU': emit('warn', 'No GPU found - baking on CPU')
        except Exception as e:
            emit('warn', 'GPU setup failed (%s) - baking on CPU' % e)
    try: sc.cycles.use_denoising = bool(cfg['denoise']); sc.cycles.denoiser = 'OPENIMAGEDENOISE'
    except Exception: pass
    try: sc.cycles.use_adaptive_sampling = False
    except Exception: pass
    if bpy.context.object and bpy.context.object.mode != 'OBJECT':
        try: bpy.ops.object.mode_set(mode='OBJECT')
        except Exception: pass

    # --- 1. einsammeln
    emit('collect', 'Collecting objects ...', 2)
    coll = bpy.data.collections.new('DH_EXPORT'); sc.collection.children.link(coll)
    objs = []
    skipped = 0
    for o in renderable_objects(vl):
        if o.type != 'MESH':
            if o.type in ('CURVE', 'SURFACE', 'FONT', 'META') or o.instance_type != 'NONE': skipped += 1
            continue
        if len(o.data.polygons) == 0: continue
        coll.objects.link(o); o.hide_viewport = False; o.hide_select = False
        objs.append(o)
    vl.update()
    for o in objs:
        try: o.hide_set(False)
        except Exception: pass
    if not objs: raise RuntimeError('No renderable mesh objects found.')
    multi = [o for o in objs if o.data.users > 1]
    for o in multi: o.data = o.data.copy()
    with_mods = [o for o in objs if len(o.modifiers)]
    if with_mods:
        deselect_all()
        for o in with_mods: o.select_set(True)
        vl.objects.active = with_mods[0]
        try: bpy.ops.object.convert(target='MESH')
        except Exception as e: emit('warn', 'apply modifiers: %s' % e)
    stats['objects'] = len(objs); stats['skipped_non_mesh'] = skipped

    # --- 2. Poly-Budget
    emit('reduce', 'Reducing polygons ...', 6)
    before, after, ndec = apply_poly_budget(objs, int(cfg['poly_budget']))
    stats['tris_before'] = before; stats['tris_after'] = after; stats['decimated'] = ndec
    emit('reduce', 'Polygons %d -> %d (%d objects reduced)' % (before, after, ndec), 10)

    # --- 3. Materialien + Toepfe
    default = bpy.data.materials.new('DH_Default')
    try: default.use_nodes = True
    except Exception: pass
    for o in objs:
        ensure_materials(o, default); normalize_uv(o.data)
        for k in list(o.data.shape_keys.key_blocks) if o.data.shape_keys else []:
            try: o.shape_key_remove(k)
            except Exception: pass
    stats['rewired_coords'] = freeze_texcoords(objs)
    buckets = {'lm': [], 'vcl': [], 'vcc': [], 'metal': [], 'glass': []}
    nsplit = 0; vd = float(cfg.get('vertex_density') or 0)
    for o in list(objs):
        if len(used_buckets(o)) <= 1:
            buckets[final_bucket(o, vd)].append(o)
        else:
            nsplit += 1
            for p in split_by_material(o):
                buckets[final_bucket(p, vd)].append(p)
    stats['split_objects'] = nsplit
    stats['buckets'] = {k: len(v) for k, v in buckets.items()}
    emit('group', 'Lightmap %d | vertex-lit %d | metal %d | glass %d objects' % (
        len(buckets['lm']), len(buckets['vcl']) + len(buckets['vcc']), len(buckets['metal']), len(buckets['glass'])), 14)

    # --- 4. Atlas-Gruppen (nach Flaeche balanciert) + Join
    n_atlas = max(1, int(cfg['n_atlas']))
    weighted = None; probes = []; mirrors = []
    mode = str(cfg.get('scene_mode') or 'INTERIOR').upper()
    if not cfg.get('interior_focus', True): mode = 'BOTH' if mode == 'INTERIOR' else mode
    markers = [list(o.matrix_world.translation) for o in sc.objects if o.get('dh_room')]
    if mode == 'INTERIOR':
        emit('focus', 'Finding rooms and visible surfaces ...', 15)
        # Raeume: von Hand gesetzte Marker haben Vorrang, sonst Kameras + Startansicht
        seeds = markers or ([list(o.matrix_world.translation) for o in sc.objects if o.type == 'CAMERA']
                            + [list(x) for x in (cfg.get('seeds') or []) if len(x) == 3])
        try:
            if seeds: stats['subdivided'] = subdivide_large_faces(buckets['lm'])
            weighted = interior_importance(buckets, seeds, markers, stats)
            if weighted is not None:
                probes = room_probes(markers)
                stats['focus']['probes'] = len(probes)
        except Exception as e: emit('warn', 'room detection failed (%s) - using uniform resolution' % e)
        if weighted is None: stats['focus'] = stats.get('focus') or {'off': 'no room markers / cameras / start view found'}
    try:
        mirrors = find_mirrors(buckets, int(cfg.get('max_mirrors', 3)))
        stats['mirrors'] = [m['size'] for m in mirrors]
    except Exception as e: emit('warn', 'mirror detection failed: %s' % e)
    FOCUS_CTX.clear()
    groups = [[] for _ in range(n_atlas)]; garea = [0.0] * n_atlas; gw = [0.0] * n_atlas
    # nach GEWICHTETER Flaeche balancieren: jeder Atlas packt fuer sich auf volle Groesse, die Dichte
    # stimmt zwischen den Atlanten nur, wenn alle gleich viel wichtige Flaeche tragen
    for a, w, o in sorted(((world_area(o), (weighted.get(o.name, 0.0) if weighted else world_area(o)), o)
                           for o in buckets['lm']), key=lambda x: -x[1]):
        i = gw.index(min(gw)); groups[i].append(o); garea[i] += a; gw[i] += w
    groups = [g for g in groups if g]
    emit('join', 'Joining meshes ...', 16)
    lm_objs = [join(g, 'DH_LM_%d' % i, coll) for i, g in enumerate(groups)]
    vcl_ob = join(buckets['vcl'], 'DH_VCL', coll) if buckets['vcl'] else None
    vcc_ob = join(buckets['vcc'], 'DH_VCC', coll) if buckets['vcc'] else None
    metal_ob = join(buckets['metal'], 'DH_METAL', coll) if buckets['metal'] else None
    glass_ob = join(buckets['glass'], 'DH_GLASS', coll) if buckets['glass'] else None
    stats['lm_area_m2'] = round(sum(garea), 1)
    stats['texel_cm'] = round(100.0 * math.sqrt(max(1e-9, sum(gw)) / (len(lm_objs) * res * res * 0.6)), 2)   # in den wichtigen Bereichen
    stats['texel_cm_uniform'] = round(100.0 * math.sqrt(max(1e-9, sum(garea)) / (len(lm_objs) * res * res * 0.6)), 2)

    # --- 5. Lightmap-UV
    for i, ob in enumerate(lm_objs):
        emit('unwrap', 'Unwrapping lightmap UVs %d/%d (%d faces) ...' % (i + 1, len(lm_objs), len(ob.data.polygons)), 18 + 8 * i / len(lm_objs))
        t = time.time(); n0, n1 = weld(ob); unwrap_lightmap(ob, res, margin + 1)
        if weighted is not None: stats.setdefault('islands_shrunk', []).append(apply_importance(ob, res, margin + 1))
        stats.setdefault('unwrap_s', []).append(round(time.time() - t, 1))
        stats.setdefault('weld', []).append([n0, n1])

    # --- 6. Bake
    glb = Glb()
    ares = res * max(1, int(cfg['albedo_scale']))
    lm_tex = []          # pro Gruppe: dict(lm, k, albedo, rough)
    for i, ob in enumerate(lm_objs):
        mats = [m for m in ob.data.materials if m is not None]
        infos = [mat_info(m) for m in mats]
        need_alb = any(x['cls'] == 'atlas' for x in infos)
        need_rgh = any(x['rough_linked'] for x in infos)
        base = 28 + 62 * i / len(lm_objs); span = 62.0 / len(lm_objs)
        entry = {'albedo': None, 'rough': None}
        # Licht zuerst: seine Maske (welche Texel gehoeren zu einer Insel) gilt fuer alle Karten
        emit('bake', 'Baking light %d/%d (%dpx, %d samples) ...' % (i + 1, len(lm_objs), res, int(cfg['samples'])), base)
        img = bpy.data.images.new('DH_LM', res, res, alpha=True, float_buffer=True)
        set_bake_image(mats, img); sc.cycles.samples = int(cfg['samples']); t = time.time()
        bake(ob, 'light', margin)
        stats.setdefault('light_s', []).append(round(time.time() - t, 1))
        px = read_pixels(img); mask = px[..., 3] > 0.5
        rgb = np.nan_to_num(px[..., :3], nan=0.0, posinf=0.0, neginf=0.0)
        lum = rgb[mask].max(axis=1) if mask.any() else np.array([1.0])
        entry['p50'] = round(float(np.percentile(lum, 50)), 4); entry['p99'] = round(float(np.percentile(lum, 99)), 3)
        entry['mean'] = [round(float(x), 4) for x in rgb[mask].mean(axis=0)] if mask.any() else None
        rgb = fill_holes(rgb, mask)
        if cfg.get('denoise', True):
            emit('bake', 'Denoising light %d/%d ...' % (i + 1, len(lm_objs)), base + span * 0.7)
            t = time.time(); rgb, ok = oidn_denoise(rgb, work)
            rgb = fill_holes(rgb, mask)                # Raender nach dem Entrauschen wieder sauber aus den Inseln fuellen
            stats.setdefault('denoise_s', []).append(round(time.time() - t, 1)); stats['denoised'] = bool(ok)
            activate(ob)
        entry['lm'] = glb.texture(save_jpeg(lm_encode(rgb, np.random.default_rng(7 + i)), os.path.join(work, 'light_%d.jpg' % i), 95, 'Non-Color'), 1)
        entry['coverage'] = round(float(mask.mean()), 3)
        bpy.data.images.remove(img)
        amask = mask if ares == res else np.repeat(np.repeat(mask, ares // res, axis=0), ares // res, axis=1)
        if need_alb:
            emit('bake', 'Baking albedo %d/%d ...' % (i + 1, len(lm_objs)), base + span * 0.8)
            img = bpy.data.images.new('DH_ALB', ares, ares, alpha=True, float_buffer=False)
            set_bake_image(mats, img); sc.cycles.samples = 4
            saved = zero_metallic(mats); t = time.time()
            try: bake(ob, 'albedo', margin)
            finally: restore_metallic(saved)
            stats.setdefault('albedo_s', []).append(round(time.time() - t, 1))
            px = read_pixels(img); rgb = fill_holes(px[..., :3], amask)
            entry['albedo'] = glb.texture(save_jpeg(rgb, os.path.join(work, 'albedo_%d.jpg' % i), int(cfg['jpeg_quality'])), 1)
            bpy.data.images.remove(img)
        if need_rgh:
            emit('bake', 'Baking roughness %d/%d ...' % (i + 1, len(lm_objs)), base + span * 0.9)
            img = bpy.data.images.new('DH_RGH', ares, ares, alpha=True, float_buffer=False)
            try: img.colorspace_settings.name = 'Non-Color'
            except Exception: pass
            set_bake_image(mats, img); sc.cycles.samples = 4; t = time.time()
            bake(ob, 'rough', margin)
            stats.setdefault('rough_s', []).append(round(time.time() - t, 1))
            px = read_pixels(img); r = fill_holes(px[..., :1], amask)[..., 0]
            mr = np.stack([np.ones_like(r), r, np.ones_like(r)], axis=-1)        # glTF: G=Roughness, B=Metallic(=1 * Faktor)
            entry['rough'] = glb.texture(save_jpeg(mr, os.path.join(work, 'rough_%d.jpg' % i), int(cfg['jpeg_quality']), 'Non-Color'), 1)
            bpy.data.images.remove(img)
        lm_tex.append(entry)
    stats['lightmaps'] = [{'coverage': e['coverage'], 'mean': e['mean'], 'p50': e['p50'], 'p99': e['p99']} for e in lm_tex]

    # --- 6b. Vertex-Licht fuer dichte Meshes (kein Denoiser moeglich -> mehr Samples, dafuer wenige Punkte)
    for ob, combined in ((vcl_ob, False), (vcc_ob, True)):
        if ob is None: continue
        emit('bake', 'Baking vertex light (%d faces) ...' % len(ob.data.polygons), 90)
        sc.cycles.samples = max(32, int(cfg['samples'])); t = time.time()
        back = bake_vertex(ob, combined, bool(cfg.get('two_sided_vertex', True)))
        stats.setdefault('vertex_s', []).append(round(time.time() - t, 1))
        stats.setdefault('vertex_backside', []).append(round(back, 3))

    # --- 7. GLB
    emit('export', 'Writing GLB ...', 92)
    img_cache = {}
    tot_v = tot_t = 0

    def add_object(ob, kind, entry=None):
        nonlocal tot_v, tot_t
        A = mesh_arrays(ob)
        for slot, mat in enumerate(ob.data.materials):
            if mat is None: continue
            info = mat_info(mat)
            gmat = ''
            if kind == 'glass':
                uv_names = []; mi = gltf_material(glb, info); gmat = 'glass'
            elif kind == 'metal':
                uv_names = []; mi = gltf_material(glb, info)
            elif kind == 'vcc':        # Vertexfarbe = Materialfarbe x Licht -> weisses Basismaterial
                uv_names = []
                mi = gltf_material(glb, dict(info, base=[1, 1, 1], metallic=0.0), extra={'vl': 'combined'})
            elif kind == 'vcl':        # Vertexfarbe = nur Licht, Materialfarbe/Textur bleibt scharf
                if info['cls'] == 'image':
                    if info['image'].name not in img_cache:
                        img_cache[info['image'].name] = glb.texture(export_image_texture(info['image'], int(cfg['max_tex']), work, int(cfg['jpeg_quality'])), 0)
                    uv_names = ['UV0']
                    mi = gltf_material(glb, info, base_tex=img_cache[info['image'].name], base_uv=0, extra={'vl': 'light'})
                else:
                    uv_names = []; mi = gltf_material(glb, info, extra={'vl': 'light'})
            else:
                lmref = lambda ch: {'tex': entry['lm'], 'uv': ch, 'enc': 'log', 'c': LM_C, 'k': LM_K}
                mr = entry['rough'] if info['rough_linked'] else None
                if info['cls'] == 'image':
                    if info['image'].name not in img_cache:
                        img_cache[info['image'].name] = glb.texture(export_image_texture(info['image'], int(cfg['max_tex']), work, int(cfg['jpeg_quality'])), 0)
                    uv_names = ['UV0', 'LM']
                    mi = gltf_material(glb, info, base_tex=img_cache[info['image'].name], base_uv=0, mr_tex=mr, mr_uv=1, lm=lmref(1))
                else:
                    uv_names = ['LM']
                    bt = entry['albedo'] if info['cls'] == 'atlas' else None
                    mi = gltf_material(glb, info, base_tex=bt, base_uv=0, mr_tex=mr, mr_uv=0, lm=lmref(0))
            r = add_primitive(glb, A, slot, uv_names, color=kind in ('vcl', 'vcc'))
            if r is None:
                glb.materials.pop(); continue
            prim, nv, ntri = r; prim['material'] = mi
            tot_v += nv; tot_t += ntri
            glb.meshes.append({'primitives': [prim]})
            glb.nodes.append({'mesh': len(glb.meshes) - 1, 'name': info['name'], 'extras': {'grp': 'cad', 'gmat': gmat}})

    for ob, entry in zip(lm_objs, lm_tex): add_object(ob, 'lm', entry)
    if vcl_ob: add_object(vcl_ob, 'vcl')
    if vcc_ob: add_object(vcc_ob, 'vcc')
    if metal_ob: add_object(metal_ob, 'metal')
    if glass_ob: add_object(glass_ob, 'glass')
    vs = sc.view_settings
    world = None
    emit('export', 'Rendering world panorama ...', 95)
    pano = render_world(sc, work)
    if pano is not None:
        world = {'tex': glb.texture(save_jpeg(lm_encode(pano, np.random.default_rng(3)), os.path.join(work, 'world.jpg'), 92, 'Non-Color'), 0),
                 'enc': 'log', 'c': LM_C, 'k': LM_K}
    extras = {'dreihoch': {'baked': True, 'world': world, 'mode': mode, 'probes': probes, 'mirrors': mirrors, 'worker': WORKER_VERSION, 'view_transform': vs.view_transform,
                           'look': vs.look, 'exposure': float(vs.exposure), 'lm_res': res, 'samples': int(cfg['samples'])}}
    data = glb.finish(extras)
    out = cfg['out']
    open(out, 'wb').write(data)
    stats['glb_mb'] = round(len(data) / 1e6, 2); stats['verts'] = tot_v; stats['tris'] = tot_t
    stats['materials'] = len(glb.materials); stats['textures'] = len(glb.textures); stats['draw_calls'] = len(glb.nodes)
    if cfg.get('gzip', True):
        gz = out + '.gz'
        with gzip.open(gz, 'wb', compresslevel=6) as f: f.write(data)
        stats['gz_mb'] = round(os.path.getsize(gz) / 1e6, 2)
    stats['total_s'] = round(time.time() - T0, 1)
    emit('done', 'Done', 100)
    print('DH_RESULT ' + json.dumps(stats), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        import traceback
        traceback.print_exc()
        print('DH_ERROR ' + json.dumps({'error': str(e)}), flush=True)
        sys.exit(1)
