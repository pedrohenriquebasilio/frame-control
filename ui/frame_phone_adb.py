"""Private, session-only Android wireless debugging transport for the VR panel."""
from contextlib import contextmanager
import hashlib
import io
import ipaddress
import os
from pathlib import Path
import re
import select
import socket
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import urlopen


# Debian 13 (trixie) main/binary-arm64/Packages, signed InRelease 2026-11-21.
# Only these regular files are used. No package manager, scripts or system install.
DEBIAN = 'https://deb.debian.org/debian/pool/main/'
ARCHIVE = 'https://snapshot.debian.org/archive/debian/20261122T000000Z/pool/main/'
TOOLS = 'a/android-platform-tools/'
LIB = 'aarch64-linux-gnu/'
PACKAGES = (
    (TOOLS + 'adb_34.0.5-12_arm64.deb',
     '1c9bc121a1d30a5c86b9624da3743e240266014f5030ecd463208cdb31d83d50',
     ('android-sdk/platform-tools/adb',)),
    ('a/android-platform-external-boringssl/android-libboringssl_14.0.0+r45-2_arm64.deb',
     '6dd20f2d7ad3cdff7c80d8076feea6258c8e9f0a0a23ad85d447eeb3e7f11c36',
     (LIB + 'android/libcrypto.so.0', LIB + 'android/libssl.so.0')),
    (TOOLS + 'android-libbase_34.0.5-12_arm64.deb',
     '1b1460faa12cf04611cb58ff02808608fd2e3be642b72752a189c4ab84112a20', (LIB + 'android/libbase.so.0',)),
    (TOOLS + 'android-libcutils_34.0.5-12_arm64.deb',
     '683ec66783e0d54e91bee661af7f758528b2c85163d585ae936d1cfd5bf8d661', (LIB + 'android/libcutils.so.0',)),
    (TOOLS + 'android-liblog_34.0.5-12_arm64.deb',
     '7ce80b00c4592d0021ce2973d922f1c014fbbe33a289690732dfb556bfbbec96', (LIB + 'android/liblog.so.0',)),
    (TOOLS + 'android-libziparchive_34.0.5-12_arm64.deb',
     'fe92ec46af11b26bcb51d107d7e016fdaa9fa60186bcda7289ada0be05e67b11', (LIB + 'android/libziparchive.so.0',)),
    ('p/protobuf/libprotobuf32t64_3.21.12-11+deb13u1_arm64.deb',
     '51bf38fcca667be0deef732a903563ee6ffa9bfc04433310c2c49e4c92d06b09', (LIB + 'libprotobuf.so.32.0.12',)),
)
VERSION = '5.1'
SERVER = f'https://github.com/Genymobile/scrcpy/releases/download/v{VERSION}/scrcpy-server-v{VERSION}'
SERVER_SHA = '7adb82c9634e015df3b34d7eef44a2a0fde4cd2a5d302a886e438e47f15c1739'
PRIVATE = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def endpoint(text):
    match = re.fullmatch(r'([0-9.]{7,15}):([0-9]{4,5})', text if isinstance(text, str) else '')
    if match:
        try:
            ip = ipaddress.IPv4Address(match[1])
            port = int(match[2])
            if any(ip in net for net in PRIVATE) and 1024 <= port <= 65535 and port != 5555:
                return str(ip), port
        except ValueError:
            pass
    raise ValueError('Enter the private Wi-Fi IPv4 address and port shown on the phone.')


def verified(url, digest, cache):
    path = cache / digest
    limit = 4 << 20
    if path.is_file() and path.stat().st_size <= limit:
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() == digest:
            return data
    try:
        response = urlopen(url, timeout=12)
    except HTTPError as exc:
        # Debian moves superseded versions out of the live mirror. Keep the
        # exact same package and digest when this happens.
        if exc.code != 404 or not url.startswith(DEBIAN):
            raise
        exc.close()
        response = urlopen(ARCHIVE + url[len(DEBIAN):], timeout=12)
    with response:
        data = response.read(limit + 1)
    if len(data) > limit or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('Phone tool verification failed.')
    with tempfile.TemporaryDirectory(dir=cache) as staging:
        out = Path(staging) / 'download'
        out.write_bytes(data)
        os.replace(out, path)
    return data


def unpack(data, files, directory):
    # Pinned .deb files are ar archives. Read data.tar.xz in memory to avoid
    # following package paths, symlinks or a mutable file after verification.
    archive = io.BytesIO(data)
    if archive.read(8) == b'!<arch>\n':
        while header := archive.read(60):
            size = int(header[48:58])
            if header[:16].strip() == b'data.tar.xz':
                with tarfile.open(fileobj=io.BytesIO(archive.read(size)), mode='r:xz') as tar:
                    for name in files:
                        member = tar.getmember('./usr/lib/' + name)
                        if not member.isfile():
                            raise ValueError('Unexpected phone tool archive.')
                        dest = directory / Path(name).name.replace('libprotobuf.so.32.0.12', 'libprotobuf.so.32')
                        dest.write_bytes(tar.extractfile(member).read())
                return
            archive.seek(size + size % 2, 1)
    raise ValueError('Missing phone tool archive.')


