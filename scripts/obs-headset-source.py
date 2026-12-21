#!/usr/bin/env python3
"""Send the Frame's SteamVR mirror and output audio to an OBS Media Source.

By default the MPEG-TS packets go to this computer's loopback, where OBS opens
udp://127.0.0.1:15099 with input format mpegts. --receiver sends them instead
to one private-network IPv4 address, such as a streaming PC on the same LAN;
OBS on that computer opens udp://0.0.0.0:15099. UDP is not encrypted.
With --srt the Frame sends encrypted MPEG-TS straight to an OBS listener.
This process never binds a listening socket.
"""
import argparse
from contextlib import nullcontext
import ipaddress
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time


PACKET = 188
DATAGRAM = PACKET * 7
STARTUP_TIMEOUT = 20
STREAM_STALL = 10
CHILD_STOP_TIMEOUT = 5

SSH_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
SSH_KEY_ALIAS_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
SSH_HOSTNAME_RE = re.compile(r'^[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}(?:%%[A-Za-z0-9._-]{1,32})?$')
ALLOWED_SSH_OPTIONS = {
    'hostname': 'HostName',
    'userknownhostsfile': 'UserKnownHostsFile',
    'hostkeyalias': 'HostKeyAlias',
    'port': 'Port',
    'user': 'User',
    'stricthostkeychecking': 'StrictHostKeyChecking',
    'hashknownhosts': 'HashKnownHosts',
}
FORBIDDEN_KNOWN_HOSTS = {'none', '/dev/null', 'nul', 'nul:', '//./nul'}
BAD_PATH_CHARS = frozenset('%"\'`;|&$<>')
# Private IPv4 ranges a receiver may use. Keep in step with app/obs-source.js.
RECEIVER_NETWORKS = tuple(ipaddress.IPv4Network(n) for n in (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
    '169.254.0.0/16', '100.64.0.0/10'))
RECEIVER_HINT = "Enter the receiving computer's private IPv4 address, e.g. 192.168.1.20."


def _has_control_or_space(value):
    return any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)


def validate_ssh_hostname(value):
    if (not isinstance(value, str) or not SSH_HOSTNAME_RE.fullmatch(value)
            or '..' in value or value.lower().endswith('.invalid')):
        raise ValueError(f'Invalid SSH HostName: {value!r}')
    base, sep, _zone = value.partition('%%')
    if sep and ':' not in base:
        raise ValueError(f'Invalid SSH HostName zone: {value!r}')
    if ':' in base:
        try:
            ipaddress.ip_address(base)
        except ValueError as exc:
            raise ValueError(f'Invalid SSH IPv6 HostName: {value!r}') from exc
    return value


def validate_receiver(value):
    """Accept one canonical private IPv4 address; never resolve a hostname."""
    try:
        address = ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, ValueError, TypeError):
        address = None
    if (address is None or str(address) != value
            or not any(address in network for network in RECEIVER_NETWORKS)):
        raise ValueError(f'Invalid receiver {value!r}. {RECEIVER_HINT}')
    return value


def validate_known_hosts_file(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 512
            or value.startswith('-') or _has_control_or_space(value)
            or any(c in BAD_PATH_CHARS for c in value)):
        raise ValueError(f'Invalid SSH UserKnownHostsFile: {value!r}')
    parts = re.split(r'[/\\]', value)
    if '..' in parts:
        raise ValueError(f'Invalid SSH UserKnownHostsFile: {value!r}')
    normalized = value.replace('\\', '/').lower()
    if normalized in FORBIDDEN_KNOWN_HOSTS or normalized.endswith('/dev/null'):
        raise ValueError(f'Unsafe SSH UserKnownHostsFile: {value!r}')
    return value


def validate_ssh_port(value):
    if isinstance(value, bool):
        raise ValueError('Invalid SSH Port')
    if isinstance(value, str):
        if not (value.isascii() and value.isdigit()):
            raise ValueError(f'Invalid SSH Port: {value!r}')
        port = int(value)
    elif isinstance(value, int):
        port = value
    else:
        raise ValueError(f'Invalid SSH Port: {value!r}')
    if not 1 <= port <= 65535:
        raise ValueError(f'SSH Port must be between 1 and 65535, got {port}')
    return port


