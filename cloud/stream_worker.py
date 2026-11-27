# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Stream-Worker (laeuft IN Blender auf der Cloud-GPU).

    blender -b scene.blend --python stream_worker.py -- <port>

Die Szene bleibt unveraendert: Cycles rendert sie so, wie sie ist. Der Worker verbindet sich mit
dem lokalen Relay (stream_app.py), nimmt Kamera-Posen entgegen und schickt JPEG-Bilder zurueck:
  - waehrend der Bewegung: kleines, schnelles Bild (wenige Samples + Denoiser)
  - sobald die Kamera steht: erst eine schnelle Vorschau, dann das Endbild in mehreren kurzen
    Durchgaengen (je anderer Seed). Der Browser mittelt die Durchgaenge. So blockiert kein
    einzelner Rendervorgang lange, und eine neue Eingabe wird nach spaetestens ~0,5 s bedient.

Ueberrand: jedes Bild wird mit etwas groesserem Blickwinkel gerendert, als der Bildschirm zeigt. Kleine
Drehungen (Handy in der Hand, Maus) verschiebt der Browser sofort selbst im vorhandenen Bild und fragt
erst bei groesserer Abweichung ein neues an. So kann das Endbild fertig rechnen, obwohl sich der Blick
leicht bewegt. Jedes Bild traegt dafuer seine Blickrichtung (yaw, pitch) und seine Bildwinkel mit:
th/tv = halber Tangens des Bildschirm-Ausschnitts, oth/otv = des ganzen gerenderten Bildes.
"""
import bpy, sys, os, json, socket, select, time, math
from mathutils import Matrix, Vector

PORT = int(sys.argv[sys.argv.index('--') + 1])
OUT = os.path.join('/dev/shm' if os.path.isdir('/dev/shm') else os.environ.get('TMPDIR', '/tmp'), 'dh_frame.jpg')
MOVE = (480, 4)          # (Bildhoehe, Samples) in Bewegung. Gemessen (L40S): jeder Rendervorgang kostet ~70 ms fest,
                         # 360p/4 = 96 ms, 540p/4 = 123 ms, 720p/4 = 159 ms -> Aufloesung ist fast gratis, Tempo kaum zu holen
PREVIEW = (720, 24)      # erste Stufe im Stand
FINAL_H = 1080           # Endbild: Hoehe ...
FINAL_SPP = 256          # ... und Samples insgesamt, verteilt auf Durchgaenge von je etwa
PASS_BUDGET = 0.5        # ... so vielen Sekunden
MAX_PASSES = 16
LEVELS = 2
MARGIN_MOVE = (math.radians(9.0), math.radians(7.0))     # Ueberrand (waagerecht, senkrecht) in Bewegung: gross, kostet dort kaum Zeit
MARGIN_STILL = (math.radians(4.0), math.radians(4.0))    # im Stand: klein, damit das Endbild nicht viel laenger rechnet (~1,5x Flaeche)
OPT = {}                                                 # Optik der Original-Kamera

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
    # OpenImageDenoise: der OptiX-Entrauscher laesst sich im Cloud-Container nicht anlegen
    # ("Failed to create OptiX denoiser"), das Rendern mit OptiX selbst geht.
    try: sc.cycles.denoiser = 'OPENIMAGEDENOISE'
    except Exception: pass
    try: sc.cycles.denoising_use_gpu = True
    except Exception: pass
    try: sc.cycles.denoising_prefilter = 'FAST'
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
    d = cam_data
    OPT.update(ok=(d.type == 'PERSP'), lens=float(d.lens), sw=float(d.sensor_width), sh=float(d.sensor_height), fit=d.sensor_fit,
               shift_x=float(d.shift_x), shift_y=float(d.shift_y))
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


def frame_view(cam, height, aspect, margin):
    """Bildgroesse und Kamera-Optik fuer ein Bild, dessen Bildschirm-Ausschnitt `height` Pixel hoch ist,
    plus Ueberrand `margin` (rad). Liefert (Breite, Hoehe, Bildwinkel fuer den Browser)."""
    h = int(height); w = int(round(h * aspect / 2.0)) * 2
    o = OPT
    if not o.get('ok'): return max(64, w), max(64, h), {}
    a = w / float(h)
    if o['fit'] == 'VERTICAL': large = o['sh'] / (2.0 * o['lens']); tv = large; th = tv * a
    else:
        large = o['sw'] / (2.0 * o['lens'])
        if o['fit'] == 'HORIZONTAL' or a >= 1.0: th = large; tv = th / a
        else: tv = large; th = tv * a
    oth = math.tan(min(1.45, math.atan(th) + margin[0])); otv = math.tan(min(1.45, math.atan(tv) + margin[1]))
    W = min(4096, max(64, int(round(w * oth / th / 2.0)) * 2)); H = min(4096, max(64, int(round(h * otv / tv / 2.0)) * 2))
    otv = oth * H / float(W)                                  # passend zu den ganzen Pixeln
    d = cam.data
    d.sensor_fit = 'HORIZONTAL'; d.sensor_width = o['sw']; d.lens = o['sw'] / (2.0 * oth)
    d.shift_x = o['shift_x'] * large / oth; d.shift_y = o['shift_y'] * large / oth      # Shift der Original-Kamera behalten
    return W, H, {'th': round(th, 5), 'tv': round(tv, 5), 'oth': round(oth, 5), 'otv': round(otv, 5)}


def render(sc, w, h, samples, seed=0):
    sc.render.resolution_x = int(w); sc.render.resolution_y = int(h)
    sc.cycles.samples = int(samples); sc.cycles.seed = int(seed)
    t = time.time()
    try:
        bpy.ops.render.render(write_still=True)
    except RuntimeError as e:
        # Entrauscher nicht verfuegbar -> erst ohne GPU-Entrauschen, dann ganz ohne weiterrendern
        if 'denois' not in str(e).lower(): raise
        print('[stream] denoiser failed, falling back:', str(e).strip()[:160], flush=True)
        if getattr(sc.cycles, 'denoising_use_gpu', False): sc.cycles.denoising_use_gpu = False
        else: sc.cycles.use_denoising = False
        try:
            bpy.ops.render.render(write_still=True)
        except RuntimeError as e2:
            if 'denois' not in str(e2).lower(): raise
            sc.cycles.use_denoising = False
            bpy.ops.render.render(write_still=True)
    with open(OUT, 'rb') as f: data = f.read()
    return data, time.time() - t


def main():
    sc, cam, pose, gpu = setup()
    aspect = 16.0 / 9.0
    send({'t': 'ready', 'pose': pose, 'lens': float(cam.data.lens), 'gpu': gpu})
    send({'t': 'status', 'msg': 'Loading ray tracing (first image takes a moment) ...'})
    dirty = True; first = True; here = {}
    stage = 0                 # 0 = Vorschau fehlt, 1 = Endbild wird gesammelt, 2 = fertig
    k = n_pass = pass_spp = 0; acc_ms = 0.0
    while True:
        waiting = (not dirty) and stage == 2
        for m in poll(0.25 if waiting else 0.0):
            t = m.get('t')
            if t == 'quit': return
            if t == 'pose':
                pose = {k2: float(m[k2]) for k2 in ('x', 'y', 'z', 'yaw', 'pitch')}; dirty = True
            elif t == 'aspect':
                a = max(0.4, min(3.5, float(m.get('a', aspect))))
                if abs(a - aspect) > 0.01: aspect = a; dirty = True
            elif t == 'bench':
                bench(sc, cam, pose, aspect); dirty = True
        if dirty:
            apply_pose(cam, pose); dirty = False; stage = 0
            here = {'yaw': round(pose['yaw'], 5), 'pitch': round(pose['pitch'], 5)}       # Blickrichtung dieses und der folgenden Bilder
            w, h, view = frame_view(cam, MOVE[0], aspect, MARGIN_MOVE)
            data, dt = render(sc, w, h, MOVE[1])
            send(dict(view, **here, t='frame', n=len(data), w=w, h=h, spp=MOVE[1], level=0, levels=LEVELS, ms=int(dt * 1000), first=first), data)
            if first: print('[stream] first frame after %.1fs (%s, denoise=%s, %dx%d)' % (dt, gpu, sc.cycles.use_denoising, w, h), flush=True)
            first = False
            continue
        if stage == 0:
            w, h, view = frame_view(cam, PREVIEW[0], aspect, MARGIN_STILL)
            data, dt = render(sc, w, h, PREVIEW[1])
            send(dict(view, **here, t='frame', n=len(data), w=w, h=h, spp=PREVIEW[1], level=1, levels=LEVELS, ms=int(dt * 1000)), data)
            # aus der Vorschau schaetzen, wie viele Samples in einen Durchgang passen
            per = max(1e-10, dt - 0.06) / float(PREVIEW[1] * w * h)                 # Sekunden je Sample und Pixel
            fw, fh, _ = frame_view(cam, FINAL_H, aspect, MARGIN_STILL)
            pass_spp = max(8, min(FINAL_SPP, int(PASS_BUDGET / (per * fw * fh))))
            n_pass = min(MAX_PASSES, int(math.ceil(FINAL_SPP / float(pass_spp))))
            pass_spp = int(math.ceil(FINAL_SPP / float(n_pass)))
            k = 0; acc_ms = 0.0; stage = 1
        elif stage == 1:
            k += 1
            w, h, view = frame_view(cam, FINAL_H, aspect, MARGIN_STILL)
            data, dt = render(sc, w, h, pass_spp, seed=k)
            acc_ms += dt; last = (k >= n_pass)
            send(dict(view, **here, t='frame', n=len(data), w=w, h=h, spp=min(FINAL_SPP, k * pass_spp), level=LEVELS if last else 1, levels=LEVELS,
                      ms=int(acc_ms * 1000), acc=k, of=n_pass), data)
            if last: stage = 2


def bench(sc, cam, pose, aspect):
    """Messung: was kostet ein Bewegungsbild in welcher Einstellung? (nur zum Abstimmen)"""
    res = []

    def run(label, h, spp, n=12):
        ts = []
        for i in range(n):
            p = dict(pose); p['yaw'] += 0.01 * (i + 1); apply_pose(cam, p)
            w2, h2, _ = frame_view(cam, h, aspect, (0.0, 0.0))
            ts.append(render(sc, w2, h2, spp)[1])
        ts.sort(); res.append('%s=%d' % (label, ts[len(ts) // 2] * 1000))
    c = sc.cycles
    run('360/4', 360, 4); run('360/1', 360, 1); run('540/4', 540, 4); run('540/2', 540, 2); run('720/4', 720, 4); run('720/8', 720, 8)
    mb = c.max_bounces; c.max_bounces = 3; run('360/4-b3', 360, 4); run('720/4-b3', 720, 4); c.max_bounces = mb
    c.use_denoising = False; run('360/4-nodn', 360, 4); run('720/4-nodn', 720, 4); run('360/16-nodn', 360, 16); c.use_denoising = True
    try:
        c.denoising_use_gpu = False; run('360/4-cpudn', 360, 4); c.denoising_use_gpu = True
    except Exception: pass
    q = sc.render.image_settings.quality; sc.render.image_settings.quality = 60; run('360/4-q60', 360, 4); sc.render.image_settings.quality = q
    send({'t': 'status', 'msg': 'BENCH ms: ' + '  '.join(res) + '  bounces=%d' % mb})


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
