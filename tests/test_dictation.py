"""Exercise the real review/insert route with synthetic gamescope and AT-SPI replies."""
import sandbox  # noqa: F401
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_dictation as d  # noqa: E402
import server  # noqa: E402


class Bus:
    """The accessibility service and two entries in one foreground app."""
    role = 'text'
    name = 'Draft'
    focused = 'field'
    active = editable = True
    selections = caret = 0
    attrs = {'toolkit': 'gtk'}
    pid = 123
    value = ''

    def get_object(self, owner, path, introspect):
        class Object:
            object_path = path
        return Object()

    def call(self, obj, interface, method, *args):
        path = obj.object_path
        if method == 'GetConnectionUnixProcessID':
            return self.pid
        if method == 'GetId':
            return 'session'
        if method == 'GetChildren':
            children = {d.ROOT: ['app'], 'app': ['frame'], 'frame': ['field', 'other']}
            return [(':1.2', p) for p in children.get(path, [])]
        if method == 'GetState':
            bits = [8, 24, 25, 30]
            if path == 'frame' and self.active:
                bits.append(1)
            if path == self.focused:
                bits.append(12)
                if self.editable:
                    bits.append(7)
            return [sum(1 << n for n in bits), 0]
        if method == 'GetRoleName':
            return self.role
        if method == 'GetAttributes':
            return self.attrs
        if method == 'GetInterfaces':
            return [d.TEXT, d.EDITABLE]
        if method == 'GetNSelections':
            return self.selections
        if method == 'Get':
            return {'Name': 'Notes' if path == 'app' else self.name,
                    'CaretOffset': self.caret, 'CharacterCount': len(self.value)}[args[1]]
        if (interface, method) == (d.EDITABLE, 'InsertText'):
            pos, text, size = args
            assert path == 'field' and size == len(text.encode())
            self.value = self.value[:pos] + text + self.value[pos:]
            return True
        raise AssertionError(method)


class Dictation(unittest.TestCase):
    def setUp(self):
        self.bus = Bus()
        self.properties = ('GAMESCOPE_FOCUSABLE_WINDOWS(CARDINAL) = 12, 55, 123\n'
                           'GAMESCOPE_FOCUSED_APP(CARDINAL) = 55\n')
        self.commands = []
        self.addCleanup(d.reset)
        for stub in (patch.object(server, 'ssh', self.ssh), patch.object(d, 'call', self.bus.call),
                     patch.object(d.subprocess, 'check_output', lambda *a, **k: self.properties)):
            stub.start()
            self.addCleanup(stub.stop)

    def ssh(self, command, *, stdin, timeout):
        data, source = stdin.split('\n', 1)
        self.commands.append((command, json.loads(data)))
        self.assertEqual(source, Path(d.__file__).read_text(encoding='utf-8'))
        return json.dumps(d.run(self.bus, json.loads(data)))

    def check(self):
        return server.POST['/api/dictation']({'action': 'check'})

    def insert(self, token, text='A sample sentence. Café 👋'):
        return server.POST['/api/dictation']({'action': 'insert', 'token': token, 'text': text})['status']

    def test_one_shot_into_reviewed_field_only(self):
        self.bus.value = '[]'
        self.bus.caret = 1
        target = self.check()
        self.assertEqual(target['target'], 'Notes · Draft')
        self.assertEqual(self.commands[0][1], {})
        self.assertEqual(self.bus.value, '[]')
        self.assertEqual(self.insert('forged'), 'changed')
        self.assertEqual(self.insert(target['token']), 'inserted')
        self.assertEqual(self.bus.value, '[A sample sentence. Café 👋]')
        self.assertNotIn('sample', self.commands[-1][0])
        self.assertEqual(self.insert(target['token']), 'changed')
        self.assertEqual(len(self.commands), 2)

    def test_unverified_or_secret_fields_and_focus_changes(self):
        for key, value in [('role', 'password text'), ('role', 'terminal'), ('focused', None),
                           ('name', 'PIN'), ('name', ''), ('attrs', {'type': 'password'}),
                           ('attrs', {'protected': 'true'}), ('editable', False), ('active', False),
                           ('pid', 456), ('selections', 1)]:
            with self.subTest(key=key):
                token = self.check()['token']
                with patch.object(self.bus, key, value):
                    self.assertEqual(self.insert(token), 'changed')
                    self.assertEqual(self.check(), {'status': 'unavailable'})
        token = self.check()['token']
        self.bus.focused = 'other'  # even with identical role and accessible name
        self.assertEqual(self.insert(token), 'changed')
        self.properties = self.properties.replace('12, 55, 123', '12, 55, 123, 13, 55, 123')
        self.assertEqual(self.check(), {'status': 'unavailable'})
        self.assertEqual(self.bus.value, '')

    def test_no_control_characters_replay_or_device_switch(self):
        token = self.check()['token']
        for text in ('', ' ', 'a\nb', '\r', '\t', 'a\u2028b', '\x1b', 'x' * 1001):
            self.assertEqual(self.insert(token, text), 'invalid')
        with patch.object(server, '_active_device_id', return_value='another'):
            self.assertEqual(self.insert(token), 'changed')
        with patch.object(d.time, 'monotonic', return_value=float('inf')):
            self.assertEqual(self.insert(token), 'changed')
        d.reset()
        self.assertEqual(self.insert(token), 'changed')
        self.assertEqual(len(self.commands), 1)

    def test_same_widget_changes_to_password_during_final_check(self):
        token = self.check()['token']
        def change_role(obj, interface, method, *args):
            if method == 'GetNSelections':
                self.bus.role = 'password text'
            return self.bus.call(obj, interface, method, *args)

        with patch.object(d, 'call', change_role):
            self.assertEqual(self.insert(token), 'changed')
        self.assertEqual(self.bus.value, '')

    def test_dropped_reply_is_not_retried_or_reported_with_private_data(self):
        token = self.check()['token']
        with patch.object(server, 'ssh', side_effect=TimeoutError('private text')) as ssh:
            self.assertEqual(self.insert(token), 'unknown')
            self.assertEqual(self.insert(token), 'changed')
            ssh.assert_called_once()
        self.assertEqual(self.insert(self.check()['token']), 'inserted')

    @unittest.skipUnless(shutil.which('node'), 'Node checks the desktop controls')
    def test_controls(self):
        result = subprocess.run(['node', '--test', str(ROOT / 'tests/dictation.cjs')],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
