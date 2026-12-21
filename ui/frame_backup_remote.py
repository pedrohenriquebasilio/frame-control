"""Backup and restore on the Frame: what to save, packing it and putting it back. Stdlib only.

Runs on the headset as `python3 -c <this file> <command> ...` (ui/frame_backup.py sends it),
so stdin is free for the archive or file list. Commands:

  plan                 JSON: the headset's build and every part worth saving, with sizes
  pack PART            a tar.gz of that part's files on stdout (reads only)
  check                stdin JSON {"parts": [{"id", "files": [paths], "sha256": [hashes]}]}
  restore PART STAMP   stdin tar.gz: write that part's restorable files, keeping replaced ones
  session              JSON: Game Mode or Desktop Mode, and the switch command on this image
  desktop-preview      Start a bounded nested desktop in Game Mode
  desktop-revert ID    Stop only the preview seen by the caller

Paths are relative to the home folder, with '/' separators, everywhere: in archives, in the
manifest and in `check`. Nothing here deletes a file. `restore` replaces only files named in
its archive, and first copies each one it replaces under PREVIOUS/<stamp>/.
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

# FRAME_BACKUP_HOME: the tests point this at a folder laid out like the Frame's home.
HOME = Path(os.environ.get('FRAME_BACKUP_HOME') or Path.home())
STEAM = '.local/share/Steam'
COMPAT = STEAM + '/steamapps/compatdata'
PREFIX_USER = 'pfx/drive_c/users/steamuser'
# Where Windows games keep saves inside a Proton prefix. Steam Cloud covers many games, not all.
SAVE_DIRS = ('AppData/Roaming', 'AppData/Local', 'AppData/LocalLow', 'Documents', 'Saved Games')
# Wine's and Windows' own folders inside those: caches, not saves.
SAVE_SKIP = ('AppData/Local/Temp', 'AppData/Local/Microsoft', 'AppData/Roaming/Microsoft',
             'AppData/Local/D3DSCache', 'AppData/Local/NVIDIA', 'AppData/Local/CrashDumps',
             'AppData/LocalLow/Microsoft')
# Native Linux games: the engines' standard save folders.
LINUX_SAVES = ('.config/unity3d', '.local/share/godot/app_userdata')
# Steam settings. Controller layouts go back; the rest is kept so you can look things up.
STEAM_RESTORE = ('241100/remote/controller_config',)  # under userdata/<account>/
STEAM_REFERENCE = ('config/localconfig.vdf', 'config/shortcuts.vdf', 'config/grid')
STEAM_CONTROLLER = STEAM + '/steamapps/common/Steam Controller Configs'  # <account>/config/
# Desktop settings worth keeping. Steam rewrites steamvr.vrsettings while SteamVR runs, so
# it's only for reference.
SYSTEM_RESTORE = ('.config/kdeglobals', '.config/kwinrc', '.config/kxkbrc', '.config/konsolerc',
                  '.config/dolphinrc')
SYSTEM_REFERENCE = ('.config/openvr/config/steamvr.vrsettings',)
PREVIOUS = '.local/share/frame-control/restore-previous'
MAX_FILE = 2 * 1024 ** 3      # a bigger "save" is a cache or a video; listed as skipped
MAX_PART = 20 * 1024 ** 3
MAX_FILES = 100000
SHORTCUT_IDS = 2 ** 31        # non-Steam shortcuts and Lepton instances use ids above this

# Never copied, whatever folder they turn up in. Checked on every path, packing and restoring.
SECRET_NAMES = {'steam.token', 'loginusers.vdf', 'registry.vdf', 'config.vdf', 'secrets.env',
                'authorized_keys', 'known_hosts', 'credentials', 'credentials.json'}
SECRET_DIRS = {'.ssh', '.gnupg', '.pki', 'keyrings', 'kwalletd', 'cliproxyapi', 'tailscale'}
SECRET_SUFFIXES = ('.token', '.pem', '.key', '.kwl')
EXCLUDED = [
    'Steam sign-in: steam.token, config/config.vdf, loginusers.vdf, registry.vdf, ssfn files',
    'Keys and passwords: ~/.ssh, ~/.gnupg, keyrings and KWallet, *.token/*.key/*.pem files, '
    'Tailscale and proxy settings (secrets.env)',
    'Games themselves, Proton and runtimes (reinstall them from Steam), shader caches, Steam '
    'Cloud folders under userdata/<account>/<appid>, screenshots (Tools → Capture & Live saves them)',
    'Android apps themselves and their shared storage (/sdcard); private data is opt-in',
    'Symbolic links, and single files over 2 GiB',
]


def is_secret(rel):
    if not isinstance(rel, str):
        return False
    parts = PurePosixPath(rel).parts
    name = parts[-1].lower() if parts else ''
    return (name in SECRET_NAMES or name.startswith('ssfn') or name.startswith('id_rsa') or
            name.startswith('id_ed25519') or name.startswith('id_ecdsa') or
            name.endswith(SECRET_SUFFIXES) or any(p.lower() in SECRET_DIRS for p in parts[:-1]))


def safe_rel(rel):
    """A relative '/' path with no '..', '.', empty, control-char or absolute parts."""
    if (not isinstance(rel, str) or not rel or '\\' in rel or rel.startswith('/') or
            any(ord(c) < 32 or ord(c) == 127 for c in rel)):
        return False
    parts = rel.split('/')
    return all(p not in ('', '.', '..') for p in parts) and not re.match(r'^[A-Za-z]:', rel)


def _under(rel, root):
    return rel == root or rel.startswith(root + '/')


def _unreadable(issues, rel):
    if issues is not None:
        issues.append({'path': rel, 'reason': 'Could not read this path. Check access and back up again'})


def _backup_stat(rel, issues=None, *, optional=False):
    """lstat a backup path only if every component below trusted HOME is link-free.

    Rechecked at discovery and before reads; not atomic against concurrent renames.
    HOME itself may use the host's normal home/temp-directory aliases.
    """
    if not safe_rel(rel):
        if issues is not None:
            issues.append({'path': rel.rpartition('/')[0],
                           'reason': 'Unsupported file or folder name (backslash or control character). '
                                     'Keep a separate copy before resetting'})
        return None
    path = HOME
    try:
        for component in rel.split('/'):
            path = path / component
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                return None
        return st
    except OSError as error:
        if not (optional and isinstance(error, FileNotFoundError)):
            _unreadable(issues, path.relative_to(HOME).as_posix())
        return None


def _backup_dir(rel, issues=None, *, optional=False):
    st = _backup_stat(rel, issues, optional=optional)
    return st is not None and stat.S_ISDIR(st.st_mode)


def _walk(rel_root, skip=(), issues=None):
    """Regular files under HOME/rel_root, never following links: [(rel, size)], [skipped]."""
    files, skipped = [], []
    base = HOME / rel_root
    st = _backup_stat(rel_root, issues, optional=True)
    if st is None or is_secret(rel_root):
        return files, skipped
    if stat.S_ISREG(st.st_mode):
        if st.st_size > MAX_FILE:
            skipped.append({'path': rel_root, 'reason': 'over 2 GiB'})
            return files, skipped
        return [(rel_root, st.st_size)], skipped
    if not stat.S_ISDIR(st.st_mode):
        return files, skipped

    def unreadable(error):
        rel = Path(error.filename).relative_to(HOME).as_posix() if error.filename else rel_root
        _unreadable(issues, rel)

    for top, dirs, names in os.walk(str(base), onerror=unreadable):
        rel_top = PurePosixPath(rel_root, *Path(top).relative_to(base).parts).as_posix()
        if not _backup_dir(rel_top, issues):
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if not any(_under(rel_top + '/' + d, s) for s in skip) and
                         not is_secret(rel_top + '/' + d + '/x') and _backup_dir(rel_top + '/' + d, issues))
        for name in sorted(names):
            rel = rel_top + '/' + name
            if is_secret(rel):
                continue
            st = _backup_stat(rel, issues)
            if st is None or not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size > MAX_FILE:
                skipped.append({'path': rel, 'reason': 'over 2 GiB'})
                continue
            files.append((rel, st.st_size))
    return files, skipped


def _manifest_field(text, key):
    m = re.search(r'"%s"\s+"([^"]*)"' % key, text)
    return m.group(1) if m else None


def game_name(appid):
    rel = '%s/steamapps/appmanifest_%s.acf' % (STEAM, appid)
    st = _backup_stat(rel)
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    try:
        text = (HOME / rel).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    return _manifest_field(text, 'name')


def _ascii_digits(value):
    return isinstance(value, str) and value.isascii() and value.isdigit()


def _numeric_children(rel, issues):
    if not _backup_dir(rel, issues, optional=True):
        return
    try:
        for child in (HOME / rel).iterdir():
            if _ascii_digits(child.name):
                yield child.name
    except OSError:
        _unreadable(issues, rel)


def accounts(issues=None):
    rel = STEAM + '/userdata'
    return sorted(name for name in _numeric_children(rel, issues)
                  if name != '0' and _backup_dir(rel + '/' + name, issues))


def _prefixes(issues):
    return sorted((name for name in _numeric_children(COMPAT, issues)
                   if _backup_dir(COMPAT + '/' + name + '/' + PREFIX_USER, issues, optional=True)), key=int)


def part_roots(part, issues=None):
    """(roots to save, roots that a restore may write) for a part id, or None if unknown."""
    if not isinstance(part, str):
        return None
    if part.startswith('saves:') and _ascii_digits(part[6:]):
        user = '%s/%s/%s' % (COMPAT, part[6:], PREFIX_USER)
        roots = tuple(user + '/' + d for d in SAVE_DIRS)
        return roots, roots
    if part == 'saves:linux':
        return LINUX_SAVES, LINUX_SAVES
    if part == 'settings:steam':
        save, restore = [], []
        for acct in accounts(issues):
            base = '%s/userdata/%s/' % (STEAM, acct)
            restore += [base + r for r in STEAM_RESTORE] + ['%s/%s/config' % (STEAM_CONTROLLER, acct)]
            save += [base + r for r in STEAM_REFERENCE]
        return tuple(save + restore), tuple(restore)
    if part == 'settings:system':
        return SYSTEM_RESTORE + SYSTEM_REFERENCE, SYSTEM_RESTORE
    return None


def restore_roots(part, rel):
    """The restore roots for rel within part; the Steam ones don't depend on today's accounts."""
    if part == 'settings:steam':
        m = re.match(r'^(?:%s/userdata/(\d+)/|%s/(\d+)/)' % (re.escape(STEAM), re.escape(STEAM_CONTROLLER)), rel, re.ASCII)
        acct = m and (m.group(1) or m.group(2))
        if not acct:
            return ()
        base = '%s/userdata/%s/' % (STEAM, acct)
        return tuple(base + r for r in STEAM_RESTORE) + ('%s/%s/config' % (STEAM_CONTROLLER, acct),)
    roots = part_roots(part)
    return roots[1] if roots else ()


def part_files(part, issues=None):
    roots = part_roots(part, issues)
    if roots is None:
        raise ValueError('unknown backup part %r' % part)
    skip = ()
    if part.startswith('saves:') and part != 'saves:linux':
        skip = tuple('%s/%s/%s/%s' % (COMPAT, part[6:], PREFIX_USER, s) for s in SAVE_SKIP)
    files, skipped = [], []
    for root in roots[0]:
        f, s = _walk(root, skip, issues)
        files += f
        skipped += s
    return files, skipped


def part_label(part):
    if part == 'saves:linux':
        return 'Linux game saves (Unity and Godot games)'
    if part == 'settings:steam':
        return 'Steam settings and controller layouts'
    if part == 'settings:system':
        return 'Desktop and SteamVR settings'
    appid = part[6:]
    name = game_name(appid)
    if name:
        return name + ' saves'
    return ('Non-Steam game %s saves' if int(appid) >= SHORTCUT_IDS else 'Game %s saves') % appid


def plan():
    parts, issues = [], []
    ids = ['saves:' + a for a in _prefixes(issues)] + ['saves:linux', 'settings:steam', 'settings:system']
    unknown = [dict(issue, id='saves', label='Proton game saves') for issue in issues]
    for part in ids:
        issues = []
        files, skipped = part_files(part, issues)
        if not files and not skipped and not issues:
            continue
        label = part_label(part)
        unknown.extend(dict(issue, id=part, label=label) for issue in issues)
        if not files and not skipped:
            continue
        parts.append({'id': part, 'kind': part.split(':')[0], 'label': label,
                      'inventory': dict(files),
                      'files': len(files), 'bytes': sum(s for _, s in files), 'skipped': skipped,
                      'appid': part[6:] if _ascii_digits(part[6:]) else None,
                      'restorable': sum(1 for rel, _ in files
                                        if any(_under(rel, r) for r in restore_roots(part, rel)))})
    return {'build': os_release().get('BUILD_ID'), 'version': os_release().get('VERSION_ID'),
            'parts': parts, 'unknown': unknown, 'excluded': EXCLUDED}


def os_release():
    out = {}
    try:
        for line in Path(os.environ.get('FRAME_BACKUP_OS_RELEASE') or '/etc/os-release').read_text(
                encoding='utf-8', errors='replace').splitlines():
            k, _, v = line.partition('=')
            out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def pack(part, output):
    files, _ = part_files(part)
    if len(files) > MAX_FILES or sum(s for _, s in files) > MAX_PART:
        raise ValueError('this part is too big to back up (over 100,000 files or 20 GiB)')
    with tarfile.open(fileobj=output, mode='w|gz') as archive:
        for rel, _ in files:
            path = HOME / rel
            st = _backup_stat(rel)
            if st is None or not stat.S_ISREG(st.st_mode) or is_secret(rel):
                continue
            try:
                src = open(str(path), 'rb')
            except OSError:
                continue
            with src:
                st = os.fstat(src.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
                    continue
                member = tarfile.TarInfo(rel)
                member.size, member.mtime, member.mode = st.st_size, int(st.st_mtime), st.st_mode & 0o755
                archive.addfile(member, src)


def target_status(part, rel):
    """None if rel may be restored now, else why not (a short code)."""
    if not safe_rel(rel) or is_secret(rel):
        return 'refused'
    if not any(_under(rel, r) for r in restore_roots(part, rel)):
        return 'reference'
    if part.startswith('saves:') and part != 'saves:linux':
        appid = part[6:]
        if int(appid) < SHORTCUT_IDS and \
                not (HOME / STEAM / 'steamapps' / ('appmanifest_%s.acf' % appid)).is_file():
            return 'not_installed'
        if not (HOME / COMPAT / appid / PREFIX_USER).is_dir():
            return 'no_prefix'
    if part == 'settings:steam':
        acct = re.search(r'/(\d+)/', rel[len(STEAM):], re.ASCII)
        if not acct or not (HOME / STEAM / 'userdata' / acct.group(1)).is_dir():
            return 'no_account'
    # A link anywhere on the way could send the write somewhere else.
    path = HOME
    for p in rel.split('/')[:-1]:
        path = path / p
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            return 'refused'
    if (HOME / rel).is_symlink() or ((HOME / rel).exists() and not (HOME / rel).is_file()):
        return 'refused'
    return None


def _target(part, rel):
    why = target_status(part, rel)
    if why:
        return why, None
    try:
        return None, _sha256(HOME / rel)
    except FileNotFoundError:
        return None, None
    except OSError:
        return 'refused', None


def _snapshot(targets):
    # Include the path, eligibility and old contents even when counts stay equal.
    return hashlib.sha256(json.dumps(targets, sort_keys=True).encode()).hexdigest()


def check(request):
    out = []
    raw_parts = request.get('parts') if isinstance(request, dict) else []
    for item in (raw_parts if isinstance(raw_parts, list) else []):
        if not isinstance(item, dict):
            continue
        part = item.get('id')
        raw_files = item.get('files')
        files = raw_files if isinstance(raw_files, list) else []
        if not isinstance(part, str) or part_roots(part) is None:
            out.append({'id': part, 'status': 'unknown'})
            continue
        counts, targets = {}, {}
        hashes = item.get('sha256')
        replace = new = 0
        for index, rel in enumerate(files):
            why, existing = _target(part, rel)
            if isinstance(rel, str):
                targets[rel] = (why, existing)
            if why:
                counts[why] = counts.get(why, 0) + 1
            elif existing is None:
                new += 1
            elif isinstance(hashes, list) and index < len(hashes) and existing == hashes[index]:
                counts['same'] = counts.get('same', 0) + 1
            else:
                replace += 1
        status = 'ok' if replace or new or counts.get('same') else next(
            (c for c in ('not_installed', 'no_prefix', 'no_account', 'reference', 'refused') if c in counts), 'empty')
        out.append({'id': part, 'status': status, 'replace': replace, 'new': new, 'held': counts,
                    'snapshot': _snapshot(targets)})
    return {'parts': out}


def _sha256(path):
    digest = hashlib.sha256()
    with open(str(path), 'rb') as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def restore(part, stamp, source, snapshot=None, archive_hash=None):
    if part_roots(part) is None:
        raise ValueError('unknown backup part %r' % part)
    if not isinstance(stamp, str) or not re.fullmatch(r'\d{8}-\d{6}', stamp, re.ASCII):
        raise ValueError('bad restore stamp')
    # Spool first: everything is checked before anything is written.
    spool_dir = HOME / '.cache/frame-control'
    if spool_dir.resolve() != HOME.resolve() / '.cache/frame-control':
        raise ValueError('Check the temporary folder on the headset')
    spool_dir.mkdir(parents=True, exist_ok=True)
    written, replaced, held = [], [], {}
    with tempfile.TemporaryDirectory(prefix='restore-', dir=str(spool_dir)) as tmp:
        spool = Path(tmp) / 'part.tar.gz'
        spooled = 0
        digest = hashlib.sha256()
        with open(str(spool), 'wb') as dst:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                spooled += len(chunk)
                if spooled > MAX_PART:
                    raise ValueError('backup part is too big')
                digest.update(chunk)
                dst.write(chunk)
        if snapshot and digest.hexdigest() != archive_hash:
            raise ValueError('The backup changed. Verify it and review again')
        targets, total = {}, 0
        with tarfile.open(str(spool), 'r:gz') as archive:
            for member in archive:
                if not member.isfile() or not safe_rel(member.name) or member.name in targets:
                    raise ValueError('backup has an unsafe, duplicate or non-file entry: %r' % member.name[:200])
                if member.size < 0 or member.size > MAX_FILE:
                    raise ValueError('backup file is too big')
                total += member.size
                if len(targets) >= MAX_FILES or total > MAX_PART:
                    raise ValueError('backup part is too big')
                targets[member.name] = _target(part, member.name)
        if snapshot and _snapshot(targets) != snapshot:
            raise ValueError('Files on the headset changed. Review again')
        previous = HOME / PREVIOUS / stamp
        with tarfile.open(str(spool), 'r:gz') as archive:
            for member in archive:
                why, existing = targets[member.name]
                if why:
                    held[why] = held.get(why, 0) + 1
                    continue
                if target_status(part, member.name):
                    held['changed'] = 1
                    break
                target = HOME / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix='.frame-restore-', suffix='.part', dir=target.parent)
                part_file = Path(temporary)
                try:
                    with os.fdopen(fd, 'wb') as dst:
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise ValueError('could not read archive entry')
                        with extracted as src:
                            shutil.copyfileobj(src, dst, 1024 * 1024)
                    os.chmod(str(part_file), (member.mode & 0o755) | 0o600)
                    try:
                        os.utime(str(part_file), (member.mtime, member.mtime))
                    except (OSError, OverflowError, ValueError):
                        pass
                    if _target(part, member.name) != (None, existing):
                        held['changed'] = 1
                        break
                    if existing is not None:
                        if existing == _sha256(part_file):
                            held['same'] = held.get('same', 0) + 1
                            continue
                        keep_copy = previous / member.name
                        if keep_copy.resolve() != HOME.resolve() / PREVIOUS / stamp / member.name:
                            raise ValueError('Check the folder for previous copies on the headset')
                        keep_copy.parent.mkdir(parents=True, exist_ok=True)
                        if keep_copy.exists() or keep_copy.is_symlink():
                            raise ValueError('A previous copy already exists. Review again')
                        shutil.copy2(str(target), str(keep_copy))
                        if _sha256(keep_copy) != existing or _target(part, member.name) != (None, existing):
                            held['changed'] = 1
                            break
                        os.replace(str(part_file), str(target))
                        replaced.append(member.name)
                    elif snapshot:
                        # Never replace a file created after the last check.
                        try:
                            os.link(part_file, target)
                        except FileExistsError:
                            held['changed'] = 1
                            break
                    else:
                        os.replace(str(part_file), str(target))
                    written.append(member.name)
                finally:
                    try:
                        part_file.unlink()
                    except FileNotFoundError:
                        pass
    return {'id': part, 'written': len(written), 'replaced': len(replaced), 'held': held,
            'previous': (PREVIOUS + '/' + stamp) if replaced else None}


# ---- Game Mode and Desktop Mode --------------------------------------------
#
# The Frame normally runs gamescope (Game Mode) with Plasma nested inside it as one panel
# (steamos-nested-desktop). A full Desktop Mode session is SDDM autologin into Plasma
# instead. Valve's own devkit tools (frame/devkit-utils: steamos-get-status, steamos-delete)
# read the login preference from these files. It is not the running session.

SDDM_CONFS = ('/etc/sddm.conf.d/zz-steamos-autologin.conf', '/etc/sddm.conf.d/steamos.conf')
SESSION_TARGETS = ('gamescope-session.target', 'plasma-workspace-wayland.target')
PREVIEW_UNIT = 'frame-control-desktop-preview.service'
PREVIEW_DESCRIPTION = 'Frame Control desktop preview'
PREVIEW_SECONDS = 180
NESTED_DESKTOP = '/usr/bin/steamos-nested-desktop'


def _user_env():
    runtime = '/run/user/%d' % os.getuid()
    return dict(os.environ, XDG_RUNTIME_DIR=runtime,
                DBUS_SESSION_BUS_ADDRESS='unix:path=%s/bus' % runtime)


def _session_target(unit):
    """Read the main user's manager, not a nested Plasma session bus over SSH."""
    try:
        result = subprocess.run(['systemctl', '--user', 'show', unit,
                                 '--property=LoadState', '--property=ActiveState'],
                                capture_output=True, text=True, encoding='utf-8', errors='replace',
                                timeout=5, env=_user_env())
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'
    if result.returncode:
        return 'unknown'
    properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if properties.get('LoadState') == 'not-found':
        return 'not-found'
    if properties.get('LoadState') == 'loaded':
        return properties.get('ActiveState', 'unknown')
    return 'unknown'


