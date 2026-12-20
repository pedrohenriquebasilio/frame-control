"""Install and control the removable SteamVR Frame Control panel on the Frame.

The companion sends a deterministic app bundle over SSH. The Frame owns a user
service and a browser profile; nothing is installed under /etc or as root.
"""
import gzip
import hashlib
import io
import json
from pathlib import Path
import secrets
import tarfile


ROOT = Path(__file__).resolve().parent.parent
# Match the desktop resource boundary even when running from a source checkout.
ARCHIVE_DIRS = {
    'ui': (
        '*.py', '*.html', '*.js', '*.css', 'framey-compatibility.json', 'local-bin/ssh',
        'apk_sources/*.py', 'apk_sources/github_curated.json',
        'vendor/hls-1.6.13.light.min.js', 'vendor/hls-LICENSE',
        'vendor/react-18.3.1.min.js', 'vendor/react-dom-18.3.1.min.js',
        'vendor/REACT-LICENSE.txt', 'vendor/REACT-DOM-LICENSE.txt',
        'vendor/deckyfileserver-1.2.0/GO-LICENSE.txt', 'vendor/deckyfileserver-1.2.0/LICENSE.txt',
        'vendor/deckyfileserver-1.2.0/README.md', 'vendor/deckyfileserver-1.2.0/aarch64.gz',
        'vendor/deckyfileserver-1.2.0/source.tar.gz', 'vendor/deckyfileserver-1.2.0/x86_64.gz',
        'vendor/emuchievements-2.0.5/LICENSE.txt', 'vendor/emuchievements-2.0.5/README.md',
        'vendor/emuchievements-2.0.5/aarch64.gz', 'vendor/emuchievements-2.0.5/main.py.gz',
        'vendor/emuchievements-2.0.5/source.tar.gz', 'vendor/emuchievements-2.0.5/x86_64.gz',
        'vendor/wine-cellar-0.2.1/LICENSE.txt', 'vendor/wine-cellar-0.2.1/README.md',
        'vendor/wine-cellar-0.2.1/aarch64.gz', 'vendor/wine-cellar-0.2.1/main.py.gz',
        'vendor/wine-cellar-0.2.1/main.py',
        'vendor/localsend-0.4.5/GO-LICENSE.txt', 'vendor/localsend-0.4.5/LICENSE.txt',
        'vendor/localsend-0.4.5/README.md', 'vendor/localsend-0.4.5/aarch64.gz',
        'vendor/localsend-0.4.5/source.tar.gz', 'vendor/psutil-7.2.2/LICENSE.txt',
        'vendor/psutil-7.2.2/README.md', 'vendor/psutil-7.2.2/aarch64.whl',
        'vendor/psutil-7.2.2/x86_64.whl',
    ),
    'apk-catalog': ('*.py', 'pins.json', 'site/apps.js'),
    'frame/android': ('*.py', '*.js', '*.sh'),
    'frame/nxnative': ('*.py', '*.patch', 'README.md', 'LICENSE.nxnative',
                       'profiles/**/*.tsv', 'profiles/**/*.h', 'profiles/**/*.md'),
    'frame/love': ('*.py', '*.java', 'README.md', 'LICENSE.SDL.txt'),
    'frame/devkit-utils': ('devkit_utils/*.py', 'README.md', 'VALVE-README.md', 'steamos-set-password.sh'),
    'frame/openxr-compat': ('XrApiLayer_FRAME_compat.json', 'prebuilt/arm64-v8a/*.so.gz'),
    'scripts': ('*.sh', 'obs-headset-source.py', 'frame_power_sample.py', 'frame_power_report.py',
                'build-framey-fileserver.py', 'build-framey-localsend.py', 'build-framey-emuchievements.py'),
}
PANEL_REQUIRED = (
    'ui/frame_phone.py', 'ui/frame_travel.py', 'ui/frame_input_agent.py', 'ui/phone-ui.js', 'ui/travel-ui.js',
    'ui/frame_phone_calls.py', 'ui/phone-calls.js',
    'ui/frame_phone_screen.py', 'ui/frame_phone_adb.py', 'ui/frame_scrcpy.py', 'ui/phone-screen.js',
    'ui/frame_miracast_headset.py', 'ui/frame_miracast_radio.py', 'ui/frame_miracast_agent.py',
    'ui/frame_miracastview.py', 'ui/frame_wfd.py', 'ui/frame_macview.py',
    'ui/frame_pc_agent.py', 'ui/frame_pc_capture.py', 'ui/frame_stream_stats.py',
    'ui/mac-view.html',
    'ui/server.py', 'ui/server_ssh.py', 'ui/frame_headset.py', 'ui/frame_headset_runtime.py', 'ui/headset.html',
    'ui/local-bin/ssh', 'ui/frame_backup_private.py', 'ui/frame_existing.py',
    'ui/framey_compatibility.py', 'ui/framey-compatibility.json',
    'ui/vendor/deckyfileserver-1.2.0/aarch64.gz', 'ui/vendor/deckyfileserver-1.2.0/x86_64.gz',
    'ui/vendor/deckyfileserver-1.2.0/source.tar.gz', 'ui/vendor/deckyfileserver-1.2.0/LICENSE.txt',
    'ui/vendor/deckyfileserver-1.2.0/GO-LICENSE.txt', 'ui/vendor/deckyfileserver-1.2.0/README.md',
    'scripts/build-framey-fileserver.py',
    'ui/vendor/emuchievements-2.0.5/aarch64.gz', 'ui/vendor/emuchievements-2.0.5/x86_64.gz',
    'ui/vendor/emuchievements-2.0.5/main.py.gz', 'ui/vendor/emuchievements-2.0.5/source.tar.gz',
    'ui/vendor/emuchievements-2.0.5/LICENSE.txt', 'ui/vendor/emuchievements-2.0.5/README.md',
    'scripts/build-framey-emuchievements.py',
    'ui/vendor/wine-cellar-0.2.1/aarch64.gz', 'ui/vendor/wine-cellar-0.2.1/main.py.gz',
    'ui/vendor/wine-cellar-0.2.1/main.py', 'ui/vendor/wine-cellar-0.2.1/LICENSE.txt',
    'ui/vendor/wine-cellar-0.2.1/README.md',
    'ui/vendor/localsend-0.4.5/aarch64.gz', 'ui/vendor/localsend-0.4.5/source.tar.gz',
    'ui/vendor/localsend-0.4.5/LICENSE.txt', 'ui/vendor/localsend-0.4.5/GO-LICENSE.txt',
    'ui/vendor/localsend-0.4.5/README.md', 'scripts/build-framey-localsend.py',
    'ui/vendor/psutil-7.2.2/aarch64.whl', 'ui/vendor/psutil-7.2.2/x86_64.whl',
    'ui/vendor/psutil-7.2.2/LICENSE.txt', 'ui/vendor/psutil-7.2.2/README.md',
)
MAX_MEMBER = 8 * 1024 * 1024
MAX_ARCHIVE = 32 * 1024 * 1024


