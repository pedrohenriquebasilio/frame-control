"""Android apps on the Frame, each in its own persistent Lepton instance.

Every APK gets ~/Applications/Android/<package>/ on the Frame with app.apk,
launch.sh (frame/android/lepton-app.sh), instance.id, meta.json and, for 2D
apps, the lepton-show-flatscreen marker; plus a non-Steam shortcut, so it shows
in the Steam library and gets its own SteamVR panel. Nothing goes through
Lepton Development, which wipes its apps on exit. See docs/apks.md.

Python stdlib only. CLI: python3 ui/frame_android.py
  install APK [SPLIT.apk ...] [--vr|--flat] [--no-xr-compat] | info APK | versions APK-or-PKG
  install-obb PKG OBB [OBB ...] | backup-data PKG ARCHIVE | restore-data PKG ARCHIVE
  refresh-art PKG|--all | patch SRC DST [--add NAME=PATH ...] | runtimes | list | launch PKG | stop PKG | remove PKG | probe PKG
"""
import base64, gzip, json, os, re, shlex, shutil, struct, subprocess, sys, threading, time, zlib

import frame_apk
import frame_artwork
import frame_host
import tempfile
import uuid
import zipfile
from frame_apk_vr import add_launcher_category, drop_split_required
from frame_apk_sign import repack

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRAME = os.environ.get('FRAME_ALIAS', 'frame')
TMP_PREFIX = 'frame-vr-'  # then the server's PID, so server.sweep_tmp can clear a stopped run's patched APK
APPS_DIR = 'Applications/Android'          # relative to the Frame's $HOME
COMPAT = '.local/share/Steam/steamapps/compatdata'
SHADERS = '.local/share/Steam/steamapps/shadercache'
LAUNCHER = os.path.join(ROOT, 'frame', 'android', 'lepton-app.sh')
SHORTCUTS = os.path.join(ROOT, 'frame', 'android', 'steam_shortcuts.py')
# OpenXR API layer that lets OpenXR 1.1 apps run on SteamVR's 1.0-only Android
# runtime (frame/openxr-compat, docs/vr-apks.md). Injected into VR APKs.
XR_COMPAT = os.path.join(ROOT, 'frame', 'openxr-compat')
XR_COMPAT_FILES = {
    'assets/openxr/1/api_layers/implicit.d/XrApiLayer_FRAME_compat.json': 'XrApiLayer_FRAME_compat.json',
    # Gzipped in the repo and the app; see frame/openxr-compat/build.sh for why.
    'lib/arm64-v8a/libXrApiLayer_FRAME_compat.so': 'prebuilt/arm64-v8a/libXrApiLayer_FRAME_compat.so.gz',
}
PKG_RE = re.compile(r'^[A-Za-z][\w]*(\.[A-Za-z_][\w]*)+$', re.ASCII)
LEPTON_ANDROID = 11
LEPTON_API = 30
SSH_OPTS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8']


def _valid_pkg(pkg):
    return isinstance(pkg, str) and bool(PKG_RE.fullmatch(pkg))


class FrameError(RuntimeError):
    pass


class LayerMissing(FrameError):
    """The OpenXR compatibility layer's files aren't in this copy of Frame Control."""


LAYER_MISSING = ("Frame Control's OpenXR compatibility layer is missing from this copy "
                 "(frame/openxr-compat/prebuilt); reinstall Frame Control, or in a source "
                 "checkout run frame/openxr-compat/build.sh")
LAYER_MISSING_NOTE = ("Installed without the OpenXR compatibility layer, which is missing from this "
                      "copy of Frame Control; apps that need OpenXR 1.1 may not start. Reinstalling "
                      "Frame Control restores it.")


def ssh(cmd, input=None, timeout=120):
    try:
        # No inherited stdin (see server.ssh): Windows' ssh.exe would wait on it.
        feed = {'input': input} if input is not None else {'stdin': subprocess.DEVNULL}
        # The Frame writes UTF-8, whatever this computer's code page (Windows would decode it as
        # cp1252). errors='replace': stray bytes (a file name) mustn't turn a failed command, or
        # one that worked, into a UnicodeDecodeError.
        text = ({'text': True, 'encoding': 'utf-8', 'errors': 'replace'}
                if isinstance(input, str) or input is None else {})
        p = frame_host.run_ssh(['ssh', *SSH_OPTS, FRAME, cmd], capture_output=True, **feed,
                               timeout=timeout, **text)
    except subprocess.TimeoutExpired:
        raise frame_host.link_failure(FrameError(f'timed out talking to {FRAME}'))
    except OSError as e:
        raise FrameError(f'could not run ssh to {FRAME}: {e}') from e
    if p.returncode != 0:
        # Bytes input gives bytes output: decode it, so the message isn't "b'...'".
        stderr, stdout = (v if isinstance(v, str) else (v or b'').decode(errors='replace')
                          for v in (p.stderr, p.stdout))
        error = FrameError((stderr or stdout or frame_host.ssh_exit_message(p.returncode)).strip()[-600:])
        raise frame_host.link_failure(error) if frame_host.ssh_link_failed(p.returncode, stderr, stdout) else error
    return p.stdout


def shortcut_tool(*args, timeout=60):
    with open(SHORTCUTS, encoding='utf-8') as f:
        script = f.read()
    if args and args[0] == 'render':
        with open(os.path.join(ROOT, 'frame/android/library_artwork.js'), encoding='utf-8') as f:
            script = 'ART_RENDERER = ' + repr(f.read()) + '\n' + script
    return ssh('python3 - ' + ' '.join(shlex.quote(a) for a in args), input=script,
               timeout=timeout).strip()


def instance_id(pkg):
    # Stable per package, well above real Steam app ids, below 2^32. T3 Code's
    # hand-picked 2873873873 sits outside this range.
    return 2800000000 + zlib.crc32(pkg.encode()) % 70000000


def game_id(shortcut_appid):
    return (int(shortcut_appid) << 32) | 0x02000000


def apk_info(path):
    """Package, label, version, native ABIs and the best PNG icon inside the APK."""
    try:
        return frame_apk.apk_info(path)
    except frame_apk.ApkError as e:
        raise FrameError(f'{os.path.basename(path)}: {e}')


def xr_compat_files(apk_path):
    """The layer's files to add, or {} if the APK has no OpenXR loader or already has the layer."""
    try:
        with zipfile.ZipFile(apk_path) as z:
            names = set(z.namelist())
    except (OSError, zipfile.BadZipFile, struct.error, EOFError, RuntimeError) as e:
        raise FrameError(f'{os.path.basename(str(apk_path))}: {e}') from e
    if 'lib/arm64-v8a/libopenxr_loader.so' not in names or names & set(XR_COMPAT_FILES):
        return {}
    add = {}
    for entry, rel in XR_COMPAT_FILES.items():
        try:
            with open(os.path.join(XR_COMPAT, rel), 'rb') as f:
                data = f.read()
            add[entry] = gzip.decompress(data) if rel.endswith('.gz') else data
        except (OSError, EOFError, zlib.error):  # gzip.BadGzipFile is an OSError
            add[entry] = b''
        if not add[entry]:  # missing, unreadable (antivirus, permissions) or truncated
            raise LayerMissing(LAYER_MISSING)
    return add


def layer_note(meta):
    """The missing-layer warning for an install's completion message, or ''."""
    return LAYER_MISSING_NOTE if LAYER_MISSING_NOTE in ((meta or {}).get('vr_issues') or []) else ''


UNSUPPORTED_FEATURES = {
    'android.hardware.type.watch': 'Wear OS smartwatch hardware',
    'android.hardware.type.automotive': 'Android Automotive OS hardware',
    'android.hardware.telephony': 'cellular telephony hardware',
    'android.hardware.telephony.gsm': 'GSM cellular hardware',
    'android.hardware.telephony.cdma': 'CDMA cellular hardware',
    'android.hardware.nfc': 'NFC hardware',
    'android.hardware.nfc.hce': 'NFC host card emulation hardware',
    'android.hardware.fingerprint': 'fingerprint sensor hardware',
    'android.hardware.biometrics.face': 'face-biometric hardware',
    'android.hardware.camera.flash': 'camera flash hardware',
}
UNSUPPORTED_LIBRARIES = {
    'com.google.android.maps': 'legacy Google Maps shared library',
    'com.google.android.wearable': 'Wear OS shared library',
    'com.google.android.things': 'Android Things shared library',
    'com.amazon.device.messaging': 'Amazon Device Messaging shared library',
    'com.sec.android.app.multiwindow': 'Samsung MultiWindow shared library',
}
SPACE_HEADROOM_MIN = 256 * 1024**2   # 256 MiB minimum reserve for Lepton boot, artwork and SteamOS safety
SPACE_HEADROOM_RATIO = 0.15          # 15% overhead for APK/dex/native unpacking and temp files
SPACE_HEADROOM_MAX = 2 * 1024**3     # cap extra headroom at 2 GiB for multi-GB games


def format_bytes(num_bytes):
    """Human-readable size for preflight storage diagnostics."""
    n = max(0, int(num_bytes))
    if n >= 1024**3:
        gb = n / 1024**3
        return f'{gb:.1f} GB' if gb >= 10 else f'{gb:.2f} GB'
    if n >= 1024**2:
        return f'{max(1, round(n / 1024**2))} MB'
    if n >= 1024:
        return f'{max(1, round(n / 1024))} KB'
    return f'{n} B'


def headset_space_headroom(payload_bytes):
    """Recommended free-space headroom on the Frame for payload_bytes."""
    payload = max(0, int(payload_bytes))
    if payload <= 0:
        return 0
    return min(SPACE_HEADROOM_MAX, max(SPACE_HEADROOM_MIN, int(payload * SPACE_HEADROOM_RATIO)))


def headset_space_required(apk_bytes=0, obb_bytes=0, headroom=None):
    """Total free bytes required on the Frame for APK + OBB payload plus headroom."""
    payload = max(0, int(apk_bytes)) + max(0, int(obb_bytes))
    if payload <= 0:
        return 0
    reserve = headset_space_headroom(payload) if headroom is None else max(0, int(headroom))
    return payload + reserve


def _local_file_size(path):
    try:
        return os.path.getsize(path)
    except (OSError, TypeError, ValueError):
        return 0


def headset_free_bytes(target=APPS_DIR):
    """Available bytes on the Frame filesystem holding target (relative to $HOME, or absolute).

    Walks up to the nearest existing directory (e.g. $HOME on a fresh Frame before
    ~/Applications/Android exists). Returns None if the remote reply is not a readable
    POSIX df block count.
    """
    if not target or target == '$HOME':
        probe = 'd="$HOME"'
    elif str(target).startswith('/'):
        probe = f'd={shlex.quote(str(target))}'
    else:
        rel = str(target).lstrip('/')
        probe = f'd="$HOME"/{shlex.quote(rel)}'
    cmd = (f'{probe}; while [ ! -e "$d" ] && [ "$d" != "/" ]; do d=$(dirname "$d"); done; '
           'df -Pk "$d" 2>/dev/null | awk \'NR==2 {print $4}\'')
    out = ssh(cmd, timeout=30).strip()
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not lines or not lines[-1].isascii() or not lines[-1].isdigit():
        return None
    return int(lines[-1]) * 1024


