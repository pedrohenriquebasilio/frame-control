"""Companion panel groups through the real loopback API, with a synthetic dashboard."""
import sandbox  # noqa: F401
from contextlib import ExitStack, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

UI = Path(__file__).resolve().parents[1] / 'ui'
sys.path.insert(0, str(UI))
import frame_panel_groups as groups
import frame_panels as panels
import server

DESKTOP = 'valve.steam.desktopgame.0'
CHAT = 'valve.steam.desktopgame.42'
VIEWER = 'valve.steam.desktopgame.2001543210'
ROWS = [(DESKTOP, 'Gamescope'), (CHAT, 'Discord <private>'), (VIEWER, 'Screen')]


class PanelGroups(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=str(self.root)))
        self.device = {'id': 'a', 'name': 'A'}
        stack.enter_context(patch.object(server, 'LINK', Mock(active_device=lambda: self.device)))
        stack.enter_context(patch.object(server.Handler, 'log_message'))
        stack.enter_context(patch.object(server.frame_telemetry, 'diagnostic'))
        self.rows = ROWS
        self.commands = []

        def run(args):
            self.commands.append(args)
            if args == [panels.VRCMD, '--overlays']:
                if self.rows is None:
                    raise panels.PanelError('Runtime unavailable')
                return '---- OVERLAYS ----\n' + ''.join(
                    f"'{key}' -- '{title}', not_visible VROverlayType_Dashboard_Main\n" for key, title in self.rows)
            self.assertEqual(args[:2], [panels.VRCMD, '--showdashboard'])

        def ssh(command, *, stdin, timeout, retry):
            self.assertEqual(stdin, Path(panels.__file__).read_text(encoding='utf-8'))
            argv = shlex.split(command)
            self.assertEqual(argv[:2], ['python3', '-'])
            self.assertEqual(retry, len(argv) == 2)
            with patch.object(sys, 'argv', argv[1:]), redirect_stdout(io.StringIO()) as out:
                if panels.main():
                    error = server.Failure(out.getvalue())
                    error.stdout = out.getvalue()
                    raise error
                return out.getvalue()

        stack.enter_context(patch.object(panels, 'run', side_effect=run))
        stack.enter_context(patch.object(server, 'ssh', side_effect=ssh))
        self.httpd = stack.enter_context(server.LoopbackServer(('127.0.0.1', 0), server.Handler))
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(self.httpd.shutdown)

    def post(self, action='list', device='a', status=200, **extra):
        headers = {'X-Frame-UI': server.UI_KEY, 'Content-Type': 'application/json'}
        if device:
            headers['X-Frame-Device'] = device
        conn = http.client.HTTPConnection('127.0.0.1', self.httpd.server_port, timeout=10)
        try:
            conn.request('POST', '/api/panels', json.dumps({'action': action, 'groups': True, **extra}), headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, status, data)
            return data
        finally:
            conn.close()

    def test_reopen_only_the_reviewed_member_after_reconnect(self):
        state = self.post()
        self.assertNotIn('revision', state['panels'][2])
        self.post('saveGroup', name='Couch', keys=[CHAT, DESKTOP], title='Private', ticket='Secret')
        saved = self.root / 'panel-groups' / 'a.json'
        self.assertEqual(json.loads(saved.read_text()), {'Couch': [CHAT, DESKTOP]})
        self.assertEqual(set(self.post(groups=False)), {'panels'})
        member = dict(name='Couch', key=CHAT, revision=state['panels'][1]['revision'])
        for self.rows in ([], [(DESKTOP, 'Discord <private>')], [(CHAT, 'Other')], ROWS + ROWS):
            self.assertIn('Refresh', self.post('reopen', status=409, **member)['error'])
        self.rows = None
        self.assertIn('unavailable', self.post(status=502)['error'])
        self.rows = [(CHAT, 'New title'), (DESKTOP, 'Gamescope')]
        restored = self.post()
        self.assertEqual(restored['groups'], {'Couch': [CHAT, DESKTOP]})
        self.assertTrue(all(cmd[1] == '--overlays' for cmd in self.commands))
        member['revision'] = restored['panels'][0]['revision']
        self.assertEqual(self.post('reopen', **member)['requested'], CHAT)
        self.assertEqual(self.commands[-1], [panels.VRCMD, '--showdashboard', CHAT])
        self.post('deleteGroup', name='Couch')
        self.post('reopen', status=409, **member)
        self.assertEqual(self.post()['groups'], {})

    def test_device_guard_and_group_validation(self):
        self.post('saveGroup', device=None, status=400, name='Bed', keys=[CHAT])
        self.post('saveGroup', device='b', status=409, name='Bed', keys=[CHAT])
        for bad in ([], [CHAT, CHAT], [VIEWER], ['system.private'], [DESKTOP + '.thumb'], [1], ['../command']):
            self.post('saveGroup', name='Bad', keys=bad, status=409)
        self.post('saveGroup', name='Bed', keys=[CHAT])
        self.post('saveGroup', name='Bed', keys=[DESKTOP], status=409)
        self.post('reopen', name='Bed', key=DESKTOP, revision='a'*64, status=409)
        self.post('reopen', name='Bed', key=CHAT, revision=';echo', status=409)
        self.assertEqual(self.commands, [])
        self.device['id'] = 'b'
        self.assertEqual(self.post(device='b')['groups'], {})
        self.device['transient'] = True
        self.assertNotIn('groups', self.post(device='b'))
        self.post('saveGroup', device='b', name='Bed', keys=[CHAT], status=409)

    def test_bad_storage_leaves_regular_switcher_working(self):
        groups.groups_for('a', 'saveGroup', 'Couch', [DESKTOP])
        with patch.object(groups.os, 'replace', side_effect=OSError('full')):
            self.post('deleteGroup', name='Couch', status=409)
        self.assertEqual(groups.groups_for('a'), {'Couch': [DESKTOP]})
        saved = self.root / 'panel-groups' / 'a.json'
        saved.write_text('broken')
        state = self.post()
        self.assertIn('groupError', state)
        self.assertEqual(state['panels'][0]['key'], DESKTOP)
        self.post('saveGroup', name='Bed', keys=[CHAT], status=409)
        self.assertEqual(saved.read_text(), 'broken')
