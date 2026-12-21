"""Offline version lookup with small index-v2 fixtures."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import io
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ui'))
import frame_apk_versions as versions
import frame_catalog
import frame_android


def build(code, sdk=30, abis=None):
    return {'manifest': {'versionName': str(code), 'versionCode': code,
                         'usesSdk': {'minSdkVersion': sdk}, 'nativecode': abis or []},
            'file': {'name': f'/example_{code}.apk', 'sha256': str(code).zfill(64)}}


class VersionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = os.path.join(self.tmp.name, 'data')
        os.mkdir(data)
        for name, builds in [('index-v2.json', [build(5, 33), build(4, abis=['x86_64']),
                                               build(3, abis=['arm64-v8a', 'x86_64']), build(2)]),
                             ('index-v2.archive.json', [build(1, 21), build(2)]),
                             ('index-v2.izzy.json', [])]:
            with open(os.path.join(data, name), 'w') as f:
                json.dump({'packages': {'org.example.app': {'versions': {str(i): b for i, b in enumerate(builds)}}}}, f)
        self.enter_patch(patch.object(frame_catalog, 'CATALOG', self.tmp.name))
        self.enter_patch(patch.dict(os.environ, {'FRAME_CONTROL_APP': ''}))
        self.network = self.enter_patch(patch.object(frame_catalog.urllib.request, 'urlopen', side_effect=AssertionError('network used')))

    def enter_patch(self, p):
        result = p.start()
        self.addCleanup(p.stop)
        return result

    def test_filter_order_archive_and_dedup(self):
        result = versions.alternatives('org.example.app')
        self.assertEqual([v['version_code'] for v in result['versions']], [3, 2, 1])
        self.assertEqual(result['versions'][-1]['source'], 'F-Droid archive')
        self.assertEqual(result['versions'][-1]['url'], 'https://f-droid.org/archive/example_1.apk')
        self.assertEqual(result['errors'], [])
        self.network.assert_not_called()

    def test_current_version(self):
        result = versions.alternatives('org.example.app', 3)
        self.assertEqual([v['version_code'] for v in result['versions']], [2, 1])

    def test_fallback(self):
        result = versions.alternatives('com.missing.app')
        self.assertEqual(result['versions'], [])
        self.assertEqual([v['source'] for v in result['links']], ['APKMirror', 'APKPure', 'Uptodown', 'F-Droid', 'GitHub'])
        self.assertTrue(all('com.missing.app' in v['url'] for v in result['links']))
        self.assertIn('Android 11', result['note'])
        self.assertIn('arm64-v8a', result['note'])

    def test_failed_indexes_keep_search_links(self):
        with patch.object(frame_catalog, 'load_index', side_effect=OSError('offline')):
            result = versions.alternatives('org.example.app')
        self.assertEqual(len(result['errors']), 3)
        self.assertEqual(len(result['links']), 5)

    def test_no_compatible_versions(self):
        with patch.object(frame_catalog, 'load_index', return_value={}):
            result = versions.alternatives('org.example.app')
        self.assertEqual(result['versions'], [])
        self.assertEqual(len(result['links']), 5)

    def test_reduction_memory_cache_and_refresh(self):
        repo = versions.REPOS[0][1]
        index = frame_catalog.load_index(repo)
        self.assertEqual([v['version_code'] for v in index['org.example.app']], [3, 2])
        self.assertEqual(set(index['org.example.app'][0]),
                         {'version', 'version_code', 'min_sdk', 'abis', 'name', 'sha256'})
        raw = os.path.join(self.tmp.name, 'data', 'index-v2.json')
        self.assertTrue(os.path.exists(raw))  # the catalogue build reads it
        os.utime(raw, ns=(1, 1))
        with patch.object(frame_catalog.json, 'load', side_effect=AssertionError('reparsed')):
            self.assertIs(frame_catalog.load_index(repo), index)
        path = raw + '.installable-v1'
        with open(path, 'w') as f:
            json.dump({}, f)
        os.utime(path, ns=(1, 1))
        self.assertEqual(frame_catalog.load_index(repo, cached_only=True), {})
        payload = json.dumps({'packages': {'org.example.app': {'versions': {'x': build(9)}}}}).encode()
        with patch.object(frame_catalog.urllib.request, 'urlopen', return_value=io.BytesIO(payload)) as fetch:
            self.assertEqual(frame_catalog.load_index(repo)['org.example.app'][0]['version_code'], 9)
            fetch.assert_called_once()
        self.assertTrue(os.path.exists(raw))

    def test_malformed_entries_are_skipped(self):
        raw = os.path.join(self.tmp.name, 'odd.json')
        with open(raw, 'w') as f:
            json.dump({'packages': {'a.b': {'versions': {'x': {'manifest': {}}, 'y': None, 'z': build(4)}},
                                    'c.d': {'versions': None}, 'e.f': []}}, f)
        self.assertEqual([v['version_code'] for v in frame_catalog._reduce_index(raw)['a.b']], [4])

    def test_one_failing_repo_keeps_the_others(self):
        real = frame_catalog.load_index
        def load(repo, cached_only=False):
            if 'izzy' in repo:
                raise KeyError('file')
            return real(repo, cached_only=cached_only)
        with patch.object(frame_catalog, 'load_index', side_effect=load):
            result = versions.alternatives('org.example.app')
        self.assertEqual([v['version_code'] for v in result['versions']], [3, 2, 1])
        self.assertEqual(len(result['errors']), 1)

    def test_newer_raw_index_outdates_reduced_copy(self):
        repo = versions.REPOS[0][1]
        frame_catalog.load_index(repo)
        raw = os.path.join(self.tmp.name, 'data', 'index-v2.json')
        with open(raw, 'w') as f:
            json.dump({'packages': {'org.example.app': {'versions': {'x': build(8)}}}}, f)
        os.utime(raw, ns=(time.time_ns() + 10**9,) * 2)
        self.assertEqual(frame_catalog.load_index(repo)['org.example.app'][0]['version_code'], 8)

    def test_concurrent_requests_share_download(self):
        raw = os.path.join(self.tmp.name, 'data', 'index-v2.json')
        os.remove(raw)
        payload = json.dumps({'packages': {'org.example.app': {'versions': {'x': build(7)}}}}).encode()
        with patch.object(frame_catalog.urllib.request, 'urlopen', side_effect=lambda *a, **k: io.BytesIO(payload)) as fetch:
            with ThreadPoolExecutor(max_workers=4) as pool:
                indexes = list(pool.map(frame_catalog.load_index, [versions.REPOS[0][1]] * 4))
            fetch.assert_called_once()
        self.assertTrue(all(index is indexes[0] for index in indexes))

    def test_failed_refresh_preserves_cache(self):
        repo = versions.REPOS[0][1]
        index = frame_catalog.load_index(repo)
        path = os.path.join(self.tmp.name, 'data', 'index-v2.json.installable-v1')
        os.utime(path, ns=(1, 1))
        os.utime(os.path.join(self.tmp.name, 'data', 'index-v2.json'), ns=(1, 1))
        with patch.object(frame_catalog.urllib.request, 'urlopen', return_value=io.BytesIO(b'{')):
            with self.assertRaises(ValueError):
                frame_catalog.load_index(repo)
        self.assertEqual(frame_catalog.load_index(repo, cached_only=True), index)
        self.assertFalse(any(name.endswith('.part') for name in os.listdir(os.path.dirname(path))))

    def test_stream_boundaries_and_invalid_index(self):
        raw = os.path.join(self.tmp.name, 'stream.json')
        with open(raw, 'w') as f:
            json.dump({'repo': {'description': 'é' * 70000}, 'packages': {
                'org.example.app': {'metadata': {'text': 'escaped " packages { }' * 6000},
                                    'versions': {'x': build(7)}}}, 'tail': {}}, f)
        self.assertEqual(frame_catalog._reduce_index(raw)['org.example.app'][0]['version_code'], 7)
        for invalid in ('{}', '{"packages": []}', '{"packages": {', '{"packages": {}} trailing'):
            with open(raw, 'w') as f:
                f.write(invalid)
            with self.assertRaises(ValueError):
                frame_catalog._reduce_index(raw)

    def test_cap_and_preferred_build(self):
        records = [dict(version=str(i), version_code=i, min_sdk=21, abis=[],
                        name='/app_%s.apk' % i, sha256=str(i)) for i in range(20)]
        records += [dict(records[-1], version_code=21, abis=['arm64-v8a'], name='/arm.apk'),
                    dict(records[-1], version_code=22, abis=['arm64-v8a', 'x86_64'], name='/all.apk')]
        with patch.object(frame_catalog, 'load_index', return_value={'org.example.app': records}):
            result = versions.alternatives('org.example.app')
        self.assertEqual(result['total'], 22)
        self.assertEqual(len(result['versions']), 8)
        self.assertEqual(len({v['version'] for v in result['versions']}), 8)
        self.assertEqual([v['version_code'] for v in result['versions']], [21, 18, 17, 16, 15, 14, 13, 12])

    def test_android_names_and_verdict(self):
        for sdk, name in [(23, 'Android 6.0'), (30, 'Android 11'), (32, 'Android 12L'), (33, 'Android 13'), (99, 'Android API 99')]:
            self.assertEqual(versions.android_name(sdk), name)
        info = {'package': 'org.example.app', 'label': 'Example', 'version': '5.0',
                'version_code': 50, 'min_sdk': 33, 'abis': ['arm64-v8a']}
        description = versions.describe(info)
        for text in ['org.example.app', '5.0', 'code 50', 'Android 13', 'arm64-v8a', 'Blocked by the offline Lepton 11 checks']:
            self.assertIn(text, description)
        info.update(min_sdk=30, abis=[])
        self.assertIn('Passes the offline Lepton 11 checks', versions.describe(info))
        info['abis'] = ['armeabi-v7a']
        self.assertIn('no arm64-v8a build', versions.describe(info))

    def test_wrong_abi_error_says_which_file_to_get(self):
        import frame_telemetry
        for abis in (['armeabi-v7a'], ['x86_64']):  # the two per-ABI Grayjay files users tried
            info = {'label': 'Grayjay', 'min_sdk': 28, 'abis': abis}
            with self.assertRaises(frame_android.FrameError) as error:
                frame_android.check_installable(info)
            message = str(error.exception)
            self.assertIn('no arm64-v8a build (%s)' % abis[0], message)
            self.assertIn('download the APK marked arm64-v8a', message)
            self.assertEqual(frame_telemetry.categorize(message)[0], 'apk_wrong_abi')
        frame_android.check_installable({'label': 'Universal', 'min_sdk': 28,
                                         'abis': ['arm64-v8a', 'armeabi-v7a', 'x86', 'x86_64']})

    def test_wrong_file_reports_do_not_rate_the_app(self):
        reports = frame_catalog.reports
        wrong_file = {'package': 'org.example.app', 'version': '391', 'result': 'install_failed',
                      'notes': 'Example has no arm64-v8a build (x86_64); Lepton is 64-bit ARM only',
                      'date': '2026-10-01T10:00:00'}
        self.assertIsNone(reports.verdict([wrong_file]))
        app = frame_catalog.catalog_build.finalize({'pr': 'likely', 'pw': ['No known blockers']}, [wrong_file])
        self.assertEqual((app['r'], app['t']), ('likely', False))  # the prediction stands
        # A real installer failure, a crash or a person's rating still counts.
        installer = dict(wrong_file, notes='INSTALL_FAILED_INVALID_APK')
        self.assertEqual(reports.verdict([installer])[0], 'no')
        crash = dict(wrong_file, result='crashes', notes=None, date='2026-10-02')
        self.assertEqual(reports.verdict([wrong_file, crash])[0], 'no')
        rated = dict(wrong_file, rating='works', date='2026-10-03')
        self.assertEqual(reports.verdict([wrong_file, rated])[0], 'works')

    def test_install_resolves_index_hash(self):
        versions.alternatives('org.example.app')
        with patch.object(versions, 'alternatives', side_effect=AssertionError('recomputed')), \
                patch.object(frame_catalog, 'fetch_apk', return_value='/tmp/example.apk') as fetch, \
                patch.object(frame_android, 'apk_info', return_value={'package': 'org.example.app', 'version_code': 1}), \
                patch.object(frame_android, 'install', return_value={'label': 'Example'}) as install:
            versions.install('org.example.app', 'https://f-droid.org/archive/example_1.apk')
            self.assertEqual(fetch.call_args[0][0]['h'], str(1).zfill(64))
            install.assert_called_once_with('/tmp/example.apk', source='F-Droid archive')
        with self.assertRaises(frame_android.FrameError):
            versions.install('org.example.app', 'https://evil.example/app.apk')

    def test_install_checks_identity_without_network_refresh(self):
        versions.alternatives('org.example.app')
        for name in ('index-v2.json', 'index-v2.archive.json'):
            os.utime(os.path.join(self.tmp.name, 'data', name + '.installable-v1'), ns=(1, 1))
        for info in ({'package': 'wrong.package', 'version_code': 1},
                     {'package': 'org.example.app', 'version_code': 99}):
            with patch.object(frame_catalog, 'fetch_apk', return_value='/tmp/example.apk'), \
                    patch.object(frame_android, 'apk_info', return_value=info), \
                    patch.object(frame_android, 'install') as install:
                with self.assertRaises(frame_android.FrameError):
                    versions.install('org.example.app', 'https://f-droid.org/archive/example_1.apk')
                install.assert_not_called()
        self.network.assert_not_called()

    def test_corrupt_reduced_index_cache_rebuilds_from_raw(self):
        repo = versions.REPOS[0][1]
        path = os.path.join(self.tmp.name, 'data', 'index-v2.json.installable-v1')
        for raw_cache in ('{', 'null', '[]'):
            with self.subTest(raw_cache=raw_cache):
                frame_catalog._indexes.pop(path, None)
                with open(path, 'w') as f:
                    f.write(raw_cache)
                self.assertEqual(frame_catalog.load_index(repo, cached_only=True), {})
                rebuilt = frame_catalog.load_index(repo)
                self.assertEqual([v['version_code'] for v in rebuilt['org.example.app']], [3, 2])
        self.network.assert_not_called()

    def test_fetch_apk_validates_filename_strips_query_and_normalizes_sha256(self):
        import hashlib
        payload = b'fake-apk-bytes'
        digest_upper = hashlib.sha256(payload).hexdigest().upper()
        cache = os.path.join(self.tmp.name, 'apk-cache')
        with patch.object(frame_catalog, 'CACHE', cache):
            for bad_url in ('https://f-droid.org/repo/', 'https://f-droid.org/repo/..',
                            'https://f-droid.org/repo/.hidden.apk'):
                with self.subTest(bad_url=bad_url), self.assertRaises(frame_android.FrameError):
                    frame_catalog.fetch_apk({'a': bad_url, 'h': digest_upper, 'n': 'Bad'})
            self.network.assert_not_called()
            with patch.object(frame_catalog.urllib.request, 'urlopen', return_value=io.BytesIO(payload)):
                saved = frame_catalog.fetch_apk({
                    'a': 'https://f-droid.org/repo/org.example_1.apk?v=2',
                    'h': digest_upper,
                    'n': 'Example',
                })
            self.assertEqual(os.path.basename(saved), 'org.example_1.apk')
            with open(saved, 'rb') as f:
                self.assertEqual(f.read(), payload)

    def test_environment_preserves_missing_steamos_build_id_line(self):
        saved = dict(frame_catalog._env)
        frame_catalog._env.clear()
        self.addCleanup(lambda: (frame_catalog._env.clear(), frame_catalog._env.update(saved)))
        with patch.object(frame_android, 'ssh', return_value='\n9876543\n'):
            self.assertEqual(frame_catalog.environment(), {'steamos': None, 'lepton': '9876543'})

    def test_reduce_index_handles_non_dict_uses_sdk(self):
        raw = os.path.join(self.tmp.name, 'null_sdk.json')
        entry1 = {'manifest': {'versionName': '1', 'versionCode': 1, 'usesSdk': None}, 'file': {'name': '/a.apk'}}
        entry2 = {'manifest': {'versionName': '2', 'versionCode': 2, 'usesSdk': []}, 'file': {'name': '/b.apk'}}
        with open(raw, 'w', encoding='utf-8') as f:
            json.dump({'packages': {'org.example.a': {'versions': {'1': entry1, '2': entry2}}}}, f)
        reduced = frame_catalog._reduce_index(raw)
        self.assertEqual([v['min_sdk'] for v in reduced['org.example.a']], [1, 1])

    def test_load_index_uses_utf8_for_cache_read_and_write(self):
        import builtins
        repo = versions.REPOS[0][1]
        real_open = builtins.open
        encodings = []

        def tracked_open(file, mode='r', *args, **kwargs):
            if str(file).endswith('.installable-v1') or str(file).endswith('.part'):
                if 'b' not in mode:
                    encodings.append((mode, kwargs.get('encoding')))
            return real_open(file, mode, *args, **kwargs)

        with patch.object(builtins, 'open', side_effect=tracked_open):
            frame_catalog.load_index(repo)
            frame_catalog._indexes.clear()
            frame_catalog.load_index(repo)
        self.assertTrue(encodings)
        self.assertTrue(all(enc == 'utf-8' for _, enc in encodings), encodings)

    def test_fetch_apk_caps_size_wraps_http_exception_and_rejects_colon_or_del(self):
        import http.client
        cache = os.path.join(self.tmp.name, 'apk-cache-harden')
        digest = 'a' * 64
        with patch.object(frame_catalog, 'CACHE', cache):
            for bad_url in ('https://f-droid.org/repo/app:stream.apk', 'https://f-droid.org/repo/app\x7f.apk'):
                with self.subTest(bad_url=bad_url), self.assertRaisesRegex(frame_android.FrameError, 'filename'):
                    frame_catalog.fetch_apk({'a': bad_url, 'h': digest, 'n': 'Bad'})
            with patch.object(frame_catalog.urllib.request, 'urlopen',
                              side_effect=http.client.IncompleteRead(b'part')):
                with self.assertRaisesRegex(frame_android.FrameError, "couldn't download"):
                    frame_catalog.fetch_apk({'a': 'https://f-droid.org/repo/ok.apk', 'h': digest, 'n': 'Ok'})
            with patch.object(frame_catalog, 'MAX_APK', 16), \
                    patch.object(frame_catalog.urllib.request, 'urlopen', return_value=io.BytesIO(b'x' * 64)):
                with self.assertRaisesRegex(frame_android.FrameError, 'too large'):
                    frame_catalog.fetch_apk({'a': 'https://f-droid.org/repo/big.apk', 'h': digest, 'n': 'Big'})
            self.assertFalse(any(n.endswith('.part') for n in os.listdir(cache)))

    def test_fetch_icon_handles_none_icon_field(self):
        self.assertIsNone(frame_catalog.fetch_icon({'i': None}))

    def test_add_report_rejects_trailing_newline_and_non_string_package(self):
        for bad in ('org.example.app\n', 123, ['org.example.app']):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                frame_catalog.add_report(bad, '1.0', rating='works')

    def test_recent_reports_skips_malformed_rows_and_handles_non_string_dates(self):
        rows = ['bad', {'date': '2026-01-01'}, {'package': 'org.example.app', 'date': 12345},
                {'package': 'org.example.app', 'date': '2026-02-01'}]
        with patch.object(frame_catalog, 'catalog'), \
                patch.object(frame_catalog.compat_db, 'load', return_value=rows):
            recent = frame_catalog.recent_reports()
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[0]['date'], '2026-02-01')

    def test_android_name_and_describe_ignore_bool_or_unhashable_sdk(self):
        self.assertEqual(versions.android_name(True), 'Android API True')
        self.assertEqual(versions.android_name([30]), 'Android API [30]')
        info = {'package': 'org.example.app', 'label': 'Example', 'version': '1.0',
                'version_code': 1, 'min_sdk': True, 'abis': []}
        self.assertIn('Minimum: not specified', versions.describe(info))

    def test_alternatives_skips_malformed_index_entries_and_bool_current_code(self):
        valid = {'version': '1.0', 'version_code': 1, 'min_sdk': 21, 'abis': ['arm64-v8a'],
                 'name': '/good_1.apk', 'sha256': '1' * 64}
        bad_records = [
            'not-a-dict',
            {'version': '2.0', 'version_code': 2, 'abis': [], 'name': 123},
            {'version': '2.1', 'version_code': 3, 'abis': [], 'name': '///'},
            {'version': '2.2', 'version_code': True, 'abis': [], 'name': '/bool.apk'},
            {'version': '2.3', 'version_code': '4', 'abis': [], 'name': '/strcode.apk'},
            {'version': ['bad'], 'version_code': 5, 'abis': [], 'name': '/badver.apk'},
            {'version': '2.5', 'version_code': 6, 'abis': 'arm64-v8a', 'name': '/badabi.apk'},
            {'version': '2.6', 'version_code': 7, 'abis': [], 'name': '/badsha.apk', 'sha256': ['x']},
            valid,
        ]
        responses = iter([
            ['not-a-dict'],
            {'org.example.app': 'not-a-list'},
            {'org.example.app': bad_records},
        ])
        with patch.object(frame_catalog, 'load_index', side_effect=lambda *a, **k: next(responses)):
            result = versions.alternatives('org.example.app', current_version_code=True)
        self.assertEqual([v['version_code'] for v in result['versions']], [7, 1])
        self.assertEqual(versions.alternatives(None)['versions'], [])
        self.assertEqual(versions.alternatives(None)['links'], [])

    def test_install_missing_sha256_raises_frame_error_not_key_error(self):
        record = {'version': '1.0', 'version_code': 1, 'min_sdk': 21, 'abis': [], 'name': '/nohash.apk'}
        with patch.object(frame_catalog, 'load_index', return_value={'org.example.app': [record]}):
            with self.assertRaisesRegex(frame_android.FrameError, 'SHA-256'):
                versions.install('org.example.app', 'https://f-droid.org/repo/nohash.apk')

    def test_catalog_app_fetch_install_and_recent_reports_guard_malformed_inputs(self):
        # catalog() must tolerate non-dict rows and non-string dates in compat_db.load().
        os.makedirs(os.path.join(self.tmp.name, 'site'), exist_ok=True)
        apps_js = os.path.join(self.tmp.name, 'site', 'apps.js')
        with open(apps_js, 'w', encoding='utf-8') as f:
            f.write('const APPS = [];')
        rows = ['bad', {'package': 'org.example.app', 'date': 12345}, {'package': 'org.example.app', 'date': '2026-02-01'}]
        with patch.object(frame_catalog.compat_db, 'load', return_value=rows), \
                patch.object(frame_catalog.catalog_build, 'load_catalog', return_value=[]), \
                patch.dict(frame_catalog._cache, {'mtime': None, 'sig': None, 'apps': None, 'by_pkg': {}}):
            self.assertEqual(frame_catalog.catalog(), [])
            # Unhashable pkg must raise FrameError, not TypeError.
            with self.assertRaises(frame_android.FrameError):
                frame_catalog.app(['unhashable'])

        # fetch_apk() must reject non-dict input and handle missing 'n' cleanly.
        with self.assertRaises(frame_android.FrameError):
            frame_catalog.fetch_apk('not-a-dict')
        with self.assertRaisesRegex(frame_android.FrameError, 'SHA-256'):
            frame_catalog.fetch_apk({'a': 'https://f-droid.org/repo/app.apk'})

        # install() with empty 'why' must raise FrameError, not IndexError.
        with patch.object(frame_catalog, 'app', return_value={'n': 'Demo', 'r': 'no', 't': False, 'why': []}):
            with self.assertRaisesRegex(frame_android.FrameError, "can't run"):
                frame_catalog.install('org.example.demo')

        # recent_reports() with negative or zero limit returns empty list (not all-but-last).
        with patch.object(frame_catalog, 'catalog'), \
                patch.object(frame_catalog.compat_db, 'load', return_value=[
                    {'package': 'org.example.a', 'date': '2026-01-01'},
                    {'package': 'org.example.b', 'date': '2026-02-01'},
                ]):
            self.assertEqual(frame_catalog.recent_reports(limit=-1), [])
            self.assertEqual(frame_catalog.recent_reports(limit=0), [])


class UploadVersionsTest(unittest.TestCase):
    def setUp(self):
        runtime = patch.object(frame_android, 'runtimes', return_value=[])
        runtime.start()
        self.addCleanup(runtime.stop)

    def test_endpoint_validation(self):
        import server
        for query in ('', 'package=', 'package=foo', 'package=a..b', 'package=a.1b',
                      'package=a.b/path', 'package=a.b&package=c.d', 'package=a.b&code=-1',
                      'package=a.b&code=x', 'package=a.b&code=', 'package=a.b&code=1&code=2'):
            handler = object.__new__(server.Handler)
            handler.path = '/api/apk-versions?' + query
            with patch.object(handler, 'local_request', return_value=True), \
                    patch.object(handler, 'send_json') as reply, \
                    patch.object(versions, 'alternatives') as lookup:
                handler.do_GET()
                self.assertEqual(reply.call_args[0][1], 400, query)
                lookup.assert_not_called()
        handler.path = '/api/apk-versions?package=org.example_app.demo&code=123'
        with patch.object(handler, 'local_request', return_value=True), \
                patch.object(handler, 'send_json') as reply, \
                patch.object(versions, 'alternatives', return_value={'total': 0}) as lookup:
            handler.do_GET()
            lookup.assert_called_once_with('org.example_app.demo', 123)
            reply.assert_called_once_with({'total': 0})

    def test_blocked_uploads_do_not_lookup_before_reply(self):
        import server
        info = {'package': 'org.example.app', 'label': 'Example', 'version': '5',
                'version_code': 5, 'min_sdk': 33, 'abis': [], 'icon_png': None}
        for mode in ('apkinfo', 'apk'):
            handler = object.__new__(server.Handler)
            handler.headers = {'X-Filename': 'app.apk', 'X-Mode': mode, 'Content-Length': '1'}
            handler.rfile = io.BytesIO(b'x')
            with patch.object(frame_android, 'apk_info', return_value=dict(info)), \
                    patch.object(versions, 'alternatives', side_effect=AssertionError('lookup during upload')) as lookup, \
                    patch.object(frame_android, 'install_hooks', []), \
                    patch.object(server, 'ensure_master') as ssh:
                if mode == 'apkinfo':
                    reply = handler.upload()
                    self.assertNotIn('alternatives', reply['apk'])
                    self.assertIn('API 33', reply['apk']['blocker'])
                else:
                    with self.assertRaises(server.Failure) as error:
                        handler.upload()
                    self.assertEqual(error.exception.status, 400)
                    self.assertEqual(error.exception.apk['package'], info['package'])
                lookup.assert_not_called()
                ssh.assert_not_called()


    def test_blocked_uploads_are_reported_like_failed_installs(self):
        import server
        info = {'package': 'org.example.app', 'label': 'Example', 'version': '5',
                'version_code': 5, 'min_sdk': 33, 'abis': [], 'icon_png': None}
        for apk_info, expected_info in ((dict(info), 'org.example.app'),
                                        (frame_android.FrameError('not an APK'), None)):
            handler = object.__new__(server.Handler)
            handler.headers = {'X-Filename': 'app.apk', 'X-Mode': 'apk', 'Content-Length': '1'}
            handler.rfile = io.BytesIO(b'x')
            calls = []
            patch_info = (patch.object(frame_android, 'apk_info', side_effect=apk_info)
                          if isinstance(apk_info, Exception) else
                          patch.object(frame_android, 'apk_info', return_value=apk_info))
            with patch_info, patch.object(frame_android, 'install_hooks', [lambda *a: calls.append(a)]), \
                    patch.object(server, 'ensure_master'):
                with self.assertRaises(server.Failure):
                    handler.upload()
            self.assertEqual(len(calls), 1)
            got_info, meta, error, _ = calls[0]
            self.assertEqual((got_info or {}).get('package'), expected_info)
            self.assertIsNone(meta)
            self.assertIsInstance(error, frame_android.FrameError)

if __name__ == '__main__':
    unittest.main()
