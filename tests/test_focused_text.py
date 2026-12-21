"""Exercise the one-shot HTTP handler, Frame helper and libei boundary offline."""
import sandbox  # noqa: F401
from contextlib import redirect_stderr
import http.client
from http.server import HTTPServer
import io
import json
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_pc_agent
import frame_text
import frame_touch
import server
import server_input


class FocusedText(unittest.TestCase):
    def setUp(self):
        self.post = server.POST['/api/input/focus']
        self.props = {'GAMESCOPE_FOCUSED_WINDOW': [11], 'GAMESCOPE_FOCUS_DISPLAY': [12346],
                      'GAMESCOPE_FOCUSABLE_WINDOWS': [11, 769, 100]}
        self.comm = 'steamwebhelper'
        self.editor = ('mCurrentFocus=Window{abc u0 org.example/.Editor}\n'
                       '    inputType=0x1 imeOptions=0x3\n    packageName=org.example autofillId=43 fieldId=0x1\n'
                       '  mServedInputConnectionWrapper=Wrapper@123')
        self.keys = []
        self.device = frame_touch.Gamescope.__new__(frame_touch.Gamescope)
        self.device.keys, self.device.held = set(), set()
        self.device.ei, self.device.device = None, object()
        self.device.wait_ready = Mock()
        self.device.pump = Mock(return_value=True)
        self.device.frame = Mock()
        self.device.L = Mock()
        self.device.L.ei_device_keyboard_key.side_effect = lambda _, key, down: self.keys.append((key, down))
        for mock in (patch.object(server, 'ssh', side_effect=self.ssh),
                     patch.object(server, '_typed_until', 0), patch.object(server, '_kde_queue', []),
                     patch.object(server, '_kde_until', 0), patch.object(server_input, '_preview', None),
                     patch.object(frame_touch, 'gamescope', return_value=(':0', self.props)),
                     patch.object(frame_touch.time, 'sleep')):
            mock.start()
            self.addCleanup(mock.stop)

    def ssh(self, command, stdin, timeout):
        source, helper, request = json.loads(stdin)
        self.assertEqual(source, (ROOT/'ui/frame_touch.py').read_text(encoding='utf8'))
        self.assertEqual(helper, (ROOT/'ui/frame_text.py').read_text(encoding='utf8'))
        self.assertNotIn('frame-42', command)
        with patch.object(frame_text.Path, 'read_text', return_value=self.comm), \
             patch.object(frame_touch, 'Gamescope', return_value=self.device), \
             patch.object(frame_text.subprocess, 'run', return_value=Mock(stdout=self.editor)):
            reply = frame_text.run(request)
        self.assertNotIn('frame-42', json.dumps(reply))
        return json.dumps(reply)

    def preview(self):
        return self.post({'action': 'check'})

    def send(self, preview, text='frame-42'):
        return self.post(dict(action='type', text=text, preview=preview['preview'], safeField=True))

    def test_desktop_steam_android_to_libei(self):
        for comm, app, surface in [('kwin_wayland', 0, 'desktop'), ('steamwebhelper', 769, 'steam'),
                                   ('lepton', 2800000015, 'android'), ('lepton', 3056000, 'android')]:
            with self.subTest(surface=surface):
                self.keys.clear()
                self.device.device = object()
                self.comm = comm
                self.props['GAMESCOPE_FOCUSABLE_WINDOWS'][1] = app
                preview = self.preview()
                self.assertEqual(preview['surface'], surface)
                self.assertEqual(self.send(preview), {'state': 'sent'})
                self.assertEqual(self.keys, [(k, down) for k in (33, 19, 30, 50, 18, 12, 5, 3)
                                             for down in (True, False)])
                self.assertFalse(self.device.keys)
                with self.assertRaises(server.Failure):
                    self.send(preview)

    @unittest.skipIf(sys.platform == 'win32', 'Android shell filter uses sed and grep')
    def test_android_11_filter_discards_history_and_private_editor_metadata(self):
        fixture = """dumpsys() {
if [ "$1" = window ]; then echo '  mCurrentFocus=Window{abc u0 org.example/.Editor}'; return; fi
cat <<'DUMP'
  mStartInputHistory:
    inputType=0x81
    packageName=old.app fieldId=0x2
  mCurrentTextBoxAttribute:
    inputType=0x20001 imeOptions=0x2
    hintText=private
    packageName=org.example autofillId=43 fieldId=1 fieldName=null
    extras=private
  mServedInputConnectionWrapper=Wrapper@123
DUMP
}
"""
        output = subprocess.check_output(['sh', '-c', fixture + frame_text.EDITOR_QUERY], text=True)
        self.assertNotIn('private', output)
        self.assertNotIn('old.app', output)
        self.editor = output
        self.props['GAMESCOPE_FOCUSABLE_WINDOWS'][1] = 3056000
        self.assertEqual(self.preview()['package'], 'org.example')
        for invalid in (output.replace('Wrapper@123', 'null'), output + output,
                        output + 'Warning: Current input method client mismatch'):
            self.editor = invalid
            self.assertNotIn('preview', self.preview())

    def test_protected_or_unidentified_android_editor_is_blocked(self):
        self.props['GAMESCOPE_FOCUSABLE_WINDOWS'][1] = 3056000
        good = self.editor
        for kind in ['0x81', '0x91', '0xe1', '0x12', '0x80081', '0x0']:
            self.editor = good.replace('0x1 ', kind + ' ')
            self.assertNotIn('preview', self.preview())
        self.editor = good.replace('u0 org.example', 'u0 different.app')
        self.assertNotIn('preview', self.preview())
        self.editor = good
        preview = self.preview()
        self.editor = good.replace('fieldId=0x1', 'fieldId=0x2')
        self.assertEqual(self.send(preview)['state'], 'changed')
        self.assertFalse(self.keys)

    def test_viewer_self_unknown_or_ambiguous_cannot_type(self):
        for app in [2001000001, 2001947813]:
            self.props['GAMESCOPE_FOCUSABLE_WINDOWS'][1] = app
            self.assertNotIn('preview', self.preview())
        self.props['GAMESCOPE_FOCUSABLE_WINDOWS'] = [11, 769, 100, 11, 769, 101]
        self.assertNotIn('preview', self.preview())
        self.props.clear()
        self.assertNotIn('preview', self.preview())

    def test_recheck_after_start_and_between_bursts(self):
        preview = self.preview()
        self.device.wait_ready.side_effect = lambda: self.props.update(GAMESCOPE_FOCUS_DISPLAY=[12602])
        self.assertEqual(self.send(preview)['state'], 'changed')
        self.assertFalse(self.keys)
        self.device.device = object()
        self.device.pump.side_effect = lambda: self.props.update(GAMESCOPE_FOCUSED_WINDOW=[7]) or True
        self.assertEqual(self.send(self.preview(), 'frame-42extra')['state'], 'partial')
        self.assertEqual(len(self.keys), 2)
        self.assertFalse(self.device.keys)
        self.assertIsNone(self.device.device)

    def test_pad_and_live_input_cannot_interrupt_a_confirmed_line(self):
        def between_characters():
            if len(self.keys) == 2:
                for send, event in ((server.remote_input, {'specialKey': 2}),
                                    (server.remote_input, {'singleclick': True}),
                                    (server.remote_input, {'key': 'é'}),
                                    (server.remote_touch, {'key': 15, 'down': True}),
                                    (server.remote_touch, {'button': 'left'})):
                    self.assertFalse(send({'events': [event]})['sent'])
                touch.assert_not_called()
                self.assertFalse(server._kde_queue)
                # A held key from a different client can still be released.
                self.assertTrue(server.remote_input({'events': [{'keyCode': 29, 'down': False}]})['sent'])
                touch.assert_called_once_with([{'key': 29, 'down': False}])
            return True

        self.device.pump.side_effect = between_characters
        with patch.object(server._touch, 'send', return_value={'state': 'ready', 'sent': True}) as touch:
            self.assertEqual(self.send(self.preview(), 'ab'), {'state': 'sent'})
            self.assertEqual(self.keys, [(30, True), (30, False), (48, True), (48, False)])
            self.assertTrue(server.remote_input({'events': [{'specialKey': 2}]})['sent'])
            touch.assert_called_with([{'key': 15, 'down': True}, {'key': 15, 'down': False}])

    def test_input_resumes_after_failed_send(self):
        preview = self.preview()
        with patch.object(server, 'ssh', side_effect=server.Failure('lost')), self.assertRaises(server.Failure):
            self.send(preview)
        with patch.object(server._touch, 'send', return_value={'state': 'ready', 'sent': True}):
            self.assertTrue(server.remote_touch({'events': [{'text': 'ok'}]})['sent'])

    def test_expiry_route_change_busy_and_no_secret_in_error(self):
        for mock in (patch.object(server, '_kde_route', object()), patch.object(server, '_kde_queue', [{}]),
                     patch.object(server_input.time, 'monotonic', return_value=1e12),
                     patch.object(server, 'ssh', side_effect=server.Failure('frame-42'))):
            preview = self.preview()
            with mock, self.assertRaises(server.Failure) as caught:
                self.send(preview)
            self.assertNotIn('frame-42', str(caught.exception))
            self.assertEqual(caught.exception.status, 409)
        self.assertFalse(self.keys)
        self.assertEqual(self.post(dict(action='test', safeField=True, preview=self.preview()['preview'],
                                        text='ignored')), {'state': 'sent'})
        self.assertEqual(self.keys, [(45, True), (45, False)])

    def test_invalid_text_never_reaches_ssh(self):
        for text in ['', 'x\n', 'x\r', '\t', '\x00', 'ñ', 'x'*501, 1]:
            with self.assertRaises(server.Failure):
                self.post(dict(action='type', safeField=True, text=text))
        with self.assertRaises(server.Failure):
            self.post(dict(action='test'))
        server.ssh.assert_not_called()

    def test_http_success_and_transport_failure_keep_text_out_of_logs(self):
        logs = io.StringIO()
        with HTTPServer(('127.0.0.1', 0), server.Handler) as httpd, redirect_stderr(logs), \
                patch.object(server.frame_telemetry, 'diagnostic') as diagnostic:
            def request(data, expected):
                thread = threading.Thread(target=httpd.handle_request)
                thread.start()
                conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
                try:
                    conn.request('POST', '/api/input/focus', json.dumps(data),
                                 {'X-Frame-UI': server.UI_KEY, 'Content-Type': 'application/json'})
                    result = conn.getresponse()
                    self.assertEqual(result.status, expected)
                    body = result.read()
                    self.assertNotIn(b'frame-42', body)
                    return json.loads(body)
                finally:
                    conn.close()
                    thread.join(5)

            for status in (200, 409):
                preview = request({'action': 'check'}, 200)['preview']
                if status == 409:
                    server.ssh.side_effect = server.Failure('frame-42')
                request(dict(action='type', preview=preview, text='frame-42', safeField=True), status)
            diagnostic.assert_not_called()
        self.assertIn('/api/input/focus', logs.getvalue())
        self.assertNotIn('frame-42', logs.getvalue())

    def test_shipped_remote_bootstrap_reads_stdin_as_data(self):
        def run(command, stdin, timeout):
            parts = shlex.split(command)
            self.assertEqual(parts[:2], ['python3', '-c'])
            # Substitute just the gamescope root read. Never contact a real X server.
            source, helper, request = json.loads(stdin)
            source += '\ngamescope = lambda: (":0", {})\n'
            result = subprocess.run([sys.executable, '-c', parts[2]], capture_output=True,
                                    input=json.dumps([source, helper, request]), text=True, timeout=10, check=True)
            self.assertEqual(result.stderr, '')
            return result.stdout
        with patch.object(server, 'ssh', side_effect=run):
            self.assertEqual(self.preview(), {'surface': 'unknown'})