PROBE = r'''
import json, os, pathlib, platform, subprocess
home = pathlib.Path.home()
base = home / '.local/share/frame-control/headset'
unit = home / '.config/systemd/user/frame-control-headset.service'
try:
    receipt = json.loads((base/'receipt.json').read_text(encoding='utf-8', errors='replace'))
    if not isinstance(receipt, dict): receipt = {}
except (OSError, ValueError): receipt = {}
try:
    state = json.loads((base/'state.json').read_text(encoding='utf-8', errors='replace'))
    if not isinstance(state, dict): state = {}
except (OSError, ValueError): state = {}
release = {}
try:
    for line in pathlib.Path('/etc/os-release').read_text(encoding='utf-8', errors='replace').splitlines():
        if '=' in line:
            k, v = line.split('=', 1); release[k] = v.strip('"')
except OSError:
    pass
try:
    active = subprocess.run(['systemctl','--user','is-active','frame-control-headset.service'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0
except (OSError, subprocess.TimeoutExpired): active = False
overlay = 'valve.steam.desktopgame.2001947813'
try:
    p = subprocess.run(['/opt/steamvr/bin/linuxarm64/vrcmd','--overlays'],
                       capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
    registered = p.returncode == 0 and ("'"+overlay+"'") in p.stdout
except (OSError, subprocess.TimeoutExpired): registered = False
print(json.dumps({'arch':platform.machine(),'variant':release.get('VARIANT_ID'),
    'os':release.get('VERSION_ID'),'build':release.get('BUILD_ID'),
    'managed':unit.is_file() and receipt.get('managedBy') == 'Frame Control',
    'version':receipt.get('version'),'running':active,'overlayRegistered':registered,
    'window':state.get('window') if active else None,
    'extensionsFolder':str(home/'.local/share/frame-control/extensions')}))
'''