def check_headset_space(apk_bytes=0, obb_bytes=0, label=None, target=APPS_DIR, headroom=None, free_bytes=None):
    """Fail fast before copying large APK/OBB payloads if the Frame lacks free space."""
    payload = max(0, int(apk_bytes)) + max(0, int(obb_bytes))
    if payload <= 0:
        return None
    reserve = headset_space_headroom(payload) if headroom is None else max(0, int(headroom))
    needed = payload + reserve
    available = headset_free_bytes(target) if free_bytes is None else free_bytes
    if available is None:
        return {'payload': payload, 'headroom': reserve, 'required': needed,
                'available': None, 'target': target}
    if available < needed:
        shortfall = needed - available
        what = label or 'this Android app'
        where = (f'~/{target}' if target and not str(target).startswith(('/', '~', '$'))
                 else (target or '/home'))
        raise FrameError(
            f'Not enough free space on the Frame to install {what}: needs about {format_bytes(needed)} '
            f'({format_bytes(payload)} files + {format_bytes(reserve)} headroom), '
            f'but only {format_bytes(available)} is available at {where}. '
            f'Free up at least {format_bytes(shortfall)} on the Frame (for example, remove unused games '
            'in Storage) and try again.'
        )
    return {'payload': payload, 'headroom': reserve, 'required': needed,
            'available': available, 'target': target}


def runtimes():
    """Probe with the exact launcher shipped to Steam. Do not execute remote app files."""
    with open(LAUNCHER, encoding='utf-8') as f:
        reply = ssh('bash -s -- --runtimes', input=f.read(), timeout=20)
    try:
        rows = json.loads(reply)
        if (isinstance(rows, list) and len(rows) == 2 and
                all(isinstance(r, dict) and r.get('api') == api and r.get('appid') == appid
                    and r.get('state') in ('ready', 'missing', 'unavailable')
                    for r, (api, appid) in zip(rows, [(30, 3029110), (34, 5181730)]))):
            return rows
    except (ValueError, TypeError):
        pass
    raise FrameError('Could not check Lepton on the Frame. Reconnect and try again.')


def require_runtime(api):
    tool = next((r for r in runtimes() if r['api'] == api), None)
    if not tool:
        raise FrameError('Unknown Lepton runtime. Check the installation before retrying.')
    if tool['state'] != 'ready':
        why = 'download missing' if tool['state'] == 'missing' else 'unavailable or incomplete'
        raise FrameError(f"{tool['name']} {why}. Install or verify {tool['name']} "
                         f"(Steam app {tool['appid']}) on the Frame, then retry.")
    return tool


def install_runtime(info, existing):
    minimum = info.get('min_sdk')
    api = 34 if type(minimum) is int and minimum > LEPTON_API else LEPTON_API
    if existing:
        api = existing.get('lepton_api', LEPTON_API)
    else:
        # --keep-data removes meta.json. Unmarked legacy data belongs to Lepton 11.
        data = f"{COMPAT}/{instance_id(info['package'])}"
        saved = ssh(f'if [ -f {data}/.frame-lepton14 ]; then echo 34; '
                    f'elif [ -e {data} ]; then echo 30; fi').strip()
        if saved in ('30', '34'):
            api = int(saved)
    if type(api) is not int or (type(minimum) is int and minimum > api):
        raise FrameError('This APK needs a different Lepton runtime. Keep the installed version '
                         'or choose a build compatible with its Android data.')
    return require_runtime(api)


def newer_android_message(label, min_sdk):
    return (f'{label} needs Android API {min_sdk}. This check targets Lepton {LEPTON_ANDROID} (API {LEPTON_API}). '
            'Choose an arm64-v8a build for API 30 or earlier, or check a local APK with Lepton 14 on the Frame.')


def check_installable(info, has_splits=False, *, connected=False):
    label = info.get('label') or info.get('package') or 'This APK'
    split = info.get('split')
    if split:
        if info.get('is_feature_split'):
            raise FrameError(
                f'{label} ({split}) is a feature split APK, not a standalone base APK. '
                'Frame Control cannot install feature splits; download a standalone or universal arm64-v8a APK instead.'
            )
        raise FrameError(
            f'{label} ({split}) is a split APK missing its base APK. '
            'Include the base APK alongside its splits, or download a standalone/universal arm64-v8a APK instead.'
        )
    if info.get('split_required') and not has_splits:
        types = info.get('required_split_types') or []
        detail = f' ({", ".join(types)})' if types else ''
        raise FrameError(
            f'{label} requires split APKs{detail} and cannot run from the base APK alone. '
            'Include the matching arm64-v8a/asset split APKs together (or download a standalone/universal arm64-v8a APK).'
        )
    min_sdk = info.get('min_sdk')
    if isinstance(min_sdk, int) and not isinstance(min_sdk, bool) and min_sdk > LEPTON_API:
        if min_sdk > 34:
            raise FrameError(f'{label} needs Android API {min_sdk}. Frame Control supports up to Android 14 (API 34).')
        if not connected:
            raise FrameError(newer_android_message(label, min_sdk))
        try:
            require_runtime(34)
        except FrameError as e:
            raise FrameError(f'{label} needs Android API {min_sdk}. {e}') from e
    abis = info.get('abis') or []
    if abis and 'arm64-v8a' not in abis:
        # Sites that offer one APK per ABI (Grayjay: arm64-v8a, armeabi-v7a, x86, x86_64,
        # universal) leave the choice to the user; say which file to fetch instead.
        raise FrameError(f"{label} has no arm64-v8a build ({', '.join(abis)}); Lepton is 64-bit ARM only. "
                         "This file is for other devices: download the APK marked arm64-v8a "
                         "(or arm64, or universal) and install that instead")
    bad_features = [(f, UNSUPPORTED_FEATURES[f]) for f in (info.get('required_features') or [])
                    if f in UNSUPPORTED_FEATURES]
    if bad_features:
        summary = ', '.join(f'{desc} ({feat})' for feat, desc in bad_features)
        raise FrameError(
            f'{label} requires unsupported hardware/platform features on the Frame: {summary}. '
            'Lepton on Steam Frame does not provide these features; use a standard Android or VR arm64-v8a build instead.'
        )
    bad_libs = [(lib, UNSUPPORTED_LIBRARIES[lib]) for lib in (info.get('required_libraries') or [])
                if lib in UNSUPPORTED_LIBRARIES]
    if bad_libs:
        summary = ', '.join(f'{desc} ({lib})' for lib, desc in bad_libs)
        raise FrameError(
            f'{label} requires shared Android libraries missing from Lepton: {summary}. '
            'Android will reject it with INSTALL_FAILED_MISSING_SHARED_LIBRARY; use a build without these vendor dependencies instead.'
        )


# Installs are rare; one at a time avoids every race. Reentrant so a caller (a Quest import's
# final checks and data copy) can hold it around install_obb and install, which take it too.
_install_lock = threading.RLock()
# The slowest transfer a copy is allowed before it times out, in bytes a second (about 4 Mbit/s,
# a slow or busy Wi-Fi link). A fixed 10 minutes failed any APK over about 300 MB at that rate.
COPY_MIN_RATE = 512 * 1024


def _copy(src, dest, executable=False, timeout=600):
    """Copy a local file to the Frame: rsync where installed (not on Windows), else scp.
    timeout is the least time allowed; a large file gets longer (COPY_MIN_RATE)."""
    name = os.path.basename(src)
    try:
        timeout = max(timeout, os.path.getsize(src) / COPY_MIN_RATE)
    except OSError:
        pass  # rsync or scp says what's wrong with the file
    rsync = None if frame_host.WINDOWS else shutil.which('rsync')  # see server.push_file
    if rsync:
        cmd = ['rsync', '-a', *(['--chmod=u+x'] if executable else []),
               '-e', shlex.join(['ssh', *SSH_OPTS]), src, f'{FRAME}:{dest}']
    else:
        cmd = ['scp', *SSH_OPTS, src, f'{FRAME}:{dest}']
    try:
        frame_host.run_ssh(cmd, check=True, capture_output=True, stdin=subprocess.DEVNULL, text=True,
                           encoding='utf-8', errors='replace', timeout=timeout)
    except subprocess.TimeoutExpired:
        raise FrameError(f'copying {name} to the Frame timed out')
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()[-300:]
        if 'no space left' in stderr.lower() or 'enospc' in stderr.lower():
            raise FrameError(f'Not enough free space on the Frame while copying {name} ({stderr}). '
                             'Free up space on the Frame and try again.') from e
        raise FrameError(f'copying {name} to the Frame failed: {stderr}')
    except OSError as e:
        raise FrameError(f'copying {name} to the Frame failed: {e}') from e
    if executable and not rsync:
        ssh(f'chmod u+x {shlex.quote(dest)}')


def _shortcut_ids():
    try:
        items = json.loads(shortcut_tool('list'))
    except ValueError as e:
        raise FrameError(f'could not read the Steam shortcut list: {e}') from e
    if not isinstance(items, list):
        raise FrameError('could not read the Steam shortcut list: expected a list')
    ids = set()
    for item in items:
        appid = _int(item.get('appid')) if isinstance(item, dict) else None
        if appid is None:
            raise FrameError('could not read the Steam shortcut list: invalid appid')
        ids.add(appid)
    return ids


def _write_meta(d, meta):
    # Write then rename, so a dropped connection can't leave torn JSON behind.
    ssh(f'cat > {d}/meta.json.tmp && flock -x {d} mv {d}/meta.json.tmp {d}/meta.json', input=json.dumps(meta, indent=1))


# Only files this installer owns. Lepton compatdata and any other files beside
# the app (including user data) are never part of update rollback.
UPDATE_FILES = ('app.apk', 'launch.sh', 'instance.id', 'lepton-show-flatscreen',
                'shortcut.id', 'meta.json')
RENDERED_ART = tuple(f'artwork/{slot}.{ext}' for slot in frame_artwork.SLOTS for ext in ('png', 'jpg'))
SOURCE_ART = tuple(f'artwork/source-{slot}.{ext}'
                   for slot in (*frame_artwork.SLOTS, 'banner', 'feature_graphic', 'screenshot')
                   for ext in ('png', 'jpg', 'gif'))
INSTALL_ART = ('artwork/input.json', *RENDERED_ART, *SOURCE_ART)
CUSTOM_ART = tuple(f'artwork/custom/{slot}.{ext}' for slot in frame_artwork.SLOTS for ext in ('png', 'jpg', 'gif'))
UPDATE_ART = (*INSTALL_ART, *CUSTOM_ART)


def _publish_first(directory, stage, files):
    """Keep each staged inode as proof of ownership until registration succeeds."""
    ssh(f'set -eu; test ! -L {directory}; test ! -L {stage}; test ! -L {stage}/artwork; test ! -L {directory}/artwork; '
        f'for file in {" ".join(files)}; do '
        f'test -f {stage}/"$file"; test ! -L {stage}/"$file"; '
        f'ln -T {stage}/"$file" {directory}/"$file"; done')


def _register_first(directory, stage, meta, published):
    """Publish registration last, while the launcher still belongs to this attempt."""
    _write_meta(stage, meta)
    marker = f'{directory}/lepton-show-flatscreen'
    check_mode = '' if meta['flatscreen'] else f'test ! -e {marker}; test ! -L {marker}; '
    ssh(f'set -euC; test ! -L {directory}; test ! -L {stage}; exec 9< {directory}; flock -x 9; '
        f'for file in {" ".join(published)}; do test ! -L {directory}/"$file"; '
        f'test {stage}/"$file" -ef {directory}/"$file"; done; {check_mode}'
        f'test "$(cat {directory}/instance.id)" = {meta["instance"]}; '
        f'printf %s {meta["shortcut"]} > {stage}/shortcut.id; '
        f'ln -T {stage}/shortcut.id {directory}/shortcut.id; ln -T {stage}/meta.json {directory}/meta.json')


