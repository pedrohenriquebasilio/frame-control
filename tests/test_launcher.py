"""Personal launcher visibility on a disposable Linux home."""
import sandbox  # noqa: F401
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

UI = Path(__file__).resolve().parents[1] / 'ui'
sys.path.insert(0, str(UI))
import server  # noqa: E402
if sys.platform.startswith('linux'):
    import frame_launcher as launcher

ENTRY = (b'# personal\r\n[Desktop Entry]\r\nType=Application\r\nName=Puzzle\r\n'
         b'Name[fr]=Jeu\r\nExec=do-not-run --private %U\r\nCategories=Game;\r\n'
         b'[Desktop Action Help]\r\nName=Help\r\nExec=help')


@unittest.skipUnless(sys.platform.startswith('linux'), 'Frame filesystem semantics')
class LauncherTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        self.apps = Path(home.name) / '.local/share/applications'
        self.apps.mkdir(parents=True)
        for directory in (self.apps, self.apps.parent, self.apps.parent.parent):
            directory.chmod(0o755)
        self.app = self.apps / 'My Puzzle.desktop'
        self.app.write_bytes(ENTRY)
        self.app.chmod(0o755)
        self.other = self.apps / 'Other.desktop'
        self.other.write_bytes(ENTRY)
        self.other.chmod(0o644)
        self.both = ({self.app.name}, {self.app.name})
        self.hidden = (set(), {self.app.name})
        mock = patch.object(launcher, 'menus', side_effect=lambda _: self.hidden
                            if b'NotShowIn=gamescope;' in self.app.read_bytes() else self.both)
        self.menus = mock.start()
        self.addCleanup(mock.stop)

    def row(self):
        rows = launcher.run('list')['rows']
        self.assertNotIn('do-not-run', json.dumps(rows))
        return next(row for row in rows if row['file'] == self.app.name)

    def change(self, action):
        row = self.row()
        self.assertEqual(row['action'], action)
        return launcher.run(action, row['file'], row['revision'])

    def test_round_trip_snapshot_and_mode(self):
        self.change('hide')
        self.assertEqual(self.row()['vr'], False)
        self.assertTrue(self.row()['kde'])
        saved, = (self.apps.parent / launcher.SNAPSHOTS).iterdir()
        self.assertEqual(saved.read_bytes(), ENTRY)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.change('undo')
        self.assertEqual(self.app.read_bytes(), ENTRY)
        self.assertEqual(self.app.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.other.read_bytes(), ENTRY)

    def test_update_stale_undo_then_review_and_keep_new_fields(self):
        self.change('hide')
        revision = self.row()['revision']
        self.app.write_bytes(self.app.read_bytes().replace(b'Puzzle', b'Puzzle 2'))
        with self.assertRaisesRegex(launcher.Refused, 'changed'):
            launcher.run('undo', self.app.name, revision)
        self.assertTrue(self.row()['updated'])
        self.change('undo')
        self.assertEqual(self.app.read_bytes(), ENTRY.replace(b'Puzzle', b'Puzzle 2'))

    def test_save_between_revision_check_and_undo_is_restored(self):
        self.change('hide')
        revision = self.row()['revision']
        updated = self.app.read_bytes().replace(b'Name=Puzzle', b'Name=Puzzle 2')
        read = launcher.read
        saved = False

        def save_after_check(fd, name):
            nonlocal saved
            result = read(fd, name)
            if not saved and name == self.app.name and any(self.apps.glob('.fc-*')):
                saved = True
                subprocess.run(['sed', '-i', 's/Name=Puzzle/Name=Puzzle 2/', self.app], check=True)
            return result

        with patch.object(launcher, 'read', side_effect=save_after_check):
            with self.assertRaisesRegex(launcher.Refused, 'changed'):
                launcher.run('undo', self.app.name, revision)
        self.assertTrue(saved)
        self.assertEqual(self.app.read_bytes(), updated)
        self.assertFalse(list(self.apps.glob('.fc-*')))
        self.change('undo')
        self.assertEqual(self.app.read_bytes(), ENTRY.replace(b'Name=Puzzle', b'Name=Puzzle 2'))

    def test_in_place_save_at_hide_boundary_and_second_save_both_survive(self):
        exchange = launcher.exchange
        updates = iter([b'first edit', b'second edit'])

        def competing_saves(fd, left, right):
            self.app.write_bytes(next(updates))
            exchange(fd, left, right)

        with patch.object(launcher, 'exchange', side_effect=competing_saves):
            with self.assertRaises(launcher.Conflict) as error:
                self.change('hide')
        recovery, = self.apps.glob('.fc-*')
        self.assertIn(recovery.name, str(error.exception))
        self.assertEqual({self.app.read_bytes(), recovery.read_bytes()}, {b'first edit', b'second edit'})

    def test_no_unsafe_fallback_if_exchange_unavailable(self):
        with patch.object(launcher.ctypes, 'CDLL', return_value=object()):
            with self.assertRaisesRegex(launcher.Refused, 'exchange'):
                self.change('hide')
        self.assertEqual(self.app.read_bytes(), ENTRY)
        self.assertFalse(list(self.apps.glob('.fc-*')))

    def test_undo_reachable_after_new_install_pushes_entry_past_page_end(self):
        for n in range(511):
            path = self.apps / f'A{n}.desktop'
            path.write_bytes(ENTRY)
            path.chmod(0o644)
        self.change('hide')
        self.assertEqual(self.row()['action'], 'undo')
        (self.apps / 'Another.desktop').write_bytes(b'unsupported')
        first = launcher.run('list')
        self.assertEqual(first['next'], 'Another.desktop')
        self.assertFalse(any(r['file'] == self.app.name for r in first['rows']))
        second = launcher.run('list', first['next'])
        self.assertIsNone(second['next'])
        row = next(r for r in second['rows'] if r['file'] == self.app.name)
        self.assertEqual(row['action'], 'undo')
        launcher.run('undo', row['file'], row['revision'])
        self.assertEqual(self.app.read_bytes(), ENTRY)

    def test_conflicting_policy_or_snapshot_never_replaced(self):
        self.change('hide')
        saved, = (self.apps.parent / launcher.SNAPSHOTS).iterdir()
        saved.write_bytes(b'not a snapshot')
        self.assertNotIn('action', self.row())
        with self.assertRaisesRegex(launcher.Refused, 'conflict'):
            launcher.run('undo', self.app.name, self.row()['revision'])
        for rule in [b'NotShowIn=KDE;', b'OnlyShowIn=KDE;', b'Hidden=true', b'NoDisplay=true',
                     b'NotShowIn=gamescope;', b'NotShowIn=KDE;\nNotShowIn=gamescope;']:
            data = ENTRY.replace(b'Type=', rule + b'\nType=')
            self.app.write_bytes(data)
            self.assertFalse(any(r.get('action') for r in launcher.run('list')['rows']))
            self.assertEqual(self.app.read_bytes(), data)

    def test_unsafe_targets(self):
        self.menus.side_effect = lambda _: self.both
        rev = self.row()['revision']
        self.app.unlink()
        for make in (lambda: self.app.symlink_to(self.other), lambda: os.link(self.other, self.app),
                     lambda: os.mkfifo(self.app), lambda: self.app.write_bytes(b'x' * 65537)):
            make()
            with self.assertRaises((launcher.Refused, OSError)):
                launcher.run('hide', self.app.name, rev)
            self.app.unlink()
        self.assertEqual(self.other.read_bytes(), ENTRY)

    def test_readback_rolls_back_missing_kde_stale_steam_or_offline(self):
        for check in [(set(), set()), self.both, (None, None)]:
            self.menus.side_effect = [self.both, self.both, check]
            with self.assertRaisesRegex(launcher.Refused, 'restored'):
                self.change('hide')
            self.assertEqual(self.app.read_bytes(), ENTRY)

    def test_concurrent_update_during_failed_verification_wins(self):
        def change(_):
            self.app.write_bytes(b'new version')
            return None, None
        revision = self.row()['revision']
        # Apply the update during readback, after the atomic write.
        self.menus.side_effect = lambda apps: self.both if self.app.read_bytes() == ENTRY else change(apps)
        with self.assertRaisesRegex(launcher.Refused, 'changed'):
            launcher.run('hide', self.app.name, revision)
        self.assertEqual(self.app.read_bytes(), b'new version')

    def test_undo_still_works_offline(self):
        self.change('hide')
        self.menus.side_effect = lambda _: (None, None)
        self.assertIn('Could not confirm', self.change('undo')['message'])
        self.assertEqual(self.app.read_bytes(), ENTRY)

    def test_api_pipes_bundled_helper_and_parses_independent_menus(self):
        with patch.object(server, 'ssh') as ssh:
            ssh.return_value = '{"rows":[]}'
            handler = server.POST['/api/launcher']
            for bad in ('../Bad.desktop', 'bad.desktop\n', '/tmp/app.desktop', None, 'test;id.desktop'):
                with self.assertRaises(server.Failure):
                    handler(dict(action='hide', file=bad, revision='a'*64))
                with self.assertRaises(server.Failure):
                    handler(dict(action='list', after=bad))
            ssh.assert_not_called()
            handler({'action': 'list', 'after': 'My Puzzle.desktop'})
            self.assertEqual(ssh.call_args.args[0], "python3 - list 'My Puzzle.desktop'")
            handler({'action': 'list'})
            source = ssh.call_args.kwargs['stdin']
        # Exercise the real packaged transport, mocking only the headset interfaces.
        fixture = '''
from unittest.mock import patch
from types import SimpleNamespace
with patch('__main__.Page') as page, patch('subprocess.run') as kde:
    page.return_value.__enter__.return_value.eval.return_value = [str(Path.home() / '.local/share/applications/My Puzzle.desktop')]
    kde.return_value = SimpleNamespace(stdout=b"Games/\\tOther.desktop\\t\\n")
    print(json.dumps(run("list")))
'''
        result = subprocess.run([sys.executable, '-I', '-'], text=True, capture_output=True, check=True,
                                input=source.rsplit("if __name__ == '__main__':", 1)[0] + fixture)
        rows = json.loads(result.stdout)['rows']
        self.assertEqual([(r['vr'], r['kde']) for r in rows], [(True, False), (False, True)])
        self.assertFalse(any(r.get('action') for r in rows))


