# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Stream ueber den Blender-VIEWPORT (laeuft in Blender MIT Fenster, auf der Cloud-GPU).

    blender --factory-startup --python stream_view.py -- <port> <scene.blend> <fensterbreite> <fensterhoehe> <bildbreite> <bildhoehe>

Anders als stream_worker.py (ein kompletter Rendervorgang je Bild, nicht abbrechbar) laeuft hier der
3D-Viewport im Render-Modus, genau wie lokal am Rechner: die Cycles-Sitzung bleibt bestehen, jede neue
Kamera-Lage bricht das laufende Bild sofort ab und zeigt sofort ein erstes, grobes Bild, das sich im
Stand verfeinert. Das Fenster liegt auf einem unsichtbaren Bildschirm; stream_app.py filmt diesen
Bildschirm ab und schickt die Bilder an den Browser. Dieses Skript stellt nur die Szene ein und setzt
die Kamera-Lagen, die der Browser schickt. Die Szene selbst bleibt unveraendert.

Aufloesung: Das Fenster ist bewusst klein (mehr Bilder je Sekunde, siehe stream_app.py). Steht der Blick, rendert dieses
Skript zusaetzlich ein scharfes Standbild in der Aufloesung des Besuchers (100 %, auf Wunsch 200 %) - als klassischer
Rendervorgang in kurzen Durchgaengen, die der Browser mittelt. Der Viewport pausiert solange.
"""
import bpy, sys, os, json, socket, select, time, math, traceback
from mathutils import Matrix, Vector

ARGS = sys.argv[sys.argv.index('--') + 1:]
PORT, BLEND, WIN_W, WIN_H = int(ARGS[0]), ARGS[1], int(ARGS[2]), int(ARGS[3])
VW, VH = (int(ARGS[4]), int(ARGS[5])) if len(ARGS) > 5 else (WIN_W, WIN_H)      # Format des Besuchers (nur das Seitenverhaeltnis zaehlt)
MARGIN = float(ARGS[6]) if len(ARGS) > 6 else 0.0     # Ueberrand (rad) rund um das Bild des Besuchers: Spielraum, in dem der Browser
                                                      # kleine Drehungen selbst ausgleicht, ohne dass neu gerendert wird
SAMPLES = 1024                # so weit verfeinert sich das Bild im Viewport
MOVE_PIXEL = os.environ.get('DH_MOVE_PIXEL', '1')     # Viewport-Pixelgroesse in Bewegung ('1' = keine Vergroeberung, '2', '4')
MOVE_HOLD = 0.25              # so lange nach der letzten Eingabe gilt der Blick noch als "in Bewegung"
HD_WAIT = 2.0                 # Sekunden Stillstand, bevor das scharfe Standbild beginnt
HD_SPP = {1: 1024, 2: 512}    # Samples des Standbilds bei 100 % / 200 % (200 % = 4 Bildpunkte je Bildschirmpunkt)
HD_PASS = 0.25                # die ersten Durchgaenge dauern etwa so lange (danach wird wieder auf Eingaben geschaut) ...
HD_FAST_PASSES = 8            # ... nach so vielen werden sie laenger (weniger Bilder zu uebertragen):
HD_PASS_LATE = 0.6                           # ein Durchgang dauert etwa so lange (danach wird wieder auf Eingaben geschaut)
HD_MAX_SIDE = 4096
HD_MAX_PIXELS = 4000000       # groesser = jeder Durchgang blockiert Eingaben laenger (ein laufender Durchgang ist nicht abbrechbar)
HD_OUT = os.path.join('/dev/shm' if os.path.isdir('/dev/shm') else '/tmp', 'dh_hd.jpg')

sock = socket.create_connection(('127.0.0.1', PORT))
sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
_buf = b''
S = {'phase': 0, 'rv': None, 'pose': None, 'scene': None, 'ps': '1', 'last_pose_t': 0.0,
     'hd': False, 'hd_q': 1, 'hd_h': 0, 'hd_job': None, 'hd_done': None, 'hd_warm': False, 'hd_cost': None, 'cam': None}


def send(obj, payload=None):
    try:
        data = (json.dumps(obj) + '\n').encode('utf-8')
        sock.sendall(data + payload if payload else data)
    except Exception: pass


def poll():
    """Alle wartenden Nachrichten lesen, ohne zu blockieren."""
    global _buf
    out = []
    while True:
        r, _, _ = select.select([sock], [], [], 0)
        if not r: break
        chunk = sock.recv(65536)
        if not chunk: out.append({'t': 'quit'}); break
        _buf += chunk
    while b'\n' in _buf:
        line, _buf = _buf.split(b'\n', 1)
        if line.strip():
            try: out.append(json.loads(line.decode('utf-8')))
            except Exception: pass
    return out


def view():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                for region in area.regions:
                    if region.type == 'WINDOW': return win, area, region
    return None, None, None


def scene_bounds(sc, start):
    """Bereich, in dem sich die Kamera bewegen darf: die Ausdehnung der sichtbaren Objekte (ohne Ausreisser wie riesige
    Boden- oder Himmelsflaechen) plus Rand. Verhindert, dass man sich im Leeren verliert."""
    lo = [[], [], []]; hi = [[], [], []]
    for o in sc.objects:
        try:
            if o.type != 'MESH' or o.hide_render or not o.visible_get(): continue
            cs = [o.matrix_world @ Vector(c) for c in o.bound_box]
        except Exception: continue
        for i in range(3):
            lo[i].append(min(c[i] for c in cs)); hi[i].append(max(c[i] for c in cs))
    if len(lo[0]) < 3: return None
    out_lo = []; out_hi = []
    for i in range(3):
        a = sorted(lo[i]); b = sorted(hi[i]); n = len(a)
        l = a[int(n * 0.03)]; h = b[min(n - 1, int(n * 0.97))]
        m = 2.0 + 0.2 * (h - l) if i < 2 else 0.0                       # waagerecht grosszuegig, senkrecht eng
        # nach unten: hoechstens ~1,3 m unter die Start-Augenhoehe (Szenen haben oft Geometrie weit unter dem Boden -
        # sonst haengt man nach einem Ortungsfehler unter dem Modell)
        out_lo.append(min(l - m, start[i] - 1.5) if i < 2 else max(l + 0.15, start[i] - 1.3))
        out_hi.append(max(h + m, start[i] + 1.5) if i < 2 else max(h + 0.5, start[i] + 0.3))
    return [round(v, 3) for v in out_lo + out_hi]


def apply_lens(mm):
    """Brennweite setzen (mm, bezogen auf die Szenen-Kamera). Der abgefilmte Ausschnitt (cw x ch) bleibt gleich; Bildwinkel des
    Besuchers (th, tv) und des ganzen Bildes samt Ueberrand (oth, otv) folgen daraus. Der Browser rechnet dieselbe Formel."""
    mm = max(S['mm_min'], min(S['mm_max'], float(mm)))
    if S.get('mm') is not None and abs(mm - S['mm']) < 0.005: return
    th = S['th0'] * S['mm0'] / mm; tv = S['tv0'] * S['mm0'] / mm
    scale = min(S['cw'] / (2.0 * math.tan(min(1.4, math.atan(th) + MARGIN))), S['ch'] / (2.0 * math.tan(min(1.4, math.atan(tv) + MARGIN))))
    oth = S['cw'] / (2.0 * scale); otv = S['ch'] / (2.0 * scale)
    # Der Viewport fuellt das ganze Fenster und rechnet mit doppelter Sensorbreite (Zoom 2): der halbe Tangens seiner laengeren
    # Kante ist 36 / lens.
    S['space'].lens = max(1.0, min(250.0, 72.0 * scale / max(S['rw'], S['rh'])))
    S['cam'].data.lens = 18.0 / max(oth, otv)                 # Kamera fuers Standbild: Bildwinkel des abgefilmten Ausschnitts
    S.update(th=th, tv=tv, oth=oth, otv=otv, mm=mm)


def pose_matrix(p):
    cy, sy, cp, sp = math.cos(p['yaw']), math.sin(p['yaw']), math.cos(p['pitch']), math.sin(p['pitch'])
    fwd = Vector((cp * cy, cp * sy, sp))
    z = -fwd                                              # Kamera schaut entlang -Z
    x = Vector((0.0, 0.0, 1.0)).cross(z)
    if x.length < 1e-6: x = Vector((1.0, 0.0, 0.0))
    x.normalize(); y = z.cross(x).normalized()
    return Matrix(((x.x, y.x, z.x, p['x']), (x.y, y.y, z.y, p['y']), (x.z, y.z, z.z, p['z']), (0.0, 0.0, 0.0, 1.0)))


def quit_blender():
    try: sock.close()
    except Exception: pass
    bpy.ops.wm.quit_blender()


def pause_viewport(on):
    """Viewport-Rendern anhalten, solange das 200-%-Bild rechnet (sonst teilen sich beide die GPU)."""
    if S.get('paused') == on or S['scene'] is None: return
    try:
        win, area, region = view()                          # Cycles ruft dabei area.tag_redraw() auf -> braucht einen Bereich
        with bpy.context.temp_override(window=win, area=area, region=region):
            S['scene'].cycles.preview_pause = on
        S['paused'] = on
    except Exception as e: print('[view] pause:', e, flush=True)


def set_pixel(ps):
    if S['ps'] == ps or S['scene'] is None: return
    try: S['scene'].render.preview_pixel_size = ps; S['ps'] = ps
    except Exception as e: print('[view] pixel size:', e, flush=True)


# ---------------------------------------------------------------------------------------- 200-%-Standbild
def hd_size():
    """Groesse des Standbilds (samt Ueberrand): der sichtbare Teil soll so viele Zeilen haben wie das Fenster des Besuchers
    mal 1 (100 %) oder 2 (200 %), gedeckelt."""
    cw, ch = S['cw'], S['ch']
    inner = ch * S['tv'] / S['otv']                           # Zeilen des sichtbaren Teils im Viewport-Bild
    k = S['hd_q'] * S['hd_h'] / float(inner)
    k = min(k, HD_MAX_SIDE / float(cw), HD_MAX_SIDE / float(ch), math.sqrt(HD_MAX_PIXELS / float(cw * ch)))
    if k < 1.1: return None                                  # der Viewport ist schon so scharf wie der Bildschirm
    return int(round(cw * k / 2.0)) * 2, int(round(ch * k / 2.0)) * 2


def hd_render(w, h, spp, seed):
    sc = S['scene']; r = sc.render
    r.resolution_x = w; r.resolution_y = h; r.resolution_percentage = 100
    sc.cycles.samples = int(spp); sc.cycles.seed = int(seed)
    try: os.remove(HD_OUT)
    except Exception: pass
    t = time.time()
    res = bpy.ops.render.render('EXEC_DEFAULT', write_still=True)
    if 'FINISHED' not in res or not os.path.exists(HD_OUT):
        raise RuntimeError('still render gave no picture (%s after %.2fs)' % (sorted(res), time.time() - t))
    with open(HD_OUT, 'rb') as f: data = f.read()
    return data, time.time() - t


def hd_setup():
    """Einmalig: Einstellungen fuer den klassischen Rendervorgang (betrifft nur diesen, nicht den Viewport)."""
    sc = S['scene']; r = sc.render; c = sc.cycles
    r.use_persistent_data = True; r.use_compositing = False; r.use_sequencer = False; r.use_border = False; r.film_transparent = False
    r.use_file_extension = False; r.filepath = HD_OUT
    r.image_settings.file_format = 'JPEG'; r.image_settings.quality = 88; r.image_settings.color_mode = 'RGB'
    c.use_adaptive_sampling = False; c.use_denoising = True
    for k, v in (('denoiser', 'OPENIMAGEDENOISE'), ('denoising_use_gpu', True), ('denoising_prefilter', 'FAST')):
        try: setattr(c, k, v)
        except Exception: pass
    try: bpy.context.preferences.view.render_display_type = 'NONE'
    except Exception: pass


def hd_warm():
    """Der erste klassische Rendervorgang baut die Szene ein zweites Mal auf (dauert einmalig einige Sekunden)."""
    if S['hd_warm']: return
    t = time.time()
    try:
        hd_setup()
        if S['pose']: S['cam'].matrix_world = pose_matrix(S['pose'])
        hd_render(64, 64, 1, 0); S['hd_warm'] = True
        print('[view] still renderer ready after %.1fs' % (time.time() - t), flush=True)
    except Exception as e:
        print('[view] still renderer failed:', traceback.format_exc()[-400:], flush=True)
        S['hd'] = False


def hd_step(now):
    """Hoechstens EIN Durchgang je Aufruf, damit dazwischen Eingaben gelesen werden. Die Durchgaenge haben
    unterschiedlich viele Samples ('wt'); der Browser mittelt sie entsprechend gewichtet."""
    job = S['hd_job']
    if job is None:
        key = json.dumps(S['pose'], sort_keys=True)
        if S['hd_done'] == key or now - S['last_pose_t'] < HD_WAIT: return
        size = hd_size()
        if size is None:                                     # der Viewport ist schon scharf genug: dem Browser sagen, dass nichts mehr kommt
            S['hd_done'] = key; send({'t': 'hdnone', 'pq': S.get('pose_q', 0)}); return
        pause_viewport(True)
        S['cam'].matrix_world = pose_matrix(S['pose'])
        job = S['hd_job'] = {'key': key, 'w': size[0], 'h': size[1], 'k': 0, 'ms': 0.0, 'total': HD_SPP[S['hd_q']], 'q': S['hd_q'], 'done': 0, 'pq': S.get('pose_q', 0),
                             'yaw': S['pose']['yaw'], 'pitch': S['pose']['pitch'],
                             'view': {'th': round(S['th'], 5), 'tv': round(S['tv'], 5), 'oth': round(S['oth'], 5), 'otv': round(S['otv'], 5)}}
    job['k'] += 1
    cost = S['hd_cost'] or 2.5e-8                                            # Sekunden je Sample und Bildpunkt (wird nachgemessen)
    budget = HD_PASS if job['k'] <= HD_FAST_PASSES else HD_PASS_LATE
    spp = max(4, min(256, int(budget / (cost * job['w'] * job['h']))))
    spp = max(1, min(spp, job['total'] - job['done']))
    try:
        data, dt = hd_render(job['w'], job['h'], spp, job['k'])
    except Exception as e:
        print('[view] still failed:', str(e)[:200], flush=True)
        S['hd_done'] = job['key']; S['hd_job'] = None; pause_viewport(False)      # fuer diese Blickrichtung nicht nochmal versuchen
        return
    S['hd_cost'] = max(1e-10, dt - 0.08) / float(spp * job['w'] * job['h'])
    job['ms'] += dt; job['done'] += spp; last = job['done'] >= job['total']
    send({'t': 'hdframe', 'n': len(data), 'w': job['w'], 'h': job['h'], 'spp': job['done'], 'total': job['total'], 'wt': spp, 'acc': job['k'],
          'level': 2 if last else 1, 'levels': 2, 'ms': int(job['ms'] * 1000), 'q': job['q'], 'yaw': job['yaw'], 'pitch': job['pitch'], 'pq': job['pq'], 'view': job['view']}, data)
    if last:
        S['hd_done'] = job['key']; S['hd_job'] = None
        print('[view] still %dx%d (%d00%%), %d spp in %d passes, %.1fs' % (job['w'], job['h'], job['q'], job['total'], job['k'], job['ms']), flush=True)


# ---------------------------------------------------------------------------------------- Hauptschleife
def pump():
    """Laeuft ~100-mal je Sekunde: Kamera-Lagen aus dem Browser uebernehmen."""
    try:
        latest = None; now = time.time()
        for m in poll():
            t = m.get('t')
            if t == 'quit': quit_blender(); return None
            if t == 'pose':
                latest = {k: float(m[k]) for k in ('x', 'y', 'z', 'yaw', 'pitch')}; S['pose_q_in'] = int(m.get('q') or 0)
                try: latest['mm'] = float(m['mm']) if m.get('mm') else S['mm']
                except Exception: latest['mm'] = S['mm']
            elif t == 'hd':
                S['hd'] = True; S['hd_q'] = 2 if m.get('on') else 1; S['hd_h'] = int(max(240, min(4096, float(m.get('h') or VH))))
                S['hd_job'] = None; S['hd_done'] = None; pause_viewport(False)
                S['last_pose_t'] = now - 0.5
        if latest is not None and S['rv'] is not None:
            apply_lens(latest['mm']); latest['mm'] = S['mm']
            S['pose'] = latest; S['pose_q'] = S.get('pose_q_in', 0); S['last_pose_t'] = now; S['hd_job'] = None
            pause_viewport(False)
            set_pixel(MOVE_PIXEL)
            S['rv'].view_matrix = pose_matrix(latest).inverted()
        elif S['rv'] is not None:
            if S['ps'] != '1' and now - S['last_pose_t'] > MOVE_HOLD: set_pixel('1')        # Stand: wieder fein
            if now - S.get('kick', 0.0) > 0.3:                       # das Fenster regelmaessig neu zeichnen lassen: ohne Anstoss zeigt der
                S['kick'] = now                                      # Viewport (Software-Grafik) sein erstes Bild erst nach einer Eingabe
                try: S['area'].tag_redraw()
                except Exception: pass
            if S['hd'] and now - S['last_pose_t'] >= HD_WAIT:
                # Der Standbild-Renderer wird erst beim ersten Stillstand vorbereitet (einmalig einige Sekunden): beim Start
                # wuerde das den Aufbau des Viewports um ~13 s verlaengern.
                if not S['hd_warm']: hd_warm()
                if S['hd_warm']: hd_step(now)
    except Exception:
        print('[view] pump:', traceback.format_exc()[-500:], flush=True)
        S['hd_job'] = None
    return 0.01


def _step():
    ph = S['phase']; win, area, region = view()
    if ph == 0:
        if not area: raise RuntimeError('no 3D viewport')
        sc = win.scene; S['scene'] = sc
        sc.render.engine = 'CYCLES'; gpu = 'CPU'
        try:
            prefs = bpy.context.preferences.addons['cycles'].preferences
            for t in ('OPTIX', 'CUDA'):
                try: devs = prefs.get_devices_for_type(t)
                except Exception: devs = []
                if devs:
                    prefs.compute_device_type = t
                    for d in prefs.devices: d.use = (d.type == t)
                    sc.cycles.device = 'GPU'; gpu = t; break
        except Exception as e:
            print('[view] gpu setup failed:', e, flush=True)
        S['gpu'] = gpu
        c = sc.cycles
        c.preview_samples = SAMPLES; c.use_preview_denoising = True
        # OpenImageDenoise ab dem ersten Sample (der OptiX-Entrauscher laesst sich im Container nicht anlegen)
        for k, v in (('preview_denoiser', 'OPENIMAGEDENOISE'), ('preview_denoising_start_sample', 1), ('preview_denoising_use_gpu', True)):
            try: setattr(c, k, v)
            except Exception: pass
        try: sc.render.preview_pixel_size = '1'
        except Exception: pass
        with bpy.context.temp_override(window=win, area=area, region=region):
            bpy.ops.screen.screen_full_area(use_hide_panels=True)           # nur der Viewport, ohne Leisten
        try:
            win2, area2, region2 = view(); sp = area2.spaces.active
            sp.overlay.show_overlays = False; sp.show_gizmo = False
            sp.clip_start = 90000.0; sp.clip_end = 90001.0                  # nichts zu sehen: leere Flaeche bis zum ersten gerenderten Bild
            area2.tag_redraw()
        except Exception as e: print('[view] blank:', e, flush=True)
        S['phase'] = 1; return 0.6
    if ph == 1:
        sc = win.scene; space = area.spaces.active; rv = space.region_3d
        cam = sc.camera
        base = cam.matrix_world.copy() if cam is not None else Matrix.Translation((0.0, -6.0, 1.6)) @ Matrix.Rotation(math.radians(90), 4, 'X')
        # Bildwinkel der Szenen-Kamera nachbilden. Der Viewport rechnet mit doppelter Sensorbreite (Zoom 2):
        # tan(halber Winkel der laengeren Kante) = 36 / lens.
        # th/tv = halber Tangens des Bildes, das der Besucher sieht (Ausschnitt VW x VH in der Fenstermitte)
        a = VW / float(VH); clip = (0.1, 1000.0)
        th, tv = (0.58, 0.58 / a) if a >= 1.0 else (0.58 * a, 0.58)
        if cam is not None and cam.data.type == 'PERSP':
            d = cam.data
            if d.sensor_fit == 'VERTICAL': tv = d.sensor_height / (2.0 * d.lens); th = tv * a
            elif d.sensor_fit == 'HORIZONTAL' or a >= 1.0: th = d.sensor_width / (2.0 * d.lens); tv = th / a
            else: tv = d.sensor_width / (2.0 * d.lens); th = tv * a
            clip = (d.clip_start, d.clip_end)
        space.clip_start, space.clip_end = clip
        # Abgefilmt wird die Fenstermitte: das Bild des Besuchers (th, tv) plus Ueberrand (oth, otv).
        oth = math.tan(min(1.4, math.atan(th) + MARGIN)); otv = math.tan(min(1.4, math.atan(tv) + MARGIN))
        scale = min(region.width / (2.0 * oth), region.height / (2.0 * otv))           # Bildpunkte je Tangens-Einheit
        cw = max(64, int(oth * scale) * 2); ch = max(64, int(otv * scale) * 2)
        cap = [int((region.width - cw) / 4) * 2, int((region.height - ch) / 4) * 2, cw, ch]
        # eigene Kamera mit demselben Bildwinkel fuers scharfe Standbild (die Szenen-Kamera bleibt unangetastet)
        cd = bpy.data.cameras.new('DH_STREAM')
        cd.sensor_fit = 'AUTO'; cd.sensor_width = 36.0; cd.clip_start, cd.clip_end = clip
        hc = bpy.data.objects.new('DH_STREAM_CAM', cd); sc.collection.objects.link(hc); hc.matrix_world = base
        sc.camera = hc; S['cam'] = hc
        # Brennweite: Ausgangswert ist die der Szenen-Kamera; der Besucher kann sie aendern (apply_lens)
        mm0 = float(cam.data.lens) if (cam is not None and cam.data.type == 'PERSP') else 31.0
        S.update(th0=th, tv0=tv, mm0=mm0, cw=cw, ch=ch, rw=region.width, rh=region.height, space=space, mm=None)
        # Grenzen: der Viewport kennt Linsen von 1 bis 250 (das entspricht hier etwa dem Faktor unten)
        S['mm_min'] = max(8.0, mm0 * 0.3); S['mm_max'] = min(200.0, mm0 * 250.0 / max(1.0, 72.0 * scale / max(region.width, region.height)) * 0.95)
        apply_lens(mm0)
        th, tv, oth, otv = S['th'], S['tv'], S['oth'], S['otv']
        rv.view_perspective = 'PERSP'; rv.view_matrix = base.inverted()
        try: space.overlay.show_overlays = False
        except Exception: pass
        try: space.show_gizmo = False
        except Exception: pass
        send({'t': 'status', 'msg': 'Loading ray tracing (first image takes a moment) ...'})
        space.shading.type = 'RENDERED'
        S['rv'] = rv; S['area'] = area; area.tag_redraw()
        f = (base.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
        pose = {'x': base.translation.x, 'y': base.translation.y, 'z': base.translation.z,
                'yaw': math.atan2(f.y, f.x), 'pitch': math.asin(max(-1.0, min(1.0, f.z)))}
        pose['mm'] = S['mm']
        S['pose'] = pose; S['last_pose_t'] = time.time()
        try: bounds = scene_bounds(sc, (pose['x'], pose['y'], pose['z']))
        except Exception as e: bounds = None; print('[view] bounds:', e, flush=True)
        print('[view] bounds', bounds, flush=True)
        send({'t': 'ready', 'pose': pose, 'gpu': S.get('gpu'), 'mode': 'viewport', 'w': cw, 'h': ch, 'bounds': bounds, 'cap': cap,
              'th': round(th, 5), 'tv': round(tv, 5), 'oth': round(oth, 5), 'otv': round(otv, 5),
              'lens': {'mm0': mm0, 'th0': S['th0'], 'tv0': S['tv0'], 'cw': cw, 'ch': ch, 'margin': MARGIN, 'min': round(S['mm_min'], 1), 'max': round(S['mm_max'], 1)}})
        print('[view] viewport %dx%d rendered, picture %dx%d incl. %.1f deg margin, lens %.1f, %s' % (region.width, region.height, cw, ch, math.degrees(MARGIN), space.lens, S.get('gpu')), flush=True)
        bpy.app.timers.register(pump, first_interval=0.05, persistent=True)
        return None
    return None


def step():
    try: return _step()
    except Exception as e:
        print('[view] ' + traceback.format_exc()[-800:], flush=True)
        send({'t': 'error', 'msg': str(e)[:300]})
        quit_blender(); return None


def start():
    try:
        send({'t': 'status', 'msg': 'Preparing the scene ...'})
        bpy.ops.wm.open_mainfile(filepath=BLEND, load_ui=False)
    except Exception as e:
        print('[view] ' + traceback.format_exc()[-600:], flush=True)
        send({'t': 'error', 'msg': 'The scene could not be opened: ' + str(e)[:200]})
        quit_blender(); return None
    bpy.app.timers.register(step, first_interval=0.6, persistent=True)
    return None


bpy.app.timers.register(start, first_interval=0.5, persistent=True)
