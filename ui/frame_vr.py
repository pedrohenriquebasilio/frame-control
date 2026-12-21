"""Frame Control's performance HUD and read-only SteamVR shortcut checks.

Controls remain blocked pending idle-headset verification; no playspace writes
are exposed. See docs/vr-utilities.md for the probe evidence and follow-up.
"""
import ctypes as C
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from frame_status import OpenVR, battery, max_temp, performance

ROOT = Path.home() / '.local/share/frame-control/vr'
APPID = '2000250025'


def validate(body):
    action = body.get('action') if isinstance(body, dict) else None
    if action not in ('hud-start', 'hud-stop', 'comfort-check', 'room-view-test'):
        raise ValueError('Unknown VR action. Playspace controls are disabled.')
    return action


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def process_identity(pid):
    try:
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        if b'frame-control-hud' in args and b'xterm' in Path(f'/proc/{pid}/comm').read_bytes():
            return stat[19]  # field 22, starttime; protects against PID reuse
    except (OSError, IndexError):
        pass
    return None


def _read_saved(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


STEAMVR = Path('/opt/steamvr')
COMPOSITOR = 'openvr.component.vrcompositor'
ROOM_VIEW = '/actions/system/in/toggleroomview'
RECENTER = '/actions/quickrecenter/in/recenter'


def _rows(obj, key):
    rows = obj.get(key) if isinstance(obj, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _bindings(manifest, device):
    """Follow only known, local default profiles, never a URL supplied by a binding."""
    name = f'vrcompositor_bindings_{device}.json'
    if device == 'gamepad':
        directory = STEAMVR / 'resources/config'
        defaults = [r for r in _rows(manifest, 'default_bindings') if r.get('controller_type') == device]
    else:
        directory = STEAMVR / 'drivers' / device / 'resources/input'
        profile = _read_saved(directory / ('input_profile.json' if device == 'frame_hmd'
                                           else 'frame_controller_profile.json'))
        inputs = profile.get('input_source')
        system = inputs.get('/input/system') if isinstance(inputs, dict) else None
        if (profile.get('controller_type') != device or not isinstance(system, dict)
                or system.get('type') != 'button' or system.get('click') is not True):
            return {}
        defaults = [r for r in _rows(profile, 'default_bindings') if r.get('app_key') == COMPOSITOR]
    if len(defaults) != 1 or defaults[0].get('binding_url') != name:
        return {}
    doc = _read_saved(directory / name)
    if doc.get('app_key') != COMPOSITOR or doc.get('controller_type') != device:
        return {}
    bindings = doc.get('bindings')
    return bindings if isinstance(bindings, dict) else {}


def comfort_controls():
    manifest = _read_saved(STEAMVR / 'resources/config/vrcompositor_actions.json')
    actions = {str(a.get('name')).lower() for a in _rows(manifest, 'actions')
               if a.get('type') == 'boolean' and a.get('scope') == 'global'}
    head = _bindings(manifest, 'frame_hmd')
    hands = _bindings(manifest, 'frame_controller')
    pad = _bindings(manifest, 'gamepad')

    def bound(bindings, path, gesture, action):
        sources = _rows(bindings.get(action.split('/in/')[0]), 'sources')
        matches = [s for s in sources if s.get('path') == path]
        if action not in actions or len(matches) != 1 or matches[0].get('mode') not in ('button', 'complex_button'):
            return False
        inputs = matches[0].get('inputs')
        target = inputs.get(gesture) if isinstance(inputs, dict) else None
        return isinstance(target, dict) and str(target.get('output')).lower() == action

    def both(gesture, action):
        return all(bound(hands, f'/user/hand/{side}/input/system', gesture, action)
                   for side in ('left', 'right'))

    return {
        'headsetDouble': bound(head, '/user/head/input/system', 'double', ROOM_VIEW),
        'headsetDashboard': bound(head, '/user/head/input/system', 'single', '/actions/system/in/opendashboard'),
        'gamepadDouble': bound(pad, '/user/gamepad/input/back', 'double', ROOM_VIEW),
        'controllerDouble': both('double', ROOM_VIEW),
        'controllerHold': both('long', RECENTER),
    }


# Valve openvr_capi.h, IVRSystem_026::PollNextEvent. Linux packs VREvent_t
# at 4 bytes. Ignore the payload, including any unrelated input events.
class _Event(C.Structure):
    _pack_ = 4
    _fields_ = [('kind', C.c_uint32), ('device', C.c_uint32), ('age', C.c_float),
                ('data', C.c_uint64 * 6)]


def room_view_test():
    shown, hidden, dashboard = 526, 527, 502
    changes = dashboards = 0
    first = last = None
    try:
        with OpenVR() as vr:
            poll = vr.function('IVRSystem_026', 30, C.c_bool, C.POINTER(_Event), C.c_uint32)
            event = _Event()
            start = time.monotonic()
            while time.monotonic() - start < 12:
                if not poll(C.byref(event), C.sizeof(event)):
                    time.sleep(.05)
                    continue
                if event.kind == 700:  # VREvent_Quit
                    return {'result': 'unavailable'}
                if not 0 <= event.age <= time.monotonic() - start:
                    continue
                if event.kind in (shown, hidden):
                    changes += 1
                    first = first or event.kind
                    last = event.kind
                elif event.kind == dashboard:
                    dashboards += 1
    except (OSError, RuntimeError):
        return {'result': 'unavailable'}
    if changes == 2 and first == shown and last == hidden and not dashboards:
        return {'result': 'cycle'}
    return {'result': 'unexpected' if changes or dashboards else 'unknown',
            'changes': changes, 'dashboards': dashboards}


def panel(action):
    path = ROOT / 'hud.json'
    saved = _read_saved(path)
    pid = saved.get('pid')
    valid_pid = type(pid) is int and pid > 1
    running = bool(valid_pid and saved.get('start') and process_identity(pid) == saved['start'])
    if action == 'hud-stop':
        if running:
            try:
                os.kill(pid, signal.SIGTERM)  # xterm closes the PTY; child exits on HUP
            except ProcessLookupError:
                pass
        path.unlink(missing_ok=True)
        return {'message': 'HUD closed.'}
    if running:
        return {'message': 'HUD is already open. Find Frame Control HUD in the SteamVR dashboard.'}
    env = {**os.environ, 'DISPLAY': ':0'}
    p = subprocess.Popen(['xterm', '-name', 'frame-control-hud', '-title', 'Frame Control HUD',
                          '-fa', 'Monospace', '-fs', '20', '-geometry', '56x16',
                          '-bg', '#171d25', '-fg', '#d6d7d8', '-e',
                          sys.executable, str(ROOT / 'frame_vr.py'), 'hud'],
                         env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and p.poll() is None:
            tree = subprocess.check_output(['xwininfo', '-display', ':0', '-root', '-tree'],
                                           text=True, timeout=2)
            for w in re.findall(r'(0x[0-9a-f]+).*"frame-control-hud"', tree):
                owner = subprocess.check_output(['xprop', '-display', ':0', '-id', w, '_NET_WM_PID'],
                                                text=True, timeout=2)
                if owner.strip().endswith('= ' + str(p.pid)):
                    subprocess.run(['xprop', '-display', ':0', '-id', w, '-f', 'STEAM_GAME', '32c',
                                    '-set', 'STEAM_GAME', APPID], check=True, timeout=2)
                    identity = process_identity(p.pid)
                    if not identity:
                        raise RuntimeError('HUD process exited before its panel was ready')
                    save(path, {'pid': p.pid, 'start': identity})
                    return {'message': 'HUD opened. In SteamVR, select Frame Control HUD and Float in World or dock it to a controller.'}
            time.sleep(.1)
        raise RuntimeError('HUD did not create a window; is gamescope running?')
    except BaseException:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        raise


def hud():
    def fmt(v, unit=''):
        return 'unavailable' if v is None else f'{v:.1f}{unit}'
    while True:
        p, b = performance(), battery() or {}
        lines = ['FRAME CONTROL HUD', '',
                 'Compositor FPS    ' + fmt(p['compositorFps']),
                 'Compositor period ' + fmt(p['frameMs'], ' ms'),
                 'Application FPS   ' + fmt(p['appFps']),
                 'Render GPU time   ' + fmt(p['gpuMs'], ' ms'),
                 'Compositor CPU    ' + fmt(p['compositorCpuMs'], ' ms'),
                 'System CPU        ' + fmt(p['cpuPercent'], '%'),
                 'GPU clock         ' + fmt(p['gpuMHz'], ' MHz'),
                 'Hottest sensor    ' + fmt(max_temp(), ' C'),
                 'Battery           ' + fmt(b.get('percent'), '%'), '',
                 time.strftime('Updated %H:%M:%S'), 'Close this window to stop.']
        print('\033[2J\033[H' + '\n'.join(lines), flush=True)
        time.sleep(2)


def dispatch(body):
    action = validate(body)
    if action == 'comfort-check':
        return comfort_controls()
    if action == 'room-view-test':
        return room_view_test()
    import fcntl  # Only the persistent HUD needs a lock on the Frame.
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / 'control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return panel(action)


if __name__ == '__main__':
    if sys.argv[1:] == ['hud']:
        hud()
    else:
        try:
            print(json.dumps(dispatch(json.load(sys.stdin))))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
            print(json.dumps({'error': str(e)}))
            sys.exit(1)