def build_ssh_route_args(ssh_options=(), ssh_port=None):
    """Validate and translate allowlisted SSH route options into ssh argv flags."""
    route_args = []
    seen = set()
    port = None
    for raw in ssh_options or ():
        if not isinstance(raw, str) or '=' not in raw:
            raise ValueError(f'Malformed SSH option: {raw!r}')
        key, _, value = raw.partition('=')
        if not key or _has_control_or_space(key):
            raise ValueError(f'Invalid SSH option name: {key!r}')
        canonical = ALLOWED_SSH_OPTIONS.get(key.lower())
        if canonical is None:
            raise ValueError(f'Unsupported SSH option: {key!r}')
        if canonical in seen:
            raise ValueError(f'Duplicate SSH option: {canonical}')
        if canonical == 'HostName':
            validate_ssh_hostname(value)
            route_args.extend(['-o', f'HostName={value}'])
        elif canonical == 'UserKnownHostsFile':
            validate_known_hosts_file(value)
            route_args.extend(['-o', f'UserKnownHostsFile={value}'])
        elif canonical == 'HostKeyAlias':
            if not SSH_KEY_ALIAS_RE.fullmatch(value):
                raise ValueError(f'Invalid SSH HostKeyAlias: {value!r}')
            route_args.extend(['-o', f'HostKeyAlias={value}'])
        elif canonical == 'User':
            if not SSH_NAME_RE.fullmatch(value):
                raise ValueError(f'Invalid SSH User: {value!r}')
            route_args.extend(['-o', f'User={value}'])
        elif canonical == 'StrictHostKeyChecking':
            if value not in ('yes', 'accept-new'):
                raise ValueError(f'Unsupported StrictHostKeyChecking value: {value!r}')
            route_args.extend(['-o', f'StrictHostKeyChecking={value}'])
        elif canonical == 'HashKnownHosts':
            if value not in ('no', 'yes'):
                raise ValueError(f'Unsupported HashKnownHosts value: {value!r}')
            route_args.extend(['-o', f'HashKnownHosts={value}'])
        elif canonical == 'Port':
            port = validate_ssh_port(value)
        seen.add(canonical)
    if ssh_port is not None:
        if 'Port' in seen:
            raise ValueError('Duplicate SSH option: Port')
        port = validate_ssh_port(ssh_port)
        seen.add('Port')
    if port is not None:
        route_args.extend(['-p', str(port)])
    return route_args


def resolve_ssh():
    """Use ssh from PATH, falling back to Windows' built-in OpenSSH client."""
    if sys.platform != 'win32':
        return 'ssh'
    try:
        if shutil.which('ssh'):
            return 'ssh'
    except AttributeError:
        pass  # mocked sys.platform='win32' on non-Windows Python 3.12 lacks _winapi
    for root_var in ('SystemRoot', 'WINDIR'):
        root = os.environ.get(root_var)
        if root:
            candidate = os.path.join(root, 'System32', 'OpenSSH', 'ssh.exe')
            if os.path.isfile(candidate):
                return candidate
    return 'ssh'


def build_ssh_command(frame, command, ssh_options=(), ssh_port=None):
    route_args = build_ssh_route_args(ssh_options, ssh_port)
    return [resolve_ssh(), '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
            '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
            '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2',
            *route_args, frame, 'bash', '-lc', shlex.quote(command)]