def _finish_first(directory, stage, failed):
    """Discard private staging and, on failure, only our still-linked publications."""
    files = (*UPDATE_FILES, *INSTALL_ART, 'meta.json.tmp', *(path + '.tmp' for path in RENDERED_ART))
    undo = (f'if [ ! -L {directory}/"$file" ] && [ {stage}/"$file" -ef {directory}/"$file" ]; '
            f'then rm -f {directory}/"$file"; fi; ') if failed else ''
    ssh(f'set -eu; test ! -L {directory}; test ! -L {stage}; test ! -L {stage}/artwork; '
        f'exec 9< {directory}; flock -x 9; test ! -L {directory}/artwork; '
        f'for file in {" ".join(files)}; do if [ -f {stage}/"$file" ] && [ ! -L {stage}/"$file" ]; then '
        + undo + f'rm -f {stage}/"$file"; fi; done; rmdir {stage}/artwork {stage}'
        + (f'; rmdir {directory}/artwork {directory}' if failed else ''), timeout=30)


class UpdateRecoveryPending(FrameError):
    """A new attempt does not own, and must not rewrite, an earlier recovery."""


def _update_guard(d):
    return (f'if [ -e {d}/update-recovery.json ] || [ -e {d}/.frame-update-backup ]; '
            'then echo FRAME_UPDATE_RECOVERY_PENDING; exit 0; fi; ')


def _check_update_guard(reply, d):
    if reply.strip() == 'FRAME_UPDATE_RECOVERY_PENDING':
        pkg = d.rsplit('/', 1)[-1]
        raise UpdateRecoveryPending(f'Pending APK update recovery at {d}; prior record and backup preserved. '
                                    f'Repair with `python3 ui/frame_android.py refresh-art {pkg}` before retrying')


def _backup_update(d):
    backup = f'{d}/.frame-update-backup'
    files = ' '.join((*UPDATE_FILES[1:], *UPDATE_ART))
    # The APK is only ever replaced by rename, so a hard link keeps its old bytes
    # without a second multi-gigabyte copy. Smaller mutable files need copies.
    reply = ssh(_update_guard(d) + f'set -eu; exec 9< {d}; flock -x 9; ' + _update_guard(d) +
        f'test ! -L {d}/artwork; test ! -L {d}/artwork/custom; '
        f'mkdir {backup}; mkdir -p {backup}/artwork/custom; ln {d}/app.apk {backup}/app.apk; '
        f'for file in {files}; do test ! -L {d}/"$file"; if [ -e {d}/"$file" ]; then '
        f'test -f {d}/"$file"; cp -p {d}/"$file" {backup}/"$file"; fi; done; '
        f'touch {backup}/ready', timeout=120)
    _check_update_guard(reply, d)


def _restore_update(d, keep_backup=False):
    backup = f'{d}/.frame-update-backup'
    # Retain the snapshot if any restore step fails, so refresh-art can retry.
    ssh(f'set -eu; test -f {backup}/ready; '
        f'test ! -L {d}/artwork; test ! -L {d}/artwork/custom; '
        f'test ! -L {backup}/artwork; test ! -L {backup}/artwork/custom; '
        f'for file in {" ".join((*UPDATE_FILES, *UPDATE_ART))}; do '
        f'test ! -L {backup}/"$file"; '
        f'case "$file" in artwork/*) test -f {backup}/"$file" || continue; mkdir -p {d}/"${{file%/*}}";; esac; '
        f'rm -f {d}/"$file"; '
        f'if [ -f {backup}/"$file" ]; then cp -p {backup}/"$file" {d}/"$file"; fi; done; '
        f'rm -f {d}/meta.json.tmp; '
        + ('' if keep_backup else f'rm -rf {backup}'), timeout=120)


def _finish_update_recovery(d):
    # The durable repair_completed checkpoint is written before this command.
    # A partial cleanup or lost reply can then be retried without another restore.
    ssh(f'rm -rf {d}/.frame-update-backup && '
        f'rm -f {d}/update-recovery.json {d}/update-recovery.json.tmp', timeout=30)


# Called after every install, worked or not, as fn(info, meta, error, seconds):
# info is None if the APK couldn't be read, meta None and error set if it failed.
install_hooks = []


# Split APK members that belong to the split itself, not the app: never merged.
SPLIT_OWN = re.compile(r'^(AndroidManifest\.xml|stamp-cert-sha256|META-INF/.*)$')
# What a mergeable split may add: native libraries and assets, nothing else.
SPLIT_ADDS = re.compile(r'^(lib/[^/]+/[^/]+\.so|assets/.*[^/])$')
# Manifest elements a config or install-time asset split carries. Anything else (an
# activity, service, uses-library...) belongs to a feature split, which needs its manifest.
SPLIT_TAGS = {'manifest', 'application', 'uses-sdk', 'module', 'delivery', 'install-time', 'fusing'}
# Every merged byte is held in memory while the APK is repacked and signed (as for every
# patched APK), so splits are bounded by what's actually inflated, not only the headers.
MAX_SPLIT_MEMBER = 512 * 1024**2
MAX_SPLIT_TOTAL = 1024**3


def _split_manifest(path, name):
    """(package, split name) from a split APK's manifest, refusing splits that declare
    anything the merged app would lose with that manifest."""
    with zipfile.ZipFile(path) as z:
        elements = frame_apk.manifest_elements(frame_apk._read(z, 'AndroidManifest.xml', frame_apk.MAX_MANIFEST))
    attrs = next((a for tag, a in elements if tag == 'manifest'), {})
    split = (attrs.get('split') or (None, None, None))[2]
    if frame_apk._manifest_bool(attrs.get('isFeatureSplit'), False):
        raise FrameError(f'{name} ({split or "split"}) is a feature split with its own code and manifest; '
                         'Frame Control can only merge splits that add native libraries or assets. '
                         'Download a standalone or universal arm64-v8a APK instead.')
    extra = sorted({tag for tag, _ in elements if tag not in SPLIT_TAGS})
    if extra:
        raise FrameError(f'{name} ({split or "split"}) declares <{">, <".join(extra)}> in its manifest; '
                         'Frame Control can only merge splits that add native libraries or assets. '
                         'Download a standalone or universal arm64-v8a APK instead.')
    return (attrs.get('package') or (None, None, None))[2], split


def split_entries(base, splits):
    """What merging splits into base adds: {entry name: (split path, entry name, size)}.

    Lepton runs one APK per instance, so a split app is merged into one APK. Only splits
    that add native libraries (the arm64 ABI split) or install-time assets can be: a split
    with code, components or resources (screen density, language) needs its own manifest
    or resource table, which Frame Control doesn't merge, so those are refused."""
    try:
        with zipfile.ZipFile(base) as z:
            taken = set(z.namelist())
        package = apk_info(base)['package']
        plan, total = {}, 0
        for path in splits:
            name = os.path.basename(path)
            split_pkg, split_name = _split_manifest(path, name)
            label = f'{name} ({split_name or "split"})'
            if split_pkg != package:
                raise FrameError(f'{name} is not part of {package} (it says {split_pkg or "nothing"})')
            with zipfile.ZipFile(path) as z:
                for member in z.infolist():
                    entry = member.filename
                    if entry.endswith('/') or SPLIT_OWN.fullmatch(entry):
                        continue
                    if entry == 'resources.arsc':
                        # A config split for native code may carry an empty table; any resource needs merging.
                        if not resources_empty(frame_apk._read(z, entry, frame_apk.MAX_ARSC)):
                            raise FrameError(f'{label} holds screen-density or language resources; Frame Control '
                                             'can only merge splits that add native libraries or assets. '
                                             'Download a standalone or universal arm64-v8a APK instead.')
                        continue
                    if entry.startswith('res/'):
                        raise FrameError(f'{label} holds screen-density or language resources ({entry}); Frame '
                                         'Control can only merge splits that add native libraries or assets. '
                                         'Download a standalone or universal arm64-v8a APK instead.')
                    if re.fullmatch(r'classes[0-9]*\.dex', entry):
                        raise FrameError(f'{label} contains code ({entry}); Frame Control can only merge splits '
                                         'that add native libraries or assets. '
                                         'Download a standalone or universal arm64-v8a APK instead.')
                    if not SPLIT_ADDS.fullmatch(entry):
                        raise FrameError(f'{label} contains {entry}; Frame Control can only merge splits that '
                                         'add native libraries or assets. '
                                         'Download a standalone or universal arm64-v8a APK instead.')
                    if entry in taken:
                        raise FrameError(f'{name} and another part of the app both contain {entry}')
                    if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise FrameError(f'{entry} in {name} uses a compression Android does not')
                    if member.file_size > MAX_SPLIT_MEMBER:
                        raise FrameError(f'{entry} in {name} is {member.file_size / 1024**2:.0f} MB, more than '
                                         f'Frame Control merges ({MAX_SPLIT_MEMBER // 1024**2} MB)')
                    total += member.file_size
                    if total > MAX_SPLIT_TOTAL:
                        raise FrameError(f'the split APKs add more than {MAX_SPLIT_TOTAL // 1024**3} GB, more than '
                                         'Frame Control merges')
                    taken.add(entry)
                    plan[entry] = (path, entry, member.file_size)
        return plan
    except (OSError, zipfile.BadZipFile, struct.error, IndexError, EOFError, RuntimeError, zlib.error,
            frame_apk.ApkError) as e:
        raise FrameError(f'could not read the split APKs: {e}') from e


def resources_empty(data):
    """True only for a resource table that provably defines nothing: every type chunk's
    entries absent. Bags (styles, plurals) count, and anything not understood counts too."""
    def covered(start, end):
        chunks, at = [], start
        for chunk in frame_apk._chunks(data, start, end):
            if chunk[2] != at:
                return None
            chunks.append(chunk)
            at = chunk[2] + chunk[3]
        return chunks if at == end else None

    try:
        if len(data) < 12 or struct.unpack_from('<H', data, 0)[0] != 0x0002:
            return False
        top = covered(struct.unpack_from('<H', data, 2)[0], len(data))
        if top is None:
            return False
        for ctype, _, off, size in top:
            if ctype == 0x0001:  # the global string pool
                continue
            if ctype != 0x0200:
                return False
            inner = covered(off + struct.unpack_from('<H', data, off + 2)[0], off + size)
            if inner is None:
                return False
            for kind, hs, t, _ in inner:
                if kind in (0x0001, 0x0202):  # type and key names, type specs
                    continue
                if kind != 0x0201:
                    return False
                flags, count = struct.unpack_from('<xBxxI', data, t + 8)
                if flags & 0x01:  # sparse: only present entries are listed
                    if count:
                        return False
                elif flags & 0x02:
                    if any(o != 0xffff for o in struct.unpack_from(f'<{count}H', data, t + hs)):
                        return False
                elif any(o != 0xffffffff for o in struct.unpack_from(f'<{count}I', data, t + hs)):
                    return False
        return True
    except (struct.error, IndexError):
        return False


