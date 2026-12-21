"""The OBS relay must preserve transport packets and default to loopback."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'obs-headset-source.py'
spec = importlib.util.spec_from_file_location('obs_headset_source', SCRIPT)
obs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(obs)


class Receiver:
    def __init__(self):
        self.chunks = []

    def send(self, data):
        self.chunks.append(data)


class ObsSourceTests(unittest.TestCase):
    def test_desktop_packages_the_helper_as_a_required_resource(self):
        root = SCRIPT.parents[1]
        build = json.loads((root / 'app' / 'package.json').read_text())['build']
        scripts = next(item for item in build['extraResources'] if item['to'] == 'scripts')
        self.assertIn(SCRIPT.name, scripts['filter'])
        self.assertIn('scripts/' + SCRIPT.name, (root / 'app' / 'build' / 'check-resources.js').read_text())

    def test_relay_keeps_whole_transport_packets(self):
        stream = bytes(range(188)) * 101
        receiver = Receiver()
        self.assertEqual(obs.relay(io.BytesIO(stream), receiver), len(stream))
        self.assertEqual(b''.join(receiver.chunks), stream)
        self.assertTrue(all(len(chunk) % 188 == 0 and len(chunk) <= 1316
                            for chunk in receiver.chunks))

    def test_incomplete_packet_fails(self):
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            obs.relay(io.BytesIO(b'x' * 189), Receiver())

    def test_live_pipe_forwards_a_single_packet_before_the_next_frame(self):
        read_fd, write_fd = os.pipe()
        packet = b'G' + bytes(187)
        receiver = Receiver()
        sent = threading.Event()
        with os.fdopen(read_fd, 'rb') as source:
            reader = threading.Thread(target=obs.relay, args=(source, receiver, sent.set))
            reader.start()
            try:
                os.write(write_fd, packet)
                self.assertTrue(sent.wait(2), 'a complete packet was held for a full datagram')
                self.assertEqual(receiver.chunks, [packet])
            finally:
                os.close(write_fd)
                reader.join(timeout=3)
            self.assertFalse(reader.is_alive())

    def test_relay_reassembles_packets_split_across_pipe_reads(self):
        payload = bytes(range(188)) * 18
        source = mock.Mock()
        source.read1.side_effect = [payload[:17], payload[17:345], payload[345:], b'']
        receiver = Receiver()
        self.assertEqual(obs.relay(source, receiver), len(payload))
        self.assertEqual(b''.join(receiver.chunks), payload)
        self.assertTrue(all(len(chunk) % 188 == 0 and len(chunk) <= 1316
                            for chunk in receiver.chunks))

    def test_monitor_opens_before_mirror_but_obs_still_gets_video_first(self):
        for audio in (True, False):
            with self.subTest(audio=audio):
                args = shlex.split(obs.remote_command(audio=audio))
                inputs = [args[i + 1] for i, flag in enumerate(args) if flag == '-i']
                maps = [args[i + 1] for i, flag in enumerate(args) if flag == '-map']
                if audio:
                    self.assertEqual(inputs, ['@DEFAULT_MONITOR@', '/dev/video99'])
                    self.assertEqual(maps, ['1:v:0', '0:a:0'])
                else:
                    self.assertEqual(inputs, ['/dev/video99'])
                    self.assertEqual(maps, ['0:v:0'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the remote command runs on SteamOS')
    def test_recovery_guard_checks_steam_session_before_capture(self):
        with tempfile.TemporaryDirectory() as home:
            steam = Path(home) / '.steam'
            config = steam / 'steam/config'
            config.mkdir(parents=True)
            (steam / 'steam.pid').write_text(str(os.getpid()))
            login = config / 'loginusers.vdf'
            login.write_text('private test account')

            def run(expected):
                command = obs.recovery_guard(expected) + 'echo captured'
                return subprocess.run(['bash', '-c', command], env={**os.environ, 'HOME': home},
                                      text=True, capture_output=True)

            initial = run('start')
            stamp = initial.stderr.split()[-1]
            self.assertRegex(stamp, '^[0-9a-f]{64}$')
            self.assertNotIn('private test account', initial.stderr)
            self.assertEqual(run(stamp).stdout, 'captured\n')
            login.rename(config / 'old')
            login.write_text('another account')
            for missing in (False, True):
                if missing:
                    login.unlink()
                refused = run(stamp)
                self.assertEqual(refused.returncode, 6)
                self.assertIn('session changed', refused.stderr)
                self.assertEqual(refused.stdout, '')
            with self.assertRaises(ValueError):
                obs.recovery_guard('start; echo injected')

    def test_remote_command_encoding_and_transport_settings(self):
        with_audio = obs.remote_command()
        self.assertIn('-filter_threads 2', with_audio)
        self.assertIn('-c:v libx264 -threads:v 2', with_audio)
        self.assertIn('-f mpegts', with_audio)
        self.assertIn('-omit_video_pes_length 0', with_audio)
        self.assertIn('-muxdelay 0 ', with_audio)
        for height, fps in ((720, 30), (1080, 60)):
            with self.subTest(fps=fps):
                args = shlex.split(obs.remote_command(height, fps))
                # OBS waits for a keyframe when the source opens and keeps that delay.
                self.assertEqual(int(args[args.index('-g') + 1]) / fps, 0.5)
        without_audio = obs.remote_command(audio=False)
        self.assertNotIn('@DEFAULT_MONITOR@', without_audio)
        self.assertIn('-filter_threads 2', without_audio)
        self.assertIn('-c:v libx264 -threads:v 2', without_audio)

    def test_stalled_desktop_preview_cannot_block_obs(self):
        with mock.patch.object(obs.threading.Thread, 'start'):
            preview = obs.Preview(1)
        preview.offer(b'ignored')
        self.assertTrue(preview.chunks.empty())
        preview.enabled = True
        payload = b'G' * (188 * 6000)
        receiver = Receiver()
        self.assertEqual(obs.relay(io.BytesIO(payload), receiver, preview=preview), len(payload))
        self.assertEqual(b''.join(receiver.chunks), payload)
        self.assertTrue(preview.chunks.full())
        self.assertFalse(preview.enabled)

    def test_preview_commands_do_not_end_ssh_but_eof_still_does(self):
        stopped, proc, preview = threading.Event(), mock.Mock(), mock.Mock()
        proc.poll.return_value = None
        def commands():
            yield b'1'
            self.assertTrue(preview.enabled)
            self.assertFalse(stopped.is_set())
            yield b'0'
            self.assertFalse(preview.enabled)
            self.assertFalse(stopped.is_set())
            yield b''
        with mock.patch.object(obs.os, 'read', side_effect=commands()):
            obs.watch_control(0, proc, stopped, preview)
        self.assertTrue(stopped.is_set())
        proc.terminate.assert_called_once()

    def test_watchdog_ends_a_stalled_child_on_every_host_platform(self):
        class Child:
            def __init__(self):
                self.stopped = threading.Event()

            def poll(self):
                return 255 if self.stopped.is_set() else None

            def terminate(self):
                self.stopped.set()

            def wait(self, timeout=None):
                return 255

        for ready in (False, True):
            with self.subTest(ready=ready):
                child = Child()
                watchdog = obs.StreamWatchdog(child, startup=0.1, stall=0.1)
                if ready:
                    watchdog.packet()
                try:
                    self.assertTrue(child.stopped.wait(1), 'a stalled SSH child was not terminated')
                    self.assertIn('stopped' if ready else 'no OBS video', watchdog.reason)
                finally:
                    watchdog.close()

    def test_shutdown_kills_an_unresponsive_ssh_child(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired('ssh', 5), 137]
        obs.stop_child(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)

    def test_sigterm_returns_from_packet_callback_and_restores_handler(self):
        proc = mock.Mock()
        proc.stdout = io.BytesIO(b'G' * obs.DATAGRAM)
        proc.poll.return_value = proc.wait.return_value = 0
        previous = signal.getsignal(signal.SIGTERM)
        completed = []

        def send(_sender, _data):
            # Deliver at the same packet boundary as the subprocess regression.
            signal.raise_signal(signal.SIGTERM)
            completed.append(True)

        with mock.patch.object(obs.subprocess, 'Popen', return_value=proc), \
             mock.patch.object(obs._Sender, 'send', send):
            self.assertEqual(obs.main(['--frame', 'fake-frame']), 0)
        self.assertEqual(completed, [True])
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_watchdog_stops_reader_on_requested_shutdown_without_stall_error(self):
        child = mock.Mock()
        child.poll.return_value = None
        stopped = threading.Event()
        child.terminate.side_effect = stopped.set
        watchdog = obs.StreamWatchdog(child, startup=20, stall=10, stop_requested=lambda: True)
        try:
            self.assertTrue(stopped.wait(1))
            self.assertEqual(watchdog.reason, '')
        finally:
            watchdog.close()

    def test_windows_sender_ignores_absent_receiver_and_hides_ssh_console(self):
        proc = mock.Mock()
        proc.stdout = io.BytesIO(bytes(range(188)) * 7)
        proc.poll.return_value = proc.wait.return_value = 0
        socket_factory = mock.MagicMock()
        with mock.patch.object(obs, 'socket', wraps=socket, socket=socket_factory), \
             mock.patch.object(obs.sys, 'platform', 'win32'), \
             mock.patch.object(obs.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
             mock.patch.object(obs.subprocess, 'Popen', return_value=proc) as popen:
            self.assertEqual(obs.main(['--frame', 'test-frame']), 0)
        udp = socket_factory.return_value.__enter__.return_value
        self.assertEqual(popen.call_args.kwargs['creationflags'], 0x08000000)
        udp.sendto.assert_called_once()

    def test_windows_recovers_from_an_unreachable_udp_receiver(self):
        udp = mock.Mock()
        udp.sendto.side_effect = [ConnectionResetError(10054, 'receiver closed'), 188]
        sender = obs._Sender(udp, ('127.0.0.1', 15099))
        with mock.patch.object(obs.sys, 'platform', 'win32'):
            sender.send(b'G' * 188)
            self.assertFalse(sender.ready)
            sender.send(b'G' * 188)
            self.assertTrue(sender.ready)
        self.assertEqual(udp.sendto.call_count, 2)

    def test_receiver_accepts_only_canonical_private_ipv4(self):
        for value in ('127.0.0.1', '127.8.9.10', '10.0.0.1', '172.16.0.1', '172.31.255.254',
                      '192.168.1.221', '169.254.10.20', '100.64.0.1', '100.127.255.254'):
            with self.subTest(value=value):
                self.assertEqual(obs.validate_receiver(value), value)
        for value in ('8.8.8.8', '1.1.1.1', '172.15.0.1', '172.32.0.1', '100.63.255.255',
                      '100.128.0.1', '0.0.0.0', '224.0.0.1', '239.255.255.250', '255.255.255.255',
                      '192.168.001.5', '010.0.0.1', '10.1', '192.168.1.5 ', ' 192.168.1.5',
                      '192.168.1.5/24', 'localhost', 'obs-pc.local', '::1', 'fe80::1',
                      '::ffff:192.168.1.5', '', None, 3232235781):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'private IPv4 address, e.g. 192.168.1.20'):
                    obs.validate_receiver(value)

    def _run_main(self, argv):
        proc = mock.Mock()
        proc.stdout = io.BytesIO(bytes(range(188)) * 7)
        proc.poll.return_value = proc.wait.return_value = 0
        err = io.StringIO()
        # Windows socketpair() builds real TCP sockets in the stdlib. Replace
        # only the relay's socket constructor, leaving that module untouched.
        socket_factory = mock.MagicMock()
        with mock.patch.object(obs, 'socket', wraps=socket, socket=socket_factory), \
             mock.patch.object(obs.subprocess, 'Popen', return_value=proc) as popen, \
             mock.patch('sys.stderr', err):
            code = obs.main(argv)
        udp = socket_factory.return_value.__enter__.return_value
        return code, udp, popen, err.getvalue()

    def test_default_receiver_stays_on_loopback(self):
        code, udp, _popen, err = self._run_main(['--frame', 'fake-frame', '--port', '15120'])
        self.assertEqual(code, 0)
        self.assertEqual(udp.sendto.call_args.args[1], ('127.0.0.1', 15120))
        self.assertIn('udp://127.0.0.1:15120', err)
        self.assertNotIn('not encrypted', err)
        self.assertIn('Frame Control OBS stream is ready', err)

    def test_lan_receiver_gets_the_stream_with_an_unencrypted_warning(self):
        code, udp, _popen, err = self._run_main(['--frame', 'fake-frame', '--receiver', '192.168.1.20'])
        self.assertEqual(code, 0)
        self.assertEqual(udp.sendto.call_args.args[1], ('192.168.1.20', 15099))
        self.assertIn('udp://192.168.1.20:15099', err)
        self.assertIn('not encrypted', err)
        self.assertIn('Frame Control OBS stream is ready', err)

    def test_direct_srt_requires_private_lan_target_and_well_formed_stdin(self):
        key = b'ab' * 32 + b'\n'
        for receiver, data in [('127.0.0.1', key), ('8.8.8.8', key), ('obs.local', key),
                               ('10.1.2.3', b''), ('10.1.2.3', key[:-1]), ('10.1.2.3', b'&' * 64 + b'\n')]:
            with self.subTest(receiver=receiver), \
                 mock.patch('sys.stdin', io.TextIOWrapper(io.BytesIO(data))), \
                 mock.patch('sys.stderr', io.StringIO()) as errors, \
                 mock.patch.object(obs.subprocess, 'Popen') as popen:
                with self.assertRaises(SystemExit):
                    obs.main(['--srt', '--receiver', receiver])
                popen.assert_not_called()
                self.assertNotIn(key.decode().strip(), errors.getvalue())

    def test_direct_srt_uses_ssh_stdin_and_only_acknowledges_advancing_frames(self):
        key = b'ab' * 32 + b'\n'
        proc = mock.Mock()
        proc.stdout = io.BytesIO(b'frame=0\nprogress=continue\nframe=3\nframe=3\nframe=17\n')
        proc.wait.return_value = proc.poll.return_value = 0
        with mock.patch('sys.stdin', io.TextIOWrapper(io.BytesIO(key))), \
             mock.patch('sys.stderr', io.StringIO()) as errors, \
             mock.patch.object(obs.subprocess, 'Popen', return_value=proc) as popen, \
             mock.patch.object(obs, 'relay') as relay:
            self.assertEqual(obs.main(['--srt', '--receiver', '10.1.2.3', '--port', '15100']), 0)
        relay.assert_not_called()
        self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.PIPE)
        self.assertEqual(proc.stdin.write.call_args_list, [mock.call(key), mock.call(b'\n'), mock.call(b'\n')])
        command = popen.call_args.args[0][-1]
        self.assertIn('srt://10.1.2.3:15100?mode=caller&pbkeylen=32&enforced_encryption=1', command)
        self.assertIn('-muxdelay 0', command)
        self.assertIn('-g 15', command)
        self.assertEqual(errors.getvalue().count('stream is ready'), 1)
        self.assertNotIn(key.decode().strip(), str(popen.call_args) + errors.getvalue())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the headset runs Bash on Linux')
    def test_direct_sender_exits_on_control_eof_and_lost_acknowledgements(self):
        # Exercise the actual remote Bash supervisor. The stand-in takes the
        # preset through fd 3, writes one frame, then stays alive until stopped.
        with mock.patch.object(obs, 'STREAM_STALL', 1):
            command = obs.remote_command(srt_target=('192.168.1.20', 15099))
        command = command.replace('test -e /dev/video99', 'true')
        fake = """