def recovery_guard(expected):
    """Check the same Steam login before starting either encoder on a retry."""
    if expected != 'start' and not re.fullmatch('[0-9a-f]{64}', expected):
        raise ValueError('Invalid OBS recovery session')
    # Compare file generations, never read login credentials or return account
    # IDs. A Steam restart or even a login file rewrite requires a new Start.
    return f"""
session=
if pid=$(cat "$HOME/.steam/steam.pid" 2>/dev/null) && [[ $pid =~ ^[1-9][0-9]*$ ]] &&
   kill -0 "$pid" 2>/dev/null &&
   stamp=$(stat -Lc '%d:%i:%z' "$HOME/.steam/steam.pid" "$HOME/.steam/steam/config/loginusers.vdf" 2>/dev/null) &&
   read -r boot < /proc/sys/kernel/random/boot_id; then
    session=$(printf '%s' "$UID:$boot:$pid:$stamp" | sha256sum)
    session=${{session%% *}}
fi
if [[ {expected} == start ]]; then
    echo "Frame Control OBS session $session" >&2
elif [[ $session != {expected} ]]; then
    echo 'Frame Control OBS session changed' >&2
    exit 6
fi
"""


def remote_command(height=720, fps=30, audio=True, srt_target=None):
    if height not in (720, 1080) or fps not in (30, 60):
        raise ValueError('height must be 720 or 1080; fps must be 30 or 60')
    rate = 3 if height == 720 else 6
    clock = '-thread_queue_size 1024 -use_wallclock_as_timestamps 1'
    video = f'{clock} -f v4l2 -video_size 1920x1080 -i /dev/video99'
    # Opening Pulse after V4L2 leaves a gap after the first video timestamp.
    # On the Frame this can stall capture every 200 ms and make the fps
    # filter repeat pictures. Open Pulse first, keeping video first in MPEG-TS.
    sound = f'{clock} -f pulse -i @DEFAULT_MONITOR@ ' if audio else ''
    maps = '-map 1:v:0 -map 0:a:0' if audio else '-map 0:v:0'
    # Two filter and x264 slice threads avoid thread oversubscription on the
    # Frame's 8-core ARM64 CPU while keeping bicubic scaling and zero-latency headroom.
    # OBS keeps the wait for its first keyframe as delay for as long as the
    # Media Source stays open, so send one every half second.
    encode = (f'-vf fps={fps},scale=-2:{height},format=yuv420p '
              f'-c:v libx264 -threads:v 2 -preset ultrafast -tune zerolatency -g {fps // 2} -bf 0 '
              f'-b:v {rate}M -maxrate {rate}M -bufsize {rate}M '
              '-x264-params repeat-headers=1')
    if audio:
        encode += ' -af aresample=async=1 -c:a aac -b:a 160k'
    # Include the PES length when it fits, so a receiver can finish the
    # current picture without waiting for the next one to start. With the
    # default 0.7 s mux delay, MPEG-TS holds AAC for up to 0.35 s to fill PES
    # packets, and OBS waits for that audio before it shows the picture.
    setup = ("export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}; "
             "test -e /dev/video99 || { echo 'SteamVR mirror /dev/video99 is missing' >&2; exit 3; }; ")
    ffmpeg = (f'ffmpeg -hide_banner -loglevel warning -nostdin -filter_threads 2 {sound}{video} '
              f'{maps} {encode} -f mpegts -muxdelay 0 -omit_video_pes_length 0 -flush_packets 1')
    if srt_target is None:
        return setup + ffmpeg + ' -'
    host, port = srt_target
    url = (f'srt://{validate_receiver(host)}:{port}?mode=caller&pbkeylen=32'
           '&enforced_encryption=1&pkt_size=1316')
    # A short Bash here-string gives FFmpeg a preset on a private descriptor.
    # Never put the key in argv, the environment, progress, or diagnostics.
    # Unlike a pipe output, direct SRT can outlive SSH. Require acknowledgements
    # from the helper and stop just this encoder on EOF or a lost connection.
    return setup + f"""
set +x
unset FFREPORT
IFS= read -r key && [[ $key =~ ^[0-9a-f]{{64}}$ ]] || exit 4
{ffmpeg} -nostats -progress pipe:1 -fpre /dev/fd/3 {shlex.quote(url)} 3<<<"passphrase=$key" </dev/null 2>/dev/null &
encoder=$!
unset key
trap 'kill -KILL "$encoder" 2>/dev/null || :; wait "$encoder" 2>/dev/null || :' EXIT
SECONDS=0
while kill -0 "$encoder" 2>/dev/null; do
    if IFS= read -r -t 1; then
        SECONDS=0
    elif (( $? <= 128 || SECONDS >= {STREAM_STALL} )); then
        exit 5
    fi
done
trap - EXIT
wait "$encoder"
"""


