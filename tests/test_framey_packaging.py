"""Offline packaging contracts proving real Framey plugin payloads work across hosts."""
import sandbox  # noqa: F401
import importlib.util
import io
import json
from pathlib import Path
import re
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

spec = importlib.util.spec_from_file_location('framey_phone_bundle', ROOT / 'ios/scripts/make_frame_bundle.py')
phone = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phone)

EXTRACT_KWARGS = {'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}

FRAMEY_NEW_ASSETS = {
    'ui/framey_compatibility.py',
    'ui/framey-compatibility.json',
    'scripts/build-framey-emuchievements.py',
} | {
    'ui/vendor/emuchievements-2.0.5/' + name
    for name in ('aarch64.gz', 'x86_64.gz', 'main.py.gz', 'source.tar.gz', 'LICENSE.txt', 'README.md')
} | {
    'ui/vendor/wine-cellar-0.2.1/' + name
    for name in ('aarch64.gz', 'main.py.gz', 'main.py', 'LICENSE.txt', 'README.md')
}

FRAMEY_ALL_ASSETS = FRAMEY_NEW_ASSETS | {
    'scripts/build-framey-fileserver.py',
    'scripts/build-framey-localsend.py',
} | {
    'ui/vendor/deckyfileserver-1.2.0/' + name
    for name in ('aarch64.gz', 'x86_64.gz', 'source.tar.gz', 'LICENSE.txt', 'GO-LICENSE.txt', 'README.md')
} | {
    'ui/vendor/localsend-0.4.5/' + name
    for name in ('aarch64.gz', 'source.tar.gz', 'LICENSE.txt', 'GO-LICENSE.txt', 'README.md')
} | {
    'ui/vendor/psutil-7.2.2/' + name
    for name in ('aarch64.whl', 'x86_64.whl', 'LICENSE.txt', 'README.md')
}


def unpack(data, destination):
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        members = archive.getmembers()
        archive.extractall(destination, **EXTRACT_KWARGS)
    return members


def stage_desktop(source, output, platform):
    """Apply app/package.json extraResources rules, excluding downloaded platform deps."""
    build = json.loads((ROOT / 'app/package.json').read_text(encoding='utf-8'))['build']
    for entry in build['extraResources'] + build[platform].get('extraResources', []):
        if not entry['from'].startswith('../') or 'filter' not in entry:
            continue
        folder = source / entry['from'][3:]
        if not folder.is_dir():
            continue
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


def verify_staged_payloads(root):
    """Run real frame_decky_store.apply_script and framey_compatibility.lookup on staged files."""
    script = '''import json, sys
from pathlib import Path
ui_dir = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(ui_dir))
import frame_decky_store as store
import framey_compatibility as compat

for plugin, digest in ((28, store.EMU_DIGEST), (68, store.WINE_CELLAR_DIGEST),
                       (60, store.FILESERVER_DIGEST), (125, store.LOCALSEND_DIGEST),
                       (89, store.DECKYSPY_DIGEST), (114, store.NETWORK_SENTINEL_DIGEST)):
    code = store.apply_script(plugin, digest)
    assert len(code) > 1000, (plugin, len(code))
    compile(code, f'<apply-{plugin}>', 'exec')

records = json.loads((ui_dir / 'framey-compatibility.json').read_text(encoding='utf-8'))['plugins']
emu = next(p for p in records if p['id'] == 28 and p['sha256'] == store.EMU_DIGEST)
entry = compat.lookup(28, store.EMU_DIGEST, emu['version'])
assert entry['status'] == emu['status'], entry
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(root / 'ui')],
                            capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)


class FrameyPackaging(unittest.TestCase):
    def test_desktop_staged_resources_pass_afterpack_and_generate_payloads(self):
        for platform in ('linux', 'mac', 'win'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as work:
                resources = Path(work) / 'resources'
                stage_desktop(ROOT, resources, platform)
                for rel in sorted(FRAMEY_ALL_ASSETS):
                    target = resources / rel
                    self.assertTrue(target.is_file() and target.stat().st_size > 0, rel)
                if shutil.which('node'):
                    check = subprocess.run(['node', 'app/build/check-resources.js', str(resources)],
                                           cwd=ROOT, capture_output=True, text=True, timeout=15)
                    self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
                verify_staged_payloads(resources)
                if platform == 'linux':
                    with patch.object(frame_headset, 'ROOT', resources):
                        data = frame_headset.bundle()
                    self.assertLessEqual(len(data), frame_headset.MAX_ARCHIVE)
                    extracted = Path(work) / 'headset-from-desktop'
                    members = unpack(data, extracted)
                    self.assertTrue(all(m.isfile() and m.size <= frame_headset.MAX_MEMBER for m in members))
                    verify_staged_payloads(extracted)

    def test_headset_and_mobile_archives_generate_payloads_within_caps(self):
        for label, build in (('headset', frame_headset.bundle), ('mobile', phone.build)):
            with self.subTest(target=label), tempfile.TemporaryDirectory() as work:
                data = build()
                members = unpack(data, Path(work))
                names = {member.name for member in members if member.size > 0}
                self.assertFalse(FRAMEY_ALL_ASSETS - names, FRAMEY_ALL_ASSETS - names)
                if label == 'headset':
                    self.assertLessEqual(len(data), frame_headset.MAX_ARCHIVE)
                    self.assertTrue(all(member.isfile() and member.size <= frame_headset.MAX_MEMBER for member in members))
                verify_staged_payloads(Path(work))

    def test_headset_and_mobile_reject_missing_or_empty_framey_assets(self):
        stub_files = set(frame_headset.PANEL_REQUIRED) | FRAMEY_ALL_ASSETS
        for label, module, build, pattern in (
            ('headset', frame_headset, frame_headset.bundle, 'Missing headset resources'),
            ('mobile', phone, phone.build, 'Missing phone resources'),
        ):
            with tempfile.TemporaryDirectory() as work:
                root = Path(work)
                for name in stub_files:
                    file = root / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_bytes(b'x')
                with patch.object(module, 'ROOT', root):
                    for name in sorted(FRAMEY_ALL_ASSETS):
                        with self.subTest(target=label, asset=name):
                            file = root / name
                            file.unlink()
                            with self.assertRaisesRegex(ValueError, pattern + '.*' + re.escape(name)):
                                build()
                            file.touch()
                            with self.assertRaisesRegex(ValueError, pattern + '.*' + re.escape(name)):
                                build()
                            file.write_bytes(b'x')

    def test_headset_enforces_member_and_archive_caps(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for name in frame_headset.PANEL_REQUIRED:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b'x')
            with patch.object(frame_headset, 'ROOT', root):
                with patch.object(frame_headset, 'MAX_MEMBER', 0):
                    with self.assertRaisesRegex(ValueError, 'file is too large'):
                        frame_headset.bundle()
                with patch.object(frame_headset, 'MAX_ARCHIVE', 0):
                    with self.assertRaisesRegex(ValueError, 'bundle is too large'):
                        frame_headset.bundle()


if __name__ == '__main__':
    unittest.main()