class LauncherRoute(unittest.TestCase):
    def test_http_guards_conflict_and_asset(self):
        with server.LoopbackServer(('127.0.0.1', 0), server.Handler) as httpd, \
                patch.object(server, 'LINK') as link, patch.object(server, 'ssh') as ssh:
            link.active_device.return_value = {'id': 'frame-a'}
            ssh.return_value = '{"conflict":"Shortcut changed"}'
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            def request(headers, asset=False):
                conn = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=5)
                try:
                    if asset:
                        conn.request('GET', '/launcher.js')
                    else:
                        body = dict(action='hide', file='My Puzzle.desktop', revision='a' * 64)
                        conn.request('POST', '/api/launcher', json.dumps(body), headers)
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            try:
                self.assertEqual(request({}, True), (200, (UI / 'launcher.js').read_bytes()))
                self.assertEqual(request({})[0], 403)
                auth = {'X-Frame-UI': server.UI_KEY}
                self.assertEqual(request(auth)[0], 409)
                self.assertEqual(request({**auth, 'X-Frame-Device': 'frame-b'})[0], 409)
                ssh.assert_not_called()
                status, data = request({**auth, 'X-Frame-Device': 'frame-a'})
                self.assertEqual(status, 409)
                self.assertEqual(json.loads(data)['error'], 'Shortcut changed')
                self.assertEqual(ssh.call_args.args[0], "python3 - hide 'My Puzzle.desktop' " + 'a' * 64)
            finally:
                httpd.shutdown()