def monitor_srt(proc, key, watchdog):
    """SSH carries only the key, progress and acknowledgements in direct mode."""
    frames = 0
    try:
        proc.stdin.write(key)
        proc.stdin.flush()
        for line in proc.stdout:
            match = re.fullmatch(rb'frame=\s*(\d+)\s*', line)
            if not match or int(match[1]) <= frames:
                continue
            proc.stdin.write(b'\n')
            proc.stdin.flush()
            if not frames:
                print('Frame Control OBS stream is ready', file=sys.stderr, flush=True)
            frames = int(match[1])
            watchdog.packet()
    except BrokenPipeError:
        pass  # SSH ended. The caller reports its exit or an intentional Stop.
    return frames


def relay(source, destination, on_packet=None, preview=None):
    """Preserve 188-byte MPEG-TS packet boundaries in UDP datagrams."""
    # BufferedReader.read waits for a full datagram, often until the next
    # frame arrives. Drain the pipe now and carry only an incomplete packet.
    read = getattr(source, 'read1', source.read)
    pending = b''
    total = 0
    while data := read(64 * 1024):
        data = pending + data
        end = len(data) // PACKET * PACKET
        for start in range(0, end, DATAGRAM):
            destination.send(data[start:min(start + DATAGRAM, end)])
        if end and on_packet:
            on_packet()
        if end and preview:
            preview.offer(data[:end])
        pending = data[end:]
        total += end
    if pending:
        raise RuntimeError('Frame stream ended with an incomplete MPEG-TS packet')
    return total


def stop_child(proc):
    """Bound cleanup even if a stalled SSH process does not handle termination."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=CHILD_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=CHILD_STOP_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            pass
    except OSError:
        pass  # another shutdown path already reaped it or access denied on exit race


class Preview:
    """Copy transport packets to Electron's private pipe only while Live is on."""

    def __init__(self, fd):
        self.fd = fd
        self.enabled = False
        self.chunks = queue.Queue(maxsize=8)
        threading.Thread(target=self._write, daemon=True).start()

    def offer(self, data):
        if self.enabled:
            try:
                self.chunks.put_nowait(data)
            except queue.Full:
                # Never wait for a stalled preview. Electron times out and
                # can reconnect to Live without interrupting the OBS sender.
                self.enabled = False

    def _write(self):
        try:
            while True:
                data = memoryview(self.chunks.get())
                if self.enabled:
                    while data:
                        written = os.write(self.fd, data)
                        if not written:
                            return
                        data = data[written:]
        except OSError:
            self.enabled = False


def watch_control(fd, proc, stopped, preview=None):
    """A desktop app closes its pipe to stop SSH, including on Windows.

    Windows TerminateProcess does not run Python's finally block. The pipe also
    closes if the app crashes, so the SSH connection is closed in either case.
    Read the descriptor directly: a blocked daemon must not hold sys.stdin's
    buffered-I/O lock when a timeout makes the main thread exit.
    """
    try:
        while True:
            command = os.read(fd, 1)
            if not preview or command not in (b'0', b'1'):
                break
            preview.enabled = command == b'1'
    except OSError:
        pass
    stopped.set()
    stop_child(proc)


