"""Backup and recovery kit: copy game saves, settings and Android app data off the Frame,
put them back after a factory reset, and get out of Desktop Mode. Python stdlib only.

A backup is a folder in ~/Documents/Frame Control Backups/<YYYY-MM-DD-HHMMSS>/ on this
computer: one tar.gz per saved part and manifest.json listing save and settings files,
optional Android data counts, archive checksums, omissions and the headset's BUILD_ID.
Backing up only reads the headset. See docs/backup-and-recovery.md.

CLI: python3 ui/frame_backup.py backup [--include-android] | list | verify NAME | plan NAME | restore NAME PART... | session | game-mode
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

import frame_android as android
import frame_android_data
import frame_backup_private
import frame_host

REMOTE = Path(__file__).resolve().parent / 'frame_backup_remote.py'
NAME = re.compile(r'^\d{4}-\d{2}-\d{2}-\d{6}$', re.ASCII)
MAX_ARCHIVE_STEM = 200
ARCHIVE = re.compile(rf'^(saves|settings|android)/[A-Za-z0-9._-]{{1,{MAX_ARCHIVE_STEM}}}\.tar\.gz$', re.ASCII)
PART = re.compile(r'^(saves:(\d{1,10}|linux)|settings:(steam|system)|'
                  rf'android:(?=.{{1,{MAX_ARCHIVE_STEM}}}\Z)[A-Za-z]\w*(\.[A-Za-z_]\w*)+)$', re.ASCII)
DEFAULT_KINDS = ('saves', 'settings')
KINDS = (*DEFAULT_KINDS, 'android')
KIND_LABELS = {'saves': 'Game saves', 'settings': 'Settings', 'android': 'Android apps'}
FORMAT = 1
# Fixed SteamOS switches only; never execute a command supplied by remote status.
SELECTORS = ('steamosctl', 'holo-session-select', 'steamos-session-select')
REASONS = {
    'not_installed': 'Install the game first, then restore its saves',
    'no_prefix': 'Start the game once so Proton sets up its folders, then restore',
    'no_account': 'Sign in to Steam on the headset first',
    'reference': 'Kept for reference only; copy by hand if you need it',
    'refused': 'Not restored: the path is not safe to write',
    'running': 'Close the app first',
    'damaged': 'Archive or checksum mismatch. Make a new copy or choose another backup',
    'missing': 'Archive missing. Put the file back or choose another backup',
    'empty': 'Nothing to restore',
    'unknown': 'Not something this version of Frame Control can restore',
}


class BackupError(android.FrameError):
    pass


def backup_root():
    return Path(os.environ.get('FRAME_BACKUP_DIR') or Path.home() / 'Documents' / 'Frame Control Backups')


def backup_path(name):
    """The folder for a backup name; refuses anything that isn't one of ours."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise BackupError('not a backup name')
    root = backup_root().resolve()
    path = root / name
    if path.is_symlink() or path.resolve().parent != root:
        raise BackupError('not a backup name')
    return path


def archive_name(part):
    kind, _, rest = part.partition(':')
    return '%s/%s.tar.gz' % (kind, rest if kind == 'android' else part.replace(':', '-'))


def _remote_source():
    return REMOTE.read_text(encoding='utf-8')


def remote_command(cmd, *args, via_stdin=False):
    if via_stdin:
        return shlex.join(['python3', '-', cmd, *args])
    # Raw source in argv approaches Windows' 32,767-char CreateProcessW limit;
    # compress the bootstrap when stdin carries check/restore payloads.
    return _bootstrap(_remote_source(), cmd, *args)


def _bootstrap(source, cmd, *args):
    code = base64.b64encode(zlib.compress(source.encode('utf-8'), 9)).decode('ascii')
    loader = (f"import base64,zlib;"
              f"exec(compile(zlib.decompress(base64.b64decode('{code}')),'frame_backup_remote','exec'))")
    return shlex.join(['python3', '-c', loader, cmd, *args])


def _remote_run(cmd, *args, src=None, dst=None, timeout=1800):
    if src is None:
        return _ssh(remote_command(cmd, *args, via_stdin=True),
                    src=_remote_source().encode('utf-8'), dst=dst, timeout=timeout)
    return _ssh(remote_command(cmd, *args), src=src, dst=dst, timeout=timeout)


