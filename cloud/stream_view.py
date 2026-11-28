# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Stream ueber den Blender-VIEWPORT (laeuft in Blender MIT Fenster, auf der Cloud-GPU).

    blender --factory-startup --python stream_view.py -- <port> <scene.blend> <breite> <hoehe>

Anders als stream_worker.py (ein kompletter Rendervorgang je Bild, nicht abbrechbar) laeuft hier der
3D-Viewport im Render-Modus, genau wie lokal am Rechner: die Cycles-Sitzung bleibt bestehen, jede neue
Kamera-Lage bricht das laufende Bild sofort ab und zeigt sofort ein erstes, grobes Bild, das sich im
Stand verfeinert. Das Fenster liegt auf einem unsichtbaren Bildschirm; stream_app.py filmt diesen
Bildschirm ab und schickt die Bilder an den Browser. Dieses Skript stellt nur die Szene ein und setzt
die Kamera-Lagen, die der Browser schickt. Die Szene selbst bleibt unveraendert.
"""
import bpy, sys, json, socket, select, time, math, traceback
from mathutils import Matrix, Vector

ARGS = sys.argv[sys.argv.index('--') + 1:]
PORT, BLEND, WIN_W, WIN_H = int(ARGS[0]), ARGS[1], int(ARGS[2]), int(ARGS[3])
SAMPLES = 256                 # so weit verfeinert sich das Standbild

sock = socket.create_connection(('127.0.0.1', PORT))
sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
_buf = b''
S = {'phase': 0, 'rv': None, 'area': None, 'pose': None}


def send(obj):
    try: sock.sendall((json.dumps(obj) + '\n').encode('utf-8'))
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


def pump():
    """Laeuft ~100-mal je Sekunde: Kamera-Lagen aus dem Browser uebernehmen."""
    try:
        latest = None
        for m in poll():
            t = m.get('t')
            if t == 'quit': quit_blender(); return None
            if t == 'pose': latest = {k: float(m[k]) for k in ('x', 'y', 'z', 'yaw', 'pitch')}
        if latest is not None and S['rv'] is not None:
            S['pose'] = latest
            S['rv'].view_matrix = pose_matrix(latest).inverted()
    except Exception:
        print('[view] pump:', traceback.format_exc()[-400:], flush=True)
    return 0.01


def _step():
    ph = S['phase']; win, area, region = view()
    if ph == 0:
        if not area: raise RuntimeError('no 3D viewport')
        sc = win.scene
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
        S['phase'] = 1; return 0.4
    if ph == 1:
        sc = win.scene; space = area.spaces.active; rv = space.region_3d
        cam = sc.camera
        base = cam.matrix_world.copy() if cam is not None else Matrix.Translation((0.0, -6.0, 1.6)) @ Matrix.Rotation(math.radians(90), 4, 'X')
        # Bildwinkel der Szenen-Kamera nachbilden. Der Viewport rechnet mit doppelter Sensorbreite (Zoom 2):
        # tan(halber Winkel der laengeren Kante) = 36 / lens.
        large = 0.58
        if cam is not None and cam.data.type == 'PERSP':
            d = cam.data; a = region.width / float(region.height)
            if d.sensor_fit == 'VERTICAL': tv = d.sensor_height / (2.0 * d.lens); th = tv * a
            elif d.sensor_fit == 'HORIZONTAL' or a >= 1.0: th = d.sensor_width / (2.0 * d.lens); tv = th / a
            else: tv = d.sensor_width / (2.0 * d.lens); th = tv * a
            large = max(th, tv)
            space.clip_start = d.clip_start; space.clip_end = d.clip_end
        space.lens = max(1.0, min(250.0, 36.0 / large))
        rv.view_perspective = 'PERSP'; rv.view_matrix = base.inverted()
        try: space.overlay.show_overlays = False
        except Exception: pass
        try: space.show_gizmo = False
        except Exception: pass
        space.shading.type = 'RENDERED'
        S['rv'] = rv; S['area'] = area
        f = (base.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
        pose = {'x': base.translation.x, 'y': base.translation.y, 'z': base.translation.z,
                'yaw': math.atan2(f.y, f.x), 'pitch': math.asin(max(-1.0, min(1.0, f.z)))}
        S['pose'] = pose
        send({'t': 'ready', 'pose': pose, 'gpu': S.get('gpu'), 'mode': 'viewport', 'w': region.width, 'h': region.height})
        send({'t': 'status', 'msg': 'Loading ray tracing (first image takes a moment) ...'})
        print('[view] viewport %dx%d rendered, lens %.1f, %s' % (region.width, region.height, space.lens, S.get('gpu')), flush=True)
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
