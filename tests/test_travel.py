"""Travel mode: the on-headset keeper, the endpoint and the card, without a real headset."""
import sandbox  # noqa: F401 (first: isolates app state, SSH and telemetry)
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_travel as travel  # noqa: E402


class FakeSteamVR:
    """The live /driver_cv/enableTravelMode property, as Steam's client reports it."""

    def __init__(self, live=False, fail=False):
        self.live, self.fail, self.sets = live, fail, []

    def get(self):
        if self.fail:
            raise RuntimeError("Steam's UI isn't answering")
        return self.live

    def put(self, on):
        if self.fail:
            raise RuntimeError("Steam's UI isn't answering")
        self.sets.append(on)
        self.live = on


@unittest.skipUnless(os.name == 'posix', 'the keeper locks with fcntl on the headset')
class Keeper(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (mock.patch.object(travel, 'ROOT', Path(tmp.name) / 'travel'),
                      mock.patch.object(travel, 'boot', return_value='boot-1'),
                      # CLOCK_BOOTTIME is Linux-only (the headset); CI also runs on macOS.
                      mock.patch.object(travel, 'clock', return_value=1000.0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.vr, self.started = FakeSteamVR(), []

    def run_command(self, action):
        return travel.command({'action': action}, get=self.vr.get, put=self.vr.put,
                              start=lambda: self.started.append(True))

    def test_validation_accepts_only_the_three_actions(self):
        for body in ({}, None, [], {'action': 'enable'}, {'action': 'ON'}, {'action': 'reboot'}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                travel.validate(body)
        self.assertEqual([travel.validate({'action': a}) for a in ('status', 'on', 'off')], ['status', 'on', 'off'])

    def test_on_sets_steamvr_saves_private_state_and_starts_one_worker(self):
        out = self.run_command('on')
        self.assertEqual(self.vr.sets, [True])
        self.assertEqual(self.started, [True])
        self.assertTrue(out['on'] and out['live'] and out['worker'])
        self.assertIsNone(out['error'])
        state = travel.ROOT / 'state.json'
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(travel.ROOT.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(state.read_text())['boot'], 'boot-1')

    def test_on_is_not_saved_when_steamvr_refuses(self):
        self.vr.fail = True
        with self.assertRaises(RuntimeError):
            self.run_command('on')
        self.assertEqual(self.started, [])
        self.assertFalse(travel.read_state().get('on'))

    def test_worker_puts_it_back_after_the_driver_resets_it_on_wake(self):
        self.run_command('on')
        s = travel.read_state()
        travel.keep(s, travel.clock(), self.vr.get, self.vr.put)
        self.assertEqual(self.vr.sets, [True])  # still on: nothing to do
        self.vr.live = False  # what SteamVR does when the headset leaves standby
        travel.keep(s, travel.clock(), self.vr.get, self.vr.put)
        self.assertEqual(self.vr.sets, [True, True])
        self.assertEqual(s['reapplied'], 1)
        self.assertIsNone(s['error'])

    def test_worker_reports_but_survives_steam_being_away(self):
        s = {'on': True}
        self.vr.fail = True
        travel.keep(s, 10, self.vr.get, self.vr.put)
        self.assertIn("Steam's UI isn't answering", s['error'])
        self.assertEqual(s['heartbeat'], 10)

    def test_watch_recovers_across_wakes_and_stops_after_failed_off(self):
        self.run_command('on')

        def steam(expr):
            if 'GetBoolPathProperty' in expr:
                return self.vr.get()
            self.vr.put(expr.endswith(', true)'))
            return {'result': 1}

        def cycles():
            self.vr.live = False
            yield
            self.assertEqual(self.run_command('status')['reapplied'], 1)
            self.vr.live, self.vr.fail = False, True
            yield
            self.assertIn('Could not keep', self.run_command('status')['error'])
            self.vr.fail = False
            yield
            out = self.run_command('status')
            self.assertEqual(out['reapplied'], 2)
            self.assertTrue(out['worker'] and out['live'])
            self.assertIsNone(out['error'])
            self.vr.fail = True
            self.run_command('off')
            self.vr.live, self.vr.fail = False, False
            yield
            self.fail('worker continued after off')

        steps = cycles()
        with mock.patch.object(travel, '_steam', steam), mock.patch.object(travel.time, 'sleep', lambda _: next(steps)):
            travel.watch()
        self.assertEqual(self.vr.sets, [True, True, True])
        self.assertFalse(self.run_command('status')['worker'])

    def test_off_stops_the_worker_and_restores_normal_tracking(self):
        self.run_command('on')
        out = self.run_command('off')
        self.assertEqual(self.vr.sets, [True, False])
        self.assertFalse(out['on'] or out['live'] or out['worker'])
        self.assertFalse(travel.read_state()['on'])

    def test_off_still_stops_the_worker_when_steamvr_is_unreachable(self):
        self.run_command('on')
        self.vr.fail = True
        out = self.run_command('off')
        self.assertFalse(travel.read_state()['on'])
        self.assertIn('switch itself off the next time the headset sleeps or restarts', out['error'])
        self.assertIsNone(out['live'])
        self.vr.fail = False
        self.assertTrue(self.run_command('status')['live'])
        self.vr.live = False  # next wake
        self.assertIsNone(self.run_command('status')['error'])
        self.assertFalse(travel.read_state().get('error'))

    def test_a_headset_restart_ends_travel_mode(self):
        self.run_command('on')
        self.vr.live = False
        with mock.patch.object(travel, 'boot', return_value='boot-2'):
            out = self.run_command('status')
        self.assertFalse(out['on'] or out['live'] or out['worker'])
        self.assertIn('restarted', out['note'])
        self.assertEqual(self.started, [True])
        self.assertEqual(self.vr.sets, [True])

    def test_watch_never_reapplies_a_previous_boot(self):
        self.run_command('on')
        with mock.patch.object(travel, 'boot', return_value='boot-2'), \
                mock.patch.object(travel, 'keep', side_effect=AssertionError('reapplied after restart')):
            travel.watch()
        self.assertFalse(travel.read_state()['on'])

    def test_status_flags_a_silent_worker(self):
        s = {'on': True, 'heartbeat': 100}
        self.assertTrue(travel.view(s, 110, self.vr.get)['worker'])
        out = travel.view(s, 100 + travel.STALE + 1, self.vr.get)
        self.assertFalse(out['worker'])
        self.assertIn('not being kept on', out['error'])

    def test_status_reports_travel_mode_turned_on_in_the_headset(self):
        out = travel.view({'on': False}, 0, FakeSteamVR(live=True).get)
        self.assertEqual((out['on'], out['live']), (False, True))

    def test_watch_exits_once_turned_off(self):
        self.run_command('off')
        with mock.patch.object(travel, 'keep') as keep:
            travel.watch()  # returns instead of looping
        keep.assert_not_called()

    def test_javascript_names_only_the_travel_property(self):
        seen = []
        with mock.patch.object(travel, '_steam', side_effect=lambda expr: seen.append(expr) or {'result': 1}):
            travel.write_live(True)
        with mock.patch.object(travel, '_steam', side_effect=lambda expr: seen.append(expr) or False):
            self.assertIs(travel.read_live(), False)
        self.assertEqual(seen, [
            'SteamClient.OpenVR.PathProperties.SetBoolPathProperty("/driver_cv/enableTravelMode", true)',
            'SteamClient.OpenVR.PathProperties.GetBoolPathProperty("/driver_cv/enableTravelMode")'])
        with mock.patch.object(travel, '_steam', return_value={'result': 0, 'message': 'no'}):
            with self.assertRaisesRegex(RuntimeError, 'refused'):
                travel.write_live(True)
        with mock.patch.object(travel, '_steam', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'did not report'):
                travel.read_live()


class Endpoint(unittest.TestCase):
    def test_bad_actions_never_reach_the_headset(self):
        import server
        for body in ({}, {'action': 'reboot'}, {'action': 'on; rm -rf ~'}):
            with self.subTest(body=body), mock.patch.object(server, 'ssh') as ssh:
                with self.assertRaises(server.Failure) as raised:
                    server.travel(body)
                self.assertEqual(raised.exception.status, 400)
                ssh.assert_not_called()

    def test_only_status_is_retried_and_errors_without_state_fail(self):
        import server
        with mock.patch.object(server, 'ssh', return_value='{"on": true, "live": true}') as ssh:
            self.assertEqual(server.travel({'action': 'on'}), {'on': True, 'live': True})
        self.assertFalse(ssh.call_args.kwargs['retry'])
        with mock.patch.object(server, 'ssh', return_value='{"on": false}') as ssh:
            server.travel({'action': 'status'})
        self.assertTrue(ssh.call_args.kwargs['retry'])
        with mock.patch.object(server, 'ssh', return_value='{"error": "SteamVR refused"}'):
            with self.assertRaises(server.Failure) as raised:
                server.travel({'action': 'on'})
        self.assertEqual(raised.exception.status, 409)

    @unittest.skipUnless(os.name == 'posix', 'runs the cached helper as the headset would')
    def test_cached_bundle_is_its_own_and_runs_the_travel_helper(self):
        import server
        with tempfile.TemporaryDirectory() as tmp:
            here, home = Path(tmp) / 'ui', Path(tmp) / 'frame'
            here.mkdir()
            home.mkdir()
            (here / 'frame_steam.py').write_text('# steam\n')
            (here / 'frame_travel.py').write_text('import json, sys\nprint(json.dumps({"on": False, "got": sys.argv[1]}))\n')

            def ssh(remote, *, stdin, timeout, retry=False):
                return subprocess.run([sys.executable, '-'], input=stdin, capture_output=True, text=True, check=True,
                                      env={**os.environ, 'HOME': str(home)}).stdout

            with mock.patch.object(server, 'HERE', here), mock.patch.object(server, 'ssh', side_effect=ssh):
                out = server.travel({'action': 'status'})
            self.assertEqual(json.loads(out['got']), {'action': 'status'})
            cached, = (home / '.cache/frame-control/travel').iterdir()
            self.assertEqual(sorted(p.name for p in cached.iterdir()), sorted(server.TRAVEL_FILES))

    def test_route_and_page_wiring(self):
        import server
        self.assertIn(('/api/travel', 'status'), server.POLLS)
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        for needle in ('id="travel"', 'id="travelToggle"', 'id="travelStatus"', '/travel-ui.js', 'href="#travel"'):
            self.assertIn(needle, page)
        self.assertIn('not yet in a moving plane or car', page)


class Card(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node exercises production page JS')
    def test_card(self):
        result = subprocess.run(['node', '--test', str(ROOT / 'tests/travel_ui.cjs')],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
