"""Desktop recovery actions against synthetic sessions. No SteamOS session is launched."""
import sandbox  # noqa: F401
import contextlib
import io
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_backup_remote as remote
import server


TOKEN = 'a' * 32
ACTIVE = ('LoadState=loaded\nActiveState=active\nTransient=yes\nInvocationID=' + TOKEN +
          '\nActiveEnterTimestampMonotonic=1000000\nDescription=Frame Control desktop preview\nRuntimeMaxUSec=3min\n')
IDLE = 'LoadState=not-found\n'


class Preview(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.config = Path(self.folder.name) / 'sddm.conf'
        self.config.write_text('[Autologin]\nSession=plasma.desktop\n')
        self.targets = ('active', 'inactive')
        self.running = set()
        self.env = dict(XDG_RUNTIME_DIR=self.folder.name, DBUS_SESSION_BUS_ADDRESS='bus')
        if os.name == 'nt':
            lock = patch.object(remote, '_preview_lock', contextlib.nullcontext)
            lock.start()
            self.addCleanup(lock.stop)
        for p in (patch.object(remote, 'SDDM_CONFS', (str(self.config),)),
                  patch.object(remote, '_session_target', side_effect=lambda u: self.targets[remote.SESSION_TARGETS.index(u)]),
                  patch.object(remote, '_running', side_effect=lambda name, **kw: name in self.running)):
            p.start()
            self.addCleanup(p.stop)

    def test_startup_uses_only_unambiguous_autologin_settings(self):
        for value in ('[General]\nSession=gamescope.desktop\n',
                      '[Autologin]\nSession=plasma.desktop\nSession=gamescope.desktop\n'):
            self.config.write_text(value)
            self.assertIsNone(remote.session()['configured'])
        with patch.object(remote, 'SDDM_CONFS', (self.folder.name, str(self.config))):
            self.config.write_text('[Autologin]\nSession=gamescope-wayland.desktop\n')
            self.assertIsNone(remote.session()['configured'])

    def test_bounded_preview_recheck_and_manual_revert(self):
        with patch.object(remote, '_preview_command', side_effect=[IDLE, '', ACTIVE, ACTIVE, ACTIVE, ACTIVE, '', IDLE]) as run, \
                patch.object(remote, '_user_env', return_value=self.env), \
                patch.object(remote.os, 'access', return_value=True), patch.object(remote.shutil, 'which', return_value='ok'), \
                patch.object(remote.time, 'monotonic', return_value=11):
            state = remote.desktop_preview()
            self.assertEqual(state['preview'], {'id': TOKEN, 'seconds': 170})
            self.assertFalse(state['can_preview'])
            launch = run.call_args_list[1].args[0]
            self.assertEqual(launch[-1], '/usr/bin/steamos-nested-desktop')
            for arg in ('--property=RuntimeMaxSec=180s', '--property=KillMode=control-group',
                        '--property=TimeoutStopSec=15s', '--collect', '--property=PartOf=gamescope-session.target'):
                self.assertIn(arg, launch)
            self.assertEqual(remote.session()['preview'], state['preview'])
            with self.assertRaisesRegex(ValueError, 'changed or ended'):
                remote.desktop_revert('b' * 32)
            after = remote.desktop_revert(TOKEN)
            self.assertTrue(after['can_preview'])
            self.assertEqual(after['mode'], 'game')
            self.assertEqual(after['configured'], 'plasma.desktop')
            self.assertEqual(self.config.read_text(), '[Autologin]\nSession=plasma.desktop\n')
            self.assertEqual(run.call_args_list[-2].args[0], ['systemctl', '--user', 'stop', remote.PREVIEW_UNIT])

    def test_refuse_unsafe_or_unsupported_launch(self):
        with patch.object(remote, '_preview_command', return_value=IDLE) as run, \
                patch.object(remote.os, 'access', return_value=True) as access, \
                patch.object(remote.shutil, 'which', return_value='ok'), \
                patch.object(remote, '_user_env', return_value=self.env):
            for self.targets in (('inactive', 'active'), ('active', 'unknown'), ('active', 'active'),
                                 ('not-found', 'not-found')):
                self.running = {'gamescope'}
                with self.assertRaises(ValueError):
                    remote.desktop_preview()
            self.targets = ('active', 'inactive')
            access.return_value = False
            with self.assertRaises(ValueError):
                remote.desktop_preview()
            run.assert_not_called()
            access.return_value = True
            for name in ('plasmashell', 'steamos-nested-desktop', 'holo-nested-desktop'):
                self.running = {name}
                with self.assertRaises(ValueError):
                    remote.desktop_preview()
            self.running.clear()
            for run.return_value in (None, 'garbage', ACTIVE, ACTIVE.replace('Transient=yes', 'Transient=no')):
                with self.assertRaises(ValueError):
                    remote.desktop_preview()
            self.assertTrue(all(c.args[0][2] == 'show' for c in run.call_args_list))

    def test_revert_refuses_an_unrelated_service_even_with_the_same_name(self):
        for data in (IDLE, ACTIVE.replace('Frame Control', 'Other'), ACTIVE.replace('3min', 'infinity')):
            with patch.object(remote, '_user_env', return_value=self.env), \
                    patch.object(remote, '_preview_command', return_value=data) as run:
                with self.assertRaises(ValueError):
                    remote.desktop_revert(TOKEN)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][2], 'show')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Frame user runtime lock')
    def test_expiry_between_check_and_stop_cannot_kill_a_replacement(self):
        # A second SSH helper sees an idle unit after A expires, before A's stop reaches systemd.
        replacement = ACTIVE.replace(TOKEN, 'b' * 32)
        current = ACTIVE

        def manager(args, timeout=5):
            nonlocal current
            if args[0] == 'systemd-run':
                current = replacement
            elif args[2] == 'show':
                return current
            elif args[2] == 'stop':
                current = IDLE
                with self.assertRaisesRegex(ValueError, 'in progress'):
                    remote.desktop_preview()
            return ''

        with patch.object(remote, '_preview_command', side_effect=manager), \
                patch.object(remote, '_user_env', return_value=self.env), \
                patch.object(remote.os, 'access', return_value=True), patch.object(remote.shutil, 'which', return_value='ok'):
            self.assertFalse(remote.desktop_revert(TOKEN)['preview'])
            second = remote.desktop_preview()['preview']
            self.assertEqual(second['id'], 'b' * 32)
            with self.assertRaisesRegex(ValueError, 'changed or ended'):
                remote.desktop_revert(TOKEN)
            self.assertEqual(remote._preview()['id'], second['id'])

    def test_failed_launch_or_readback_never_retries_without_the_timer(self):
        with patch.object(remote, 'session', return_value={'can_preview': True}), \
                patch.object(remote, '_user_env', return_value=self.env):
            for replies in ([None], ['', IDLE]):
                with patch.object(remote, '_preview_command', side_effect=replies) as run:
                    with self.assertRaises(ValueError):
                        remote.desktop_preview()
                    self.assertEqual(run.call_count, len(replies))
        with patch.object(remote, '_user_env', return_value=self.env), \
                patch.object(remote, '_preview_command', side_effect=[ACTIVE, None]):
            with self.assertRaisesRegex(ValueError, 'automatic close'):
                remote.desktop_revert(TOKEN)

    def test_endpoint_pins_route_requires_confirmation_and_sends_real_helper(self):
        with patch.object(server, 'LINK') as link, patch.object(server, 'agent_target', return_value={'id': 'a'}), \
                patch.object(server, 'ssh') as ssh:
            link.status_route.return_value = None
            for action in ('desktop-preview', 'desktop-revert'):
                body = dict(action=action, preview=TOKEN, attempt='old')
                for confirm in (None, 1, True):
                    with self.assertRaises(server.Failure) as failure:
                        server.backup_action(dict(body, confirm=confirm))
                    self.assertEqual(failure.exception.status, 409 if confirm is True else 400)
            link.status_route.return_value = ('frame-a', ('-o', 'HostName=original'))
            for token in ('', [], TOKEN + '; exit'):
                with self.assertRaises(server.Failure):
                    server.backup_action(dict(body, confirm=True, preview=token))
            ssh.assert_not_called()

            def run(command, stdin, route, timeout):
                self.assertEqual(route[-1], 'frame-a')
                self.assertIn('HostName=original', route)
                self.assertEqual(stdin, Path(remote.__file__).read_text(encoding='utf-8'))
                argv = shlex.split(command)
                self.assertEqual(argv[:2], ['python3', '-'])
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(remote.main(argv[2:]), 0)
                    return out.getvalue()

            ssh.side_effect = run
            with patch.object(remote, 'session', side_effect=lambda: dict(mode='game', can_preview=True)), \
                    patch.object(remote, '_user_env', return_value=self.env), \
                    patch.object(remote, '_preview_command', side_effect=['', ACTIVE, ACTIVE, '']):
                start = server.backup_action(dict(action='desktop-preview', attempt='new', confirm=True))
                self.assertEqual(start['preview']['id'], TOKEN)
                end = server.backup_action(dict(action='desktop-revert', attempt='new', confirm=True, preview=TOKEN))
                self.assertEqual(end, {'mode': 'game', 'can_preview': True})
            link.status_route.assert_called_with('a', 'new')

    @unittest.skipUnless(sys.platform.startswith('linux') and os.environ.get('FRAME_TEST_USER_SYSTEMD') == '1',
                         'Opt in on Linux with a user systemd manager')
    def test_user_manager_closes_a_standin_without_a_client(self):
        unit = 'fc-test-' + uuid.uuid4().hex + '.service'
        lock = Path(remote._user_env()['XDG_RUNTIME_DIR']) / (unit + '.lock')
        self.addCleanup(lock.unlink, missing_ok=True)
        dummy = Path(self.folder.name) / 'dummy'
        dummy.write_text('#!/bin/sh\nexec sleep 60\n')
        dummy.chmod(0o700)
        with patch.object(remote, 'PREVIEW_UNIT', unit), patch.object(remote, 'PREVIEW_SECONDS', 3), \
                patch.object(remote, 'NESTED_DESKTOP', str(dummy)):
            try:
                self.assertTrue(remote.desktop_preview()['preview']['id'])
                time.sleep(4)
                self.assertEqual(remote._preview(), {})
                self.assertTrue(remote.session()['can_preview'])
            finally:
                if remote._preview():
                    subprocess.run(['systemctl', '--user', 'stop', unit])
