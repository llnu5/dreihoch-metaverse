# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Stream-Worker (laeuft IN Blender auf der Cloud-GPU).

    blender -b scene.blend --python stream_worker.py -- <port>

Die Szene bleibt unveraendert: Cycles rendert sie so, wie sie ist. Der Worker verbindet sich mit
dem lokalen Relay (stream_app.py), nimmt Kamera-Posen entgegen und schickt JPEG-Bilder zurueck:
  - waehrend der Bewegung: kleines, schnelles Bild (wenige Samples + Denoiser)
  - sobald die Kamera steht: in Stufen verfeinern bis zum sauberen Bild
"""
import bpy, sys, os, json, socket, select, time, math
from mathutils import Matrix, Vector

PORT = int(sys.argv[sys.argv.index('--') + 1])
OUT = os.path.join('/dev/shm' if os.path.isdir('/dev/shm') else os.environ.get('TMPDIR', '/tmp'), 'dh_frame.jpg')
MOVE = (360, 4)                                  # (Bildhoehe, Samples) in Bewegung
STILL = [(720, 24), (720, 96), (1080, 256)]      # Verfeinerungsstufen im Stand

sock = socket.create_connection(('127.0.0.1', PORT))
sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
_buf = b''


def send(obj, payload=None):
    data = (json.dumps(obj) + '\n').encode('utf-8')
    sock.sendall(data + payload if payload else data)


def poll(timeout):
    """Alle wartenden Nachrichten lesen (ohne zu blockieren, wenn timeout=0)."""
    global _buf
    out = []
    while True:
        r, _, _ = select.select([sock], [], [], timeout)
        if not r: break
        chunk = sock.recv(65536)
        if not chunk: out.append({'t': 'quit'}); break
        _buf += chunk; timeout = 0
    while b'\n' in _buf:
        line, _buf = _buf.split(b'\n', 1)
        if line.strip():
            try: out.append(json.loads(line.decode('utf-8')))
            except Exception: pass
    return out


def setup():
    sc = bpy.context.scene
    send({'t': 'status', 'msg': 'Preparing the scene ...'})
    sc.render.engine = 'CYCLES'
    gpu = 'CPU'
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
        print('[stream] gpu setup failed:', e, flush=True)
    sc.render.use_persistent_data = True          # Szene/BVH zwischen den Bildern behalten -> nur die Kamera aendert sich
    sc.cycles.use_adaptive_sampling = False
    sc.cycles.use_denoising = True
    try: sc.cycles.denoiser = 'OPTIX' if gpu == 'OPTIX' else 'OPENIMAGEDENOISE'
    except Exception: pass
    try: sc.cycles.denoising_use_gpu = True
    except Exception: pass
    r = sc.render
    r.use_compositing = False; r.use_sequencer = False; r.use_border = False; r.film_transparent = False
    r.resolution_percentage = 100; r.use_file_extension = False; r.filepath = OUT
    r.image_settings.file_format = 'JPEG'; r.image_settings.quality = 82; r.image_settings.color_mode = 'RGB'
    # eigene Kamera (Kopie der Szenen-Kamera), damit an der Szene nichts verstellt wird
    base = sc.camera
    cam_data = base.data.copy() if base is not None else bpy.data.cameras.new('DH_STREAM')
    cam = bpy.data.objects.new('DH_STREAM_CAM', cam_data); sc.collection.objects.link(cam)
    if base is not None: cam.matrix_world = base.matrix_world.copy()
    else: cam.location = (0.0, -6.0, 1.6); cam.rotation_euler = (math.radians(90), 0.0, 0.0)
    sc.camera = cam
    bpy.context.view_layer.update()
    f = (cam.matrix_world.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
    pose = {'x': cam.matrix_world.translation.x, 'y': cam.matrix_world.translation.y, 'z': cam.matrix_world.translation.z,
            'yaw': math.atan2(f.y, f.x), 'pitch': math.asin(max(-1.0, min(1.0, f.z)))}
    return sc, cam, pose, gpu


def apply_pose(cam, p):
    cy, sy, cp, sp = math.cos(p['yaw']), math.sin(p['yaw']), math.cos(p['pitch']), math.sin(p['pitch'])
    fwd = Vector((cp * cy, cp * sy, sp))
    z = -fwd                                              # Kamera schaut entlang -Z
    x = Vector((0.0, 0.0, 1.0)).cross(z)
    if x.length < 1e-6: x = Vector((1.0, 0.0, 0.0))
    x.normalize(); y = z.cross(x).normalized()
    m = Matrix(((x.x, y.x, z.x, p['x']), (x.y, y.y, z.y, p['y']), (x.z, y.z, z.z, p['z']), (0.0, 0.0, 0.0, 1.0)))
    cam.matrix_world = m


def render(sc, height, samples, aspect):
    h = int(height); w = int(round(h * aspect / 2.0)) * 2
    sc.render.resolution_x = max(64, w); sc.render.resolution_y = max(64, h)
    sc.cycles.samples = int(samples)
    t = time.time()
    bpy.ops.render.render(write_still=True)
    with open(OUT, 'rb') as f: data = f.read()
    return data, w, h, time.time() - t


def main():
    sc, cam, pose, gpu = setup()
    aspect = 16.0 / 9.0
    send({'t': 'ready', 'pose': pose, 'lens': float(cam.data.lens), 'gpu': gpu})
    send({'t': 'status', 'msg': 'Loading ray tracing (first image takes a moment) ...'})
    dirty = True; level = 0; first = True
    while True:
        waiting = (not dirty) and level >= len(STILL)
        for m in poll(0.25 if waiting else 0.0):
            t = m.get('t')
            if t == 'quit': return
            if t == 'pose':
                pose = {k: float(m[k]) for k in ('x', 'y', 'z', 'yaw', 'pitch')}; dirty = True
            elif t == 'aspect':
                a = max(0.4, min(3.5, float(m.get('a', aspect))))
                if abs(a - aspect) > 0.01: aspect = a; dirty = True
        if dirty:
            apply_pose(cam, pose); dirty = False; level = 0
            data, w, h, dt = render(sc, MOVE[0], MOVE[1], aspect)
            send({'t': 'frame', 'n': len(data), 'w': w, 'h': h, 'spp': MOVE[1], 'level': 0, 'levels': len(STILL), 'ms': int(dt * 1000), 'first': first}, data)
            first = False
            continue
        if level < len(STILL):
            hgt, spp = STILL[level]
            data, w, h, dt = render(sc, hgt, spp, aspect)
            level += 1
            send({'t': 'frame', 'n': len(data), 'w': w, 'h': h, 'spp': spp, 'level': level, 'levels': len(STILL), 'ms': int(dt * 1000)}, data)


try:
    main()
except Exception as e:
    import traceback
    traceback.print_exc()
    try: send({'t': 'error', 'msg': str(e)[:300]})
    except Exception: pass
finally:
    try: sock.close()
    except Exception: pass
