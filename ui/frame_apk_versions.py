"""Explain APK requirements and find installable versions in F-Droid's indexes."""
from urllib.parse import quote, urlencode

import frame_android
import frame_catalog

ANDROID = dict(enumerate([
    '1.0', '1.1', '1.5', '1.6', '2.0', '2.0.1', '2.1', '2.2', '2.3', '2.3.3',
    '3.0', '3.1', '3.2', '4.0', '4.0.3', '4.1', '4.2', '4.3', '4.4', '4.4W',
    '5.0', '5.1', '6.0', '7.0', '7.1', '8.0', '8.1', '9', '10', '11', '12',
    '12L', '13', '14', '15', '16',
], 1))
REPOS = (('F-Droid', 'https://f-droid.org/repo/'),
         ('F-Droid archive', 'https://f-droid.org/archive/'),
         ('IzzyOnDroid', 'https://apt.izzysoft.de/fdroid/repo/'))
NOTE = ('Pick a version whose minimum is Android 11 or lower and that has an '
        'arm64-v8a build (or no native code). Installable does not mean every feature works.')


def android_name(sdk):
    if isinstance(sdk, int) and not isinstance(sdk, bool) and sdk in ANDROID:
        return 'Android ' + ANDROID[sdk]
    return f'Android API {sdk}'


def describe(info):
    sdk = info.get('min_sdk')
    minimum = (f'{android_name(sdk)} (API {sdk})'
               if isinstance(sdk, int) and not isinstance(sdk, bool) and sdk > 0
               else 'not specified')
    try:
        frame_android.check_installable(info)
        verdict = 'Passes the offline Lepton 11 checks. Use runtimes to check the Frame and probe to test launch.'
    except frame_android.FrameError as e:
        verdict = f'Blocked by the offline Lepton 11 checks. {e}'
    return (f"{info['package']} · {info.get('version') or '?'} "
            f"(code {info.get('version_code') if info.get('version_code') is not None else '?'})\n"
            f"Minimum: {minimum}\nABIs: {', '.join(info['abis']) or 'no native code'}\n{verdict}")


def search_links(package):
    if not isinstance(package, str) or not package:
        return []
    q = quote(package, safe='')
    return [{'source': name, 'url': url} for name, url in (
        ('APKMirror', 'https://www.apkmirror.com/?' + urlencode({'post_type': 'app_release', 's': package})),
        ('APKPure', 'https://apkpure.com/search?q=' + q),
        ('Uptodown', 'https://en.uptodown.com/android/search/' + q),
        ('F-Droid', 'https://search.f-droid.org/?q=' + q),
        ('GitHub', 'https://github.com/search?type=repositories&q=' + q),
    )]


def _versions(package, cached_only=False):
    if not isinstance(package, str) or not package:
        return [], []
    versions, errors, seen = [], [], set()
    for source, repo in REPOS:
        try:
            index = frame_catalog.load_index(repo, cached_only=cached_only)
        except Exception as e:  # one bad repo (dropped download, odd index) mustn't hide the others
            errors.append(f'Could not check {source}: {e}')
            continue
        if not isinstance(index, dict):
            continue
        entries = index.get(package, [])
        if not isinstance(entries, list):
            continue
        for v in entries:
            if not isinstance(v, dict):
                continue
            name = v.get('name')
            code = v.get('version_code')
            version = v.get('version')
            abis = v.get('abis', [])
            if (not isinstance(name, str) or not name.lstrip('/') or
                    not isinstance(code, int) or isinstance(code, bool) or
                    not isinstance(version, str) or not isinstance(abis, list)):
                continue
            sha256 = v.get('sha256')
            if not isinstance(sha256, str):
                sha256 = ''
            url = repo + name.lstrip('/')
            key = (code, sha256 or url)
            if key in seen:
                continue
            seen.add(key)
            versions.append(dict(v, version=version, version_code=code, abis=abis,
                                 sha256=sha256, url=url, source=source))
    return versions, errors


def alternatives(package, current_version_code=None):
    """At most eight releases, preferring arm64-only builds over universal builds."""
    if isinstance(current_version_code, bool):
        current_version_code = None
    versions, errors = _versions(package)
    versions = [v for v in versions if v['version_code'] != current_version_code]
    total = len(versions)
    versions.sort(key=lambda v: (v['abis'] == ['arm64-v8a'], v['version_code']), reverse=True)
    releases = {}
    for v in versions:
        releases.setdefault(v['version'], v)
    versions = sorted(releases.values(), key=lambda v: v['version_code'], reverse=True)[:8]
    return {'package': package, 'versions': versions, 'total': total,
            'links': search_links(package), 'note': NOTE, 'errors': errors}


def install(package, url):
    if not isinstance(package, str) or not isinstance(url, str):
        raise frame_android.FrameError('That version is no longer available; check the APK again')
    # Resolve the selection again: the client cannot supply a trusted hash or arbitrary URL.
    records, _ = _versions(package, cached_only=True)
    version = next((v for v in records if v['url'] == url), None)
    if not version:
        raise frame_android.FrameError('That version is no longer available; check the APK again')
    apk = frame_catalog.fetch_apk({'a': version['url'], 'h': version.get('sha256'), 'n': package})
    info = frame_android.apk_info(apk)
    if info['package'] != package or info.get('version_code') != version['version_code']:
        raise frame_android.FrameError('The downloaded APK does not match the selected version')
    return frame_android.install(apk, source=version['source'])
