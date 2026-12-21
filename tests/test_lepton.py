"""Exercise the shipped launcher and the evidence required for a Steam launch."""
import sandbox  # noqa: F401
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from apk_fixtures import apk, manifest
import frame_android as android
import frame_catalog
import frame_status
import server

PKG = 'org.example.launchcheck'


@unittest.skipUnless(sys.platform.startswith('linux'), 'Frame shell commands')
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.apps = self.home / '.local/share/Steam/steamapps'
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        podman = self.bin / 'podman'
        podman.write_text('#!/bin/sh\nexit 0\n')
        podman.chmod(0o755)
        self.env = dict(os.environ, HOME=tmp.name, PATH=str(self.bin))

        def ssh(cmd, input=None, **kw):
            return subprocess.run(['/bin/sh', '-c', cmd], cwd=self.home, input=input, check=True,
                                  env=dict(self.env, PATH=str(self.bin) + ':/usr/bin:/bin'),
                                  text=True, capture_output=True, **kw).stdout
        remote = patch.object(android, 'ssh', side_effect=ssh)
        remote.start()
        self.addCleanup(remote.stop)

    def runtime(self, api):
        release, appid, folder = (11, 3029110, 'Lepton') if api == 30 else (14, 5181730, 'Lepton 14')
        root = self.apps / 'common' / folder
        prop = root / 'images/rootfs/system/build.prop'
        prop.parent.mkdir(parents=True, exist_ok=True)
        prop.write_text(f'ro.build.version.sdk={api}\nro.build.version.release={release}\n'
                        'ro.product.cpu.abilist=arm64-v8a\nro.build.id=TEST\n')
        (self.apps / f'appmanifest_{appid}.acf').write_text(
            f'"appid" "{appid}"\n"StateFlags" "4"\n"installdir" "{folder}"\n')
        exe = root / 'lepton'
        exe.write_text('''#!/bin/bash
set -eu
[[ "$PATH" == *"/usr/bin"* && "$1" == waitforexitandrun && "$2" == -- ]]
[[ "$3" == "$STEAM_COMPAT_INSTALL_PATH/app.apk" && -s "$3" ]]
[[ "$3" == "$HOME"/.local/share/Steam/steamapps/compatdata/*/frame-apk.*/app.apk ]]
[[ ! -e "$STEAM_COMPAT_INSTALL_PATH/lepton-show-flatscreen" ]]
echo "$0" > "$HOME/called"
''')
        exe.chmod(0o755)
        return prop

    def test_status_excludes_lepton_manifests_even_without_a_name(self):
        self.runtime(30)
        self.runtime(34)
        with (self.apps / 'appmanifest_5181730.acf').open('a') as f:
            f.write('"name" "Lepton 14"\n')
        (self.apps / 'appmanifest_3056000.acf').write_text('"appid" "3056000"\n')
        (self.apps / 'appmanifest_123.acf').write_text('"appid" "123"\n"name" "Lepton Quest"\n')
        (self.apps / 'appmanifest_456.acf').write_text('"appid" "456"\n')
        with patch.object(frame_status, 'STEAM', str(self.apps.parent)):
            self.assertEqual([g['name'] for g in frame_status.games()], ['456', 'Lepton Quest'])

    def test_exact_image_required_before_copy_and_again_at_launch(self):
        self.runtime(30)
        src = self.home / 'game.apk'
        src.write_bytes(apk({'AndroidManifest.xml': manifest(PKG, 0, 0, 32)}))
        with patch.object(android, '_copy') as copy:
            with self.assertRaisesRegex(android.FrameError, 'API 32.*Lepton 14 download missing'):
                android.install(str(src))
            props = self.runtime(34)
            correct = props.read_text()
            for bad in ('sdk=34', 'release=14', 'arm64-v8a'):
                props.write_text(correct.replace(bad, 'wrong'))
                with self.assertRaisesRegex(android.FrameError, 'unavailable'):
                    android.install(str(src))
            copy.assert_not_called()
        props.write_text(correct)
        plan = server.android_backup({'action': 'inspect', 'paths': [str(src)], 'checkRuntime': True})
        try:
            self.assertEqual(plan['plan']['runtime']['api'], 34)
        finally:
            server.android_backup({'action': 'discard', 'token': plan['token']})

        def copy(src, dest, **kw):
            shutil.copy(src, self.home / dest)
        with patch.object(android, '_copy', side_effect=copy), patch.object(android, 'shortcut_tool', return_value='42'), \
                patch.object(android.frame_artwork, 'prepare', return_value=({}, [])), \
                patch.object(android, 'apply_library', return_value={}):
            meta = android.install(str(src), flatscreen=False)
        self.assertEqual(meta['lepton_api'], 34)
        script = self.home / android.APPS_DIR / PKG / 'launch.sh'
        props.write_text(correct.replace('sdk=34', 'sdk=30'))
        self.assertNotEqual(subprocess.run(['/bin/bash', script], env=self.env, capture_output=True).returncode, 0)
        self.assertFalse((self.home / 'called').exists())
        props.write_text(correct)
        subprocess.run(['/bin/bash', script], check=True, env=self.env)
        self.assertEqual((self.home / 'called').read_text().strip(), str(self.apps / 'common/Lepton 14/lepton'))
        self.assertFalse(list(self.apps.glob('compatdata/*/frame-apk.*')))
        self.assertEqual(android.install_runtime({'package': PKG, 'min_sdk': 29}, None)['api'], 34)

    def test_missing_invalid_and_recovered_download(self):
        with self.assertRaisesRegex(android.FrameError, '3029110'):
            android.require_runtime(30)
        props = self.runtime(30)
        exe = props.parents[3] / 'lepton'
        exe.chmod(0o644)
        with self.assertRaisesRegex(android.FrameError, 'unavailable'):
            android.require_runtime(30)
        exe.chmod(0o755)
        self.assertEqual(android.require_runtime(30)['build'], 'TEST')

    def test_no_automatic_data_migration_or_bypass(self):
        self.runtime(34)
        info = {'package': PKG, 'min_sdk': 32}
        with self.assertRaisesRegex(android.FrameError, 'different Lepton'):
            android.install_runtime(info, {'instance': 1})
        for extra, error in [({'min_sdk': 35}, 'API 35'), ({'abis': ['x86']}, 'arm64'),
                             ({'required_features': ['android.hardware.nfc']}, 'NFC'),
                             ({'split_required': True}, 'split APKs')]:
            with self.assertRaisesRegex(android.FrameError, error):
                android.check_installable({**info, **extra}, connected=True)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.meta = android._clean_meta(dict(package=PKG, version='1', version_code=7, instance=123, shortcut=42))
        self.ctr = 'lepton-steamlaunch-123'
        folder = f'/home/test/Applications/Android/{PKG}'
        self.link = dict(appid=42, exe=folder + '/launch.sh', start_dir=folder)
        self.dump = f'30\n  Package [{PKG}] (a):\n    versionCode=7 minSdk=30\n'
        self.activity = f'  mResumedActivity: ActivityRecord{{abc u0 {PKG}/.Main t1}}\n'
        self.launches = []
        self.out = self.dump + self.activity
        self.running = {}
        def ssh(cmd, **kwargs):
            if cmd.startswith('if test -x '):
                return '/home/test'
            if cmd.startswith('steam steam://'):
                self.launches.append(cmd.split()[1])
                self.running = {self.ctr: 5556}
                return ''
            self.assertIn(f'podman exec {self.ctr} ', cmd)
            return self.out
        for name, effect in [('ssh', ssh), ('_meta_or_fail', lambda pkg: self.meta),
                             ('shortcut_tool', lambda cmd: json.dumps([self.link])),
                             ('runtimes', lambda: [{'api': 30, 'state': 'ready'}]),
                             ('running_instances', lambda strict: self.running)]:
            p = patch.object(android, name, side_effect=effect)
            p.start()
            self.addCleanup(p.stop)

    def test_steam_target_and_fresh_instance_required(self):
        for key in ('exe', 'start_dir', 'appid'):
            with patch.dict(self.link, {key: 'other'}), self.assertRaisesRegex(android.FrameError, 'shortcut'):
                android.probe(PKG, wait=0)
        self.running = {self.ctr: 5556}
        with self.assertRaisesRegex(android.FrameError, 'already running'):
            android.probe(PKG, wait=0)
        self.assertEqual(self.launches, [])

    def test_install_and_foreground_must_both_match_then_retry(self):
        for out, installed in [(self.dump, True), (self.dump + self.activity.replace(PKG, 'x.' + PKG), True),
                               (self.out.replace('versionCode=7', 'versionCode=6'), False),
                               (self.out.replace('30\n', '34\n'), False), ('', False)]:
            self.running = {}
            self.out = out
            result = android.probe(PKG, wait=0)
            self.assertEqual(result['result'], 'instance_failed')
            self.assertEqual('version code 7' in result['install'], installed)
        self.running = {}
        self.out = self.dump + self.activity
        self.assertEqual(android.probe(PKG, wait=0)['result'], 'runs')
        self.assertEqual(set(self.launches), {f'steam://rungameid/{android.game_id(42)}'})

    def test_lost_foreground_is_not_a_success_or_a_crash_report(self):
        with patch.object(android.time, 'sleep', side_effect=lambda _: setattr(self, 'out', self.dump)), \
                patch.object(frame_catalog, 'add_report') as report:
            result = frame_catalog.probe_and_report(PKG)
        self.assertIn('left the foreground', result['launch'])
        report.assert_not_called()
