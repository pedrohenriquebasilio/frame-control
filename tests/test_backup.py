"""Backup and recovery kit (ui/frame_backup.py, ui/frame_backup_remote.py) against a folder laid
out like the Frame's home. The headset-side script runs for real, locally; only SSH is faked."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import runpy
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_android as android  # noqa: E402
import frame_backup as backup  # noqa: E402
import frame_backup_remote as remote  # noqa: E402
import server  # noqa: E402

STEAM = '.local/share/Steam'
USER = STEAM + '/steamapps/compatdata/%s/pfx/drive_c/users/steamuser'
SECRETS = ['.steam/steam.token', STEAM + '/config/config.vdf', STEAM + '/config/loginusers.vdf',
           STEAM + '/ssfn123456', '.ssh/id_ed25519', '.ssh/authorized_keys',
           USER % 1234 + '/AppData/Roaming/Launcher/session.token',
           USER % 1234 + '/AppData/Roaming/Launcher/.ssh/id_rsa',
           '.config/cliproxyapi/secrets.env', '.local/share/keyrings/login.keyring']


def write(home, rel, data=b'x'):
    path = Path(home) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


def manifest(home, appid, name):
    write(home, '%s/steamapps/appmanifest_%s.acf' % (STEAM, appid),
          '"AppState"\n{\n\t"appid"\t\t"%s"\n\t"name"\t\t"%s"\n}\n' % (appid, name))


def frame_home(home):
    """A Frame before a reset: one Proton game, a Linux game, settings and secrets."""
    manifest(home, 1234, 'Test Game')
    write(home, USER % 1234 + '/AppData/Roaming/Studio/Game/save1.dat', b'save one')
    write(home, USER % 1234 + '/Documents/My Games/Game/profile.sav', b'profile')
    write(home, USER % 1234 + '/AppData/Local/Temp/junk.tmp', b'junk')
    write(home, USER % 1234 + '/AppData/Local/Microsoft/Windows/x.db', b'wine')
    write(home, USER % 999 + '/AppData/Local/Temp/only-cache', b'c')        # no saves: no part
    write(home, STEAM + '/steamapps/compatdata/2800000001/internal/org.example/x', b'android')
    write(home, STEAM + '/userdata/555/config/localconfig.vdf', b'local')
    write(home, STEAM + '/userdata/555/config/shortcuts.vdf', b'shortcuts')
    write(home, STEAM + '/userdata/555/241100/remote/controller_config/1234/layout.vdf', b'layout')
    write(home, STEAM + '/userdata/555/1234/remote/cloud.sav', b'cloud')    # Steam Cloud's own
    write(home, STEAM + '/userdata/555/760/remote/1234/screenshots/a.jpg', b'shot')
    write(home, '.config/kdeglobals', b'[General]')
    write(home, '.config/openvr/config/steamvr.vrsettings', b'{}')
    write(home, '.config/unity3d/Company/LinuxGame/prefs', b'prefs')
    write(home, '.bashrc', b'# mine')
    for rel in SECRETS:
        write(home, rel, b'SECRET')


class Remote(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        patcher = patch.object(remote, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def files(self, part):
        return [rel for rel, _ in remote.part_files(part)[0]]

    def test_plan_picks_saves_and_settings_and_never_secrets(self):
        frame_home(self.home)
        plan = remote.plan()
        ids = [p['id'] for p in plan['parts']]
        self.assertEqual(ids, ['saves:1234', 'saves:linux', 'settings:steam', 'settings:system'])
        self.assertEqual(plan['parts'][0]['label'], 'Test Game saves')
        saves = self.files('saves:1234')
        self.assertEqual(sorted(saves), [USER % 1234 + '/AppData/Roaming/Studio/Game/save1.dat',
                                         USER % 1234 + '/Documents/My Games/Game/profile.sav'])
        steam = self.files('settings:steam')
        self.assertIn(STEAM + '/userdata/555/241100/remote/controller_config/1234/layout.vdf', steam)
        self.assertIn(STEAM + '/userdata/555/config/localconfig.vdf', steam)
        self.assertFalse([f for f in steam if '/1234/remote/' in f or '/760/' in f])
        everything = sum((self.files(i) for i in ids), [])
        for rel in SECRETS + ['.bashrc']:
            self.assertNotIn(rel, everything)
        self.assertFalse([f for f in everything if remote.is_secret(f)])
        self.assertTrue(any('steam.token' in x for x in plan['excluded']))
        # The controller layout goes back; localconfig.vdf and shortcuts.vdf are for reference.
        steam_part = plan['parts'][2]
        self.assertEqual((steam_part['files'], steam_part['restorable']), (3, 1))

    def test_secret_names(self):
        for rel in SECRETS + ['a/b/ID_RSA.pub', 'x/kwalletd/k', 'x/cert.PEM']:
            self.assertTrue(remote.is_secret(rel), rel)
        for rel in ['saves/game.sav', 'Documents/tokens-collected.txt', 'config/localconfig.vdf']:
            self.assertFalse(remote.is_secret(rel), rel)

    @unittest.skipIf(os.name == 'nt', 'symlinks need privileges on Windows')
    def test_links_are_never_followed(self):
        frame_home(self.home)
        outside = write(self.home, 'elsewhere/private.txt', b'p')
        base = self.home / (USER % 1234) / 'Documents'
        os.symlink(str(outside.parent), str(base / 'linked-dir'))
        os.symlink(str(outside), str(base / 'linked-file'))
        self.assertFalse([f for f in self.files('saves:1234') if 'linked' in f])

    def packed(self, part):
        out = io.BytesIO()
        remote.pack(part, out)
        out.seek(0)
        with tarfile.open(fileobj=out, mode='r:gz') as archive:
            return {m.name: archive.extractfile(m).read() for m in archive}

    @unittest.skipIf(os.name == 'nt', 'symlinks need privileges on Windows')
    def test_backup_rejects_every_ancestor_of_a_save_root(self):
        save = USER % 1234 + '/AppData/Roaming/Game/fixture.dat'
        # Each component below HOME, including the selected root itself.
        components = (USER % 1234 + '/AppData/Roaming').split('/')
        for end in range(1, len(components) + 1):
            ancestor = '/'.join(components[:end])
            with self.subTest(ancestor=ancestor), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / 'home'
                manifest(home, 1234, 'Synthetic game')
                path = write(home, save, b'synthetic fixture')
                linked = home / ancestor
                outside = Path(tmp) / 'outside/.ssh'
                outside.parent.mkdir()
                linked.rename(outside)
                linked.symlink_to(outside, target_is_directory=True)
                # Only synthetic bytes: the lexical archive path hides .ssh.
                self.assertEqual(path.read_bytes(), b'synthetic fixture')
                with patch.object(remote, 'HOME', home):
                    self.assertEqual(self.files('saves:1234'), [])
                    self.assertNotIn('saves:1234', [p['id'] for p in remote.plan()['parts']])
                    self.assertEqual(self.packed('saves:1234'), {})

    @unittest.skipIf(os.name == 'nt', 'symlinks need privileges on Windows')
    def test_pack_rechecks_links_changed_after_discovery(self):
        save = USER % 1234 + '/Documents/Game/fixture.dat'
        for ancestor in (remote.COMPAT + '/1234', USER % 1234 + '/Documents', save):
            with self.subTest(ancestor=ancestor), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / 'home'
                write(home, save, b'original save')
                linked = home / ancestor
                outside = Path(tmp) / 'outside/.ssh'
                outside.parent.mkdir()
                part_files = remote.part_files

                def discover_then_link(part):
                    result = part_files(part)
                    self.assertEqual(result[0], [(save, len(b'original save'))])
                    linked.rename(outside)
                    linked.symlink_to(outside, target_is_directory=outside.is_dir())
                    (home / save).write_bytes(b'synthetic redirected bytes')
                    return result

                with patch.object(remote, 'HOME', home), \
                        patch.object(remote, 'part_files', side_effect=discover_then_link):
                    self.assertEqual(self.packed('saves:1234'), {})

    def test_legitimate_steam_layout_and_reference_files_still_pack(self):
        frame_home(self.home)
        manifest(self.home, 2800000002, 'Synthetic non-Steam game')
        save = USER % 2800000002 + '/Saved Games/fixture.dat'
        write(self.home, save, b'non-Steam save')
        controller = STEAM + '/steamapps/common/Steam Controller Configs/555/config/layout.vdf'
        write(self.home, controller, b'controller layout')
        for part in ('saves:1234', 'saves:2800000002', 'saves:linux',
                     'settings:steam', 'settings:system'):
            with self.subTest(part=part):
                expected = {rel: (self.home / rel).read_bytes() for rel in self.files(part)}
                self.assertTrue(expected)
                self.assertEqual(self.packed(part), expected)
        self.assertEqual(self.packed('saves:2800000002'), {save: b'non-Steam save'})
        self.assertIn(controller, self.packed('settings:steam'))

    @unittest.skipIf(os.name == 'nt', 'symlinks need privileges on Windows')
    def test_settings_discovery_and_manifest_reads_reject_links(self):
        frame_home(self.home)
        for ancestor, part in (('.config', 'settings:system'),
                               (STEAM + '/userdata', 'settings:steam')):
            with self.subTest(ancestor=ancestor):
                linked = self.home / ancestor
                moved = linked.with_name(linked.name + '-original')
                linked.rename(moved)
                linked.symlink_to(moved, target_is_directory=True)
                self.assertEqual(self.files(part), [])
                self.assertEqual(self.packed(part), {})
                if part == 'settings:steam':
                    self.assertEqual(remote.accounts(), [])
        appmanifest = self.home / STEAM / 'steamapps/appmanifest_1234.acf'
        moved = appmanifest.with_suffix('.original')
        appmanifest.rename(moved)
        appmanifest.symlink_to(moved)
        with patch.object(Path, 'read_text', side_effect=AssertionError('must not read a link')):
            self.assertIsNone(remote.game_name('1234'))

    @unittest.skipIf(os.name == 'nt', 'symlinks need privileges on Windows')
    def test_home_alias_and_unused_steam_alias_preserve_normal_backups(self):
        frame_home(self.home)
        alias = self.home / 'home-alias'
        alias.symlink_to(self.home, target_is_directory=True)
        (self.home / '.steam/steam').symlink_to(self.home / STEAM, target_is_directory=True)
        expected = self.packed('saves:1234')
        with patch.object(remote, 'HOME', alias):
            self.assertEqual(self.packed('saves:1234'), expected)
            self.assertEqual(remote.game_name('1234'), 'Test Game')

    def test_big_files_are_listed_as_skipped(self):
        frame_home(self.home)
        with patch.object(remote, 'MAX_FILE', 3):
            files, skipped = remote.part_files('saves:1234')
        self.assertEqual(files, [])
        self.assertEqual({s['reason'] for s in skipped}, {'over 2 GiB'})

    def test_discovery_reports_failed_stat_but_not_absent_optional_roots(self):
        save = '.config/unity3d/Game/progress'
        blocked = write(self.home, save, b'progress')
        write(self.home, '.config/unity3d/Game/other', b'other')
        self.assertFalse(remote.plan().get('unknown'))
        lstat = Path.lstat

        def fail_one(path):
            if path == blocked:
                raise PermissionError('fixture denied')
            return lstat(path)

        with patch.object(Path, 'lstat', fail_one):
            plan = remote.plan()
        self.assertEqual([item['path'] for item in plan.get('unknown', [])], [save])
        self.assertEqual(plan['parts'][0]['files'], 1)

    def test_pack_holds_exactly_the_planned_files(self):
        frame_home(self.home)
        out = io.BytesIO()
        remote.pack('saves:1234', out)
        out.seek(0)
        with tarfile.open(fileobj=out, mode='r:gz') as archive:
            names = sorted(m.name for m in archive)
        self.assertEqual(names, sorted(self.files('saves:1234')))
        with self.assertRaises(ValueError):
            remote.pack('saves:../../etc', io.BytesIO())

    def archive(self, members):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as tar:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        out.seek(0)
        return out

    def test_check_after_a_reset(self):
        save = USER % 1234 + '/AppData/Roaming/Studio/Game/save1.dat'
        ask = {'parts': [{'id': 'saves:1234', 'files': [save]},
                         {'id': 'settings:steam', 'files': [STEAM + '/userdata/555/241100/remote/controller_config/1/a.vdf']},
                         {'id': 'settings:system', 'files': ['.config/openvr/config/steamvr.vrsettings']},
                         {'id': 'saves:../x', 'files': []}]}
        states = lambda: [p['status'] for p in remote.check(ask)['parts']]  # noqa: E731
        self.assertEqual(states(), ['not_installed', 'no_account', 'reference', 'unknown'])
        manifest(self.home, 1234, 'Test Game')
        (self.home / STEAM / 'userdata/555').mkdir(parents=True)
        self.assertEqual(states()[:2], ['no_prefix', 'ok'])
        (self.home / (USER % 1234)).mkdir(parents=True)
        result = remote.check(ask)['parts'][0]
        self.assertEqual((result['status'], result['new'], result['replace']), ('ok', 1, 0))
        write(self.home, save, b'newer')
        self.assertEqual(remote.check(ask)['parts'][0]['replace'], 1)

    def test_restore_replaces_only_its_files_and_keeps_the_old_ones(self):
        manifest(self.home, 1234, 'Test Game')
        save = USER % 1234 + '/AppData/Roaming/Studio/Game/save1.dat'
        write(self.home, save, b'played since')
        other = write(self.home, USER % 1234 + '/AppData/Roaming/Studio/Game/other.dat', b'untouched')
        bashrc = write(self.home, '.bashrc', b'# mine')
        source = self.archive([(save, b'from backup'), (USER % 1234 + '/Documents/new.sav', b'new'),
                               ('.bashrc', b'# replaced?')])
        result = remote.restore('saves:1234', '20261023-120000', source)
        self.assertEqual((result['written'], result['replaced']), (2, 1))
        self.assertEqual(result['held'], {'reference': 1})
        self.assertEqual((self.home / save).read_bytes(), b'from backup')
        self.assertEqual(other.read_bytes(), b'untouched')
        self.assertEqual(bashrc.read_bytes(), b'# mine')
        kept = self.home / remote.PREVIOUS / '20261023-120000' / save
        self.assertEqual(kept.read_bytes(), b'played since')
        self.assertFalse([p for p in (self.home / save).parent.iterdir() if p.name.endswith('.part')])

    def test_review_rechecks_stream_and_targets_before_and_during_writes(self):
        first, second = ('.config/unity3d/game/' + key for key in ('first', 'second'))
        members = [(first, b'save 1'), (second, b'save 2')]
        data = self.archive(members).getvalue()
        part = 'saves:linux'
        review = remote.check({'parts': [{'id': part, 'files': [first, second]}]})['parts'][0]

        def restore(payload):
            return remote.restore(part, '20261023-120000', io.BytesIO(payload), review['snapshot'],
                                  hashlib.sha256(data).hexdigest())

        with self.assertRaisesRegex(ValueError, 'backup changed'):
            restore(self.archive([(first, b'unapproved')]).getvalue())
        other = write(self.home, second, b'appeared')
        with self.assertRaisesRegex(ValueError, 'Files.*changed'):
            restore(data)
        self.assertFalse((self.home / first).exists())
        self.assertEqual(other.read_bytes(), b'appeared')
        other.unlink()

        copy = remote.shutil.copyfileobj

        def changed(src, dst, size):
            copy(src, dst, size)
            if (self.home / first).exists():
                other.write_bytes(b'newer')

        with patch.object(remote.shutil, 'copyfileobj', side_effect=changed):
            result = restore(data)
        self.assertEqual((result['written'], result['replaced'], result['held']), (1, 0, {'changed': 1}))
        self.assertEqual(((self.home / first).read_bytes(), other.read_bytes()), (b'save 1', b'newer'))
        self.assertFalse((self.home / remote.PREVIOUS).exists())

    def test_unsafe_archives_write_nothing(self):
        manifest(self.home, 1234, 'Test Game')
        (self.home / (USER % 1234)).mkdir(parents=True)
        good = (USER % 1234 + '/Documents/a.sav', b'a')
        for bad in ('../escape', '/etc/passwd', USER % 1234 + '/Documents/../../../../../../x',
                    USER % 1234 + '/Documents/a.sav'):
            with self.assertRaises(ValueError, msg=bad):
                remote.restore('saves:1234', '20261023-120000', self.archive([good, (bad, b'evil')]))
            self.assertFalse((self.home / good[0]).exists(), bad)
        link = io.BytesIO()
        with tarfile.open(fileobj=link, mode='w:gz') as tar:
            info = tarfile.TarInfo(USER % 1234 + '/Documents/l')
            info.type, info.linkname = tarfile.SYMTYPE, '/etc/passwd'
            tar.addfile(info)
        link.seek(0)
        with self.assertRaises(ValueError):
            remote.restore('saves:1234', '20261023-120000', link)
        with self.assertRaises(ValueError):
            remote.restore('saves:1234', '../stamp', self.archive([good]))

    def test_restore_refuses_secrets_and_other_games(self):
        manifest(self.home, 1234, 'Test Game')
        (self.home / (USER % 1234)).mkdir(parents=True)
        result = remote.restore('saves:1234', '20261023-120000', self.archive([
            (USER % 1234 + '/AppData/Roaming/L/auth.token', b't'), (USER % 5678 + '/Documents/x.sav', b'x')]))
        self.assertEqual(result['written'], 0)
        self.assertEqual(result['held'], {'refused': 1, 'reference': 1})

    def test_restore_cleans_part_file_on_failure_and_enforces_max_file(self):
        manifest(self.home, 1234, 'Test Game')
        save = USER % 1234 + '/AppData/Roaming/Studio/Game/save1.dat'
        write(self.home, save, b'current save')
        with patch.object(remote.shutil, 'copy2', side_effect=OSError('No space left on device')):
            with self.assertRaises(OSError):
                remote.restore('saves:1234', '20261023-120000', self.archive([(save, b'restored save')]))
        self.assertEqual((self.home / save).read_bytes(), b'current save')
        self.assertEqual([p.name for p in (self.home / save).parent.iterdir() if p.name.endswith('.part')], [])

        new_save = USER % 1234 + '/Documents/new.sav'
        with patch.object(remote.os, 'replace', side_effect=OSError('Permission denied')):
            with self.assertRaises(OSError):
                remote.restore('saves:1234', '20261023-120000', self.archive([(new_save, b'new bytes')]))
        self.assertFalse((self.home / new_save).exists())
        self.assertEqual([p.name for p in (self.home / new_save).parent.iterdir() if p.name.endswith('.part')], [])

        with patch.object(remote, 'MAX_FILE', 4):
            with self.assertRaisesRegex(ValueError, 'too big'):
                remote.restore('saves:1234', '20261023-120000', self.archive([(new_save, b'12345')]))
        self.assertFalse((self.home / new_save).exists())

    def test_safe_rel_target_status_check_and_restore_guard_control_chars_and_malformed_inputs(self):
        for bad in ('dir/bad\nfile', 'dir/bad\x01file', 'dir/bad\x7ffile'):
            self.assertFalse(remote.safe_rel(bad), repr(bad))
        self.assertEqual(remote.target_status('saves:1234', 123), 'refused')
        self.assertEqual(remote.target_status('saves:1234', None), 'refused')
        self.assertEqual(remote.check('not-a-dict'), {'parts': []})
        checked = remote.check({'parts': ['bogus', {'id': 'saves:1234', 'files': 'not-a-list'},
                                          {'id': 'saves:1234', 'files': [123]}]})
        self.assertEqual([p['status'] for p in checked['parts']], ['empty', 'refused'])
        with self.assertRaises(ValueError):
            remote.restore(123, '20261023-120000', io.BytesIO())
        with self.assertRaises(ValueError):
            remote.restore('saves:1234', 123, io.BytesIO())

        manifest(self.home, 1234, 'Test Game')
        (self.home / (USER % 1234)).mkdir(parents=True)
        save = USER % 1234 + '/Documents/new.sav'
        with patch.object(tarfile.TarFile, 'extractfile', return_value=None):
            with self.assertRaises(ValueError):
                remote.restore('saves:1234', '20261023-120000', self.archive([(save, b'data')]))

    def test_remote_text_reads_and_systemctl_use_utf8_and_main_catches_zlib_error(self):
        manifest(self.home, 1234, 'Test Game')
        os_rel = write(self.home, 'os-release', 'BUILD_ID=1\n')
        sddm = write(self.home, 'sddm.conf', 'Session=gamescope.desktop\n')
        orig_read = Path.read_text
        seen = []

        def tracked_read(path_self, *args, **kwargs):
            if path_self.name in ('appmanifest_1234.acf', 'os-release', 'sddm.conf'):
                seen.append((path_self.name, kwargs.get('encoding'), kwargs.get('errors')))
            return orig_read(path_self, *args, **kwargs)

        with patch.object(Path, 'read_text', tracked_read), \
                patch.dict(os.environ, {'FRAME_BACKUP_OS_RELEASE': str(os_rel)}), \
                patch.object(remote, 'SDDM_CONFS', (str(sddm),)), \
                patch.object(remote, '_session_target', return_value='unknown'), \
                patch.object(remote, '_running', return_value=False), \
                patch.object(remote.shutil, 'which', return_value=None):
            self.assertEqual(remote.game_name('1234'), 'Test Game')
            self.assertEqual(remote.os_release()['BUILD_ID'], '1')
            remote.session()
        self.assertEqual(seen, [
            ('appmanifest_1234.acf', 'utf-8', 'replace'),
            ('os-release', 'utf-8', 'replace'),
            ('sddm.conf', 'utf-8', 'replace'),
        ])

        with patch.object(remote.os, 'getuid', return_value=1000, create=True), \
                patch.object(remote.subprocess, 'run',
                             return_value=subprocess.CompletedProcess([], 0, 'LoadState=not-found\n', '')) as run:
            remote._session_target('gamescope-session.target')
        self.assertEqual(run.call_args.kwargs.get('encoding'), 'utf-8')
        self.assertEqual(run.call_args.kwargs.get('errors'), 'replace')

        for err in (zlib.error('corrupt deflate'), EOFError('truncated')):
            with patch.object(remote, 'restore', side_effect=err), \
                    patch.object(remote.sys, 'stderr', io.StringIO()) as stderr:
                self.assertEqual(remote.main(['restore', 'saves:1234', '20261023-120000']), 1)
                self.assertTrue(stderr.getvalue().strip())


class Session(unittest.TestCase):
    def state(self, targets, running=(), configured=None):
        with tempfile.TemporaryDirectory() as folder:
            conf = write(folder, 'sddm.conf', 'Session=%s\n' % (configured or 'gamescope.desktop'))
            with patch.object(remote, 'SDDM_CONFS', (str(conf),)), \
                    patch.object(remote, '_session_target', side_effect=targets), \
                    patch.object(remote, '_running', side_effect=lambda n, full=False: n in running), \
                    patch.object(remote.shutil, 'which', return_value='/usr/bin/steamosctl'):
                return remote.session()

    def test_full_plasma_with_vr_gamescope_is_desktop(self):
        # Issue #142, SteamOS 0.5.6: steamvr-plasma also starts nested scripts.
        state = self.state(['inactive', 'active'],
                           {'gamescope-wl', 'plasmashell', 'steamos-nested-desktop'},
                           configured='gamescope.desktop')
        self.assertEqual(state['mode'], 'desktop')
        self.assertTrue(state['gamescope'])
        self.assertTrue(state['nested_desktop'])
        self.assertEqual(state['selector'], 'steamosctl')
        self.assertEqual(state['session_targets']['plasma-workspace-wayland.target'], 'active')
        with patch.object(backup, 'session_status', return_value=state), patch.object(backup, '_ssh') as ssh:
            self.assertTrue(backup.return_to_game_mode(confirmed=True)['switched'])
            ssh.assert_called_once_with('steamosctl switch-to-game-mode', timeout=60)

    def test_game_target_wins_with_or_without_nested_desktop(self):
        for running in ((), {'gamescope-wl'}, {'gamescope', 'plasmashell', 'steamos-nested-desktop'}):
            state = self.state(['active', 'inactive'], running, configured='plasma.desktop')
            self.assertEqual(state['mode'], 'game')
            with patch.object(backup, 'session_status', return_value=state), patch.object(backup, '_ssh') as ssh:
                self.assertFalse(backup.return_to_game_mode(confirmed=True)['switched'])
                ssh.assert_not_called()

    def test_conflicting_incomplete_and_transitional_targets_block_return(self):
        for targets in (['active', 'active'], ['inactive', 'inactive'], ['active', 'unknown'],
                        ['not-found', 'active'], ['unknown', 'unknown'], ['inactive', 'activating'],
                        ['deactivating', 'active'], ['failed', 'active']):
            with self.subTest(targets=targets):
                state = self.state(targets, {'gamescope', 'plasmashell'}, 'plasma.desktop')
                self.assertEqual(state['mode'], 'unknown')
                with patch.object(backup, 'session_status', return_value=state), patch.object(backup, '_ssh') as ssh:
                    with self.assertRaisesRegex(backup.BackupError, 'nothing was changed'):
                        backup.return_to_game_mode(confirmed=True)
                    ssh.assert_not_called()

    def test_older_builds_use_only_unambiguous_running_processes(self):
        cases = [((), 'unknown'), ({'plasmashell'}, 'desktop'),
                 ({'gamescope'}, 'game'), ({'gamescope-wl'}, 'game'),
                 ({'start-gamescope-session'}, 'game'),
                 ({'gamescope', 'plasmashell'}, 'unknown'),
                 ({'gamescope', 'steamos-nested-desktop'}, 'unknown')]
        for running, expected in cases:
            with self.subTest(running=running):
                state = self.state(['not-found', 'not-found'], running, 'plasma.desktop')
                self.assertEqual(state['mode'], expected)
                self.assertEqual(state['mode_source'], 'legacy-processes')

    def test_target_probe_parses_systemd_and_uses_main_user_bus(self):
        cases = [('LoadState=loaded\nActiveState=active\n', 0, 'active'),
                 ('ActiveState=inactive\nLoadState=loaded\n', 0, 'inactive'),
                 ('LoadState=not-found\nActiveState=inactive\n', 0, 'not-found'),
                 ('LoadState=error\nActiveState=active\n', 0, 'unknown'),
                 ('garbage', 0, 'unknown'), ('LoadState=loaded\nActiveState=active', 1, 'unknown')]
        for stdout, code, expected in cases:
            with self.subTest(stdout=stdout, code=code), \
                    patch.object(remote.os, 'getuid', return_value=1000, create=True), \
                    patch.object(remote.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, stdout)) as run:
                self.assertEqual(remote._session_target('gamescope-session.target'), expected)
                self.assertEqual(run.call_args.args[0], ['systemctl', '--user', 'show',
                                 'gamescope-session.target', '--property=LoadState', '--property=ActiveState'])
                self.assertEqual(run.call_args.kwargs['timeout'], 5)
                self.assertEqual(run.call_args.kwargs['env']['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=/run/user/1000/bus')
                self.assertEqual(run.call_args.kwargs['env']['XDG_RUNTIME_DIR'], '/run/user/1000')
        for error in (OSError('no systemctl'), subprocess.TimeoutExpired('systemctl', 5)):
            with patch.object(remote.os, 'getuid', return_value=1000, create=True), \
                    patch.object(remote.subprocess, 'run', side_effect=error):
                self.assertEqual(remote._session_target('gamescope-session.target'), 'unknown')

    def test_selector_preference_and_older_builds(self):
        for available, expected in [({'steamosctl', 'steamos-session-select'}, 'steamosctl'),
                                    ({'holo-session-select', 'steamos-session-select'}, 'holo-session-select'),
                                    ({'steamos-session-select'}, 'steamos-session-select'), (set(), None)]:
            with patch.object(remote, 'SDDM_CONFS', ()), \
                    patch.object(remote, '_session_target', return_value='unknown'), \
                    patch.object(remote, '_running', return_value=False), \
                    patch.object(remote.shutil, 'which', side_effect=lambda n: '/usr/bin/' + n if n in available else None):
                self.assertEqual(remote.session()['selector'], expected)

    def test_holo_nested_desktop_is_recognized(self):
        with patch.object(remote, 'SDDM_CONFS', ()), \
                patch.object(remote, '_session_target', return_value='not-found'), \
                patch.object(remote, '_running', side_effect=lambda name, full=False: name == 'holo-nested-desktop'), \
                patch.object(remote.shutil, 'which', return_value=None):
            self.assertTrue(remote.session()['nested_desktop'])

    def test_script_probe_does_not_match_names_in_transmitted_python_source(self):
        with patch.object(remote.subprocess, 'call', return_value=1) as call:
            self.assertFalse(remote._running('steamos-nested-desktop', full=True))
            pattern = call.call_args.args[0][-1]
        for command in ('/usr/bin/steamos-nested-desktop',
                        '/bin/sh /usr/bin/steamos-nested-desktop',
                        'bash steamos-nested-desktop --flag'):
            self.assertIsNotNone(re.search(pattern, command), command)
        for command in ('python3 -c ' + backup.REMOTE.read_text(),
                        '/bin/sh -c pgrep -f steamos-nested-desktop',
                        '/usr/bin/steamos-nested-desktop-other'):
            self.assertIsNone(re.search(pattern, command), command)

    def test_sddm_dropin_without_session_key_falls_back_to_base_conf(self):
        with tempfile.TemporaryDirectory() as folder:
            override = write(folder, 'zz-steamos-autologin.conf', '[Autologin]\nRelogin=false\n')
            base = write(folder, 'steamos.conf', '[Autologin]\nSession=gamescope-wayland.desktop\n')
            with patch.object(remote, 'SDDM_CONFS', (str(override), str(base))), \
                    patch.object(remote, '_session_target', return_value='unknown'), \
                    patch.object(remote, '_running', return_value=False), \
                    patch.object(remote.shutil, 'which', return_value=None):
                state = remote.session()
            self.assertEqual(state['configured'], 'gamescope-wayland.desktop')
            self.assertEqual(state['config_file'], str(base))

            override.write_text('[Autologin]\nSession=\nUser=deck\n')
            with patch.object(remote, 'SDDM_CONFS', (str(override), str(base))), \
                    patch.object(remote, '_session_target', return_value='unknown'), \
                    patch.object(remote, '_running', return_value=False), \
                    patch.object(remote.shutil, 'which', return_value=None):
                cleared = remote.session()
            self.assertIsNone(cleared['configured'])
            self.assertEqual(cleared['config_file'], str(override))


def fake_ssh(home, os_release):
    """Runs the headset-side command locally, as the Frame's python3 would."""
    def run(command, src=None, dst=None, timeout=None):
        argv = shlex.split(command)
        assert argv[:2] in (['python3', '-c'], ['python3', '-']), argv
        data = src if isinstance(src, bytes) else src.read() if src is not None else b''
        env = dict(os.environ, FRAME_BACKUP_HOME=str(home), FRAME_BACKUP_OS_RELEASE=str(os_release))
        r = subprocess.run([sys.executable, *argv[1:]], input=data, capture_output=True, env=env)
        if r.returncode:
            raise backup.BackupError(r.stderr.decode(errors='replace'))
        if dst is not None:
            dst.write(r.stdout)
            return None
        return r.stdout
    return run


