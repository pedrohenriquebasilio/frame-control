"""Exercise the shipped probe and media action without running a player."""
import sandbox  # noqa: F401
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_pixelvr as pixel
import server


def arm64(*names):
    """Two ELF64 program headers. String data outside DT_NEEDED is a decoy."""
    strings = b'\0libavcodec.so.61\0'
    dynamic = b''
    for name in names:
        dynamic += struct.pack('<QQ', 1, len(strings))
        strings += name.encode() + b'\0'
    dynamic += struct.pack('<6Q', 5, 0x4200, 10, len(strings), 0, 0)
    header = struct.pack('<16sHHI3QI6H', b'\x7fELF\x02\x01\x01', 3, 183, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
    size = 512 + len(strings)
    load = struct.pack('<II6Q', 1, 5, 0, 0x4000, 0, size, size, 4096)
    dyn = struct.pack('<II6Q', 2, 4, 176, 0x40b0, 0, len(dynamic), len(dynamic), 8)
    return (header + load + dyn + dynamic).ljust(512, b'\0') + strings


@unittest.skipUnless(sys.platform.startswith('linux'), 'Frame filesystem and isolated interpreter')
class Player(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.lib = self.home / 'lib'
        self.lib.mkdir()
        (self.lib / 'libavformat.so.62').touch()
        self.release = self.home / 'os-release'
        self.release.write_text('VERSION_ID="0.5.7"\nBUILD_ID=20261103.6153824\n')
        self.app = self.home / 'PixelVRPlayer'
        self.app.mkdir()
        self.version = self.app / 'VERSION'
        self.version.write_text('v1.10.0\n')
        self.binary = self.app / 'pixelvr'
        self.binary.write_bytes(arm64('libavformat.so.61', '/home/secret/TOKEN=secret'))
        (self.app / 'run.sh').write_text('#!/bin/sh\ntouch launched\n')
        (self.app / 'run.sh').chmod(0o755)

    def probe(self):
        raw = pixel.probe(self.home, self.release, self.lib)
        self.assertNotIn('secret', json.dumps(raw))
        return raw

    def test_missing_then_recovered_without_guessing_from_versions(self):
        raw = self.probe()
        self.assertEqual(raw['required'], ['libavformat.so.61'])
        report = pixel.report(json.dumps(raw))
        self.assertIn('v1.10.0 · SteamOS 0.5.7 · Build 20261103.6153824', report['facts'])
        for word in ('libavformat.so.61', 'libavformat.so.62'):
            self.assertIn(word, report['reason'])
        self.assertIn('v1.11.0', report['update'])
        self.assertIn('Desktop Mode', report['update'])
        (self.lib / 'libavformat.so.61').touch()
        self.assertFalse(pixel.report(json.dumps(self.probe()))['update'])
        (self.lib / 'libavformat.so.61').unlink()
        self.version.write_text('v1.11.0')
        report = pixel.report(json.dumps(self.probe()))
        self.assertIn('libavformat.so.61', report['reason'])
        self.assertFalse(report['update'])
        self.binary.write_bytes(arm64('libavformat.so.62'))
        self.assertFalse(pixel.report(json.dumps(self.probe()))['update'])
        self.binary.write_bytes(arm64('libc.so.6'))
        self.assertEqual(self.probe()['state'], 'no-match')

    def test_current_player_on_older_frame_reports_missing_libraries_without_update(self):
        self.version.write_text('v1.24.0')
        self.release.write_text('VERSION_ID=0.5.6\nBUILD_ID=20261022.6153909\n')
        (self.lib / 'libavformat.so.62').unlink()
        required = []
        for name, (old, new) in pixel.FFMPEG.items():
            (self.lib / f'{name}.so.{old}').touch()
            required.append(f'{name}.so.{new}')
        self.binary.write_bytes(arm64(*required))
        report = pixel.report(json.dumps(self.probe()))
        self.assertFalse(report['update'])
        for name in required:
            self.assertIn(name, report['reason'])

    def test_absent_unreadable_or_untrusted_is_inconclusive(self):
        self.binary.unlink()
        self.assertEqual(self.probe()['state'], 'absent')
        self.binary.symlink_to(self.version)
        self.assertEqual(self.probe()['state'], 'unknown')
        self.binary.unlink()
        os.mkfifo(self.binary)
        self.assertEqual(self.probe()['state'], 'unknown')
        self.binary.unlink()
        elf = arm64('libavformat.so.61')
        for invalid in (b'#!/bin/sh\nexit 1', elf[:128], elf[:18] + b'>\0' + elf[20:],
                        elf[:32] + b'\xff' * 8 + elf[40:], elf[:-1]):
            self.binary.write_bytes(invalid)
            self.assertEqual(self.probe()['state'], 'unknown')
        self.binary.write_bytes(elf)
        self.lib.rename(self.home / 'elsewhere')
        self.assertEqual(self.probe()['state'], 'unknown')
        self.app.rename(self.home / 'other')
        self.app.symlink_to(self.home / 'other')
        self.assertEqual(self.probe()['state'], 'unknown')

    def test_missing_and_private_metadata(self):
        self.release.write_text('BUILD_ID=20261103.6153824 TOKEN=secret\nVERSION_ID=/home/secret')
        self.version.write_text('v1.10.0\nLD_LIBRARY_PATH=/home/secret')
        for _ in range(2):
            report = pixel.report(json.dumps(self.probe()))
            self.assertEqual(report['facts'].count('unknown'), 3)
            self.assertIn('libavformat.so.61', report['reason'])
            self.assertFalse(report['update'])
            self.release.unlink(missing_ok=True)
            self.version.unlink(missing_ok=True)

    def test_action_runs_only_fixed_isolated_probe(self):
        def ssh(command, *, stdin, timeout):
            self.assertEqual(command, '/usr/bin/python3 -I -S -')
            self.assertNotIn('secret', stdin)
            return subprocess.run([sys.executable, '-I', '-S', '-'], input=stdin, timeout=timeout,
                                  env={**os.environ, 'HOME': str(self.home)}, cwd=self.home,
                                  check=True, capture_output=True, text=True).stdout

        with patch.object(server, 'ssh', side_effect=ssh) as mock:
            report = server.POST['/api/media']({'action': 'check-pixelvr', 'path': '/home/secret'})
        mock.assert_called_once()
        self.assertIn('v1.10.0', report['facts'])
        self.assertNotIn('secret', json.dumps(report))
        self.assertFalse((self.home / 'launched').exists())


class Reply(unittest.TestCase):
    def test_redact_unexpected_remote_reply_and_transport_failure(self):
        for reply in ('/home/secret', server.Failure('TOKEN=secret'),
                      json.dumps(dict(state='checked', required=['libsecret.so'], available=[]))):
            with patch.object(server, 'ssh', side_effect=[reply]), self.assertRaises(server.Failure) as err:
                server.media({'action': 'check-pixelvr'})
            self.assertNotIn('secret', str(err.exception))
        reply = dict(state='unknown', version='/home/secret', build='TOKEN=secret', os='secret')
        with patch.object(server, 'ssh', return_value=json.dumps(reply)):
            self.assertNotIn('secret', json.dumps(server.media({'action': 'check-pixelvr'})))
