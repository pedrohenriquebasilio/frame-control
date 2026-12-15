"""Compare stopped app data without sending any private paths or files back to the computer."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tarfile


def _hash(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def _snapshot(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def archive_snapshot(archive):
    entries = {}
    with tarfile.open(archive, 'r:gz') as data:
        for member in data:
            if member.name.startswith('data/'):
                name = member.name[5:]
                if member.isdir():
                    entries[name] = 'directory'
                else:
                    with data.extractfile(member) as stream:
                        entries[name] = _hash(stream)
    return _snapshot(entries)


def folder_snapshot(folder):
    entries = {}

    def visit(path):
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError('Check the private data folder')
        for child in path.iterdir():
            name = child.relative_to(folder).as_posix()
            mode = child.lstat().st_mode
            if stat.S_ISDIR(mode):
                entries[name] = 'directory'
                visit(child)
            elif stat.S_ISREG(mode):
                with os.fdopen(os.open(child, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
                    entries[name] = _hash(stream)
            elif stat.S_ISLNK(mode):
                entries[name] = 'link ' + os.readlink(child)
            else:
                raise ValueError('Check the private data folder')

    visit(folder)
    return _snapshot(entries)


def run(helper_source):
    # Use the same installation and package locks, staging and recovery as app-data.py.
    app = {'__name__': 'app_data'}
    exec(helper_source, app)
    action, package, instance, *expected = sys.argv[1:]
    instance = int(instance)
    app['_validate_target'](package, instance)
    root = Path.home() / '.local/share/Steam/steamapps/compatdata' / str(instance) / 'internal'
    if root.resolve() != root.absolute():
        raise ValueError('Check the private data folder')
    guard = app['installation_guard'](root, package, instance)
    if action == 'check':
        with guard:
            print(folder_snapshot(root / package))
        return

    if action != 'restore' or len(expected) != 2:
        raise ValueError('Review private data again')
    digest = hashlib.sha256()

    class Archive:
        def read(self, size):
            chunk = sys.stdin.buffer.read(size)
            digest.update(chunk)
            return chunk

    @contextlib.contextmanager
    def reviewed():
        with guard:
            if expected != [folder_snapshot(root / package), digest.hexdigest()]:
                raise ValueError('Files changed. Review again')
            yield

    result = app['restore'](root, package, instance, Archive(), commit_guard=reviewed())
    print(json.dumps(result))