class Local(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.home, self.store = base / 'frame', base / 'backups'
        self.release = write(base, 'os-release', 'ID=steamos\nVERSION_ID=0.4.1\nBUILD_ID=20260925.6191901\n')
        frame_home(self.home)
        write(self.home, 'private/org.example.game/session.db', b'synthetic-app-login')
        for p in (patch.dict(os.environ, FRAME_BACKUP_DIR=str(self.store)),
                  patch.object(backup, '_ssh', side_effect=fake_ssh(self.home, self.release))):
            p.start()
            self.addCleanup(p.stop)

    def android_backup(self, package, destination):
        helper = runpy.run_path(str(ROOT / 'frame/android/app-data.py'))
        instance = android.instance_id(package)
        source = self.home / 'private'
        with destination.open('wb') as stream:
            helper['backup'](source, package, instance, stream)
        return dict(helper['inspect_archive'](destination, package, instance), sha256=backup._sha256(destination))

    def make(self):
        apps = [{'package': 'org.example.open', 'label': 'Open app', 'running': True},
                {'package': 'org.example.game', 'label': 'Game', 'running': False,
                 'instance': android.instance_id('org.example.game')}]
        with patch.object(android, 'list_apps', return_value=apps), \
                patch.object(android, 'backup_data', side_effect=self.android_backup) as data, \
                patch.object(backup.time, 'strftime', side_effect=lambda f: '2026-10-23-120000' if f == '%Y-%m-%d-%H%M%S'
                             else '2026-10-23T12:00:00+0100'):
            result = backup.backup(kinds=backup.KINDS, headset='My Frame')
        data.assert_called_once()
        return result

    def test_private_data_requires_opt_in(self):
        apps = [{'package': 'org.example.game', 'label': 'Game', 'running': False}]
        with patch.object(android, 'list_apps', return_value=apps), \
                patch.object(android, 'backup_data', side_effect=self.android_backup) as data:
            result = backup.backup()
        data.assert_not_called()
        folder = Path(result['path'])
        self.assertFalse((folder / 'android').exists())
        for archive in folder.rglob('*.tar.gz'):
            with tarfile.open(archive) as tar:
                self.assertNotIn(b'synthetic-app-login', [tar.extractfile(member).read() for member in tar])

    def test_all_busy_is_a_receipt_not_a_backup(self):
        with patch.object(android, 'list_apps', return_value=[{'package': 'org.example.busy', 'running': True}]):
            result = backup.backup(kinds=['android'])
        self.assertIn('Nothing saved', result['message'])
        self.assertFalse(list(self.store.rglob('*.tar.gz')))
        receipt = backup.list_backups()['backups'][0]
        self.assertEqual(receipt['coverage'], 'empty')
        self.assertIn('close', receipt['skipped'][0]['reason'])

    def test_cli_reports_failure_for_an_empty_copy_and_missing_archive(self):
        result = backup.backup(kinds=['saves'])
        next(self.store.rglob('*.tar.gz')).unlink()
        with patch.object(sys, 'argv', ['frame_backup.py', 'verify', result['name']]), \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as output:
            self.assertEqual(backup.main(), 1)
            self.assertIn('missing', [part['status'] for part in json.loads(output.getvalue())['parts']])
        self.reset()
        with patch.dict(os.environ, FRAME_BACKUP_DIR=str(self.store / 'empty')), \
                patch.object(sys, 'argv', ['frame_backup.py', 'backup']), \
                patch.object(sys, 'stderr', io.StringIO()), patch.object(sys, 'stdout', new_callable=io.StringIO) as output:
            self.assertEqual(backup.main(), 1)
            self.assertEqual(json.loads(output.getvalue())['coverage'], 'empty')

    def test_empty_private_directory_does_not_become_a_restore_point(self):
        (self.home / 'private/org.example.game/session.db').unlink()
        app = {'package': 'org.example.game', 'instance': android.instance_id('org.example.game')}
        with patch.object(android, 'list_apps', return_value=[app]), \
                patch.object(android, 'backup_data', side_effect=self.android_backup):
            result = backup.backup(kinds=['android'])
        self.assertEqual(result['coverage'], 'empty')
        self.assertFalse(list(self.store.rglob('*.tar.gz')))

    def android_receipt(self):
        app = {'package': 'org.example.game', 'instance': android.instance_id('org.example.game')}
        with patch.object(android, 'list_apps', return_value=[app]), \
                patch.object(android, 'backup_data', side_effect=self.android_backup):
            result = backup.backup(kinds=['android'])
        path = Path(result['path']) / 'manifest.json'
        return result['name'], path, json.loads(path.read_text())

    def metadata_ssh(self, command, input=None, **kwargs):
        if command.startswith('podman ps '):
            return ''
        self.assertTrue(command.startswith(('python3 ', 'for f in Applications/Android/')))
        return subprocess.run(['/bin/sh', '-c', command], input=input, capture_output=True, text=True,
                              cwd=self.home, env=dict(os.environ, HOME=str(self.home)), check=True).stdout

    def app_metadata(self, package, folder=None, **fields):
        meta = dict(package=package, instance=android.instance_id(package))
        meta.update(fields)
        directory = android.APPS_DIR + '/' + (folder or package)
        write(self.home, directory + '/instance.id', str(meta['instance']) + '\n')
        return write(self.home, directory + '/meta.json', json.dumps(meta))

    def app_transport(self, argv, **kwargs):
        command = argv[-1]
        if command.startswith('podman ps '):
            return subprocess.CompletedProcess([], 0, '', '')
        if command.startswith('running=$(podman ps '):
            command = command.split('fi; podman unshare ', 1)[1]
        self.assertTrue(command.startswith(('python3 ', 'cat Applications/Android/')))
        return subprocess.run(['/bin/sh', '-c', command], cwd=self.home,
                              env=dict(os.environ, HOME=str(self.home)), **kwargs)

    def test_installed_identity_requires_positive_exact_integer(self):
        package = 'org.example.game'
        for value in (True, False, 0, -2, None, [], {}, 7.0, 7.5, float('inf'), float('-inf'), float('nan'),
                      '7.5', '7e0', '7_0', '7\n', '７', 'n/a'):
            with self.subTest(value=value), patch.object(android, 'ssh', return_value=json.dumps(
                    {'package': package, 'instance': value})):
                self.assertIsNone(android.read_meta(package))
        for value in (7, '7', '007'):
            with self.subTest(value=value), patch.object(android, 'ssh', return_value=json.dumps(
                    {'package': package, 'instance': value, 'shortcut': '12345'})):
                meta = android.read_meta(package)
                self.assertEqual((meta['instance'], meta['shortcut']), (7, 12345))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Runs the stopped-app helper locally')
    def test_launcher_disagreement_never_copies_or_restores_the_wrong_profile(self):
        package = 'org.example.game'
        instance = android.instance_id(package)
        name, path, manifest = self.android_receipt()
        archive = path.parent / manifest['parts'][0]['archive']
        launcher = self.app_metadata(package).with_name('instance.id')
        stale = write(self.home, f'{android.COMPAT}/{instance}/internal/{package}/session.db', b'stale')
        active = write(self.home, f'{android.COMPAT}/{instance + 1}/internal/{package}/session.db', b'current')
        for value in (str(instance + 1), '0' + str(instance), str(instance) + '\r\n', 'invalid', 'missing', 'linked'):
            with self.subTest(value=value), patch.object(android.frame_host, 'run_ssh', side_effect=self.app_transport):
                launcher.unlink(missing_ok=True)
                if value == 'linked':
                    launcher.symlink_to(write(self.home, 'other.id', str(instance)))
                elif value != 'missing':
                    launcher.write_bytes(value.encode())
                self.assertEqual([app['package'] for app in android.list_apps()], [package])
                self.assertNotEqual(backup.restore_plan(name)['parts'][0]['status'], 'ok')
                self.assertFalse(backup.restore(name, ['android:' + package], confirmed=True)['restored'])
                with self.assertRaises(android.FrameError):
                    android.restore_data(package, archive)
                with self.assertRaises(android.FrameError):
                    android.backup_data(package, self.store / 'never.tar.gz')
                with tempfile.TemporaryDirectory() as store, patch.dict(os.environ, FRAME_BACKUP_DIR=store):
                    result = backup.backup(kinds=['saves', 'android'])
                    self.assertEqual(result['coverage'], 'partial')
                    self.assertFalse(list(Path(store).rglob(package + '.tar.gz')))
                    self.assertEqual(result['unknown'][0]['id'], 'android:' + package)
                    self.assertEqual(self.assert_verify_warning(result['name'])['unknown'], result['unknown'])
                self.assertEqual((stale.read_bytes(), active.read_bytes()), (b'stale', b'current'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Runs the stopped-app helper locally')
    def test_launcher_change_during_private_backup_does_not_publish_stale_data(self):
        package = 'org.example.game'
        instance = android.instance_id(package)
        launcher = self.app_metadata(package).with_name('instance.id')
        write(self.home, f'{android.COMPAT}/{instance}/internal/{package}/session.db', b'stale')

        def change_before_stream(argv, **kwargs):
            if argv[-1].startswith('running=$(podman ps '):
                launcher.write_text(str(instance + 1))
            return self.app_transport(argv, **kwargs)

        with patch.object(android.frame_host, 'run_ssh', side_effect=change_before_stream):
            result = backup.backup(kinds=['saves', 'android'])
        self.assertEqual(launcher.read_text(), str(instance + 1))
        self.assertFalse(list(self.store.rglob(package + '.tar.gz')))
        self.assertEqual(result['skipped'][0]['id'], 'android:' + package)
        self.assertEqual(self.assert_verify_warning(result['name'])['skipped'], result['skipped'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Runs the stopped-app helper locally')
    def test_launcher_identity_rechecked_after_first_megabyte_before_commit(self):
        package = 'org.example.game'
        instance = android.instance_id(package)
        payload = random.Random(987).randbytes(2 * 1024 * 1024)
        write(self.home, 'private/' + package + '/session.db', payload)
        name, path, manifest = self.android_receipt()
        archive = path.parent / manifest['parts'][0]['archive']
        internal = self.home / android.COMPAT / str(instance) / 'internal'

        def transfer(argv, **kwargs):
            command = argv[-1]
            if not command.startswith('running=$(podman ps '):
                return self.app_transport(argv, **kwargs)
            args = shlex.split(command.split('fi; podman unshare ', 1)[1])
            source = kwargs.pop('stdin')
            kwargs.pop('timeout')
            with subprocess.Popen(args, stdin=subprocess.PIPE, cwd=self.home,
                                  env=dict(os.environ, HOME=str(self.home)), **kwargs) as child:
                child.stdin.write(source.read(1280 * 1024))
                child.stdin.flush()
                stage, = internal.glob('.frame-restore-*/backup.tar.gz')
                staged.append(stage.stat().st_size)
                self.assertEqual(target.read_bytes(), b'live')
                if change == 'launcher':
                    meta.with_name('instance.id').write_text(str(instance + 1))
                elif change == 'fraction':
                    meta.write_text(json.dumps({'package': package, 'instance': instance + 0.5}))
                elif change == 'linked':
                    meta.rename(self.home / 'moved.json')
                    meta.symlink_to(self.home / 'moved.json')
                elif change == 'different':
                    self.app_metadata(package, instance=instance + 1)
                stdout, stderr = child.communicate(source.read(), timeout=20)
                return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)

        for direct in (False, True):
            for change in ('exact', 'launcher', 'fraction', 'different', 'linked'):
                with self.subTest(direct=direct, change=change), patch.object(android.frame_host, 'run_ssh', side_effect=transfer):
                    staged = []
                    meta = self.app_metadata(package, instance=str(instance))
                    target = write(internal, package + '/session.db', b'live')
                    safety = write(internal, '.' + package + '.before-restore-1/session.db', b'previous')
                    if direct:
                        try:
                            done = [android.restore_data(package, archive)]
                        except android.FrameError:
                            done = []
                    else:
                        done = backup.restore(name, ['android:' + package], confirmed=True)['restored']
                    if meta.is_symlink():
                        meta.unlink()
                    self.assertEqual(staged, [1024 * 1024])
                    self.assertFalse(list(internal.glob('.frame-restore-*')))
                    if change == 'exact':
                        self.assertEqual(target.read_bytes(), payload)
                        self.assertEqual((Path(done[0]['previous']) / 'session.db').read_bytes(), b'live')
                    else:
                        self.assertFalse(done)
                        self.assertEqual((target.read_bytes(), safety.read_bytes()), (b'live', b'previous'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Runs the stopped-app helper locally')
    def test_installed_identity_rechecked_after_planning_before_replacement(self):
        package = 'org.example.game'
        instance = android.instance_id(package)
        name, _, _ = self.android_receipt()
        target = write(self.home, f'{android.COMPAT}/{instance}/internal/{package}/session.db', b'live\x00data')
        with patch.object(android.frame_host, 'run_ssh', side_effect=self.app_transport):
            for value in (instance + 0.5, float(instance), True, float('inf'), 7, None, 'missing'):
                with self.subTest(value=value):
                    target.write_bytes(b'live\x00data')
                    meta = self.app_metadata(package, instance=str(instance))

                    def change(*args):
                        if value == 'missing':
                            meta.unlink()
                        else:
                            self.app_metadata(package, instance=value)

                    result = backup.restore(name, ['android:' + package], confirmed=True, report=change)
                    self.assertEqual(target.read_bytes(), b'live\x00data')
                    self.assertFalse(result['restored'])
                    self.assertNotEqual(backup.restore_plan(name)['parts'][0]['status'], 'ok')
            self.app_metadata(package, instance=str(instance))
            result = backup.restore(name, ['android:' + package], confirmed=True)
            self.assertEqual(target.read_bytes(), b'synthetic-app-login')
            self.assertEqual((Path(result['restored'][0]['previous']) / 'session.db').read_bytes(), b'live\x00data')

    @unittest.skipUnless(os.name == 'posix', 'Runs headset discovery locally')
    def test_installed_identity_invalid_source_is_durable(self):
        package = 'org.example.game'
        self.app_metadata(package, instance=android.instance_id(package) + 0.5)
        with patch.object(android.frame_host, 'run_ssh', side_effect=self.app_transport), \
                patch.object(android, 'backup_data', side_effect=self.android_backup) as copy:
            result = backup.backup(kinds=['saves', 'android'])
        copy.assert_not_called()
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual(result['unknown'][0]['id'], 'android:' + package)
        self.assertEqual(backup.list_backups()['backups'][0]['unknown'], result['unknown'])
        self.assertEqual(self.assert_verify_warning(result['name'])['unknown'], result['unknown'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Runs the stopped-app helper locally')
    def test_installed_identity_linked_library_is_readable_but_not_a_data_target(self):
        package = 'org.example.game'
        instance = android.instance_id(package)
        name, path, manifest = self.android_receipt()
        archive = path.parent / manifest['parts'][0]['archive']
        meta = self.app_metadata(package, label='Another @@ Game')
        target = write(self.home, f'{android.COMPAT}/{instance}/internal/{package}/session.db', b'live')
        for entry in (meta.parents[2], meta.parents[1], meta.parent, meta):
            with self.subTest(entry=entry), patch.object(android.frame_host, 'run_ssh', side_effect=self.app_transport):
                moved = self.home / 'moved'
                entry.rename(moved)
                entry.symlink_to(moved)
                try:
                    self.assertEqual([app['label'] for app in android.list_apps()], ['Another @@ Game'])
                    self.assertEqual(android.read_meta(package)['instance'], instance)
                    self.assertNotEqual(backup.restore_plan(name)['parts'][0]['status'], 'ok')
                    self.assertFalse(backup.restore(name, ['android:' + package], confirmed=True)['restored'])
                    with self.assertRaises(android.FrameError):
                        android.restore_data(package, archive)
                    self.assertEqual(target.read_bytes(), b'live')
                    with self.assertRaises(android.FrameError):
                        android.backup_data(package, self.store / 'not-written.tar.gz')
                    with tempfile.TemporaryDirectory() as store, patch.dict(os.environ, FRAME_BACKUP_DIR=store):
                        result = backup.backup(kinds=['android'])
                        self.assertEqual(result['coverage'], 'empty')
                        self.assertTrue(result['unknown'])
                        self.assertEqual(backup.verify(result['name'])['unknown'], result['unknown'])
                finally:
                    entry.unlink()
                    moved.rename(entry)

    @unittest.skipUnless(os.name == 'posix', 'Runs headset discovery locally')
    def test_candidate_metadata_framing_and_bad_record_isolation(self):
        self.app_metadata('org.example.game', label='Another @@ Game')
        self.app_metadata('org.example.bad').write_bytes(b'{invalid @@ data')
        (self.home / android.APPS_DIR / 'org.example.missing').mkdir()
        with patch.object(android, 'ssh', side_effect=self.metadata_ssh) as ssh, \
                patch.object(android, 'backup_data', side_effect=self.android_backup):
            backup.preview()
            ssh.assert_not_called()
            self.assertEqual([app['label'] for app in android.list_apps()], ['Another @@ Game'])
            preview = backup.preview(['android'])
            self.assertEqual(len(preview['unknown']), 2)
            result = backup.backup(kinds=['android'])
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual(result['saved'][0]['files'], 1)
        self.assertEqual(backup.list_backups()['backups'][0]['unknown'], preview['unknown'])
        self.assertEqual(self.assert_verify_warning(result['name'])['unknown'], preview['unknown'])

    @unittest.skipUnless(os.name == 'posix', 'Runs headset discovery locally')
    def test_candidate_duplicate_metadata_never_supplants_canonical_copy(self):
        package = 'org.example.game'
        self.app_metadata(package, label='Canonical')
        for folder, fields in [('aaa.copy', {'label': 'Canonical'}), ('zzz.copy', {'label': 'Canonical'}),
                               ('conflicting.copy', {'label': 'Conflicting', 'instance': 7})]:
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as store, \
                    patch.dict(os.environ, FRAME_BACKUP_DIR=store), \
                    patch.object(android, 'ssh', side_effect=self.metadata_ssh), \
                    patch.object(android, 'backup_data', side_effect=self.android_backup) as copy:
                duplicate = self.app_metadata(package, folder, **fields)
                try:
                    result = backup.backup(kinds=['android'])
                finally:
                    duplicate.unlink()
                    duplicate.with_name('instance.id').unlink()
                    duplicate.parent.rmdir()
                self.assertEqual(copy.call_count, 1)
                self.assertEqual(result['coverage'], 'partial')
                self.assertIn('Canonical', result['saved'][0]['label'])
                self.assertEqual(len(self.assert_verify_warning(result['name'])['unknown']), 1)
                with tarfile.open(next(Path(store).rglob('*.tar.gz'))) as archive:
                    self.assertEqual(archive.extractfile('data/session.db').read(), b'synthetic-app-login')

    def test_candidate_android_identity_change_during_copy_is_not_published(self):
        for instance in (7, None, float(android.instance_id('org.example.game'))):
            app = {'package': 'org.example.game', 'instance': instance}
            with self.subTest(instance=instance), tempfile.TemporaryDirectory() as store, \
                    patch.dict(os.environ, FRAME_BACKUP_DIR=store), patch.object(android, 'list_apps', return_value=[app]), \
                    patch.object(android, 'backup_data', side_effect=self.android_backup):
                result = backup.backup(kinds=['saves', 'android'])
                self.assertEqual(result['coverage'], 'partial')
                self.assertFalse(list(Path(store).rglob('org.example.game.tar.gz')))
                self.assert_verify_warning(result['name'])

    def test_candidate_android_conflicting_target_is_not_offered_for_restore(self):
        name, _, _ = self.android_receipt()
        for instance in (7, None, float(android.instance_id('org.example.game'))):
            with self.subTest(instance=instance), patch.object(android, 'restore_data') as restore, \
                    patch.object(android, 'list_apps', return_value=[{'package': 'org.example.game', 'instance': instance}]):
                result = backup.restore(name, ['android:org.example.game'], confirmed=True)
                self.assertIn('instance', result['skipped'][0]['reason'])
                restore.assert_not_called()

    def test_android_count_disagreement_keeps_real_files_recoverable(self):
        name, path, data = self.android_receipt()
        data['parts'][0]['files'] = 9
        path.write_text(json.dumps(data))
        verified = self.assert_verify_warning(name)
        self.assertEqual(verified['saved'][0]['files'], 1)
        self.assertIn('count', verified['unknown'][0]['reason'])
        with patch.object(android, 'list_apps', return_value=[{'package': 'org.example.game',
                                                               'instance': android.instance_id('org.example.game')}]):
            plan = backup.restore_plan(name)
        self.assertEqual(plan['coverage'], 'partial')
        self.assertEqual(plan['saved'], verified['saved'])
        self.assertEqual(plan['parts'][0]['status'], 'ok')

    @unittest.skipUnless(os.name == 'posix', 'Requires symlinks')
    def test_android_link_omissions_come_from_archive_even_without_receipt_row(self):
        (self.home / 'private/org.example.game/alias').symlink_to('session.db')
        name, path, data = self.android_receipt()
        untyped = {'id': 'android:org.example.game', 'reason': 'Earlier receipt without structured counts'}
        for rows in ([], [untyped], [dict(untyped, skipped_links=9)], data['skipped']):
            with self.subTest(rows=rows):
                path.write_text(json.dumps(dict(data, skipped=rows)))
                verified = self.assert_verify_warning(name)
                self.assertEqual([row['skipped_links'] for row in verified['skipped']], [1])
                self.assertIn('symbolic link', verified['skipped'][0]['reason'])
                self.assertNotIn('alias', json.dumps(verified))
                with patch.object(android, 'list_apps', return_value=[]):
                    self.assertEqual(backup.restore_plan(name)['skipped'], verified['skipped'])

    def test_legacy_android_empty_directory_is_not_a_saved_file(self):
        package = 'org.example.game'
        (self.home / 'private' / package / 'session.db').unlink()
        name = '2026-10-23-120000'
        folder = self.store / name
        archive = 'android/' + package + '.tar.gz'
        (folder / 'android').mkdir(parents=True)
        part = self.android_backup(package, folder / archive)
        part.update(id='android:' + package, kind='android', archive=archive)
        (folder / 'manifest.json').write_text(json.dumps({'format': 1, 'parts': [part]}))
        verified = backup.verify(name)
        self.assertEqual(verified['parts'][0]['status'], 'empty')
        self.assertEqual(verified['saved'], [])
        self.assertEqual(verified['coverage'], 'empty')
        self.assertEqual(backup.restore_plan(name)['saved'], [])

    def test_empty_file_alone_is_not_a_save(self):
        self.reset()
        write(self.home, '.config/unity3d/Game/progress', b'')
        self.assertEqual(backup.backup(kinds=['saves'])['coverage'], 'empty')
        self.assertFalse(list(self.store.rglob('*.tar.gz')))

    def test_vanished_only_save_leaves_no_empty_archive(self):
        self.reset()
        save = write(self.home, '.config/unity3d/Game/progress', b'only save')
        with patch.object(backup, '_ssh', side_effect=self.vanish_before_pack(save)):
            result = backup.backup(kinds=['saves'])
        self.assertEqual(result['parts'], 0)
        self.assertFalse(list(self.store.rglob('*.tar.gz')))
        self.assertEqual(backup.list_backups()['backups'][0]['skipped'][0]['path'], '.config/unity3d/Game/progress')

    def vanish_before_pack(self, path, replacement=None):
        run = fake_ssh(self.home, self.release)

        def disappear(command, **kwargs):
            if 'pack' in shlex.split(command) and path.exists():
                if replacement:
                    path.rename(replacement)
                else:
                    path.unlink()
            return run(command, **kwargs)
        return disappear

    def test_mixed_copy_reports_missing_path_even_when_count_and_size_match(self):
        missing = self.home / (USER % 1234) / 'Documents/My Games/Game/profile.sav'
        with patch.object(backup, '_ssh', side_effect=self.vanish_before_pack(missing, missing.with_suffix('.new'))):
            result = backup.backup(kinds=['saves'])
        receipt = backup.list_backups()['backups'][0]
        self.assertEqual(receipt['coverage'], 'partial')
        self.assertEqual(receipt['skipped'][0]['path'], missing.relative_to(self.home).as_posix())
        self.assertEqual(len(receipt['saved']), 2)
        self.assertIn('Partial', result['message'])
        self.assertEqual(backup.verify(result['name'])['coverage'], 'partial')

    def test_verification_is_local_and_fresh_restore_writes_the_original_bytes(self):
        self.reset()
        save = '.config/unity3d/Game/progress'
        payload = bytes(range(256)) * 41
        write(self.home, save, payload)
        name = backup.backup(kinds=['saves'])['name']
        fresh = Path(self.tmp.name) / 'fresh'
        fresh.mkdir()
        with patch.object(backup, '_ssh', side_effect=AssertionError('verification must be local')):
            self.assertEqual(server.backup_action({'action': 'verify', 'name': name})['parts'][0]['status'], 'intact')
        with patch.object(backup, '_ssh', side_effect=fake_ssh(fresh, self.release)):
            result = backup.restore(name, ['saves:linux'], confirmed=True)
        self.assertEqual(result['restored'][0]['written'], 1)
        self.assertEqual((fresh / save).read_bytes(), payload)

    def test_legacy_copy_has_unknown_coverage_but_remains_usable(self):
        result = backup.backup(kinds=['saves'])
        path = Path(result['path']) / 'manifest.json'
        old = json.loads(path.read_text())
        old.pop('requested', None)
        path.write_text(json.dumps(old))
        self.assertEqual(backup.list_backups()['backups'][0]['coverage'], 'unknown')
        self.assert_verify_warning(result['name'], 'unknown')
        self.assertEqual(backup.restore_plan(result['name'])['parts'][0]['status'], 'ok')

    def assert_verify_warning(self, name, coverage='partial'):
        with patch.object(sys, 'argv', ['frame_backup.py', 'verify', name]), \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as output:
            self.assertEqual(backup.main(), 1)
        verified = json.loads(output.getvalue())
        self.assertEqual(verified['coverage'], coverage)
        self.assertGreater(verified['intact'], 0)
        self.assertEqual(verified['intact'], len(verified['parts']))
        return verified

    @unittest.skipUnless(os.name == 'posix', 'Requires Linux filenames')
    def test_unsupported_names_are_durable_without_disclosing_or_copying_them(self):
        root = '.local/share/godot/app_userdata/Team/'
        save = root + 'profile.dat'
        write(self.home, save, b'original\x00profile')
        for suffix in ('private\\slot.sav', 'private\nfile', 'private\\dir/slot', 'private\x7fdir/slot'):
            write(self.home, root + suffix, b'not copied')
        write(self.home, root + 'private\\session.token', b'excluded')
        with patch.object(sys, 'argv', ['frame_backup.py', 'backup']), \
                patch.object(sys, 'stderr', io.StringIO()), patch.object(sys, 'stdout', new_callable=io.StringIO) as output:
            self.assertEqual(backup.main(), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result['coverage'], 'partial')
        receipt = backup.list_backups()['backups'][0]
        self.assertEqual(receipt['coverage'], 'partial')
        self.assertEqual(len(receipt['unknown']), 4)
        self.assertNotIn('private', json.dumps(receipt['unknown']))
        self.assertEqual(self.assert_verify_warning(result['name'])['unknown'], receipt['unknown'])
        self.reset()
        restored = backup.restore(result['name'], ['saves:linux'], confirmed=True)
        self.assertEqual(restored['restored'][0]['written'], 2)
        self.assertEqual((self.home / save).read_bytes(), b'original\x00profile')
        self.assertEqual(list((self.home / root).iterdir()), [self.home / save])

    @unittest.skipUnless(os.name == 'posix', 'Requires Linux filenames')
    def test_unsupported_only_has_an_actionable_empty_receipt(self):
        self.reset()
        write(self.home, '.config/unity3d/Game/hidden\tname/save')
        result = backup.backup(kinds=['saves'])
        self.assertEqual(result['coverage'], 'empty')
        self.assertFalse(list(self.store.rglob('*.tar.gz')))
        verified = backup.verify(result['name'])
        self.assertTrue(any('unsupported' in row['reason'].lower() for row in verified['unknown']))

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() != 0, 'Requires Unix directory permissions')
    def test_discovery_denied_is_durable_and_scoped_to_selected_categories(self):
        for rel, kind in ((remote.COMPAT, 'saves'), (STEAM + '/userdata', 'settings'),
                          (USER % 1234 + '/Documents/My Games', 'saves'), (STEAM + '/userdata/555', 'settings')):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as folder, \
                    patch.dict(os.environ, FRAME_BACKUP_DIR=folder):
                directory = self.home / rel
                mode = directory.stat().st_mode
                directory.chmod(0)
                try:
                    result = backup.backup(kinds=[kind])
                    other = 'settings' if kind == 'saves' else 'saves'
                    with patch.dict(os.environ, FRAME_BACKUP_DIR=str(Path(folder) / 'other')):
                        self.assertEqual(backup.backup(kinds=[other])['coverage'], 'saved')
                finally:
                    directory.chmod(mode)
                self.assertEqual(result['coverage'], 'partial')
                receipt = backup.list_backups()['backups'][0]
                self.assertEqual(receipt['coverage'], 'partial')
                self.assertTrue(any(row.get('path', '').startswith(rel) for row in receipt['unknown']), receipt)
                self.assert_verify_warning(result['name'])

    def test_requested_category_missing_from_receipt_keeps_intact_parts_usable(self):
        result = backup.backup()
        path = Path(result['path']) / 'manifest.json'
        data = json.loads(path.read_text())
        data['parts'] = [part for part in data['parts'] if part['kind'] != 'saves']
        path.write_text(json.dumps(data))
        receipt = backup.list_backups()['backups'][0]
        self.assertEqual(receipt['coverage'], 'partial')
        self.assertIn('saves', [row['id'] for row in receipt['unknown']])
        self.assert_verify_warning(result['name'])
        self.reset()
        restored = backup.restore(result['name'], ['settings:system', 'saves:linux'], confirmed=True)
        self.assertEqual([row['id'] for row in restored['restored']], ['settings:system'])
        self.assertEqual((self.home / '.config/kdeglobals').read_bytes(), b'[General]')
        self.assertFalse((self.home / '.config/unity3d').exists())

    def test_candidate_missing_from_populated_category_is_never_auto_restored(self):
        result = backup.backup(kinds=['saves'])
        path = Path(result['path']) / 'manifest.json'
        data = json.loads(path.read_text())
        data['parts'] = [part for part in data['parts'] if part['id'] != 'saves:linux']
        path.write_text(json.dumps(data))
        self.assertEqual(backup.list_backups()['backups'][0]['coverage'], 'partial')
        verified = self.assert_verify_warning(result['name'])
        self.assertTrue(any(row.get('path') == 'saves/saves-linux.tar.gz' for row in verified['unknown']))
        self.assertEqual([row['id'] for row in verified['parts']], ['saves:1234'])
        self.reset()
        restored = backup.restore(result['name'], ['saves:linux'], confirmed=True)
        self.assertEqual(restored['restored'], [])
        self.assertFalse((self.home / '.config/unity3d').exists())
        (path.parent / 'saves/saves-linux.tar.gz').unlink()
        self.assert_verify_warning(result['name'])

    @unittest.skipUnless(os.name == 'posix', 'Requires symlinks')
    def test_candidate_unlisted_archives_and_links_are_not_read(self):
        result = backup.backup(kinds=['saves'])
        folder = Path(result['path'])
        outside = Path(self.tmp.name) / 'outside'
        extra = write(outside, 'org.other.tar.gz', b'not an archive')
        (folder / 'android').symlink_to(outside, target_is_directory=True)
        (folder / 'saves/saves-99.tar.gz').symlink_to(extra)
        write(folder, 'saves/saves-88.tar.gz', b'not an archive')
        listed = folder / 'saves/saves-linux.tar.gz'
        moved = outside / listed.name
        listed.rename(moved)
        listed.symlink_to(moved)
        with patch.object(backup, '_sha256', wraps=backup._sha256) as digest:
            verified = backup.verify(result['name'])
        self.assertEqual([call.args[0].name for call in digest.call_args_list], ['saves-1234.tar.gz'])
        self.assertEqual(verified['coverage'], 'partial')
        self.assertEqual(verified['intact'], 1)
        self.assertNotIn('org.other', json.dumps(verified))
        self.assertIn('saves-88.tar.gz', json.dumps(verified['unknown']))

    def test_candidate_long_proton_id_is_reported_not_normalized(self):
        write(self.home, USER % '03000000001' + '/Documents/state', b'unhandled')
        result = backup.backup(kinds=['saves'])
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual(len(result['saved']), 2)
        verified = self.assert_verify_warning(result['name'])
        self.assertIn('03000000001', json.dumps(verified['unknown']))
        self.assertEqual(backup.list_backups()['backups'][0]['unknown'], verified['unknown'])
        self.assertFalse(list(self.store.rglob('*3000000001*')))

    def test_candidate_missing_at_staging_does_not_get_a_saved_row(self):
        def remove_archive(stage, percent):
            if stage == 'Writing the manifest':
                next(self.store.rglob('saves-linux.tar.gz')).unlink()

        result = backup.backup(remove_archive, ['saves'])
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual([row['id'] for row in result['saved']], ['saves:1234'])
        self.assert_verify_warning(result['name'])

    def test_android_archive_name_boundary_preserves_unrelated_saves(self):
        limit = 'org.' + 'a' * 196
        over = limit + 'a'
        for package in (limit, over):
            write(self.home, 'private/' + package + '/progress', b'progress')
        apps = [{'package': package, 'instance': android.instance_id(package)} for package in (limit, over)]
        with patch.object(android, 'list_apps', return_value=apps), \
                patch.object(android, 'backup_data', side_effect=self.android_backup) as copy:
            result = backup.backup(kinds=['saves', 'android'])
        self.assertNotIn('error', backup.list_backups()['backups'][0])
        self.assertEqual([call.args[0] for call in copy.call_args_list], [limit])
        self.assertEqual(result['skipped'][0]['id'], 'android:' + over)
        self.assert_verify_warning(result['name'])
        self.reset()
        with patch.object(android, 'list_apps', return_value=[]):
            restored = backup.restore(result['name'], ['saves:linux'], confirmed=True)
        self.assertEqual(restored['restored'][0]['written'], 1)
        self.assertEqual((self.home / '.config/unity3d/Company/LinuxGame/prefs').read_bytes(), b'prefs')

    def test_unreadable_staged_manifest_is_never_promoted(self):
        write_text = Path.write_text

        def corrupt(path, text, **kwargs):
            return write_text(path, '{' if path.name == 'manifest.json' else text, **kwargs)

        with patch.object(Path, 'write_text', corrupt), self.assertRaises(backup.BackupError):
            backup.backup(kinds=['saves'])
        self.assertEqual(list(self.store.iterdir()), [])

    def test_backup_writes_a_manifest_with_checksums(self):
        result = self.make()
        folder = backup.backup_path('2026-10-23-120000')  # resolved: macOS's temp folder is a link
        self.assertEqual(result['path'], str(folder))
        self.assertEqual(sorted(p.name for p in self.store.iterdir()), ['2026-10-23-120000'])  # no .partial left
        m = json.loads((folder / 'manifest.json').read_text())
        self.assertEqual(m['headset'], {'name': 'My Frame', 'build': '20260925.6191901', 'version': '0.4.1'})
        self.assertEqual([p['id'] for p in m['parts']],
                         ['saves:1234', 'saves:linux', 'settings:steam', 'settings:system', 'android:org.example.game'])
        for part in m['parts']:
            self.assertEqual(backup._sha256(folder / part['archive']), part['sha256'])
        saves = m['parts'][0]
        self.assertEqual(saves['archive'], 'saves/saves-1234.tar.gz')
        self.assertEqual(sum(f['bytes'] for f in saves['files']), saves['bytes'])
        self.assertEqual(saves['files'][0]['sha256'], __import__('hashlib').sha256(b'save one').hexdigest())
        self.assertEqual([s['id'] for s in m['skipped']], ['android:org.example.open'])
        with tarfile.open(folder / m['parts'][-1]['archive']) as tar:
            self.assertEqual(tar.extractfile('data/session.db').read(), b'synthetic-app-login')
        for part in m['parts'][:-1]:
            with tarfile.open(str(folder / part['archive'])) as tar:
                for member in tar:
                    self.assertFalse(remote.is_secret(member.name), member.name)
                    self.assertNotEqual(tar.extractfile(member).read(), b'SECRET', member.name)

    def test_a_failed_backup_leaves_nothing_behind(self):
        with patch.object(backup, 'inspect_archive', side_effect=backup.BackupError('cut off')), \
                patch.object(android, 'list_apps', return_value=[]):
            with self.assertRaises(backup.BackupError):
                backup.backup(kinds=['saves'])
        self.assertEqual(list(self.store.iterdir()), [])

    def test_backup_names_cannot_leave_the_folder(self):
        for name in ('../2026-10-23-120000', '2026-10-23-120000/..', '..', '/etc', 'C:\\x', '',
                     '2026-10-23-120000/../../x', '2026-10-23-12000', None, 5):
            with self.assertRaises(backup.BackupError, msg=repr(name)):
                backup.backup_path(name)
        self.assertEqual(backup.backup_path('2026-10-23-120000'), (self.store / '2026-10-23-120000').resolve())

    def test_manifest_entries_cannot_point_outside_the_backup(self):
        self.make()
        path = self.store / '2026-10-23-120000' / 'manifest.json'
        m = json.loads(path.read_text())
        for archive in ('../../secret.tar.gz', '/etc/passwd', 'saves/saves-5678.tar.gz'):
            m['parts'][0]['archive'] = archive
            path.write_text(json.dumps(m))
            with self.assertRaises(backup.BackupError, msg=archive):
                backup.read_manifest('2026-10-23-120000')

    def reset(self):
        """A factory reset: the home folder is empty again."""
        import shutil
        shutil.rmtree(str(self.home))
        self.home.mkdir()

    def test_restore_after_a_reset_skips_what_is_not_back_yet(self):
        self.make()
        self.reset()
        manifest(self.home, 1234, 'Test Game')
        (self.home / (USER % 1234)).mkdir(parents=True)  # started once
        with patch.object(android, 'list_apps', return_value=[]):
            plan = {p['id']: p for p in backup.restore_plan('2026-10-23-120000')['parts']}
            self.assertEqual(plan['saves:1234']['status'], 'ok')
            self.assertEqual(plan['settings:steam']['status'], 'no_account')
            self.assertEqual(plan['android:org.example.game']['status'], 'not_installed')
            with self.assertRaises(backup.BackupError):
                backup.restore('2026-10-23-120000', ['saves:1234'])  # not confirmed
            self.assertFalse((self.home / (USER % 1234) / 'AppData').exists())
            result = backup.restore('2026-10-23-120000', ['saves:1234', 'settings:steam', 'android:org.example.game'],
                                    confirmed=True)
        self.assertEqual([r['id'] for r in result['restored']], ['saves:1234'])
        self.assertEqual({s['id'] for s in result['skipped']}, {'settings:steam', 'android:org.example.game'})
        self.assertEqual((self.home / (USER % 1234) / 'AppData/Roaming/Studio/Game/save1.dat').read_bytes(), b'save one')

    def test_android_data_goes_back_through_the_existing_helper(self):
        self.make()
        apps = [{'package': 'org.example.game', 'label': 'Game', 'running': False,
                 'instance': android.instance_id('org.example.game')}]
        with patch.object(android, 'list_apps', return_value=apps), \
                patch.object(android, 'restore_data', return_value={'previous': 'fixture-previous'}) as restore:
            result = backup.restore('2026-10-23-120000', ['android:org.example.game'], confirmed=True)
        restore.assert_called_once_with('org.example.game', str(backup.backup_path('2026-10-23-120000') /
                                                                 'android' / 'org.example.game.tar.gz'))
        self.assertEqual(len(result['restored']), 1)
        apps[0]['running'] = True
        with patch.object(android, 'list_apps', return_value=apps), patch.object(android, 'restore_data') as restore:
            result = backup.restore('2026-10-23-120000', ['android:org.example.game'], confirmed=True)
        restore.assert_not_called()
        self.assertEqual(result['skipped'][0]['reason'], 'Close the app first')

    def test_a_damaged_archive_is_skipped(self):
        self.make()
        with open(str(self.store / '2026-10-23-120000/saves/saves-1234.tar.gz'), 'ab') as f:
            f.write(b'tampered')
        with patch.object(android, 'list_apps', return_value=[]):
            verified = backup.verify('2026-10-23-120000')
            self.assertEqual(verified['intact'], 4)
            self.assertEqual(verified['parts'][0]['status'], 'damaged')
            self.assertEqual(verified['parts'][1]['status'], 'intact')
            result = backup.restore('2026-10-23-120000', ['saves:1234'], confirmed=True)
        self.assertEqual(result['restored'], [])
        self.assertIn('checksum', result['skipped'][0]['reason'])

    def test_manifest_inventory_mismatch_cannot_be_restored(self):
        result = backup.backup(kinds=['saves'])
        path = Path(result['path']) / 'manifest.json'
        data = json.loads(path.read_text())
        data['parts'][0]['files'] = ['not-a-dict', {'no_path': 1}, {'path': 'a/b.dat'}]
        path.write_text(json.dumps(data))
        self.assertEqual(backup.verify(result['name'])['parts'][0]['status'], 'damaged')
        restored = backup.restore(result['name'], ['saves:1234'], confirmed=True)
        self.assertEqual(restored['restored'], [])

    def test_damaged_part_during_copy_does_not_discard_another_game(self):
        run = fake_ssh(self.home, self.release)

        def damage(command, **kwargs):
            if shlex.split(command)[-2:] == ['pack', 'saves:linux']:
                kwargs['dst'].write(b'not a gzip archive')
                return
            return run(command, **kwargs)

        with patch.object(backup, '_ssh', side_effect=damage):
            result = backup.backup(kinds=['saves'])
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual(result['skipped'][0]['id'], 'saves:linux')
        self.assertEqual([path.name for path in self.store.rglob('*.tar.gz')], ['saves-1234.tar.gz'])

    def test_changed_size_is_unknown_after_reopening(self):
        run = fake_ssh(self.home, self.release)

        def change(command, **kwargs):
            if shlex.split(command)[-2:] == ['pack', 'saves:linux']:
                write(self.home, '.config/unity3d/Company/LinuxGame/prefs', b'changed')
            return run(command, **kwargs)

        with patch.object(backup, '_ssh', side_effect=change):
            backup.backup(kinds=['saves'])
        receipt = backup.list_backups()['backups'][0]
        self.assertEqual(receipt['coverage'], 'partial')
        self.assertEqual(receipt['unknown'][0]['path'], '.config/unity3d/Company/LinuxGame/prefs')

    def test_review_rejects_changed_contents_or_replacement_set_before_any_writes(self):
        name = backup.backup(kinds=['saves'])['name']
        root = self.home / (USER % 1234)
        one = root / 'AppData/Roaming/Studio/Game/save1.dat'
        two = root / 'Documents/My Games/Game/profile.sav'
        other = self.home / '.config/unity3d/Company/LinuxGame/prefs'
        one.write_bytes(b'current!')
        other.write_bytes(b'untouched')
        review = {}
        plan = backup.restore_plan(name, review=review)
        row = next(row for row in plan['parts'] if row['id'] == 'saves:1234')
        self.assertEqual((row['replace'], row['new'], row['held']), (1, 0, {'same': 1}))
        ids = ['saves:linux', 'saves:1234']
        for first, second in ((b'CURRENT!', b'profile'), (b'save one', b'PROFILE'), (None, b'profile')):
            with self.subTest(first=first, second=second):
                if first is None:
                    one.unlink()
                else:
                    one.write_bytes(first)
                two.write_bytes(second)
                with self.assertRaisesRegex(backup.BackupError, 'Review again'):
                    backup.restore(name, ids, True, reviewed=review)
                self.assertEqual(one.read_bytes() if one.exists() else None, first)
                self.assertEqual(two.read_bytes(), second)
                self.assertEqual(other.read_bytes(), b'untouched')
                self.assertFalse((self.home / remote.PREVIOUS).exists())
        # A new review accepts the changed set. Unselected edits do not block it.
        fresh = {}
        backup.restore_plan(name, review=fresh)
        other.write_bytes(b'untouched too')
        result = backup.restore(name, ids[1:], True, reviewed=fresh)
        self.assertEqual((result['restored'][0]['written'], result['restored'][0]['replaced']), (1, 0))
        self.assertEqual((one.read_bytes(), other.read_bytes()), (b'save one', b'untouched too'))

    def test_review_rejects_valid_replacement_archive_and_stale_connection(self):
        name = backup.backup(kinds=['saves'])['name']
        target = write(self.home, '.config/unity3d/Company/LinuxGame/prefs', b'current')
        ids = ['saves:linux']
        review = {}
        backup.restore_plan(name, review=review)
        with self.assertRaisesRegex(backup.BackupError, 'connection changed'):
            backup.restore(name, ids, True, reviewed=review, connected=lambda: False)
        path, receipt = backup.read_manifest(name)
        part = next(row for row in receipt['parts'] if row['id'] == ids[0])
        archive = path / part['archive']
        with tarfile.open(archive, 'w:gz') as tar:
            member = tarfile.TarInfo(part['files'][0]['path'])
            member.size = 5
            tar.addfile(member, io.BytesIO(b'other'))
        part.update(files=backup.inspect_archive(archive), sha256=backup._sha256(archive))
        (path / 'manifest.json').write_text(json.dumps(receipt))
        with self.assertRaisesRegex(backup.BackupError, 'Review again'):
            backup.restore(name, ids, True, reviewed=review)
        self.assertEqual(target.read_bytes(), b'current')
        self.assertFalse((self.home / remote.PREVIOUS).exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Runs the stopped-app helper locally')
    def test_private_folder_rechecked_under_the_package_lock(self):
        package = 'org.example.game'
        instance = android.instance_id(package)
        part = 'android:' + package
        name, _, _ = self.android_receipt()
        meta = self.app_metadata(package)
        internal = self.home / android.COMPAT / str(instance) / 'internal'
        target = write(internal, package + '/session.db', b'live')
        previous = write(internal, '.' + package + '.before-restore-1/session.db', b'previous')
        with patch.object(android.frame_host, 'run_ssh', side_effect=self.app_transport):
            review = {}
            plan = backup.restore_plan(name, review=review)
            self.assertEqual(plan['parts'][0]['status'], 'ok')
            self.assertNotIn('session.db', json.dumps(plan))
            for change in ('contents', 'launcher'):
                def during(*args):
                    if change == 'contents':
                        target.write_bytes(b'later')
                    else:
                        meta.with_name('instance.id').write_text(str(instance + 1))
                result = backup.restore(name, [part], True, during, reviewed=review)
                self.assertFalse(result['restored'])
                self.assertEqual(target.read_bytes(), b'later' if change == 'contents' else b'live')
                self.assertEqual(previous.read_bytes(), b'previous')
                self.assertFalse(list(internal.glob('.frame-restore-*')))
                target.write_bytes(b'live')
            self.app_metadata(package)
            result = backup.restore(name, [part], True, reviewed=review)
            self.assertEqual(target.read_bytes(), b'synthetic-app-login')
            self.assertEqual((Path(result['restored'][0]['previous']) / 'session.db').read_bytes(), b'live')
            same = {}
            self.assertEqual(backup.restore_plan(name, review=same)['parts'][0]['status'], 'same')
            self.assertNotIn(part, same)

    def test_no_op_is_not_reported_as_a_restore(self):
        name = backup.backup(kinds=['saves'])['name']
        result = backup.restore(name, ['saves:linux'], confirmed=True)
        self.assertEqual(result['restored'], [])
        self.assertIn('identical', result['skipped'][0]['reason'])

    def test_list_backups(self):
        self.make()
        (self.store / '.2026-10-23-130000.partial').mkdir()
        (self.store / 'notes').mkdir()
        listed = backup.list_backups()['backups']
        self.assertEqual([b['name'] for b in listed], ['2026-10-23-120000'])
        self.assertEqual(listed[0]['build'], '20260925.6191901')

    def test_restore_plan_and_restore_survive_android_unavailable_and_deduplicate_ids(self):
        self.make()
        self.reset()
        manifest(self.home, 1234, 'Test Game')
        (self.home / (USER % 1234)).mkdir(parents=True)
        with patch.object(android, 'list_apps', side_effect=android.FrameError('Android container is not running')):
            plan = {p['id']: p for p in backup.restore_plan('2026-10-23-120000')['parts']}
            self.assertEqual(plan['saves:1234']['status'], 'ok')
            self.assertEqual(plan['android:org.example.game']['status'], 'unavailable')
            self.assertEqual(plan['android:org.example.game']['reason'], 'Android container is not running')
            result = backup.restore(
                '2026-10-23-120000',
                ['saves:1234', 'saves:1234', 'android:org.example.game'],
                confirmed=True,
            )
        self.assertEqual([r['id'] for r in result['restored']], ['saves:1234'])
        self.assertEqual(len(result['skipped']), 1)
        self.assertEqual(result['skipped'][0]['id'], 'android:org.example.game')
        self.assertEqual(result['skipped'][0]['reason'], 'Android container is not running')
        self.assertEqual((self.home / (USER % 1234) / 'AppData/Roaming/Studio/Game/save1.dat').read_bytes(), b'save one')

    def test_failed_android_backup_removes_partial_archive_from_completed_backup(self):
        def partial_then_fail(pkg, dest):
            Path(dest).write_bytes(b'partial-android-data')
            raise android.FrameError('adb stream cut off')

        with patch.object(backup.time, 'strftime', return_value='2026-10-23-120001'), \
                patch.object(android, 'list_apps',
                             return_value=[{'package': 'org.example.broken', 'label': 'Broken', 'running': False,
                                            'instance': android.instance_id('org.example.broken')}]), \
                patch.object(android, 'backup_data', side_effect=partial_then_fail):
            result = backup.backup(kinds=['saves', 'android'])
        folder = Path(result['path'])
        self.assertFalse((folder / 'android' / 'org.example.broken.tar.gz').exists())
        self.assertEqual([s['id'] for s in result['skipped']], ['android:org.example.broken'])

    def test_text_io_uses_utf8_encoding(self):
        orig_read = Path.read_text
        orig_write = Path.write_text
        seen = []

        def tracked_read(path_self, *args, **kwargs):
            if path_self == backup.REMOTE or path_self.name == 'manifest.json':
                seen.append(('read', path_self.name, kwargs.get('encoding')))
            return orig_read(path_self, *args, **kwargs)

        def tracked_write(path_self, *args, **kwargs):
            if path_self.name == 'manifest.json':
                seen.append(('write', path_self.name, kwargs.get('encoding')))
            return orig_write(path_self, *args, **kwargs)

        with patch.object(Path, 'read_text', tracked_read), patch.object(Path, 'write_text', tracked_write):
            backup.remote_command('plan')
            self.make()
            backup.read_manifest('2026-10-23-120000')
        self.assertTrue(any(op == 'read' and name == 'frame_backup_remote.py' for op, name, _ in seen))
        self.assertTrue(any(op == 'write' and name == 'manifest.json' for op, name, _ in seen))
        self.assertTrue(any(op == 'read' and name == 'manifest.json' for op, name, _ in seen))
        for op, name, enc in seen:
            self.assertEqual(enc, 'utf-8', (op, name, enc))

    def test_remote_json_rejects_non_dict_payloads(self):
        for payload in (b'[]', b'"ok"', b'123', b'null', b'true'):
            with patch.object(backup, '_ssh', return_value=payload):
                with self.assertRaisesRegex(backup.BackupError, 'unexpected answer'):
                    backup.remote_json('plan')

    def test_inspect_archive_guards_control_chars_none_stream_and_zlib_error(self):
        for bad_name in ('dir/bad\x01name.dat', 'dir/bad\nname.dat', 'dir/bad\x7fname.dat'):
            archive = self.store / 'ctrl.tar.gz'
            archive.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(str(archive), 'w:gz') as tar:
                info = tarfile.TarInfo(bad_name)
                info.size = 2
                tar.addfile(info, io.BytesIO(b'hi'))
            with self.assertRaisesRegex(backup.BackupError, 'unsafe entry'):
                backup.inspect_archive(archive)

        good = self.store / 'good.tar.gz'
        with tarfile.open(str(good), 'w:gz') as tar:
            info = tarfile.TarInfo('a/b.dat')
            info.size = 4
            tar.addfile(info, io.BytesIO(b'data'))

        with patch.object(tarfile.TarFile, 'extractfile', return_value=None):
            with self.assertRaisesRegex(backup.BackupError, 'could not read'):
                backup.inspect_archive(good)

        class ExplodingStream(io.BytesIO):
            def read(self, *args, **kwargs):
                raise zlib.error('corrupt deflate stream')

        with patch.object(tarfile.TarFile, 'extractfile', return_value=ExplodingStream(b'data')):
            with self.assertRaisesRegex(backup.BackupError, 'could not read'):
                backup.inspect_archive(good)

        closed = []
        orig_extract = tarfile.TarFile.extractfile

        class TrackedStream:
            def __init__(self, inner):
                self._inner = inner

            def read(self, n=-1):
                return self._inner.read(n)

            def close(self):
                closed.append(True)
                self._inner.close()

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        with patch.object(tarfile.TarFile, 'extractfile',
                          side_effect=lambda tf, m: TrackedStream(orig_extract(tf, m)),
                          autospec=True):
            files = backup.inspect_archive(good)
        self.assertEqual(len(files), 1)
        self.assertEqual(closed, [True])

    def test_read_manifest_rejects_bool_format_and_missing_or_mismatched_kind(self):
        self.make()
        path = self.store / '2026-10-23-120000' / 'manifest.json'
        original = json.loads(path.read_text(encoding='utf-8'))

        bool_fmt = dict(original, format=True)
        path.write_text(json.dumps(bool_fmt), encoding='utf-8')
        with self.assertRaises(backup.BackupError):
            backup.read_manifest('2026-10-23-120000')

        missing_kind = json.loads(json.dumps(original))
        del missing_kind['parts'][0]['kind']
        path.write_text(json.dumps(missing_kind), encoding='utf-8')
        with self.assertRaises(backup.BackupError):
            backup.read_manifest('2026-10-23-120000')

        wrong_kind = json.loads(json.dumps(original))
        wrong_kind['parts'][0]['kind'] = 'android'
        path.write_text(json.dumps(wrong_kind), encoding='utf-8')
        with self.assertRaises(backup.BackupError):
            backup.read_manifest('2026-10-23-120000')

    def test_list_backups_restore_plan_and_restore_tolerate_malformed_optional_fields(self):
        self.make()
        path = self.store / '2026-10-23-120000' / 'manifest.json'
        m = json.loads(path.read_text(encoding='utf-8'))
        m['headset'] = 'not-a-dict'
        m['parts'] = [m['parts'][0], m['parts'][1]]
        m['parts'][0]['archive_bytes'] = 'bad'
        m['parts'][0]['label'] = None
        m['parts'][1]['archive_bytes'] = True
        path.write_text(json.dumps(m), encoding='utf-8')

        listed = backup.list_backups()['backups']
        self.assertEqual(len(listed), 1)
        self.assertIsNone(listed[0]['build'])
        self.assertIsNone(listed[0]['headset'])
        self.assertEqual(listed[0]['bytes'], 0)

        seen_check = {}

        def fake_remote_json(cmd, *args, src=None, timeout=120):
            if cmd == 'check':
                seen_check['payload'] = json.loads(src.decode('utf-8'))
                return {'parts': ['bogus', {'id': 'saves:1234', 'status': 'ok', 'replace': 1, 'new': 0, 'held': {}}]}
            return {'written': 1}

        stages = []
        with patch.object(backup, 'remote_json', side_effect=fake_remote_json):
            plan = backup.restore_plan('2026-10-23-120000')
            self.assertEqual(seen_check['payload']['parts'][0]['files'], [row['path'] for row in m['parts'][0]['files']])
            self.assertEqual(plan['parts'][0]['status'], 'ok')
            result = backup.restore('2026-10-23-120000', ['saves:1234'], confirmed=True,
                                    report=lambda stage, pct=None: stages.append(stage))
        self.assertEqual(stages, ['Restoring saves:1234'])
        self.assertEqual(result['restored'][0]['label'], 'saves:1234')

        with patch.object(backup, 'restore_plan',
                          return_value={'parts': [{'id': 'saves:1234', 'kind': 'saves', 'label': None, 'status': 'ok'}]}), \
                patch('builtins.open', side_effect=OSError('vanished')):
            result = backup.restore('2026-10-23-120000', ['saves:1234'], confirmed=True)
        self.assertEqual(result['restored'], [])
        self.assertEqual(result['skipped'][0]['id'], 'saves:1234')
        self.assertIn('vanished', result['skipped'][0]['reason'])

    def test_backup_guards_invalid_kinds_and_existing_staging_dir(self):
        for bad_kinds in (None, 123, 'saves', True):
            with self.assertRaisesRegex(backup.BackupError, 'choose something'):
                backup.backup(kinds=bad_kinds)

        self.store.mkdir(parents=True, exist_ok=True)
        existing_staging = self.store / '.2026-10-23-120000.partial'
        existing_staging.mkdir()
        sentinel = existing_staging / 'keep.txt'
        sentinel.write_text('keep', encoding='utf-8')
        with patch.object(backup.time, 'strftime', return_value='2026-10-23-120000'), \
                patch.object(android, 'list_apps', return_value=[]):
            with self.assertRaisesRegex(backup.BackupError, 'try again'):
                backup.backup(kinds=['saves'])
        self.assertTrue(sentinel.exists())


class Ssh(unittest.TestCase):
    def test_bytes_go_as_input_and_files_as_stdin(self):
        done = subprocess.CompletedProcess([], 0, b'{}', b'')
        with patch.object(backup.frame_host, 'run_ssh', return_value=done) as run:
            backup._ssh('true', src=b'{"parts": []}')
            self.assertEqual(run.call_args.kwargs['input'], b'{"parts": []}')
            self.assertNotIn('stdin', run.call_args.kwargs)
            with tempfile.TemporaryFile() as f:
                backup._ssh('true', src=f)
                self.assertIs(run.call_args.kwargs['stdin'], f)
            backup._ssh('true')
            self.assertIs(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(run.call_args.args[0][-1], 'true')
        with patch.object(backup.frame_host, 'run_ssh',
                          return_value=subprocess.CompletedProcess([], 1, b'', b'Permission denied')):
            with self.assertRaisesRegex(backup.BackupError, 'Permission denied'):
                backup._ssh('true')


class GameMode(unittest.TestCase):
    def test_command_is_only_ever_the_session_switch(self):
        self.assertEqual(backup.session_command('steamosctl'), 'steamosctl switch-to-game-mode')
        self.assertEqual(backup.session_command('steamos-session-select'), 'steamos-session-select gamescope')
        self.assertEqual(backup.session_command('holo-session-select'), 'holo-session-select gamescope')
        for bad in (None, '', 'rm -rf ~', '/tmp/steamos-session-select', 'steamos-session-select; reboot',
                    'steamosctl switch-to-desktop-mode', 'steamosctl; reboot'):
            with self.assertRaises(backup.BackupError):
                backup.session_command(bad)

    def test_switch_needs_confirmation_and_desktop_mode(self):
        with patch.object(backup, '_ssh') as ssh:
            with self.assertRaises(backup.BackupError):
                backup.return_to_game_mode()
            ssh.assert_not_called()
        with patch.object(backup, 'session_status', return_value={'mode': 'game', 'selector': 'steamos-session-select'}), \
                patch.object(backup, '_ssh') as ssh:
            self.assertFalse(backup.return_to_game_mode(confirmed=True)['switched'])
            ssh.assert_not_called()
        with patch.object(backup, 'session_status', return_value={'mode': 'unknown', 'selector': 'steamos-session-select'}), \
                patch.object(backup, '_ssh') as ssh:
            with self.assertRaisesRegex(backup.BackupError, 'nothing was changed'):
                backup.return_to_game_mode(confirmed=True)
            ssh.assert_not_called()
        with patch.object(backup, 'session_status', return_value={'mode': 'desktop', 'selector': 'steamos-session-select'}), \
                patch.object(backup, '_ssh') as ssh:
            self.assertTrue(backup.return_to_game_mode(confirmed=True)['switched'])
            ssh.assert_called_once_with('steamos-session-select gamescope', timeout=60)
            ssh.side_effect = backup.BackupError('the headset took too long to answer')  # the session restarted
            self.assertTrue(backup.return_to_game_mode(confirmed=True)['switched'])
            ssh.side_effect = backup.BackupError('Interactive authentication required')
            with self.assertRaisesRegex(backup.BackupError, 'manual steps'):
                backup.return_to_game_mode(confirmed=True)
        with patch.object(backup, 'session_status', return_value={'mode': 'desktop', 'selector': None}), \
                patch.object(backup, '_ssh') as ssh:
            with self.assertRaises(backup.BackupError):
                backup.return_to_game_mode(confirmed=True)
            ssh.assert_not_called()


class Endpoint(unittest.TestCase):
    def test_review_without_backup_name_is_rejected(self):
        with patch.object(server, 'LINK') as link, \
                patch.object(server, 'agent_target', return_value={'id': 'frame-a'}):
            link.status_route.return_value = True
            with self.assertRaisesRegex(server.Failure, 'not a backup name') as error:
                server.backup_action({'action': 'plan', 'attempt': 'connected'})
            self.assertEqual(error.exception.status, 400)

    def test_omitted_kinds_use_only_saves_and_settings(self):
        with patch.object(server, 'agent_target', return_value={'name': 'Fixture'}), \
                patch.object(server, 'ensure_master'), \
                patch.object(server, 'start_job', side_effect=lambda label, work, progress: work(None)), \
                patch.object(backup, 'backup') as copy:
            server.backup_action({'action': 'backup'})
        self.assertEqual(copy.call_args.args[1], ['saves', 'settings'])

    def test_review_binds_attempt_source_and_selected_apps_without_crossing_tabs(self):
        name = '2026-10-23-120000'
        ids = ['saves:linux', 'android:org.demo.one', 'android:org.demo.two']
        request = dict(action='plan', name=name, attempt='connected')
        submit = dict(action='restore', name=name, parts=ids, confirm=True, privateParts=ids[1:])

        def planned(name, review):
            review.update(dict.fromkeys(ids, ('source', 'snapshot')))
            return dict(name=name, parts=[])

        def refused(body, status=409):
            with self.assertRaises(server.Failure) as caught:
                server.backup_action(body)
            self.assertEqual(caught.exception.status, status)

        with patch.object(server, 'LINK') as link, patch.object(server, 'ensure_master'), \
                patch.object(server, 'agent_target', return_value={'id': 'frame-a'}) as target, \
                patch.object(backup, 'restore_plan', side_effect=planned), \
                patch.object(server, 'start_job', side_effect=lambda label, work, progress: work(None)), \
                patch.object(backup, 'restore', return_value={'message': 'restored'}) as restore:
            attempt = 'connected'
            link.status_route.side_effect = lambda device, key: device == 'frame-a' and key == attempt
            refused(submit)
            refused(dict(request, attempt='earlier'))
            first, second, third, fourth, fifth = [server.backup_action(request)['review'] for _ in range(5)]
            refused(dict(submit, name='2026-10-23-120001', review=third))
            refused(dict(submit, parts=['saves:222'], privateParts=[], review=fourth))
            target.return_value = {'id': 'frame-b'}
            refused(dict(submit, review=fifth))
            target.return_value = {'id': 'frame-a'}
            for consent in (None, False, True, [], ids[1:2], ids[2:], ids[1:]*2, ['android:org.demo.other']):
                refused(dict(submit, review=first, privateParts=consent), 400)
            refused(dict(submit, parts=ids+ids[1:], privateParts=ids[1:]*2, review=first), 400)
            restore.assert_not_called()
            self.assertEqual(server.backup_action(dict(submit, review=first))['message'], 'restored')
            refused(dict(submit, review=first))
            attempt = 'reconnected'
            refused(dict(submit, review=second))
            restore.assert_called_once()
            self.assertEqual(restore.call_args.args[1], ids)
            self.assertEqual(set(restore.call_args.kwargs['reviewed']), set(ids))

    def test_restore_and_repair_stop_if_the_connection_changes_before_dispatch(self):
        body = dict(action='plan', name='2026-10-23-120000', attempt='before')
        with patch.object(server, 'LINK') as link, patch.object(server, 'agent_target', return_value={'id': 'a'}), \
                patch.object(server, 'ensure_master'), patch.object(backup, '_ssh') as ssh, \
                patch.object(backup, 'restore_plan', side_effect=lambda name, review: review.update({'saves:linux': 1}) or {}), \
                patch.object(server, 'start_job', side_effect=lambda label, work, progress: work), \
                patch.object(backup, 'restore') as restore:
            link.status_route.return_value = ('frame-a', ())
            token = server.backup_action(body)['review']
            work = server.backup_action(dict(body, action='restore', parts=['saves:linux'], confirm=True, review=token))
            link.status_route.return_value = None
            with self.assertRaises(server.Failure):
                work(None)
            restore.assert_not_called()
            link.status_route.side_effect = [('frame-a', ()), None]
            with patch.object(backup, 'session_status', return_value={'mode': 'desktop', 'selector': 'steamosctl'}):
                with self.assertRaises(server.Failure):
                    server.backup_action(dict(action='gamemode', attempt='before', confirm=True))
            ssh.assert_not_called()

    def test_guards_run_before_the_headset(self):
        with patch.object(backup, '_ssh') as ssh, patch.object(server, 'start_job') as job:
            for body in ({'action': 'plan', 'name': '../x'}, {'action': 'open', 'name': '..'},
                         {'action': 'verify', 'name': '../x'}, {'action': 'backup', 'kinds': ['android']},
                         {'action': 'backup', 'kinds': ['android'], 'includePrivateAndroid': 1},
                         {'action': 'restore', 'name': '2026-10-23-120000', 'parts': ['saves:1234']},
                         {'action': 'restore', 'name': '2026-10-23-120000', 'parts': ['saves:x'], 'confirm': True},
                         {'action': 'gamemode'}, {'action': 'backup', 'kinds': ['ssh-keys']}, {'action': 'nope'}):
                with self.assertRaises(server.Failure, msg=body) as caught:
                    server.backup_action(body)
                self.assertEqual(caught.exception.status, 400)
            ssh.assert_not_called()
            job.assert_not_called()
            with patch.object(server, 'LOCAL', True):
                with self.assertRaises(server.Failure):
                    server.backup_action({'action': 'list'})


class Hardening(unittest.TestCase):
    def test_ascii_only_backup_names_parts_and_remote_ids(self):
        with self.assertRaises(backup.BackupError):
            backup.backup_path('٢٠٢٦-١٠-٢٣-١٢٠٠٠٠')
        self.assertIsNone(backup.PART.fullmatch('saves:١٢٣٤'))
        self.assertIsNone(backup.PART.fullmatch('android:com.example.ü'))
        self.assertIsNone(remote.part_roots('saves:١٢٣٤'))
        self.assertEqual(
            remote.restore_roots('settings:steam', f'{remote.STEAM}/userdata/١٢٣/241100/remote/controller_config/a.vdf'),
            (),
        )
        with self.assertRaisesRegex(ValueError, 'bad restore stamp'):
            remote.restore('saves:linux', '٢٠٢٦١٠٢٣-١٢٠٠٠٠', io.BytesIO())

    def test_backup_handles_non_list_skipped_and_invalid_android_package_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / 'backups'
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:gz') as tar:
                info = tarfile.TarInfo('.config/unity3d/Game/save.dat')
                info.size = 4
                tar.addfile(info, io.BytesIO(b'data'))
            archive_bytes = buf.getvalue()

            def fake_remote_json(cmd, *args, **kwargs):
                return {'build': '1', 'version': '1', 'parts': [
                    {'id': 'saves:linux', 'kind': 'saves', 'label': 'Linux', 'skipped': None}
                ]}

            def fake_ssh_pack(command, src=None, dst=None, timeout=1800):
                dst.write(archive_bytes)
                return None

            with patch.dict(os.environ, FRAME_BACKUP_DIR=str(store)), \
                    patch.object(backup, 'remote_json', side_effect=fake_remote_json), \
                    patch.object(backup, '_ssh', side_effect=fake_ssh_pack), \
                    patch.object(android, 'list_apps', return_value=[
                        {'package': '../evil', 'label': 'Bad', 'running': False}
                    ]), \
                    patch.object(backup.time, 'strftime', side_effect=lambda f: '2026-10-23-120001' if f == '%Y-%m-%d-%H%M%S' else '2026-10-23T12:00:01+0000'):
                res = backup.backup(kinds=('saves', 'android'))
                _, manifest_data = backup.read_manifest('2026-10-23-120001')
            self.assertEqual(res['parts'], 1)
            self.assertTrue(any(s['id'] == 'android:../evil' for s in res['skipped']))
            self.assertEqual([p['id'] for p in manifest_data['parts']], ['saves:linux'])

    def test_restore_plan_ignores_unhashable_remote_id_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / 'backups'
            folder = store / '2026-10-23-120002'
            (folder / 'saves').mkdir(parents=True)
            archive = folder / 'saves' / 'saves-linux.tar.gz'
            with tarfile.open(archive, 'w:gz') as tar:
                info = tarfile.TarInfo('.config/unity3d/Game/save.dat')
                info.size = 4
                tar.addfile(info, io.BytesIO(b'data'))
            manifest_data = {
                'format': backup.FORMAT,
                'parts': [{
                    'id': 'saves:linux', 'kind': 'saves', 'label': 'Linux',
                    'archive': 'saves/saves-linux.tar.gz', 'sha256': backup._sha256(archive),
                    'files': backup.inspect_archive(archive),
                }],
            }
            (folder / 'manifest.json').write_text(json.dumps(manifest_data), encoding='utf-8')
            with patch.dict(os.environ, FRAME_BACKUP_DIR=str(store)), \
                    patch.object(backup, 'remote_json', return_value={'parts': [
                        {'id': ['bad'], 'status': 'ok'},
                        {'id': 'saves:linux', 'status': ['bad']},
                    ]}):
                plan = backup.restore_plan('2026-10-23-120002')
            self.assertEqual(plan['parts'][0]['status'], 'unknown')

    def test_remote_restore_bounds_spool_and_tolerates_overflow_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with patch.object(remote, 'HOME', home), patch.object(remote, 'MAX_PART', 64):
                with self.assertRaisesRegex(ValueError, 'too big'):
                    remote.restore('saves:linux', '20261023-120000', io.BytesIO(b'x' * 128))
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:gz') as tar:
                info = tarfile.TarInfo('.config/unity3d/Game/save.dat')
                info.size = 4
                tar.addfile(info, io.BytesIO(b'data'))
            buf.seek(0)
            with patch.object(remote, 'HOME', home), \
                    patch.object(remote.os, 'utime', side_effect=OverflowError('mtime too large')):
                res = remote.restore('saves:linux', '20261023-120000', buf)
            self.assertEqual(res['written'], 1)
            self.assertEqual((home / '.config/unity3d/Game/save.dat').read_bytes(), b'data')

    def test_remote_running_passes_timeout_and_handles_timeout_expired(self):
        with patch.object(remote.subprocess, 'call', side_effect=subprocess.TimeoutExpired(['pgrep'], 5)) as call:
            self.assertFalse(remote._running('gamescope'))
        self.assertEqual(call.call_args.kwargs.get('timeout'), 5)

    def test_remote_transport_uses_stdin_when_free_and_compressed_bootstrap_with_payload(self):
        calls = []

        def fake(command, src=None, dst=None, timeout=1800):
            calls.append((command, src))
            return b'{"ok": true}'

        with patch.object(backup, '_ssh', side_effect=fake):
            self.assertEqual(backup.remote_json('plan'), {'ok': True})
            self.assertEqual(backup.remote_json('session'), {'ok': True})
            self.assertEqual(backup.remote_json('check', src=b'{"parts": []}'), {'ok': True})
            self.assertEqual(backup.remote_json('restore', 'saves:1234', '20261207-120000', src=io.BytesIO(b'tar')),
                             {'ok': True})

        self.assertEqual(shlex.split(calls[0][0]), ['python3', '-', 'plan'])
        self.assertIn(b'def plan():', calls[0][1])
        self.assertEqual(shlex.split(calls[1][0]), ['python3', '-', 'session'])
        self.assertIn(b'def session():', calls[1][1])

        check_argv = shlex.split(calls[2][0])
        self.assertEqual(check_argv[:2], ['python3', '-c'])
        self.assertEqual(check_argv[3:], ['check'])
        self.assertIn('zlib.decompress', check_argv[2])
        self.assertEqual(calls[2][1], b'{"parts": []}')
        self.assertLess(len(calls[2][0]), 16384)

        restore_argv = shlex.split(calls[3][0])
        self.assertEqual(restore_argv[:2], ['python3', '-c'])
        self.assertEqual(restore_argv[3:], ['restore', 'saves:1234', '20261207-120000'])
        self.assertIn('zlib.decompress', restore_argv[2])
        self.assertLess(len(calls[3][0]), 16384)


if __name__ == '__main__':
    unittest.main()
