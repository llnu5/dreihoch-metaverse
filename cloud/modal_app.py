# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Cloud-Bake auf Modal (modal.com).

Deploy (einmalig bzw. nach jeder Aenderung an bake_worker.py):
    modal deploy cloud/modal_app.py

Ablauf: Das Blender-Addon laedt die (gepackte) .blend in den Storage (tmp/<job>/scene.blend),
ruft POST /start auf und fragt GET /status/<job> ab. Die Bake-Funktion laeuft auf einer GPU,
nutzt denselben bake_worker.py wie der lokale Bake, laedt das GLB direkt ins Projekt und
schreibt die Projektzeile. Danach faehrt alles auf null - Abrechnung pro Sekunde.

Schutz: Die API verlangt den Header X-DH-Token (Modal-Secret "dreihoch-bake", Schluessel
DH_BAKE_TOKEN). Ohne Token kann niemand GPU-Zeit ausloesen.
"""
import os
from pathlib import Path

import modal

BLENDER_VERSION = '5.1.2'                       # muss zur Blender-Version der Nutzer passen (Hauptversion 5.1)
BLENDER_URL = 'https://download.blender.org/release/Blender%s/blender-%s-linux-x64.tar.xz' % (
    '.'.join(BLENDER_VERSION.split('.')[:2]), BLENDER_VERSION)
GPU = os.environ.get('DH_GPU', 'L40S')          # 48 GB, schnellste sinnvolle Karte fuer Cycles
WORKER = Path(__file__).resolve().parent.parent / 'blender_addon' / 'dreihoch_publisher' / 'bake_worker.py'

app = modal.App('dreihoch-bake')
progress = modal.Dict.from_name('dreihoch-bake-progress', create_if_missing=True)
secret = modal.Secret.from_name('dreihoch-bake')
# Dauerhafter Cache fuer die kompilierten OptiX-Kernel: ein frischer Container muesste sie sonst
# bei jedem Bake neu kompilieren (~1,5 min). Mit Cache laedt er sie in Sekunden.
cache = modal.Volume.from_name('dreihoch-bake-cache', create_if_missing=True)

# Blender braucht keine Installation: Archiv entpacken genuegt. Das Abbild wird einmal gebaut
# und von Modal zwischengespeichert -> ein Bake startet danach in Sekunden.
bake_image = (
    modal.Image.debian_slim(python_version='3.11')
    .apt_install('wget', 'xz-utils', 'xorg', 'libxkbcommon0', 'libgl1', 'libegl1', 'libsm6', 'libgomp1')
    .run_commands(
        'wget -q %s -O /tmp/blender.tar.xz' % BLENDER_URL,
        'mkdir -p /opt/blender && tar -xf /tmp/blender.tar.xz -C /opt/blender --strip-components=1',
        'rm /tmp/blender.tar.xz',
        '/opt/blender/blender --version',
    )
    .add_local_file(str(WORKER), '/opt/dreihoch/bake_worker.py')
)
api_image = modal.Image.debian_slim(python_version='3.11').pip_install('fastapi[standard]')


def _put(job_id, st):
    progress[job_id] = dict(st)


@app.function(image=bake_image, gpu=GPU, cpu=8.0, memory=32768, timeout=4 * 3600, max_containers=2,
              volumes={'/cache': cache})
def bake(job: dict):
    import json, shutil, subprocess, time, urllib.error, urllib.request
    jid = job['job_id']; api = job['api']; row = job['row']; t0 = time.time()
    st = {'state': 'running', 'pct': 1.0, 'msg': 'Cloud GPU started (%s) ...' % GPU, 'error': '', 'stats': None, 'mb': 0.0}
    _put(jid, st)
    work = '/tmp/dh_%s' % jid
    os.makedirs(work, exist_ok=True)
    hdr = {'apikey': api['key'], 'Authorization': 'Bearer ' + api['key']}

    def req(url, method='GET', data=None, headers=None, timeout=1800):
        h = dict(hdr); h.update(headers or {})
        r = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.read(), None
        except urllib.error.HTTPError as e:
            return None, '%s %s' % (e.code, e.read().decode('utf-8', 'replace')[:300])
        except Exception as e:
            return None, str(e)

    def fail(msg):
        st.update(state='error', error=msg); _put(jid, st)

    try:
        # 1. Szene holen
        blend = os.path.join(work, 'scene.blend')
        st.update(pct=2.0, msg='Fetching scene ...'); _put(jid, st)
        src = api['url'] + '/storage/v1/object/public/models/' + job['blend_path']
        with urllib.request.urlopen(urllib.request.Request(src, headers=hdr), timeout=1800) as r, open(blend, 'wb') as f:
            shutil.copyfileobj(r, f, 4 * 1024 * 1024)
        # 2. Backen - derselbe Worker wie lokal
        cfg = dict(job['cfg'])
        cfg.update({'out': os.path.join(work, 'model.glb'), 'work_dir': work, 'device': 'GPU', 'gpu_types': ['OPTIX', 'CUDA']})
        cfg_path = os.path.join(work, 'config.json')
        json.dump(cfg, open(cfg_path, 'w'))
        os.makedirs('/cache/optix', exist_ok=True)
        env = dict(os.environ, OPTIX_CACHE_PATH='/cache/optix')
        t_dl = round(time.time() - t0, 1)
        proc = subprocess.Popen(['/opt/blender/blender', '-b', blend, '--python', '/opt/dreihoch/bake_worker.py', '--', cfg_path],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        tail = []; last = 0.0; stats = None; err = ''
        for raw in proc.stdout:
            line = raw.decode('utf-8', 'replace').rstrip()
            if line.startswith('DH_PROGRESS '):
                try:
                    d = json.loads(line[12:])
                    if d.get('step') == 'warn':
                        print('[warn]', d.get('msg'))
                    else:
                        st['msg'] = d.get('msg', '')
                        if d.get('pct') is not None: st['pct'] = 3.0 + float(d['pct']) * 0.9
                        if time.time() - last > 1.0: _put(jid, st); last = time.time()
                except Exception: pass
            elif line.startswith('DH_RESULT '):
                stats = json.loads(line[10:])
            elif line.startswith('DH_ERROR '):
                try: err = json.loads(line[9:]).get('error', 'Bake failed')
                except Exception: err = 'Bake failed'
            elif line:
                tail.append(line); tail[:] = tail[-25:]
        code = proc.wait()
        if code != 0 or stats is None:
            print('\n'.join(tail))
            return fail(err or (tail[-1] if tail else 'Bake process failed (exit %s)' % code))
        # 3. Ergebnis direkt ins Projekt
        data = open(cfg['out'] + '.gz', 'rb').read(); mb = len(data) / 1048576.0
        st.update(pct=95.0, msg='Uploading result (%.1f MB) ...' % mb, mb=mb); _put(jid, st)
        _, e = req(api['url'] + '/storage/v1/object/models/' + row['file_path'], 'POST', data,
                   {'x-upsert': 'true', 'Content-Type': 'application/gzip'})
        if e: return fail('Upload failed: ' + e)
        _, e = req(api['url'] + '/rest/v1/projects?on_conflict=id', 'POST', json.dumps(row).encode('utf-8'),
                   {'Content-Type': 'application/json', 'Prefer': 'resolution=merge-duplicates,return=minimal'}, 60)
        if e: return fail('Model uploaded, but writing the project failed: ' + e)
        stats['cloud_s'] = round(time.time() - t0, 1); stats['cloud_gpu'] = GPU; stats['download_s'] = t_dl
        try: cache.commit()
        except Exception as e: print('[warn] cache commit:', e)
        st.update(state='done', pct=100.0, msg='Published (%.1f MB)' % mb, stats=stats); _put(jid, st)
    except Exception as e:
        fail(str(e))
    finally:
        # hochgeladene Szene wieder aus dem Storage entfernen (ist nur Transportgut)
        req(api['url'] + '/storage/v1/object/models/' + job['blend_path'], 'DELETE', timeout=60)
        shutil.rmtree(work, ignore_errors=True)


@app.function(image=api_image, secrets=[secret], max_containers=1, volumes={'/cache': cache})
@modal.concurrent(max_inputs=20)
@modal.asgi_app()
def api():
    import re
    from fastapi import FastAPI, Header, HTTPException, Request

    web = FastAPI(title='Dreihoch Bake')

    def check(token):
        want = os.environ.get('DH_BAKE_TOKEN', '')
        if not want or token != want:
            raise HTTPException(status_code=401, detail='invalid token')

    @web.get('/health')
    def health():
        return {'ok': True, 'blender': BLENDER_VERSION, 'gpu': GPU}

    @web.get('/billing')
    def billing(x_dh_token: str = Header(default='')):
        """Kosten des laufenden Monats fuer das Panel im Blender-Addon. Modal liefert die
        verbrauchten Betraege, aber KEIN Restguthaben - das steht nur im Dashboard."""
        check(x_dh_token)
        out = {'ok': True, 'gpu': GPU, 'blender': BLENDER_VERSION}
        try:
            s = modal.Workspace.from_context().billing.summary()
            adj = {str(k).lower(): float(v) for k, v in s.adjustments.items()}
            out.update(metered=float(s.metered_cost), billed=float(s.billed_cost),
                       credits_used=abs(sum(v for k, v in adj.items() if 'credit' in k)))
        except Exception as e:
            out.update(ok=False, error=str(e)[:200])
        return out

    # ---- Streaming: die Original-.blend eines Projekts stueckweise ins Volume laden.
    # (Stuecke, weil eine einzelne Web-Anfrage bei Modal hoechstens 150 s dauern darf.)
    UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')

    def scene_path(pid, version):
        if not UUID.match(pid) or not (0 < int(version) < 100000): raise HTTPException(status_code=400, detail='bad project/version')
        os.makedirs('/cache/stream', exist_ok=True)
        return '/cache/stream/%s_v%d.blend' % (pid, int(version))

    @web.post('/scene/{pid}/{version}/begin')
    def scene_begin(pid: str, version: int, x_dh_token: str = Header(default='')):
        check(x_dh_token)
        open(scene_path(pid, version) + '.part', 'wb').close()
        return {'ok': True}

    @web.post('/scene/{pid}/{version}/chunk')
    async def scene_chunk(pid: str, version: int, request: Request, offset: int = -1, x_dh_token: str = Header(default='')):
        check(x_dh_token)
        part = scene_path(pid, version) + '.part'
        if not os.path.exists(part): raise HTTPException(status_code=409, detail='upload not started (or interrupted) - begin again')
        data = await request.body()
        cur = os.path.getsize(part)
        if offset >= 0 and cur == offset + len(data): return {'ok': True, 'size': cur}      # Wiederholung eines schon geschriebenen Stuecks
        if offset >= 0 and cur != offset: raise HTTPException(status_code=409, detail='out of order: have %d, got offset %d' % (cur, offset))
        with open(part, 'ab') as f: f.write(data)
        return {'ok': True, 'size': cur + len(data)}

    @web.post('/scene/{pid}/{version}/finish')
    def scene_finish(pid: str, version: int, size: int = 0, x_dh_token: str = Header(default='')):
        check(x_dh_token)
        dst = scene_path(pid, version); part = dst + '.part'
        if not os.path.exists(part): raise HTTPException(status_code=409, detail='upload not started (or interrupted) - begin again')
        got = os.path.getsize(part)
        if size and got != size: raise HTTPException(status_code=409, detail='size mismatch: %d of %d bytes' % (got, size))
        os.replace(part, dst)
        for old in os.listdir('/cache/stream'):                 # aeltere Versionen dieses Projekts wegraeumen
            if old.startswith(pid + '_v') and old != os.path.basename(dst):
                try: os.remove(os.path.join('/cache/stream', old))
                except Exception: pass
        cache.commit()
        return {'ok': True, 'size': got}

    @web.post('/start')
    def start(job: dict, x_dh_token: str = Header(default='')):
        check(x_dh_token)
        for k in ('job_id', 'blend_path', 'cfg', 'row', 'api'):
            if k not in job: raise HTTPException(status_code=400, detail='missing ' + k)
        jid = job['job_id']
        progress[jid] = {'state': 'queued', 'pct': 0.0, 'msg': 'Waiting for a cloud GPU ...', 'error': '', 'stats': None, 'mb': 0.0}
        call = bake.spawn(job)
        progress['call:' + jid] = call.object_id
        return {'ok': True, 'job_id': jid}

    @web.get('/status/{jid}')
    def status(jid: str, x_dh_token: str = Header(default='')):
        check(x_dh_token)
        st = progress.get(jid)
        if st is None: raise HTTPException(status_code=404, detail='unknown job')
        if st.get('state') in ('queued', 'running'):
            # Funktion abgestuerzt/abgelaufen, ohne selbst einen Fehler zu melden?
            cid = progress.get('call:' + jid)
            if cid:
                try:
                    modal.FunctionCall.from_id(cid).get(timeout=0)
                    st = progress.get(jid) or st
                    if st.get('state') in ('queued', 'running'):
                        st = dict(st, state='error', error='Cloud bake ended without a result')
                except TimeoutError:
                    pass                                  # laeuft noch
                except Exception as e:
                    st = dict(st, state='error', error='Cloud bake crashed: %s' % e)
        return st

    @web.post('/cancel/{jid}')
    def cancel(jid: str, x_dh_token: str = Header(default='')):
        check(x_dh_token)
        cid = progress.get('call:' + jid)
        if cid:
            try: modal.FunctionCall.from_id(cid).cancel()
            except Exception: pass
        st = progress.get(jid) or {}
        progress[jid] = dict(st, state='cancelled', msg='Cancelled')
        return {'ok': True}

    return web
