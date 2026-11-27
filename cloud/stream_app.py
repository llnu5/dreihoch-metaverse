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

Die .blend liegt in einem PRIVATEN Storage-Bereich ("scenes"); gelesen wird sie mit dem
Service-Schluessel aus dem Modal-Secret "dreihoch-stream" (SUPABASE_SERVICE_KEY).
"""
import os
from pathlib import Path

import modal

BLENDER_VERSION = '5.1.2'
BLENDER_URL = 'https://download.blender.org/release/Blender%s/blender-%s-linux-x64.tar.xz' % (
    '.'.join(BLENDER_VERSION.split('.')[:2]), BLENDER_VERSION)
GPU = os.environ.get('DH_GPU', 'L40S')
SUPABASE_URL = 'https://static.63.89.13.49.clients.your-server.de'
# oeffentlicher (anon) Schluessel - derselbe wie im Viewer, nur zum Lesen der Projektzeile
SUPABASE_ANON = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzkyNDA2NDM4LCJleHAiOjE5NTAwODY0Mzh9.Muyz13I6F-ZRs3Waez3lGAEqtBjM41QZhumgr5A-CSY'

IDLE_AFTER = 30        # Sekunden ohne Eingabe, bis der Countdown erscheint
COUNTDOWN = 30         # Sekunden Countdown, danach wird beendet
SESSION_MAX = 20 * 60  # laengste Sitzung
MAX_VIEWERS = 2        # gleichzeitig laufende GPUs

HERE = Path(__file__).resolve().parent
app = modal.App('dreihoch-stream')
cache = modal.Volume.from_name('dreihoch-bake-cache', create_if_missing=True)
secret = modal.Secret.from_name('dreihoch-stream')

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
              max_containers=MAX_VIEWERS, volumes={'/cache': cache}, secrets=[secret])
@modal.asgi_app()
def stream():
    import asyncio, json, shutil, time, urllib.request
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect

    web = FastAPI(title='Dreihoch Stream')

    def get_project(pid):
        h = {'apikey': SUPABASE_ANON, 'Authorization': 'Bearer ' + SUPABASE_ANON}
        url = SUPABASE_URL + '/rest/v1/projects?id=eq.%s&select=id,name,type,file_path,version' % pid
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
            rows = json.loads(r.read().decode('utf-8'))
        return rows[0] if rows else None

    def fetch_scene(row, progress):
        """.blend aus dem privaten Bereich holen; pro Projektversion einmal, danach aus dem Cache."""
        os.makedirs('/cache/stream', exist_ok=True)
        dst = '/cache/stream/%s_v%s.blend' % (row['id'], row.get('version') or 1)
        if os.path.exists(dst): return dst, False
        key = os.environ['SUPABASE_SERVICE_KEY']
        h = {'apikey': key, 'Authorization': 'Bearer ' + key}
        src = SUPABASE_URL + '/storage/v1/object/' + row['file_path']
        tmp = dst + '.part'
        with urllib.request.urlopen(urllib.request.Request(src, headers=h), timeout=1800) as r, open(tmp, 'wb') as f:
            total = int(r.headers.get('content-length') or 0); done = 0
            while True:
                chunk = r.read(4 * 1024 * 1024)
                if not chunk: break
                f.write(chunk); done += len(chunk); progress(done, total)
        os.replace(tmp, dst)
        for old in os.listdir('/cache/stream'):                    # aeltere Versionen dieses Projekts wegraeumen
            if old.startswith(row['id'] + '_v') and old != os.path.basename(dst):
                try: os.remove(os.path.join('/cache/stream', old))
                except Exception: pass
        return dst, True

    @web.websocket('/ws')
    async def ws(sock: WebSocket, p: str = ''):
        await sock.accept()
        loop = asyncio.get_running_loop()
        proc = server = None
        t_start = time.time()

        async def say(msg, **kw):
            await sock.send_text(json.dumps(dict(t='status', msg=msg, **kw)))

        try:
            await say('Cloud GPU is up (%s) ...' % GPU)
            row = await loop.run_in_executor(None, get_project, p) if p else None
            if not row or row.get('type') != 'stream' or not str(row.get('file_path') or '').startswith('scenes/'):
                await sock.send_text(json.dumps({'t': 'bye', 'reason': 'error', 'msg': 'This project cannot be streamed.'}))
                return
            last = [0.0]

            def progress(done, total):
                if time.time() - last[0] > 0.7:
                    last[0] = time.time()
                    asyncio.run_coroutine_threadsafe(say('Fetching scene  %d / %d MB' % (done // 1048576, total // 1048576)), loop)
            await say('Fetching scene ...')
            blend, fresh = await loop.run_in_executor(None, fetch_scene, row, progress)
            if fresh: await loop.run_in_executor(None, cache.commit)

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
                        await sock.send_text(json.dumps(m)); await sock.send_bytes(data)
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
