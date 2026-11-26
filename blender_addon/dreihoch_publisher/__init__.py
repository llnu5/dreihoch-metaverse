# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Blender Publisher.

Sidebar-Panel (3D-Viewport > N > Dreihoch): backt das Licht der Szene mit Cycles
in Lightmaps, optimiert/joint die Geometrie und laedt das Ergebnis als Projekt in
das Dreihoch Metaverse (gleiches Backend/gleiche Projekte wie das Rhino-Plugin).

Der Bake laeuft in einem HINTERGRUND-Blender auf einer Kopie der Datei
(bake_worker.py) - die offene Szene wird nicht veraendert, Blender bleibt bedienbar.
"""
bl_info = {
    "name": "Dreihoch Metaverse Publisher",
    "author": "Dreihoch",
    "version": (0, 1, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar (N) > Dreihoch",
    "description": "Bake lighting with Cycles and publish the scene to the Dreihoch Metaverse web viewer",
    "category": "Import-Export",
}

import bpy, os, json, uuid, time, threading, subprocess, tempfile, shutil
import urllib.request, urllib.error
from bpy.props import StringProperty, EnumProperty, PointerProperty, BoolProperty

ADDON_VERSION = '0.1'   # bei jeder Aenderung erhoehen -> im Panel sichtbar

SUPABASE_URL = 'https://static.63.89.13.49.clients.your-server.de'   # self-hosted (Hetzner / dreihoch-ops)
SUPABASE_KEY = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzkyNDA2NDM4LCJleHAiOjE5NTAwODY0Mzh9.Muyz13I6F-ZRs3Waez3lGAEqtBjM41QZhumgr5A-CSY'
STORAGE_BASE = SUPABASE_URL + '/storage/v1/object'
REST_BASE = SUPABASE_URL + '/rest/v1'
WEB_BASE = 'https://llnu5.github.io/dreihoch-metaverse/'
VIEWER_BASE = WEB_BASE + 'index.html'

# Qualitaetsstufen: Lightmap-Aufloesung x Anzahl Atlanten x Cycles-Samples
# Richtwert CPU (8 Kerne): ~1 Mio. Texel-Samples pro Sekunde, GPU etwa 10-20x schneller.
QUALITY = {
    'DRAFT':  {'lm_res': 1024, 'n_atlas': 1, 'samples': 32,  'albedo_scale': 1},
    'LOW':    {'lm_res': 2048, 'n_atlas': 1, 'samples': 64,  'albedo_scale': 1},
    'MEDIUM': {'lm_res': 2048, 'n_atlas': 4, 'samples': 128, 'albedo_scale': 1},
    'HIGH':   {'lm_res': 4096, 'n_atlas': 4, 'samples': 256, 'albedo_scale': 1},
    'ULTRA':  {'lm_res': 4096, 'n_atlas': 8, 'samples': 512, 'albedo_scale': 1},
}

NEW_ID = '__new__'
_projects = []          # Cache der Server-Projekte
_enum_items = []        # Referenzen halten (Blender braucht stabile Strings)
JOB = {'state': 'idle', 'pct': 0.0, 'msg': '', 'proc': None, 'url': '', 'error': '', 'mb': 0.0,
       'pid': '', 'name': '', 'stats': None, 'cancel': False, 'work': '', 't0': 0.0}


# ------------------------------------------------------------------------------ HTTP

def _request(url, method='GET', data=None, headers=None, timeout=60):
    h = {'apikey': SUPABASE_KEY, 'Authorization': 'Bearer ' + SUPABASE_KEY}
    if headers: h.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), None
    except urllib.error.HTTPError as e:
        try: return None, '%s %s' % (e.code, e.read().decode('utf-8', 'replace')[:300])
        except Exception: return None, str(e)
    except Exception as e:
        return None, str(e)


def fetch_projects():
    body, err = _request(REST_BASE + '/projects?select=id,name,type,version,settings&order=created_at.desc', timeout=20)
    if err: return None, err
    try: return json.loads(body.decode('utf-8')), None
    except Exception as e: return None, str(e)


def storage_upload(path, data):
    _, err = _request(STORAGE_BASE + '/models/' + path, 'POST', data,
                      {'x-upsert': 'true', 'Content-Type': 'application/gzip'}, timeout=1800)
    return err


def upsert_project(row):
    _, err = _request(REST_BASE + '/projects?on_conflict=id', 'POST', json.dumps(row).encode('utf-8'),
                      {'Content-Type': 'application/json', 'Prefer': 'resolution=merge-duplicates,return=minimal'}, timeout=60)
    return err


# --------------------------------------------------------------------------- Kamera

def capture_camera(context):
    """Start-Ansicht fuer den Viewer: aktueller 3D-Viewport (oder Szenen-Kamera).
    Blender Z-up (m) -> Viewer Y-up: (x, y, z) -> (x, z, -y)."""
    try:
        from mathutils import Vector
        mw = None
        sp = context.space_data
        rv = getattr(sp, 'region_3d', None) if sp and sp.type == 'VIEW_3D' else None
        if rv is not None and rv.view_perspective != 'CAMERA':
            mw = rv.view_matrix.inverted()
        elif context.scene.camera is not None:
            mw = context.scene.camera.matrix_world
        if mw is None: return None
        loc = mw.translation
        d = (mw.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
        tgt = loc + d * 10.0
        conv = lambda p: [round(p.x, 4), round(p.z, 4), round(-p.y, 4)]
        return {'pos': conv(loc), 'target': conv(tgt), 'fov': 50.0}
    except Exception:
        return None


# ------------------------------------------------------------------------ Properties

def _target_items(self, context):
    global _enum_items
    items = [(NEW_ID, '[ New project ... ]', 'Create a new project on the server')]
    for p in _projects:
        items.append((p['id'], p['name'], 'Replace the model of this project (v%s)' % p.get('version', 1)))
    s = context.scene.dreihoch if context and context.scene else None
    if s and s.project_id and not any(i[0] == s.project_id for i in items):
        items.append((s.project_id, s.project_name or 'Linked project', 'Project linked to this file'))
    _enum_items = items
    return _enum_items


class DH_Props(bpy.types.PropertyGroup):
    target: EnumProperty(name='Project', description='Create a new project or replace the model of an existing one', items=_target_items)
    new_name: StringProperty(name='Name', description='Name of the new project', default='')
    quality: EnumProperty(name='Quality', default='DRAFT', items=[
        ('DRAFT', 'Draft (1x 1K)', 'A few minutes on CPU - to check the pipeline. Soft, blotchy shadows'),
        ('LOW', 'Low (1x 2K)', 'About 10 minutes on CPU - quick preview'),
        ('MEDIUM', 'Medium (4x 2K)', 'Good for reviews - GPU recommended (CPU: about 40 minutes)'),
        ('HIGH', 'High (4x 4K)', 'Client presentation - needs a GPU'),
        ('ULTRA', 'Ultra (8x 4K)', 'Maximum detail - needs a strong GPU'),
    ])
    device: EnumProperty(name='Device', default='CPU', items=[
        ('CPU', 'CPU', 'Bake on the processor'),
        ('GPU', 'GPU', 'Bake on the graphics card (as set in Preferences > System)'),
    ])
    poly_budget: EnumProperty(name='Polygons', default='500000', items=[
        ('250000', '250k', ''), ('500000', '500k', ''), ('1000000', '1M', ''), ('2000000', '2M', ''), ('0', 'Unlimited', ''),
    ])
    project_id: StringProperty(default='')       # Verknuepfung: welches Online-Projekt gehoert zu dieser Datei
    project_name: StringProperty(default='')
    last_url: StringProperty(default='')


# --------------------------------------------------------------------------- Ablauf

def _redraw():
    wm = bpy.context.window_manager
    for w in wm.windows:
        for a in w.screen.areas:
            if a.type == 'VIEW_3D': a.tag_redraw()


def _run_job(cmd, cfg, row):
    """Hintergrund-Thread: Worker-Prozess verfolgen, danach hochladen."""
    try:
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags)
        JOB['proc'] = proc
        tail = []
        for raw in proc.stdout:
            line = raw.decode('utf-8', 'replace').rstrip()
            if line.startswith('DH_PROGRESS '):
                try:
                    d = json.loads(line[12:])
                    if d.get('step') != 'warn':
                        JOB['msg'] = d.get('msg', '')
                        if d.get('pct') is not None: JOB['pct'] = float(d['pct']) * 0.9      # 0..90 % = Bake
                except Exception: pass
            elif line.startswith('DH_RESULT '):
                try: JOB['stats'] = json.loads(line[10:])
                except Exception: pass
            elif line.startswith('DH_ERROR '):
                try: JOB['error'] = json.loads(line[9:]).get('error', 'Bake failed')
                except Exception: JOB['error'] = 'Bake failed'
            elif line:
                tail.append(line); tail[:] = tail[-12:]
        code = proc.wait(); JOB['proc'] = None
        if JOB['cancel']:
            JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
        if code != 0 or JOB['stats'] is None:
            JOB['state'] = 'error'
            if not JOB['error']: JOB['error'] = (tail[-1] if tail else 'Bake process failed (exit %s)' % code)
            return
        gz = cfg['out'] + '.gz'
        data = open(gz, 'rb').read(); mb = len(data) / 1048576.0; JOB['mb'] = mb
        if mb > 500:
            JOB['state'] = 'error'; JOB['error'] = 'File %.0f MB > 500 MB (server limit). Use a smaller polygon budget / quality.' % mb; return
        JOB['state'] = 'upload'; JOB['pct'] = 92.0; JOB['msg'] = 'Uploading (%.1f MB) ...' % mb
        err = storage_upload(row['file_path'], data)
        if err: JOB['state'] = 'error'; JOB['error'] = 'Upload failed: ' + err; return
        JOB['pct'] = 98.0; JOB['msg'] = 'Writing project data ...'
        err = upsert_project(row)
        if err: JOB['state'] = 'error'; JOB['error'] = 'Model uploaded, but writing the project failed: ' + err; return
        JOB['url'] = VIEWER_BASE + '?p=' + row['id']
        JOB['pct'] = 100.0; JOB['msg'] = 'Published (%.1f MB)' % mb; JOB['state'] = 'done'
    except Exception as e:
        JOB['state'] = 'error'; JOB['error'] = str(e)
    finally:
        try: shutil.rmtree(JOB['work'], ignore_errors=True)
        except Exception: pass


class DH_OT_refresh(bpy.types.Operator):
    bl_idname = 'dreihoch.refresh'; bl_label = 'Refresh project list'
    bl_description = 'Load the project list from the Dreihoch server'

    def execute(self, context):
        global _projects
        rows, err = fetch_projects()
        if err:
            self.report({'ERROR'}, 'Server not reachable: ' + err); return {'CANCELLED'}
        _projects = rows or []
        s = context.scene.dreihoch
        if s.project_id and any(p['id'] == s.project_id for p in _projects):
            try: s.target = s.project_id
            except Exception: pass
        self.report({'INFO'}, '%d projects' % len(_projects))
        return {'FINISHED'}


class DH_OT_publish(bpy.types.Operator):
    bl_idname = 'dreihoch.publish'; bl_label = 'Bake & Publish'
    bl_description = 'Bake the lighting with Cycles in the background, then upload the model to the Dreihoch Metaverse'
    _timer = None

    def execute(self, context):
        if JOB['state'] in ('bake', 'upload'):
            self.report({'WARNING'}, 'A bake is already running'); return {'CANCELLED'}
        s = context.scene.dreihoch
        settings = {}
        if s.target == NEW_ID:
            name = s.new_name.strip()
            if not name:
                self.report({'ERROR'}, 'Please enter a project name'); return {'CANCELLED'}
            pid = str(uuid.uuid4()); version = 1
        else:
            pid = s.target
            rows, err = fetch_projects()                     # frische Version/Settings holen
            if err:
                self.report({'ERROR'}, 'Server not reachable: ' + err); return {'CANCELLED'}
            p = next((x for x in rows if x['id'] == pid), None)
            if p is None:
                self.report({'ERROR'}, 'Project no longer exists on the server - refresh the list'); return {'CANCELLED'}
            name = p['name']; version = int(p.get('version') or 1) + 1
            if isinstance(p.get('settings'), dict): settings = dict(p['settings'])
        cam = capture_camera(context)
        if cam: settings['start_camera'] = cam

        work = tempfile.mkdtemp(prefix='dreihoch_bake_')
        blend = os.path.join(work, 'scene.blend')
        try:
            bpy.ops.wm.save_as_mainfile(filepath=blend, copy=True, check_existing=False)   # Kopie inkl. ungespeicherter Aenderungen
        except Exception as e:
            shutil.rmtree(work, ignore_errors=True)
            self.report({'ERROR'}, 'Could not save a working copy: %s' % e); return {'CANCELLED'}
        cfg = dict(QUALITY[s.quality])
        cfg.update({'out': os.path.join(work, 'model.glb'), 'work_dir': work, 'device': s.device,
                    'poly_budget': int(s.poly_budget)})
        cfg_path = os.path.join(work, 'config.json')
        json.dump(cfg, open(cfg_path, 'w', encoding='utf-8'))
        worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bake_worker.py')
        cmd = [bpy.app.binary_path, '-b', blend, '--python', worker, '--', cfg_path]
        path = 'projects/%s/model.glb.gz' % pid
        row = {'id': pid, 'name': name, 'type': 'rhino', 'file_path': path,
               'file_name': os.path.basename(bpy.data.filepath or 'blender.blend'), 'has_2d_scan': False,
               'version': version, 'settings': settings}
        JOB.update({'state': 'bake', 'pct': 0.0, 'msg': 'Starting background Blender ...', 'url': '', 'error': '', 'mb': 0.0,
                    'pid': pid, 'name': name, 'stats': None, 'cancel': False, 'work': work, 't0': time.time()})
        threading.Thread(target=_run_job, args=(cmd, cfg, row), daemon=True).start()
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.4, window=context.window)
        wm.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER': return {'PASS_THROUGH'}
        _redraw()
        if JOB['state'] in ('bake', 'upload'): return {'PASS_THROUGH'}
        context.window_manager.event_timer_remove(self._timer); self._timer = None
        if JOB['state'] == 'done':
            s = context.scene.dreihoch
            s.project_id = JOB['pid']; s.project_name = JOB['name']; s.last_url = JOB['url']
            global _projects
            if not any(p['id'] == JOB['pid'] for p in _projects):
                _projects.insert(0, {'id': JOB['pid'], 'name': JOB['name'], 'version': 1})
            try: s.target = JOB['pid']
            except Exception: pass
            try: context.window_manager.clipboard = JOB['url']
            except Exception: pass
            self.report({'INFO'}, 'Published: ' + JOB['url'])
        elif JOB['state'] == 'error':
            self.report({'ERROR'}, JOB['error'])
        return {'FINISHED'}


class DH_OT_cancel(bpy.types.Operator):
    bl_idname = 'dreihoch.cancel'; bl_label = 'Cancel'
    bl_description = 'Stop the running bake'

    def execute(self, context):
        JOB['cancel'] = True
        p = JOB.get('proc')
        if p is not None:
            try: p.terminate()
            except Exception: pass
        return {'FINISHED'}


class DH_OT_unlink(bpy.types.Operator):
    bl_idname = 'dreihoch.unlink'; bl_label = 'Unlink'
    bl_description = 'Forget which online project belongs to this file (the online project is not deleted)'

    def execute(self, context):
        s = context.scene.dreihoch
        s.project_id = ''; s.project_name = ''; s.last_url = ''
        try: s.target = NEW_ID
        except Exception: pass
        return {'FINISHED'}


# ----------------------------------------------------------------------------- Panel

class DH_PT_panel(bpy.types.Panel):
    bl_label = 'Dreihoch Metaverse'
    bl_idname = 'DH_PT_panel'
    bl_space_type = 'VIEW_3D'; bl_region_type = 'UI'; bl_category = 'Dreihoch'

    def draw_header_preset(self, context):
        self.layout.label(text='v' + ADDON_VERSION)

    def draw(self, context):
        lay = self.layout; s = context.scene.dreihoch
        running = JOB['state'] in ('bake', 'upload')

        box = lay.box(); col = box.column(align=True); col.enabled = not running
        row = col.row(align=True)
        row.prop(s, 'target', text='')
        row.operator('dreihoch.refresh', text='', icon='FILE_REFRESH')
        if s.target == NEW_ID:
            col.prop(s, 'new_name', text='', icon='ADD')
        else:
            col.label(text='Replaces the model of this project', icon='INFO')
        if s.project_id:
            r = box.row(align=True)
            r.label(text='Linked: ' + (s.project_name or '?'), icon='LINKED')
            r.operator('dreihoch.unlink', text='', icon='X')

        box = lay.box(); col = box.column(align=True); col.enabled = not running
        col.use_property_split = True; col.use_property_decorate = False
        col.prop(s, 'quality'); col.prop(s, 'device'); col.prop(s, 'poly_budget')
        sub = box.column(align=True); sub.scale_y = 0.75; sub.active = False
        sub.label(text='Exports everything that renders', icon='RESTRICT_RENDER_OFF')
        sub.label(text='Start view = this viewport', icon='VIEW_CAMERA')

        if running:
            col = lay.column(align=True)
            el = int(time.time() - JOB['t0'])
            try: col.progress(factor=max(0.0, min(1.0, JOB['pct'] / 100.0)), type='BAR', text='%d %%  -  %d:%02d' % (JOB['pct'], el // 60, el % 60))
            except Exception: col.label(text='%d %%' % JOB['pct'])
            col.label(text=JOB['msg'])
            lay.operator('dreihoch.cancel', icon='CANCEL')
        else:
            r = lay.row(); r.scale_y = 1.6
            r.operator('dreihoch.publish', icon='RENDER_STILL')
            if JOB['state'] == 'error':
                b = lay.box(); b.alert = True
                b.label(text='Failed', icon='ERROR')
                for chunk in _wrap(JOB['error'], 44): b.label(text=chunk)
            elif JOB['state'] == 'cancelled':
                lay.label(text='Cancelled', icon='CANCEL')
            elif JOB['state'] == 'done':
                st = JOB['stats'] or {}
                b = lay.box()
                b.label(text=JOB['msg'], icon='CHECKMARK')
                b.label(text='%s tris  -  %s draw calls  -  %d s' % ('{:,}'.format(st.get('tris', 0)), st.get('draw_calls', '?'), int(st.get('total_s', 0))))
        url = JOB['url'] or s.last_url
        if url and not running:
            lay.operator('wm.url_open', text='Open in browser', icon='URL').url = url


def _wrap(text, n):
    words = str(text).split(); out = []; cur = ''
    for w in words:
        if len(cur) + len(w) + 1 > n and cur: out.append(cur); cur = w
        else: cur = (cur + ' ' + w).strip()
    if cur: out.append(cur)
    return out[:6]


CLASSES = (DH_Props, DH_OT_refresh, DH_OT_publish, DH_OT_cancel, DH_OT_unlink, DH_PT_panel)


def _load_projects_async():
    """Projektliste beim Start im Hintergrund holen (nie die Oberflaeche blockieren)."""
    def work():
        global _projects
        rows, err = fetch_projects()
        if not err and rows is not None: _projects = rows
    threading.Thread(target=work, daemon=True).start()


def register():
    for c in CLASSES: bpy.utils.register_class(c)
    bpy.types.Scene.dreihoch = PointerProperty(type=DH_Props)
    _load_projects_async()


def unregister():
    del bpy.types.Scene.dreihoch
    for c in reversed(CLASSES): bpy.utils.unregister_class(c)


if __name__ == '__main__':
    register()
