"""Plugged-in drain detection for the Frame's five-second comfort worker."""
import glob
import math
import subprocess
import uuid

from frame_status import read

MAX_GAP = 12  # allow one late poll, never count sleep as evidence
CONFIRM = 60


def usb_online():
    # power_source() also accepts untyped online supplies for the status card.
    # Only a host USB supply confirms input here. None means unknown, not unplugged.
    states = [read(d + '/online') for d in glob.glob('/sys/class/power_supply/*')
              if read(d + '/type') == 'USB' and read(d + '/scope') != 'Device']
    if '1' in states:
        return True
    return False if states and all(v == '0' for v in states) else None


def sample(s, now, battery, online):
    """Break confirmation on uncertainty. Only measured recovery rearms a warning."""
    d = s.setdefault('drain', {})
    b = battery or {}
    pct, watts, status = b.get('percent'), b.get('watts'), b.get('status')
    valid = (type(pct) in (int, float) and 0 <= pct <= 100 and
             type(watts) in (int, float) and math.isfinite(watts) and
             status in ('Charging', 'Discharging', 'Not charging', 'Full'))
    if s.get('monitor'):
        s['unavailable'] = (['battery'] if not valid else []) + (['USB power'] if online is None else [])
    losing = (online is True and valid and pct < 100 and watts < -0.5 and
              status in ('Discharging', 'Not charging'))
    if not 0 < now - d.get('last', now) <= MAX_GAP:
        d.pop('since', None)
        d.pop('recovering', None)
    d['last'] = now
    if not losing:
        d.pop('since', None)
        if online is False or (valid and watts >= -0.5):
            if now - d.setdefault('recovering', now) >= 10:
                d.clear()
        else:
            d.pop('recovering', None)
        return
    d.pop('recovering', None)
    if now - d.setdefault('since', now) >= CONFIRM:
        if 'id' not in d:
            d['id'] = uuid.uuid4().hex
        d['message'] = f'Battery draining while plugged in ({pct}%). Check the power connection or save your progress.'


def warning(s, now):
    d = s.get('drain', {})
    if (s.get('active') and d.get('id') and not d.get('dismissed') and
            'since' in d and 0 <= now - d['last'] <= MAX_GAP and
            d['last'] - d['since'] >= CONFIRM):
        return {'id': d['id'], 'message': d['message'], 'failed': d.get('failed', False)}
    return None


class Display:
    """Own only our transient --notify child. Never wait on the session lock for its lifetime."""
    def __init__(self, vrcmd):
        self.vrcmd = vrcmd
        self.proc = None
        self.episode = None

    def close(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.communicate()
            self.proc = None

    def update(self, s, now):
        alert = warning(s, now)
        d = s.get('drain', {})
        if d.get('id') != self.episode:
            self.close()
        # A transient gap hides the warning but keeps its episode. Reap any
        # completed result before deciding whether we can send again.
        if self.proc is not None:
            if self.proc.poll() is None:
                if not alert:
                    self.close()
                elif now - self.started > 20:
                    self.close()
                    d['failed'] = True
                return
            output = self.proc.communicate()[0]
            code = self.proc.returncode
            self.proc = None
            # KeyInUse is the one unambiguous non-delivery. Retry only on fresh drain.
            if 'KeyInUse' in output and d['attempts'] < 4:
                self.episode = None
            elif code or 'succeeded' not in output:
                d['failed'] = True
        if not alert or self.episode == alert['id']:
            return
        self.episode = alert['id']
        self.started = now
        d['attempts'] = d.get('attempts', 0) + 1
        try:
            self.proc = subprocess.Popen([self.vrcmd, '--notify', 'Frame Control: ' + alert['message']],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        except OSError:
            d['failed'] = True