def _running(name, full=False):
    # This module is sent as `python3 -c <source>`: unanchored pgrep -f would
    # match the script names inside our own source, even when no script runs.
    pattern = (r'^([^ ]*/)?((ba|da|z)?sh +([^ ]*/)?)?%s( |$)' % re.escape(name)
               if full else name)
    try:
        code = subprocess.call(['pgrep', '-f' if full else '-x', pattern], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5)
        return code == 0 if code in (0, 1) else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _preview_command(args, timeout=5):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=_user_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _preview():
    """A missing unit is idle. Never adopt a different service or assume a failed probe is idle."""
    raw = _preview_command(['systemctl', '--user', 'show', PREVIEW_UNIT,
                            '-p', 'LoadState,ActiveState,Transient,InvocationID,ActiveEnterTimestampMonotonic',
                            '-p', 'Description,RuntimeMaxUSec'])
    props = dict(line.split('=', 1) for line in (raw or '').splitlines() if '=' in line)
    if props.get('LoadState') == 'not-found':
        return {}
    token = props.get('InvocationID', '')
    started = props.get('ActiveEnterTimestampMonotonic', '')
    if (props.get('Transient') == 'yes' and props.get('ActiveState') == 'active'
            and props.get('Description') == PREVIEW_DESCRIPTION
            and props.get('RuntimeMaxUSec') not in (None, '', 'infinity')
            and re.fullmatch('[0-9a-f]{32}', token) and started.isdecimal()):
        remaining = PREVIEW_SECONDS - (time.monotonic() - int(started) / 1_000_000)
        return {'id': token, 'seconds': max(0, int(remaining))}
    return None


