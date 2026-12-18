# -*- coding: utf-8 -*-
"""Dreihoch Metaverse - Rhino-Plugin: Paket bauen und fuers Team bereitlegen.

    python rhino_plugin/make_release.py            baut und legt die ZIP in die geteilte Ablage
    python rhino_plugin/make_release.py --no-share nur bauen (rhino_plugin/dist)

Ablauf:
  1. Version aus rhino_plugin/dist/manifest.yml lesen (dort VOR dem Aufruf hochzaehlen; PLUGIN_VERSION in rhino_publish.py ebenso).
  2. .yak bauen (Yak.exe von Rhino 9 oder 8) aus: dist/DreihochMetaverse.rhp + .rui, rhino_publish.py, pr85_upload.py, manifest.yml.
  3. rhino_plugin/dist auf diesen Stand bringen (alte .yak dort entfernen).
  4. ZIP fuers Team: install.bat + README.txt + package/<.yak>.
  5. In "<Laufwerk>:\\Geteilte Ablagen\\DREIHOCH\\Plugins" die alte ZIP/Anleitung dieses Plugins loeschen, die neue hinlegen.
"""
import glob, io, os, re, shutil, subprocess, sys, tempfile, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIST = os.path.join(HERE, 'dist')
REL = os.path.join(HERE, 'release')
NAME = 'dreihoch-metaverse-rhino-plugin'            # Dateiname in der geteilten Ablage (ZIP und Anleitung)
SHARE_SUB = [('Geteilte Ablagen', 'DREIHOCH', 'Plugins'), ('Shared drives', 'DREIHOCH', 'Plugins')]


def read(p):
    with io.open(p, encoding='utf-8') as f: return f.read()


def find_yak():
    for v in ('9', '8'):
        p = os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'), 'Rhino ' + v, 'System', 'Yak.exe')
        if os.path.exists(p): return p
    sys.exit('Yak.exe not found (Rhino 8 or 9 needed).')


def find_share():
    for letter in 'GHIJKLMNOPQRSTUVWXYZDEF':
        for sub in SHARE_SUB:
            p = os.path.join(letter + ':\\', *sub)
            if os.path.isdir(p): return p
    return None


def main():
    share = '--no-share' not in sys.argv
    version = re.search(r'^version:\s*([0-9][0-9A-Za-z.\-]*)', read(os.path.join(DIST, 'manifest.yml')), re.M).group(1)
    publisher = re.search(r"^PLUGIN_VERSION\s*=\s*'([^']+)'", read(os.path.join(ROOT, 'rhino_publish.py')), re.M).group(1)
    print('package %s, publisher v%s' % (version, publisher))

    tmp = tempfile.mkdtemp(prefix='dreihoch_rel_')
    try:
        # ---- 2. Paket bauen
        pkg = os.path.join(tmp, 'pkg'); os.makedirs(pkg)
        for f in ('DreihochMetaverse.rhp', 'DreihochMetaverse.rui', 'manifest.yml'): shutil.copy2(os.path.join(DIST, f), pkg)
        for f in ('rhino_publish.py', 'pr85_upload.py'): shutil.copy2(os.path.join(ROOT, f), pkg)
        subprocess.check_call([find_yak(), 'build'], cwd=pkg, stdout=subprocess.DEVNULL)
        yaks = glob.glob(os.path.join(pkg, '*.yak'))
        assert len(yaks) == 1 and ('-%s-' % version) in os.path.basename(yaks[0]), yaks
        yak = yaks[0]

        # ---- 3. dist nachziehen
        for old in glob.glob(os.path.join(DIST, '*.yak')): os.remove(old)
        shutil.copy2(yak, DIST)
        for f in ('rhino_publish.py', 'pr85_upload.py'): shutil.copy2(os.path.join(ROOT, f), DIST)

        # ---- 4. ZIP fuers Team
        readme = read(os.path.join(REL, 'README.txt')).replace('{VERSION}', version).replace('{PUBLISHER}', publisher)
        readme = readme.replace('\r\n', '\n').replace('\n', '\r\n').encode('utf-8-sig')          # Windows-Editor: Umlaute + Zeilenenden
        bat = read(os.path.join(REL, 'install.bat')).replace('\r\n', '\n').replace('\n', '\r\n').encode('ascii')
        top = '%s-%s' % (NAME, version)
        zpath = os.path.join(tmp, top + '.zip')
        with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr(top + '/install.bat', bat)
            z.writestr(top + '/README.txt', readme)
            z.write(yak, top + '/package/' + os.path.basename(yak))
        print('built  %s (%d bytes)' % (os.path.basename(zpath), os.path.getsize(zpath)))

        # ---- 5. geteilte Ablage: alte Fassung dieses Plugins raus, neue rein
        if share:
            dest = find_share()
            if not dest: sys.exit('Shared folder "Geteilte Ablagen\\DREIHOCH\\Plugins" not found - is Google Drive running?')
            for old in glob.glob(os.path.join(dest, NAME + '*')):
                os.remove(old); print('removed ' + old)
            shutil.copy2(zpath, dest)
            with open(os.path.join(dest, NAME + ' - INSTALLATION.txt'), 'wb') as f: f.write(readme)
            print('placed in ' + dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


main()
