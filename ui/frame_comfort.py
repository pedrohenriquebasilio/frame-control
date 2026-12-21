"""Opt-in session worker ON the Frame; no root, extra apps, or power actions.

One worker per user, shared by desktop and phone. State survives companion
connections, not headset reboots. See docs/family-comfort.md for guarantees.
"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import frame_drain
from frame_steam import Page
from frame_status import battery, thermal_alerts, activity_level

ROOT = Path.home() / '.local/state/frame-control/comfort'
VRCMD = '/opt/steamvr/bin/linuxarm64/vrcmd'
HOME_JS = """(async () => {
  SteamUIStore.Navigate('/library/home');
  await SteamClient.OpenVR.VROverlay.ShowDashboard('valve.steam.gamepadui.main');
  if (!await SteamClient.OpenVR.VROverlay.IsDashboardVisible()) throw Error('Steam dashboard did not open');
  return {path: location.pathname};
})()"""


def clock():
    # CLOCK_BOOTTIME includes headset suspend; wall-clock corrections don't alter limits.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def boot():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def validate(body):
    if not isinstance(body, dict) or body.get('action') not in ('status', 'start', 'monitor', 'dismiss', 'cancel'):
        raise ValueError('Choose status, start, monitor, dismiss or cancel')
    if body['action'] == 'dismiss' and not isinstance(body.get('id'), str):
        raise ValueError('Choose a battery warning to dismiss')
    if body['action'] == 'start':
        for key, low, high in (('minutes', 1, 240), ('breakMinutes', 0, 120), ('stillMinutes', 0, 240)):
            n = body.get(key)
            if type(n) is not int or not low <= n <= high:
                raise ValueError(f'{key} must be a whole number from {low} to {high}')
        for key in ('batteryAlert', 'heatAlert'):
            if type(body.get(key)) is not bool:
                raise ValueError(f'{key} must be true or false')
    return body


def new_session(body, now, boot_id):
    if body['action'] == 'monitor':
        return {'id': uuid.uuid4().hex, 'boot': boot_id, 'active': True, 'monitor': True,
                'started': now, 'events': [], 'options': {'batteryAlert': True}}
    return {'id': uuid.uuid4().hex, 'boot': boot_id, 'active': True,
            'options': {k: body[k] for k in ('minutes', 'breakMinutes', 'stillMinutes', 'batteryAlert', 'heatAlert')},
            'started': now, 'deadline': now + body['minutes'] * 60, 'lastSample': now,
            'used': 0, 'nextBreak': body['breakMinutes'] * 60, 'stillSent': False,
            'warned': None, 'events': [], 'seq': 0, 'latched': [], 'error': None}


def _num(value, default):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def event(s, kind, message):
    seq = s.get('seq')
    s['seq'] = (seq if type(seq) is int else 0) + 1
    events = s.get('events')
    if not isinstance(events, list):
        events = []
    events.append({'id': str(s.get('id') or '') + ':' + str(s['seq']), 'kind': kind,
                   'message': message, 'time': time.time()})
    s['events'] = events[-40:]


def notify(message, tries=8):
    # SteamVR shows one vrcmd notification at a time (a phone notification, say, for 10 s);
    # another meanwhile fails at once with VROverlayError_KeyInUse. Wait for the slot.
    for _ in range(tries):
        r = subprocess.run([VRCMD, '--notify', 'Frame Control: ' + message],
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20)
        if 'KeyInUse' not in r.stdout:
            break
        time.sleep(2)
    if r.returncode or 'succeeded' not in r.stdout:
        raise RuntimeError('SteamVR could not show the reminder: ' + (r.stderr or r.stdout)[-300:])


def home():
    # A total process deadline also bounds a CDP peer that keeps sending events
    # without completing the request. Keep cancellation ordered after this action.
    r = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--home'],
                       capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)
    if r.returncode:
        raise RuntimeError('Steam Home failed: ' + (r.stdout or r.stderr)[-300:])


def open_home():
    page = Page()
    try:
        result = page.eval(HOME_JS)
        if not isinstance(result, dict) or result.get('path') != '/routes/library/home':
            raise RuntimeError('Steam did not navigate Home')
    finally:
        page.sock.close()


def tick(s, now, sample, warn=notify, go_home=home, read_clock=clock):
    """One deterministic step; injected actions/samples also exercise a fake Frame."""
    if not s.get('active'):
        return
    o = s['options']
    s['heartbeat'] = now
    if o['batteryAlert']:
        frame_drain.sample(s, now, sample.get('battery'), sample.get('usbOnline'))
    if s.get('monitor'):
        return
    delta = max(0, min(30, now - s['lastSample']))
    s['lastSample'] = now
    level = sample.get('activity')
    b = sample.get('battery') or {}
    s['unavailable'] = []
    if o['batteryAlert'] and b.get('percent') is None:
        s['unavailable'].append('battery')
    if o['heatAlert'] and sample.get('thermal') is None:
        s['unavailable'].append('temperature')
    if (o['breakMinutes'] or o['stillMinutes']) and level is None:
        s['unavailable'].append('activity')
    s['activity'] = level
    if level in (1, 2):
        s['used'] += delta
    elif level is not None:
        s['used'] = 0
        s['nextBreak'] = o['breakMinutes'] * 60
        s['stillSent'] = False
    # Missing samples never count as time worn. No catch-up burst after a disconnect.
    if now >= s['deadline'] - 60 and s['warned'] is None:
        warn('One minute left. Save your progress; Steam Home will open.')
        s['warned'] = max(now, read_clock())
        event(s, 'warning', 'One minute left. Save your progress; Steam Home will open.')
    if s['warned'] is not None and now >= max(s['deadline'], s['warned'] + 60):
        go_home()
        s['active'] = False
        event(s, 'finished', 'Session ended: Steam Home opened. Your game is still running.')
        return
    if o['breakMinutes'] and s['used'] >= s['nextBreak']:
        warn('Time for a break. Take off the headset and rest your eyes.')
        event(s, 'break', 'Time for a break. Take off the headset and rest your eyes.')
        s['nextBreak'] = s['used'] + o['breakMinutes'] * 60
    if o['stillMinutes'] and not s['stillSent'] and s['used'] >= o['stillMinutes'] * 60:
        event(s, 'still', f"Headset still active after {o['stillMinutes']} active minute(s). Check in with the wearer.")
        s['stillSent'] = True
    pct = _num(b.get('percent'), None)
    low = pct is not None and pct <= 15 and b.get('status') == 'Discharging'
    hot = sample.get('thermal')
    for kind, enabled, value, message in (
        ('battery', o['batteryAlert'], low if b else None, 'Frame battery is low (15% or less).'),
        ('heat', o['heatAlert'], bool(hot) if hot is not None else None,
         'Frame reports a hot/critical thermal trip or battery overheat. Ask the wearer to take a break.')):
        if enabled and value and kind not in s['latched']:
            event(s, kind, message)
            s['latched'].append(kind)
        elif value is False and kind in s['latched']:
            # Battery hysteresis prevents repeated alerts around 15%.
            if kind != 'battery' or b.get('status') == 'Charging' or (pct or 0) >= 20:
                s['latched'].remove(kind)


@contextlib.contextmanager
def locked(name='state.lock', nonblocking=False):
    import fcntl  # only needed ON the Linux headset, not by desktop validation/tests
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / name).open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield f


def read_state():
    try:
        state = json.loads((ROOT / 'session.json').read_text(encoding='utf-8'))
        if not isinstance(state, dict):
            raise ValueError('Saved session must be an object')
        return state
    except FileNotFoundError:
        return {'active': False, 'events': []}
    except (ValueError, UnicodeDecodeError):
        # Preserve the unreadable state for diagnosis, then allow a new session.
        (ROOT / 'session.json').replace(ROOT / ('session-unreadable-' + uuid.uuid4().hex + '.json'))
        return {'active': False, 'events': [],
                'error': 'Saved session was unreadable. Start a new session.'}


def save(s):
    p = ROOT / 'session.tmp'
    try:
        p.write_text(json.dumps(s), encoding='utf-8')
        p.chmod(0o600)
        p.replace(ROOT / 'session.json')
    except BaseException:
        p.unlink(missing_ok=True)
        raise


def current(s, now):
    if s.get('active') and s.get('boot') != boot():
        s['active'] = False
        s['error'] = 'Headset restarted. Start a new session.'
    out = dict(s)
    out.pop('drain', None)
    out['drainWarning'] = frame_drain.warning(s, now)
    out['time'] = time.time()  # event age uses the Frame's clock, not the phone's
    deadline = _num(s.get('deadline'), now)
    warned = _num(s.get('warned'), None)
    end = max(deadline, warned + 60) if warned is not None else deadline
    out['remaining'] = max(0, end - now) if s.get('active') else 0
    beat = _num(s.get('heartbeat'), _num(s.get('started'), now))  # a hand-edited state may lack either
    if s.get('active') and now - beat > 90:
        out['error'] = ('Battery monitor is not responding. Stop it and start again.' if s.get('monitor')
                        else 'Session worker is not responding. Timer enforcement is unverified; cancel and start again.')
    return out


def watch(worker_fd=None):
    display = frame_drain.Display(VRCMD)
    try:
        with (os.fdopen(worker_fd, 'a') if worker_fd is not None else locked('worker.lock', nonblocking=True)):
            while True:
                with locked():
                    s = read_state()
                    now = clock()
                    current(s, now)
                    if not s.get('active'):
                        save(s)
                        return
                    try:
                        activity = None if s.get('monitor') else activity_level()
                        hot = None if s.get('monitor') else thermal_alerts()
                        sampled = clock()
                        b = battery()
                        online = frame_drain.usb_online() if s['options']['batteryAlert'] else None
                        if b and b.get('health') == 'Overheat':
                            hot = (hot or []) + ['battery']
                        tick(s, sampled, {'battery': b, 'usbOnline': online, 'thermal': hot, 'activity': activity})
                        display.update(s, clock())
                        s['error'] = None
                    except Exception as e:
                        display.close()
                        s.get('drain', {}).pop('since', None)
                        error = str(e)
                        if s.get('error') != error:
                            event(s, 'error', 'Session action failed: ' + error)
                        s['error'] = error
                    save(s)
                time.sleep(5)
    finally:
        display.close()


@contextlib.contextmanager
def reserve_worker():
    # A cancelled worker (possibly from an older bundle) must see inactive state
    # before we publish the next session. Leave state.lock free while it wakes.
    with contextlib.ExitStack() as stack:
        deadline = time.monotonic() + 7
        while True:
            try:
                worker = stack.enter_context(locked('worker.lock', nonblocking=True))
                break
            except BlockingIOError:
                with locked():
                    if read_state().get('active'):
                        raise ValueError('A session is already running. Cancel it before starting another.')
                if time.monotonic() >= deadline:
                    raise ValueError('Previous session worker is still stopping. Try again shortly.')
                time.sleep(0.1)
        yield worker


def command(body):
    validate(body)
    starting = body['action'] in ('start', 'monitor')
    with (reserve_worker() if starting else contextlib.nullcontext()) as worker, locked():
        s = read_state()
        now = clock()
        was_active = bool(s.get('active'))
        unreadable = bool(s.get('error')) and not (ROOT / 'session.json').exists()
        view = current(s, now)
        changed = (was_active and not s.get('active')) or unreadable
        if starting:
            if s.get('active'):
                raise ValueError('A session is already running. Cancel it before starting another.')
            s = new_session(body, now, boot())
            if not s.get('monitor'):
                event(s, 'started', 'Session started. Steam Home opens at the limit; games are not closed.')
            changed = True
        elif body['action'] == 'dismiss':
            if (view['drainWarning'] or {}).get('id') == body['id']:
                s['drain']['dismissed'] = True
                changed = True
        elif body['action'] == 'cancel':
            if 'id' in body and body['id'] != s.get('id'):
                return view  # a different session replaced the monitor
            s['active'] = False
            s['error'] = None
            if s.get('id') and not s.get('monitor'):
                event(s, 'cancelled', 'Session timer and monitoring cancelled.')
            changed = True
        if changed:
            save(s)
        if starting:
            try:
                # Pass ownership across exec so no other worker can adopt the new state.
                fd = worker.fileno()
                subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--watch', str(fd)],
                                 pass_fds=(fd,),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, close_fds=True)
            except OSError as e:
                s['active'] = False
                s['error'] = 'Could not start session worker: ' + str(e)
                event(s, 'error', s['error'])
                save(s)
                raise
        return current(s, clock()) if changed else view


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--watch':
        watch(int(sys.argv[2]))
    else:
        try:
            if sys.argv[1:] == ['--home']:
                open_home()
                print(json.dumps({'home': True}))
            else:
                print(json.dumps(command(json.loads(sys.argv[1]))))
        except Exception as e:
            print(json.dumps({'error': str(e)}))
            sys.exit(1)