def session():
    configured, conf = None, None
    for path in SDDM_CONFS:
        try:
            text = Path(path).read_text(encoding='utf-8', errors='replace')
        except FileNotFoundError:
            continue
        except OSError:
            # An unreadable override could supersede the base preference.
            break
        if conf is None:
            conf = path
        entries = []
        section = None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith('['):
                section = line
            elif section == '[Autologin]' and line.partition('=')[0].strip() == 'Session':
                entries.append(line.partition('=')[2].strip())
        if entries:
            conf, configured = path, (entries[0] or None) if len(entries) == 1 else None
            break
    selector = next((s for s in ('steamosctl', 'holo-session-select', 'steamos-session-select') if shutil.which(s)), None)
    # On the Frame gamescope's process is named gamescope-wl (seen on build 20261015.6141207),
    # under the start-gamescope-session script.
    gamescope = (_running('gamescope') or _running('gamescope-wl') or
                 _running('start-gamescope-session', full=True))
    plasma = _running('plasmashell')
    # Scripts have the shell's process name. A failed probe cannot establish that the panel is closed.
    scripts = (_running('holo-nested-desktop', full=True), _running('steamos-nested-desktop', full=True))
    nested = any(scripts)
    targets = {unit: _session_target(unit) for unit in SESSION_TARGETS}
    game, desktop = (targets[unit] for unit in SESSION_TARGETS)
    mode = 'unknown'
    source = 'session-targets'
    if (game, desktop) == ('active', 'inactive'):
        mode = 'game'
    elif (game, desktop) == ('inactive', 'active'):
        mode = 'desktop'
    elif game == desktop == 'not-found':
        # Older images have neither target. A compositor plus Plasma is ambiguous:
        # Desktop Mode's steamvr-plasma.service also runs gamescope and nested scripts.
        source = 'legacy-processes'
        if gamescope and plasma is False and not nested and None not in scripts:
            mode = 'game'
        elif plasma and gamescope is False and not nested and None not in scripts:
            mode = 'desktop'
    preview, available = None, False
    if mode == 'game' and source == 'session-targets' and os.access(NESTED_DESKTOP, os.X_OK):
        preview = _preview()
        available = (preview == {} and plasma is False and not nested and None not in scripts
                     and bool(shutil.which('systemd-run'))
                     and not (Path(_user_env()['XDG_RUNTIME_DIR']) / 'nested_plasma').exists())
    return {'mode': mode, 'gamescope': gamescope, 'plasma': plasma, 'nested_desktop': nested,
            'preview': preview, 'can_preview': available,
            'configured': configured, 'config_file': conf, 'selector': selector,
            'session_targets': targets, 'mode_source': source}


