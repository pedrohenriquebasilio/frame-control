"""Offline packaging contracts for the managed panel and both phone clients."""
import sandbox  # noqa: F401
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_headset

spec = importlib.util.spec_from_file_location('phone_bundle', ROOT / 'ios/scripts/make_frame_bundle.py')
phone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phone)
WRAPPER = 'ui/local-bin/ssh'
EXTRACT_KWARGS = {'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}
LOCAL = {
    'ui/frame_phone.py', 'ui/frame_travel.py', 'ui/frame_input_agent.py', 'ui/phone-ui.js', 'ui/travel-ui.js',
    'ui/server.py', 'ui/server_ssh.py', 'ui/frame_backup_private.py', 'ui/frame_existing.py',
    'ui/framey_compatibility.py', 'ui/framey-compatibility.json',
    'ui/vendor/deckyfileserver-1.2.0/aarch64.gz', 'ui/vendor/deckyfileserver-1.2.0/x86_64.gz',
    'ui/vendor/deckyfileserver-1.2.0/source.tar.gz', 'ui/vendor/deckyfileserver-1.2.0/LICENSE.txt',
    'ui/vendor/deckyfileserver-1.2.0/GO-LICENSE.txt', 'ui/vendor/deckyfileserver-1.2.0/README.md',
    'scripts/build-framey-fileserver.py',
    'ui/vendor/emuchievements-2.0.5/aarch64.gz', 'ui/vendor/emuchievements-2.0.5/x86_64.gz',
    'ui/vendor/emuchievements-2.0.5/main.py.gz', 'ui/vendor/emuchievements-2.0.5/source.tar.gz',
    'ui/vendor/emuchievements-2.0.5/LICENSE.txt', 'ui/vendor/emuchievements-2.0.5/README.md',
    'scripts/build-framey-emuchievements.py',
    'ui/vendor/wine-cellar-0.2.1/aarch64.gz', 'ui/vendor/wine-cellar-0.2.1/main.py.gz',
    'ui/vendor/wine-cellar-0.2.1/main.py', 'ui/vendor/wine-cellar-0.2.1/LICENSE.txt',
    'ui/vendor/wine-cellar-0.2.1/README.md',
    'ui/vendor/localsend-0.4.5/aarch64.gz', 'ui/vendor/localsend-0.4.5/source.tar.gz',
    'ui/vendor/localsend-0.4.5/LICENSE.txt', 'ui/vendor/localsend-0.4.5/GO-LICENSE.txt',
    'ui/vendor/localsend-0.4.5/README.md', 'scripts/build-framey-localsend.py',
    'ui/vendor/psutil-7.2.2/aarch64.whl', 'ui/vendor/psutil-7.2.2/x86_64.whl',
    'ui/vendor/psutil-7.2.2/LICENSE.txt', 'ui/vendor/psutil-7.2.2/README.md',
    WRAPPER,
}
PANEL = LOCAL | {
    'ui/frame_phone_calls.py', 'ui/phone-calls.js',
    'ui/frame_headset.py', 'ui/frame_headset_runtime.py', 'ui/headset.html',
    'ui/frame_phone_screen.py', 'ui/frame_phone_adb.py', 'ui/frame_scrcpy.py', 'ui/phone-screen.js',
    'ui/frame_miracast_headset.py', 'ui/frame_miracast_radio.py', 'ui/frame_miracast_agent.py',
    'ui/frame_miracastview.py', 'ui/frame_wfd.py', 'ui/frame_macview.py',
    'ui/frame_pc_agent.py', 'ui/frame_pc_capture.py', 'ui/frame_stream_stats.py',
    'ui/mac-view.html',
}
SYNTHETIC_BINARIES = {name for name in PANEL if name.startswith('ui/vendor/') and name.endswith(('.gz', '.whl'))}


def panel_content(name):
    if name in SYNTHETIC_BINARIES:
        return b'fixture'
    if name.endswith('.html'):
        return b'<html></html>'
    return (ROOT / name).read_bytes()


def stub_panel(root):
    for name in PANEL:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(panel_content(name))


def stage_desktop(source, output, platform):
    """Apply the project resource globs, excluding downloaded platform dependencies."""
    build = json.loads((ROOT / 'app/package.json').read_text())['build']
    for entry in build['extraResources'] + build[platform].get('extraResources', []):
        if not entry['from'].startswith('../') or 'filter' not in entry:
            continue
        folder = source / entry['from'][3:]
        paths = set()
        for pattern in entry['filter']:
            if pattern.startswith('!'):
                paths.difference_update(folder.glob(pattern[1:]))
            else:
                paths.update(folder.glob(pattern))
        for path in paths:
            if path.is_file():
                dest = output / entry['to'] / path.relative_to(folder)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)


