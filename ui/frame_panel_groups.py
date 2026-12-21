"""Companion-only panel bookmarks. No titles, viewer sessions or launch commands."""
import json
import os
import re
import tempfile
import threading

import frame_devices
import frame_host


_lock = threading.Lock()


def eligible(key):
    if key == 'valve.steam.gamepadui.main':
        return True
    match = isinstance(key, str) and re.fullmatch(r'valve\.steam\.desktopgame\.(0|[1-9][0-9]{0,9})', key)
    if not match:
        return False
    app = int(match[1])
    # frame_macview.panel_id hashes potentially short-lived window IDs into this range.
    return app <= 0xffffffff and not 2_001_000_000 <= app < 2_002_000_000


def valid(name, keys):
    return (isinstance(name, str) and 0 < len(name) <= 48 and name == name.strip() and name.isprintable()
            and isinstance(keys, list) and 0 < len(keys) <= 32
            and all(eligible(key) for key in keys) and len(set(keys)) == len(keys))


def read(path):
    try:
        groups = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(groups, dict) and all(valid(name, keys) for name, keys in groups.items()):
            return groups
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        pass
    raise ValueError('Could not read saved panel groups. The existing file was left unchanged.')


def groups_for(device, action='list', name=None, keys=None):
    if not frame_devices.NAME_RE.fullmatch(device):
        raise ValueError('Choose a saved headset.')
    path = frame_host.data_dir('panel-groups', device + '.json')
    if action == 'list':
        return read(path)
    if not isinstance(name, str) or action not in ('saveGroup', 'deleteGroup'):
        raise ValueError('Choose a panel group.')
    with _lock, frame_devices.file_lock(path.with_suffix('.lock')):
        groups = read(path)
        if action == 'saveGroup':
            if not valid(name, keys):
                raise ValueError('Enter a name up to 48 characters and choose 1–32 distinct panels.')
            if name in groups:
                raise ValueError('That name is in use. Choose another group name.')
            groups[name] = keys
        else:
            groups.pop(name, None)
        tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with tmp:
                tmp.write(json.dumps(groups).encode())
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
        return groups