@contextlib.contextmanager
def _preview_lock():
    """Serialize SSH helpers on the Frame. The unit name can be reused as soon as its timer expires."""
    import fcntl  # Only the Linux headset runs these commands.
    path = Path(_user_env()['XDG_RUNTIME_DIR']) / (PREVIEW_UNIT + '.lock')
    # Keep the same inode across calls. Closing the descriptor releases the lock, even on exit.
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('A desktop preview change is in progress. Check again in a moment.')
        yield


def desktop_preview():
    with _preview_lock():
        return _start_preview()


def _start_preview():
    state = session()
    if not state['can_preview']:
        raise ValueError('Preview unavailable. Check for an open desktop and check Game Mode again.')
    env = _user_env()
    # One atomic transient service. The headset enforces the deadline even if SSH disappears.
    args = ['systemd-run', '--user', '--unit=' + PREVIEW_UNIT, '--collect', '--service-type=exec',
            '--description=' + PREVIEW_DESCRIPTION,
            '--property=RuntimeMaxSec=%ds' % PREVIEW_SECONDS, '--property=TimeoutStopSec=15s',
            '--property=KillMode=control-group', '--property=PartOf=gamescope-session.target',
            '--setenv=DISPLAY=:0', '--setenv=XDG_SESSION_TYPE=x11', '--setenv=XDG_CURRENT_DESKTOP=gamescope',
            '--setenv=XDG_RUNTIME_DIR=' + env['XDG_RUNTIME_DIR'],
            '--setenv=DBUS_SESSION_BUS_ADDRESS=' + env['DBUS_SESSION_BUS_ADDRESS'], NESTED_DESKTOP]
    if _preview_command(args, timeout=15) is None:
        raise ValueError('Could not confirm preview launch. Check again before retrying.')
    state.update(preview=_preview(), can_preview=False)
    if not state['preview']:
        raise ValueError('Could not verify the preview. Check again before retrying.')
    return state


