"""Fake-Frame panel responses and the headset page's real HTTP guards."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'ui'))
import frame_panels as panels

# Shape verified with vrcmd on SteamVR 2.18.1 / BUILD_ID 20260925.6191901.
OVERLAYS = """---- OVERLAYS ----
'valve.steam.desktopgame.12' -- 'Alex's <notes>', 1920x1080 visible VROverlayType_Dashboard_Main
'valve.steam.desktopgame.12.thumb' -- 'Thumb', not_visible VROverlayType_Dashboard_Thumbnail
'valve.steam.desktopgame.12.layer1' -- 'Layer', visible VROverlayType_Subview
'system.pointer' -- 'Pointer', visible VROverlayType_Basic
'valve.steam.desktopgame.13' -- 'Other', not_visible VROverlayType_Dashboard_Main
"""


class Panels(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node executes the shipped panel page')
    def test_page_keeps_the_latest_refresh_result(self):
        result = subprocess.run(['node', str(Path(__file__).with_name('panels_ui.cjs')), '-'],
                                input=panels.PAGE, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_enumerates_only_main_panels_including_hidden(self):
        rows = panels.parse_overlays(OVERLAYS)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['title'], "Alex's <notes>")
        self.assertTrue(rows[0]['visible'])
        self.assertFalse(rows[1]['visible'])

    def test_unavailable_runtime_is_not_an_empty_workspace(self):
        with self.assertRaises(panels.PanelError):
            panels.parse_overlays('SteamVR not running')
        self.assertEqual(panels.parse_overlays('---- OVERLAYS ----'), [])

    @patch.object(panels, 'run', return_value=OVERLAYS)
    def test_focus_revalidates_and_dispatches_without_shell(self, run):
        key = 'valve.steam.desktopgame.12'
        self.assertEqual(panels.focus(key)['requested'], key)
        self.assertEqual(run.call_args.args[0], [panels.VRCMD, '--showdashboard', key])

    @patch.object(panels, 'run', return_value=OVERLAYS)
    def test_closed_or_injected_panel_never_dispatches(self, run):
        for key in (None, 12, 'x;touch /tmp/bad', '../other', 'missing'):
            with self.assertRaises(panels.PanelError):
                panels.focus(key)
        self.assertEqual(run.call_count, 1)  # only valid-looking 'missing' enumerates

    def test_dashboard_recovery_rechecks_inline_flags_and_rejects_thumbnail_only(self):
        key = 'valve.steam.gamepadui.main'
        header = '---- OVERLAYS ----\n'
        main = (f"'{key}' -- 'Steam', size=0x0 not_visible VROverlayType_Dashboard_Main "
                "flags=0x69a28000 dashboard, smooth_scroll, is_premult overlayhandle=0x0000002800000019\n")
        thumb = main.replace(key, key + '.thumb').replace('_Main ', '_Thumbnail ')
        with patch.object(panels, 'run', side_effect=[header + thumb, header + thumb + main, '']) as run:
            with self.assertRaises(panels.PanelError):
                panels.focus(key)
            self.assertEqual(panels.focus(key)['requested'], key)
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [[panels.VRCMD, '--overlays']] * 2 + [[panels.VRCMD, '--showdashboard', key]])

    def test_run_uses_utf8_replace_and_parse_overlays_guards_non_string(self):
        seen = {}

        def fake_run(args, **kw):
            seen['encoding'] = kw.get('encoding')
            seen['errors'] = kw.get('errors')
            return subprocess.CompletedProcess(args, 0, 'ok', '')

        with patch.object(panels.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(panels.run(['vrcmd']), 'ok')
        self.assertEqual(seen, {'encoding': 'utf-8', 'errors': 'replace'})
        for bad in (None, 123, ['---- OVERLAYS ----']):
            with self.assertRaises(panels.PanelError):
                panels.parse_overlays(bad)

    def test_open_switcher_uses_utf8_and_wraps_invalid_or_non_dict_json(self):
        for payload in ('not-json\n', '[]\n', '"ok"\n'):
            stream = io.StringIO(payload)
            proc = Mock(stdout=stream)
            with patch.object(panels.subprocess, 'Popen', return_value=proc) as popen:
                with self.assertRaises(panels.PanelError):
                    panels.open_switcher()
            self.assertEqual(popen.call_args.kwargs.get('encoding'), 'utf-8')
            self.assertEqual(popen.call_args.kwargs.get('errors'), 'replace')
            self.assertTrue(stream.closed)

    @unittest.skipIf(sys.platform == 'win32', 'serve() uses fcntl on Linux/SteamOS')
    def test_serve_handles_missing_flatpak_and_closes_server_if_browser_popen_fails(self):
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            for err in (FileNotFoundError('no flatpak'), subprocess.TimeoutExpired(['flatpak'], 10)):
                with patch.object(panels.Path, 'home', return_value=home_path), \
                     patch.object(panels.Path, 'is_file', return_value=False), \
                     patch.object(panels.subprocess, 'run', side_effect=err):
                    with self.assertRaisesRegex(panels.PanelError, 'needs Chromium'):
                        panels.serve()

            # Missing Chromium is a prerequisite to install, marked as such through both helper hops.
            with patch.object(panels.Path, 'home', return_value=home_path), \
                 patch.object(panels.Path, 'is_file', return_value=False), \
                 patch.object(panels.subprocess, 'run', return_value=Mock(returncode=1)), \
                 patch.object(sys, 'argv', ['frame_panels.py', '--serve']), \
                 patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(panels.main(), 1)
            said = json.loads(out.getvalue())
            self.assertEqual(said['needs'], 'chromium')
            self.assertIn('install Chromium (org.chromium.Chromium) from Linux apps', said['error'])
            child = Mock(stdout=io.StringIO(out.getvalue()), poll=Mock(return_value=0))
            with patch.object(panels.subprocess, 'Popen', return_value=child), \
                 self.assertRaises(panels.MissingPrerequisite) as caught:
                panels.open_switcher()
            self.assertEqual(caught.exception.needs, 'chromium')

            fake_server = Mock(server_port=12345)
            with patch.object(panels.Path, 'home', return_value=home_path), \
                 patch.object(panels.Path, 'is_file', side_effect=lambda p: str(p) == '/usr/bin/chromium', autospec=True), \
                 patch.object(panels, 'HTTPServer', return_value=fake_server), \
                 patch.object(panels.subprocess, 'Popen', side_effect=OSError('exec failed')):
                with self.assertRaises(OSError):
                    panels.serve()
            fake_server.server_close.assert_called_once()


class HeadsetHTTP(unittest.TestCase):
    def setUp(self):
        self.server = panels.HTTPServer(('127.0.0.1', 0), panels.Handler)
        self.server.key = 'test-key'
        self.server.closing = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, path, body=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            c.request('POST' if body is not None else 'GET', path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, r.read().decode()
        finally:
            c.close()

    def test_page_is_public_but_contains_no_key_or_private_titles(self):
        status, page = self.request('/')
        self.assertEqual(status, 200)
        self.assertNotIn('test-key', page)
        self.assertIn('textContent=p.title', page)  # titles never become HTML
        self.assertEqual(self.request('/panels')[0], 403)

    @patch.object(panels, 'state', return_value={'panels': []})
    def test_auth_host_and_origin_checks(self, state):
        auth = {'X-Panel-Key': 'test-key'}
        self.assertEqual(self.request('/panels', headers=auth)[0], 200)
        for extra in ({'Host': 'evil.test'}, {'Origin': 'https://evil.test'}, {'X-Panel-Key': 'wrong'}):
            self.assertEqual(self.request('/panels', headers={**auth, **extra})[0], 403)
        self.assertEqual(state.call_count, 1)

    @patch.object(panels, 'focus', return_value={'requested': 'panel'})
    def test_post_validation_and_close(self, focus):
        auth = {'X-Panel-Key': 'test-key'}
        for body in ('[]', '{broken', '0', '"text"', 'x' * 1025):
            self.assertEqual(self.request('/focus', body, auth)[0], 400)
        self.assertEqual(focus.call_count, 0)
        self.assertEqual(self.request('/focus', '{"key":"panel"}', auth)[0], 200)
        self.assertEqual(focus.call_args.args, ('panel',))
        self.assertEqual(self.request('/close', '{}', auth)[0], 200)
        self.assertTrue(self.server.closing)

    @patch.object(panels, 'state', side_effect=panels.PanelError('offline'))
    def test_offline_is_an_error_not_a_successful_empty_list(self, state):
        status, body = self.request('/panels', headers={'X-Panel-Key': 'test-key'})
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body), {'error': 'offline'})


class OpenSwitcherHardening(unittest.TestCase):
    def test_open_switcher_times_out_and_reaps_stalled_child(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)
        fake_proc = unittest.mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout.readline.side_effect = lambda: gate.wait(5) and ''
        with patch.object(panels.subprocess, 'Popen', return_value=fake_proc):
            with self.assertRaises(panels.PanelError):
                panels.open_switcher(timeout=0.05)
        fake_proc.terminate.assert_called_once()
        fake_proc.stdout.close.assert_called()


class ServerPanelErrors(unittest.TestCase):
    """POST /api/panels open on a headset without Chromium: an instruction (409), not an error report."""

    def setUp(self):
        import server
        self.server = server

    def test_missing_chromium_is_409_and_other_helper_errors_stay_502(self):
        s = self.server
        needs = json.dumps({'error': 'The headset switcher needs Chromium on the headset.', 'needs': 'chromium'})
        with patch.object(s, 'ssh', return_value=needs), self.assertRaises(s.Failure) as caught:
            s.panels_action({'action': 'open'})
        self.assertEqual(caught.exception.status, 409)
        for reply in (json.dumps({'error': 'The headset switcher could not start.'}),
                      json.dumps({'error': 'x', 'needs': 'something-else'})):
            with self.subTest(reply=reply), patch.object(s, 'ssh', return_value=reply), \
                    self.assertRaises(s.Failure) as caught:
                s.panels_action({'action': 'open'})
            self.assertEqual(caught.exception.status, 502)

    def post_open(self, ssh_argv):
        s = self.server
        body = b'{"action": "open"}'
        handler = s.Handler.__new__(s.Handler)
        handler.path, handler.rfile = '/api/panels', io.BytesIO(body)
        handler.headers = {'Content-Length': str(len(body)), 'Content-Type': 'application/json'}
        sent = []
        with patch.object(s, 'SSH', ssh_argv), patch.object(s, 'ensure_master', lambda: None), \
                patch.object(s.Handler, 'local_request', return_value=True), \
                patch.object(s.frame_telemetry, 'diagnostic') as diagnostic, \
                patch.object(s.Handler, 'send_error_json', lambda self, msg, status, *a: sent.append((status, msg))), \
                patch.object(s.Handler, 'send_json', lambda self, data, *a: sent.append((200, data))):
            handler.do_POST()
        return sent[0], diagnostic.called

    @unittest.skipIf(sys.platform == 'win32', 'the helper runs on the Frame (Linux)')
    def test_missing_chromium_through_real_ssh_is_409_plain_text_and_not_reported(self):
        if Path('/usr/bin/chromium').is_file() or shutil.which('flatpak'):
            self.skipTest('this machine could start a real Chromium')
        # The helper prints its JSON and exits 1, so ssh() raises before panels_action parses it: run
        # the real remote command (ssh replaced by a stand-in that runs it in a HOME with no Chromium).
        with tempfile.TemporaryDirectory() as home:
            fake = Path(home) / 'fake-ssh'
            fake.write_text('#!/bin/bash\n# argv: <host> <remote command>; stdin is the helper\n'
                            f'export HOME={home} PATH=/nonexistent:$PATH\nexec bash -c "$2"\n')
            fake.chmod(0o755)
            (status, message), reported = self.post_open([str(fake)])
        self.assertEqual(status, 409, message)
        self.assertTrue(message.startswith('The headset switcher needs Chromium on the headset'), message)
        self.assertFalse(reported)

    def test_ssh_failures_and_other_helper_errors_stay_502(self):
        fake_ssh = ('import sys; sys.stdin.buffer.read(); sys.stdout.write(sys.argv[1]); '
                    'sys.stderr.write(sys.argv[2]); sys.exit(int(sys.argv[3]))')
        error = 'The headset switcher could not start.'
        reply = json.dumps({'error': error})
        for stdout, stderr, code, words in (
                ('', 'ssh: connect to host frame port 22: Connection timed out', 255, 'Connection timed out'),
                (reply, '', 1, error),
                (reply, 'client_loop: send disconnect: Broken pipe', 255, 'client_loop: send disconnect')):
            with self.subTest(stderr=stderr, code=code):
                (status, message), _ = self.post_open([sys.executable, '-c', fake_ssh, stdout, stderr, str(code)])
                self.assertIn(status, (502, 503), message)
                self.assertIn(words, message)
                self.assertNotIn('{"error"', message)

    def test_missing_chromium_is_not_sent_as_a_diagnostic(self):
        s = self.server
        needs = json.dumps({'error': 'The headset switcher needs Chromium on the headset.', 'needs': 'chromium'})
        body = b'{"action": "open"}'
        handler = s.Handler.__new__(s.Handler)
        handler.path, handler.rfile = '/api/panels', io.BytesIO(body)
        handler.headers = {'Content-Length': str(len(body)), 'Content-Type': 'application/json'}
        sent = []
        with patch.object(s, 'ssh', return_value=needs), \
                patch.object(s.Handler, 'local_request', return_value=True), \
                patch.object(s.frame_telemetry, 'diagnostic') as diagnostic, \
                patch.object(s.Handler, 'send_error_json', lambda self, msg, status, *a: sent.append((status, msg))), \
                patch.object(s.Handler, 'send_json', lambda self, data, *a: sent.append((200, data))):
            handler.do_POST()
        diagnostic.assert_not_called()
        self.assertEqual(sent[0][0], 409)
        self.assertIn('needs Chromium', sent[0][1])
