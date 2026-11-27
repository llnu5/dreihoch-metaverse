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
    "version": (0, 7, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar (N) > Dreihoch",
    "description": "Bake lighting with Cycles and publish the scene to the Dreihoch Metaverse web viewer",
    "category": "Import-Export",
}

import bpy, bmesh, os, json, uuid, time, threading, subprocess, tempfile, shutil
import urllib.request, urllib.error, urllib.parse, http.client
from bpy.props import StringProperty, EnumProperty, PointerProperty, BoolProperty

ADDON_VERSION = '0.7'   # bei jeder Aenderung erhoehen -> im Panel sichtbar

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
       'pid': '', 'name': '', 'stats': None, 'cancel': False, 'work': '', 't0': 0.0, 'where': 'local'}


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


def storage_delete(path):
    _, err = _request(STORAGE_BASE + '/models/' + path, 'DELETE', timeout=60)
    return err


def storage_upload_file(path, filepath, content_type, on_progress, should_cancel):
    """Grosse Datei in Stuecken hochladen -> Fortschritt sichtbar, abbrechbar."""
    u = urllib.parse.urlparse(STORAGE_BASE + '/models/' + path)
    size = os.path.getsize(filepath)
    conn = http.client.HTTPSConnection(u.netloc, timeout=900)
    try:
        conn.putrequest('POST', u.path)
        for k, v in (('apikey', SUPABASE_KEY), ('Authorization', 'Bearer ' + SUPABASE_KEY), ('x-upsert', 'true'),
                     ('Content-Type', content_type), ('Content-Length', str(size))):
            conn.putheader(k, v)
        conn.endheaders()
        sent = 0
        with open(filepath, 'rb') as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk: break
                if should_cancel(): return 'cancelled'
                conn.send(chunk); sent += len(chunk); on_progress(sent, size)
        resp = conn.getresponse(); body = resp.read()
        if resp.status >= 300: return '%s %s' % (resp.status, body.decode('utf-8', 'replace')[:300])
        return None
    except Exception as e:
        return str(e)
    finally:
        conn.close()


# ----------------------------------------------------------------------------- Cloud
# Cloud-Bake (Modal, siehe cloud/modal_app.py): Szene hochladen, auf gemieteter GPU backen lassen.
# URL + Token stehen in den Addon-Einstellungen (nicht im Code - das Repo ist oeffentlich).

CLOUD_FILE = os.path.join(os.path.expanduser('~'), '.dreihoch_cloud.json')


def cloud_settings():
    """URL + Token: zuerst Addon-Einstellungen, sonst ~/.dreihoch_cloud.json. Die Datei ist die
    Absicherung, weil Blender die Einstellungen eines Addons beim Deaktivieren/Aktualisieren loescht."""
    url = tok = ''
    try:
        pr = bpy.context.preferences.addons[__name__].preferences
        url, tok = (pr.cloud_url or '').strip().rstrip('/'), (pr.cloud_token or '').strip()
    except Exception:
        pass
    if not (url and tok):
        try:
            d = json.load(open(CLOUD_FILE, 'r', encoding='utf-8'))
            url = url or (d.get('url') or '').strip().rstrip('/'); tok = tok or (d.get('token') or '').strip()
        except Exception:
            pass
    return url, tok