ffmpeg() {
    IFS= read -r preset <&3
    [[ $preset =~ ^passphrase=[a-f0-9]{64}$ ]] || return 9
    echo "frame=1"
    exec sleep 20
}
"""
        for eof in (True, False):
            with self.subTest(eof=eof), subprocess.Popen(
                    ['bash', '-c', fake + command], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                proc.stdin.write(b'ab' * 32 + b'\n')
                proc.stdin.flush()
                if eof:
                    proc.stdin.close()
                self.assertEqual(proc.wait(timeout=5), 5)
                if not eof:
                    self.assertEqual(proc.stdout.read(), b'frame=1\n')

    def test_public_or_named_receiver_is_refused_before_ssh_starts(self):
        for value in ('8.8.8.8', 'obs-pc.local', '192.168.001.20'):
            with self.subTest(value=value), \
                 mock.patch.object(obs.subprocess, 'Popen') as popen, \
                 mock.patch('sys.stderr', io.StringIO()) as err:
                with self.assertRaises(SystemExit) as cm:
                    obs.main(['--frame', 'fake-frame', '--receiver', value])
                self.assertEqual(cm.exception.code, 2)
                self.assertIn('192.168.1.20', err.getvalue())
                popen.assert_not_called()

    def test_refused_broadcast_send_is_a_clear_error(self):
        udp = mock.Mock()
        udp.sendto.side_effect = PermissionError(13, 'Permission denied')
        sender = obs._Sender(udp, ('192.168.1.255', 15099))
        with self.assertRaisesRegex(RuntimeError, r'udp://192\.168\.1\.255:15099: Permission denied\. .*broadcast'):
            sender.send(b'G' * 188)

    @unittest.skipIf(sys.platform == 'win32', 'the fake SSH executable uses a POSIX shebang')
    def test_stall_exits_cleanly_even_while_app_control_pipe_stays_open(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            fake = directory / 'ssh'
            fake.write_text("#!/usr/bin/env python3\n"
                            "import signal,sys,time\n"
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                            "sys.stdout.buffer.write(b'G'*1316);sys.stdout.buffer.flush()\n"
                            "while True: time.sleep(1)\n")
            fake.chmod(0o755)
            wrapper = ("import importlib.util; "
                       f"s=importlib.util.spec_from_file_location('obs', {str(SCRIPT)!r}); "
                       "o=importlib.util.module_from_spec(s);s.loader.exec_module(o); "
                       "o.STARTUP_TIMEOUT=5; o.STREAM_STALL=o.CHILD_STOP_TIMEOUT=0.15; "
                       "o.main(['--frame','fake-frame','--control-stdin'])")
            env = {**os.environ, 'PATH': str(directory) + os.pathsep + os.environ.get('PATH', '')}
            process = subprocess.Popen([sys.executable, '-c', wrapper], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
            try:
                # Keep stdin OPEN: real Electron does this until the helper exits.
                self.assertEqual(process.wait(timeout=10), 1)
                error = process.stderr.read().decode(errors='replace')
                self.assertIn('video stopped', error)
                self.assertNotIn('Fatal Python error', error)
            finally:
                if process.poll() is None:
                    process.kill(); process.wait(timeout=5)
                process.stdin.close(); process.stderr.close()

    @unittest.skipIf(sys.platform == 'win32', 'the fake SSH executable uses a POSIX shebang')
    def test_relay_stops_its_ssh_child_on_app_signal_or_control_pipe(self):
        for mode in ('signal', 'control-pipe', 'watchdog-signal'):
            with self.subTest(mode=mode):
                self._check_stop_mode(mode)

    def _check_stop_mode(self, mode):
        with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            directory = Path(folder)
            stopped = directory / 'stopped'
            fake = directory / 'ssh'
            fake.write_text("#!/usr/bin/env python3\n"
                            "import os, signal, sys, time\n"
                            "def stop(*_):\n"
                            "    open(os.environ['FAKE_SSH_STOPPED'], 'w').close()\n"
                            "    sys.exit(255)\n"
                            "signal.signal(signal.SIGTERM, stop)\n"
                            "sys.stdout.buffer.write(b'G' * 1316)\n"
                            "sys.stdout.buffer.flush()\n"
                            "while True: time.sleep(1)\n")
            fake.chmod(0o755)
            receiver.bind(('127.0.0.1', 0))
            receiver.settimeout(8)
            env = {**os.environ, 'PATH': str(directory) + os.pathsep + os.environ.get('PATH', ''),
                   'FAKE_SSH_STOPPED': str(stopped)}
            arguments = [sys.executable, str(SCRIPT), '--frame', 'fake-frame',
                         '--port', str(receiver.getsockname()[1])]
            if mode == 'watchdog-signal':
                wrapper = (
                    'import importlib.util,signal; '
                    f's=importlib.util.spec_from_file_location("obs", {str(SCRIPT)!r}); '
                    'o=importlib.util.module_from_spec(s);s.loader.exec_module(o); '
                    'original=o.StreamWatchdog.packet; '
                    'o.StreamWatchdog.packet=lambda self:(original(self),signal.pthread_kill(self.thread.ident,signal.SIGTERM)); '
                    'raise SystemExit(o.main())'
                )
                arguments = [sys.executable, '-c', wrapper, *arguments[2:]]
            if mode == 'control-pipe':
                arguments.append('--control-stdin')
            process = subprocess.Popen(arguments,
                                       stdin=subprocess.PIPE if mode == 'control-pipe' else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env, start_new_session=True)
            try:
                packet, _ = receiver.recvfrom(1500)
                self.assertEqual(packet, b'G' * 1316)
                if mode == 'control-pipe':
                    process.stdin.close()
                    process.wait(timeout=8)
                    errors = process.stderr.read()
                else:
                    if mode != 'watchdog-signal':
                        process.send_signal(signal.SIGTERM)
                    _, errors = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 0, errors.decode())
                self.assertIn(b'Frame Control OBS stream is ready', errors)
                for _ in range(30):
                    if stopped.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(stopped.exists(), 'the SSH child survived relay shutdown')
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate(timeout=5)
                process.stdout.close()
                process.stderr.close()

    @unittest.skipIf(sys.platform == 'win32', 'the stand-in SSH script uses a POSIX shebang')
    def test_startup_and_stream_stalls_end_ssh_with_a_clear_error(self):
        for mode in ('startup', 'stream'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                directory = Path(folder)
                ready = directory / 'ready'
                fake = directory / 'ssh'
                fake.write_text("#!/usr/bin/env python3\n"
                                "import os, signal, sys, time\n"
                                "def stop(*_):\n"
                                "    open(os.environ['FAKE_SSH_STOPPED'], 'w').close()\n"
                                "    sys.exit(255)\n"
                                "signal.signal(signal.SIGTERM, stop)\n"
                                "if os.environ['FAKE_SSH_MODE'] == 'stream':\n"
                                "    sys.stdout.buffer.write(b'G' * 1316)\n"
                                "    sys.stdout.buffer.flush()\n"
                                "open(os.environ['FAKE_SSH_READY'], 'w').close()\n"
                                "while True: time.sleep(1)\n")
                fake.chmod(0o755)
                stopped = directory / 'stopped'
                env = {'PATH': str(directory) + os.pathsep + os.environ.get('PATH', ''),
                       'FAKE_SSH_STOPPED': str(stopped), 'FAKE_SSH_MODE': mode,
                       'FAKE_SSH_READY': str(ready)}
                real_popen = subprocess.Popen

                def start_ready(*args, **kwargs):
                    proc = real_popen(*args, **kwargs)
                    # Start the short watchdog clock after the stand-in installed
                    # its handler, independent of native interpreter launch time.
                    end = time.monotonic() + 5
                    while not ready.exists() and proc.poll() is None and time.monotonic() < end:
                        time.sleep(0.01)
                    if not ready.exists():
                        obs.stop_child(proc)
                        self.fail('Stand-in SSH did not finish startup')
                    return proc

                with mock.patch.dict(os.environ, env), \
                     mock.patch.object(obs.subprocess, 'Popen', side_effect=start_ready), \
                     mock.patch.object(obs, 'STARTUP_TIMEOUT', 0.3), \
                     mock.patch.object(obs, 'STREAM_STALL', 0.3):
                    with self.assertRaisesRegex(RuntimeError, 'no OBS video' if mode == 'startup' else 'video stopped'):
                        obs.main(['--frame', 'fake-frame'])
                self.assertTrue(stopped.exists(), 'SSH survived the relay timeout')

    def test_hardening_stop_child_signal_stop_frame_validation_and_wait_timeout(self):
        # 1. stop_child tolerates PermissionError on terminate and OSError/TimeoutExpired on kill/wait
        proc_perm = mock.Mock()
        proc_perm.poll.return_value = None
        proc_perm.terminate.side_effect = PermissionError('already exited on Windows')
        obs.stop_child(proc_perm)

        proc_hang = mock.Mock()
        proc_hang.poll.return_value = None
        proc_hang.wait.side_effect = [
            subprocess.TimeoutExpired('ssh', 5),
            subprocess.TimeoutExpired('ssh', 5),
        ]
        obs.stop_child(proc_hang)
        proc_hang.kill.assert_called_once()
        # Second wait must have a bounded timeout
        self.assertIsNotNone(proc_hang.wait.call_args_list[1].kwargs.get('timeout'))

        # 2. SignalStop.__enter__ closes descriptors if signal.set_wakeup_fd fails
        closed = []
        if os.name == 'nt':
            r_sock, w_sock = mock.Mock(), mock.Mock()
            r_sock.close.side_effect = lambda: closed.append('r')
            w_sock.close.side_effect = lambda: closed.append('w')
            w_sock.fileno.return_value = 99
            with mock.patch.object(obs.socket, 'socketpair', return_value=(r_sock, w_sock)), \
                 mock.patch.object(obs.signal, 'set_wakeup_fd', side_effect=ValueError('non-main thread')):
                with self.assertRaises(ValueError):
                    with obs.SignalStop():
                        pass
            self.assertEqual(sorted(closed), ['r', 'w'])
        else:
            with mock.patch.object(obs.os, 'pipe', return_value=(101, 102)), \
                 mock.patch.object(obs.os, 'set_blocking'), \
                 mock.patch.object(obs.os, 'close', side_effect=lambda fd: closed.append(fd)), \
                 mock.patch.object(obs.signal, 'set_wakeup_fd', side_effect=ValueError('non-main thread')):
                with self.assertRaises(ValueError):
                    with obs.SignalStop():
                        pass
            self.assertEqual(sorted(closed), [101, 102])

        # 3. SignalStop.requested() tolerates OSError from closed wakeup descriptor
        stop = obs.SignalStop()
        stop.stopped = False
        stop.read = mock.Mock(side_effect=OSError('bad fd'))
        self.assertFalse(stop.requested())

        # 4. --frame rejects control characters (e.g. NUL or ESC)
        with self.assertRaises(SystemExit) as cm:
            obs.main(['--frame', 'frame\x00evil'])
        self.assertEqual(cm.exception.code, 2)

        # 5. proc.wait(timeout=10) TimeoutExpired raises RuntimeError (caught by __main__)
        proc_wait = mock.Mock()
        proc_wait.stdout = io.BytesIO(b'G' * obs.DATAGRAM)
        proc_wait.stdout.close = mock.Mock(side_effect=OSError('already closed'))
        proc_wait.poll.return_value = 0
        proc_wait.wait.side_effect = subprocess.TimeoutExpired('ssh', 10)
        with mock.patch.object(obs.subprocess, 'Popen', return_value=proc_wait), \
             mock.patch.object(obs._Sender, 'send'):
            with self.assertRaisesRegex(RuntimeError, 'timed out|did not exit'):
                obs.main(['--frame', 'fake-frame'])

        # 6. relay drains multiple datagrams when a source returns > DATAGRAM bytes
        class BigSource:
            def __init__(self):
                self.chunks = [b'G' * (obs.DATAGRAM * 2)]
            def read(self, _n):
                return self.chunks.pop(0) if self.chunks else b''
        receiver = Receiver()
        total = obs.relay(BigSource(), receiver)
        self.assertEqual(total, obs.DATAGRAM * 2)
        self.assertEqual(len(receiver.chunks), 2)


if __name__ == '__main__':
    unittest.main()