class HeadsetBundle(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def check_bundle(self, data, panel):
        if panel:
            self.assertLessEqual(len(data), 32 * 1024 * 1024)
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            names = set(archive.getnames())
            missing = (PANEL if panel else LOCAL) - names
            self.assertFalse(missing, missing)
            if panel:
                self.assertTrue(all(m.isfile() and m.size <= 8 * 1024 * 1024 for m in archive))
            self.assertEqual(archive.getmember(WRAPPER).mode, 0o755)
            self.assertNotIn(b'\r', archive.extractfile(WRAPPER).read())
            dest = Path(tempfile.mkdtemp(dir=self.work))
            archive.extractall(dest, **EXTRACT_KWARGS)
        if os.name == 'posix':
            self.run_local_command(dest, panel)

    def run_local_command(self, dest, panel):
        # Only the server can add the bundled wrapper to PATH. No system ssh or scp is reachable.
        home = self.work.resolve()
        trap = home / 'bin'
        trap.mkdir(exist_ok=True)
        for tool in ('ssh', 'scp'):
            (trap / tool).write_text(f'#!/bin/sh\necho {tool} > "$HOME/escaped"\nexit 99\n')
            (trap / tool).chmod(0o755)
        env = dict(os.environ, PATH=str(trap), SHELL='/bin/sh', HOME=str(home),
                   FRAME_LOCAL='1', FRAME_HEADSET_RUNTIME='1' if panel else '0',
                   FRAME_DEVICE='headset' if panel else 'phone', FRAME_UI_KEY='fixture')
        result = subprocess.run([sys.executable, '-I', '-B', '-c', """
import os, subprocess, sys
sys.path.insert(0, 'ui')
import server, server_ssh
print(server.ssh('read token && printf "%s %s" "$PWD" "$token"', stdin='local-ok\\n'))
scp = subprocess.run(['scp', 'a', 'b'], capture_output=True)
assert scp.returncode != 0, scp
shim_dir = server_ssh.local_bin.name
assert os.path.isdir(shim_dir), shim_dir
server.sweep_tmp(own=True)
assert not os.path.exists(shim_dir), shim_dir
"""], cwd=dest, env=env, text=True, capture_output=True, timeout=20)
        self.assertFalse((home / 'escaped').exists())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f'{home} local-ok')

    def test_desktop_release_resources(self):
        for platform in ('win', 'mac', 'linux'):
            with self.subTest(platform=platform):
                resources = self.work / platform
                stage_desktop(ROOT, resources, platform)
                wrapper = resources / WRAPPER
                self.assertTrue(wrapper.is_file(), WRAPPER)
                if platform == 'win':
                    wrapper.write_bytes(wrapper.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n'))
                result = subprocess.run(['node', 'app/build/check-resources.js', resources],
                                        cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                with patch.object(frame_headset, 'ROOT', resources):
                    self.check_bundle(frame_headset.bundle(), panel=True)

    def test_desktop_checks_panel_files(self):
        required = json.loads(subprocess.check_output([
            'node', '-e', 'console.log(JSON.stringify(require("./app/build/check-resources").REQUIRED))'
        ], cwd=ROOT))
        self.assertFalse(PANEL - set(required))

    def test_shared_phone_archive(self):
        self.check_bundle(phone.build(), panel=False)

    def test_unusable_wrapper_or_missing_required_stops_packaging(self):
        stub_panel(self.work)
        for module, build in ((frame_headset, frame_headset.bundle), (phone, phone.build)):
            with patch.object(module, 'ROOT', self.work):
                for missing in (WRAPPER, 'ui/frame_existing.py', 'ui/frame_backup_private.py'):
                    path = self.work / missing
                    for content in (None, b''):
                        path.unlink(missing_ok=True)
                        if content is not None:
                            path.write_bytes(content)
                        with self.subTest(module=module.__name__, missing=missing, content=content):
                            with self.assertRaisesRegex(ValueError, re.escape(missing)):
                                build()
                    path.write_bytes(panel_content(missing))
                wrapper_lf = (ROOT / WRAPPER).read_bytes().replace(b'\r\n', b'\n')
                for endings, source in (('lf', wrapper_lf), ('crlf', wrapper_lf.replace(b'\n', b'\r\n'))):
                    (self.work / WRAPPER).write_bytes(source)
                    with self.subTest(module=module.__name__, endings=endings):
                        with tarfile.open(fileobj=io.BytesIO(build())) as archive:
                            self.assertEqual(archive.getmember(WRAPPER).mode, 0o755)
                            bundled = archive.extractfile(WRAPPER).read()
                            self.assertNotIn(b'\r', bundled)
                            self.assertEqual(bundled, wrapper_lf)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions and shell scripts')
    def test_missing_or_non_executable_wrapper_never_falls_back_to_path_ssh(self):
        with patch.object(frame_headset, 'ROOT', ROOT):
            data = frame_headset.bundle()
        home = self.work.resolve()
        trap = home / 'bin'
        trap.mkdir(exist_ok=True)
        (trap / 'ssh').write_text('#!/bin/sh\necho escaped > "$HOME/escaped"\nexit 99\n')
        (trap / 'ssh').chmod(0o755)
        for mode in ('missing', 'nonexec'):
            for headset_runtime in ('1', '0'):
                with self.subTest(mode=mode, headset_runtime=headset_runtime):
                    dest = Path(tempfile.mkdtemp(dir=self.work))
                    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
                        archive.extractall(dest, **EXTRACT_KWARGS)
                    wrapper = dest / WRAPPER
                    if mode == 'missing':
                        wrapper.unlink()
                    else:
                        wrapper.chmod(0o644)
                    env = dict(os.environ, PATH=str(trap), SHELL='/bin/sh', HOME=str(home),
                               FRAME_LOCAL='1', FRAME_HEADSET_RUNTIME=headset_runtime,
                               FRAME_DEVICE='headset' if headset_runtime == '1' else 'phone',
                               FRAME_UI_KEY='fixture')
                    result = subprocess.run([sys.executable, '-I', '-B', '-c',
                                             "import sys; sys.path.insert(0, 'ui'); import server; server.ssh('true')"],
                                            cwd=dest, env=env, text=True, capture_output=True, timeout=20)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('local-bin/ssh', result.stderr)
                    self.assertFalse((home / 'escaped').exists())

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_apply_rejects_bundle_with_missing_or_non_executable_wrapper(self):
        for wrapper_mode in (None, 0o644):
            with self.subTest(wrapper_mode=wrapper_mode):
                raw = io.BytesIO()
                with tarfile.open(fileobj=raw, mode='w') as tar:
                    for rel, content, mode in (
                        ('ui/server.py', b'# ' + secrets.token_hex(1200).encode(), 0o644),
                        ('ui/frame_headset_runtime.py', b'# runtime\n', 0o644),
                    ):
                        info = tarfile.TarInfo(rel)
                        info.size, info.mode = len(content), mode
                        tar.addfile(info, io.BytesIO(content))
                    if wrapper_mode is not None:
                        content = b'#!/bin/sh\nexit 0\n'
                        info = tarfile.TarInfo(WRAPPER)
                        info.size, info.mode = len(content), wrapper_mode
                        tar.addfile(info, io.BytesIO(content))
                out = io.BytesIO()
                with gzip.GzipFile(fileobj=out, mode='wb', mtime=0) as gz:
                    gz.write(raw.getvalue())
                payload = out.getvalue()
                token = secrets.token_hex(12)
                upload = Path('/tmp/frame-control-headset-' + token)
                upload.write_bytes(payload)
                self.addCleanup(upload.unlink, missing_ok=True)
                home = Path(tempfile.mkdtemp(dir=self.work))
                script = "import platform; platform.machine = lambda: 'aarch64'\n" + frame_headset.APPLY
                run = subprocess.run([sys.executable, '-', 'install', token, hashlib.sha256(payload).hexdigest()],
                                     input=script, text=True, capture_output=True,
                                     env={**os.environ, 'HOME': str(home)}, timeout=15)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn('Incomplete headset bundle', run.stderr)

    def test_install_refuses_missing_wrapper_before_upload(self):
        calls = []

        def ssh(command, **kwargs):
            calls.append(command)
            return json.dumps({'arch': 'aarch64', 'variant': 'vr'})

        stub_panel(self.work)
        (self.work / WRAPPER).unlink()
        with patch.object(frame_headset, 'ROOT', self.work):
            with self.assertRaisesRegex(ValueError, WRAPPER):
                frame_headset.change(ssh, 'install')
        self.assertEqual(calls, ['python3 -'])

    def test_oversized_member_is_rejected_even_if_compressible(self):
        (self.work / 'ui').mkdir()
        with (self.work / 'ui/large.js').open('wb') as output:
            output.truncate(8 * 1024 * 1024 + 1)
        with patch.object(frame_headset, 'ROOT', self.work):
            with self.assertRaisesRegex(ValueError, 'large.js'):
                frame_headset.bundle()

    def test_private_files_stay_out(self):
        source = self.work / 'source'
        private = {'ui/local-bin/id_ed25519', 'ui/local-bin/other.sh', 'ui/profile/settings.json',
                   'ui/devices.json', 'ui/apk_sources/secrets.json', 'ui/extensions/game/main.js',
                   'frame/devkit-utils/credentials.txt', 'apk-catalog/site/user.json',
                   'scripts/cache/key.txt', 'frame/android/backup.json'}
        stub_panel(source)
        for name in private:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'private')
        resources = self.work / 'resources'
        stage_desktop(source, resources, 'linux')
        self.assertFalse({name for name in private if (resources / name).exists()})
        if os.name == 'posix':
            (source / 'ui/leak.py').symlink_to(source / 'ui/devices.json')
            private.add('ui/leak.py')
        for module, build in ((frame_headset, frame_headset.bundle), (phone, phone.build)):
            with patch.object(module, 'ROOT', source), tarfile.open(fileobj=io.BytesIO(build())) as archive:
                self.assertFalse(private.intersection(archive.getnames()))


if __name__ == '__main__':
    unittest.main()
