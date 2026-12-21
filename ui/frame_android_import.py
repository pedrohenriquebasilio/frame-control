"""Import a local Android backup: one APK and its matching expansion files."""
import re
import time
from pathlib import Path, PurePosixPath
import shutil
import stat
import struct
import zipfile
import zlib

import frame_apk

import frame_android as android
import frame_quest as quest

OBB = re.compile(r'(main|patch)\.([0-9]+)\.([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)\.obb')

ARCHIVES = {'.xapk', '.apks', '.apkm'}
BUNDLE_EXTENSIONS = ARCHIVES | {'.zip'}
PC_ARCHIVE_EXTS = {'.exe', '.msi', '.dll', '.appimage', '.bat', '.cmd', '.com', '.dmg', '.pkg', '.deb', '.rpm'}
MAX_BYTES = 16 * 1024**3
MAX_FILES = 4096
METADATA = {'manifest.json', 'info.json', 'icon.png', 'toc.pb', 'meta.sai_v1.json', 'meta.sai_v2.json'}
WINDOWS_DEVICE = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', re.I)


def _parse_obb(filename):
    """(kind, version_code, package) for a standard Android OBB filename, else None."""
    match = OBB.fullmatch(filename)
    if not match:
        return None
    return match.group(1), int(match.group(2)), match.group(3)