class PCProbe(unittest.TestCase):
    def test_real_session_reports_foreground_without_injecting_or_activating(self):
        session = object.__new__(frame_pc_agent.Session)
        session.lock, session.input_lock = threading.RLock(), threading.RLock()
        session.stop_event, session.key_event = threading.Event(), threading.Event()
        session.src, session.codec, session.key, session.w, session.h = 'display:1', 'jpeg', 'r', 100, 100
        session.source = dict(src=session.src, x=0, y=0, w=100, h=100)
        session.input_enabled, session.released = True, False
        session.controller, session.ws = Mock(), Mock()
        session.produce = lambda: None
        host = Mock()
        session.input = frame_pc_agent.WindowsInput(host, session.source)
        host.user.GetForegroundWindow.side_effect = [0, 10, 11]
        host.rect.side_effect = [(0, 0, 20, 20), (200, 0, 40, 40)]
        session.ws.receive.side_effect = [dict(t='keyboard-check', id=n, key='ignored') for n in range(3)] + [EOFError()]
        with self.assertRaises(EOFError):
            session.start()
        replies = [call.args[0] for call in session.ws.send.call_args_list][2:]
        self.assertEqual(replies, [dict(t='keyboard-check', id=n, enabled=True, focus=focus)
                                   for n, focus in enumerate(['unknown', 'display', 'elsewhere'])])
        host.user.SetForegroundWindow.assert_not_called()
        host.send.assert_not_called()
