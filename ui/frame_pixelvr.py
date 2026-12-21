"""Read-only Pixel VR Player startup check. Also sent verbatim to isolated Python on the Frame."""
import json
import os
from pathlib import Path
import re
import stat
import struct


# Only public FFmpeg SONAMEs may leave the headset or be used as filenames.
FFMPEG = {
    'libavformat': (61, 62), 'libavcodec': (61, 62), 'libavutil': (59, 60),
    'libswscale': (8, 9), 'libswresample': (5, 6),
}
LIBRARIES = tuple(f'{name}.so.{major}' for name, majors in FFMPEG.items() for major in majors)
VERSION = r'v?[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'
BUILD = r'[0-9]{8}(?:\.[0-9]{1,12})?'


def _field(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _needed(binary):
    """Read ELF64 PT_DYNAMIC directly. Never invoke ldd, the interpreter or the app."""
    size = os.fstat(binary.fileno()).st_size

    def read(offset, length):
        if offset + length > size or length > 65536:
            raise ValueError
        binary.seek(offset)
        return binary.read(length)

    header = read(0, 64)
    if (header[:7] != b'\x7fELF\x02\x01\x01' or header[18:20] != b'\xb7\x00'
            or struct.unpack_from('<H', header, 16)[0] not in (2, 3)):
        raise ValueError
    start, = struct.unpack_from('<Q', header, 32)
    stride, count = struct.unpack_from('<HH', header, 54)
    if stride != 56 or count > 128:
        raise ValueError
    loads = []
    dynamic = b''
    for kind, _, offset, address, _, length, _, _ in struct.iter_unpack('<II6Q', read(start, count * stride)):
        if kind == 1:  # PT_LOAD maps the virtual string table address to file data
            loads.append((address, offset, length))
        elif kind == 2:  # PT_DYNAMIC
            dynamic = read(offset, length)
    names = []
    table = table_size = 0
    for tag, value in struct.iter_unpack('<QQ', dynamic):
        if tag == 0:
            break
        if tag == 1:  # DT_NEEDED
            names.append(value)
        elif tag == 5:  # DT_STRTAB
            table = value
        elif tag == 10:  # DT_STRSZ
            table_size = value
    else:
        raise ValueError
    if not table or not names or len(names) > 128:
        raise ValueError
    for address, offset, length in loads:
        if address <= table and table + table_size <= address + length:
            result = set()
            for index in names:
                if index >= table_size:
                    raise ValueError
                raw = read(offset + table - address + index, min(128, table_size - index))
                name, end, _ = raw.partition(b'\0')
                if not name or not end:
                    raise ValueError
                result.add(name.decode('ascii'))
            return result
    raise ValueError


def _regular(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError
    return os.fdopen(fd, 'rb')


def probe(home, release, lib):
    result = {'state': 'unknown'}
    try:
        with release.open('rb') as stream:
            fields = dict(line.split('=', 1) for line in stream.read(8192).decode('ascii', 'replace').splitlines()
                          if '=' in line)
        result['os'] = _field(fields.get('VERSION_ID', '').strip('"\''), VERSION)
        result['build'] = _field(fields.get('BUILD_ID', '').strip('"\''), BUILD)
    except OSError:
        pass
    try:
        directory = os.open(home / 'PixelVRPlayer', os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                with _regular(directory, 'VERSION') as version:
                    result['version'] = _field(version.read(64).decode('ascii').strip(), VERSION)
            except (OSError, ValueError):
                pass
            with _regular(directory, 'pixelvr') as binary:
                needed = _needed(binary)
        finally:
            os.close(directory)
    except FileNotFoundError:
        return dict(result, state='absent')
    except (OSError, ValueError, struct.error):
        return result

    required = [name for name in LIBRARIES if name in needed]
    if not required:
        return dict(result, state='no-match')
    available = []
    try:
        if not lib.is_dir():
            return result
        for name in LIBRARIES:
            if name in required or name == 'libavformat.so.62':
                if (lib / name).is_file():
                    available.append(name)
    except OSError:
        return result
    return dict(result, state='checked', required=required, available=available)


def report(raw):
    """Construct UI copy locally. Never forward remote text, paths or extra fields."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError
    version = _field(data.get('version'), VERSION)
    os_version = _field(data.get('os'), VERSION)
    build = _field(data.get('build'), BUILD)
    facts = (f"Pixel VR Player {version or 'version unknown'} · SteamOS {os_version or 'version unknown'}"
             f" · Build {build or 'unknown'}")
    state = data.get('state')
    update = ''
    if state == 'absent':
        reason = 'Player binary not found in the default location. Custom installs are outside this check.'
    elif state == 'unknown':
        reason = 'Could not verify the native ARM64 player or its system libraries.'
    elif state == 'no-match':
        reason = 'No direct FFmpeg 7 or 8 dependency found. This check cannot explain a startup failure.'
    elif state == 'checked':
        required, available = data.get('required'), data.get('available')
        if not required or not all(isinstance(group, list) and all(name in LIBRARIES for name in group)
                                   for group in (required, available)):
            raise ValueError
        missing = [name for name in required if name not in available]
        if missing:
            if 'libavformat.so.61' in missing and 'libavformat.so.62' in available:
                reason = ('FFmpeg mismatch. The player needs libavformat.so.61. SteamOS provides'
                          ' libavformat.so.62 instead, which can prevent startup.')
                if version and tuple(map(int, version.lstrip('v').split('.'))) < (1, 11, 0):
                    update = ('In Desktop Mode, update the player to the latest ARM64 release'
                              ' (v1.11.0 or later). Leave system libraries unchanged.')
            else:
                reason = ('This player requires FFmpeg libraries missing from this SteamOS build'
                          f' ({", ".join(missing)}). This can prevent startup.'
                          ' Check which SteamOS builds the publisher supports. Leave system libraries unchanged.')
        else:
            reason = 'SteamOS has the FFmpeg libraries checked here. Other startup problems are still possible.'
    else:
        raise ValueError
    return {'facts': facts, 'reason': reason, 'update': update}


if __name__ == '__main__':
    print(json.dumps(probe(Path.home(), Path('/etc/os-release'), Path('/usr/lib'))))
