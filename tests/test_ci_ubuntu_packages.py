"""CI package installation must recover without bypassing archive trust."""
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/ci-ubuntu-packages.py'))
install = MODULE['install']
OPTIONAL_INDEX_OPTIONS = (
    'Acquire::Languages=none',
    'Acquire::IndexTargets::deb::Translations::DefaultEnabled=false',
    'Acquire::IndexTargets::deb::CNF::DefaultEnabled=false',
)


class UbuntuPackages(unittest.TestCase):
    def exercise(self, failures, architecture='arm64'):
        calls = []

        def run(command, **kwargs):
            source = Path(command[command.index('-o') + 1].split('=', 1)[1])
            calls.append((command, kwargs, source.read_text()))
            if len(calls) in failures:
                raise subprocess.CalledProcessError(failures[len(calls)], command)

        with patch.object(Path, 'is_file', return_value=True):
            install(['qemu-system-arm'], 'noble', architecture, run=run)
        return calls

    def test_healthy_primary_installs_without_another_mirror(self):
        calls = self.exercise({})
        self.assertEqual(len(calls), 2)
        self.assertIn('https://ports.ubuntu.com/ubuntu-ports', calls[0][2])
        self.assertEqual(calls[0][0][2], '90s')
        self.assertEqual(calls[1][0][2], '180s')

    def test_dns_timeout_uses_fresh_lists_on_independent_mirror(self):
        calls = self.exercise({1: 124})
        self.assertEqual(len(calls), 3)
        self.assertIn('https://mirrors.mit.edu/ubuntu-ports', calls[1][2])
        lists = lambda c: next(x for x in c[0] if x.startswith('Dir::State::lists='))
        self.assertNotEqual(lists(calls[0]), lists(calls[1]))
        self.assertEqual(calls[1][0][-1], 'update')
        self.assertEqual(calls[2][0][-4:], ['install', '-y', '--no-install-recommends', 'qemu-system-arm'])

    def test_archive_download_failure_refreshes_fallback_before_install(self):
        calls = self.exercise({2: 100})
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[2][0][-1], 'update')
        self.assertIn('https://mirrors.mit.edu/ubuntu-ports', calls[3][2])

    def test_signature_failures_remain_failures(self):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.exercise({1: 100, 2: 100})
        self.assertEqual(caught.exception.returncode, 100)

    def test_no_stale_lists_or_trust_bypass_on_either_architecture(self):
        for architecture in ('amd64', 'amd64v3', 'arm64'):
            with self.subTest(architecture=architecture):
                for command, kwargs, source in self.exercise({1: 100}, architecture):
                    self.assertTrue(kwargs['check'])
                    self.assertIn('Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg', source)
                    self.assertNotIn('Architectures:', source)
                    self.assertIn('ubuntu-ports' if architecture == 'arm64' else '/ubuntu\n', source)
                    self.assertIn('Suites: noble noble-updates noble-security', source)
                    self.assertIn('Components: main universe', source)
                    self.assertIn('APT::Update::Error-Mode=any', command)
                    self.assertIn('Dir::Etc::sourceparts=-', command)
                    self.assertIn('Acquire::Retries=1', command)
                    self.assertIn('Acquire::http::Timeout=15', command)
                    self.assertIn('Acquire::https::Timeout=15', command)
                    for option in OPTIONAL_INDEX_OPTIONS:
                        self.assertIn(option, command)
                    self.assertFalse(any('Packages::DefaultEnabled=false' in x for x in command))
                    self.assertFalse(any('trusted=' in x or 'AllowUnauthenticated' in x or
                                         'allow-unauthenticated' in x or 'Verify-Peer=false' in x
                                         for x in command))

    @unittest.skipUnless(
        shutil.which('apt-get') and Path(MODULE['KEYRING']).is_file(),
        'Ubuntu apt-get and archive keyring are required for APT index plan verification',
    )
    def test_apt_index_plan_skips_optional_translations_and_cnf(self):
        captured = {}

        def capture(command, **kwargs):
            if command[-1] == 'update':
                source = Path(command[command.index('-o') + 1].split('=', 1)[1])
                captured['command'] = list(command)
                captured['source'] = source.read_text()

        install(['zsh'], 'noble', 'amd64', run=capture)
        self.assertIn('command', captured)

        def plan_uris(extra_options, with_cnf):
            with tempfile.TemporaryDirectory(prefix='framey-ci-apt-plan-') as folder:
                root = Path(folder)
                lists = root / 'lists'
                (lists / 'partial').mkdir(parents=True)
                cache = root / 'cache'
                (cache / 'archives' / 'partial').mkdir(parents=True)
                parts = root / 'parts'
                parts.mkdir()
                if with_cnf:
                    (parts / '50command-not-found').write_text(
                        'Acquire::IndexTargets {\n'
                        '    deb::CNF {\n'
                        '        MetaKey "$(COMPONENT)/cnf/Commands-$(NATIVE_ARCHITECTURE)";\n'
                        '        ShortDescription "Commands-$(NATIVE_ARCHITECTURE)";\n'
                        '        Description "$(RELEASE)/$(COMPONENT) $(NATIVE_ARCHITECTURE) c-n-f Metadata";\n'
                        '    };\n'
                        '};\n'
                    )
                status = root / 'status'
                status.write_text('')
                source = root / 'ubuntu.sources'
                source.write_text(captured['source'])
                cfg = root / 'apt.conf'
                cfg.write_text(
                    'Dir::Etc::parts "' + str(parts) + '";\n'
                    'Dir::Etc::main "/dev/null";\n'
                    '#clear APT::Update::Pre-Invoke;\n'
                    '#clear APT::Update::Post-Invoke;\n'
                    '#clear APT::Update::Post-Invoke-Success;\n'
                    '#clear DPkg::Post-Invoke;\n'
                )
                env = {**os.environ, 'APT_CONFIG': str(cfg), 'LC_ALL': 'C'}
                command = [
                    'apt-get',
                    '-o', 'Dir::Etc::sourcelist=' + str(source),
                    '-o', 'Dir::Etc::sourceparts=-',
                    '-o', 'Dir::State::lists=' + str(lists),
                    '-o', 'Dir::State::status=' + str(status),
                    '-o', 'Dir::Cache=' + str(cache),
                    '-o', 'Dir::Cache::archives=' + str(cache / 'archives'),
                    *extra_options,
                    '--print-uris', 'update',
                ]
                result = subprocess.run(
                    command, capture_output=True, text=True, env=env, check=True, timeout=30
                )
                self.assertFalse(
                    any(line.startswith('E:') for line in result.stderr.splitlines()),
                    result.stderr,
                )
                return [line.split("'")[1] for line in result.stdout.splitlines() if line.startswith("'")]

        raw = captured['command']
        emitted_pairs = []
        idx = raw.index('apt-get') + 1
        while idx < len(raw) - 1:
            if raw[idx] == '-o':
                opt = raw[idx + 1]
                if not opt.startswith(('Dir::Etc::sourcelist=', 'Dir::Etc::sourceparts=',
                                       'Dir::State::lists=', 'Dir::Cache::archives=')):
                    emitted_pairs.extend(['-o', opt])
                idx += 2
            else:
                idx += 1

        baseline_pairs = []
        for idx in range(0, len(emitted_pairs), 2):
            if emitted_pairs[idx + 1] not in OPTIONAL_INDEX_OPTIONS:
                baseline_pairs.extend(emitted_pairs[idx:idx + 2])

        baseline = plan_uris(baseline_pairs, with_cnf=True)
        self.assertTrue(any('/i18n/Translation-' in uri for uri in baseline))
        self.assertTrue(any('/cnf/Commands-' in uri for uri in baseline))

        optimized = plan_uris(emitted_pairs, with_cnf=True)
        optimized_without_cnf = plan_uris(emitted_pairs, with_cnf=False)
        self.assertEqual(optimized, optimized_without_cnf)
        self.assertFalse(any('/i18n/Translation-' in uri for uri in optimized))
        self.assertFalse(any('/cnf/Commands-' in uri for uri in optimized))
        for suite in ('noble', 'noble-updates', 'noble-security'):
            self.assertIn('https://archive.ubuntu.com/ubuntu/dists/' + suite + '/InRelease', optimized)
            for component in ('main', 'universe'):
                self.assertTrue(any(
                    '/dists/' + suite + '/' + component + '/binary-' in uri and '/Packages' in uri
                    for uri in optimized
                ))

    def test_invalid_inputs_never_start_apt(self):
        for packages, codename, architecture in [(['--allow-unauthenticated'], 'noble', 'arm64'),
                                                (['zsh'], 'noble\nTrusted: yes', 'amd64'),
                                                (['zsh'], 'noble', 'unknown')]:
            with self.subTest(packages=packages, architecture=architecture), \
                    patch('subprocess.run') as run:
                with self.assertRaises(ValueError):
                    install(packages, codename, architecture, run=run)
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
