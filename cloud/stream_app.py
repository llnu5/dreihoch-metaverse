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
GPU = [g.strip() for g in os.environ.get('DH_GPU', 'RTX-PRO-6000,L40S').split(',') if g.strip()]
SUPABASE_URL = 'https://static.63.89.13.49.clients.your-server.de'
# oeffentlicher (anon) Schluessel - derselbe wie im Viewer, nur zum Lesen der Projektzeile
SUPABASE_ANON = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzkyNDA2NDM4LCJleHAiOjE5NTAwODY0Mzh9.Muyz13I6F-ZRs3Waez3lGAEqtBjM41QZhumgr5A-CSY'

IDLE_AFTER = 30        # Sekunden ohne Eingabe, bis der Countdown erscheint
COUNTDOWN = 30         # Sekunden Countdown, danach wird beendet
SESSION_MAX = 20 * 60  # laengste Sitzung
MAX_VIEWERS = 2        # gleichzeitig laufende GPUs
# Standort: am 2026-11-27 getestet - mit region='eu' teilt Modal zeitweise GAR KEINE GPU zu (150 s gewartet,
# L40S wie RTX PRO 6000, auch mit Rueckfall-Liste), ohne Vorgabe startet sie in 2-3 s (landet meist in us-east).
# Deshalb Standort frei; mit DH_REGION=eu beim Deploy laesst sich Europa erzwingen (Aufschlag 1,15x).
# routing_region (Datenverkehr ueber Dublin, kostenlos) laesst sich nur beim ERSTEN Deploy einer Funktion
# setzen - zum Aendern die Funktion umbenennen (das aendert die Adresse in config.js).
REGION = os.environ.get('DH_REGION', '') or None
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