def _zip64_sizes(extra, usize, csize):
    """(uncompressed, compressed) with 0xffffffff fields taken from a ZIP64 extra field."""
    at = 0
    while at + 4 <= len(extra):
        kind, length = struct.unpack_from('<HH', extra, at)
        body = extra[at + 4:at + 4 + length]
        if kind == 0x0001:
            values, pos = [], 0
            for field in (usize, csize):
                if field == 0xffffffff:
                    if pos + 8 > len(body):
                        raise FrameError('truncated ZIP64 extra field')
                    values.append(struct.unpack_from('<Q', body, pos)[0])
                    pos += 8
                else:
                    values.append(field)
            return tuple(values)
        at += 4 + length
    if 0xffffffff in (usize, csize):
        raise FrameError('ZIP64 sizes without a ZIP64 extra field')
    return usize, csize


def _has_zip64_extra(extra):
    at = 0
    while at + 4 <= len(extra):
        kind, length = struct.unpack_from('<HH', extra, at)
        if kind == 0x0001:
            return True
        at += 4 + length
    return False


def read_member(path, member):
    """A split member's bytes, read from its raw data and checked against both headers.

    The local header must name the same file, with the same method and (unless a data
    descriptor carries them, which is then checked) the same sizes and checksum as the
    central directory; the data must end before the next member; a stored member must be
    exactly its size and a deflated stream must end exactly at the end of its data, with
    nothing after it. Output is bounded by the declared size: never trusts zipfile, which
    stops early at a smaller declared size."""
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo(member)
            starts = sorted({i.header_offset for i in z.infolist()} | {z.start_dir})
    except (KeyError, OSError, zipfile.BadZipFile, struct.error, EOFError, RuntimeError) as e:
        raise FrameError(f'{member} in {os.path.basename(str(path))}: {e}') from e
    name, size = f'{member} in {os.path.basename(path)}', info.file_size
    if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise FrameError(f'{name} is encrypted or uses a compression Android does not')
    if size > MAX_SPLIT_MEMBER or info.compress_size > MAX_SPLIT_MEMBER:
        raise FrameError(f'{name} is larger than Frame Control merges ({MAX_SPLIT_MEMBER // 1024**2} MB)')
    following = next((o for o in starts if o > info.header_offset), None)
    with open(path, 'rb') as raw:
        raw.seek(info.header_offset)
        header = raw.read(30)
        if len(header) != 30 or header[:4] != b'PK\3\4':
            raise FrameError(f'{name}: invalid local ZIP header')
        flags, method, crc, csize, usize, nl, el = struct.unpack_from('<2xHH4xIIIHH', header, 4)
        local_name, extra = raw.read(nl), raw.read(el)
        if local_name != info.orig_filename.encode('utf-8' if flags & 0x800 else 'cp437', 'surrogateescape'):
            raise FrameError(f'{name}: the local header names {local_name.decode("utf-8", "replace")!r}')
        if method != info.compress_type or (flags & 0x08) != (info.flag_bits & 0x08):
            raise FrameError(f'{name} does not match its header (local and central entries differ)')
        start = info.header_offset + 30 + nl + el
        compressed = raw.read(info.compress_size)
        if len(compressed) != info.compress_size:
            raise FrameError(f'{name} is truncated')
        if flags & 0x08:
            # Sizes and checksum follow the data: (signature,) crc, then sizes of 4 bytes each,
            # or 8 for ZIP64. Streaming writers use the ZIP64 form even for small files when
            # sizes weren't known up front, so the width isn't implied by the final sizes: take
            # the layout that matches the central directory and fits before the next entry,
            # preferring one that ends exactly there, then the width the local header implies.
            zip64 = 0xffffffff in (csize, usize) or _has_zip64_extra(extra)
            tail = raw.read(24)
            if len(tail) < 12:
                raise FrameError(f'{name}: truncated data descriptor')
            end = start + info.compress_size
            fits = []
            for signed in (True, False):
                if signed and tail[:4] != b'PK\7\x08':
                    continue
                for width in (20, 12):
                    body = tail[4:4 + width] if signed else tail[:width]
                    if len(body) < width:
                        continue
                    values = struct.unpack_from('<IQQ' if width == 20 else '<III', body)
                    length = width + (4 if signed else 0)
                    if values == (info.CRC, info.compress_size, size) and \
                            (following is None or end + length <= following):
                        exact = following is not None and end + length == following
                        fits.append((not exact, (width == 20) != zip64, length))
            if not fits:
                raise FrameError(f'{name} does not match its header (local and central entries differ, '
                                 'or its data descriptor is truncated)')
            crc, csize, usize = info.CRC, info.compress_size, size
            descriptor = min(fits)[2]
        else:
            usize, csize = _zip64_sizes(extra, usize, csize)
            descriptor = 0
    if (crc, csize, usize) != (info.CRC, info.compress_size, size):
        raise FrameError(f'{name} does not match its header (local and central entries differ)')
    if following is not None and start + info.compress_size + descriptor > following:
        raise FrameError(f'{name} overlaps the next ZIP entry')
    if info.compress_type == zipfile.ZIP_STORED:
        if info.compress_size != size:
            raise FrameError(f'{name} does not match its header (stored {info.compress_size} bytes, says {size})')
        data = compressed
    else:
        inflate = zlib.decompressobj(-15)
        try:
            data = inflate.decompress(compressed, size + 1)
        except zlib.error as e:
            raise FrameError(f'{name} is corrupt: {e}') from e
        if len(data) != size or not inflate.eof or inflate.unconsumed_tail or inflate.unused_data:
            raise FrameError(f'{name} does not match its header (its compressed data is not exactly '
                             f'{size} bytes with nothing after it)')
    if zlib.crc32(data) != info.CRC:
        raise FrameError(f'{name} does not match its checksum')
    return data


def merge_splits(base, splits, dst):
    """One installable APK from a base APK and its splits (see split_entries), re-signed
    with Frame Control's key, without the base's isSplitRequired flag."""
    plan = split_entries(base, splits)
    add, total = {}, 0
    try:
        for entry, (path, member, size) in plan.items():
            data = read_member(path, member)
            total += len(data)
            if total > MAX_SPLIT_TOTAL:
                raise FrameError(f'the split APKs add more than {MAX_SPLIT_TOTAL // 1024**3} GB')
            add[entry] = data
        with zipfile.ZipFile(base) as z:
            original = frame_apk._read(z, 'AndroidManifest.xml', frame_apk.MAX_MANIFEST)
        manifest = drop_split_required(original)
        repack(base, dst, replace={'AndroidManifest.xml': manifest} if manifest != original else None, add=add)
    except (OSError, ValueError, IndexError, struct.error, EOFError, RuntimeError, zlib.error,
            zipfile.BadZipFile, frame_apk.ApkError) as e:
        raise FrameError(f'could not merge the split APKs: {e}') from e
    return {'merged': sorted(os.path.basename(p) for p in splits), 'entries': len(plan)}


def split_size(splits):
    """Bytes a merge adds, from the split headers (merge_splits enforces the real sizes)."""
    total = 0
    for path in splits:
        try:
            with zipfile.ZipFile(path) as z:
                total += sum(m.file_size for m in z.infolist() if SPLIT_ADDS.fullmatch(m.filename))
        except (OSError, zipfile.BadZipFile, struct.error, EOFError, RuntimeError) as e:
            raise FrameError(f'could not read split APK {os.path.basename(str(path))}: {e}') from e
    return total


def install(apk_path, flatscreen=None, name=None, source=None, icon_png=None, xr_compat=None, artwork=None,
            splits=None):
    """splits: the rest of a split APK (base first, as apk_path); merged into one APK first."""
    if splits:
        start = time.time()
        base_info = None
        try:
            base_info = apk_info(apk_path)
            added = split_entries(apk_path, list(splits))
            split_abis = sorted({n.split('/')[1] for n in added if n.startswith('lib/') and n.count('/') >= 2})
            combined_abis = sorted(set(base_info.get('abis') or []) | set(split_abis))
            check_installable(dict(base_info, abis=combined_abis), has_splits=True, connected=True)
        except Exception as e:  # reported like any other failed install
            _after_install(base_info, None, e, start)
            raise
        with tempfile.TemporaryDirectory(prefix=f'{TMP_PREFIX}{os.getpid()}-') as tmp:
            merged = os.path.join(tmp, 'merged.apk')
            try:
                merge_splits(apk_path, list(splits), merged)
            except Exception as e:  # reported like any other failed install
                _after_install(base_info, None, e, start)
                raise
            meta = install(merged, flatscreen, name, source or os.path.basename(apk_path), icon_png, xr_compat, artwork)
            return meta
    start, info = time.time(), None
    try:
        info = apk_info(apk_path)
        if icon_png:
            info['icon_png'] = icon_png
        check_installable(info, connected=True)
        pkg = info['package']
        if not _valid_pkg(pkg):
            raise FrameError(f'unexpected package name {pkg!r}')
        if flatscreen is None:
            flatscreen = not info['vr']
        # VR apps get the OpenXR compatibility layer unless told otherwise; it only
        # changes calls SteamVR would otherwise reject. Without it OpenXR 1.0 apps
        # still run, so a copy of Frame Control that lacks it installs anyway and
        # says so, unless the layer was asked for explicitly.
        add = {}
        if info['vr'] if xr_compat is None else xr_compat:
            try:
                add = xr_compat_files(apk_path)
            except LayerMissing:
                if xr_compat:
                    raise
                info['vr_issues'] = list(info.get('vr_issues') or []) + [LAYER_MISSING_NOTE]
                info['xr_layer_missing'] = True
        with _install_lock:
            if add or info['repairable']:
                with tempfile.TemporaryDirectory(prefix=f'{TMP_PREFIX}{os.getpid()}-') as tmp:
                    patched = os.path.join(tmp, 'app.apk')
                    try:
                        info['patched'] = patch(apk_path, patched, add)['patched']
                    except FrameError as e:
                        raise FrameError(f'could not prepare the APK for the Frame: {e}') from e
                    info['launchable'] = True
                    meta = _install(patched, info, pkg, flatscreen, name, source or os.path.basename(apk_path), artwork)
            else:
                meta = _install(apk_path, info, pkg, flatscreen, name, source, artwork)
    except Exception as e:  # not only FrameError: every failed install is reported
        _after_install(info, None, e, start)
        raise
    _after_install(info, meta, None, start)
    return meta


def _after_install(info, meta, error, start):
    for hook in install_hooks:
        try:
            hook(info, meta, error, time.time() - start)
        except Exception:
            pass  # reporting must never change an install's outcome


