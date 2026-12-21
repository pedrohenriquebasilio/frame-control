"""Local, per-play measurements for the Frame movie player."""
import hashlib
from fractions import Fraction
import os
from pathlib import Path
import re

FPS = 30


def mounts():
    """Keep only mount points and storage classes. Never report server/share names."""
    result = {}
    try:
        lines = Path('/proc/self/mountinfo').read_text(errors='replace').splitlines()
    except OSError:
        return result
    for line in lines:
        fields, _, details = line.partition(' - ')
        fields, details = fields.split(), details.split()
        if len(fields) < 5 or not details:
            continue
        mount = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4])
        fs = details[0]
        if fs in ('nfs', 'nfs4', 'cifs', 'smb3', 'fuse.sshfs', 'davfs', 'ceph'):
            kind = 'network'
        elif fs in ('ext4', 'btrfs', 'xfs', 'f2fs', 'exfat', 'vfat', 'ntfs3', 'tmpfs'):
            kind = 'local'
        else:
            kind = 'unknown'
        result[Path(mount)] = kind
    return result


def storage(path, table):
    return next((table[p] for p in (path, *path.parents) if p in table), 'unknown')


def sample(path):
    """Bound the comparison read even for large files on a mounted share."""
    try:
        with path.open('rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            return f'{size}-' + hashlib.sha256(stream.read(65536)).hexdigest()
    except OSError:
        return None


def conversion_counts(progress):
    # Read only complete FFmpeg progress records. pread leaves its writer offset
    # alone. A missing record (e.g. early Stop) is different from zero drops.
    if progress is None:
        return None
    try:
        fd = progress.fileno()
        tail = os.pread(fd, 4096, max(0, os.fstat(fd).st_size - 4096))
    except OSError:
        return None
    records = re.findall(rb'\ndup_frames=(\d+)\ndrop_frames=(\d+)\n', tail)
    if records:
        duplicates, drops = records[-1]
        return {'duplicates': int(duplicates), 'drops': int(drops)}
    return None


def rate(value, scale=1):
    try:
        number = round(float(Fraction(value)) / scale, 2)
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None
    return number if number > 0 else None


class MovieStats:
    def __init__(self, path, info, decoder):
        self.values = dict(runId=os.urandom(8).hex(), storage=storage(path, mounts()), sample=sample(path),
                           decoder=decoder, width=info['width'], height=info['height'],
                           sourceFps=rate(info.get('avg_frame_rate')), mbps=rate(info.get('bit_rate'), 1e6),
                           targetFps=FPS, firstFrameMs=None, maxReadMs=None, longReads=0,
                           maxGapMs=None, longGaps=0, maxSubmitMs=None)
        self.last_attempt = None

    def read(self, elapsed):
        if self.values['firstFrameMs'] is None:
            self.values['firstFrameMs'] = round(elapsed * 1000)
        else:
            self.measure('maxReadMs', 'longReads', elapsed)

    def measure(self, peak, count, elapsed):
        self.values[peak] = max(self.values[peak] or 0, round(elapsed * 1000))
        if elapsed >= 2 / FPS:
            self.values[count] += 1

    def submitted(self, start, end):
        if self.last_attempt is not None:
            self.measure('maxGapMs', 'longGaps', start - self.last_attempt)
        self.last_attempt = start
        self.values['maxSubmitMs'] = max(self.values['maxSubmitMs'] or 0, round((end - start) * 1000))