def prepare(directory, stopped):
    cache = Path.home() / '.cache/frame-control/phone-screen'
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    for path, digest, files in PACKAGES:
        if stopped.is_set():
            raise InterruptedError
        unpack(verified(DEBIAN + path, digest, cache), files, directory)
    (directory / 'adb').chmod(0o700)
    return verified(SERVER, SERVER_SHA, cache)


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


def request(sock, service):
    data = service.encode('ascii')
    sock.sendall(b'%04x' % len(data) + data)
    if exact(sock, 4) != b'OKAY':
        raise ConnectionError


def tls_bridge(listener, address, stopped):
    """Allow one Wireless debugging connection. Ordinary adb connect would
    also accept a legacy plaintext adbd. Require the STLS upgrade on this
    same connection, then leave the TLS handshake and data to stock ADB.
    """
    try:
        with listener.accept()[0] as local, socket.create_connection(address, timeout=6) as phone:
            listener.close()
            local.settimeout(6)
            phone.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            hello = exact(local, 24)
            length = struct.unpack_from('<I', hello, 12)[0]
            if hello[:4] != b'CNXN' or length > 4096:
                return
            phone.sendall(hello + exact(local, length))
            upgrade = exact(phone, 24)
            if upgrade[:4] != b'STLS' or upgrade[12:16] != bytes(4):
                return
            local.sendall(upgrade)
            while not stopped.is_set():
                for source in select.select([local, phone], [], [], .5)[0]:
                    chunk = source.recv(65536)
                    if not chunk:
                        return
                    (phone if source is local else local).sendall(chunk)
    except OSError:
        pass


class Debugger:
    """One foreground adb server, a fresh key and private Unix sockets.
    No discovery, shared adb server, tcp forwards, command-line data or logs.
    """
    def __init__(self, directory, stopped):
        self.directory, self.stopped = directory, stopped
        self.path = str(directory / 'server')
        self.serial = 'localfilesystem:' + str(directory / 'transport')
        self.proc = None
        self.closed = threading.Event()

    def __enter__(self):
        home = str(self.directory)
        env = dict(HOME=home, TMPDIR=home, LD_LIBRARY_PATH=home, PATH='/usr/bin:/bin',
                   ADB_USB='0', ADB_EMU='0', ADB_MDNS='0', ADB_MDNS_AUTO_CONNECT='0')
        self.proc = subprocess.Popen([str(self.directory / 'adb'), '-L', 'localfilesystem:' + self.path,
                                      'server', 'nodaemon'], env=env, cwd=home,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if self.proc.poll() is not None or self.stopped.wait(.05):
                    break
                if os.path.exists(self.path) and self.query('host:version') == b'0029':
                    return self
            raise ConnectionError
        except BaseException:
            self.close()
            raise

    def close(self):
        self.closed.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def __exit__(self, *args):
        self.close()

    @contextmanager
    def channel(self, service, device=True, timeout=12):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(timeout)
            sock.connect(self.path)
            if device:
                request(sock, 'host:transport:' + self.serial)
            request(sock, service)
            yield sock

    def query(self, service):
        with self.channel(service, device=False) as sock:
            size = exact(sock, 4)
            if size == b'FAIL':
                raise ConnectionError
            return exact(sock, int(size, 16))

    def pair(self, address, code):
        host = '%s:%d' % address
        if not self.query(f'host:pair:{code}:{host}').startswith(f'Successfully paired to {host} [guid='.encode()):
            raise ConnectionError

    def connect(self, address):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.directory / 'transport'))
            listener.listen(1)
            listener.settimeout(8)
            threading.Thread(target=tls_bridge, args=(listener, address, self.closed), daemon=True).start()
            if self.query('host:connect:' + self.serial) != ('connected to ' + self.serial).encode():
                raise ConnectionError
        # We never reconnect. The active transport no longer needs the key files.
        for name in ('adbkey', 'adbkey.pub', 'adb_known_hosts.pb'):
            (self.directory / '.android' / name).unlink(missing_ok=True)

    def push(self, name, data):
        # ADB sync v1. Only the verified server and a generated path are used.
        with self.channel('sync:') as sock:
            path = (name + ',33216').encode()  # regular file, mode 0700
            sock.sendall(b'SEND' + struct.pack('<I', len(path)) + path)
            for index in range(0, len(data), 65536):
                chunk = data[index:index + 65536]
                sock.sendall(b'DATA' + struct.pack('<I', len(chunk)) + chunk)
            sock.sendall(b'DONE' + struct.pack('<I', int(time.time())))
            if exact(sock, 8) != b'OKAY' + bytes(4):
                raise ConnectionError

    def remove(self, name):
        try:
            with self.channel('shell:rm -f ' + name, timeout=1) as sock:
                sock.recv(1)
        except OSError:
            pass  # scrcpy's own CleanUp process normally already unlinked it