def _install(apk_path, info, pkg, flatscreen, name, source, artwork=None):
    d = f'{APPS_DIR}/{pkg}'
    # Outside this attempt's transaction/error handler: a refusal cannot replace
    # an earlier orphan ID, rollback uncertainty, snapshot or recovery record.
    state = ssh(_update_guard(d) + f'if [ -e {d} ] || [ -L {d} ]; then echo FRAME_APP_PRESENT; fi')
    _check_update_guard(state, d)
    apk_size = _local_file_size(apk_path)
    if apk_size:
        check_headset_space(apk_bytes=apk_size, label=name or info['label'], target=APPS_DIR)
    existing = read_meta(pkg)
    if (not existing and state.strip() == 'FRAME_APP_PRESENT') or (existing and existing['package'] != pkg):
        raise FrameError(f'Cannot confirm the existing installation at {d}. Check its metadata before retrying')
    iid = existing['instance'] if existing else instance_id(pkg)
    api = install_runtime(info, existing)['api']
    custom = _read_custom_art(d) if existing and existing.get('custom_artwork') else {}
    try:
        images, art_warnings = frame_artwork.prepare(
            name or info['label'], info.get('icon_png'), artwork,
            **({'custom': custom} if custom else {}))
    except (ValueError, OSError) as e:
        raise FrameError(f'could not prepare artwork: {e}') from e
    ok, created, backed_up, library_started = False, None, False, False
    attempt = f'{d}/.install-{uuid.uuid4().hex}'
    if existing:
        _check_update_guard(ssh(_update_guard(d) + f'test ! -L {d} && test -f {d}/app.apk && test ! -L {d}/app.apk && '
                                f'test ! -L {d}/meta.json && test -f {d}/instance.id && test ! -L {d}/instance.id && '
                                f'test "$(cat {d}/instance.id)" = {iid}'), d)
    else:
        try:
            ssh(f'mkdir -p {APPS_DIR} && mkdir {d} && mkdir -m 700 {attempt} && mkdir {attempt}/artwork {d}/artwork')
        except FrameError as error:
            raise FrameError(f'Cannot claim a new app folder at {d}. Check the installation before retrying: {error}') from error
    upload = attempt if existing else f'{attempt}/app.apk'
    launcher = upload + '.sh' if existing else f'{attempt}/launch.sh'
    snapshot_started = False
    try:
        _copy(apk_path, upload)
        _copy(LAUNCHER, launcher, executable=True, timeout=120)
        marker = f'touch {d}/lepton-show-flatscreen' if flatscreen else f'rm -f {d}/lepton-show-flatscreen'
        if existing:
            snapshot_started = True
            _backup_update(d)
            backed_up = True
            ssh(f'mv -T {upload} {d}/app.apk && mv -T {launcher} {d}/launch.sh && {marker}')
        else:
            ssh(f'set -euC; echo {iid} > {attempt}/instance.id; '
                + (f': > {attempt}/lepton-show-flatscreen' if flatscreen else ':'))
            files = ['app.apk', 'launch.sh', 'instance.id']
            if flatscreen:
                files.append('lepton-show-flatscreen')
            _publish_first(d, attempt, files)
        home = ssh('echo $HOME').strip()
        shortcut = _int((existing or {}).get('shortcut'))
        if not shortcut or shortcut not in _shortcut_ids():
            reply = shortcut_tool('add', name or info['label'], f'{home}/{d}/launch.sh', f'{home}/{d}',
                                  '')
            shortcut = _int(reply.strip().splitlines()[-1] if reply.strip() else None)
            if not shortcut:
                raise FrameError(f'Steam did not return a shortcut id (got {reply[:80]!r})')
            created = shortcut
        library_started = True  # configure can mutate Steam before raising
        presentation = apply_library(shortcut, name or info['label'], d if existing else attempt, images,
                                     publish_to=None if existing else d,
                                     vr=not flatscreen, home=home,
                                     exe=f'{home}/{d}/launch.sh', start_dir=f'{home}/{d}',
                                     details={'package': pkg, 'version': info['version'],
                                              'source': source or os.path.basename(apk_path)},
                                     **({'custom_slots': set(custom)} if custom else {}))
        presentation['warnings'] = art_warnings + presentation.get('warnings', [])
        meta = {'package': pkg, 'label': name or info['label'], 'version': info['version'],
                'version_code': info.get('version_code'), 'lepton_api': api,
                'instance': iid, 'shortcut': shortcut, 'game_id': game_id(shortcut),
                'vr': info.get('vr', False), 'vr_issues': info.get('vr_issues', []),
                'launchable': info.get('launchable', False), 'patched': info.get('patched', []),
                'flatscreen': flatscreen, 'installed': time.strftime('%Y-%m-%dT%H:%M:%S'),
                'source': source or os.path.basename(apk_path),
                'library_warnings': presentation.get('warnings', []),
                'artwork': presentation.get('artwork', {}),
                'custom_artwork': sorted(custom), 'library_version': 2}
        if existing:
            _write_meta(d, meta)
        else:
            _register_first(d, attempt, meta, files)
        if backed_up:
            ssh(f'rm -rf {d}/.frame-update-backup', timeout=30)
        ok = True
        return meta
    except UpdateRecoveryPending:
        raise  # a recovery appeared after preflight; this attempt still owns nothing
    except Exception as error:
        if not existing:
            issues = []
            if created:
                try:
                    shortcut_tool('remove', str(created))
                except Exception:
                    issues.append(f'Check Steam for leftover shortcut {created}')
            try:
                _finish_first(d, attempt, failed=True)
            except Exception:
                issues.append(f'Inspect {d} and preserve or move aside remaining files before retrying')
            if issues:
                raise FrameError(f'{error}. ' + '. '.join(issues)) from error
            raise
        if snapshot_started:
            orphan, cleanup_error = None, None
            if created:
                try:
                    shortcut_tool('remove', str(created))
                except Exception as e:
                    orphan, cleanup_error = created, str(e) or type(e).__name__
                created = None  # any failed cleanup is recorded and retried by repair
            rollback_error = None
            if backed_up:
                try:
                    _restore_update(d)
                except Exception as e:
                    rollback_error = str(e) or type(e).__name__
            if library_started or rollback_error or cleanup_error or not backed_up:
                repair = f'python3 ui/frame_android.py refresh-art {pkg}'
                record = {'error': str(error) or type(error).__name__,
                          'files_restored': backed_up and rollback_error is None,
                          'files_unchanged': not backed_up,
                          'library_may_have_changed': library_started,
                          'rollback_error': rollback_error, 'repair': repair,
                          'orphan_shortcut': orphan, 'cleanup_error': cleanup_error,
                          'backup': f'{d}/.frame-update-backup'}
                evidence_error = None
                try:
                    ssh(f'cat > {d}/update-recovery.json.tmp && '
                        f'mv {d}/update-recovery.json.tmp {d}/update-recovery.json', input=json.dumps(record))
                except Exception as e:
                    evidence_error = str(e) or type(e).__name__
                state = 'Previous app files restored' if record['files_restored'] else 'App file rollback unconfirmed'
                message = (f'{error}. {state}; Steam library may need repair. '
                           f'Repair with `{repair}`. Recovery: {d}/update-recovery.json; '
                           f'backup: {record["backup"]}')
                if rollback_error:
                    message += f'; rollback failed: {rollback_error}'
                if cleanup_error:
                    message += f'; shortcut {orphan} cleanup failed: {cleanup_error}'
                if evidence_error:
                    message += f'; could not save recovery record: {evidence_error}'
                raise FrameError(message) from error
        raise
    finally:
        if not existing and ok:
            try:
                _finish_first(d, attempt, failed=False)
            except Exception:
                meta['library_warnings'].append(f'Check for leftover installation files at {attempt}')
        if existing and not ok:
            try:
                ssh(f'rm -f {upload} {launcher}', timeout=30)
            except Exception:
                pass



def apply_library(shortcut, label, directory, images, vr=None, home=None, exe='', start_dir='', details=None,
                  category='Android', fill_only=False, custom_slots=None, publish_to=None):
    """Mandatory for every sideload: render all five slots before reporting success.

    vr None leaves Steam's VR flag as it is (devkit titles declare their own). fill_only (automatic
    backfill) sets only slots Steam has no art for, and never the name, exe or flags.
    custom_slots names user-uploaded slots persisted under artwork/custom/ so automatic refresh
    and backfill never overwrite them."""
    home = home or ssh('echo $HOME').strip()
    d = directory
    custom_set = set(custom_slots or ()) & set(frame_artwork.SLOTS)
    ssh(f'mkdir -p {shlex.quote(d)}/artwork' + ('/custom' if custom_set else ''))
    paths = {}
    for slot, (ext, data) in images.items():
        if slot in custom_set:
            stale = ' '.join(shlex.quote(f'{d}/artwork/custom/{slot}.{e}') for e in ('png', 'jpg', 'gif') if e != ext)
            path = f'{d}/artwork/custom/{slot}.{ext}'
            ssh(f'rm -f {stale} && cat > {shlex.quote(path)}', input=data)
        else:
            path = f'{d}/artwork/source-{slot}.{ext}'
            ssh(f'cat > {shlex.quote(path)}', input=data)
        paths[slot] = f'{home}/{path}' if not path.startswith('/') else path
    manifest = {'label': label, 'images': paths}
    if custom_set:
        manifest['custom'] = sorted(custom_set)
    plan = f'{d}/artwork/input.json'
    ssh(f'cat > {shlex.quote(plan)}', input=json.dumps(manifest))
    absolute = f'{home}/{plan}' if not plan.startswith('/') else plan
    # The Frame retries once with generated art, each attempt allowed 75 s.
    try:
        rendered = json.loads(shortcut_tool('render', absolute, timeout=200))
    except ValueError as e:
        raise FrameError(f'Steam artwork renderer returned invalid output: {e}') from e
    art = rendered.get('paths') if isinstance(rendered, dict) else None
    if not isinstance(art, dict) or set(art) != set(frame_artwork.SLOTS):
        raise FrameError('Steam artwork renderer did not produce every slot')
    if publish_to:
        staged = f'{home}/{directory}/'
        final = f'{home}/{publish_to}/'
        manifest['images'] = {slot: path.replace(staged, final, 1) for slot, path in paths.items()}
        ssh(f'cat > {shlex.quote(plan)}', input=json.dumps(manifest))
        files = [path.removeprefix(staged) for path in paths.values()]
        if not set(files).issubset(SOURCE_ART) or any(
                path not in (f'{staged}artwork/{slot}.png', f'{staged}artwork/{slot}.jpg')
                for slot, path in art.items()):
            raise FrameError('Unexpected staged artwork path')
        files.extend(path.removeprefix(staged) for path in art.values())
        _publish_first(publish_to, directory, ['artwork/input.json', *files])
        art = {slot: path.replace(staged, final, 1) for slot, path in art.items()}
    try:
        result = json.loads(shortcut_tool('configure', str(shortcut), label, exe, start_dir, art['icon'],
                                          '' if vr is None else '1' if vr else '0', json.dumps(art),
                                          json.dumps({'category': category, 'details': details or {},
                                                      'fill_only': fill_only}), timeout=120))
    except ValueError as e:
        raise FrameError(f'Steam shortcut configuration returned invalid output: {e}') from e
    if not isinstance(result, dict):
        raise FrameError('Steam shortcut configuration returned invalid output')
    rendered_warnings = rendered.get('warnings')
    result_warnings = result.get('warnings')
    result['warnings'] = (list(rendered_warnings) if isinstance(rendered_warnings, list) else []) + \
        (list(result_warnings) if isinstance(result_warnings, list) else [])
    result['artwork'] = art
    result['custom_artwork'] = sorted(custom_set)
    if category == 'Android' and not publish_to:
        ssh(f'cat > {shlex.quote(d)}/shortcut.id', input=str(int(shortcut)))
    return result