def desktop_revert(token):
    with _preview_lock():
        preview = _preview()
        if not preview or preview['id'] != token:
            raise ValueError('The preview changed or ended. Check again.')
        if _preview_command(['systemctl', '--user', 'stop', PREVIEW_UNIT], timeout=20) is None:
            raise ValueError('Could not confirm the preview stopped. Wait for automatic close and check again.')
    return session()


def main(argv):
    cmd, args = (argv[0] if argv else ''), argv[1:]
    try:
        if cmd == 'plan':
            print(json.dumps(plan()))
        elif cmd == 'pack' and len(args) == 1:
            out = sys.stdout.buffer
            pack(args[0], out)
            out.flush()
        elif cmd == 'check':
            print(json.dumps(check(json.load(sys.stdin))))
        elif cmd == 'restore' and len(args) in (2, 4):
            print(json.dumps(restore(args[0], args[1], sys.stdin.buffer, *args[2:])))
        elif cmd == 'session':
            print(json.dumps(session()))
        elif cmd == 'desktop-preview' and not args:
            print(json.dumps(desktop_preview()))
        elif cmd == 'desktop-revert' and len(args) == 1:
            print(json.dumps(desktop_revert(args[0])))
        else:
            sys.stderr.write('usage: plan | pack PART | check | restore PART STAMP | session | '
                             'desktop-preview | desktop-revert ID\n')
            return 2
    except (OSError, ValueError, EOFError, tarfile.TarError, zlib.error) as error:
        sys.stderr.write(str(error) + '\n')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
