"""Offline USB, battery and SteamVR fixtures for the shipped comfort worker."""
import sandbox  # noqa: F401
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_comfort as comfort
import frame_drain as drain

LOSS = dict(percent=60, status='Discharging', watts=-3.8)
CHARGE = dict(percent=60, status='Charging', watts=3.8)
TIMED = dict(action='start', minutes=30, breakMinutes=0, stillMinutes=0, batteryAlert=True, heatAlert=False)


def monitor():
    return comfort.new_session({'action': 'monitor'}, 0, 'boot')


def step(s, now, battery=LOSS, online=True):
    def unexpected(*args):
        raise AssertionError('unexpected timer reminder or dashboard')
    comfort.tick(s, now, {'battery': battery, 'usbOnline': online}, warn=unexpected, go_home=unexpected)


class DrainTests(unittest.TestCase):
    def test_measured_drain_only_at_high_and_low_charge(self):
        for pct in (60, 10):
            b = dict(LOSS, percent=pct)
            for reading, online, expected in (
                    (b, True, True), (dict(b, status='Not charging'), True, True),
                    (dict(CHARGE, percent=pct), True, False),
                    (dict(b, status='Full'), True, False), (dict(b, percent=100), True, False),
                    (dict(b, status='Not charging', watts=-0.06), True, False),
                    (dict(b, status='Charging'), True, False), (dict(b, watts=-0.5), True, False),
                    (None, True, False), (b, None, False), (b, False, False),
                    (dict(b, percent=None), True, False), (dict(b, percent=True), True, False),
                    (dict(b, watts=None), True, False), (dict(b, watts=float('-inf')), True, False),
                    (dict(b, status=None), True, False)):
                with self.subTest(battery=reading, online=online):
                    s = monitor()
                    for now in range(0, 121, 5):
                        step(s, now, reading, online)
                        self.assertEqual(bool(drain.warning(s, now)), expected and now >= 60)
                    self.assertEqual(s['events'], [])

    def test_unknown_interrupted_and_stale_samples_break_confirmation(self):
        for b, online in ((None, True), (LOSS, None), (LOSS, False), (CHARGE, True)):
            s = monitor()
            for now in range(0, 60, 5):
                step(s, now)
            step(s, 60, b, online)
            for now in range(65, 125, 5):
                step(s, now)
                self.assertIsNone(drain.warning(s, now))
        for after in (50, 55, 10000):
            s = monitor()
            for now in range(0, 60, 5):
                step(s, now)
            step(s, after)
            step(s, after + 10)
            self.assertIsNone(drain.warning(s, after + 10))

    def test_timed_opt_in_and_recovery(self):
        for enabled in (True, False):
            s = comfort.new_session(dict(TIMED, batteryAlert=enabled), 0, 'boot')
            for now in range(0, 61, 5):
                step(s, now)
            self.assertEqual(bool(drain.warning(s, 60)), enabled)
            self.assertIsNone(drain.warning(s, 80))
        s = monitor()
        for now in range(0, 61, 5):
            step(s, now)
        first = drain.warning(s, now)['id']
        step(s, 65, CHARGE)
        self.assertIsNone(drain.warning(s, 65))
        for now in range(70, 131, 5):
            step(s, now)
        self.assertEqual(drain.warning(s, 130)['id'], first)
        for now in (135, 140, 145):
            step(s, now, CHARGE)
        for now in range(150, 211, 5):
            step(s, now)
        self.assertNotEqual(drain.warning(s, now)['id'], first)

    def test_steamvr_busy_or_failed_does_not_spam_or_open_home(self):
        for result, count in [('busy', 4), ('unavailable', 1), ('error', 1), ('then_ok', 2), ('timeout', 1)]:
            with self.subTest(result=result), patch.object(drain.subprocess, 'Popen') as launch:
                def start(*args, **kwargs):
                    if result == 'unavailable':
                        raise OSError('unavailable')
                    proc = Mock(returncode=0)
                    proc.poll.return_value = None if result == 'timeout' else 0
                    busy = result == 'busy' or (result == 'then_ok' and launch.call_count == 1)
                    proc.communicate.return_value = ('KeyInUse' if busy else
                                                     'failed' if result == 'error' else 'succeeded', None)
                    return proc
                launch.side_effect = start
                s, display = monitor(), drain.Display(comfort.VRCMD)
                for now in range(0, 121, 5):
                    step(s, now)
                    display.update(s, now)
                self.assertEqual(launch.call_count, count)
                for call in launch.call_args_list:
                    self.assertEqual(call.args[0][:2], [comfort.VRCMD, '--notify'])
                self.assertEqual(drain.warning(s, now)['failed'], result != 'then_ok')

    @unittest.skipUnless(os.name == 'posix', 'Frame notification executable')
    def test_busy_result_survives_missing_reading_until_drain_reconfirms(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = Path(tmp) / 'vrcmd'
            calls = cmd.with_suffix('.calls')
            cmd.write_text("""#!/bin/sh
echo "$1" >> "$0.calls"
if [ "$(wc -l < "$0.calls")" -eq 1 ]; then echo KeyInUse; else echo succeeded; fi
""")
            cmd.chmod(0o700)
            s, display = monitor(), drain.Display(str(cmd))
            for now in range(0, 181, 5):
                step(s, now, None if now == 65 else LOSS)
                display.update(s, now)
                if display.proc:
                    display.proc.wait(timeout=3)
                if now == 125:
                    self.assertEqual(calls.read_text().split(), ['--notify'])
            self.assertEqual(calls.read_text().split(), ['--notify', '--notify'])
            self.assertFalse(drain.warning(s, now)['failed'])

    @unittest.skipUnless(os.name == 'posix', 'Frame worker uses flock')
    def test_monitor_after_cancel_waits_for_previous_version_to_exit(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, patch.object(comfort, 'ROOT', Path(tmp)), \
             patch.object(comfort, 'boot', return_value='boot'), patch.object(comfort, 'clock', return_value=0), \
             patch.object(comfort.subprocess, 'Popen') as launch:
            comfort.save(comfort.new_session(TIMED, 0, 'boot'))
            with comfort.locked('worker.lock') as previous:
                comfort.command({'action': 'cancel'})

                def old_worker_wakes(_):
                    # The previous release only knows timed sessions. It must still
                    # see the cancellation when it wakes and takes state.lock.
                    with comfort.locked(nonblocking=True):
                        self.assertFalse(comfort.read_state()['active'])
                        launch.assert_not_called()
                        fcntl.flock(previous, fcntl.LOCK_UN)

                # Simulate the inherited descriptor staying open in the child.
                def spawn(*args, **kwargs):
                    self.addCleanup(os.close, os.dup(kwargs['pass_fds'][0]))

                launch.side_effect = spawn
                with patch.object(comfort.time, 'sleep', side_effect=old_worker_wakes):
                    started = comfort.command({'action': 'monitor'})
                self.assertTrue(started['active'] and started['monitor'])
                launch.assert_called_once()
                with self.assertRaises(BlockingIOError), comfort.locked('worker.lock', nonblocking=True):
                    self.fail('worker ownership lost during startup')

    @unittest.skipUnless(os.name == 'posix', 'Frame worker uses flock')
    def test_stuck_worker_leaves_cancelled_session_inactive(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(comfort, 'ROOT', Path(tmp)), \
             comfort.locked('worker.lock'), patch.object(comfort.time, 'monotonic', side_effect=[0, 8]), \
             patch.object(comfort.subprocess, 'Popen') as launch:
            comfort.save({'active': False, 'id': 'cancelled'})
            with self.assertRaisesRegex(ValueError, 'still stopping'):
                comfort.command({'action': 'monitor'})
            self.assertEqual(comfort.read_state(), {'active': False, 'id': 'cancelled'})
            launch.assert_not_called()

    def test_usb_confirmation_excludes_unknown_and_peripheral_supplies(self):
        for kind, online, scope, result in [('Battery', '1', None, None), (None, '1', None, None),
                                            ('USB', '1', 'Device', None), ('USB', '0', None, False),
                                            ('USB', None, None, None), ('USB', '1', None, True)]:
            values = {'node/type': kind, 'node/online': online, 'node/scope': scope}
            with patch.object(drain.glob, 'glob', return_value=['node']), patch.object(drain, 'read', values.get):
                self.assertIs(drain.usb_online(), result)

    @unittest.skipUnless(os.name == 'posix', 'Frame worker uses flock')
    def test_worker_from_sysfs_to_dismissal_and_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for node, fields in [('usb', dict(type='USB', online=1)),
                                 ('gauge', dict(type='Battery', capacity=10, status='Discharging',
                                                voltage_now=3800000, current_now=-1000000))]:
                (root / node).mkdir()
                for key, value in fields.items():
                    (root / node / key).write_text(str(value))
            now = 0
            def advance(seconds):
                nonlocal now
                now += seconds
                status = comfort.command({'action': 'status'})
                if now <= 60:
                    launch.assert_not_called()
                elif now == 65:
                    alert = status['drainWarning']
                    self.assertIn('10%', alert['message'])
                    launch.assert_called_once()
                    self.assertEqual(launch.call_args.args[0], [comfort.VRCMD, '--notify',
                                                             'Frame Control: ' + alert['message']])
                    self.assertTrue(comfort.command({'action': 'dismiss', 'id': 'old'})['drainWarning'])
                    self.assertIsNone(comfort.command({'action': 'dismiss', 'id': alert['id']})['drainWarning'])
                else:
                    self.assertIsNone(status['drainWarning'])
                    launch.return_value.kill.assert_called_once()
                if now >= 150:
                    self.assertFalse(comfort.command({'action': 'cancel'})['active'])

            with patch.object(comfort, 'ROOT', root), patch.object(comfort, 'clock', lambda: now), \
                 patch.object(comfort, 'boot', lambda: 'boot'), patch.object(comfort.time, 'sleep', advance), \
                 patch.object(drain.glob, 'glob', return_value=[str(root / 'usb'), str(root / 'gauge')]), \
                 patch.object(comfort.subprocess, 'Popen') as launch:
                comfort.command({'action': 'monitor'})
                self.assertTrue(comfort.command({'action': 'cancel', 'id': 'old'})['active'])
                launch.reset_mock()
                launch.return_value.poll.return_value = None
                comfort.watch()
                launch.assert_called_once()
                self.assertEqual(comfort.command({'action': 'status'})['events'], [])

    @unittest.skipUnless(shutil.which('node'), 'Node exercises both warning controls')
    def test_companion_and_headset_dismiss_only_the_displayed_episode(self):
        script = r"""
const assert = require('node:assert/strict');
const html = require('fs').readFileSync('headset.html','utf8');
const elements = {}, byId = id => elements[id] ??= {hidden:true, textContent:''};
const active = {active:true, monitor:true, id:'session', events:[]};
const alert = {id:'episode', message:'Draining', failed:true};
const actions = [];
async function api(path, body) {
  assert.equal(path, '/api/comfort');
  actions.push(body);
  if (body.action === 'cancel') return {active:false};
  return body.action === 'status' ? {...active, drainWarning:alert} : active;
}
const ui = require('./connection-ui.js').mount({
  document:{hidden:false,querySelectorAll:()=>[]}, $:byId, window:{}, api, act:(_,fn)=>fn(),
  shared:{online:true,devGen:0}, startPolling:false, setTimeout:()=>1, clearTimeout:()=>{},
});
(async()=>{
  await byId('drainStart').onclick();
  assert.equal(byId('sessionStart').disabled,true);
  assert.match(byId('comfortStatus').textContent,/No timer/);
  await ui.pollComfort();
  assert.equal(byId('drainNotice').hidden,false);
  assert.match(byId('drainMessage').textContent,/could not be confirmed/);
  await byId('drainDismiss').onclick();
  assert.equal(byId('drainNotice').hidden,true);
  await byId('drainStart').onclick();
  assert.equal(byId('sessionStart').disabled,false);
  assert.deepEqual(actions.splice(0), [{action:'monitor'},{action:'status'},
    {action:'dismiss',id:'episode'},{action:'cancel',id:'session'}]);
  const code=html.slice(html.indexOf('let drainRevision'),html.indexOf('async function refresh()'));
  const update=new Function('byId','api',code+';return updateDrain')(byId,api);
  await update(false);
  assert.equal(actions.length,0);
  await update(true);
  assert.equal(byId('drainWarning').hidden,false);
  assert.equal(byId('drainMessage').textContent,'Draining');
  await byId('drainDismiss').onclick();
  assert.equal(byId('drainWarning').hidden,true);
  assert.deepEqual(actions,[{action:'status'},{action:'dismiss',id:'episode'}]);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
        result = subprocess.run(['node', '-e', script], cwd=Path(comfort.__file__).parent,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