def cached_art_script(d):
    """Frame-side Python that loads source images kept beside d's last render into `cached`
    and user-uploaded custom slot images from artwork/custom/ into `custom`."""
    return f"""import base64, json, os
cached, custom = {{}}, {{}}
directory = os.path.realpath({d!r})
custom_dir = os.path.realpath(os.path.join(directory, 'artwork', 'custom'))
try:
    if os.path.isdir(custom_dir):
        for slot in ('grid', 'wide', 'hero', 'logo', 'icon'):
            for ext in ('png', 'jpg', 'gif'):
                cpath = os.path.join(custom_dir, slot + '.' + ext)
                if os.path.isfile(cpath) and not os.path.islink(cpath):
                    with open(cpath, 'rb') as f:
                        data = f.read(12 * 1024 * 1024 + 1)
                    if len(data) <= 12 * 1024 * 1024:
                        custom[slot] = base64.b64encode(data).decode()
                    break
except OSError:
    pass
try:
    with open(os.path.join(directory, 'artwork/input.json')) as f:
        plan = json.load(f)
    for slot, path in plan.get('images', {{}}).items():
        real = os.path.realpath(path)
        if os.path.commonpath([real, directory]) != directory:
            continue
        if os.path.commonpath([real, custom_dir]) == custom_dir:
            continue
        with open(real, 'rb') as f:
            data = f.read(12 * 1024 * 1024 + 1)
        if len(data) <= 12 * 1024 * 1024:
            cached[slot] = base64.b64encode(data).decode()
except (OSError, ValueError, TypeError, AttributeError):
    pass
"""


def _decode_art_map(raw, allowed=None):
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str) and v and (allowed is None or k in allowed):
            try:
                out[k] = base64.b64decode(v, validate=True)
            except ValueError:
                pass
    return out


def _read_custom_art(d):
    """Load persisted user-uploaded custom artwork bytes from <d>/artwork/custom/ on the Frame."""
    script = cached_art_script(d) + "print(json.dumps(custom))\n"
    try:
        parsed = json.loads(ssh('python3 -', input=script, timeout=60))
    except (ValueError, FrameError):
        return {}
    return _decode_art_map(parsed, allowed=set(frame_artwork.SLOTS))


def clear_custom_art(d, slot=None):
    """Remove persisted custom artwork file(s) from <d>/artwork/custom/ on the Frame."""
    if slot is None:
        ssh(f'rm -rf {shlex.quote(d)}/artwork/custom', timeout=30)
    else:
        slot = frame_artwork.validate_slot(slot)
        files = ' '.join(shlex.quote(f'{d}/artwork/custom/{slot}.{e}') for e in ('png', 'jpg', 'gif'))
        ssh(f'rm -f {files}', timeout=30)


def inspect_artwork_dir(directory, name, kind, item_id):
    """Return metadata for all five Steam artwork slots under directory/artwork on the Frame."""
    script = f"""import json, os
directory = os.path.realpath({directory!r})
art_dir = os.path.join(directory, 'artwork')
custom_dir = os.path.join(art_dir, 'custom')
out = {{}}
for slot in ('grid', 'wide', 'hero', 'logo', 'icon'):
    entry = {{'source': 'auto', 'has_image': False, 'ext': None, 'size_bytes': None, 'mtime': None}}
    for ext in ('png', 'jpg', 'gif'):
        p = os.path.join(custom_dir, slot + '.' + ext)
        if os.path.isfile(p) and not os.path.islink(p):
            try:
                st = os.stat(p)
            except OSError:
                continue
            entry.update(source='custom', has_image=True, ext=ext, size_bytes=st.st_size, mtime=int(st.st_mtime))
            break
    for ext in ('png', 'jpg'):
        p = os.path.join(art_dir, slot + '.' + ext)
        if os.path.isfile(p) and not os.path.islink(p):
            try:
                st = os.stat(p)
            except OSError:
                continue
            entry['has_image'] = True
            if entry['ext'] is None:
                entry.update(ext=ext, size_bytes=st.st_size)
            entry['mtime'] = max(entry['mtime'] or 0, int(st.st_mtime))
            break
    out[slot] = entry
print(json.dumps(out))
"""
    try:
        raw = json.loads(ssh('python3 -', input=script, timeout=30))
    except ValueError as e:
        raise FrameError(f'could not read artwork status: {e}') from e
    if not isinstance(raw, dict):
        raise FrameError('could not read artwork status')
    slots = []
    for slot in frame_artwork.SLOT_ORDER:
        info = dict(frame_artwork.SLOT_INFO[slot])
        state = raw.get(slot) if isinstance(raw.get(slot), dict) else {}
        info.update(
            source='custom' if state.get('source') == 'custom' else 'auto',
            has_image=bool(state.get('has_image')),
            ext=state.get('ext') if isinstance(state.get('ext'), str) else None,
            size_bytes=state.get('size_bytes') if isinstance(state.get('size_bytes'), int) else None,
            mtime=state.get('mtime') if isinstance(state.get('mtime'), int) else None,
        )
        slots.append(info)
    return {
        'kind': kind,
        'id': item_id,
        'name': str(name or item_id),
        'limits': {
            'max_bytes': frame_artwork.MAX_IMAGE,
            'max_pixels': frame_artwork.MAX_PIXELS,
            'max_side': frame_artwork.MAX_SIDE,
            'gif_max_side': frame_artwork.MAX_GIF_SIDE,
            'formats': ['png', 'jpg', 'gif'],
        },
        'custom_slots': [s['slot'] for s in slots if s['source'] == 'custom'],
        'slots': slots,
    }


def read_artwork_image(directory, slot):
    """Read the current preview image bytes for slot under directory/artwork on the Frame.

    Returns (bytes, content_type) or None if the slot has no image on disk yet."""
    slot = frame_artwork.validate_slot(slot)
    script = f"""import base64, json, os
directory = os.path.realpath({directory!r})
art_dir = os.path.join(directory, 'artwork')
custom_dir = os.path.join(art_dir, 'custom')
slot = {slot!r}
found = None
for base, exts in ((art_dir, ('png', 'jpg')), (custom_dir, ('png', 'jpg', 'gif'))):
    for ext in exts:
        p = os.path.join(base, slot + '.' + ext)
        if os.path.isfile(p) and not os.path.islink(p):
            with open(p, 'rb') as f:
                data = f.read(12 * 1024 * 1024 + 1)
            if 0 < len(data) <= 12 * 1024 * 1024:
                found = {{'ext': ext, 'data': base64.b64encode(data).decode('ascii')}}
                break
    if found:
        break
print(json.dumps(found))
"""
    try:
        found = json.loads(ssh('python3 -', input=script, timeout=60))
    except ValueError as e:
        raise FrameError(f'could not read artwork image: {e}') from e
    if not isinstance(found, dict) or not isinstance(found.get('data'), str):
        return None
    try:
        data = base64.b64decode(found['data'], validate=True)
    except ValueError:
        return None
    try:
        kind = frame_artwork.image_type(data)
    except ValueError:
        return None
    mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'gif': 'image/gif'}[kind]
    return data, mime


def _apk_parser_script():
    """Frame-side Python preamble that loads this copy's stdlib APK parser (frame_apk)."""
    script = 'import sys, types, json, base64\n'
    for module in ('frame_apk', 'frame_apk_vr'):
        with open(os.path.join(ROOT, 'ui', module + '.py'), encoding='utf-8') as f:
            source = f.read()
        script += f'm = types.ModuleType({module!r}); sys.modules[{module!r}] = m; exec({source!r}, m.__dict__)\n'
    return script