APPLY = r'''
import hashlib, io, json, os, pathlib, platform, shutil, subprocess, sys, tarfile, time
action, token, digest = sys.argv[1:]
home = pathlib.Path.home()
base = home / '.local/share/frame-control/headset'
bundle = base / 'bundle'
receipt = base / 'receipt.json'
unit = home / '.config/systemd/user/frame-control-headset.service'
upload = pathlib.Path('/tmp/frame-control-headset-' + token)
stage = base / ('stage-' + token)
old = base / ('old-' + token)
overlay = 'valve.steam.desktopgame.2001947813'
def systemd(*args):
    try:
        p = subprocess.run(['systemctl','--user',*args], capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=55)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError('user service failed: ' + str(e)) from e
    if p.returncode: raise RuntimeError((p.stderr or p.stdout or '').strip()[-400:] or 'user service failed')
def managed():
    try:
        data = json.loads(receipt.read_text(encoding='utf-8', errors='replace'))
        return unit.is_file() and isinstance(data, dict) and data.get('managedBy') == 'Frame Control'
    except (OSError, ValueError): return False
def show():
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if (base/'state.json').is_file():
            try:
                p = subprocess.run(['/opt/steamvr/bin/linuxarm64/vrcmd','--showdashboard',overlay],
                                   capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
            except (OSError, subprocess.TimeoutExpired) as e:
                raise RuntimeError('dashboard rejected panel: ' + str(e)) from e
            if p.returncode: raise RuntimeError((p.stderr or p.stdout or '').strip()[-400:] or 'dashboard rejected panel')
            return {'message':'Asked SteamVR to show Frame Control. Select its panel in the dashboard if it is hidden.',
                    'overlay':overlay}
        time.sleep(.25)
    raise RuntimeError('The headset panel did not register within 45 seconds; check the user service log')
try:
    if action == 'remove':
        if not managed(): raise RuntimeError('No Frame Control managed headset panel to remove')
        systemd('stop','frame-control-headset.service')
        unit.unlink()
        systemd('daemon-reload')
        shutil.rmtree(bundle)
        receipt.unlink()
        (base/'server.log').unlink(missing_ok=True)
        print(json.dumps({'message':'Removed the Frame Control headset service and app bundle. Extensions and browser profile were kept.'}))
    elif action == 'close':
        if not managed(): raise RuntimeError('The headset panel is not installed by Frame Control')
        systemd('stop','frame-control-headset.service')
        print(json.dumps({'message':'Closed the Frame Control headset panel.'}))
    elif action == 'open':
        if not managed(): raise RuntimeError('Install the headset panel first')
        systemd('start','frame-control-headset.service')
        print(json.dumps(show()))
    else:
        if action not in ('install','update'): raise RuntimeError('Invalid headset panel action')
        if platform.machine() != 'aarch64': raise RuntimeError('This headset panel needs the Frame ARM64 build')
        if action == 'install' and (unit.exists() or receipt.exists() or bundle.exists()):
            raise RuntimeError('Headset panel files already exist; no existing installation was changed')
        if action == 'update' and not managed(): raise RuntimeError('No Frame Control managed panel to update')
        data = upload.read_bytes()
        if not 1024 < len(data) <= 32*1024*1024 or hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError('Headset bundle size or digest did not match')
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        stage.mkdir(mode=0o700)
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            members = archive.getmembers()
            if not members or any(not m.isfile() or not m.name.startswith(('ui/','apk-catalog/','frame/android/',
                   'frame/nxnative/','frame/love/','frame/devkit-utils/','frame/openxr-compat/','scripts/')) or '..' in pathlib.PurePosixPath(m.name).parts
                   or m.size > 8*1024*1024 for m in members):
                raise RuntimeError('Invalid headset bundle member')
            archive.extractall(stage, members=members, filter='data')
        wrapper = stage/'ui/local-bin/ssh'
        if (not (stage/'ui/server.py').is_file() or not (stage/'ui/frame_headset_runtime.py').is_file()
                or wrapper.parent.is_symlink() or wrapper.is_symlink() or not wrapper.is_file()
                or not os.access(wrapper, os.X_OK)):
            raise RuntimeError('Incomplete headset bundle')
        unit.parent.mkdir(parents=True, exist_ok=True)
        previous_unit = unit.read_bytes() if unit.exists() else None
        previous_receipt = receipt.read_bytes() if receipt.exists() else None
        if action == 'update':
            systemd('stop','frame-control-headset.service')
            bundle.rename(old)
        try:
            stage.rename(bundle)
            unit.write_text('[Unit]\nDescription=Frame Control headset panel\nAfter=gamescope-session.target steamvr.service\n'
              '[Service]\nType=simple\nExecStart=/usr/bin/python3 -I -u '+str(bundle/'ui/frame_headset_runtime.py')+'\n'
              'Restart=no\nKillMode=control-group\nTimeoutStopSec=45\n')
            receipt.write_text(json.dumps({'managedBy':'Frame Control','version':digest[:16]})+'\n')
            systemd('daemon-reload')
            systemd('start','frame-control-headset.service')
            result = show()
        except Exception:
            subprocess.run(['systemctl','--user','stop','frame-control-headset.service'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if bundle.exists(): shutil.rmtree(bundle)
            if old.exists(): old.rename(bundle)
            if previous_unit is None: unit.unlink(missing_ok=True)
            else: unit.write_bytes(previous_unit)
            if previous_receipt is None: receipt.unlink(missing_ok=True)
            else: receipt.write_bytes(previous_receipt)
            subprocess.run(['systemctl','--user','daemon-reload'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if previous_unit: subprocess.run(['systemctl','--user','start','frame-control-headset.service'],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            raise
        if old.exists(): shutil.rmtree(old)
        print(json.dumps({'message':'Installed Frame Control on the headset. '+result['message'],
                          'version':digest[:16],'overlay':overlay}))
finally:
    upload.unlink(missing_ok=True)
    if stage.exists(): shutil.rmtree(stage)
'''


