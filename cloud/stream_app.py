# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Blender-Streaming auf Modal.

Deploy:   modal deploy cloud/stream_app.py

Ein Besucher oeffnet stream.html?p=<Projekt>. Die Seite verbindet sich per WebSocket mit dieser
App; dafuer startet Modal eine GPU, laedt die ORIGINALE .blend des Projekts (unveraendert) und
Blender/Cycles rendert live, was der Besucher ansteuert. Bilder gehen als JPEG zurueck.

Kostenbremse:
  - nach IDLE_AFTER Sekunden ohne Eingabe laeuft ein Countdown, danach wird die Sitzung beendet
    und die GPU faehrt herunter. Weiter geht es erst, wenn der Besucher "Reconnect" drueckt.
  - eine Sitzung dauert hoechstens SESSION_MAX Sekunden
  - hoechstens MAX_VIEWERS Sitzungen gleichzeitig

Die .blend liegt im Modal-Volume "dreihoch-bake-cache" unter /stream/<projekt>_v<version>.blend
(hochgeladen vom Blender-Addon ueber die Token-geschuetzte API oder per "modal volume put").
Sie verlaesst das Modal-Konto nie, es wird kein Server-Schluessel gebraucht.
"""
import os
from pathlib import Path

import modal

BLENDER_VERSION = '5.1.2'
BLENDER_URL = 'https://download.blender.org/release/Blender%s/blender-%s-linux-x64.tar.xz' % (
    '.'.join(BLENDER_VERSION.split('.')[:2]), BLENDER_VERSION)
# RTX PRO 6000 (Blackwell): in Cycles/OptiX rund doppelt so schnell wie die L40S (Blender Open Data 4.5: ~15500 zu ~7800-9300)
# bei 1,55-fachem Preis. H100/H200/A100 sind fuer Cycles langsamer UND teurer (keine RT-Kerne).
# In Europa sind RTX PRO 6000 zeitweise knapp (Zuteilung > 1 min) -> Liste = Reihenfolge der Wahl, die L40S ist der Rueckfall.
# Am 2026-12-01 gab Modal 90 s lang weder RTX PRO 6000 noch L40S heraus, A10 und A100 aber nach 8-9 s. Mit der laengeren
# Liste kam jedes Mal nach 3-5 s eine Karte (mal RTX PRO 6000, mal L40S, mal A10). A10 (24 GB) und A100 sind fuer Cycles
# etwa halb so schnell wie die L40S - das Standbild braucht dann laenger, die Bewegung haengt ohnehin am Fenster, nicht an der Karte.
# (A100 nicht in der Liste: teurer als die L40S und fuer Cycles langsamer.)
# Achtung: jeder Kartentyp baut beim ALLERERSTEN Start seine Raytracing-Kernels (1-3 min, danach im Volume /cache/optix).
# Eine Sitzung muss dafuer bis zum ersten Bild durchlaufen - nach einem neuen Kartentyp also einmal selbst vorwaermen.
GPU = [g.strip() for g in os.environ.get('DH_GPU', 'RTX-PRO-6000,L40S,A10').split(',') if g.strip()]
SUPABASE_URL = 'https://static.63.89.13.49.clients.your-server.de'
# oeffentlicher (anon) Schluessel - derselbe wie im Viewer, nur zum Lesen der Projektzeile
SUPABASE_ANON = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzkyNDA2NDM4LCJleHAiOjE5NTAwODY0Mzh9.Muyz13I6F-ZRs3Waez3lGAEqtBjM41QZhumgr5A-CSY'

VERSION = '65'         # wird im Browser neben der Seiten-Version angezeigt - bei jeder Aenderung an der Cloud hochzaehlen
IDLE_AFTER = 30        # Sekunden ohne Eingabe, bis der Countdown erscheint
COUNTDOWN = 30         # Sekunden Countdown, danach wird beendet
SESSION_MAX = 20 * 60  # laengste Sitzung
MAX_VIEWERS = 4        # gleichzeitig laufende GPUs
# Standort: am 2026-11-27 getestet - mit region='eu' teilt Modal zeitweise GAR KEINE GPU zu (150 s gewartet,
# L40S wie RTX PRO 6000, auch mit Rueckfall-Liste), ohne Vorgabe startet sie in 2-3 s (landet meist in us-east).
# Deshalb Standort frei; mit DH_REGION=eu beim Deploy laesst sich Europa erzwingen (Aufschlag 1,15x).
# routing_region (Datenverkehr ueber Dublin, kostenlos) laesst sich nur beim ERSTEN Deploy einer Funktion
# setzen - zum Aendern die Funktion umbenennen (das aendert die Adresse in config.js).
# 2026-12-01: ohne Vorgabe landete eine Karte in Japan (ap-northeast, 350 ms Laufzeit). Deshalb Europa ODER USA
# (zusammen genug Karten: im Test 2-4 s bis zur Zuteilung; Aufschlag 1,15x). DH_REGION= leer hebt die Vorgabe auf.
REGION = [r.strip() for r in os.environ.get('DH_REGION', 'eu,us').split(',') if r.strip()] or None
ROUTING = 'eu-west'

HERE = Path(__file__).resolve().parent
app = modal.App('dreihoch-stream')
cache = modal.Volume.from_name('dreihoch-bake-cache', create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version='3.11')
    .apt_install('wget', 'xz-utils', 'xorg', 'libxkbcommon0', 'libgl1', 'libegl1', 'libsm6', 'libgomp1')
    .run_commands(
        'wget -q %s -O /tmp/blender.tar.xz' % BLENDER_URL,
        'mkdir -p /opt/blender && tar -xf /tmp/blender.tar.xz -C /opt/blender --strip-components=1',
        'rm /tmp/blender.tar.xz',
    )
    .pip_install('fastapi[standard]')
    .add_local_file(str(HERE / 'stream_worker.py'), '/opt/dreihoch/stream_worker.py')
)


@app.function(image=image, gpu=GPU, cpu=4.0, memory=24576, timeout=SESSION_MAX + 300, scaledown_window=5,
              max_containers=MAX_VIEWERS, volumes={'/cache': cache}, region=REGION, routing_region=ROUTING)
@modal.asgi_app()
def live():
    import asyncio, json, shutil, time, urllib.request
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect

    web = FastAPI(title='Dreihoch Stream')

    def gpu_name():
        try:
            import subprocess
            out = subprocess.check_output(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'], timeout=10).decode().strip()
            return out.splitlines()[0].replace('NVIDIA ', '') if out else '?'
        except Exception:
            return '?'

    def get_project(pid):
        h = {'apikey': SUPABASE_ANON, 'Authorization': 'Bearer ' + SUPABASE_ANON}
        url = SUPABASE_URL + '/rest/v1/projects?id=eq.%s&select=id,name,type,file_path,version' % pid
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
            rows = json.loads(r.read().decode('utf-8'))
        return rows[0] if rows else None

    def find_scene(row):
        """.blend des Projekts im Volume suchen (das Volume vorher neu einlesen: ein anderer
        Container kann gerade eine neue Version hochgeladen haben)."""
        try: cache.reload()
        except Exception as e: print('[stream] volume reload:', e)
        path = '/cache/stream/%s_v%s.blend' % (row['id'], row.get('version') or 1)
        return path if os.path.exists(path) else None

    @web.websocket('/ws')
    async def ws(sock: WebSocket, p: str = ''):
        await sock.accept()
        loop = asyncio.get_running_loop()
        proc = server = None
        t_start = time.time()

        async def say(msg, **kw):
            await sock.send_text(json.dumps(dict(t='status', msg=msg, **kw)))

        try:
            name = await loop.run_in_executor(None, gpu_name)
            await say('Cloud GPU is up (%s) ...' % name)
            print('[stream] gpu:', name, '| region:', os.environ.get('MODAL_REGION'), os.environ.get('MODAL_CLOUD_PROVIDER'))
            row = await loop.run_in_executor(None, get_project, p) if p else None
            if not row or row.get('type') != 'stream':
                await sock.send_text(json.dumps({'t': 'bye', 'reason': 'error', 'msg': 'This project cannot be streamed.'}))
                return
            await say('Loading scene ...')
            blend = await loop.run_in_executor(None, find_scene, row)
            if not blend:
                await sock.send_text(json.dumps({'t': 'bye', 'reason': 'error', 'msg': 'The scene file of this project is missing in the cloud.'}))
                return

            # Relay <-> Blender ueber einen lokalen Socket
            conn = loop.create_future()

            async def on_worker(reader, writer):
                if not conn.done(): conn.set_result((reader, writer))
            server = await asyncio.start_server(on_worker, '127.0.0.1', 0)
            port = server.sockets[0].getsockname()[1]
            os.makedirs('/cache/optix', exist_ok=True)
            await say('Starting Blender ...')
            proc = await asyncio.create_subprocess_exec(
                '/opt/blender/blender', '-b', blend, '--python', '/opt/dreihoch/stream_worker.py', '--', str(port),
                env=dict(os.environ, OPTIX_CACHE_PATH='/cache/optix'),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)

            async def drain():
                async for line in proc.stdout:
                    s = line.decode('utf-8', 'replace').rstrip()
                    if s and ('Error' in s or '[stream]' in s or 'Traceback' in s or 'rror:' in s): print(s)
            drainer = asyncio.create_task(drain())
            try:
                reader, writer = await asyncio.wait_for(conn, timeout=240)
            except asyncio.TimeoutError:
                await sock.send_text(json.dumps({'t': 'bye', 'reason': 'error', 'msg': 'Blender did not start.'}))
                return

            state = {'input': time.time(), 'idle': False, 'frames': 0}

            async def from_worker():
                while True:
                    line = await reader.readline()
                    if not line: return 'worker'
                    try: m = json.loads(line.decode('utf-8'))
                    except Exception: continue
                    if m.get('t') == 'ready': m['srv'] = VERSION + ' (f12)'
                    if m.get('t') == 'frame':
                        data = await reader.readexactly(int(m['n']))
                        if m.get('first'): state['input'] = time.time()        # die Wartezeit aufs erste Bild zaehlt nicht als Leerlauf
                        state['frames'] += 1
                        await sock.send_text(json.dumps(m))
                        for i in range(0, len(data), 1000000):                 # Modal: hoechstens 2 MiB je Nachricht
                            await sock.send_bytes(data[i:i + 1000000])
                    else:
                        await sock.send_text(json.dumps(m))
                        if m.get('t') == 'error': return 'worker'

            async def from_client():
                while True:
                    try: txt = await sock.receive_text()
                    except WebSocketDisconnect: return 'client'
                    try: m = json.loads(txt)
                    except Exception: continue
                    t = m.get('t')
                    if t in ('pose', 'stay', 'aspect'):
                        if t != 'aspect': state['input'] = time.time()
                        if t in ('pose', 'aspect'):
                            writer.write((json.dumps(m) + '\n').encode('utf-8')); await writer.drain()
                    elif t == 'quit': return 'client'

            async def watchdog():
                while True:
                    await asyncio.sleep(1.0)
                    now = time.time()
                    if now - t_start > SESSION_MAX: return 'limit'
                    if state['frames'] == 0: continue                          # laedt noch
                    idle = now - state['input']
                    if idle >= IDLE_AFTER:
                        left = int(round(COUNTDOWN - (idle - IDLE_AFTER)))
                        if left <= 0: return 'idle'
                        state['idle'] = True
                        await sock.send_text(json.dumps({'t': 'idle', 'left': left}))
                    elif state['idle']:
                        state['idle'] = False
                        await sock.send_text(json.dumps({'t': 'awake'}))

            tasks = [asyncio.create_task(c()) for c in (from_worker, from_client, watchdog)]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending: t.cancel()
            reason = next(iter(done)).result() if done else 'error'
            drainer.cancel()
            if reason != 'client':
                msg = {'idle': 'Stopped after inactivity.', 'limit': 'Session time limit reached.', 'worker': 'Blender stopped.'}.get(reason, '')
                try: await sock.send_text(json.dumps({'t': 'bye', 'reason': reason, 'msg': msg, 'seconds': int(time.time() - t_start)}))
                except Exception: pass
            print('[stream] session end: %s after %ds, %d frames' % (reason, time.time() - t_start, state['frames']))
        except WebSocketDisconnect:
            pass
        except Exception as e:
            print('[stream] error:', e)
            try: await sock.send_text(json.dumps({'t': 'bye', 'reason': 'error', 'msg': str(e)[:200]}))
            except Exception: pass
        finally:
            if proc is not None and proc.returncode is None:
                try: proc.kill()
                except Exception: pass
            if server is not None: server.close()
            try: await sock.close()
            except Exception: pass
            try: await loop.run_in_executor(None, cache.commit)               # OptiX-Kernel-Cache behalten
            except Exception: pass

    return web


# =====================================================================================================
#  Zweiter Weg: Stream ueber den Blender-VIEWPORT (wie lokal am Rechner)
#
#  Blender laeuft MIT Fenster auf einem unsichtbaren Bildschirm (Xvfb), der 3D-Viewport steht im
#  Render-Modus (Cycles auf der GPU). Die Cycles-Sitzung bleibt bestehen und jede neue Kamera-Lage bricht
#  das laufende Bild sofort ab - kein kompletter Rendervorgang je Bild wie in live(). ffmpeg filmt den
#  Bildschirm ab, jedes GEAENDERTE Bild geht als JPEG an den Browser.
#
#  Tempo (gemessen 2026-11-28, TAOAM, RTX PRO 6000): Cycles nimmt eine neue Kamera-Lage erst an, nachdem das vorige Bild
#  im Fenster gezeichnet wurde - die Bildrate ist etwa ein Drittel der Neuzeichnungen des Fensters. Mit GPU-Grafik
#  (VirtualGL) zeichnet das Fenster nur ~35-mal/s neu, egal wie gross (-> ~11 Bilder/s; die Grafik teilt sich die Karte mit
#  Cycles). Mit Software-Grafik haengt es an der Fenstergroesse: 1280x720 ~14, 960x540 ~19, 640x480 ~24 Bilder/s.
#  Viewport-Aufloesung (Pixelgroesse), Entrauscher, Takt der Kamera-Lagen und Objektanzahl aendern NICHTS daran.
#  Deshalb: kleines Fenster mit Software-Grafik fuer die Bewegung; das scharfe Standbild rendert stream_view.py extra.
# =====================================================================================================
VIEW_MARGIN_DEG = 3.2          # Ueberrand rund ums Bild: Spielraum, in dem der Browser kleine Drehungen selbst ausgleicht
VIEW_MOVE_PIXELS = 360000      # Groesse des Viewports (Bewegungsbild) - kleiner = mehr Bilder je Sekunde
VIEW_GPU_GRAPHICS = os.environ.get('DH_VIEW_GL', '') == 'gpu'      # Fenster ueber die GPU zeichnen (VirtualGL)? gemessen langsamer
VIEW_FPS = 30                  # so oft wird der Bildschirm abgegriffen
VIEW_JPEG_Q = 5                # ffmpeg -q:v (2 = beste Qualitaet ... 31)
VIEW_IN_FLIGHT = 6             # hoechstens so viele Bilder unterwegs, die der Browser noch nicht bestaetigt hat

VGL = ("URL=$(curl -s https://api.github.com/repos/VirtualGL/virtualgl/releases/latest | grep browser_download_url "
       "| grep '/virtualgl_.*amd64.deb' | head -1 | cut -d'\"' -f4) && echo VirtualGL: $URL && wget -q $URL -O /tmp/vgl.deb "
       "&& (dpkg -i /tmp/vgl.deb || apt-get -f install -y) && rm /tmp/vgl.deb")

view_image = (
    modal.Image.debian_slim(python_version='3.11')
    .apt_install('wget', 'xz-utils', 'xorg', 'xvfb', 'xauth', 'libgl1-mesa-dri', 'libglx-mesa0', 'mesa-utils', 'libegl1', 'libxkbcommon0',
                 'libgl1', 'libsm6', 'libgomp1', 'libxi6', 'libxxf86vm1', 'libxfixes3', 'libxrender1',
                 'curl', 'ca-certificates', 'libglu1-mesa', 'libxv1', 'libxtst6', 'ffmpeg')
    .run_commands(
        'wget -q %s -O /tmp/blender.tar.xz' % BLENDER_URL,
        'mkdir -p /opt/blender && tar -xf /tmp/blender.tar.xz -C /opt/blender --strip-components=1',
        'rm /tmp/blender.tar.xz',
        VGL,
    )
    .pip_install('fastapi[standard]')
    .add_local_file(str(HERE / 'stream_view.py'), '/opt/dreihoch/stream_view.py')
)


def view_app():
    import asyncio, collections, json, subprocess, time, urllib.request
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect

    web = FastAPI(title='Dreihoch Stream (viewport)')
    DISPLAY = ':99'

    def gpu_name():
        try:
            out = subprocess.check_output(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'], timeout=10).decode().strip()
            return out.splitlines()[0].replace('NVIDIA ', '') if out else '?'
        except Exception:
            return '?'

    def get_project(pid):
        h = {'apikey': SUPABASE_ANON, 'Authorization': 'Bearer ' + SUPABASE_ANON}
        url = SUPABASE_URL + '/rest/v1/projects?id=eq.%s&select=id,name,type,file_path,version' % pid
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
            rows = json.loads(r.read().decode('utf-8'))
        return rows[0] if rows else None

    def find_scene(row):
        try: cache.reload()
        except Exception as e: print('[view] volume reload:', e)
        path = '/cache/stream/%s_v%s.blend' % (row['id'], row.get('version') or 1)
        return path if os.path.exists(path) else None

    def gpu_graphics():
        """Zeichnet die Oberflaeche ueber die GPU (VirtualGL)? Sonst Software-Grafik - beides ist getestet."""
        try:
            out = subprocess.run(['/opt/VirtualGL/bin/vglrun', '-d', 'egl', 'glxinfo', '-B'], capture_output=True, text=True, timeout=15,
                                 env=dict(os.environ, DISPLAY=DISPLAY)).stdout
            return 'NVIDIA' in out
        except Exception:
            return False

    def screen_size(cw, ch):
        """Viewport (vw, vh) im Format des Besuchers mit etwa VIEW_MOVE_PIXELS Bildpunkten, und das Blender-Fenster (W, H)
        dazu. Blender-Fenster sind mindestens 640x480: im Hochformat ist das Fenster deshalb breiter als der Viewport-
        Ausschnitt, abgefilmt wird nur dessen Mitte (der Bildwinkel richtet sich im Hochformat nach der Hoehe)."""
        cw = max(240.0, min(4096.0, float(cw))); ch = max(240.0, min(4096.0, float(ch))); a = cw / ch
        vh = (min(cw * ch, float(VIEW_MOVE_PIXELS)) / a) ** 0.5
        if a >= 1.0: vh = max(480.0, vh)
        vw = max(240, int(vh * a / 2) * 2); vh = max(240, int(vh / 2) * 2)
        # Fenster etwas groesser als das Bild des Besuchers: Platz fuer den Ueberrand (Linse der Szene hier nur geschaetzt,
        # stream_view.py rechnet mit der echten und passt den Ausschnitt ins Fenster ein)
        import math
        th, tv = (0.58, 0.58 / a) if a >= 1.0 else (0.58 * a, 0.58); mg = math.radians(VIEW_MARGIN_DEG)
        gw = math.tan(math.atan(th) + mg) / th; gh = math.tan(math.atan(tv) + mg) / tv
        return max(640, int(vw * gw / 2) * 2), max(480, int(vh * gh / 2) * 2), vw, vh

    @web.websocket('/ws')
    async def ws(sock: WebSocket, p: str = ''):
        await sock.accept()
        loop = asyncio.get_running_loop()
        procs = []; server = None
        t_start = time.time()

        async def say(msg, **kw):
            await sock.send_text(json.dumps(dict(t='status', msg=msg, **kw)))

        async def bye(reason, msg):
            try: await sock.send_text(json.dumps({'t': 'bye', 'reason': reason, 'msg': msg, 'seconds': int(time.time() - t_start)}))
            except Exception: pass

        try:
            name = await loop.run_in_executor(None, gpu_name)
            await say('Cloud GPU is up (%s) ...' % name)
            row = await loop.run_in_executor(None, get_project, p) if p else None
            if not row or row.get('type') != 'stream':
                await bye('error', 'This project cannot be streamed.'); return
            await say('Loading scene ...')
            blend = await loop.run_in_executor(None, find_scene, row)
            if not blend:
                await bye('error', 'The scene file of this project is missing in the cloud.'); return

            # Der Browser meldet als Erstes die Groesse seines Fensters
            cw, ch = 1280, 720
            try:
                first = json.loads(await asyncio.wait_for(sock.receive_text(), timeout=3.0))
                if first.get('t') == 'aspect' and first.get('h'):
                    ch = float(first['h']); cw = float(first.get('w') or ch * float(first.get('a', 16 / 9)))
            except Exception:
                pass
            W, H, VW, VH = screen_size(cw, ch)
            X0 = int((W - VW) / 4) * 2; Y0 = int((H - VH) / 4) * 2          # abgefilmter Ausschnitt (Mitte des Fensters)

            # unsichtbarer Bildschirm
            for f in ('/tmp/.X99-lock', '/tmp/.X11-unix/X99'):
                try: os.remove(f)
                except Exception: pass
            procs.append(await asyncio.create_subprocess_exec('Xvfb', DISPLAY, '-screen', '0', '%dx%dx24' % (W, H), '-nolisten', 'tcp', '-ac',
                                                              stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL))
            for _ in range(60):
                if os.path.exists('/tmp/.X11-unix/X99'): break
                await asyncio.sleep(0.1)
            hw = (await loop.run_in_executor(None, gpu_graphics)) if VIEW_GPU_GRAPHICS else False
            print('[view] gpu: %s | window %dx%d, viewport %dx%d | graphics: %s | region: %s' % (name, W, H, VW, VH, 'gpu' if hw else 'software', os.environ.get('MODAL_REGION')))

            # Blender (mit Fenster) verbindet sich ueber einen lokalen Socket
            conn = loop.create_future()

            async def on_worker(reader, writer):
                if not conn.done(): conn.set_result((reader, writer))
            server = await asyncio.start_server(on_worker, '127.0.0.1', 0)
            port = server.sockets[0].getsockname()[1]
            os.makedirs('/cache/optix', exist_ok=True)
            await say('Starting Blender ...')
            cmd = (['/opt/VirtualGL/bin/vglrun', '-d', 'egl'] if hw else []) + [
                '/opt/blender/blender', '--factory-startup', '--gpu-backend', 'opengl', '--window-geometry', '0', '0', str(W), str(H),
                '--python', '/opt/dreihoch/stream_view.py', '--', str(port), blend, str(W), str(H), str(VW), str(VH), '%.5f' % (VIEW_MARGIN_DEG * 0.0174533)]
            blender = await asyncio.create_subprocess_exec(
                *cmd, env=dict(os.environ, DISPLAY=DISPLAY, OPTIX_CACHE_PATH='/cache/optix', LP_NUM_THREADS='8', vblank_mode='0'),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            procs.append(blender)

            async def drain():
                more = 0
                async for line in blender.stdout:
                    s = line.decode('utf-8', 'replace').rstrip()
                    if 'Traceback' in s: more = 8                        # die Zeilen nach "Traceback" mit ausgeben
                    if s and (more > 0 or '[view]' in s or 'rror:' in s): print(s[:300]); more -= 1
            drainer = asyncio.create_task(drain())
            try:
                reader, writer = await asyncio.wait_for(conn, timeout=240)
            except asyncio.TimeoutError:
                await bye('error', 'Blender did not start.'); return

            state = {'input': time.time(), 'idle': False, 'frames': 0, 'in_flight': 0, 'latest': None, 'blank': None, 'live': False, 'ready_at': 0.0,
                     'grabbed': 0, 'pose_t': 0.0, 'lat': [], 'hd_hold': False,
                     'pq': collections.deque(maxlen=240),
                     'track': {'last': None, 'lo': [1e9] * 3, 'hi': [-1e9] * 3, 'step': 0.0, 'step_src': '', 'n': {}}}
            fresh = asyncio.Event()
            out_lock = asyncio.Lock()          # ein 200-%-Bild (Kopf + Stuecke) darf nicht von Viewport-Bildern unterbrochen werden

            async def from_worker():
                while True:
                    line = await reader.readline()
                    if not line: return 'worker'
                    try: m = json.loads(line.decode('utf-8'))
                    except Exception: continue
                    if m.get('t') == 'ready':
                        m['srv'] = VERSION; m['gpuname'] = name; m['region'] = os.environ.get('MODAL_REGION') or ''
                        state['cap'] = m.get('cap') or [X0, Y0, VW, VH]; state['ready_at'] = time.time()
                    if m.get('t') == 'hdframe':                          # 200-%-Standbild: Kopf, dann das Bild in Stuecken (<= 2 MiB je Nachricht)
                        data = await reader.readexactly(int(m['n']))
                        if m.get('pq') is not None and m['pq'] != state.get('last_q', 0): continue     # gehoert zu einer aelteren Kamera-Lage
                        async with out_lock:
                            state['hd_hold'] = True                     # bis zur naechsten Eingabe keine Viewport-Bilder mehr darueberlegen
                            await sock.send_text(json.dumps(m))
                            for i in range(0, len(data), 1000000): await sock.send_bytes(data[i:i + 1000000])
                        continue
                    async with out_lock: await sock.send_text(json.dumps(m))
                    if m.get('t') == 'error': return 'worker'

            async def grab():
                """Bildschirm abfilmen; nur Bilder weitergeben, die sich vom vorigen unterscheiden."""
                while not state['ready_at']: await asyncio.sleep(0.1)
                ff = await asyncio.create_subprocess_exec(
                    'ffmpeg', '-loglevel', 'error', '-fflags', 'nobuffer', '-f', 'x11grab', '-draw_mouse', '0', '-framerate', str(VIEW_FPS),
                    '-video_size', '%dx%d' % (state['cap'][2], state['cap'][3]), '-i', '%s+%d,%d' % (DISPLAY, state['cap'][0], state['cap'][1]), '-pix_fmt', 'yuvj420p', '-q:v', str(VIEW_JPEG_Q), '-threads', '2',
                    '-flush_packets', '1', '-f', 'image2pipe', '-c:v', 'mjpeg', 'pipe:1',
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                procs.append(ff)
                buf = bytearray(); last = None
                while True:
                    chunk = await ff.stdout.read(262144)
                    if not chunk: return 'ffmpeg'
                    buf += chunk
                    while True:
                        i = buf.find(b'\xff\xd9')
                        if i < 0: break
                        frame = bytes(buf[:i + 2]); del buf[:i + 2]
                        if frame == last: continue                       # Bildschirm unveraendert
                        last = frame
                        if not state['live']:
                            # solange Cycles noch laedt, ist der Viewport leer (einfarbig): erst zeigen, wenn Inhalt da ist
                            # Zuerst zeigt das Fenster die Szene im einfachen Modus, dann wird es leer (einfarbig = kleines JPEG),
                            # dann erscheint das gerenderte Bild: "Inhalt" = deutlich groesser als das kleinste bisher gesehene Bild.
                            state['held'] = frame; state['seen'] = state.get('seen', 0) + 1
                            state['blank'] = min(state['blank'] or len(frame), len(frame))
                            if not (state['seen'] > 1 and len(frame) > state['blank'] * 1.6): continue
                            state['live'] = True; state['input'] = time.time()
                            if state.get('pending_hd'):                  # 200 % war schon beim Laden eingeschaltet
                                writer.write((json.dumps(state.pop('pending_hd')) + '\n').encode('utf-8'))
                            print('[view] first image %.1fs after ready, %.1fs after connect' % (time.time() - state['ready_at'], time.time() - t_start))
                        now = time.time(); state['grabbed'] += 1
                        if state['pose_t']:                              # Messung: Eingabe -> naechstes neues Bild auf dem Bildschirm
                            state['lat'].append(now - state['pose_t']); state['pose_t'] = 0.0
                        # zu welcher Kamera-Lage gehoert das Bild? -> die juengste, die vor mehr als ~50 ms an Blender ging
                        q = 0
                        for tq, sq in reversed(state['pq']):
                            if tq <= now - 0.05: q = sq; break
                        state['latest'] = (frame, q); fresh.set()

            async def push():
                """Immer nur das NEUESTE Bild schicken; staut es sich beim Besucher, werden Bilder ausgelassen."""
                while True:
                    await fresh.wait(); fresh.clear()
                    while state['in_flight'] >= VIEW_IN_FLIGHT: await asyncio.sleep(0.004)
                    frame = state['latest']
                    if frame is None or state['hd_hold']: continue
                    state['latest'] = None; state['in_flight'] += 1; state['frames'] += 1
                    async with out_lock:
                        await sock.send_text('{"t":"vf","q":%d}' % frame[1]); await sock.send_bytes(frame[0])

            async def from_client():
                while True:
                    try: txt = await sock.receive_text()
                    except WebSocketDisconnect: return 'client'
                    try: m = json.loads(txt)
                    except Exception: continue
                    t = m.get('t')
                    if t == 'ack': state['in_flight'] = max(0, state['in_flight'] - 1)
                    elif t in ('pose', 'hd'):
                        state['input'] = time.time(); state['hd_hold'] = False
                        if t == 'hd' and not state['live']: state['pending_hd'] = m; continue      # erst das normale Bild zeigen
                        if t == 'pose':
                            try: state['last_q'] = int(m.get('q') or 0); state['pq'].append((state['input'], state['last_q']))
                            except Exception: pass
                        if t == 'pose':                                  # Kamera-Weg mitschreiben (zum Nachvollziehen von "ins Leere gefallen")
                            try:
                                xyz = (float(m['x']), float(m['y']), float(m['z'])); tr = state['track']
                                if tr['last'] is not None:
                                    st = sum((xyz[i] - tr['last'][i]) ** 2 for i in range(3)) ** 0.5
                                    if st > tr['step']: tr['step'] = st; tr['step_src'] = m.get('s', '?')
                                for i in range(3): tr['lo'][i] = min(tr['lo'][i], xyz[i]); tr['hi'][i] = max(tr['hi'][i], xyz[i])
                                tr['last'] = xyz; tr['n'][m.get('s', '?')] = tr['n'].get(m.get('s', '?'), 0) + 1
                            except Exception: pass
                        if t == 'pose' and not state['pose_t']: state['pose_t'] = state['input']
                        writer.write((json.dumps(m) + '\n').encode('utf-8')); await writer.drain()
                    elif t == 'stay': state['input'] = time.time()
                    elif t == 'ping':                                    # Laufzeit-Messung fuer die Info-Anzeige (zaehlt nicht als Eingabe)
                        async with out_lock: await sock.send_text(json.dumps({'t': 'pong', 'c': m.get('c')}))
                    elif t == 'quit': return 'client'

            async def watchdog():
                while True:
                    await asyncio.sleep(1.0)
                    now = time.time()
                    if now - t_start > SESSION_MAX: return 'limit'
                    if blender.returncode is not None: return 'worker'
                    if state['in_flight'] >= VIEW_IN_FLIGHT and state.get('stuck', 0) > 3: state['in_flight'] = 0     # Bestaetigungen verloren
                    state['stuck'] = state.get('stuck', 0) + 1 if state['in_flight'] >= VIEW_IN_FLIGHT else 0
                    if not state['live']:                                       # laedt noch
                        wait = now - state['ready_at'] if state['ready_at'] else 0
                        if wait > 20 and not state.get('told'):
                            # dauert laenger als sonst: dieser Kartentyp baut gerade zum ersten Mal seine Raytracing-Kernels
                            state['told'] = True
                            async with out_lock: await sock.send_text(json.dumps({'t': 'status', 'msg': 'Preparing ray tracing for this graphics card (first time only, 1–3 minutes) ...'}))
                        if wait > 300 and state.get('held'):
                            state['live'] = True; state['input'] = now          # Notbremse: zeigen, was da ist
                            state['latest'] = (state['held'], 0); fresh.set()
                            if state.get('pending_hd'): writer.write((json.dumps(state.pop('pending_hd')) + chr(10)).encode('utf-8'))
                            print('[view] first image forced after 300s')
                        continue
                    idle = now - state['input']
                    if idle >= IDLE_AFTER:
                        left = int(round(COUNTDOWN - (idle - IDLE_AFTER)))
                        if left <= 0: return 'idle'
                        state['idle'] = True
                        await sock.send_text(json.dumps({'t': 'idle', 'left': left}))
                    elif state['idle']:
                        state['idle'] = False
                        await sock.send_text(json.dumps({'t': 'awake'}))

            tasks = [asyncio.create_task(c()) for c in (from_worker, from_client, watchdog, grab, push)]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending: t.cancel()
            try: reason = next(iter(done)).result()
            except Exception as e: reason = 'error'; print('[view] task error:', repr(e)[:200])
            drainer.cancel()
            if reason != 'client':
                await bye(reason, {'idle': 'Stopped after inactivity.', 'limit': 'Session time limit reached.', 'worker': 'Blender stopped.',
                                   'ffmpeg': 'The video capture stopped.'}.get(reason, 'Something went wrong.'))
            lat = sorted(state['lat']); tr = state['track']
            if tr['last'] is not None:
                print('[view] camera path: poses %s (x = room tracking, g = phone turn, m = keys/touch) | x %.1f..%.1f  y %.1f..%.1f  z %.2f..%.2f | biggest step %.2f m (%s) | last %.1f %.1f %.2f' % (
                    tr['n'], tr['lo'][0], tr['hi'][0], tr['lo'][1], tr['hi'][1], tr['lo'][2], tr['hi'][2], tr['step'], tr['step_src'], tr['last'][0], tr['last'][1], tr['last'][2]))
            print('[view] session end: %s after %ds, %d images sent of %d new on screen | input -> next image: n=%d median %.0f ms, p90 %.0f ms, max %.0f ms' % (
                reason, time.time() - t_start, state['frames'], state['grabbed'], len(lat),
                1000 * (lat[len(lat) // 2] if lat else 0), 1000 * (lat[int(len(lat) * 0.9)] if lat else 0), 1000 * (lat[-1] if lat else 0)))
        except WebSocketDisconnect:
            pass
        except Exception as e:
            print('[view] error:', repr(e)[:300])
            await bye('error', str(e)[:200])
        finally:
            for pr in reversed(procs):
                if pr.returncode is None:
                    try: pr.kill()
                    except Exception: pass
            if server is not None: server.close()
            try: await sock.close()
            except Exception: pass
            try: await loop.run_in_executor(None, cache.commit)               # OptiX-Kernel-Cache behalten
            except Exception: pass

    return web


# Derselbe Viewport-Stream unter mehreren Adressen: "view" nimmt die naechste freie Karte aus der Liste GPU,
# die anderen genau einen Kartentyp (der Besucher kann in der Info-Anzeige waehlen).
VIEW_KW = dict(image=view_image, cpu=8.0, memory=24576, timeout=SESSION_MAX + 300, scaledown_window=5,
               max_containers=MAX_VIEWERS, volumes={'/cache': cache}, region=REGION, routing_region=ROUTING)


@app.function(gpu=GPU, **VIEW_KW)
@modal.asgi_app()
def view():
    return view_app()


@app.function(gpu='RTX-PRO-6000', **VIEW_KW)
@modal.asgi_app()
def view_pro():
    return view_app()


@app.function(gpu='L40S', **VIEW_KW)
@modal.asgi_app()
def view_l40s():
    return view_app()


@app.function(gpu='A10', **VIEW_KW)
@modal.asgi_app()
def view_a10():
    return view_app()


# ---- Verfuegbarkeit: Modal bietet dafuer keine Abfrage. Deshalb je Kartentyp eine winzige Probe-Funktion; startet sie
# innerhalb weniger Sekunden, ist der Typ gerade frei. Das Ergebnis gilt 45 s fuer alle (jede Probe kostet ein paar Sekunden GPU).
probe_image = modal.Image.debian_slim(python_version='3.11')
gpu_avail = modal.Dict.from_name('dreihoch-gpu-avail', create_if_missing=True)


# dieselben Auflagen wie der Stream: nur dann heisst "frei" auch, dass der Stream diese Karte bekommt
# (gemessen 2026-12-01: L40S ohne Auflagen 75 s nicht zu bekommen, mit Standort eu/us + 8 Kernen + 24 GB nach 8 s)
PROBE_KW = dict(region=REGION, cpu=8.0, memory=24576)


def _gpu_probe():
    import subprocess
    name = subprocess.check_output(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'], timeout=10).decode().strip()
    return {'gpu': name, 'region': os.environ.get('MODAL_REGION')}


@app.function(image=probe_image, gpu='RTX-PRO-6000', timeout=40, max_containers=1, **PROBE_KW)
def probe_pro(): return _gpu_probe()


@app.function(image=probe_image, gpu='L40S', timeout=40, max_containers=1, **PROBE_KW)
def probe_l40s(): return _gpu_probe()


@app.function(image=probe_image, gpu='A10', timeout=40, max_containers=1, **PROBE_KW)
def probe_a10(): return _gpu_probe()


@app.function(image=probe_image.pip_install('fastapi[standard]'), max_containers=2, timeout=60, routing_region=ROUTING)
@modal.asgi_app()
def gpus():
    import asyncio, time
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    web = FastAPI(title='Dreihoch GPU availability')
    web.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['GET'])
    probes = {'pro': probe_pro, 'l40s': probe_l40s, 'a10': probe_a10}
    WAIT = 9.0

    @web.get('/')
    async def check():
        try: last = await gpu_avail.get.aio('last')
        except Exception: last = None
        if last and time.time() - last['t'] < 45: return dict(last, age=round(time.time() - last['t']))
        t0 = time.time(); out = {k: {'ok': False} for k in probes}; pending = {}
        for k, f in probes.items():
            try: pending[k] = await f.spawn.aio()
            except Exception as e: out[k]['err'] = repr(e)[:80]
        while pending and time.time() - t0 < WAIT:
            for k, c in list(pending.items()):
                try:
                    r = await c.get.aio(timeout=0.3)
                    out[k] = {'ok': True, 's': round(time.time() - t0, 1), 'region': r.get('region')}; del pending[k]
                except TimeoutError:
                    pass
                except Exception as e:
                    out[k]['err'] = repr(e)[:80]; del pending[k]
        for k, c in pending.items():                              # nicht gestartete Proben wieder abbestellen
            try: await c.cancel.aio()
            except Exception: pass
        res = {'t': time.time(), 'wait': WAIT, 'gpus': out}
        try: await gpu_avail.put.aio('last', res)
        except Exception: pass
        return dict(res, age=0)

    return web
