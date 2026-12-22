"""Travel mode ON the Frame: SteamVR's own vehicle tracking, kept on until turned off.

SteamVR's cv driver has a Valve travel-mode tracking preset (still 6DoF: no
accelerometer in prediction, only nearby cabin features, vehicle turns treated
as gyro drift). Its switch is the live path property below, the same one
SteamVR's "Detected Travel Conditions" popup sets. The driver turns it off
whenever the headset wakes from standby, so one opt-in worker puts it back
every few seconds until the wearer turns travel mode off. No root, settings
file, service or network listener. A headset restart always returns to normal.
See docs/travel-mode.md.
"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path.home() / '.local/state/frame-control/travel'
PROP = '/driver_cv/enableTravelMode'
INTERVAL = 3  # seconds between checks while travel mode is on
STALE = 30  # a worker silent this long is reported as not running


def clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def boot():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def validate(body):
    if not isinstance(body, dict) or body.get('action') not in ('status', 'on', 'off'):
        raise ValueError('Choose status, on or off')
    return body['action']


def _steam(expr):
    from frame_steam import Page  # only on the headset; keeps validation import-light
    with Page() as page:
        return page.eval(expr)


def read_live():
    value = _steam(f'SteamClient.OpenVR.PathProperties.GetBoolPathProperty({json.dumps(PROP)})')
    if not isinstance(value, bool):
        raise RuntimeError('SteamVR did not report travel mode')
    return value


def write_live(on):
    result = _steam(f'SteamClient.OpenVR.PathProperties.SetBoolPathProperty({json.dumps(PROP)}, {json.dumps(bool(on))})')
    if not isinstance(result, dict) or result.get('result') != 1:
        raise RuntimeError('SteamVR refused the travel mode change' +
                           (f": {result.get('message')}" if isinstance(result, dict) and result.get('message') else ''))


@contextlib.contextmanager
def locked(name='state.lock', nonblocking=False):
    import fcntl  # Linux headset only
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / name).open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield f


def read_state():
    try:
        s = json.loads((ROOT / 'state.json').read_text(encoding='utf-8'))
        return s if isinstance(s, dict) else {'on': False}
    except (FileNotFoundError, ValueError, UnicodeDecodeError):
        return {'on': False}


def save(s):
    p = ROOT / 'state.tmp'
    p.write_text(json.dumps(s), encoding='utf-8')
    p.chmod(0o600)
    p.replace(ROOT / 'state.json')


def expire(s, boot_id):
    """A headset restart ends travel mode: SteamVR starts with it off."""
    if s.get('on') and s.get('boot') != boot_id:
        s.update(on=False, error=None, note='The headset restarted, so travel mode is off.')
        return True
    return False


def keep(s, now, get=read_live, put=write_live):
    """One worker step: put travel mode back if SteamVR turned it off."""
    s['heartbeat'] = now
    try:
        if not get():
            put(True)
            s['reapplied'] = int(s.get('reapplied') or 0) + 1
        s['error'] = None
    except Exception as e:
        s['error'] = 'Could not keep travel mode on: ' + str(e)


def view(s, now, get=read_live):
    out = {'on': bool(s.get('on')), 'reapplied': int(s.get('reapplied') or 0),
           'note': s.get('note'), 'error': s.get('error')}
    try:
        out['live'] = get()
    except Exception as e:
        out['live'] = None
        out['error'] = out['error'] or 'SteamVR is not answering: ' + str(e)
    beat = s.get('heartbeat')
    out['worker'] = bool(s.get('on')) and isinstance(beat, (int, float)) and now - beat <= STALE
    if out['on'] and not out['worker']:
        out['error'] = out['error'] or 'Travel mode is not being kept on. Turn it off and on again.'
    return out


def watch():
    try:
        with locked('worker.lock', nonblocking=True):
            while True:
                with locked():
                    s = read_state()
                    if expire(s, boot()) or not s.get('on'):
                        save(s)
                        return
                    keep(s, clock())
                    save(s)
                time.sleep(INTERVAL)
    except BlockingIOError:
        pass  # one worker already keeps it on


def spawn():
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--watch'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def command(body, get=read_live, put=write_live, start=spawn):
    action = validate(body)
    with locked():
        s = read_state()
        if expire(s, boot()):
            save(s)
        if action == 'on':
            put(True)  # fails loudly; nothing is saved as on unless SteamVR took it
            s = {'on': True, 'boot': boot(), 'since': time.time(), 'heartbeat': clock(), 'reapplied': 0}
            save(s)
            start()
        elif action == 'off':
            # Saved first so the worker stops even if SteamVR can't be reached now.
            s = {'on': False}
            save(s)
            try:
                put(False)
            except Exception as e:
                s['error'] = ('SteamVR could not be reached (' + str(e) + '). Travel mode will switch itself off '
                              'the next time the headset sleeps or restarts.')
                save(s)
        out = view(s, clock(), get)
        # A failed off can resolve on the next wake without another button press.
        if not out['on'] and out['live'] is False and s.get('error'):
            s.pop('error')
            save(s)
            out['error'] = None
        return out


if __name__ == '__main__':
    if sys.argv[1:] == ['--watch']:
        watch()
    else:
        try:
            print(json.dumps(command(json.loads(sys.argv[1]))))
        except Exception as e:
            print(json.dumps({'error': str(e)}))
            sys.exit(1)
