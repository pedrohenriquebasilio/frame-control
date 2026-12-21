"""OBS headset source route-binding, allowlisting, Windows resolution, and API tests."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import importlib.util
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'ui'))

import frame_devices  # noqa: E402
import frame_link  # noqa: E402
import server  # noqa: E402

SCRIPT = ROOT / 'scripts' / 'obs-headset-source.py'
_spec = importlib.util.spec_from_file_location('obs_headset_source_route_test', SCRIPT)
obs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(obs)


def _mock_stream_proc():
    proc = mock.Mock()
    proc.stdout = io.BytesIO(b'G' * obs.DATAGRAM)
    proc.poll.return_value = 0
    proc.wait.return_value = 0
    return proc


class ObsHelperRouteTests(unittest.TestCase):
    def test_cli_standalone_fallback_uses_plain_alias(self):
        proc = _mock_stream_proc()
        with mock.patch.object(obs.subprocess, 'Popen', return_value=proc) as popen, \
             mock.patch.object(obs._Sender, 'send'):
            self.assertEqual(obs.main(['--frame', 'my-frame']), 0)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[0], 'ssh')
        self.assertIn('ControlPath=none', argv)
        self.assertIn('my-frame', argv)
        self.assertNotIn('-p', argv)
        self.assertFalse(any(a.startswith('HostName=') for a in argv))
        self.assertFalse(any(a.startswith('HostKeyAlias=') for a in argv))
        self.assertFalse(any(a.startswith('UserKnownHostsFile=') for a in argv))

    def test_verified_ssh_route_options_are_passed_to_ssh(self):
        proc = _mock_stream_proc()
        with mock.patch.object(obs.subprocess, 'Popen', return_value=proc) as popen, \
             mock.patch.object(obs._Sender, 'send'):
            rc = obs.main([
                '--frame', 'frame',
                '--port', '15120',
                '--ssh-option', 'StrictHostKeyChecking=yes',
                '--ssh-option', 'HostName=100.64.2.9',
                '--ssh-option', 'HostKeyAlias=frame-control-dev1',
                '--ssh-option', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
                '--ssh-option', 'HashKnownHosts=no',
                '--ssh-option', 'User=steamos',
                '--ssh-port', '2222',
            ])
        self.assertEqual(rc, 0)
        argv = popen.call_args.args[0]
        pairs = list(zip(argv, argv[1:]))
        self.assertIn(('-o', 'StrictHostKeyChecking=yes'), pairs)
        self.assertIn(('-o', 'HostName=100.64.2.9'), pairs)
        self.assertIn(('-o', 'HostKeyAlias=frame-control-dev1'), pairs)
        self.assertIn(('-o', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1'), pairs)
        self.assertIn(('-o', 'HashKnownHosts=no'), pairs)
        self.assertIn(('-o', 'User=steamos'), pairs)
        self.assertIn(('-p', '2222'), pairs)
        self.assertLess(argv.index('-p'), argv.index('frame'))

    def test_ipv6_zone_and_windows_known_hosts_and_port_option(self):
        route = obs.build_ssh_route_args([
            'HostName=fe80::1%%12',
            'UserKnownHostsFile=C:\\Users\\alex\\.ssh\\frame-control-hosts\\dev1',
            'HostKeyAlias=frame-control-dev1',
            'Port=2200',
        ])
        self.assertEqual(route, [
            '-o', 'HostName=fe80::1%%12',
            '-o', 'UserKnownHostsFile=C:\\Users\\alex\\.ssh\\frame-control-hosts\\dev1',
            '-o', 'HostKeyAlias=frame-control-dev1',
            '-p', '2200',
        ])

    def test_unsafe_or_unknown_ssh_options_are_rejected(self):
        bad_options = [
            'ProxyCommand=calc.exe',
            'LocalCommand=whoami',
            'RemoteCommand=sh',
            'PermitLocalCommand=yes',
            'IdentityFile=~/.ssh/id_ed25519',
            'ControlPath=/tmp/mux',
            'ControlMaster=auto',
            'ForwardAgent=yes',
            'KnownHostsCommand=/bin/true',
            'Include=/tmp/evil',
            'StrictHostKeyChecking=no',
            'StrictHostKeyChecking=off',
            'HashKnownHosts=maybe',
            'UserKnownHostsFile=/dev/null',
            'UserKnownHostsFile=none',
            'UserKnownHostsFile=NUL',
            'UserKnownHostsFile=~/.ssh/a b',
            'UserKnownHostsFile=~/.ssh/../known_hosts',
            'UserKnownHostsFile=-bad',
            'UserKnownHostsFile=~/.ssh/%h',
            'HostName=-oProxyCommand=id',
            'HostName=100.64.1.5%h',
            'HostName=192.168.1.5%%eth0',
            'HostName=not::valid::ipv6',
            'HostName=no-headset.invalid',
            'HostName=1.2.3.4\nProxyCommand=id',
            'HostKeyAlias=-bad',
            'HostKeyAlias=bad alias',
            'User=-root',
            'User=bad user',
            'Port=0',
            'Port=70000',
            'Port=abc',
            'MalformedNoEquals',
            '=no-key',
        ]
        for opt in bad_options:
            with self.subTest(opt=opt):
                with self.assertRaises(ValueError):
                    obs.build_ssh_route_args([opt])

        with self.assertRaises(ValueError):
            obs.build_ssh_route_args(['Port=2222'], ssh_port=2222)
        with self.assertRaises(ValueError):
            obs.build_ssh_route_args(['HostName=1.2.3.4', 'HostName=5.6.7.8'])
        with self.assertRaises(ValueError):
            obs.build_ssh_route_args([], ssh_port=0)
        with self.assertRaises(ValueError):
            obs.build_ssh_route_args([], ssh_port=65536)

    def test_cli_rejects_unsafe_ssh_option_before_spawning(self):
        with mock.patch.object(obs.subprocess, 'Popen') as popen, \
             mock.patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                obs.main(['--frame', 'frame', '--ssh-option', 'ProxyCommand=id'])
        self.assertEqual(cm.exception.code, 2)
        popen.assert_not_called()

    def test_windows_resolve_ssh_falls_back_to_system32_openssh(self):
        with tempfile.TemporaryDirectory() as tmp:
            ssh_exe = Path(tmp) / 'System32' / 'OpenSSH' / 'ssh.exe'
            ssh_exe.parent.mkdir(parents=True)
            ssh_exe.write_bytes(b'')
            with mock.patch.object(obs.sys, 'platform', 'win32'), \
                 mock.patch.object(obs.shutil, 'which', return_value=None), \
                 mock.patch.dict(os.environ, {'SystemRoot': tmp}, clear=False):
                self.assertEqual(obs.resolve_ssh(), str(ssh_exe))

            with mock.patch.object(obs.sys, 'platform', 'win32'), \
                 mock.patch.object(obs.shutil, 'which', return_value='C:\\Windows\\System32\\OpenSSH\\ssh.exe'):
                self.assertEqual(obs.resolve_ssh(), 'ssh')

    def test_windows_spawn_passes_route_args_and_create_no_window(self):
        proc = _mock_stream_proc()
        signal_pair = socket.socketpair() if os.name == 'nt' else None
        with mock.patch.object(obs.socket, 'socketpair', return_value=signal_pair), \
             mock.patch.object(obs.sys, 'platform', 'win32'), \
             mock.patch.object(obs.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
             mock.patch.object(obs.subprocess, 'Popen', return_value=proc) as popen, \
             mock.patch.object(obs._Sender, 'send'):
            rc = obs.main([
                '--frame', 'frame',
                '--ssh-option', 'HostName=100.64.5.6',
                '--ssh-port', '2222',
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(popen.call_args.kwargs['creationflags'], 0x08000000)
        argv = popen.call_args.args[0]
        pairs = list(zip(argv, argv[1:]))
        self.assertIn(('-o', 'HostName=100.64.5.6'), pairs)
        self.assertIn(('-p', '2222'), pairs)


class ServerConnectionRouteTests(unittest.TestCase):
    def test_safe_ssh_route_filters_controlpath_and_normalizes_port(self):
        raw_opts = [
            '-o', 'ControlPath=/tmp/frame-ui-1000-dev1-%C',
            '-o', 'StrictHostKeyChecking=yes',
            '-o', 'HostName=100.64.9.10',
            '-o', 'HostKeyAlias=frame-control-dev1',
            '-o', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
            '-o', 'HashKnownHosts=no',
            '-o', 'User=steamos',
            '-o', 'Port=2222',
        ]
        result = frame_link.safe_ssh_route('frame', raw_opts)
        self.assertEqual(result['alias'], 'frame')
        self.assertEqual(result['route'], {
            'strictHostKeyChecking': 'yes',
            'hostName': '100.64.9.10',
            'hostKeyAlias': 'frame-control-dev1',
            'userKnownHostsFile': '~/.ssh/frame-control-hosts/dev1',
            'hashKnownHosts': 'no',
            'user': 'steamos',
            'port': 2222,
        })
        self.assertEqual(result['sshOptions'], [
            '-o', 'StrictHostKeyChecking=yes',
            '-o', 'HostName=100.64.9.10',
            '-o', 'HostKeyAlias=frame-control-dev1',
            '-o', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
            '-o', 'HashKnownHosts=no',
            '-o', 'User=steamos',
            '-p', '2222',
        ])
        self.assertFalse(any('ControlPath' in item for item in result['sshOptions']))

    def test_safe_ssh_route_rejects_invalid_and_unsafe_options(self):
        with self.assertRaisesRegex(ValueError, 'No headset address'):
            frame_link.safe_ssh_route('frame-control-no-headset', ['-o', 'HostName=no-headset.invalid'])
        with self.assertRaises(ValueError):
            frame_link.safe_ssh_route('frame', ['-o', 'ProxyCommand=id'])
        with self.assertRaises(ValueError):
            frame_link.safe_ssh_route('frame', ['-o', 'StrictHostKeyChecking=no'])
        with self.assertRaises(ValueError):
            frame_link.safe_ssh_route('frame', ['-o', 'UserKnownHostsFile=/dev/null'])

    def test_link_ssh_route_uses_active_pinned_tailscale_route(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {'FRAME_CONTROL_DATA_DIR': tmp, 'FRAME_CONTROL_SSH_DIR': tmp}):
            reg = frame_devices.Registry()
            dev = reg.add_device(
                alias='frame-ts',
                name='My Frame',
                user='steamos',
                port=2222,
                hosts=('192.168.1.50', '100.64.10.20'),
            )
            applied = []
            link = frame_link.Link(
                reg,
                env_alias=None,
                mux_base=['ssh', '-o', 'BatchMode=yes'],
                control='/tmp/frame-test-%C',
                apply=lambda a, o: applied.append((a, o)),
                explain=lambda _raw: None,
            )
            link.apply(dev['alias'], link.host_opts(dev, '100.64.10.20'))
            alias, opts = link.ssh_route()
            self.assertEqual(alias, 'frame-ts')
            parsed = frame_link.safe_ssh_route(alias, opts)
            with mock.patch.object(server, 'LOCAL', False), mock.patch.object(server, 'LINK', link):
                self.assertEqual(server.connection_route(), {**parsed, 'routeGeneration': link.gen})
                link.invalidate()
                self.assertEqual(server.connection_route()['routeGeneration'], 1)
            self.assertEqual(parsed['route']['hostName'], '100.64.10.20')
            self.assertEqual(parsed['route']['port'], 2222)
            self.assertEqual(parsed['route']['hostKeyAlias'], frame_devices.host_key_alias(dev['id']))
            self.assertEqual(parsed['route']['userKnownHostsFile'], frame_devices.known_hosts_opt(dev['id']))

            # Verify helper accepts the exact options emitted by frame_link
            ssh_opts = []
            ssh_port = None
            raw = parsed['sshOptions']
            for i in range(0, len(raw), 2):
                if raw[i] == '-o':
                    ssh_opts.append(raw[i + 1])
                elif raw[i] == '-p':
                    ssh_port = int(raw[i + 1])
            argv = obs.build_ssh_command(alias, obs.remote_command(), ssh_opts, ssh_port)
            pairs = list(zip(argv, argv[1:]))
            self.assertIn(('-o', 'HostName=100.64.10.20'), pairs)
            self.assertIn(('-o', f"HostKeyAlias={frame_devices.host_key_alias(dev['id'])}"), pairs)
            self.assertIn(('-o', f"UserKnownHostsFile={frame_devices.known_hosts_opt(dev['id'])}"), pairs)
            self.assertIn(('-p', '2222'), pairs)

    def test_http_connection_route_endpoint_and_auth_guard(self):
        httpd = server.LoopbackServer(('127.0.0.1', 0), server.Handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            def get_route(headers=None):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    conn.request('GET', '/api/connection/route', headers=headers or {})
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read() or b'{}')
                finally:
                    conn.close()

            # Missing X-Frame-UI header is rejected
            status, body = get_route()
            self.assertEqual(status, 403)

            # Active routed Tailscale/pinned options returned cleanly without ControlPath
            sample_opts = [
                '-o', 'ControlPath=/tmp/frame-ui-test-%C',
                '-o', 'StrictHostKeyChecking=yes',
                '-o', 'HostName=100.64.8.7',
                '-o', 'HostKeyAlias=frame-control-abc',
                '-o', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/abc',
                '-o', 'User=steamos',
                '-o', 'Port=2222',
            ]
            with mock.patch.object(server, 'LOCAL', False), \
                 mock.patch.object(server, 'LINK', None), \
                 mock.patch.object(server, 'FRAME', 'frame'), \
                 mock.patch.object(server, 'HOST_OPTS', sample_opts):
                status, body = get_route({'X-Frame-UI': server.UI_KEY})
            self.assertEqual(status, 200)
            self.assertEqual(body['alias'], 'frame')
            self.assertEqual(body['route']['hostName'], '100.64.8.7')
            self.assertEqual(body['route']['port'], 2222)
            self.assertIn('-p', body['sshOptions'])
            self.assertFalse(any('ControlPath' in x for x in body['sshOptions']))

            # .invalid route returns 400
            with mock.patch.object(server, 'LOCAL', False), \
                 mock.patch.object(server, 'LINK', None), \
                 mock.patch.object(server, 'FRAME', 'frame-control-no-headset'), \
                 mock.patch.object(server, 'HOST_OPTS', ['-o', 'HostName=no-headset.invalid']):
                status, body = get_route({'X-Frame-UI': server.UI_KEY})
            self.assertEqual(status, 400)
            self.assertIn('No headset address', body['error'])

            # LOCAL mode returns 400
            with mock.patch.object(server, 'LOCAL', True):
                status, body = get_route({'X-Frame-UI': server.UI_KEY})
            self.assertEqual(status, 400)
        finally:
            httpd.shutdown()
            httpd.server_close()


class BlankSourceGuidanceTests(unittest.TestCase):
    """A Windows build without Start OBS source sends nothing, so OBS stays blank."""

    def test_docs_state_windows_minimum_and_blank_source_checks(self):
        for path in (ROOT / 'docs' / 'obs-headset-source.md',
                     ROOT / 'site' / 'public' / 'guides' / 'obs-headset-source' / 'index.html'):
            text = path.read_text(encoding='utf-8')
            with self.subTest(path=path.name):
                self.assertIn('Windows needs Frame Control 0.4.67 or later', text)
                self.assertIn('If the OBS source is blank', text)
                self.assertIn('Modern (WGC)', text)  # OBS 33's name for Windows Graphics Capture
                self.assertIn('not a Browser Source', text)

    def test_app_obs_setup_says_blank_until_sending(self):
        html = (ROOT / 'ui' / 'index.html').read_text(encoding='utf-8')
        controls = html[html.index('id="obsControl"'):html.index('<summary>OBS setup</summary>')]
        self.assertIn('turn Live off without interrupting the OBS Media Source', controls)
        setup = html[html.index('<summary>OBS setup</summary>'):html.index('</details>', html.index('<summary>OBS setup</summary>'))]
        self.assertIn('OBS stays blank until the status above says <strong>Sending</strong>', setup)
        self.assertIn('Use a Media Source, not a Browser Source.', setup)
        # The status text the guidance points at.
        self.assertIn('`Sending ${next.alias} view and sound to udp://${next.receiver || "127.0.0.1"}:',
                      (ROOT / 'ui' / 'capture-ui.js').read_text(encoding='utf-8'))

    def test_app_obs_setup_offers_another_computer_with_a_warning(self):
        html = (ROOT / 'ui' / 'index.html').read_text(encoding='utf-8')
        setup = html[html.index('<summary>OBS setup</summary>'):html.index('</details>', html.index('<summary>OBS setup</summary>'))]
        self.assertIn('id="obsDestLocal" value="local" checked> This computer', setup)
        self.assertIn('id="obsDestLan" value="lan"> Another computer on my network', setup)
        self.assertIn('Receiver IP address <input id="obsReceiver"', setup)
        self.assertIn('The stream is not encrypted or password-protected.', setup)
        self.assertIn('Enter this in OBS on the receiving computer.', setup)


if __name__ == '__main__':
    unittest.main()