def _ssh(command, src=None, dst=None, timeout=1800):
    try:
        # src: bytes, or a file to stream (an archive can be larger than memory).
        feed = {'input': src} if isinstance(src, bytes) else {
            'stdin': src if src is not None else subprocess.DEVNULL}
        result = frame_host.run_ssh(['ssh', *android.SSH_OPTS, android.FRAME, command], **feed,
                                    stdout=dst if dst is not None else subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise BackupError('the headset took too long to answer')
    except OSError as error:
        raise BackupError('could not reach the headset: ' + str(error))
    if result.returncode:
        raise BackupError(result.stderr.decode(errors='replace').strip()[-600:] or
                          'the headset command failed')
    return result.stdout


def remote_json(cmd, *args, src=None, timeout=120):
    out = _remote_run(cmd, *args, src=src, timeout=timeout)
    try:
        parsed = json.loads(out)
    except (ValueError, TypeError):
        raise BackupError('unexpected answer from the headset')
    if not isinstance(parsed, dict):
        raise BackupError('unexpected answer from the headset')
    return parsed


def _sha256(path):
    digest = hashlib.sha256()
    with open(str(path), 'rb') as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_archive(path):
    """Every file in one of our part archives, with its size and SHA-256; refuses anything else."""
    files, names = [], set()
    try:
        with tarfile.open(str(path), 'r:gz') as archive:
            for member in archive:
                name = member.name
                parts = name.split('/')
                if (not member.isfile() or name.startswith('/') or '\\' in name or name in names
                        or any(ord(c) < 32 or ord(c) == 127 for c in name)
                        or any(p in ('', '.', '..') for p in parts)):
                    raise BackupError('backup archive has an unsafe entry: %r' % name[:200])
                names.add(name)
                digest = hashlib.sha256()
                src = archive.extractfile(member)
                if src is None:
                    raise BackupError('could not read the backup archive: missing file stream')
                with src:
                    for chunk in iter(lambda: src.read(1024 * 1024), b''):
                        digest.update(chunk)
                files.append({'path': name, 'bytes': member.size, 'sha256': digest.hexdigest()})
            while archive.fileobj.read(1024 * 1024):
                pass
    except (OSError, EOFError, tarfile.TarError, zlib.error) as error:
        raise BackupError('could not read the backup archive: ' + str(error))
    return files


def _android_file_count(path):
    with tarfile.open(path, 'r:gz') as archive:
        count = size = 0
        for member in archive:
            if member.isfile() and member.name.startswith('data/'):
                count += 1
                size += member.size
        while archive.fileobj.read(1024 * 1024):
            pass
    return count if size else 0


def _link_omission(part_id, label, count):
    return {'id': part_id, 'label': label, 'skipped_links': count,
            'reason': '%d symbolic link%s not copied' % (count, '' if count == 1 else 's')}


def _selected_parts(plan, kinds):
    unknown = [issue for issue in plan.get('unknown', []) if issue['id'].partition(':')[0] in kinds]
    parts = {}
    raw = plan.get('parts')
    if not isinstance(raw, list):
        raise BackupError('Could not read the backup scan. Try again')
    for part in raw:
        kind = part.get('kind') if isinstance(part, dict) else None
        if kind not in DEFAULT_KINDS:
            unknown.append({'label': 'Backup scan', 'reason': 'Unrecognized item. Check the headset and try again'})
            continue
        if kind not in kinds:
            continue
        part_id = part.get('id')
        if not isinstance(part_id, str) or not PART.fullmatch(part_id) or not part_id.startswith(kind + ':'):
            numeric = isinstance(part_id, str) and re.fullmatch(r'saves:[0-9]+', part_id)
            unknown.append({'id': part_id if numeric else kind, 'label': part_id if numeric else KIND_LABELS[kind],
                            'reason': 'Unsupported backup ID. Copy these files separately before resetting'})
        elif part_id in parts:
            unknown.append({'id': part_id, 'label': part_id, 'reason': 'Duplicate item in backup scan. Check the originals'})
        else:
            parts[part_id] = part
    return list(parts.values()), unknown


def preview(kinds=DEFAULT_KINDS):
    """Estimate only: a backup scans the selected categories again at copy time."""
    plan = remote_json('plan')
    parts, unknown = _selected_parts(plan, kinds)
    for part in parts:
        part.pop('inventory', None)
    apps, error = _android_apps(unknown) if 'android' in kinds else ([], None)
    return {'build': plan.get('build'), 'version': plan.get('version'), 'parts': parts,
            'estimate': True, 'unknown': unknown,
            'android': apps, 'android_error': error, 'excluded': plan.get('excluded', []), 'folder': str(backup_root())}


def _android_apps(unknown=None):
    """(installed Android apps, None) or ([], why they couldn't be listed)."""
    try:
        issues, apps = [], {}
        for app in android.list_apps(issues=issues):
            package = app['package']
            if package in apps:
                issues.append({'folder': package, 'reason': 'Duplicate Android identity. Check the installation'})
                if apps[package] and apps[package]['instance'] != app.get('instance'):
                    apps[package] = None
                continue
            apps[package] = {'package': package, 'label': app.get('label') or package,
                             'instance': app.get('instance'), 'running': bool(app.get('running'))}
        if unknown is not None:
            for issue in issues:
                folder = issue['folder']
                unknown.append({'id': 'android:' + folder if folder else 'android',
                                'label': folder or 'Android app folder', 'reason': issue['reason']})
        return [app for app in apps.values() if app], None
    except android.FrameError as error:
        return [], str(error)


def backup(report=lambda stage, percent=None: None, kinds=DEFAULT_KINDS, headset=None):
    kinds = [k for k in KINDS if k in kinds] if isinstance(kinds, (list, tuple, set)) else []
    if not kinds:
        raise BackupError('choose something to back up')
    report('Reading what is on the headset', 1)
    plan = remote_json('plan')
    parts, unknown = _selected_parts(plan, kinds)
    apps, error = _android_apps(unknown) if 'android' in kinds else ([], None)
    candidates = {part['id'] for part in parts} | {'android:' + app['package'] for app in apps}
    candidates.update(issue['id'] for issue in unknown if 'id' in issue)
    found = {key.partition(':')[0] for key in candidates}
    root = backup_root()
    root.mkdir(parents=True, exist_ok=True)
    name = time.strftime('%Y-%m-%d-%H%M%S')
    final = backup_path(name)
    if final.exists():
        raise BackupError('a backup was started this second already; try again')
    # Built under a hidden name and renamed when complete, so a cut-off backup is never listed.
    staging = root / ('.' + name + '.partial')
    try:
        staging.mkdir(mode=0o700)
    except FileExistsError:
        raise BackupError('a backup was started this second already; try again')
    entries, skipped = [], []
    if error:
        unknown.append({'id': 'android', 'label': 'Android apps', 'reason': error})
    elif 'android' in kinds and 'android' not in found:
        unknown.append({'id': 'android', 'label': 'Android apps', 'reason': 'No apps found. Check the headset and retry'})
    for kind in DEFAULT_KINDS:
        if kind in kinds and kind not in found:
            unknown.append({'id': kind, 'label': KIND_LABELS[kind],
                            'reason': 'No files found in supported folders. Check where your files are saved'})
    total = len(parts) + len(apps) or 1
    try:
        for i, part in enumerate(parts):
            label = str(part.get('label') or part['id'])
            item = {'id': part['id'], 'label': label}
            raw_skipped = part.get('skipped')
            skipped.extend(dict(item, path=entry['path'], reason=entry['reason'])
                           for entry in (raw_skipped if isinstance(raw_skipped, list) else [])
                           if isinstance(entry, dict) and 'path' in entry and 'reason' in entry)
            planned = part.get('inventory')
            if planned == {} and raw_skipped:
                continue
            report('Copying ' + label, 2 + 90 * i / total)
            rel = archive_name(part['id'])
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(str(dest), 'xb') as dst:
                    _remote_run('pack', part['id'], dst=dst)
                files = inspect_archive(dest)
            except BackupError as failure:
                dest.unlink()
                skipped.append(dict(item, reason=str(failure)))
                if not entries and i + 1 == total:
                    raise
                continue
            actual = {entry['path']: entry['bytes'] for entry in files}
            if not isinstance(planned, dict) or len(planned) != part.get('files'):
                unknown.append(dict(item, reason='Could not compare the copy with the original file list'))
            else:
                for path, size in planned.items():
                    if path not in actual:
                        skipped.append(dict(item, path=path, reason='Missing during copy. Close the game and retry'))
                    elif actual[path] != size:
                        unknown.append(dict(item, path=path, reason='Size changed during copy. Close the game and retry'))
                if actual.keys() - planned.keys():
                    unknown.append(dict(item, reason='Files appeared during copy. Close the game and retry'))
            if not any(actual.values()):
                if files:
                    skipped.append(dict(item, reason='Only empty files found. Check the originals and retry'))
                dest.unlink()
                continue
            entries.append({'id': part['id'], 'kind': part['kind'], 'label': label,
                            'appid': part.get('appid'), 'archive': rel, 'sha256': _sha256(dest),
                            'archive_bytes': dest.stat().st_size, 'files': files,
                            'bytes': sum(f['bytes'] for f in files)})
        for j, app in enumerate(apps):
            report('Copying ' + app['label'] + ' (Android app data)', 2 + 90 * (len(parts) + j) / total)
            part_id = 'android:' + str(app['package'])
            if not PART.fullmatch(part_id):
                reason = ('Package name exceeds the %d-character backup limit' % MAX_ARCHIVE_STEM
                          if len(str(app['package'])) > MAX_ARCHIVE_STEM else 'Not a supported Android package name')
                skipped.append({'id': part_id, 'label': app['label'], 'reason': reason})
                continue
            if app['running']:
                skipped.append({'id': part_id, 'label': app['label'], 'reason': 'It was open; close it and back up again'})
                continue
            if type(app['instance']) is not int or app['instance'] <= 0:
                unknown.append({'id': part_id, 'label': app['label'],
                                'reason': 'Cannot identify the app instance. Check the installation and retry'})
                continue
            rel = archive_name(part_id)
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                with tempfile.TemporaryDirectory(dir=staging) as attempt:
                    temporary = Path(attempt) / dest.name
                    result = android.backup_data(app['package'], temporary)
                    if (result.get('package') != app['package'] or type(result.get('instance')) is not int or
                            result['instance'] != app['instance']):
                        raise BackupError('App identity changed during the copy. Check the installation and retry')
                    count = _android_file_count(temporary)
                    if not count:
                        raise BackupError('No private files found. Check the app and retry')
                    frame_android_data._publish_exclusive(temporary, dest)
            except (android.FrameError, OSError, EOFError, tarfile.TarError, zlib.error) as error:
                skipped.append({'id': part_id, 'label': app['label'], 'reason': str(error)})
                continue
            if result.get('skipped_links'):
                skipped.append(_link_omission(part_id, app['label'], result['skipped_links']))
            entries.append({'id': part_id, 'kind': 'android', 'label': app['label'] + ' (Android app data)',
                            'package': app['package'], 'instance': result.get('instance'), 'archive': rel,
                            'sha256': result['sha256'], 'archive_bytes': dest.stat().st_size,
                            'files': count, 'bytes': result.get('bytes')})
        report('Writing the manifest', 95)
        present, issues = _archive_inventory(staging, entries)
        unknown.extend(issues)
        entries = [entry for entry in entries if entry['archive'] in present]
        manifest = {'format': FORMAT, 'app': 'Frame Control', 'name': name,
                    'created': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                    'headset': {'name': headset or android.FRAME, 'build': plan.get('build'),
                                'version': plan.get('version')},
                    'requested': kinds, 'candidates': sorted(candidates), 'parts': entries,
                    'skipped': skipped, 'unknown': unknown,
                    'excluded': plan.get('excluded', [])}
        (staging / 'manifest.json').write_text(json.dumps(manifest, indent=1), encoding='utf-8')
        if _load_manifest(staging) != manifest:
            raise BackupError('The saved receipt changed while writing. Check the backup folder and retry')
        os.rename(str(staging), str(final))
    except BaseException:
        shutil.rmtree(str(staging), ignore_errors=True)
        raise
    size = sum(e['archive_bytes'] for e in entries)
    receipt = _receipt(manifest)
    if not entries:
        message = 'Nothing saved. Check the receipt and try again before resetting.'
    else:
        message = 'Saved %d part%s (%s) to %s' % (len(entries), '' if len(entries) == 1 else 's', human(size), final)
        if receipt['coverage'] != 'saved':
            message = 'Partial copy. %s. %d skipped, %d unknown. Check the receipt before resetting.' % (
                message, len(skipped), len(unknown))
    return {'message': message, 'name': name, 'path': str(final), 'parts': len(entries),
            'bytes': size, **receipt}


def human(n):
    for unit in ('bytes', 'KB', 'MB', 'GB'):
        if n < 1000 or unit == 'GB':
            return ('%d %s' % (n, unit)) if unit == 'bytes' else '%.1f %s' % (n, unit)
        n /= 1000.0


def read_manifest(name):
    path = backup_path(name)
    return path, _load_manifest(path)


def _load_manifest(path):
    try:
        source = path / 'manifest.json'
        if not stat.S_ISREG(source.lstat().st_mode):
            raise BackupError('that backup has no regular manifest file')
        manifest = json.loads(source.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise BackupError('that backup has no readable manifest')
    fmt = manifest.get('format') if isinstance(manifest, dict) else None
    if not isinstance(manifest, dict) or isinstance(fmt, bool) or fmt != FORMAT or \
            not isinstance(manifest.get('parts'), list):
        raise BackupError('that backup was made by a newer or unknown version')
    seen = set()
    for part in manifest['parts']:
        if (not isinstance(part, dict) or not PART.fullmatch(str(part.get('id'))) or
                part['id'] in seen or part.get('kind') != part['id'].partition(':')[0] or
                not ARCHIVE.fullmatch(str(part.get('archive'))) or part['archive'] != archive_name(part['id'])):
            raise BackupError('that backup manifest lists something unexpected')
        seen.add(part['id'])
    return manifest


def _archive_inventory(path, parts):
    """Match only direct regular files; never open an unlisted archive or follow a link."""
    expected = {part['archive']: part['id'] for part in parts}
    present, issues = set(), []
    for kind in KINDS:
        folder = path / kind
        try:
            if not stat.S_ISDIR(folder.lstat().st_mode):
                issues.append({'id': kind, 'label': KIND_LABELS[kind], 'reason': 'Unsafe archive folder. Check another copy'})
                continue
            children = sorted(folder.iterdir())
        except FileNotFoundError:
            continue
        except OSError:
            issues.append({'id': kind, 'label': KIND_LABELS[kind], 'reason': 'Could not inspect the backup folder. Check access'})
            continue
        for child in children:
            rel = kind + '/' + child.name
            if not ARCHIVE.fullmatch(rel):
                continue
            if rel not in expected:
                issues.append({'id': kind, 'label': KIND_LABELS[kind], 'path': rel,
                               'reason': 'Archive not listed in the receipt. Not restored. Check another copy'})
                continue
            try:
                if stat.S_ISREG(child.lstat().st_mode):
                    present.add(rel)
            except OSError:
                continue
    for rel in sorted(expected.keys() - present):
        issues.append({'id': expected[rel], 'label': expected[rel], 'path': rel,
                       'reason': 'Archive missing, unreadable or linked. Check another copy'})
    return present, issues


def _receipt(manifest, android_facts=None, archive_issues=()):
    saved, skipped, unknown = [], [], []
    android_facts = android_facts or {}
    recorded_links = {}
    for key, rows in (('skipped', skipped), ('unknown', unknown)):
        values = manifest.get(key)
        if isinstance(values, list):
            for row in values:
                if not isinstance(row, dict) or not row.get('reason'):
                    unknown.append({'label': 'Receipt', 'reason': 'An entry could not be read'})
                    continue
                part_id = row.get('id')
                if key == 'skipped' and isinstance(part_id, str) and part_id in android_facts and (
                        'skipped_links' in row or android_facts[part_id]['skipped_links']):
                    recorded_links.setdefault(part_id, []).append(row.get('skipped_links'))
                else:
                    rows.append(row)
    requested = manifest.get('requested')
    legacy = not (isinstance(requested, list) and requested and all(kind in KINDS for kind in requested)
                  and isinstance(manifest.get('unknown'), list) and isinstance(manifest.get('skipped'), list))
    if legacy:
        unknown.append({'label': 'Coverage', 'reason': 'No full receipt. Check the files you need or make a new copy'})
    else:
        ids = {part['id'] for part in manifest['parts']}
        ids.update(row['id'] for row in skipped + unknown if isinstance(row.get('id'), str))
        accounted = {part_id.partition(':')[0] for part_id in ids}
        for kind in KINDS:
            if kind in requested and kind not in accounted:
                unknown.append({'id': kind, 'label': KIND_LABELS[kind],
                                'reason': 'Missing from the receipt. Check another copy or back up again'})
            elif kind in accounted and kind not in requested:
                unknown.append({'id': kind, 'label': KIND_LABELS[kind],
                                'reason': 'Not in the recorded selection. Check the files before restoring'})
        if 'candidates' in manifest:
            unknown.extend(_candidate_issues(manifest, ids, archive_issues))
    unknown.extend(archive_issues)
    for part in manifest['parts']:
        files = part.get('files')
        count = len(files) if isinstance(files, list) else files
        item = {'id': part['id'], 'label': part.get('label') or part['id']}
        facts = android_facts.get(part['id'])
        if facts is not None:
            count = facts['files']
            if not legacy and (type(files) is not int or files != count):
                unknown.append(dict(item, reason='File count differs from the receipt. Check another copy or back up again'))
            links = facts['skipped_links']
            recorded = recorded_links.get(part['id'], [])
            if links:
                skipped.append(_link_omission(part['id'], item['label'], links))
            if not legacy and recorded != ([links] if links else []):
                unknown.append(dict(item, reason='Skipped link count differs from the receipt. Check the original app data'))
        if type(count) is int and count > 0 and (facts is not None or part.get('bytes') != 0):
            saved.append(dict(item, files=count))
            if not part.get('sha256'):
                unknown.append(dict(item, reason='Missing archive checksum. Make a new copy'))
        else:
            unknown.append(dict(item, reason='No files recorded. Check another copy'))
    coverage = ('empty' if not saved else 'unknown' if legacy else 'partial' if skipped or unknown else 'saved')
    return {'coverage': coverage, 'saved': saved, 'skipped': skipped, 'unknown': unknown}


def _candidate_issues(manifest, accounted, archive_issues):
    candidates = manifest['candidates']
    if (not isinstance(candidates, list) or not all(isinstance(key, str) for key in candidates)
            or len(set(candidates)) != len(candidates)):
        yield {'label': 'Receipt', 'reason': 'Invalid copy-time inventory. Check another copy'}
        return
    expected = set(candidates)
    flagged = {issue.get('path') for issue in archive_issues}
    for missing in sorted(expected - accounted):
        if PART.fullmatch(missing) and archive_name(missing) in flagged:
            continue
        yield {'id': missing, 'label': missing, 'reason': 'Item missing from the receipt. Check another copy or back up again'}
    if any(part['id'] not in expected for part in manifest['parts']):
        yield {'label': 'Receipt', 'reason': 'Archive outside the copy-time inventory. Check another copy'}


def list_backups():
    root = backup_root()
    out = []
    try:
        names = sorted((p.name for p in root.iterdir()
                        if NAME.fullmatch(p.name) and not p.is_symlink() and p.is_dir()), reverse=True)
    except OSError:
        names = []
    for name in names:
        try:
            path, m = read_manifest(name)
        except BackupError as error:
            out.append({'name': name, 'error': str(error)})
            continue
        headset = m.get('headset') if isinstance(m.get('headset'), dict) else {}
        total_bytes = sum(
            v for p in m['parts'] for v in (p.get('archive_bytes'),)
            if isinstance(v, int) and not isinstance(v, bool) and v > 0
        )
        _, issues = _archive_inventory(path, m['parts'])
        out.append({'name': name, 'created': m.get('created'), 'build': headset.get('build'),
                    'headset': headset.get('name'), 'parts': len(m['parts']),
                    'bytes': total_bytes, **_receipt(m, archive_issues=issues)})
    return {'backups': out, 'folder': str(root)}


def _integrity(path, part):
    archive = path / part['archive']
    if not part.get('sha256'):
        return 'unknown', None
    try:
        if _sha256(archive) != part['sha256']:
            return 'damaged', None
        if part['kind'] == 'android':
            package = part['id'].split(':', 1)[1]
            instance = part.get('instance')
            if type(instance) is not int or part.get('package', package) != package:
                return 'unknown', None
            inspected = frame_android_data._inspect(archive, {'package': package, 'instance': instance})
            count = _android_file_count(archive)
            return ('intact' if count else 'empty'), {'files': count, 'skipped_links': inspected['skipped_links']}
        files = inspect_archive(archive)
        if not any(entry['bytes'] for entry in files):
            return 'empty', None
        return ('intact' if files == part.get('files') else 'damaged'), None
    except (android.FrameError, OSError, EOFError, tarfile.TarError, zlib.error):
        return 'damaged', None


def _verified_copy(path, manifest):
    parts, android_facts = [], {}
    present, issues = _archive_inventory(path, manifest['parts'])
    for part in manifest['parts']:
        status, facts = _integrity(path, part) if part['archive'] in present else ('missing', None)
        if facts is not None:
            android_facts[part['id']] = facts
        parts.append({'id': part['id'], 'kind': part['kind'], 'label': part.get('label') or part['id'],
                      'bytes': part.get('bytes'), 'status': status, 'reason': REASONS.get(status)})
    receipt = _receipt(manifest, android_facts, issues)
    intact = sum(part['status'] == 'intact' for part in parts)
    if intact != len(parts) and receipt['coverage'] == 'saved':
        receipt['coverage'] = 'partial'
    return parts, dict(receipt, intact=intact)


def verify(name):
    """Check the local archives, not the availability of a restore target."""
    path, manifest = read_manifest(name)
    parts, receipt = _verified_copy(path, manifest)
    return {'name': name, 'parts': parts, **receipt}


def _private_command(part, *expected):
    instance = str(part['instance'])
    helper = frame_android_data.REMOTE.read_text(encoding='utf-8')
    source = REMOTE.with_name('frame_backup_private.py').read_text(encoding='utf-8') + f'\nrun({helper!r})'
    command = _bootstrap(source, 'restore' if expected else 'check', part['id'][8:], instance, *expected)
    return ('running=$(podman ps --format "{{.Names}}") || exit 1; '
            f'if printf "%s\\n" "$running" | grep -Fxq lepton-steamlaunch-{instance}; then exit 1; fi; '
            'podman unshare ' + command)


def _private_snapshot(part):
    output = frame_android_data._stream(_private_command(part)).strip()
    if not re.fullmatch(b'[0-9a-f]{64}', output):
        raise BackupError('Could not check the private data folder')
    return output.decode('ascii')


def _restore_private(part, archive, snapshot, connected):
    with android._install_lock:
        try:
            command = _private_command(part, snapshot, part['sha256'])
            with archive.open('rb') as src:
                if not connected():
                    raise BackupError('The connection changed. Review again')
                result = json.loads(frame_android_data._stream(command, src=src))
            if isinstance(result, dict):
                return result
        except (android.FrameError, OSError, ValueError):
            pass
    raise BackupError('Private data restore unconfirmed. Check the app, close it and review again')


def restore_plan(name, *, review=None):
    """Each part of a backup and whether it can go back now; reads only."""
    path, manifest = read_manifest(name)
    return _plan(name, path, manifest, review)


def _plan(name, path, manifest, review):
    parts, receipt = _verified_copy(path, manifest)
    plans = {part['id']: part for part in parts}
    sources = {p['id']: p for p in manifest['parts']}
    snapshots = {}
    check = [{'id': part['id'], 'files': [entry['path'] for entry in part['files']],
              'sha256': [entry['sha256'] for entry in part['files']]}
             for part in manifest['parts'] if part['kind'] != 'android' and plans[part['id']]['status'] == 'intact']
    if check:
        answer = remote_json('check', src=json.dumps({'parts': check}).encode(), timeout=1800)
        raw_results = answer.get('parts')
        for result in (raw_results if isinstance(raw_results, list) else []):
            if not isinstance(result, dict):
                continue
            rid = result.get('id')
            plan = plans.get(rid) if isinstance(rid, str) else None
            if plan and plan['status'] == 'intact' and plan['kind'] != 'android':
                raw_status = result.get('status')
                status = raw_status if isinstance(raw_status, str) and raw_status in (*REASONS, 'ok') else 'unknown'
                snapshot = result.get('snapshot')
                if isinstance(snapshot, str) and re.fullmatch('[0-9a-f]{64}', snapshot):
                    snapshots[rid] = snapshot
                plan.update(status=status, replace=result.get('replace', 0),
                            new=result.get('new', 0), held=result.get('held', {}))
    android_parts = [p for p in plans.values() if p['kind'] == 'android' and p['status'] == 'intact']
    if android_parts:
        apps, android_error = _android_apps()
        if android_error:
            for plan in android_parts:
                plan['status'] = 'unavailable'
                plan['reason'] = android_error
        else:
            installed = {a['package']: a for a in apps}
            for plan in android_parts:
                part = sources[plan['id']]
                app = installed.get(plan['id'].split(':', 1)[1])
                plan['status'] = 'not_installed' if not app else 'running' if app.get('running') else 'ok'
                if plan['status'] == 'not_installed':
                    plan['reason'] = 'Install the app first, then restore its data'
                elif type(app['instance']) is not int or app['instance'] != part.get('instance') or app['instance'] <= 0:
                    plan['status'] = 'refused'
                    plan['reason'] = 'The installed app instance does not match this backup'
                elif plan['status'] == 'ok':
                    plan['replace'] = 1
                    if review is not None:
                        try:
                            snapshot = _private_snapshot(part)
                            if snapshot == frame_backup_private.archive_snapshot(path / part['archive']):
                                plan.update(status='same', replace=0, reason='Private data already matches')
                            else:
                                snapshots[plan['id']] = snapshot
                        except (android.FrameError, OSError, EOFError, tarfile.TarError, zlib.error):
                            plan.update(status='unavailable', reason='Close the app and review its data again')
    for rid, plan in plans.items():
        if plan['status'] == 'ok' and review is not None:
            if rid not in snapshots:
                plan['status'] = 'unknown'
            elif not (plan.get('new') or plan.get('replace')):
                plan.update(status='same', reason='Files already match. Nothing will be written')
            else:
                source = json.dumps([manifest.get('headset'), sources[rid]], sort_keys=True).encode()
                review[rid] = (hashlib.sha256(source).hexdigest(), snapshots[rid])
        if plan['status'] == 'intact':
            plan['status'] = 'unknown'
        plan['reason'] = plan.get('reason') or REASONS.get(plan['status'])
    return {'name': name, 'headset': manifest.get('headset'), 'parts': parts, **receipt}


def restore(name, ids, confirmed=False, report=lambda stage, percent=None: None, *,
            reviewed=None, connected=lambda: True):
    """Restore the chosen parts that can go back now; the rest are skipped, not failed."""
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and PART.fullmatch(i) for i in ids):
        raise BackupError('choose what to restore')
    if confirmed is not True:
        raise BackupError('confirm the restore first: it replaces files on the headset')
    ids = list(dict.fromkeys(ids))
    path, manifest = read_manifest(name)
    by_id = {p['id']: p for p in manifest['parts']}
    if reviewed is None:
        fresh = restore_plan(name)
    else:
        current = {}
        selected = dict(manifest, parts=[p for p in manifest['parts'] if p['id'] in ids])
        fresh = _plan(name, path, selected, current)
        if not connected():
            raise BackupError('The connection changed. Review again')
        if any(key not in current or current[key] != reviewed.get(key) for key in ids):
            raise BackupError('The backup or files on the headset changed. Nothing was written. Review again')
    plan = {p['id']: p for p in fresh['parts']}
    stamp = time.strftime('%Y%m%d-%H%M%S')
    done, skipped = [], []
    for i, part_id in enumerate(ids):
        part, state = by_id.get(part_id), plan.get(part_id)
        if not part or not state:
            skipped.append({'id': part_id, 'reason': 'Not in this backup'})
            continue
        label = state['label'] if isinstance(state.get('label'), str) and state['label'] else part_id
        if state['status'] != 'ok':
            skipped.append({'id': part_id, 'label': label, 'reason': state.get('reason') or state['status']})
            continue
        report('Restoring ' + label, 5 + 90 * i / len(ids))
        archive = path / part['archive']
        if not connected():
            skipped.extend({'id': key, 'reason': 'The connection changed. Review again'} for key in ids[i:])
            break
        try:
            if not stat.S_ISDIR(archive.parent.lstat().st_mode) or not stat.S_ISREG(archive.lstat().st_mode):
                raise BackupError('Unsafe archive path. Check another copy')
            if part['kind'] == 'android':
                if reviewed is None:
                    result = android.restore_data(part_id.split(':', 1)[1], str(archive))
                else:
                    result = _restore_private(part, archive, reviewed[part_id][1], connected)
            else:
                expected = (reviewed[part_id][1], part['sha256']) if reviewed is not None else ()
                with open(str(archive), 'rb') as src:
                    result = remote_json('restore', part_id, stamp, *expected, src=src, timeout=1800)
        except (android.FrameError, OSError) as error:
            skipped.append({'id': part_id, 'label': label, 'reason': str(error)})
            if reviewed is not None:
                skipped.extend({'id': key, 'reason': 'Restore stopped. Review again'} for key in ids[i + 1:])
                break
            continue
        if part['kind'] == 'android':
            if not result.get('previous'):
                skipped.append({'id': part_id, 'label': label,
                                'reason': 'App data restore not confirmed. Check the app before retrying'})
                continue
        else:
            held = result.get('held', {})
            written = result.get('written')
            same = held.get('same', 0) if isinstance(held, dict) else 0
            if isinstance(held, dict) and held.get('changed'):
                if written:
                    done.append(dict(result, id=part_id, label=label))
                skipped.extend({'id': key, 'reason': 'Files changed during restore. Check the headset and review again'}
                               for key in ids[i:])
                break
            if type(written) is not int or written < 1:
                reason = ('Files already identical. Nothing written' if same == len(part['files']) else
                          'No writes confirmed. Check the headset before retrying')
                skipped.append({'id': part_id, 'label': label, 'reason': reason})
                continue
            if written + same != len(part['files']):
                skipped.append({'id': part_id, 'label': label,
                                'reason': 'Some files were not restored. Check the plan and reference files'})
        done.append(dict(result, id=part_id, label=label))
    message = ('Wrote data for %d part%s' % (len(done), '' if len(done) == 1 else 's') if done else
               'No restores confirmed')
    if skipped:
        message += ', skipped %d' % len(skipped)
    return {'message': message, 'restored': done, 'skipped': skipped}


# ---- Game Mode ---------------------------------------------------------------

def session_status():
    return remote_json('session', timeout=30)


def session_command(selector):
    """Allow only fixed Game Mode commands, including older devkit selectors."""
    if selector not in SELECTORS:
        raise BackupError('this SteamOS build has no session switch command; use the steps in the guide')
    return shlex.join([selector, 'switch-to-game-mode' if selector == 'steamosctl' else 'gamescope'])


def return_to_game_mode(confirmed=False, *, check_target=None):
    if confirmed is not True:
        raise BackupError('confirm first: switching closes the desktop and any apps open in it')
    state = session_status()
    if state.get('mode') == 'game':
        return {'message': 'The headset is already in Game Mode. The desktop you see is a panel: '
                           'close it from the Steam dashboard.', 'state': state, 'switched': False}
    if state.get('mode') != 'desktop':
        # Only a desktop session seen running is switched: the switch restarts the session,
        # which would close whatever is running in Game Mode.
        raise BackupError("couldn't tell that the headset is in Desktop Mode, so nothing was changed. "
                          'Use the manual steps in the guide if it is stuck.')
    command = session_command(state.get('selector'))
    if check_target:
        check_target()
    try:
        # The session restarts under it, so the command may not get to answer.
        _ssh(command, timeout=60)
    except BackupError as error:
        if 'took too long' not in str(error):
            raise BackupError('the switch was refused: %s. Use the manual steps in the guide.' % error)
    return {'message': 'Asked the headset to return to Game Mode; it restarts its session in a few seconds',
            'state': state, 'switched': True, 'command': command}


def main():
    cmd, *args = sys.argv[1:] or ['help']
    try:
        if cmd == 'backup' and args in ([], ['--include-android']):
            print('Backups are unencrypted. Games and optional Android data may contain sign-ins.', file=sys.stderr)
            r = backup(lambda stage, percent=None: print(stage, file=sys.stderr), KINDS if args else DEFAULT_KINDS)
        elif cmd == 'list':
            r = list_backups()
        elif cmd == 'verify' and len(args) == 1:
            r = verify(args[0])
        elif cmd == 'plan' and len(args) == 1:
            r = restore_plan(args[0])
        elif cmd == 'restore' and len(args) >= 2:
            r = restore(args[0], args[1:], confirmed=True)
        elif cmd == 'session':
            r = session_status()
        elif cmd == 'game-mode':
            r = return_to_game_mode(confirmed=True)
        else:
            print(__doc__.strip().splitlines()[-1], file=sys.stderr)
            return 2
    except android.FrameError as error:
        print('error:', error, file=sys.stderr)
        return 1
    print(json.dumps(r, indent=1))
    if cmd == 'backup' and r['coverage'] != 'saved':
        return 1
    if cmd == 'verify' and r['coverage'] != 'saved':
        return 1
    if cmd == 'restore' and (not r['restored'] or r['skipped']):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
