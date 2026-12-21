"""On-demand inventory of this computer's Steam installs. No Steam IPC or SSH."""
import os
from pathlib import Path
import socket

import frame_host
import frame_storage


def steam_roots():
    home = Path.home()
    if frame_host.WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam') as key:
                path, _ = winreg.QueryValueEx(key, 'SteamPath')
                if isinstance(path, str) and Path(path).is_absolute() and not Path(path).drive.startswith('\\'):
                    yield Path(path)
        except OSError:
            pass
        for var in ('ProgramFiles(x86)', 'ProgramFiles'):
            if os.environ.get(var):
                yield Path(os.environ[var]) / 'Steam'
    elif frame_host.MAC:
        yield home / 'Library/Application Support/Steam'
    else:
        yield home / '.steam/steam'
        yield home / '.steam/root'
        yield Path(os.environ.get('XDG_DATA_HOME') or home / '.local/share') / 'Steam'
        yield home / '.local/share/Steam'
        yield home / '.var/app/com.valvesoftware.Steam/.local/share/Steam'
        yield home / 'snap/steam/common/.local/share/Steam'


def diagnose():
    report = {'computer': socket.gethostname(), 'discovery': 'not-found', 'libraries': []}
    # A library shared by two clients only needs one manifest scan. Each
    # client still has its own index, even if its root was listed by another.
    roots, libraries = set(), set()
    for root in steam_roots():
        try:
            if not (root / 'steamapps').is_dir():
                continue
            canonical = os.path.normcase(os.path.realpath(root))
            if canonical in roots:
                continue
            roots.add(canonical)
            data = frame_storage.inventory(steam=root, installed_only=True, seen=libraries)
        except OSError as error:
            report['discovery'] = frame_storage.state(error)
            continue
        if report['discovery'] == 'not-found' or data['discovery'] != 'ok':
            report['discovery'] = data['discovery']
        for lib in data['libraries']:
            games = sorted((app['name'] for app in lib['apps'] if app['kind'] == 'game'), key=str.casefold)
            report['libraries'].append({'path': lib['path'], 'state': lib['state'], 'games': games})
    return report
