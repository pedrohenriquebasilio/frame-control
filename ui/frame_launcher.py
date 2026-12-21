"""Runs on the Frame. Manage a single gamescope exclusion in a user shortcut."""
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple

from frame_steam import Page


LIMIT = 64 * 1024
PAGE_SIZE = 512
SNAPSHOTS = 'frame-control-launcher'
MARK = '# Frame Control VR '
RULE = 'NotShowIn=gamescope;'
CHANGED = 'Shortcut changed. Check menus again before editing.'
UNSAFE = 'Unsupported shortcut or unsafe permissions.'
CONFLICT = 'Visibility or snapshot conflict. No edits available.'


class Refused(Exception):
    pass


class Conflict(Refused):
    pass


def menus(apps):
    # Steam's VR program picker uses the true variant. Keep only shortcut paths,
    # never return commands, icons or other apps to the client.
    vr = kde = None
    try:
        with Page() as page:
            page.sock.settimeout(6)
            paths = page.eval('SteamClient.Apps.ScanForInstalledNonSteamApps(true)'
                              '.then(rows => rows.map(row => row.strShortcutPath).filter(Boolean))')
            if isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths):
                vr = {Path(p).name for p in paths if Path(p).parent == apps}
    except Exception:
        pass  # Even with Steam down the user must be able to undo.
    try:
        with tempfile.TemporaryDirectory() as cache:
            result = subprocess.run(
                ['/usr/bin/kbuildsycoca6', '--menutest'], timeout=6, check=True,
                env=dict(os.environ, XDG_CURRENT_DESKTOP='KDE', XDG_MENU_PREFIX='plasma-',
                         XDG_CACHE_HOME=cache), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            columns = (line.split(b'\t') for line in result.stdout.splitlines())
            ids = {row[1].decode() for row in columns if len(row) >= 2 and row[1].endswith(b'.desktop')}
            if ids:
                kde = ids
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    return vr, kde


def directory(stack, parent, name):
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Refused(UNSAFE)
    return fd


class Entry(NamedTuple):
    data: bytes
    mode: int
    inode: int
    revision: str

    def matches_after_rename(self, other):
        # Renaming changes ctime (and therefore revision), even for identical bytes.
        return (self.inode, self.mode, self.data) == (other.inode, other.mode, other.data)


def read(fd, name):
    if not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
        raise Refused(UNSAFE)
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb') as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o7022 or not info.st_mode & 0o200 or os.listxattr(f.fileno())):
            raise Refused(UNSAFE)
        data = f.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise Refused(UNSAFE)
        revision = hashlib.sha256(f'{name}:{info.st_ino}:{info.st_ctime_ns}:'.encode() + data).hexdigest()
        return Entry(data, stat.S_IMODE(info.st_mode), info.st_ino, revision)


def exchange(fd, left, right):
    # Linux RENAME_EXCHANGE retains both files atomically. Never fall back to
    # a destructive replace on filesystems without support.
    libc = ctypes.CDLL(None)
    rename = getattr(libc, 'renameat2', None)
    if rename is None or rename(fd, os.fsencode(left), fd, os.fsencode(right), 2):
        raise Refused('Cannot safely exchange shortcuts on this filesystem.')


def still_matches(fd, name, entry):
    try:
        return entry.matches_after_rename(read(fd, name))
    except (Refused, OSError):
        return False


def replace(fd, name, data, mode, expected):
    tmp = '.fc-' + secrets.token_hex(16)
    f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
    cleanup = True
    try:
        with os.fdopen(f, 'wb') as out:
            out.write(data)
            out.flush()
            os.fchmod(f, mode)
            os.fsync(f)
        staged = read(fd, tmp)
        before = read(fd, name)
        if staged.data != data or staged.mode != mode or before.revision != expected:
            raise Refused(CHANGED)
        exchange(fd, tmp, name)
        cleanup = False
        # An unrelated editor need not take our flock. Check the exact file
        # displaced by the exchange before allowing its removal.
        if not still_matches(fd, tmp, before):
            recovery = f'Concurrent edits. Check ~/.local/share/applications/{tmp} for the other version.'
            if still_matches(fd, name, staged):
                try:
                    exchange(fd, tmp, name)
                except Refused:
                    raise Conflict(recovery) from None
                cleanup = still_matches(fd, tmp, staged)
            os.fsync(fd)
            if not cleanup:
                raise Conflict(recovery)
            raise Refused(CHANGED)
        cleanup = True
        actual = read(fd, name)
        if not staged.matches_after_rename(actual):
            raise Refused(CHANGED)
        os.fsync(fd)
        return actual.revision
    finally:
        if cleanup:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=fd)


def snapshot(stack, share, name, key, original=None):
    if original is not None:
        with contextlib.suppress(FileExistsError):
            os.mkdir(SNAPSHOTS, 0o700, dir_fd=share)
    fd = directory(stack, share, SNAPSHOTS)
    if original is not None:
        with contextlib.suppress(FileExistsError):
            with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd), 'wb') as f:
                f.write(original)
                f.flush()
                os.fsync(f)
            os.fsync(fd)
    saved = read(fd, key)
    if saved.mode != 0o600 or digest(name, saved.data) != key:
        raise Conflict(CONFLICT)
    return saved.data