def installed_version_code(pkg):
    """The version code of pkg's installed app.apk, read on the Frame (only its manifest
    crosses the link), or None if there is no readable APK. Connection failures raise."""
    if not _valid_pkg(pkg):
        raise FrameError(f'bad package name {pkg!r}')
    script = _apk_parser_script() + f"""try:
    code = sys.modules['frame_apk'].apk_info({(APPS_DIR + '/' + pkg + '/app.apk')!r}).get('version_code')
except Exception:
    code = None
print(json.dumps(code if isinstance(code, int) else None))
"""
    try:
        code = json.loads(ssh('python3 -', input=script, timeout=120).strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def art_missing(m):
    """True when a Frame Control install has no complete Steam artwork on record."""
    art = m.get('artwork') if isinstance(m, dict) else None
    return not isinstance(art, dict) or set(art) != set(frame_artwork.SLOTS)


def refresh_art(pkg=None, artwork=None, fill_only=False):
    """Refresh existing APK library entries without reinstalling or stopping them.

    fill_only: the automatic backfill; it only fills empty Steam slots (see apply_library)."""
    if pkg is None:
        results = []
        for app in list_apps():
            try:
                results.append(refresh_art(app['package'], artwork, fill_only))
            except Exception as e:  # one app's failure must not stop the others
                results.append({'package': app['package'], 'label': app.get('label'), 'error': str(e) or type(e).__name__})
        return results
    if not _valid_pkg(pkg):
        raise FrameError(f'bad package name {pkg!r}')
    with _install_lock:  # shared with install and remove: a removed app is never recreated
        d = f'{APPS_DIR}/{pkg}'
        recovering = ssh(f'test -f {d}/update-recovery.json && echo yes || true').strip() == 'yes'
        if not recovering and ssh(f'test -e {d}/.frame-update-backup && echo yes || true').strip() == 'yes':
            raise FrameError(f'Update snapshot at {d}/.frame-update-backup has no recovery record; '
                             'rollback is unconfirmed. Inspect and preserve the snapshot before repair')
        if recovering:
            try:
                recovery = json.loads(ssh(f'cat {d}/update-recovery.json'))
            except ValueError as e:
                raise FrameError(f'Corrupt update recovery record at {d}/update-recovery.json: {e}') from e
            if not isinstance(recovery, dict):
                raise FrameError(f'Corrupt update recovery record at {d}/update-recovery.json')
        else:
            recovery = {}
        if recovery.get('repair_completed') is True:
            m = _meta_or_fail(pkg)
            _finish_update_recovery(d)
            return m
        if recovering:
            snapshot = ssh(f'if [ -f {d}/.frame-update-backup/ready ]; then echo ready; '
                           f'elif [ -d {d}/.frame-update-backup ]; then echo incomplete; fi').strip()
            if snapshot == 'ready':
                _restore_update(d, keep_backup=True)
            elif snapshot == 'incomplete':
                raise FrameError(f'Incomplete update snapshot at {d}/.frame-update-backup; '
                                 'original app files were not changed. Inspect and remove this '
                                 'incomplete snapshot before retrying refresh-art')
            elif not (recovery.get('files_restored') or recovery.get('files_unchanged')):
                raise FrameError(f'App rollback is unconfirmed and {d}/.frame-update-backup is absent; '
                                 'inspect the APK, launcher, display marker and metadata before repair. '
                                 f'Keep {d}/update-recovery.json as evidence')
        m = _meta_or_fail(pkg)
        orphan = _int(recovery.get('orphan_shortcut'))
        if orphan and orphan != m['shortcut']:
            shortcut_tool('remove', str(orphan))
        # Parse the APK on the Frame, transferring only its icon/label, not the APK.
        script = _apk_parser_script()
        script += f"try:\n    info = sys.modules['frame_apk'].apk_info({(d + '/app.apk')!r})\nexcept Exception:\n    info = {{}}\n"
        script += "info['icon_png'] = base64.b64encode(info.get('icon_png') or b'').decode()\n"
        script += cached_art_script(d) + "info['artwork'] = cached\ninfo['custom_artwork'] = custom\nprint(json.dumps(info))\n"
        try:
            info = json.loads(ssh('python3 -', input=script))
        except ValueError as e:
            raise FrameError(f'could not read installed APK info: {e}') from e
        if not isinstance(info, dict):
            raise FrameError('could not read installed APK info')
        icon_b64 = info.get('icon_png')
        try:
            icon = base64.b64decode(icon_b64, validate=True) if isinstance(icon_b64, str) and icon_b64 else b''
        except ValueError:
            icon = b''
        cached = _decode_art_map(info.get('artwork'))
        custom = _decode_art_map(info.get('custom_artwork'), allowed=set(frame_artwork.SLOTS))
        try:
            images, warnings = frame_artwork.prepare(
                m['label'], icon, artwork if artwork is not None else cached,
                **({'custom': custom} if custom else {}))
        except (ValueError, OSError) as e:
            raise FrameError(f'could not prepare artwork: {e}') from e
        home = ssh('echo $HOME').strip()
        created = False
        if not m['shortcut'] or m['shortcut'] not in _shortcut_ids():
            reply = shortcut_tool('add', m['label'], f'{home}/{d}/launch.sh', f'{home}/{d}')
            m['shortcut'] = _int(reply.strip().splitlines()[-1] if reply.strip() else None)
            if not m['shortcut']:
                raise FrameError('Steam did not create the missing shortcut')
            m['game_id'] = game_id(m['shortcut'])
            created = True
        try:
            result = apply_library(m['shortcut'], m['label'], d, images, vr=not m.get('flatscreen', True),
                                   home=home, exe=f'{home}/{d}/launch.sh', start_dir=f'{home}/{d}', details=m,
                                   fill_only=fill_only and not created and not recovering,
                                   **({'custom_slots': set(custom)} if custom else {}))
        except Exception:
            if created:
                try:
                    shortcut_tool('remove', str(m['shortcut']))
                except FrameError:
                    pass  # keep the render error, not the cleanup's
            raise
        m.update(artwork=result.get('artwork', {}), custom_artwork=sorted(custom), library_version=2, art_pending=False)
        m['library_warnings'] = warnings + result.get('warnings', [])
        m['artwork_refreshed'] = time.strftime('%Y-%m-%dT%H:%M:%S')
        _write_meta(d, m)
        if recovering:
            # Keep the original failure/orphan evidence and snapshot until the
            # whole repair is committed. Persist completion before cleanup so
            # any failed/lost cleanup response leaves a safe retry path.
            recovery['repair_completed'] = True
            ssh(f'cat > {d}/update-recovery.json.tmp && '
                f'mv {d}/update-recovery.json.tmp {d}/update-recovery.json', input=json.dumps(recovery))
            _finish_update_recovery(d)
        return m


def artwork_status(pkg):
    m = _meta_or_fail(pkg)
    return inspect_artwork_dir(f'{APPS_DIR}/{pkg}', m['label'], 'android', pkg)


def artwork_image(pkg, slot):
    _meta_or_fail(pkg)
    return read_artwork_image(f'{APPS_DIR}/{pkg}', slot)


def set_custom_artwork(pkg, slot, data):
    """Validate and apply a user-uploaded custom image for one Steam artwork slot of an Android app."""
    slot = frame_artwork.validate_slot(slot)
    ext, width, height, normalized = frame_artwork.validate_custom_image(data)
    with _install_lock:
        m = _meta_or_fail(pkg)
        d = f'{APPS_DIR}/{pkg}'
        _check_update_guard(ssh(_update_guard(d)), d)
        script = _apk_parser_script()
        script += f"try:\n    info = sys.modules['frame_apk'].apk_info({(d + '/app.apk')!r})\nexcept Exception:\n    info = {{}}\n"
        script += "info['icon_png'] = base64.b64encode(info.get('icon_png') or b'').decode()\n"
        script += cached_art_script(d) + "info['artwork'] = cached\ninfo['custom_artwork'] = custom\nprint(json.dumps(info))\n"
        try:
            info = json.loads(ssh('python3 -', input=script))
        except ValueError as e:
            raise FrameError(f'could not read installed APK info: {e}') from e
        if not isinstance(info, dict):
            raise FrameError('could not read installed APK info')
        icon_b64 = info.get('icon_png')
        try:
            icon = base64.b64decode(icon_b64, validate=True) if isinstance(icon_b64, str) and icon_b64 else b''
        except ValueError:
            icon = b''
        cached = _decode_art_map(info.get('artwork'))
        custom = _decode_art_map(info.get('custom_artwork'), allowed=set(frame_artwork.SLOTS))
        custom[slot] = normalized
        try:
            images, warnings = frame_artwork.prepare(m['label'], icon, cached, custom=custom, use_provider=False)
        except (ValueError, OSError) as e:
            raise FrameError(f'could not prepare artwork: {e}') from e
        home = ssh('echo $HOME').strip()
        created = False
        if not m['shortcut'] or m['shortcut'] not in _shortcut_ids():
            reply = shortcut_tool('add', m['label'], f'{home}/{d}/launch.sh', f'{home}/{d}')
            m['shortcut'] = _int(reply.strip().splitlines()[-1] if reply.strip() else None)
            if not m['shortcut']:
                raise FrameError('Steam did not create the missing shortcut')
            m['game_id'] = game_id(m['shortcut'])
            created = True
        try:
            result = apply_library(m['shortcut'], m['label'], d, images, vr=not m.get('flatscreen', True),
                                   home=home, exe=f'{home}/{d}/launch.sh', start_dir=f'{home}/{d}', details=m,
                                   fill_only=False, custom_slots=set(custom))
        except Exception:
            if created:
                try:
                    shortcut_tool('remove', str(m['shortcut']))
                except FrameError:
                    pass
            raise
        m.update(artwork=result.get('artwork', {}), custom_artwork=sorted(custom), library_version=2, art_pending=False)
        m['library_warnings'] = warnings + result.get('warnings', [])
        m['artwork_refreshed'] = time.strftime('%Y-%m-%dT%H:%M:%S')
        _write_meta(d, m)
        status = inspect_artwork_dir(d, m['label'], 'android', pkg)
        status['warnings'] = m['library_warnings']
        status['uploaded'] = {'slot': slot, 'ext': ext, 'width': width, 'height': height, 'size_bytes': len(normalized)}
        return status


def reset_custom_artwork(pkg, slot=None):
    """Reset one or all custom artwork slots of an Android app back to automatic / SteamGridDB art."""
    if slot is not None:
        slot = frame_artwork.validate_slot(slot)
    with _install_lock:
        m = _meta_or_fail(pkg)
        d = f'{APPS_DIR}/{pkg}'
        _check_update_guard(ssh(_update_guard(d)), d)
        clear_custom_art(d, slot)
        updated = refresh_art(pkg)
        status = inspect_artwork_dir(d, updated['label'], 'android', pkg)
        status['warnings'] = updated.get('library_warnings', [])
        return status

def _int(v):
    if isinstance(v, bool):
        return None
    try:
        n = int(v)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def read_meta(pkg):
    if not _valid_pkg(pkg):
        return None
    try:
        return _parse_meta(ssh(f'cat {APPS_DIR}/{pkg}/meta.json 2>/dev/null || true'))
    except FrameError as e:
        if getattr(e, 'frame_link_failed', False):
            raise  # An unreachable headset cannot tell us whether the app is installed.
        return None


def _parse_meta(text):
    try:
        return _clean_meta(json.loads(text)) if isinstance(text, str) else None
    except (ValueError, OverflowError, RecursionError):
        return None


def _clean_meta(m):
    """A usable meta dict with integer ids, or None if it's missing what we need."""
    if not isinstance(m, dict) or not _valid_pkg(m.get('package')):
        return None
    instance = m.get('instance')
    if type(instance) is not int and not (isinstance(instance, str) and re.fullmatch(r'[0-9]+', instance)):
        return None
    iid = _int(instance)
    if not iid:
        return None
    shortcut = _int(m.get('shortcut'))
    m.update(instance=iid, shortcut=shortcut, game_id=game_id(shortcut) if shortcut else None,
             label=str(m.get('label') or m['package']), version=str(m.get('version') or ''))
    return m


def running_instances(strict=False):
    """Lepton container name -> adb port, for the instances that are running now.

    strict: a failed `podman ps` raises FrameError instead of reading as "nothing running",
    and containers without an adb port label count too (port None); for callers that must
    not mistake an error for a stopped instance."""
    if not strict:
        out = ssh('podman ps --format "{{.Names}} {{.Labels.adb_port}}" 2>/dev/null || true')
        return dict(line.split()[:2] for line in out.splitlines() if len(line.split()) >= 2)
    out = ssh('podman ps --format "{{.Names}} {{.Labels.adb_port}}"')
    found = {}
    for line in out.splitlines():
        cols = line.split()
        if cols:
            found[cols[0]] = cols[1] if len(cols) > 1 and cols[1] != '<no' else None
    return found


def _metadata_records(*, private_data, package=None):
    """The library supports links. Private data requires a non-linked installation at every level."""
    import frame_android_data
    command = shlex.join(['python3', '-', 'metadata', package or '', 'private' if private_data else 'library'])
    out = ssh(command, input=frame_android_data.REMOTE.read_text(encoding='utf-8'))
    try:
        records = json.loads(out)
    except (ValueError, RecursionError):
        raise FrameError('Could not read the Android app list. Check the connection and retry') from None
    if not isinstance(records, list) or not all(isinstance(row, list) and len(row) == 2 and
                                                isinstance(row[0], str) for row in records):
        raise FrameError('Incomplete Android app list. Check the connection and retry')
    return records


def list_apps(issues=None):
    """Supplying an issues list requests strict discovery for private backup or restore."""
    records = _metadata_records(private_data=issues is not None)
    running = running_instances()
    apps = []
    for folder, text in records:
        m = _parse_meta(text)
        if not m or m['package'] != folder:
            if issues is not None:
                reason = ('App metadata does not match its folder. Check for duplicate installs' if m else
                          'Cannot confirm the app and launcher instance. Check meta.json and instance.id, then retry')
                issues.append({'folder': folder if _valid_pkg(folder) else None, 'reason': reason})
            continue
        m['running'] = f"lepton-steamlaunch-{m['instance']}" in running
        m['art_missing'] = art_missing(m)
        raw_custom = m.get('custom_artwork')
        m['custom_artwork'] = [s for s in raw_custom if isinstance(s, str) and s in frame_artwork.SLOTS] if isinstance(raw_custom, list) else []
        apps.append(m)
    return sorted(apps, key=lambda m: m['label'].lower())


def _meta_or_fail(pkg, *, private_data=False):
    if not _valid_pkg(pkg):
        raise FrameError(f'bad package name {pkg!r}')
    if private_data:
        records = _metadata_records(private_data=True, package=pkg)
        m = _parse_meta(records[0][1]) if len(records) == 1 and records[0][0] == pkg else None
        if not m:
            raise FrameError(f'Cannot safely identify {pkg}. Check the app installation and retry')
    else:
        m = read_meta(pkg)
    if not m:
        raise FrameError(f'{pkg} is not installed')
    return m


def _launch_meta(pkg):
    m = _meta_or_fail(pkg)
    if m['package'] != pkg:
        raise FrameError('Android package does not match its folder. Check the installation.')
    if not m['game_id']:
        raise FrameError(f"{m['label']} has no Steam shortcut. Reinstall it to restore the shortcut.")
    require_runtime(m.get('lepton_api', LEPTON_API))
    directory = f'{APPS_DIR}/{pkg}'
    home = ssh(f'if test -x {directory}/launch.sh && test -s {directory}/app.apk && '
               f'test "$(cat {directory}/instance.id)" = {m["instance"]}; then echo "$HOME"; fi').strip()
    if not home:
        raise FrameError('Missing APK, launcher or matching instance. Reinstall this APK to repair the shortcut.')
    expected = f'{home}/{directory}'
    try:
        entries = json.loads(shortcut_tool('list'))
    except ValueError:
        raise FrameError('Could not read Steam shortcuts. Open Steam and retry.') from None
    if not isinstance(entries, list):
        raise FrameError('Could not read Steam shortcuts. Open Steam and retry.')
    matches = [s for s in entries if isinstance(s, dict) and _int(s.get('appid')) == m['shortcut']]
    if len(matches) != 1:
        raise FrameError('Steam shortcut missing. Check the Steam account or reinstall this APK.')
    for key, path in [('exe', expected + '/launch.sh'), ('start_dir', expected)]:
        if matches[0].get(key) not in (path, f'"{path}"'):
            raise FrameError('Steam shortcut points to a different or unreadable app. Reinstall this APK to repair it.')
    return m


def _start_shortcut(m):
    ssh(f"steam steam://rungameid/{int(m['game_id'])} >/dev/null 2>&1 &")


def launch(pkg):
    m = _launch_meta(pkg)
    _start_shortcut(m)
    return m


def stop(pkg):
    m = _meta_or_fail(pkg)
    if m['shortcut']:
        try:
            shortcut_tool('stop', str(int(m['shortcut'])))
        except FrameError:
            pass  # Steam unavailable: the container stop also ends its waiting launcher.
    ssh(f"podman stop -t 5 lepton-steamlaunch-{int(m['instance'])} >/dev/null 2>&1 || true", timeout=60)
    return m


def remove(pkg, keep_data=False):
    with _install_lock:  # never while an install or artwork refresh of any app is writing
        return _remove(pkg, keep_data)


def _remove(pkg, keep_data):
    m = _meta_or_fail(pkg)
    stop(pkg)
    if m['shortcut']:
        # Best effort: Steam may not be running, and the files must still go.
        try:
            result = json.loads(shortcut_tool('remove', str(int(m['shortcut']))) or '{}')
            warnings = result.get('warnings', [])
            m['library_warnings'] = list(warnings) if isinstance(warnings, list) else []
        except (FrameError, ValueError, AttributeError) as e:
            m['library_warnings'] = [f'Steam shortcut not removed: {e}']
    directory = f'{APPS_DIR}/{pkg}'
    still_locked = f'test {directory} -ef /proc/self/fd/9'
    commands = ['set -e', f'test -d {directory}', f'exec 9< {directory}', 'flock -x 9']
    if not keep_data:
        iid = int(m['instance'])
        for path in (f'{COMPAT}/{iid}', f'{SHADERS}/{iid}'):
            commands.append(still_locked)
            commands.append(f'rm -rf {path} 2>/dev/null || {{ {still_locked}; podman unshare rm -rf {path}; }}')
    commands.extend([still_locked, f'rm -rf {directory}'])
    ssh('; '.join(commands))
    return m


def _android_state(ctr, pkg):
    # Filter on the Frame. Never import a logcat or another app's activities into a report.
    script = (f'getprop ro.build.version.sdk; '
              f'dumpsys package {pkg} | grep -E "Package \\[|versionCode="; '
              f'dumpsys activity activities | grep -F "{pkg}/" | grep -i resumedactivity')
    out = ssh(f'podman exec {ctr} /system/bin/sh -c {shlex.quote(script)} 2>/dev/null || true', timeout=15)
    sdk, _, dump = out.partition('\n')
    block = re.search(r'^\s*Package \[' + re.escape(pkg) + r'\] \(.*?(?=^\s*Package \[|\Z)', dump, re.M | re.S)
    code = re.search(r'\bversionCode=(\d+)', block[0]) if block else None
    resumed = re.search(r'\b(?:mResumedActivity|ResumedActivity|topResumedActivity)\s*[:=].*?\s'
                        + re.escape(pkg) + '/', dump)
    return _int(sdk.strip()), int(code[1]) if code else None, bool(resumed)


def probe(pkg, wait=20):
    """Verify a fresh Steam launch, Android package version and resumed activity."""
    m = _launch_meta(pkg)
    ctr = f"lepton-steamlaunch-{m['instance']}"
    if ctr in running_instances(strict=True):
        raise FrameError('This instance is already running. Stop it before testing the Steam shortcut.')
    want = m.get('version_code')
    if type(want) is not int:
        want = installed_version_code(pkg)
    if want is None:
        raise FrameError('Cannot verify the APK version. Reinstall this APK and retry.')
    _start_shortcut(m)
    result = {'package': pkg, 'version': m['version'], 'result': 'instance_failed',
              'lepton_api': m.get('lepton_api', LEPTON_API),
              'install': 'Not confirmed', 'launch': 'Not confirmed'}
    deadline = time.monotonic() + 90
    while ctr not in running_instances(strict=True):
        if time.monotonic() >= deadline:
            return dict(result, detail='Steam did not start Lepton within 90 s. Verify the runtime download '
                         'and reinstall the APK to refresh its launcher.')
        time.sleep(2)
    confirmed = False
    deadline = time.monotonic() + wait
    while True:
        sdk, code, resumed = _android_state(ctr, pkg)
        if sdk and sdk != result['lepton_api']:
            return dict(result, detail=f'Unexpected Android API {sdk}. Verify Lepton in Steam.')
        if sdk and code == want:
            confirmed = True
            result['install'] = f'Android confirmed version code {want}'
            if resumed:
                result['launch'] = 'Steam opened the app'
                break
        if time.monotonic() >= deadline:
            detail = (f'Android did not confirm version code {want}. Check storage and reinstall the APK.'
                      if not confirmed else
                      'Android installed the app but no foreground activity was confirmed. Check the headset and retry.')
            return dict(result, detail=detail)
        time.sleep(2)
    time.sleep(wait)
    sdk, code, resumed = _android_state(ctr, pkg)
    if sdk != result['lepton_api'] or code != want or not resumed:
        return dict(result, launch='Opened, then left the foreground',
                    detail='The app did not stay in the foreground. Check the headset for prompts and retry.')
    return dict(result, result='runs', launch=f'Opened from Steam and in the foreground after {wait} s',
                detail='', seconds=wait, container_up=True)


def patch(src, dst, add=None):
    try:
        info = apk_info(src)
        with zipfile.ZipFile(src) as z:
            original = frame_apk._read(z, 'AndroidManifest.xml', frame_apk.MAX_MANIFEST)
        manifest = add_launcher_category(original) if info['repairable'] else original
        if not info['launchable'] and not info['repairable']:
            raise FrameError('APK has no MAIN/LAUNCHER activity that Frame Control can patch')
        repack(src, dst, replace={'AndroidManifest.xml': manifest}, add=add)
        result = apk_info(dst)
        result.pop('icon_png', None)
        result['patched'] = (['launcher'] if manifest != original else []) + \
            (['openxr-compat'] if add and set(XR_COMPAT_FILES) <= set(add) else [])
        return result
    except (OSError, ValueError, IndexError, struct.error, zipfile.BadZipFile, frame_apk.ApkError) as e:
        raise FrameError(str(e)) from e


def install_obb(pkg, paths):
    import frame_android_data
    return frame_android_data.install_obb(pkg, paths)


def backup_data(pkg, destination):
    import frame_android_data
    return frame_android_data.backup_data(pkg, destination)


def restore_data(pkg, archive):
    import frame_android_data
    return frame_android_data.restore_data(pkg, archive)


def main():
    cmd, *args = sys.argv[1:] or ['help']
    try:
        if cmd in ('info', 'versions'):
            if not args:
                raise FrameError(f'{cmd} requires APK' if cmd == 'info' else f'{cmd} requires APK or PACKAGE')
            import frame_apk_versions
            if cmd == 'info':
                info = apk_info(args[0])
                print(frame_apk_versions.describe(info))
                fix = '; Frame Control adds the LAUNCHER entry Lepton needs' if info.get('repairable') else ''
                if info.get('vr') or fix:
                    print(('VR app' if info.get('vr') else 'Android app') + fix)
                for note in info.get('vr_issues', []):
                    print(note)
                return
            info = apk_info(args[0]) if os.path.isfile(args[0]) or args[0].lower().endswith('.apk') else None
            r = frame_apk_versions.alternatives(
                info['package'] if info else args[0], info.get('version_code') if info else None)
        elif cmd == 'install':
            files = [a for a in args if not a.startswith('--')]
            if not files:
                raise FrameError('install requires APK [SPLIT.apk ...]')
            r = install(files[0], flatscreen=False if '--vr' in args else True if '--flat' in args else None,
                        xr_compat=False if '--no-xr-compat' in args else None, splits=files[1:])
        elif cmd == 'refresh-art':
            if len(args) != 1:
                raise FrameError('usage: refresh-art PACKAGE or refresh-art --all')
            r = refresh_art(None if args[0] == '--all' else args[0])
            if isinstance(r, list) and any('error' in item for item in r):
                print(json.dumps(r, indent=1))
                raise SystemExit(1)
        elif cmd == 'patch':
            import argparse
            parser = argparse.ArgumentParser(description='Patch and v2-sign an APK locally')
            parser.add_argument('src')
            parser.add_argument('dst')
            parser.add_argument('--add', action='append', default=[], metavar='NAME=PATH')
            opts = parser.parse_args(args)
            additions = {}
            for item in opts.add:
                if '=' not in item:
                    raise FrameError('--add requires NAME=PATH')
                entry, path = item.split('=', 1)
                with open(path, 'rb') as f:
                    additions[entry] = f.read()
            r = patch(opts.src, opts.dst, additions)
        elif cmd == 'install-obb':
            if len(args) < 2:
                raise FrameError('install-obb requires PACKAGE OBB [OBB ...]')
            r = install_obb(args[0], args[1:])
        elif cmd in ('backup-data', 'restore-data'):
            if len(args) != 2:
                raise FrameError(cmd + ' requires PACKAGE ARCHIVE.tar.gz')
            r = (backup_data if cmd == 'backup-data' else restore_data)(*args)
        elif cmd == 'runtimes':
            r = runtimes()
        elif cmd == 'list':
            r = list_apps()
            if any(a['art_missing'] for a in r):
                print('Some apps have no Steam artwork: python3 ui/frame_android.py refresh-art --all', file=sys.stderr)
        elif cmd in ('launch', 'stop', 'probe'):
            if len(args) != 1:
                raise FrameError(f'usage: {cmd} PACKAGE')
            r = globals()[cmd](args[0])
        elif cmd == 'remove':
            pkgs = [a for a in args if a != '--keep-data']
            if len(pkgs) != 1:
                raise FrameError('usage: remove [--keep-data] PACKAGE')
            r = remove(pkgs[0], keep_data='--keep-data' in args)
        else:
            sys.exit(__doc__)
    except (FrameError, OSError) as e:
        sys.exit(f'error: {e}')
    print(json.dumps(r, indent=1))


if __name__ == '__main__':
    main()