class StreamWatchdog:
    """Close SSH if the first packet or a later packet takes too long."""

    def __init__(self, proc, startup=None, stall=None, stop_requested=None):
        self.proc = proc
        self.stop_requested = stop_requested or (lambda: False)
        self.startup = STARTUP_TIMEOUT if startup is None else startup
        self.stall = STREAM_STALL if stall is None else stall
        self.condition = threading.Condition()
        self.last_packet = time.monotonic()
        self.ready = False
        self.closed = False
        self.reason = ''
        self.thread = threading.Thread(target=self._watch, daemon=True)
        self.thread.start()

    def packet(self):
        with self.condition:
            self.ready = True
            self.last_packet = time.monotonic()
            self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join(timeout=1)

    def _watch(self):
        with self.condition:
            while not self.closed:
                if self.stop_requested():
                    break
                left = self.last_packet + (self.stall if self.ready else self.startup) - time.monotonic()
                if left <= 0:
                    self.reason = (f'The Frame sent no OBS video for {self.startup:g} seconds' if not self.ready
                                   else f'The Frame OBS video stopped for {self.stall:g} seconds')
                    break
                self.condition.wait(min(left, 0.1))
            else:
                return
        stop_child(self.proc)


class SignalStop:
    """Wake a reader even when the OS delivers SIGTERM to a worker thread.

    Python runs handlers on the main thread, which may be blocked in read().
    Its low-level signal handler writes the wakeup descriptor immediately;
    the watchdog can consume that byte and terminate SSH to unblock read().
    """
    def __enter__(self):
        self.stopped = False
        if os.name == 'nt':
            self.reader, self.writer = socket.socketpair()
            self.reader.setblocking(False)
            self.writer.setblocking(False)
            self.read = lambda: self.reader.recv(64)
            descriptor = self.writer.fileno()
        else:
            self.reader, self.writer = os.pipe()
            os.set_blocking(self.reader, False)
            os.set_blocking(self.writer, False)
            self.read = lambda: os.read(self.reader, 64)
            descriptor = self.writer
        try:
            self.previous_fd = signal.set_wakeup_fd(descriptor, warn_on_full_buffer=False)
            try:
                self.previous_handler = signal.signal(signal.SIGTERM, self._signal)
            except BaseException:
                try:
                    signal.set_wakeup_fd(self.previous_fd)
                except (OSError, ValueError):
                    pass
                raise
        except BaseException:
            self._close_descriptors()
            raise
        return self

    def _close_descriptors(self):
        if os.name == 'nt':
            for sock in (self.reader, self.writer):
                try:
                    sock.close()
                except OSError:
                    pass
        else:
            for fd in (self.reader, self.writer):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _signal(self, *_):
        self.stopped = True

    def requested(self):
        try:
            if signal.SIGTERM in self.read():
                self.stopped = True
        except (BlockingIOError, OSError):
            pass
        return self.stopped

    def __exit__(self, *_):
        try:
            signal.set_wakeup_fd(self.previous_fd)
            signal.signal(signal.SIGTERM, self.previous_handler)
        finally:
            self._close_descriptors()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frame', default='frame', help='SSH host or alias (default: frame)')
    parser.add_argument('--port', type=int, default=15099, help='OBS port (default: 15099)')
    parser.add_argument('--receiver', default='127.0.0.1', metavar='IPV4',
                        help='private IPv4 address of the computer running OBS (default: 127.0.0.1)')
    parser.add_argument('--srt', action='store_true',
                        help='direct encrypted SRT to --receiver, read 64 lowercase hex digits and a newline from stdin')
    parser.add_argument('--height', type=int, choices=(720, 1080), default=720)
    parser.add_argument('--fps', type=int, choices=(30, 60), default=30)
    parser.add_argument('--no-audio', action='store_true', help='video only when the Frame audio monitor is unavailable')
    parser.add_argument('--ssh-option', action='append', default=[], metavar='KEY=VALUE',
                        help='verified SSH route option (allowlisted keys only)')
    parser.add_argument('--ssh-port', type=int, default=None, help='verified SSH port for the Frame connection')
    parser.add_argument('--control-stdin', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--recovery-session', help=argparse.SUPPRESS)
    parser.add_argument('--preview-stdout', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error('port must be between 1024 and 65535')
    if (not args.frame or args.frame.startswith('-')
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in args.frame)):
        parser.error('frame must be one SSH host or alias')
    try:
        validate_receiver(args.receiver)
    except ValueError as exc:
        parser.error(str(exc))
    target = (args.receiver, args.port)
    if args.srt:
        if ipaddress.IPv4Address(args.receiver).is_loopback or args.preview_stdout:
            parser.error('direct SRT requires a LAN receiver and cannot relay a preview')
        if sys.stdin.isatty():
            parser.error('pipe the generated SRT passphrase to stdin')
        key = sys.stdin.buffer.readline(66)
        if not re.fullmatch(rb'[0-9a-f]{64}\n', key):
            parser.error('invalid SRT passphrase on stdin')
    command = remote_command(args.height, args.fps, not args.no_audio, target if args.srt else None)
    try:
        if args.recovery_session is not None:
            command = recovery_guard(args.recovery_session) + command
        ssh = build_ssh_command(args.frame, command, args.ssh_option, args.ssh_port)
    except ValueError as exc:
        parser.error(str(exc))
    protocol = 'srt' if args.srt else 'udp'
    print(f'Sending Frame view to {protocol}://{args.receiver}:{args.port} for OBS; press Ctrl+C to stop.', file=sys.stderr)
    if not args.srt and not ipaddress.IPv4Address(args.receiver).is_loopback:
        print('This stream is not encrypted: anyone on the network path can watch and hear it.', file=sys.stderr)
    # The signal handler must return normally, including when delivered inside
    # a packet/I/O callback. The watchdog terminates SSH to unblock the reader.
    with SignalStop() as shutdown:
        with (nullcontext() if args.srt else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as udp:
            options = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
            proc = subprocess.Popen(ssh, stdin=subprocess.PIPE if args.srt else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, **options)
            stopped = threading.Event()
            watchdog = None
            try:
                watchdog = StreamWatchdog(proc, stop_requested=shutdown.requested)
                preview = Preview(sys.stdout.fileno()) if args.control_stdin and args.preview_stdout else None
                if args.control_stdin:
                    threading.Thread(target=watch_control, args=(sys.stdin.fileno(), proc, stopped, preview), daemon=True).start()
                if args.srt:
                    amount = monitor_srt(proc, key, watchdog)
                else:
                    amount = relay(proc.stdout, _Sender(udp, target), watchdog.packet, preview)
                try:
                    code = proc.wait(timeout=10)
                except subprocess.TimeoutExpired as exc:
                    if stopped.is_set() or shutdown.stopped:
                        return 0
                    raise RuntimeError('Frame SSH stream did not exit cleanly (timed out)') from exc
                if stopped.is_set() or shutdown.stopped:
                    return 0
                if watchdog.reason:
                    raise RuntimeError(watchdog.reason)
                if args.srt and (code or not amount):
                    raise RuntimeError(f'Encrypted SRT stopped (SSH exit {code}). Check SteamVR and SRT support. '
                                       'Open the private URL in OBS first, check the firewall, then start again.')
                if code or not amount:
                    raise RuntimeError(f'Frame stream stopped (SSH exit {code}; {amount} bytes). '
                                       'Check SteamVR and the audio monitor; try --no-audio if needed.')
                return 0
            except KeyboardInterrupt:
                return 0
            finally:
                if watchdog is not None:
                    watchdog.close()
                stop_child(proc)
                if args.srt:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass


class _Sender:
    def __init__(self, sock, target):
        self.sock, self.target = sock, target
        self.ready = False

    def send(self, data):
        try:
            self.sock.sendto(data, self.target)
        except ConnectionResetError:
            # Winsock can report a previous ICMP "port unreachable" here while
            # OBS is closed. Keep sending so opening the receiver can recover.
            if sys.platform != 'win32':
                raise
            return
        except OSError as exc:
            # Linux refuses a subnet broadcast address with EACCES; a missing
            # route gives ENETUNREACH. Report the target, not a traceback.
            host, port = self.target
            hint = (' Use the receiving computer\'s own address, not a broadcast address.'
                    if isinstance(exc, PermissionError) else '')
            raise RuntimeError(f'Could not send to udp://{host}:{port}: {exc.strerror or exc}.{hint}') from exc
        if not self.ready:
            self.ready = True
            print('Frame Control OBS stream is ready', file=sys.stderr, flush=True)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