def digest(name, data):
    return hashlib.sha256(name.encode() + b'\0' + data).hexdigest()


def inspect_entry(data, name):
    text = data.decode()
    header = re.search(r'(?m)^\[Desktop Entry\](\r?\n)', text)
    if not header or '\0' in text or any(line.strip() and not line.startswith('#')
                                        for line in text[:header.start()].splitlines()):
        raise Refused(UNSAFE)
    newline = header[1]
    fields = {}
    for line in text[header.end():].splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('['):
            break
        k, sep, v = line.partition('=')
        if not sep or k.strip() in fields:
            raise Refused(UNSAFE)
        fields[k.strip()] = v.strip()
    if (fields.get('Type') != 'Application' or not fields.get('Name') or not fields.get('Exec')
            or len(re.findall(r'(?m)^\s*\[Desktop Entry\]', text)) != 1):
        raise Refused(UNSAFE)
    # Only claim our exact, contiguous two-line addition in the main group.
    marker = re.match(re.escape(MARK) + r'([0-9a-f]{64})' + newline + RULE + newline, text[header.end():])
    if (any(k in fields for k in ('OnlyShowIn', 'Hidden', 'NoDisplay'))
            or ('NotShowIn' in fields) != bool(marker) or text.count(MARK) != int(bool(marker))):
        raise Conflict(CONFLICT)
    start = header.end()
    if marker:
        return fields['Name'], marker[1], (text[:start] + text[start + marker.end():]).encode()
    addition = MARK + digest(name, data) + newline + RULE + newline
    return fields['Name'], None, (text[:start] + addition + text[start:]).encode()


def valid(name):
    return isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_. -]{0,200}\.desktop', name)


def run(action, name='', revision=''):
    if action not in ('list', 'hide', 'undo') or ((action != 'list' or name) and not valid(name)):
        raise Refused('Invalid shortcut request.')
    home = Path.home()
    apps = home / '.local/share/applications'
    with contextlib.ExitStack() as stack:
        local = directory(stack, None, home / '.local')
        share = directory(stack, local, 'share')
        try:
            fd = directory(stack, share, 'applications')
        except FileNotFoundError:
            if action == 'list':
                return {'rows': []}
            raise Refused(CHANGED)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        vr, kde = menus(apps)
        if action == 'list':
            rows = []
            # A list request can resume after the last filename scanned, even
            # when every entry in the previous page was unsupported.
            files = sorted(file for file in os.listdir(fd) if file > name and valid(file))
            for file in files[:PAGE_SIZE]:
                try:
                    entry = read(fd, file)
                    title, key, target = inspect_entry(entry.data, file)
                except Conflict:
                    rows.append(dict(file=file, problem=CONFLICT))
                    continue
                except (Refused, OSError, UnicodeError):
                    continue
                row = dict(file=file, name=title[:160], revision=entry.revision,
                           vr=None if vr is None else file in vr, kde=None if kde is None else file in kde)
                if key:
                    try:
                        with contextlib.ExitStack() as check:
                            row['updated'] = snapshot(check, share, file, key) != target
                        row['action'] = 'undo'
                    except (Refused, OSError):
                        row['problem'] = CONFLICT
                elif row['vr'] and row['kde'] and len(target) <= LIMIT:
                    row['action'] = 'hide'
                rows.append(row)
            return {'rows': rows, 'next': files[PAGE_SIZE - 1] if len(files) > PAGE_SIZE else None}

        entry = read(fd, name)
        if revision != entry.revision:
            raise Refused(CHANGED)
        original = entry.data
        _, key, target = inspect_entry(original, name)
        hide = action == 'hide'
        if hide:
            if key or name not in (vr or ()) or name not in (kde or ()) or len(target) > LIMIT:
                raise Refused('Cannot confirm this shortcut in both menus. Check again.')
            snapshot(stack, share, name, digest(name, original), original)
        elif key:
            snapshot(stack, share, name, key)
        else:
            raise Refused(CHANGED)

        written = replace(fd, name, target, entry.mode, revision)
        vr, kde = menus(apps)
        if read(fd, name).revision != written:
            raise Refused(CHANGED)
        if vr is None or name not in (kde or ()) or (name in vr) == hide:
            if hide:
                replace(fd, name, original, entry.mode, written)
                raise Refused('Menu check failed. Original shortcut restored. Check again.')
            return {'message': 'VR rule removed. Could not confirm both menus. Check again.'}
        return {'message': 'Hidden in gamescope. Still in KDE.' if hide else 'Listed in the VR scan and KDE.'}


if __name__ == '__main__':
    try:
        print(json.dumps(run(*sys.argv[1:])))
    except Refused as e:
        print(json.dumps({'conflict': str(e)}))
    except (OSError, UnicodeError):
        print(json.dumps({'error': 'Could not verify the shortcut or its snapshot. Check menus again.'}))
        sys.exit(1)