def cloud_request(base, token, path, method='GET', body=None, timeout=90):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={'X-DH-Token': token, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8')), None
    except urllib.error.HTTPError as e:
        try: return None, '%s %s' % (e.code, e.read().decode('utf-8', 'replace')[:200])
        except Exception: return None, str(e)
    except Exception as e:
        return None, str(e)


MODAL_USAGE_URL = 'https://modal.com/settings/usage'      # Verbrauch, Guthaben, Aufladen, Budget
CLOUD_INFO = {'data': None, 'error': '', 'at': 0.0, 'busy': False}


def refresh_cloud_info(force=False):
    """Monatskosten bei Modal im Hintergrund holen (nie in draw() blockieren)."""
    base, token = cloud_settings()
    if not (base and token) or CLOUD_INFO['busy']: return
    if not force and time.time() - CLOUD_INFO['at'] < 300: return
    CLOUD_INFO['busy'] = True

    def work():
        try:
            d, err = cloud_request(base, token, '/billing', timeout=60)
            if err: CLOUD_INFO['error'] = err
            else: CLOUD_INFO['data'] = d; CLOUD_INFO['error'] = '' if d.get('ok') else (d.get('error') or 'no billing data')
        finally:
            CLOUD_INFO['at'] = time.time(); CLOUD_INFO['busy'] = False
            try: bpy.app.timers.register(lambda: (_redraw(), None)[1], first_interval=0.1)
            except Exception: pass
    threading.Thread(target=work, daemon=True).start()


def _on_device_change(self, context):
    if self.device == 'CLOUD': refresh_cloud_info()


def cloud_post_bytes(base, token, path, data, timeout=140):
    req = urllib.request.Request(base + path, data=data, method='POST',
                                 headers={'X-DH-Token': token, 'Content-Type': 'application/octet-stream'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8')), None
    except urllib.error.HTTPError as e:
        try: return None, '%s %s' % (e.code, e.read().decode('utf-8', 'replace')[:200])
        except Exception: return None, str(e)
    except Exception as e:
        return None, str(e)


def cloud_upload_scene(base, token, pid, version, filepath, on_progress, should_cancel):
    """.blend stueckweise in den Cloud-Speicher laden (jedes Stueck darf hoechstens 150 s dauern)."""
    size = os.path.getsize(filepath); url = '/scene/%s/%d' % (pid, version)
    _, err = cloud_request(base, token, url + '/begin', 'POST', {}, timeout=120)
    if err: return err
    CH = 6 * 1024 * 1024; off = 0
    with open(filepath, 'rb') as f:
        while off < size:
            if should_cancel(): return 'cancelled'
            data = f.read(CH); err = None
            for attempt in range(4):
                _, err = cloud_post_bytes(base, token, '%s/chunk?offset=%d' % (url, off), data)
                if not err: break
                if err.startswith('409'): return 'Upload was interrupted in the cloud - please start again (%s)' % err
                time.sleep(2 + attempt * 3)
            if err: return err
            off += len(data); on_progress(off, size)
    _, err = cloud_request(base, token, '%s/finish?size=%d' % (url, size), 'POST', {}, timeout=140)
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
    device: EnumProperty(name='Device', default='CPU', update=_on_device_change, items=[
        ('CPU', 'CPU', 'Bake on the processor'),
        ('GPU', 'GPU', 'Bake on the graphics card of this computer'),
        ('CLOUD', 'Cloud GPU', 'Upload the scene and bake on a rented GPU (billed per second). Blender stays free'),
    ])
    poly_budget: EnumProperty(name='Polygons', default='500000', items=[
        ('250000', '250k', ''), ('500000', '500k', ''), ('1000000', '1M', ''), ('2000000', '2M', ''), ('0', 'Unlimited', ''),
    ])
    render_mode: EnumProperty(name='Mode', default='BAKED', items=[
        ('BAKED', 'Baked', 'Bake the lighting into textures with Cycles. Opens instantly for visitors and runs on any device'),
        ('STREAM', 'Live stream', 'Nothing is baked: the original scene is uploaded and Blender renders it live on a cloud GPU for each '
                                  'visitor. Looks exactly like your render, but costs GPU time while someone is watching'),
    ])
    scene_mode: EnumProperty(name='Scene', default='INTERIOR', items=[
        ('INTERIOR', 'Interior', 'Rooms are found (room markers, or cameras and the current view). Texture resolution goes to what '
                                 'can be seen from inside, outside surfaces get almost none. One fixed reflection probe per room'),
        ('EXTERIOR', 'Exterior', 'Even texture resolution everywhere. One reflection probe that follows the camera'),
        ('BOTH', 'Both', 'Inside and outside matter: even texture resolution, reflection probe follows the camera'),
    ])
    project_id: StringProperty(default='')       # Verknuepfung: welches Online-Projekt gehoert zu dieser Datei
    project_name: StringProperty(default='')
    last_url: StringProperty(default='')


class DH_Preferences(bpy.types.AddonPreferences):
    bl_idname = __name__
    cloud_url: StringProperty(name='Cloud bake URL', description='Address of the Dreihoch cloud bake service (Modal)', default='')
    cloud_token: StringProperty(name='Cloud bake token', description='Access token of the cloud bake service', default='', subtype='PASSWORD')

    def draw(self, context):
        col = self.layout.column()
        col.label(text='Cloud bake (optional): bake on a rented GPU instead of this computer')
        col.prop(self, 'cloud_url'); col.prop(self, 'cloud_token')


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


def _run_cloud_job(binary, blend, cfg, row, base, token, jid):
    """Hintergrund-Thread: Texturen einpacken, Szene hochladen, Cloud-Bake starten und verfolgen."""
    tmp_path = 'tmp/%s/scene.blend' % jid
    uploaded = False
    try:
        # 1. externe Texturen/HDRI in die Kopie packen (die Cloud sieht Laufwerk G: nicht)
        JOB['msg'] = 'Packing textures ...'; JOB['pct'] = 1.0
        packed = os.path.join(JOB['work'], 'scene_packed.blend')
        expr = ("import bpy\n"
                "for op in (bpy.ops.file.pack_all, bpy.ops.file.pack_libraries):\n"
                "    try: op()\n"
                "    except Exception as e: print('pack:', e)\n"
                "bpy.ops.wm.save_as_mainfile(filepath=%r, compress=True, copy=True)\n" % packed)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        proc = subprocess.Popen([binary, '-b', '--factory-startup', blend, '--python-expr', expr],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags)
        JOB['proc'] = proc
        out = proc.communicate()[0].decode('utf-8', 'replace'); JOB['proc'] = None
        if JOB['cancel']: JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
        if not os.path.exists(packed):
            JOB['state'] = 'error'; JOB['error'] = 'Packing failed: ' + (out.strip().splitlines() or ['?'])[-1]; return
        try: os.remove(blend)
        except Exception: pass
        size = os.path.getsize(packed); mb = size / 1048576.0
        if mb > 500:
            JOB['state'] = 'error'; JOB['error'] = 'Scene with textures is %.0f MB > 500 MB (server limit). Reduce texture sizes.' % mb; return
        # 2. hochladen
        JOB['state'] = 'upload'

        def prog(sent, total):
            JOB['pct'] = 3.0 + 17.0 * sent / max(1, total)
            JOB['msg'] = 'Uploading scene  %d / %d MB' % (sent // 1048576, total // 1048576)
        err = storage_upload_file(tmp_path, packed, 'application/octet-stream', prog, lambda: JOB['cancel'])
        uploaded = True
        if err == 'cancelled' or JOB['cancel']: JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
        if err: JOB['state'] = 'error'; JOB['error'] = 'Scene upload failed: ' + err; return
        # 3. Cloud-Bake starten
        JOB['state'] = 'bake'; JOB['pct'] = 20.0; JOB['msg'] = 'Starting cloud GPU ...'
        _, err = cloud_request(base, token, '/start', 'POST',
                               {'job_id': jid, 'blend_path': tmp_path, 'cfg': cfg, 'row': row,
                                'api': {'url': SUPABASE_URL, 'key': SUPABASE_KEY}}, timeout=150)
        if err: JOB['state'] = 'error'; JOB['error'] = 'Could not start the cloud bake: ' + err; return
        uploaded = False                                   # ab jetzt raeumt die Cloud die Szene selbst weg
        # 4. verfolgen
        fails = 0
        while True:
            time.sleep(2.5)
            if JOB['cancel']:
                cloud_request(base, token, '/cancel/' + jid, 'POST'); storage_delete(tmp_path)
                JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
            st, err = cloud_request(base, token, '/status/' + jid)
            if err:
                fails += 1
                if fails > 40: JOB['state'] = 'error'; JOB['error'] = 'Lost connection to the cloud bake: ' + err; return
                continue
            fails = 0
            state = st.get('state')
            if state in ('queued', 'running'):
                JOB['pct'] = 20.0 + 0.79 * float(st.get('pct') or 0.0); JOB['msg'] = st.get('msg') or ''
            elif state == 'done':
                JOB['stats'] = st.get('stats'); JOB['mb'] = float(st.get('mb') or 0.0)
                JOB['url'] = VIEWER_BASE + '?p=' + row['id']
                JOB['pct'] = 100.0; JOB['msg'] = st.get('msg') or 'Published'; JOB['state'] = 'done'; return
            elif state == 'cancelled':
                JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
            else:
                JOB['state'] = 'error'; JOB['error'] = st.get('error') or 'Cloud bake failed'; return
    except Exception as e:
        JOB['state'] = 'error'; JOB['error'] = str(e)
    finally:
        if uploaded:
            try: storage_delete(tmp_path)
            except Exception: pass
        try: shutil.rmtree(JOB['work'], ignore_errors=True)
        except Exception: pass


def _run_stream_job(binary, blend, row, base, token):
    """Hintergrund-Thread fuer den Modus "Live stream": Texturen einpacken, Szene in die Cloud laden, Projekt eintragen."""
    try:
        JOB['msg'] = 'Packing textures ...'; JOB['pct'] = 1.0
        packed = os.path.join(JOB['work'], 'scene_packed.blend')
        expr = ("import bpy\n"
                "for op in (bpy.ops.file.pack_all, bpy.ops.file.pack_libraries):\n"
                "    try: op()\n"
                "    except Exception as e: print('pack:', e)\n"
                "bpy.ops.wm.save_as_mainfile(filepath=%r, compress=True, copy=True)\n" % packed)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        proc = subprocess.Popen([binary, '-b', '--factory-startup', blend, '--python-expr', expr],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags)
        JOB['proc'] = proc
        out = proc.communicate()[0].decode('utf-8', 'replace'); JOB['proc'] = None
        if JOB['cancel']: JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
        if not os.path.exists(packed):
            JOB['state'] = 'error'; JOB['error'] = 'Packing failed: ' + (out.strip().splitlines() or ['?'])[-1]; return
        try: os.remove(blend)
        except Exception: pass
        mb = os.path.getsize(packed) / 1048576.0; JOB['mb'] = mb
        JOB['state'] = 'upload'

        def prog(sent, total):
            JOB['pct'] = 4.0 + 92.0 * sent / max(1, total)
            JOB['msg'] = 'Uploading scene  %d / %d MB' % (sent // 1048576, total // 1048576)
        err = cloud_upload_scene(base, token, row['id'], int(row['version']), packed, prog, lambda: JOB['cancel'])
        if err == 'cancelled' or JOB['cancel']: JOB['state'] = 'cancelled'; JOB['msg'] = 'Cancelled'; return
        if err: JOB['state'] = 'error'; JOB['error'] = 'Scene upload failed: ' + err; return
        JOB['pct'] = 98.0; JOB['msg'] = 'Writing project data ...'
        err = upsert_project(row)
        if err: JOB['state'] = 'error'; JOB['error'] = 'Scene uploaded, but writing the project failed: ' + err; return
        JOB['url'] = WEB_BASE + 'stream.html?p=' + row['id']
        JOB['pct'] = 100.0; JOB['msg'] = 'Published as live stream (%.0f MB)' % mb; JOB['state'] = 'done'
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
        stream = (s.render_mode == 'STREAM')
        cloud = (s.device == 'CLOUD') or stream; base, token = cloud_settings()
        if cloud and not (base and token):
            self.report({'ERROR'}, 'Cloud bake is not set up yet (Preferences > Add-ons > Dreihoch)'); return {'CANCELLED'}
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
        # Startansicht als zusaetzlicher Standpunkt fuer die Raum-Erkennung (Viewer-Koordinaten -> Blender)
        seeds = [[cam['pos'][0], -cam['pos'][2], cam['pos'][1]]] if cam else []
        focus = {'scene_mode': s.scene_mode, 'seeds': seeds}
        cfg = dict(QUALITY[s.quality]); cfg.update(focus)
        cfg.update({'out': os.path.join(work, 'model.glb'), 'work_dir': work, 'device': s.device,
                    'poly_budget': int(s.poly_budget)})
        cfg_path = os.path.join(work, 'config.json')
        json.dump(cfg, open(cfg_path, 'w', encoding='utf-8'))
        worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bake_worker.py')
        cmd = [bpy.app.binary_path, '-b', blend, '--python', worker, '--', cfg_path]
        path = 'projects/%s/model.glb.gz' % pid
        if stream:
            path = 'modal:stream/%s_v%d.blend' % (pid, version)
        row = {'id': pid, 'name': name, 'type': 'stream' if stream else 'rhino', 'file_path': path,
               'file_name': os.path.basename(bpy.data.filepath or 'blender.blend'), 'has_2d_scan': False,
               'version': version, 'settings': settings}
        JOB.update({'state': 'bake', 'pct': 0.0, 'msg': 'Starting background Blender ...', 'url': '', 'error': '', 'mb': 0.0,
                    'pid': pid, 'name': name, 'stats': None, 'cancel': False, 'work': work, 't0': time.time(),
                    'where': 'stream' if stream else ('cloud' if cloud else 'local')})
        if stream:
            JOB['msg'] = 'Preparing the scene ...'
            threading.Thread(target=_run_stream_job, daemon=True, args=(bpy.app.binary_path, blend, row, base, token)).start()
        elif cloud:
            ccfg = dict(QUALITY[s.quality]); ccfg['poly_budget'] = int(s.poly_budget); ccfg.update(focus)
            threading.Thread(target=_run_cloud_job, daemon=True,
                             args=(bpy.app.binary_path, blend, ccfg, row, base, token, str(uuid.uuid4()))).start()
        else:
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
        if JOB.get('where') == 'cloud': refresh_cloud_info(force=True)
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


class DH_OT_cloud_refresh(bpy.types.Operator):
    bl_idname = 'dreihoch.cloud_refresh'; bl_label = 'Refresh cloud costs'
    bl_description = 'Load this month\'s Modal costs again'

    def execute(self, context):
        refresh_cloud_info(force=True)
        return {'FINISHED'}


class DH_OT_add_room(bpy.types.Operator):
    bl_idname = 'dreihoch.add_room'; bl_label = 'Add room marker'
    bl_description = ('Add a room marker at the 3D cursor and move it into the middle of a room. Markers define the rooms: '
                      'texture resolution goes to what can be seen from them, and each gets its own reflection probe. '
                      'Without markers, rooms are found automatically from the cameras')
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        from mathutils import Matrix
        H = 1.5                                            # Kugel = Augenhoehe, Ring = Boden
        me = bpy.data.meshes.new('DH_Room')
        bm = bmesh.new()
        bmesh.ops.create_icosphere(bm, subdivisions=2, radius=0.16)
        bmesh.ops.create_circle(bm, segments=40, radius=0.55, matrix=Matrix.Translation((0, 0, -H)))
        bmesh.ops.create_circle(bm, segments=24, radius=0.28, matrix=Matrix.Translation((0, 0, -H)))
        a = bm.verts.new((0, 0, -0.16)); b = bm.verts.new((0, 0, -H)); bm.edges.new((a, b))        # Stab
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):                                           # Kreuz am Boden
            p = bm.verts.new((dx * 0.28, dy * 0.28, -H)); q = bm.verts.new((dx * 0.75, dy * 0.75, -H)); bm.edges.new((p, q))
        bm.to_mesh(me); bm.free()
        ob = bpy.data.objects.new('DH_Room', me)
        ob['dh_room'] = True
        ob.hide_render = True                               # wird weder gerendert noch exportiert
        ob.display_type = 'WIRE'; ob.show_in_front = True; ob.show_name = True
        ob.color = (1.0, 0.72, 0.1, 1.0)
        c = context.scene.cursor.location
        ob.location = (c.x, c.y, c.z + H)                   # Cursor auf den Boden setzen -> Kugel auf Augenhoehe
        context.scene.collection.objects.link(ob)
        for o in context.view_layer.objects: o.select_set(False)
        ob.select_set(True); context.view_layer.objects.active = ob
        self.report({'INFO'}, 'Room marker added at the 3D cursor - move it into the middle of the room (G)')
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
        col.prop(s, 'render_mode')
        stream = (s.render_mode == 'STREAM')
        if stream:
            sub = box.column(align=True); sub.scale_y = 0.75; sub.active = False
            sub.label(text='Uploads the original scene', icon='EXPORT')
            sub.label(text='Blender renders it live in the cloud', icon='RENDER_ANIMATION')
            sub.label(text='Costs GPU time while someone watches', icon='TIME')
        else:
            col.prop(s, 'quality'); col.prop(s, 'device'); col.prop(s, 'poly_budget'); col.prop(s, 'scene_mode')
        if (not stream) and s.scene_mode == 'INTERIOR':
            n_rooms = sum(1 for o in context.scene.objects if o.get('dh_room'))
            rr = box.row(align=True)
            rr.label(text=('Rooms: %d marker%s' % (n_rooms, '' if n_rooms == 1 else 's')) if n_rooms else 'Rooms: automatic', icon='HOME')
            rr.operator('dreihoch.add_room', text='Add', icon='ADD')
        if not stream:
            sub = box.column(align=True); sub.scale_y = 0.75; sub.active = False
            sub.label(text='Exports everything that renders', icon='RESTRICT_RENDER_OFF')
            sub.label(text='Start view = this viewport', icon='VIEW_CAMERA')
        if (s.device == 'CLOUD' or stream) and not all(cloud_settings()):
            w = box.column(align=True); w.alert = True
            w.label(text='Cloud bake is not set up yet', icon='ERROR')
            w.label(text='Preferences > Add-ons > Dreihoch')
        elif s.device == 'CLOUD' or stream:
            # Hinweis: Modal liefert per API nur den Verbrauch, kein Restguthaben -> Link ins Dashboard
            cb = lay.box(); d = CLOUD_INFO['data'] or {}
            hr = cb.row(align=True)
            hr.label(text=('Streamed from Modal' if stream else 'Baked on Modal') + ('  -  ' + d['gpu'] if d.get('gpu') else ''), icon='WORLD')
            hr.operator('dreihoch.cloud_refresh', text='', icon='FILE_REFRESH')
            c2 = cb.column(align=True); c2.scale_y = 0.85
            if CLOUD_INFO['busy'] and not d:
                c2.label(text='Loading costs ...')
            elif d.get('ok'):
                c2.label(text='This month:  $%.2f used' % d.get('metered', 0.0))
                c2.label(text='From credits $%.2f  -  billed $%.2f' % (d.get('credits_used', 0.0), d.get('billed', 0.0)))
            elif CLOUD_INFO['error']:
                c2.label(text='Costs not available', icon='ERROR')
            else:
                c2.label(text='Costs not loaded yet')
            cb.operator('wm.url_open', text='Balance & top up', icon='URL').url = MODAL_USAGE_URL

        if running:
            col = lay.column(align=True)
            el = int(time.time() - JOB['t0'])
            try: col.progress(factor=max(0.0, min(1.0, JOB['pct'] / 100.0)), type='BAR', text='%d %%  -  %d:%02d' % (JOB['pct'], el // 60, el % 60))
            except Exception: col.label(text='%d %%' % JOB['pct'])
            col.label(text=JOB['msg'])
            lay.operator('dreihoch.cancel', icon='CANCEL')
        else:
            r = lay.row(); r.scale_y = 1.6
            r.operator('dreihoch.publish', text='Publish live stream' if stream else 'Bake & Publish', icon='RENDER_ANIMATION' if stream else 'RENDER_STILL')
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
                if st: b.label(text='%s tris  -  %s draw calls  -  %d s' % ('{:,}'.format(st.get('tris', 0)), st.get('draw_calls', '?'), int(st.get('total_s', 0))))
                if st.get('cloud_gpu'):
                    b.label(text='Cloud: %s (%s)  -  %d s billed' % (st.get('cloud_gpu'), (st.get('gpu') or 'GPU').split(':')[0], int(st.get('cloud_s', 0))))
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


CLASSES = (DH_Preferences, DH_Props, DH_OT_refresh, DH_OT_publish, DH_OT_cancel, DH_OT_cloud_refresh, DH_OT_add_room, DH_OT_unlink, DH_PT_panel)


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
