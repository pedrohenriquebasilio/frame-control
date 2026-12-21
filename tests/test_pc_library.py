"""Desktop-only diagnostics with temporary Steam data and a loopback server."""
import sandbox  # noqa: F401
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import server


class PcLibraryUI(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node runs the page script')
    def test_name_comparison_retry_and_reset(self):
        subprocess.run(['node', str(ROOT / 'tests/page/pc_library.mjs')], check=True, timeout=20)


class PcLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.apps = self.home / '.local/share/Steam/steamapps'
        self.apps.mkdir(parents=True)
        self.other = self.home / 'Library B'
        self.index = self.apps / 'libraryfolders.vdf'
        path = str(self.other).replace('\\', '\\\\')
        self.index.write_text('"libraryfolders" { "0" { "path" "%s" } "1" "%s" }' % (path, path))
        httpd = server.LoopbackServer(('127.0.0.1', 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.address = httpd.server_address

    def request(self, authorized=True):
        conn = http.client.HTTPConnection(*self.address, timeout=5)
        with patch.object(Path, 'home', return_value=self.home), \
                patch.object(server.frame_host, 'MAC', False), patch.object(server.frame_host, 'WINDOWS', False), \
                patch.object(server, 'ssh', side_effect=AssertionError('must work offline')):
            conn.request('GET', '/api/host/steam-libraries',
                         headers={'X-Frame-UI': server.UI_KEY} if authorized else {})
            response = conn.getresponse()
            data = response.read()
            conn.close()
        return response.status, data

    def scan(self):
        code, data = self.request()
        self.assertEqual(code, 200, data)
        return json.loads(data)

    def test_second_drive_missing_restored_and_removed(self):
        self.assertEqual(self.scan()['libraries'][1]['state'], 'missing')
        extra = self.other / 'steamapps'
        extra.mkdir(parents=True)
        for number, flags in [(1, 4), (2, 6), (3, 1024)]:
            (extra / f'appmanifest_{number}.acf').write_text(
                f'"AppState" {{ "appid" "{number}" "name" "Game {number}" "StateFlags" "{flags}" }}')
        before = {p: p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        report = self.scan()
        self.assertTrue(report['computer'])
        self.assertEqual(len(report['libraries']), 2)
        self.assertEqual(report['libraries'][1]['games'], ['Game 1', 'Game 2'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob('*') if p.is_file()})
        self.other.rename(self.home / 'offline')
        self.assertEqual(self.scan()['libraries'][1]['state'], 'missing')

    def test_bad_index_and_manifest_are_not_empty_success(self):
        self.index.write_text('"libraryfolders" {')
        (self.apps / 'appmanifest_7.acf').write_text('bad')
        report = self.scan()
        self.assertEqual(report['discovery'], 'invalid-metadata')
        self.assertEqual(report['libraries'][0]['state'], 'partial')

    def test_no_steam_then_flatpak_install(self):
        self.apps.rename(self.home / 'offline')
        self.assertEqual(self.scan()['discovery'], 'not-found')
        flatpak = self.home / '.var/app/com.valvesoftware.Steam/.local/share/Steam'
        flatpak.mkdir(parents=True)
        (self.home / 'offline').rename(flatpak / 'steamapps')
        self.assertEqual(self.scan()['libraries'][0]['path'], str(flatpak))

    def test_windows_registry_and_mac_steam_roots(self):
        registry = MagicMock()
        registry.QueryValueEx.return_value = (str(self.apps.parent), 1)
        with patch.dict(sys.modules, winreg=registry), patch.object(server.frame_host, 'WINDOWS', True):
            self.assertEqual(server.frame_pc_library.diagnose()['libraries'][0]['path'], str(self.apps.parent))
        mac = self.home / 'Library/Application Support/Steam'
        mac.parent.mkdir(parents=True)
        self.apps.parent.rename(mac)
        with patch.object(Path, 'home', return_value=self.home), patch.object(server.frame_host, 'MAC', True), \
                patch.object(server.frame_host, 'WINDOWS', False):
            self.assertEqual(server.frame_pc_library.diagnose()['libraries'][0]['path'], str(mac))

    def test_access_boundary(self):
        self.assertEqual(self.request(False)[0], 403)
        with patch.object(server, 'LOCAL', True):
            self.assertEqual(self.request()[0], 400)
