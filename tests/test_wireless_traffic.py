"""Read-only stream check, with synthetic counters and the real loopback handler."""
import sandbox  # noqa: F401
import base64
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'ui'))
import frame_wireless_traffic as traffic
import server

GUID = '11111111-2222-3333-4444-555555555555'


def ticks():
    return [dict(seconds=i, rows=[dict(id=GUID, name='Radio', wifi=True,
                                      tx=tx, rx=35+i, drops=12+i, errors=0)])
            for i, tx in enumerate((7000000, 7000200, 7000200, 7000230))]


class Counters(unittest.TestCase):
    def test_linux_sysfs_reset_missing_counters_and_replacement(self):
        with tempfile.TemporaryDirectory() as root:
            reader = traffic.Reader(sysfs=root)
            path = Path(root) / 'class/net/wlx112233445566'
            (path / 'wireless').mkdir(parents=True)
            stats = path / 'statistics'
            stats.mkdir()
            def read(index, tx, rx):
                (path / 'ifindex').write_text(str(index))
                (stats / 'tx_bytes').write_text(str(tx))
                (stats / 'rx_bytes').write_text(str(rx))
                return traffic._linux_rows(reader)
            series = [dict(seconds=i, rows=read(4, value, i)) for i, value in enumerate((90,100,4,200))]
            result = traffic.summarise(series)
            self.assertNotIn('112233445566', json.dumps(result))
            row, = result['interfaces']
            self.assertEqual(row['rx'], 3)
            for key in ('tx', 'idle', 'errors', 'drops'):
                self.assertNotIn(key, row)
            series[-1]['rows'] = read(5, 250, 4)
            replaced = traffic.summarise(series)['interfaces']
            self.assertEqual(len(replaced), 2)
            self.assertNotEqual(replaced[0]['id'], replaced[1]['id'])
            self.assertTrue(all('rx' not in r for r in replaced))

    def test_missing_duplicate_partial_and_invalid_counters_never_become_zero(self):
        for rows in ([], ticks()[1]['rows']*2, [dict(ticks()[1]['rows'][0], tx=True)]):
            data = ticks()
            data[1]['rows'] = rows
            row, = traffic.summarise(data)['interfaces']
            self.assertNotIn('tx', row)
            self.assertNotIn('idle', row)
        data = ticks()
        data[-1]['seconds'] = 600
        with self.assertRaises(ValueError):
            traffic.summarise(data)

    def test_windows_fixed_probe_elapsed_rates_privacy_timeout_and_recovery(self):
        def output(data):
            return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b'')
        data = ticks()
        data[0]['rows'][0]['private'] = 'private SSID'
        data[1]['rows'][0]['id'] = '{' + GUID + '}'
        with patch.object(traffic.sys, 'platform', 'win32'), patch.object(traffic.subprocess, 'run',
                side_effect=[subprocess.TimeoutExpired('private error', 20), output({}), output(data)]) as run:
            for _ in range(2):
                self.assertIn('error', traffic.sample())
            result = traffic.sample()
            for fragment in (GUID, 'private', '7000000'):
                self.assertNotIn(fragment, json.dumps(result))
            self.assertEqual(result['seconds'], 3)
            row, = result['interfaces']
            self.assertEqual(row, dict(id=row['id'], name='Radio', wifi=True, tx=230, rx=3,
                                       drops=3, errors=0, idle=1))
            command = run.call_args.args[0]
            self.assertEqual(command[1:4], ['-NoProfile', '-NonInteractive', '-EncodedCommand'])
            self.assertEqual(base64.b64decode(command[-1]).decode('utf-16-le'), traffic.WINDOWS_SAMPLE)
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs['timeout'], traffic.TIMEOUT)

    def test_unsupported_and_overlapping_probes_never_collect(self):
        with patch.object(traffic, '_linux_ticks') as read:
            with patch.object(traffic.sys, 'platform', 'darwin'):
                self.assertIn('error', traffic.sample())
            with patch.object(traffic.sys, 'platform', 'linux'), traffic._lock:
                self.assertIn('error', traffic.sample())
            read.assert_not_called()

    @unittest.skipUnless(sys.platform == 'win32', 'Windows-only real .NET interface counters')
    def test_windows_live(self):
        report = traffic.sample()
        self.assertIn('interfaces', report)
        self.assertTrue(any('tx' in r for r in report['interfaces']))

    @unittest.skipUnless(shutil.which('node'), 'Node required')
    def test_ui(self):
        subprocess.run(['node', '--test', str(ROOT / 'tests/wireless_traffic.cjs')], check=True)

    def test_http_authenticated_pc_only_real_deltas_no_headset(self):
        with server.LoopbackServer(('127.0.0.1', 0), server.Handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            def get(key=True):
                conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
                conn.request('GET', '/api/host/wireless-traffic',
                             headers={'X-Frame-UI': server.UI_KEY} if key else {})
                response = conn.getresponse()
                body = json.loads(response.read())
                conn.close()
                return response.status, body
            try:
                with patch.object(server, 'ssh', side_effect=AssertionError('no SSH')), \
                        patch.object(server, 'working', side_effect=AssertionError('no headset')), \
                        patch.object(traffic.sys, 'platform', 'linux'), \
                        patch.object(traffic, '_linux_ticks', return_value=ticks()) as read:
                    self.assertEqual(get(False)[0], 403)
                    with patch.object(server, 'LOCAL', True):
                        self.assertEqual(get()[0], 400)
                    read.assert_not_called()
                    with patch.object(server, 'LOCAL', False):
                        status, result = get()
                        self.assertEqual(status, 200)
                        self.assertEqual(result['interfaces'][0]['tx'], 230)
                        read.assert_called_once_with()
            finally:
                httpd.shutdown()
                thread.join()