def is_android_zip(path):
    """True when path is a readable ZIP archive containing Android APK/OBB payloads and no PC binaries."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES:
                return False
            has_android = False
            for member in members:
                if member.is_dir() or _finder_metadata(member.filename):
                    continue
                low = member.filename.lower()
                if any(low.endswith(ext) for ext in PC_ARCHIVE_EXTS):
                    return False
                if low.endswith(('.apk', '.obb')):
                    has_android = True
            return has_android
    except (OSError, zipfile.BadZipFile, struct.error, EOFError, RuntimeError, ValueError, zlib.error):
        return False


def is_bundle(path):
    """True for explicit Android bundle extensions (.xapk/.apks/.apkm) or detected Android .zip bundles."""
    suffix = Path(path).suffix.lower()
    if suffix in ARCHIVES:
        return True
    return suffix == '.zip' and is_android_zip(path)


def folder_has_android(path):
    """True when folder contains .apk/.obb files directly or in standard OBB subfolders."""
    root = Path(path)
    if not root.is_dir():
        return False
    for child in root.iterdir():
        if child.suffix.lower() in ('.apk', '.obb'):
            return True
    for candidate in (root / 'Android' / 'obb', root / 'obb'):
        if candidate.is_dir():
            for sub in candidate.iterdir():
                if sub.is_dir() and any(p.suffix.lower() == '.obb' for p in sub.iterdir()):
                    return True
    for child in root.iterdir():
        if child.is_dir() and android.PKG_RE.fullmatch(child.name):
            if any(p.suffix.lower() == '.obb' for p in child.iterdir()):
                return True
    return False


def _finder_metadata(name):
    parts = PurePosixPath(name).parts
    return bool(parts) and (parts[0] == '__MACOSX' or parts[-1] == '.DS_Store' or parts[-1].startswith('._'))


def _members(archive):
    """Ignore Finder sidecars and strip at most one shared enclosing folder.

    Original member names are still checked by _unpack before extraction.
    Android itself is a payload root, never an enclosing folder.
    """
    members = archive.infolist()
    names = [m.filename for m in members if not m.is_dir() and not _finder_metadata(m.filename)]
    first = names[0].split('/')[0] if names else ''
    prefix = first + '/' if first and first != 'Android' and all(n.startswith(first + '/') for n in names) else ''
    return [(m, m.filename[len(prefix):] if prefix and m.filename.startswith(prefix) else m.filename)
            for m in members]


def _path(name):
    parts = PurePosixPath(name.rstrip('/')).parts
    if (not parts or len(name) > 512 or len(parts) > 32 or name.startswith('/') or '\\' in name or
            any(ord(c) < 32 or ord(c) == 127 for c in name) or
            any(p in ('.', '..') or ':' in p or p.rstrip(' .') != p or WINDOWS_DEVICE.fullmatch(p)
                for p in parts) or
            '/'.join(parts) != name.rstrip('/')):
        raise android.FrameError('unsafe path in Android bundle: ' + name[:200])
    return parts


def _kind(name):
    parts = _path(name)
    if len(parts) >= 4 and parts[:2] == ('Android', 'data') and android.PKG_RE.fullmatch(parts[2]):
        raise android.FrameError('Android/data restore is not supported by this importer; choose an APK/OBB-only backup')
    if name.lower().endswith('.apk'):
        return 'apk', None, None
    if name.lower().endswith('.obb'):
        parsed = _parse_obb(parts[-1])
        if not parsed:
            raise android.FrameError(
                f"Malformed OBB filename '{parts[-1]}' in Android bundle. "
                'OBB needs its standard main/patch.<version>.<package>.obb name and Android/obb/<package> location.'
            )
        _, _, obb_pkg = parsed
        valid_layout = (
            len(parts) == 1
            or (len(parts) == 2 and parts[0] == obb_pkg)
            or (len(parts) == 3 and parts[0] == 'obb' and parts[1] == obb_pkg)
            or (len(parts) == 4 and parts[:2] == ('Android', 'obb') and parts[2] == obb_pkg)
        )
        if not valid_layout:
            raise android.FrameError(
                f"OBB '{name}' does not match its package folder for {obb_pkg}. "
                f'Place it at Android/obb/{obb_pkg}/{parts[-1]} (standard main/patch.<version>.<package>.obb name '
                'and Android/obb/<package> location).'
            )
        return 'obb', obb_pkg, None
    if (len(parts) == 1 and name in METADATA) or name.lower().endswith('.apk.idsig'):
        return 'metadata', None, None
    raise android.FrameError('Unsupported Android bundle file: ' + name + '; no files were installed')


def _unpack(path, root, budget):
    output, seen = [], set()
    with zipfile.ZipFile(path) as archive:
        members = _members(archive)
        if len(members) + budget['files'] > MAX_FILES:
            raise android.FrameError('Android import has too many files')
        declared = sum(m.file_size for m, _ in members)
        if declared + budget['bytes'] > MAX_BYTES or declared > max(0, shutil.disk_usage(root).free - 64 * 1024**2):
            raise android.FrameError('Android bundle exceeds the size limit or available staging space')
        # Validate the entire directory before creating any file.
        for member, name in members:
            _path(member.filename)
            key = member.filename.rstrip('/').casefold()
            mode = stat.S_IFMT(member.external_attr >> 16)
            if key in seen or member.flag_bits & 1 or mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise android.FrameError('Android bundle contains duplicate paths, encrypted files, links or special files')
            seen.add(key)
            if not member.is_dir() and not _finder_metadata(member.filename):
                _kind(name)
        for member, name in members:
            if member.is_dir():
                continue
            if _finder_metadata(member.filename):
                budget['bytes'] += member.file_size
                continue
            kind, pkg, rel = _kind(name)
            target = root.joinpath(*_path(member.filename))
            target.parent.mkdir(parents=True, exist_ok=True)
            size = 0
            with archive.open(member) as src, target.open('xb') as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    budget['bytes'] += len(chunk)
                    if budget['bytes'] > MAX_BYTES or size > member.file_size:
                        raise android.FrameError('Android bundle exceeds the size limit')
                    dst.write(chunk)
            if size != member.file_size:
                raise android.FrameError('Incomplete file in Android bundle: ' + member.filename)
            if kind != 'metadata':
                output.append((target, kind, pkg, rel))
        budget['files'] += len(members)
    return output


def unpack_bundle(path, root):
    """Extract a single explicit Android bundle into caller-owned staging.

    Reuse the regular backup inspector and installer; no archive metadata is
    trusted as package identity, and ordinary PC ZIPs keep their existing route.
    """
    try:
        entries = _unpack(Path(path), Path(root), {'bytes': 0, 'files': 0})
    except android.FrameError:
        raise
    except (OSError, TypeError, ValueError, RuntimeError, EOFError, struct.error, zlib.error,
            zipfile.BadZipFile) as error:
        raise android.FrameError('Could not read Android bundle: ' + str(error)) from error
    paths = [str(local) for local, _, _, _ in entries]
    if not any(Path(p).suffix.lower() == '.apk' for p in paths):
        raise android.FrameError(
            'Missing base APK: Android bundles must contain a base APK and optional supported splits or OBB files.'
        )
    return paths


def _apk_identity(path):
    """Use the manifest, not the filename, to identify a base or split APK."""
    try:
        with zipfile.ZipFile(path) as archive:
            elements = frame_apk.manifest_elements(
                frame_apk._read(archive, 'AndroidManifest.xml', frame_apk.MAX_MANIFEST))
        attrs = next((attrs for tag, attrs in elements if tag == 'manifest'), {})
        package = (attrs.get('package') or (None, None, None))[2]
        split = (attrs.get('split') or (None, None, None))[2]
        code = (attrs.get('versionCode') or (None, None, None))[1]
        major = (attrs.get('versionCodeMajor') or (None, 0, None))[1]
        if not isinstance(package, str) or not android.PKG_RE.fullmatch(package):
            raise android.FrameError(f'{path.name}: no valid package in APK manifest')
        return package, split, (major, code) if code is not None else None
    except (zipfile.BadZipFile, frame_apk.ApkError, OSError, UnicodeError,
            ValueError, RuntimeError, EOFError, zlib.error, struct.error,
            IndexError) as error:
        raise android.FrameError(f'Could not read APK manifest in {path.name}: {error}') from error


def _check_standalone(path):
    try:
        with zipfile.ZipFile(path) as archive:
            elements = frame_apk.manifest_elements(
                frame_apk._read(archive, 'AndroidManifest.xml', frame_apk.MAX_MANIFEST))
        if any((tag == 'manifest' and attrs.get('split', (None, None, None))[2]) or
               (tag == 'manifest' and attrs.get('requiredSplitTypes', (None, None, None))[2]) or
               (tag == 'application' and frame_apk._manifest_bool(attrs.get('isSplitRequired'), False))
               for tag, attrs in elements):
            raise android.FrameError('This backup needs split APKs. Include the matching arm64-v8a/asset split APKs '
                                     'alongside the base APK (or download a standalone/universal arm64-v8a APK).')
    except (zipfile.BadZipFile, frame_apk.ApkError, OSError, UnicodeError,
            ValueError, RuntimeError, EOFError, zlib.error, struct.error, IndexError) as error:
        raise android.FrameError('Could not read APK manifest: ' + str(error)) from error


def _collect_folder(folder):
    """Collect .apk and .obb files from folder and standard nested OBB folders."""
    found = []
    for p in sorted(folder.iterdir()):
        if p.suffix.lower() in ('.apk', '.obb'):
            found.append(p)
    for obb_root in (folder / 'Android' / 'obb', folder / 'obb'):
        if obb_root.is_dir():
            for child in sorted(obb_root.iterdir()):
                if child.is_dir():
                    found.extend(p for p in sorted(child.iterdir()) if p.suffix.lower() == '.obb')
                elif child.suffix.lower() == '.obb':
                    found.append(child)
    for child in sorted(folder.iterdir()):
        if child.is_dir() and android.PKG_RE.fullmatch(child.name):
            found.extend(p for p in sorted(child.iterdir()) if p.suffix.lower() == '.obb')
    return found


def _discover_sibling_obbs(apk, pkg, existing):
    """Discover matching .obb files beside apk or in standard sibling OBB folders."""
    discovered = []
    seen = set(existing)
    siblings = sorted(apk.parent.iterdir())
    for p in siblings:
        parsed = _parse_obb(p.name)
        if p not in seen and parsed and parsed[2] == pkg:
            discovered.append(p)
            seen.add(p)
    for obb_dir in (apk.parent / pkg, apk.parent / 'obb' / pkg, apk.parent / 'Android' / 'obb' / pkg):
        if obb_dir.is_dir():
            for p in sorted(obb_dir.iterdir()):
                parsed = _parse_obb(p.name)
                if p not in seen and parsed and parsed[2] == pkg:
                    discovered.append(p)
                    seen.add(p)
    return discovered


def _check_obb_folder_match(path, obb_pkg, nested_pkg_dirs=()):
    """Refuse an OBB located inside an obb/<other_package> or nested <other_package> folder."""
    parent = path.parent.name
    grandparent = path.parent.parent.name.lower() if path.parent.parent else ''
    if parent != obb_pkg and (grandparent == 'obb' or path.parent in nested_pkg_dirs):
        raise android.FrameError(
            f'{path.name} is inside folder {parent}/, which does not match its package {obb_pkg}. '
            f'Move it into Android/obb/{obb_pkg}/ or alongside the APK.'
        )


def _regular_stat(path):
    try:
        st = path.stat()
    except (OSError, ValueError):
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def inspect(paths, discover=False):
    """Inspect selected files before installing anything. Desktop APK drops can find
    sibling OBBs; browser uploads include only files explicitly selected by the user."""
    if not isinstance(paths, list) or not paths or len(paths) > 100:
        raise android.FrameError('Choose one game APK and its .obb game-data files together.')
    files, nested_pkg_dirs = [], set()
    for value in paths:
        if not isinstance(value, (str, Path)) or (isinstance(value, str) and not value.strip()):
            raise android.FrameError('Choose one game APK and its .obb game-data files together.')
        if '\x00' in str(value):
            raise android.FrameError('Could not read invalid path.')
        try:
            path = Path(value).expanduser().absolute()
            is_dir = path.is_dir()
            if is_dir:
                collected = _collect_folder(path)
                for p in collected:
                    if p.suffix.lower() == '.obb' and p.parent != path and android.PKG_RE.fullmatch(p.parent.name):
                        nested_pkg_dirs.add(p.parent)
                files.extend(collected)
            else:
                files.append(path)
        except (OSError, ValueError, RuntimeError) as error:
            raise android.FrameError(f'Could not read {str(value)}: {error}') from error
    files = list(dict.fromkeys(files))
    if not files or len(files) > 100:
        raise android.FrameError('No Android backup found. Choose a folder containing one APK and its game data.')
    stats = {}
    for path in files:
        if path.suffix.lower() == '.aab':
            raise android.FrameError(
                f'{path.name} is an Android App Bundle (.aab) publishing archive, not an installable APK. '
                'Build or download a standalone/universal arm64-v8a .apk (or .xapk/.apks/.apkm bundle with '
                'an arm64-v8a split) instead.'
            )
        st = _regular_stat(path)
        if path.suffix.lower() not in ('.apk', '.obb') or st is None or st.st_size == 0:
            raise android.FrameError(f'{path.name}: choose a nonempty APK or .obb game-data file.')
        stats[path] = st
    apks = [p for p in files if p.suffix.lower() == '.apk']
    apk, splits = None, []
    if apks:
        identities = [(p, *_apk_identity(p)) for p in apks]
        bases = [p for p, _, split, _ in identities if not split]
        if len(bases) == 0:
            names_list = ', '.join(p.name for p in apks[:5])
            raise android.FrameError(
                f'Missing base APK: only split APK(s) were found ({names_list}). '
                'Include the base APK alongside its splits (exactly one base APK is required).'
            )
        if len(bases) > 1:
            names_list = ', '.join(p.name for p in bases[:5])
            raise android.FrameError(
                f'Choose one game at a time: found {len(bases)} base APKs ({names_list}), '
                'but exactly one base APK is required.'
            )
        apk = bases[0]
        package, version = next((pkg, code) for p, pkg, _, code in identities if p == apk)
        split_names = set()
        for path, pkg, split, code in identities:
            if path == apk:
                continue
            if pkg != package or split in split_names:
                raise android.FrameError('Split APKs must have the same package and distinct split names.')
            if version is None or code is None or code != version:
                raise android.FrameError('Split APK version cannot be verified against the base APK.')
            split_names.add(split)
            splits.append(path)
    split_extra_bytes = 0
    if apk:
        if not splits:
            _check_standalone(apk)
        info = android.apk_info(str(apk))
        if not splits:
            try:
                android.check_installable(info, has_splits=False, connected=True)
            except android.FrameError as error:
                error.apk = {'package': info['package'], 'version_code': info.get('version_code'),
                             'blocker': str(error)}
                raise
        else:
            added = android.split_entries(str(apk), [str(p) for p in splits])
            split_extra_bytes = sum(size for _, _, size in added.values())
            split_abis = sorted({name.split('/')[1] for name in added if name.startswith('lib/') and name.count('/') >= 2})
            bad_abis = [abi for abi in split_abis if abi != 'arm64-v8a']
            all_abis = sorted(set(info.get('abis') or []) | set(split_abis))
            if bad_abis:
                if 'arm64-v8a' not in all_abis:
                    err = android.FrameError(
                        f"This split set only includes native libraries for another device ({', '.join(bad_abis)}), "
                        'with no arm64-v8a build; Lepton is 64-bit ARM only. '
                        'Download the arm64-v8a split variant for the Frame instead.'
                    )
                    err.apk = {'package': info['package'], 'version_code': info.get('version_code'),
                               'blocker': str(err)}
                    raise err
                raise android.FrameError(
                    f"This split set includes native libraries for another device ({', '.join(bad_abis)}). "
                    'Choose only the arm64-v8a split for the Frame.'
                )
            try:
                android.check_installable(dict(info, abis=all_abis), has_splits=True, connected=True)
            except android.FrameError as error:
                error.apk = {'package': info['package'], 'version_code': info.get('version_code'),
                             'blocker': str(error)}
                raise
        checked = quest.inspect(info['package'], str(apk), [str(p) for p in splits], info=info, connected=True)
        checked['min_sdk'] = info.get('min_sdk')
        pkg = checked['package']
        if discover and len(files) == 1:
            try:
                files.extend(_discover_sibling_obbs(apk, pkg, files))
            except OSError as error:
                raise android.FrameError(f'Could not read {apk.parent.name or str(apk.parent)}: {error}') from error
    else:
        malformed = [p for p in files if _parse_obb(p.name) is None]
        if malformed:
            raise android.FrameError(
                f"Malformed OBB filename '{malformed[0].name}'. "
                'OBB files must be named main.<version>.<package>.obb or patch.<version>.<package>.obb.'
            )
        packages = {_parse_obb(p.name)[2] for p in files}
        if len(packages) != 1:
            raise android.FrameError('Choose the APK and game-data files for one game together.')
        pkg = packages.pop()
        if not android.PKG_RE.fullmatch(pkg):
            raise android.FrameError('The game-data filename has an invalid Android package name.')
        meta = android.read_meta(pkg)
        if not meta:
            raise android.FrameError('This game is not installed. Add its APK alongside these game-data files.')
        checked = {k: meta.get(k) for k in ('package', 'label', 'version', 'version_code')}
        checked['label'] = meta.get('label') or pkg
        checked['version_code'] = quest._installed_code(pkg, meta)
        if checked['version_code'] is None:
            raise android.FrameError('Add the matching APK so Frame Control can check which game version this data belongs to.')
        checked['warnings'] = []
    obb = [p for p in files if p.suffix.lower() == '.obb']
    if len(obb) > 99:
        raise android.FrameError('Choose one APK and at most 99 game-data files.')
    if obb and checked['version_code'] is None:
        raise android.FrameError('The APK has no readable version code, so its game-data target cannot be checked.')
    names, seen_obb_kinds = set(), {}
    ver_hint = checked['version_code'] if checked['version_code'] is not None else '<version>'
    for path in obb:
        parsed = _parse_obb(path.name)
        if not parsed:
            raise android.FrameError(
                f"Malformed OBB filename '{path.name}' (does not belong to {checked['label']}). "
                f'OBB files must be named main.<version>.<package>.obb or patch.<version>.<package>.obb '
                f'(for example, main.{ver_hint}.{pkg}.obb).'
            )
        obb_kind, obb_ver, obb_pkg = parsed
        if obb_pkg != pkg:
            raise android.FrameError(
                f'{path.name} is for package {obb_pkg}, so it does not belong to {checked["label"]} ({pkg}). '
                f'Choose matching game data (main.<version>.{pkg}.obb or patch.<version>.{pkg}.obb).'
            )
        _check_obb_folder_match(path, obb_pkg, nested_pkg_dirs)
        st = stats.get(path) or _regular_stat(path)
        if st is None or not st.st_size or path.name in names:
            raise android.FrameError(f'{path.name}: game-data files must be nonempty and have unique names.')
        stats[path] = st
        names.add(path.name)
        if checked['version_code'] is not None and obb_ver > checked['version_code']:
            checked['warnings'].append(
                f'{path.name} is for version code {obb_ver}, which is newer than {checked["label"]}\'s APK '
                f'(version code {checked["version_code"]}); the game may ignore it unless the matching APK version is installed.'
            )
        if obb_kind in seen_obb_kinds:
            checked['warnings'].append(
                f'Multiple {obb_kind} OBB files were included ({seen_obb_kinds[obb_kind]} and {path.name}); '
                'Android games normally use only one main and one patch OBB.'
            )
        else:
            seen_obb_kinds[obb_kind] = path.name
    apk_bytes = (stats[apk].st_size + split_extra_bytes) if apk else 0
    obb_bytes = sum(stats[p].st_size for p in obb)
    payload_bytes = apk_bytes + obb_bytes
    headroom_bytes = android.headset_space_headroom(payload_bytes)
    space = {
        'apk_bytes': apk_bytes,
        'obb_bytes': obb_bytes,
        'payload_bytes': payload_bytes,
        'headroom_bytes': headroom_bytes,
        'required_bytes': android.headset_space_required(apk_bytes=apk_bytes, obb_bytes=obb_bytes),
    }
    return {'apk': apk, 'splits': splits, 'obb': obb, 'checked': checked, 'space': space,
            'signatures': {str(p): (stats[p].st_size, stats[p].st_mtime_ns) for p in [*apks, *obb]}}


def public(plan):
    checked = plan['checked']
    signatures = plan['signatures']
    space = plan.get('space') or {}
    return {**checked, 'apk': plan['apk'].name if plan['apk'] else None,
            'splits': [p.name for p in plan['splits']],
            'obb': [{'name': p.name, 'size': signatures[str(p)][0]} for p in plan['obb']],
            'size': sum(size for size, _ in signatures.values()),
            'required_bytes': space.get('required_bytes', 0)}


def _plan_payload_bytes(plan):
    space = plan.get('space')
    if isinstance(space, dict) and 'apk_bytes' in space and 'obb_bytes' in space:
        return int(space['apk_bytes']), int(space['obb_bytes'])
    signatures = plan.get('signatures') or {}
    apk_bytes = 0
    if plan.get('apk'):
        apk_bytes = signatures.get(str(plan['apk']), (0, 0))[0]
        if plan.get('splits'):
            apk_bytes += android.split_size([str(p) for p in plan['splits']])
    obb_bytes = sum(signatures.get(str(p), (0, 0))[0] for p in plan.get('obb') or [])
    return apk_bytes, obb_bytes


def install(plan, display='auto', progress=None):
    """The explicit Import button authorizes starting the game to add its data.
    Reuse the Quest import's instance/version checks, verified transfer and close."""
    report = progress or (lambda *_: None)
    if display not in ('auto', 'flat', 'vr'):
        raise android.FrameError('Invalid Android display mode.')
    for path, signature in plan['signatures'].items():
        st = _regular_stat(Path(path))
        if st is None or (st.st_size, st.st_mtime_ns) != signature:
            raise android.FrameError('The backup changed after it was read. Choose the files again.')
    checked = plan['checked']
    pkg, label = checked['package'], checked['label']
    apk_bytes, obb_bytes = _plan_payload_bytes(plan)
    with android._install_lock:
        if plan['apk']:
            if quest._running(pkg):
                raise android.FrameError(f'Close {label} on the Frame, then try importing again.')
            quest._check_downgrade(android.read_meta(pkg), checked, False)
            android.check_headset_space(apk_bytes=apk_bytes, obb_bytes=obb_bytes, label=label,
                                        target=android.APPS_DIR)
            report('Installing the game app', 15)
            meta = android.install(str(plan['apk']), source=plan['apk'].name,
                                   flatscreen=None if display == 'auto' else display == 'flat',
                                   splits=[str(p) for p in plan['splits']])
        else:
            meta = android._meta_or_fail(pkg)
            if obb_bytes:
                android.check_headset_space(obb_bytes=obb_bytes, label=label, target=android.COMPAT)
        if not plan['obb']:
            report('Done', 100)
            warnings = list(checked['warnings']) + list(meta.get('vr_issues') or [])
            return {'message': f'Added {label} to Steam. Use Test on Frame in Installed apps to verify Android installation and launch.', 'app': meta,
                    'needs_game_data': False, 'warnings': warnings}
        try:
            if not quest._running(pkg):
                report('Starting the game to add its data', 55)
                android.launch(pkg)
                deadline = time.monotonic() + 90
                while not quest._running(pkg):
                    if time.monotonic() >= deadline:
                        raise android.FrameError('The game did not start. Check that Steam is open on the Frame.')
                    time.sleep(2)
            report('Preparing Android for game data', 65)
            quest._wait_ready(meta)
            # Android can be booted before Lepton has installed the APK.
            deadline = time.monotonic() + 90
            while True:
                try:
                    quest._check_android_package(meta, checked['version_code'])
                    break
                except quest.QuestError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(2)
            result = quest.add_game_data(pkg, checked, plan['obb'], None, report,
                                         checked['warnings'], source='your backup')
            if result['closed']:
                result['message'] = (f'Imported {label} and {len(plan["obb"])} game-data '
                                     f'file{"s" if len(plan["obb"]) != 1 else ""}. '
                                     'Ready to open from your Steam library.')
            return result
        except Exception as error:
            closed, why = quest._close(pkg)
            detail = ('The game is closed.' if closed else f'Close the game on the Frame ({why}).')
            raise android.FrameError(f'{label} is installed, but its game-data setup did not finish: {error}. '
                                     f'{detail} Import the same backup again to retry.') from error
        except BaseException:
            quest._close(pkg)
            raise