def bundle():
    """Pack app code shipped with the desktop app; never include user data."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as archive:
        required = set(PANEL_REQUIRED)
        for dirname, patterns in ARCHIVE_DIRS.items():
            folder = ROOT / dirname
            for path in sorted({p for pattern in patterns for p in folder.glob(pattern)}):
                rel = path.relative_to(ROOT)
                if (not path.is_file() or path.is_symlink() or '__pycache__' in rel.parts
                        or any((ROOT / parent).is_symlink() for parent in rel.parents)):
                    continue
                if path.stat().st_size > MAX_MEMBER:
                    raise ValueError(f'Headset file is too large. Check {rel}')
                name = rel.as_posix()
                data = path.read_bytes()
                if name == 'ui/local-bin/ssh':
                    # Windows resources can lose the executable bit and use CRLF.
                    data = data.replace(b'\r\n', b'\n')
                if data:
                    required.discard(name)
                info = tarfile.TarInfo(name)
                info.size, info.mtime, info.uid, info.gid = len(data), 0, 0, 0
                info.mode = 0o755 if name == 'ui/local-bin/ssh' or path.stat().st_mode & 0o111 else 0o644
                archive.addfile(info, io.BytesIO(data))
        if (ROOT / 'ui').exists() and required:
            raise ValueError('Missing headset resources ' + ', '.join(sorted(required)))
    with io.BytesIO() as out:
        with gzip.GzipFile(fileobj=out, mode='wb', mtime=0) as gz:
            gz.write(raw.getvalue())
        data = out.getvalue()
    if len(data) > MAX_ARCHIVE:
        raise ValueError('Headset app bundle is too large')
    return data


def _parse_reply(raw, label):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as e:
        raise ValueError(f'Invalid {label}') from e
    if not isinstance(data, dict):
        raise ValueError(f'Invalid {label}')
    return data


def status(ssh):
    return _parse_reply(ssh('python3 -', stdin=PROBE, timeout=15), 'headset status response')


def change(ssh, action):
    if not isinstance(action, str) or action not in ('install', 'update', 'open', 'close', 'remove'):
        raise ValueError('Invalid headset panel action')
    current = status(ssh)
    if action in ('install', 'update', 'open') and (current.get('arch') != 'aarch64' or current.get('variant') != 'vr'):
        raise ValueError('This feature needs a Steam Frame running Frame OS')
    data = bundle() if action in ('install', 'update') else None
    digest = hashlib.sha256(data or b'').hexdigest()
    token = secrets.token_hex(12)
    remote = '/tmp/frame-control-headset-' + token
    try:
        if data is not None:
            ssh('umask 077; cat > ' + remote, stdin=data, text=False, timeout=120)
        return _parse_reply(ssh(f'python3 - {action} {token} {digest}', stdin=APPLY, timeout=100),
                            'headset panel response')
    finally:
        if data is not None:
            try: ssh('rm -f ' + remote, timeout=10)
            except Exception: pass
