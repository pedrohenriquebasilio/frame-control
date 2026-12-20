"""Intake triage: adapters, dedupe, the already-fixed check, the privacy guard and the issue cap.

All data here is synthetic. Sources are built as temporary SQLite files with the real
schemas (the bug-intake schema is imported from automation/bug_intake.py), GitHub is a
fake with the same methods as triage_sources.GitHub, and the model is a scripted judge.
"""
import base64
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'automation'))
try:
    import bug_intake
    import cases
    import discord_bot_core as bot
    import intake_triage as tri
    import triage_sources as src
finally:
    sys.path.pop(0)

# Synthetic identities that must never reach GitHub.
NAMES = ('Quentin Marlowe', 'zephyrcat', 'bluefin_rider', 'Ottoline')
SECRET_LINE = 'my Frame named Ottoline in the garage keeps dropping the link whenever the kettle boils'


def intake_db(path, reports):
    db = sqlite3.connect(path)
    db.executescript(bug_intake.SCHEMA)
    for i, (name, props, status, prs) in enumerate(reports):
        eid = str(uuid.UUID(int=i + 1))
        evidence = props.get('$exception_message') or props.get('message')
        fp = hashlib.sha256(json.dumps([name, props.get('$exception_type'), evidence]).encode()).hexdigest()
        payload = {'repository': cases.REPO, 'project_id': 343535,
                   'event': {'uuid': eid, 'event': name, 'properties': {'$lib': 'frame-control', **props}}}
        db.execute('INSERT INTO reports(id,fingerprint,created,payload,state) VALUES(?,?,?,?,?)',
                   (eid, fp, 1000 + i, json.dumps(payload), 'done'))
        db.execute('INSERT INTO history_events VALUES(?,?,?,?,?)', (eid, fp, name, '2026-11-01T00:00:00Z', 'webhook'))
        if status:
            db.execute('INSERT INTO history_activity VALUES(?,?,?,?,?,?)', (f'a{i}', fp, 1, 'status', status, ''))
        for j, pr in enumerate(prs):
            db.execute('INSERT INTO history_activity VALUES(?,?,?,?,?,?)', (f'p{i}{j}', fp, 2, 'pr', pr, ''))
    db.commit()
    db.close()


def exception(etype, message, version, osname='Windows', status=None, prs=(), **extra):
    return ('$exception', {'$exception_type': etype, '$exception_message': message, 'app_version': version,
                           'os': osname, '$exception_list': [{'type': etype, 'value': message}], **extra},
            status, list(prs))


def discord_db(path, items, names=NAMES):
    db = sqlite3.connect(path)
    db.executescript("""
      CREATE TABLE names(name TEXT PRIMARY KEY);
      CREATE TABLE items(id TEXT PRIMARY KEY, channel TEXT, message_ids TEXT, sender TEXT, first_sort INTEGER,
        last_sort INTEGER, ts TEXT, text TEXT, has_media INTEGER, prompt_version TEXT, kind TEXT, summary TEXT,
        need TEXT, answered INTEGER, cluster_key TEXT, cluster_title TEXT, existing_feature TEXT, coverage TEXT,
        judged_at TEXT, attempts INTEGER DEFAULT 0, draft TEXT, draft_sources TEXT, draft_confidence TEXT,
        drafted_at TEXT, draft_attempts INTEGER DEFAULT 0);""")
    db.executemany('INSERT INTO names VALUES(?)', [(n,) for n in names])
    for n, (kind, summary, text, cluster) in enumerate(items):
        db.execute('INSERT INTO items(id,channel,message_ids,sender,first_sort,last_sort,ts,text,has_media,kind,'
                   'summary,need,answered,cluster_key,cluster_title,existing_feature,coverage) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (f'd{n}', 'help', '[]', 'h', n, n, '2026-12-01', text, 0, kind, summary, summary, 0, cluster,
                    cluster.replace('_', ' '), 'none', 'new'))
    db.commit()
    db.close()


class FakeGitHub:
    def __init__(self, issues=(), prs=(), releases=('v0.4.0', 'v0.5.0'), labels=('bug', 'enhancement', 'needs-info')):
        self._issues, self._prs, self._releases = list(issues), list(prs), list(releases)
        self._labels = set(labels)
        self.writes = []      # every GitHub write: ('label'|'create'|'create_label', ...)
        self.next = 900

    def issues(self, state='open'):
        return [dict(i) for i in self._issues if i.get('state', 'open').lower() == state]

    def prs(self, state='open'):
        return [dict(p) for p in self._prs]

    def releases(self):
        return list(self._releases)

    def labels(self):
        return set(self._labels)

    def create_label(self, name, color, description):
        self._labels.add(name)
        self.writes.append(('create_label', name, description))

    def add_labels(self, number, labels, remove=()):
        self.writes.append(('label', number, tuple(labels)) + ((('-',) + tuple(remove)),) if remove else
                           ('label', number, tuple(labels)))

    def find_case_issue(self, cid):
        return None

    def create_issue(self, title, body, labels):
        self.next += 1
        self.writes.append(('create', self.next, title, body, tuple(labels)))
        return self.next

    def texts(self):
        out = []
        for w in self.writes:
            out += [str(x) for x in w[1:]]
        return out


class FakeIndex:
    latest = 'v0.5.0'
    main_sha = 'f' * 40

    def __init__(self, merges=None):
        self.merges = merges or {'v0.5.0': [{'ref': '#40', 'title': 'fix(transfer): retry stalled upload'}],
                                 'main': [{'ref': '#45', 'title': 'fix(input): restore remote keyboard on Windows'}]}
        self.published = ['v0.4.0', 'v0.5.0']

    candidates = tri.ReleaseIndex.candidates
    where = tri.ReleaseIndex.where

    def released_features(self, text):
        return []


def own_issue(n, labels):
    return {'number': n, 'title': 'Transfers drop', 'body': 'Summary', 'labels': list(labels), 'author': 'saphid',
            'is_bot': False, 'url': f'u{n}', 'state': 'OPEN'}


class ScriptedJudge:
    """Answers by the first keyword in the case title; records every payload it saw."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, instructions, payload, schema, name):
        self.calls.append(payload)
        title = payload['case']['title'].lower()
        for key, answer in self.answers.items():
            if key in title:
                if isinstance(answer, Exception):
                    raise answer
                base = {'kind': 'bug', 'in_scope': True, 'already_fixed': 'not-fixed', 'fixed_by': [],
                        'duplicate_of': '', 'evidence': 'sufficient', 'severity': 'medium', 'area': 'ui',
                        'title': 'Title', 'summary': 'Summary.', 'repro': [], 'draft': ''}
                return {**base, **(answer(payload) if callable(answer) else answer)}
        raise AssertionError(f'unexpected case {title}')


def no_x(*a, **k):
    return subprocess.CompletedProcess(a, 0, '[]', '')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg = {**tri.DEFAULTS, 'state_dir': str(self.dir / 'state'), 'intake_db': str(self.dir / 'intake.db'),
                    'discord_db': str(self.dir / 'discord.db'), 'discord_bot_db': str(self.dir / 'bot/bot.sqlite3'),
                    'posthog_key_file': str(self.dir / 'none.key'),
                    'posthog_op': None,
                    'pm_thread': 'pm'}
        self.store = cases.Store(self.dir / 'state/cases.sqlite')
        self.addCleanup(lambda: self.store.close())   # before the directory goes (Windows)
        self.sent = []
        os.environ.pop('POSTHOG_PERSONAL_API_KEY', None)

    def run_triage(self, gh, judge, index=None, dry_run=False, x=no_x):
        return tri.run_once(self.cfg, self.store, gh, judge, lambda: index or FakeIndex(), self.sent.append,
                            dry_run=dry_run, log=lambda *a: None, run=x)

    def by_title(self, fragment):
        return next(c for c in self.store.cases() if fragment.lower() in c['title'].lower())


# --------------------------------------------------------------- adapters
class Adapters(Base):
    def test_intake_is_read_only_and_groups_by_fingerprint(self):
        intake_db(self.cfg['intake_db'], [
            exception('Failure', 'upload stalled at 40%', '0.4.0'),
            exception('Failure', 'upload stalled at 40%', '0.4.2', osname='macOS'),
            exception('Failure', 'smoke', '0.4.2', deployment_smoke=True),
            ('problem_report', {'kind': 'bug', 'title': 'Mirror freezes', 'message': SECRET_LINE,
                                'app_version': '0.4.1', 'os': 'Linux', 'report_id': 'AB12CD34',
                                'contact': 'someone@example.com', 'contact_followup': True}, 'released',
             ['https://github.com/saphid/frame-control/pull/40']),
        ])
        before = hashlib.sha256(Path(self.cfg['intake_db']).read_bytes()).hexdigest()
        obs, ids = src.collect_intake(self.cfg['intake_db'])
        self.assertEqual(hashlib.sha256(Path(self.cfg['intake_db']).read_bytes()).hexdigest(), before)
        self.assertEqual(len(obs), 2, 'smoke dropped, two reports of one fingerprint grouped')
        exc = next(o for o in obs if o['source'] == 'posthog')
        self.assertEqual((exc['reporters'], exc['app_version'], exc['extra']['versions']), (2, '0.4.2', ['0.4.0', '0.4.2']))
        self.assertEqual(exc['privacy'], 'private')
        rep = next(o for o in obs if o['source'] == 'app-feedback')
        self.assertEqual(rep['dedupe_key'], 'report:AB12CD34')
        self.assertEqual(rep['extra']['intake_status'], 'released')
        self.assertIn('follow-up', rep['extra']['reply'])
        self.assertNotIn('example.com', json.dumps(rep['extra']), 'the address stays in the intake ledger')

    def test_app_feedback_without_key_is_reported_not_guessed(self):
        with self.assertRaises(src.SourceError):
            src.collect_app_feedback(src.posthog_query_with_key(self.dir / 'missing.key'))
        rows = {'results': [['u1', 'R1', 'idea', 'Dark mode', 'please add dark mode', '0.5.0', 'macOS', 'false', ''],
                            ['bad']]}
        obs, _ = src.collect_app_feedback(lambda sql: rows)
        self.assertEqual([(o['kind'], o['dedupe_key']) for o in obs], [('idea', 'report:R1')])

    def test_posthog_key_is_read_from_the_1password_document_in_memory(self):
        payload = json.dumps({'service': 's', 'account': 'a',
                              'value_base64': base64.b64encode(b'phx_synthetic_key').decode()}).encode()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as t:
            info = tarfile.TarInfo('keychain/frame-control-posthog.json')
            info.size = len(payload)
            t.addfile(info, io.BytesIO(payload))
        seen = {}

        def fake_ssh(cmd, **kw):
            seen['cmd'] = cmd
            return subprocess.CompletedProcess(cmd, 0, buf.getvalue(), b'')
        source = {'host': 'lxso1', 'vault': 'Agents', 'document': 'doc123',
                  'member': 'keychain/frame-control-posthog.json'}
        self.assertEqual(src.posthog_key_from_op(source, run=fake_ssh), 'phx_synthetic_key')
        self.assertNotIn('phx_synthetic_key', ' '.join(seen['cmd']))
        self.assertIn('op-agent document get doc123 --vault Agents', seen['cmd'][-1])
        broken = src.posthog_key_from_op
        with self.assertRaises(src.SourceError) as e:
            broken(source, run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, b'not a tar', b''))
        self.assertNotIn('phx', str(e.exception))

    def test_discord_maps_kinds_and_returns_names_for_the_guard(self):
        discord_db(self.cfg['discord_db'], [('bug', 'Upload stalls', 'Frame Control 0.4.0 on windows; upload stalls', ''),
                                            ('feature', 'Battery alerts', 'battery alert pls', 'battery_alerts'),
                                            ('other', 'hello', 'hi all', ''),
                                            ('feature', 'Battery alerts again', 'still want it', 'battery_alerts')])
        obs, names = src.collect_discord(self.cfg['discord_db'])
        self.assertEqual([o['kind'] for o in obs], ['bug', 'noise', 'idea'])
        self.assertEqual((obs[0]['app_version'], obs[0]['platform']), ('0.4.0', 'Windows'))
        self.assertEqual((obs[2]['dedupe_key'], obs[2]['reporters']), ('idea:battery_alerts', 1),
                         'two messages from one member are one reporter')
        self.assertEqual(set(names), set(NAMES))

    def test_discord_bot_reports_are_pseudonymous_cases_and_names_reach_the_guard(self):
        store = bot.Store(self.dir / 'bot')
        store.add_report('bug', 'Mirror freezes on Windows', 'Frame Control 0.5.0 on Windows: mirror freezes',
                         1234567890123456789, 1234567890123456789, names={'zephyrcat'})
        store.add_report('idea', 'Battery alerts', 'alert me when the battery is low', 42, 42)
        store.db.close()
        before = hashlib.sha256(Path(self.cfg['discord_bot_db']).read_bytes()).hexdigest()
        obs, names = src.collect_discord_bot(self.cfg['discord_bot_db'])
        self.assertEqual(hashlib.sha256(Path(self.cfg['discord_bot_db']).read_bytes()).hexdigest(), before)
        self.assertEqual([(o['source'], o['kind'], o['privacy']) for o in obs],
                         [('discord-bot', 'bug', 'private'), ('discord-bot', 'idea', 'private')])
        self.assertEqual((obs[0]['app_version'], obs[0]['platform']), ('0.5.0', 'Windows'))
        self.assertNotIn('1234567890123456789', json.dumps(obs), 'the Discord account id never leaves the bot')
        self.assertEqual(names, ['zephyrcat'])

    def test_discord_bot_reports_create_guarded_issues_without_authorizing_work(self):
        store = bot.Store(self.dir / 'bot')
        store.add_report('bug', 'Mirror freezes', 'Frame Control 0.5.0 on Windows: the mirror freezes after a minute',
                         7, 7, names={'zephyrcat'})
        store.add_report('idea', 'Battery alerts', 'alert me when the battery is low', 8, 8)
        store.db.close()
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'mirror': {'title': 'Mirror freezes after a minute on Windows'},
                                          'battery': {'kind': 'idea', 'title': 'Low battery reminder'}}))
        created = [w for w in gh.writes if w[0] == 'create']
        self.assertCountEqual([set(w[4]) for w in created], [{'bug', 'route:ui'}, {'enhancement', 'route:ui'}])
        self.assertEqual(self.by_title('Battery')['status'], 'published')
        gh2 = FakeGitHub()
        store = bot.Store(self.dir / 'bot')
        store.add_report('bug', 'Recorder stops', 'Frame Control 0.5.0 on Windows: recorder stops', 9, 9,
                         names={'bluefin_rider'})
        store.db.close()
        self.run_triage(gh2, ScriptedJudge({'recorder': {'summary': 'bluefin_rider says the recorder stops.'},
                                            'mirror': {}}))
        self.assertEqual([w for w in gh2.writes if w[0] == 'create'], [])
        self.assertIn('known name or handle', self.by_title('Recorder')['note'])

    def test_discord_cannot_create_an_issue_that_reenters_as_website_feedback(self):
        store = bot.Store(self.dir / 'bot')
        store.add_report('bug', 'Mirror freezes', 'Frame Control 0.5.0 on Windows', 7, 7)
        store.db.close()
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'mirror': {'summary': src.FEEDBACK_MARK + ' Mirror freezes.'}}))
        self.assertEqual(gh.writes, [])
        self.assertEqual(self.by_title('Mirror')['status'], 'held')

    def test_discord_write_error_does_not_forward_github_output_to_the_pm(self):
        class Failing(FakeGitHub):
            def create_issue(self, title, body, labels):
                raise src.SourceError('rejected input: ' + title)
        discord_db(self.cfg['discord_db'], [('feature', 'Alerts', 'warn', 'battery_alerts')])
        self.run_triage(Failing(), ScriptedJudge({'battery': {'kind': 'idea', 'title': 'Private suggestion'}}))
        self.assertIn('GitHub write failed', self.sent[-1])
        self.assertNotIn('Private suggestion', self.sent[-1])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual([w[0] for w in gh.writes if w[0] == 'create'], ['create'])
        self.assertNotIn('agent:fix', str(gh.writes))

    def test_x_reads_a_fixed_query_and_counts_distinct_posters(self):
        seen = {}

        def fake_ssh(cmd, input, **kw):
            seen['cmd'], seen['input'] = cmd, input
            rows = [['battery', 'Battery alerts', 'want', 'know idle drain', 'partly', 'none', 'a1', 'zephyrcat', 'Z', '1'],
                    ['battery', 'Battery alerts', 'complaint', 'drains overnight', 'partly', 'none', 'a2', 'bluefin_rider', '', '2'],
                    ['battery', 'Battery alerts', 'want', 'know idle drain', 'partly', 'none', 'a1', 'zephyrcat', 'Z', '3']]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), '')
        obs, ids = src.collect_x(run=fake_ssh)
        self.assertEqual(seen['cmd'][-2:], ['python3', '-'])
        self.assertIn('mode=ro', seen['input'])
        self.assertEqual((len(obs), obs[0]['reporters'], obs[0]['kind']), (1, 2, 'idea'))
        self.assertIn('zephyrcat', ids)

    def test_issue_adapter_keeps_outsiders_and_form_issues_only(self):
        issues = [
            {'number': 1, 'title': 'Roadmap', 'body': 'plans', 'labels': [], 'author': 'saphid', 'is_bot': False,
             'url': 'u1', 'state': 'OPEN'},
            {'number': 2, 'title': 'Cannot connect', 'body': 'Frame Control 0.4.0 on Windows 11', 'labels': ['untriaged'],
             'author': 'bluefin_rider', 'is_bot': False, 'url': 'u2', 'state': 'OPEN'},
            {'number': 3, 'title': 'Bug report: mirror', 'labels': ['feedback', 'bug'], 'author': 'saphid',
             'is_bot': False, 'url': 'u3', 'state': 'OPEN',
             'body': '> Sent from the website feedback form. Username supplied by the sender (not verified): '
                     '`zephyrcat`.\n\n| | |\n|---|---|\n| Frame Control version | 0.4.1 |\n| Device and operating '
                     'system | macOS 15 |\n\nIt froze'},
            {'number': 4, 'title': 'bot', 'body': '', 'labels': [], 'author': 'dependabot', 'is_bot': True,
             'url': 'u4', 'state': 'OPEN'},
        ]
        obs, ids = src.collect_issues(issues)
        self.assertEqual([(o['source'], o['source_id']) for o in obs], [('github-issue', '2'), ('feedback-form', '3')])
        self.assertTrue(obs[0]['extra']['untriaged'])
        self.assertEqual((obs[1]['app_version'], obs[1]['platform']), ('0.4.1', 'macOS'))
        self.assertEqual(set(ids), {'bluefin_rider', 'zephyrcat'})

    def test_pr_adapter_summarises_outside_prs_by_code(self):
        prs = [{'number': 7, 'title': 'fix: crash on start', 'author': 'bluefin_rider', 'url': 'p7', 'isDraft': False,
                'isCrossRepository': True, 'labels': ['untriaged'], 'files': ['ui/server.py', 'app/updater.js'],
                'additions': 5, 'deletions': 1, 'mergeable': 'MERGEABLE', 'headRefOid': 'abc',
                'statusCheckRollup': [{'conclusion': 'SUCCESS'}, {'conclusion': 'FAILURE'}]},
               {'number': 8, 'title': 'feat: mine', 'author': 'saphid', 'url': 'p8', 'isCrossRepository': False,
                'labels': [], 'files': ['ui/x.py']}]
        obs, ids = src.collect_prs(prs)
        self.assertEqual(len(obs), 1)
        x = obs[0]['extra']
        self.assertEqual((obs[0]['kind'], x['checks'], x['routes'], x['risky']), ('bug', 'failing', ['ui', 'updater'], True))

    def test_real_github_client_has_no_way_to_talk_to_people(self):
        for name in dir(src.GitHub):
            self.assertFalse(any(w in name.lower() for w in ('comment', 'close', 'assign', 'merge', 'review', 'reply')),
                             name)
        calls = []

        def fake_gh(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, 'https://github.com/saphid/frame-control/issues/77\n', '')
        gh = src.GitHub(run=fake_gh)
        self.assertEqual(gh.create_issue('t', 'b', ['bug', 'agent:fix']), 77)
        gh.add_labels(5, ['agent:fix', 'route:ui'])
        flat = [' '.join(c) for c in calls]
        self.assertTrue(all('--assignee' not in c and 'comment' not in c for c in flat))
        self.assertIn('issue edit 5 --repo saphid/frame-control --add-label agent:fix,route:ui', flat[1])


# ------------------------------------------------------------------ dedupe
class Dedupe(Base):
    def obs(self, sid, key, kind='bug', title='Upload stalls', **kw):
        return {'source': 'discord', 'source_id': sid, 'privacy': 'private', 'kind': kind, 'title': title,
                'text': 't', 'dedupe_key': key, **kw}

    def test_same_item_twice_is_one_case(self):
        self.assertEqual(self.store.upsert(self.obs('a', 'discord:a'))[1], 'new')
        self.assertEqual(self.store.upsert(self.obs('a', 'discord:a'))[1], 'same')
        self.assertEqual(len(self.store.cases()), 1)

    def test_same_dedupe_key_merges_and_counts_reporters(self):
        first, _ = self.store.upsert(self.obs('a', 'idea:battery', kind='idea'))
        self.store.update(first, triaged_hash='x', status='pm-review')
        second, _ = self.store.upsert(self.obs('b', 'idea:battery', kind='idea'))
        x = {**self.obs('battery', 'idea:battery', kind='idea'), 'source': 'x', 'reporters': 2}
        third, _ = self.store.upsert(x)
        self.assertEqual([self.store.get(c)['parent'] for c in (second, third)], [first, first])
        parent = self.store.get(first)
        self.assertEqual(self.store.total_reporters(first), 4)
        self.assertEqual(parent['triaged_hash'], '', 'more reporters send an idea back to triage')
        x['reporters'] = 5   # the X cluster grows: the total follows, nothing is counted twice
        self.store.upsert({**x, 'extra': {'hash_parts': [5]}})
        self.assertEqual(self.store.total_reporters(first), 7)

    def test_model_duplicate_must_be_a_candidate(self):
        gh = FakeGitHub(issues=[{'number': 2, 'title': 'Upload stalls on Windows', 'body': 'Frame Control 0.5.0',
                                 'labels': ['bug'], 'author': 'bluefin_rider', 'is_bot': False, 'url': 'u2',
                                 'state': 'OPEN'}])
        discord_db(self.cfg['discord_db'], [('bug', 'Upload stalls again', 'upload stalls 0.5.0 windows', '')])
        judge = ScriptedJudge({'stalls again': {'duplicate_of': '#2'},
                               'upload stalls on windows': {'area': 'ui'}})
        self.run_triage(gh, judge)
        child, parent = self.by_title('stalls again'), self.by_title('Upload stalls on Windows')
        self.assertEqual((child['status'], child['parent']), ('duplicate', parent['id']))
        self.assertEqual(self.store.total_reporters(parent['id']), 2)
        bad = {'kind': 'bug', 'in_scope': True, 'already_fixed': 'not-fixed', 'fixed_by': [], 'duplicate_of': '#999',
               'evidence': 'sufficient', 'severity': 'low', 'area': 'ui', 'title': '', 'summary': '', 'repro': [],
               'draft': ''}
        with self.assertRaises(tri.ModelError):
            tri.validate_judgement(bad, [], ['#2'])
        with self.assertRaises(tri.ModelError):
            tri.validate_judgement({**bad, 'duplicate_of': '', 'fixed_by': ['#1234']}, ['#40'], [])


# ------------------------------------------------------------ already fixed
class AlreadyFixed(Base):
    def git(self, repo, *args):
        subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True,
                       env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
                            'GIT_COMMITTER_EMAIL': 't@t'})

    def merge(self, repo, n, title):
        self.git(repo, 'checkout', '-q', '-b', f'b{n}')
        self.git(repo, 'commit', '-q', '--allow-empty', '-m', title)
        self.git(repo, 'checkout', '-q', 'main')
        self.git(repo, 'merge', '-q', '--no-ff', f'b{n}', '-m', f'Merge pull request #{n} from x/b{n}\n\n{title}')

    def test_release_index_uses_published_tags_and_main(self):
        repo = self.dir / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        self.git(repo, 'commit', '-q', '--allow-empty', '-m', 'start')
        self.git(repo, 'tag', 'v0.4.0')
        self.merge(repo, 10, 'fix(transfer): retry stalled upload')
        self.git(repo, 'tag', 'v0.4.1')   # a draft: never published
        notes = repo / 'docs/releases/v0.5.0.md'
        notes.parent.mkdir(parents=True)
        notes.write_text('Stream to OBS with the preview turned off.')
        self.git(repo, 'add', 'docs/releases/v0.5.0.md')
        self.git(repo, 'commit', '-q', '--allow-empty', '-m', 'fix(mirror): freeze on resume (#11)')
        self.git(repo, 'tag', 'v0.5.0')
        self.merge(repo, 12, 'fix(input): restore remote keyboard on Windows')
        self.git(repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        idx = tri.ReleaseIndex(repo, ['v0.4.0', 'v0.5.0'])
        self.assertEqual(idx.latest, 'v0.5.0')
        self.assertEqual(idx.where('#10'), 'v0.5.0', 'a draft tag does not count as released')
        self.assertEqual(idx.where('#11'), 'v0.5.0', 'squash merges are found too')
        self.assertEqual(idx.where('#12'), 'main')
        self.assertEqual(idx.released_features('OBS without preview'), [
            {'ref': 'v0.5.0', 'in': 'v0.5.0', 'release_notes': 'Stream to OBS with the preview turned off.'}])
        self.assertEqual(idx.released_features('travel mode'), [])
        refs = [c['ref'] for c in idx.candidates('0.4.0', 'upload stalled during transfer')]
        self.assertEqual(refs, ['#10'])
        self.assertEqual([c['ref'] for c in idx.candidates('0.5.0', 'stalled upload keyboard')], ['#12'],
                         'fixes the reporter already has are not candidates')

    def test_fixed_in_release_and_on_main_are_decided_by_code(self):
        intake_db(self.cfg['intake_db'], [
            exception('Failure', 'upload stalled', '0.4.0'),
            exception('InputError', 'remote keyboard lost on windows', '0.5.0'),
            exception('MetaError', 'login loops', '0.4.0'),
        ])
        judge = ScriptedJudge({
            'upload stalled': lambda p: {'already_fixed': 'fixed-on-main', 'fixed_by': ['#40']},
            'keyboard': lambda p: {'already_fixed': 'fixed-in-release', 'fixed_by': ['#45']},
            'login loops': {'already_fixed': 'unclear'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        self.assertEqual(self.by_title('upload stalled')['status'], 'fixed-in-release', '#40 shipped in v0.5.0')
        self.assertEqual(self.by_title('keyboard')['status'], 'fixed-on-main', '#45 is only on main')
        login = self.by_title('login loops')
        self.assertEqual(login['status'], 'needs-info', 'only seen before the latest release and no clear fix')
        self.assertIn('v0.5.0', login['note'])
        upload_call = next(c for c in judge.calls if 'upload' in c['case']['title'].lower())
        self.assertEqual([f['ref'] for f in upload_call['candidate_fixes']], ['#40'])
        self.assertEqual(gh.writes, [], 'nothing actionable, nothing written')

    def test_intake_worker_verdict_needs_no_model(self):
        intake_db(self.cfg['intake_db'], [
            ('problem_report', {'kind': 'bug', 'title': 'Mirror freezes', 'message': 'freezes', 'app_version': '0.4.0',
                                'os': 'Linux', 'report_id': 'R1'}, 'fixed',
             ['https://github.com/saphid/frame-control/pull/40'])])
        judge = ScriptedJudge({})
        self.run_triage(FakeGitHub(), judge)
        self.assertEqual(judge.calls, [])
        case = self.by_title('Mirror freezes')
        self.assertEqual((case['status'], case['fixed_by']), ('fixed-in-release', ['#40']))


# --------------------------------------------------------------- output
class Output(Base):
    def outsider(self, number, title, labels=(), body='Frame Control 0.5.0 on Windows'):
        return {'number': number, 'title': title, 'body': body, 'labels': list(labels), 'author': 'bluefin_rider',
                'is_bot': False, 'url': f'https://github.com/saphid/frame-control/issues/{number}', 'state': 'OPEN'}

    def test_public_issue_gets_fix_lane_labels_only(self):
        gh = FakeGitHub(issues=[self.outsider(2, 'Keyboard input lost', ['untriaged']),
                                self.outsider(3, 'Uninstall option', ['enhancement']),
                                self.outsider(4, 'Mirror black screen', ['bug', 'waiting-on-alex']),
                                self.outsider(5, 'Crash somewhere', [], body='it crashed')])
        judge = ScriptedJudge({'keyboard': {'area': 'ui'}, 'uninstall': {'kind': 'idea', 'area': 'headset'},
                               'mirror': {}, 'crash': {'evidence': 'missing-steps', 'draft': 'Which version?'}})
        self.run_triage(gh, judge)
        labels = {w[1]: set(w[2]) for w in gh.writes if w[0] == 'label'}
        self.assertEqual(labels[2], {'bug', 'agent:fix', 'route:ui'})
        self.assertEqual(labels[3], {'route:headset'}, 'ideas never get agent:fix')
        self.assertNotIn(4, labels, 'a maintainer hold label wins')
        self.assertEqual(labels[5], {'needs-info'})
        self.assertFalse([w for w in gh.writes if w[0] == 'create'])
        self.assertEqual(self.by_title('Keyboard')['status'], 'published')
        msg = self.sent[-1]
        self.assertIn('Which version?', msg)
        self.assertIn('not sent', msg)
        # Same content next run: nothing is written twice.
        before = list(gh.writes)
        self.run_triage(gh, judge)
        self.assertEqual(gh.writes, before)

    def test_private_bug_becomes_clean_public_issue(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', SECRET_LINE, '0.5.0')])
        judge = ScriptedJudge({'transfererror': {
            'title': 'Transfers drop when the connection briefly stalls', 'area': 'ui', 'severity': 'high',
            'summary': 'File transfers to the headset fail after a short network stall instead of resuming.',
            'repro': ['Start a large transfer', 'Interrupt Wi-Fi for 5 seconds', 'Transfer fails']}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        created = [w for w in gh.writes if w[0] == 'create']
        self.assertEqual(len(created), 1)
        _, number, title, body, labels = created[0]
        self.assertEqual(set(labels), {'bug', 'agent:fix', 'route:ui'})
        self.assertIn('v0.5.0', body)
        self.assertIn('`c-', body)
        self.assertIn(('create_label', 'agent:fix', cases.TRIAGE_LABELS['agent:fix'][1]), gh.writes)
        self.assertEqual(self.by_title('TransferError')['issue'], number)
        self.assert_clean(gh)

    def test_privacy_guard_holds_leaky_output(self):
        discord_db(self.cfg['discord_db'], [
            ('bug', 'Leaky one', SECRET_LINE + ' Frame Control 0.5.0 windows', ''),
            ('bug', 'Handle one', 'wifi drops on Frame Control 0.5.0 windows', ''),
            ('bug', 'Email one', 'wifi drops on Frame Control 0.5.0 windows again', '')])
        judge = ScriptedJudge({
            'leaky': {'summary': 'User says: ' + SECRET_LINE},
            'handle': {'summary': 'Reported by zephyrcat after an update.'},
            'email': {'summary': 'Contact them at person@example.org for logs.'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        self.assertEqual([w for w in gh.writes if w[0] == 'create'], [])
        for title, reason in (('Leaky', 'verbatim private text'), ('Handle', 'known name or handle'),
                              ('Email', 'email address')):
            case = self.by_title(title)
            self.assertEqual(case['status'], 'held')
            self.assertIn(reason, case['note'])

    def test_more_than_cap_new_issues_opens_none_until_approved(self):
        intake_db(self.cfg['intake_db'], [exception(f'Err{i}', f'distinct failure number {i}', '0.5.0')
                                          for i in range(6)])
        judge = ScriptedJudge({'err': lambda p: {'title': 'Distinct failure ' + p['case']['title'][3],
                                                 'summary': 'A distinct failure.'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        self.assertEqual([w for w in gh.writes if w[0] == 'create'], [])
        held = self.store.cases("status='held'")
        self.assertEqual(len(held), 6)
        self.assertIn('Held 6 new public issues (cap 5)', self.sent[-1])
        tri.main(['--config', str(self.write_cfg()), 'approve', held[0]['id']])
        self.run_triage(gh, judge)
        created = [w for w in gh.writes if w[0] == 'create']
        self.assertEqual(len(created), 1, 'only the approved one opens; the rest stay held')
        self.assert_clean(gh)

    def test_security_questions_noise_and_outside_prs_stay_private(self):
        discord_db(self.cfg['discord_db'], [('bug', 'Token leak', 'the app leaks token in logs 0.5.0', ''),
                                            ('support', 'How to sideload', 'how do i sideload', ''),
                                            ('other', 'gm', 'gm', '')])
        gh = FakeGitHub(prs=[{'number': 7, 'title': 'feat: frametop capture', 'author': 'bluefin_rider',
                              'url': 'https://github.com/saphid/frame-control/pull/7', 'isDraft': False,
                              'isCrossRepository': True, 'labels': [], 'files': ['ui/capture.py'],
                              'additions': 900, 'deletions': 3, 'mergeable': 'MERGEABLE', 'headRefOid': 'a',
                              'statusCheckRollup': []}])
        judge = ScriptedJudge({'sideload': {'kind': 'question', 'draft': 'See docs/sideloading.md'}})
        self.run_triage(gh, judge)
        self.assertEqual(gh.writes, [])
        self.assertEqual(self.by_title('Token leak')['kind'], 'security')
        self.assertEqual(self.by_title('Token leak')['status'], 'pm-review')
        self.assertEqual(self.by_title('gm')['status'], 'closed')
        self.assertEqual(self.by_title('frametop')['status'], 'pm-review')
        self.assertEqual(self.by_title('sideload')['draft'], '', 'the Discord monitor drafts Discord replies')
        self.assertIn('outside PRs, idea [pm-review]: idea PR, 1 files +900/-3', self.sent[-1])
        self.assertEqual(len(judge.calls), 1, 'only the question needed the model')

    def test_first_discord_request_opens_one_enhancement_and_later_x_request_joins_it(self):
        discord_db(self.cfg['discord_db'], [('feature', 'Battery alerts', 'alert me', 'battery_alerts')])
        rows = [['battery_alerts', 'Battery alerts', 'want', 'know idle drain', 'new', 'none', 'a1', 'zephyrcat', '', '1']]

        def x(cmd, input, **kw):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), '')
        judge = ScriptedJudge({'battery': {'kind': 'idea', 'area': 'ui', 'title': 'Idle battery drain alerts',
                                           'summary': 'Warn when the headset drains while idle.'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge, x=no_x)
        self.assertEqual(self.by_title('Battery')['status'], 'published')
        self.assertEqual(len(judge.calls), 1)
        self.run_triage(gh, judge, x=x)
        created = [w for w in gh.writes if w[0] == 'create']
        self.assertEqual(len(created), 1)
        self.assertEqual(set(created[0][4]), {'enhancement', 'route:ui'})
        self.assertTrue(created[0][2].startswith('Idea: '))
        self.assert_clean(gh)

    def test_discord_followups_link_existing_issues_and_request_review_once_without_sending_text(self):
        discord_db(self.cfg['discord_db'], [('feature', 'Alerts', 'include a warning', 'battery_alerts'),
                                            ('feature', 'Rotation', 'also rotate external views', 'screen_rotation')])
        gh = FakeGitHub(issues=[dict(own_issue(8, []), title='Battery alerts'),
                                dict(own_issue(9, []), title='Screen rotation', state='CLOSED')])
        judge = ScriptedJudge({'battery': {'kind': 'idea', 'duplicate_of': '#8', 'summary': SECRET_LINE},
                               'rotation': {'kind': 'idea', 'duplicate_of': '#9'}})
        self.run_triage(gh, judge)
        for key, number in [('battery', 8), ('rotation', 9)]:
            case = self.by_title(key)
            self.assertEqual((case['status'], case['issue']), ('duplicate', number))
            self.assertIn(f'#{number}', self.sent[-1])
        self.assertNotIn(SECRET_LINE, self.sent[-1])
        self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(gh.writes, [])
        # A second post can extend a previously matched cluster. Keep the same ticket.
        with sqlite3.connect(self.cfg['discord_db']) as db:
            db.execute("UPDATE items SET text='warn at 20 percent' WHERE cluster_key='battery_alerts'")
        db.close()
        self.run_triage(gh, judge)
        self.assertEqual(len(self.sent), 2)
        self.assertIn('#8', self.sent[-1])
        self.assertNotIn('#9', self.sent[-1])
        self.assertEqual(gh.writes, [])

    def test_discord_report_text_is_not_forwarded_to_the_pm(self):
        discord_db(self.cfg['discord_db'], [('support', 'Question', SECRET_LINE, ''),
                                            ('feature', 'Request', 'warn', 'battery_alerts')])
        judge = ScriptedJudge({'question': {'kind': 'question', 'summary': SECRET_LINE},
                               'battery': {'kind': 'idea', 'title': 'Show battery warnings'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        self.assertIn(self.by_title('Question')['id'], self.sent[-1])
        self.assertNotIn(SECRET_LINE, self.sent[-1])
        self.assertNotIn('Show battery warnings', self.sent[-1])
        self.assertIn('Show battery warnings', next(w for w in gh.writes if w[0] == 'create')[2])

    def test_discord_rechecks_the_old_reporter_hold_but_never_reopens_a_dismissed_request(self):
        discord_db(self.cfg['discord_db'], [('feature', 'Alerts', 'warn', 'battery_alerts'),
                                            ('feature', 'Rotation', 'rotate', 'screen_rotation')])
        for obs in src.collect_discord(self.cfg['discord_db'])[0]:
            cid, _ = self.store.upsert(obs)
            self.store.update(cid, status='pm-review' if 'battery' in obs['title'] else 'closed',
                              note='idea with 1 reporter(s); below the issue bar',
                              triaged_hash=self.store.get(cid)['content_hash'])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'battery': {'kind': 'idea'}}))
        self.assertEqual(self.by_title('Battery')['issue'], 901)
        self.assertEqual(self.by_title('Rotation')['status'], 'closed')

    def test_discord_checks_merged_work_and_never_turns_a_bug_report_into_a_fix_request(self):
        discord_db(self.cfg['discord_db'], [('feature', 'Keyboard', 'enable keyboard', 'remote_keyboard'),
                                            ('bug', 'Change bot', 'Frame Control 0.5.0 on Windows', '')])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'keyboard': {'kind': 'idea', 'already_fixed': 'fixed-on-main',
                                                      'fixed_by': ['#45']},
                                          'change bot': {'kind': 'bug', 'area': 'automation'}}))
        self.assertEqual(self.by_title('Keyboard')['status'], 'fixed-on-main')
        self.assertEqual([set(w[4]) for w in gh.writes if w[0] == 'create'], [{'bug', 'route:automation'}])

    def test_discord_issue_history_failure_defers_publication(self):
        class Broken(FakeGitHub):
            def issues(self, state='open'):
                if state == 'closed':
                    raise src.SourceError('closed issue lookup failed')
                return super().issues(state)
        discord_db(self.cfg['discord_db'], [('feature', 'Alerts', 'warn', 'battery_alerts')])
        gh = Broken()
        self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual((self.by_title('Battery')['status'], gh.writes), ('new', []))
        self.run_triage(FakeGitHub(), ScriptedJudge({'battery': {'kind': 'idea'}}))
        self.assertEqual(self.by_title('Battery')['status'], 'published')

    def test_dry_run_writes_nothing_and_sends_nothing(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        gh = FakeGitHub()
        msg, done, _ = self.run_triage(gh, ScriptedJudge({'transfer': {'summary': 'Transfers drop.'}}), dry_run=True)
        self.assertEqual((gh.writes, self.sent), ([], []))
        self.assertTrue(done[0].startswith('would open'))

    def test_model_outage_charges_nothing_and_bad_answers_hold_after_three(self):
        intake_db(self.cfg['intake_db'], [exception('A', 'alpha fails', '0.5.0')])
        judge = ScriptedJudge({'a:': tri.ModelOutage('model HTTP 503')})
        for _ in range(3):
            self.run_triage(FakeGitHub(), judge)
        self.assertEqual((self.by_title('A:')['attempts'], self.by_title('A:')['status']), (0, 'new'))
        self.assertEqual(len(judge.calls), 3)
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('B', 'beta fails', '0.5.0')])
        judge = ScriptedJudge({'a:': {'evidence': 'missing-steps'}, 'b:': tri.ModelError('malformed')})
        for _ in range(3):
            self.run_triage(FakeGitHub(), judge)
        self.assertEqual(self.by_title('B:')['status'], 'held')
        self.assertIn('triage model failed 3 times', self.by_title('B:')['note'])

    def test_held_cases_stay_held_until_approved_even_when_they_change(self):
        reports = [exception(f'Err{i}', f'distinct failure number {i}', '0.5.0') for i in range(6)]
        intake_db(self.cfg['intake_db'], reports)
        judge = ScriptedJudge({'err': lambda p: {'title': 'Distinct failure ' + p['case']['title'][3],
                                                 'summary': 'A distinct failure.'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], reports + [exception(f'Err{i}', f'distinct failure number {i}', '0.5.1')
                                                    for i in range(5)])
        self.run_triage(gh, judge)
        self.assertEqual([w for w in gh.writes if w[0] == 'create'], [])
        self.assertEqual(len(self.store.cases("status='held'")), 6)
        changed = self.store.cases("status='held'")[0]
        tri.main(['--config', str(self.write_cfg()), 'approve', changed['id']])
        self.assertEqual(self.store.get(changed['id'])['status'], 'new', 'changed since held: triaged again')

    def test_approve_only_releases_cap_holds_and_never_labels_over_holds(self):
        gh = FakeGitHub(issues=[self.outsider(4, 'Mirror black screen', ['bug', 'waiting-on-alex'])])
        self.run_triage(gh, ScriptedJudge({'mirror': tri.ModelError('malformed')}))
        self.run_triage(gh, ScriptedJudge({'mirror': tri.ModelError('malformed')}))
        self.run_triage(gh, ScriptedJudge({'mirror': tri.ModelError('malformed')}))
        case = self.by_title('Mirror')
        self.assertEqual(case['status'], 'held')
        with self.assertRaises(SystemExit):
            tri.main(['--config', str(self.write_cfg()), 'approve', case['id']])
        self.store.update(case['id'], approved=1)   # even if forced, plan() must not act on it
        self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes, [])

    def test_names_from_earlier_runs_still_guard_when_a_source_is_down(self):
        discord_db(self.cfg['discord_db'], [('bug', 'Wifi drops', 'wifi drops on Frame Control 0.5.0 windows', '')])
        self.cfg['max_judge_calls'] = 0
        self.run_triage(FakeGitHub(), ScriptedJudge({}))
        os.remove(self.cfg['discord_db'])
        self.cfg['max_judge_calls'] = 30
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'wifi': {'summary': 'Reported by zephyrcat after the update.'}}))
        self.assertEqual([w for w in gh.writes if w[0] == 'create'], [])
        self.assertIn('known name or handle', self.by_title('Wifi')['note'])

    def test_case_lookup_ignores_issues_triage_did_not_open(self):
        cid = cases.case_id('discord', 'cluster:battery_alerts')
        ours = f'Summary.\n\nOpened by intake triage from private reports; the originals stay private. Case `{cid}`.'
        found = [
            {'number': 66, 'author': {'login': 'bluefin_rider'}, 'body': ours},
            {'number': 67, 'author': {'login': 'saphid'}, 'body': src.FEEDBACK_MARK + ' x\n\n' + ours},
            {'number': 68, 'author': {'login': 'saphid'}, 'body': f'mentions `{cid}` in passing'},
        ]

        def gh(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(found), '')
        self.assertIsNone(src.GitHub(run=gh).find_case_issue(cid))
        found.append({'number': 69, 'author': {'login': 'saphid'}, 'body': ours})
        self.assertEqual(src.GitHub(run=gh).find_case_issue(cid), 69)

    def test_triage_own_needs_info_comes_off_when_the_evidence_arrives(self):
        issue = self.outsider(5, 'Crash somewhere', [], body='it crashed')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'crash': {'evidence': 'missing-version'}}))
        self.assertEqual(gh.writes, [('label', 5, ('needs-info',))])
        gh._issues = [dict(issue, labels=['needs-info'], body='Frame Control 0.5.0 on Windows: crashes on start')]
        self.run_triage(gh, ScriptedJudge({'crash': {'area': 'ui'}}))
        self.assertEqual(gh.writes[-1], ('label', 5, ('agent:fix', 'bug', 'route:ui'), ('-', 'needs-info')))
        self.assertEqual(self.by_title('Crash')['status'], 'published')

    def test_x_still_waits_for_enough_distinct_reporters(self):
        rows = [['battery_alerts', 'Battery alerts', 'want', 'idle drain', 'new', 'none', f'a{i}', f'h{i}', '', '1']
                for i in range(1)]

        def x(cmd, input, **kw):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), '')
        self.cfg['idea_min_reporters'] = 2
        judge = ScriptedJudge({'battery': {'kind': 'idea', 'title': 'Idle battery alerts', 'summary': 'Warn on drain.'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge, x=x)
        root = self.store.cases("parent='' AND kind='idea'")
        self.assertEqual([c['status'] for c in root], ['pm-review'], 'one X reporter is below the bar')
        rows += [['battery_alerts', 'Battery alerts', 'want', 'idle drain', 'new', 'none', 'a9', 'h9', '', '2']]
        self.run_triage(gh, judge, x=x)
        created = [w for w in gh.writes if w[0] == 'create']
        self.assertEqual(len(created), 1)
        self.assertIn('**Reports:** 2 (X 2)', created[0][3])

    def test_published_case_stays_published_and_takes_later_duplicates(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        judge = ScriptedJudge({'transfererror': {'title': 'Transfers drop', 'summary': 'Transfers drop.'},
                               'drops again': {'duplicate_of': '#901'}})
        gh = FakeGitHub()
        self.run_triage(gh, judge)
        case = self.by_title('TransferError')
        self.assertEqual((case['status'], case['issue']), ('published', 901))
        gh._issues = [{'number': 901, 'title': 'Transfers drop', 'body': 'transfer drops', 'labels': ['bug'],
                       'author': 'saphid', 'is_bot': False, 'url': 'u', 'state': 'OPEN'}]
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.1'),
                                          exception('X', 'transfer drops again', '0.5.1')])
        self.run_triage(gh, judge)
        self.assertEqual(self.by_title('TransferError')['status'], 'published')
        self.assertEqual(self.by_title('drops again')['parent'], case['id'])
        self.assertEqual(len([w for w in gh.writes if w[0] == 'create']), 1)

    def test_duplicate_of_a_duplicate_counts_at_the_root(self):
        gh = FakeGitHub(issues=[self.outsider(2, 'Upload stalls'), self.outsider(3, 'Upload stalls too')])
        discord_db(self.cfg['discord_db'], [('bug', 'Upload stalls here', 'upload stalls 0.5.0 windows', '')])
        judge = ScriptedJudge({'stalls too': {'duplicate_of': '#2'}, 'stalls here': {'duplicate_of': '#3'},
                               'upload stalls': {}})
        self.run_triage(gh, judge)
        root = self.store.cases("source='github-issue' AND source_id='2'")[0]
        self.assertEqual(self.store.root(self.by_title('stalls here')['id']), root['id'])
        self.assertEqual(self.store.total_reporters(root['id']), 3)

    def test_a_failed_github_write_is_reported_and_the_run_finishes(self):
        class Failing(FakeGitHub):
            def add_labels(self, *a, **k):
                raise src.SourceError('gh issue edit exited 1: HTTP 403')
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        gh = Failing(issues=[self.outsider(2, 'Keyboard input lost')])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}, 'transfer': {'summary': 'Transfers drop.'}}))
        self.assertEqual(len([w for w in gh.writes if w[0] == 'create']), 1)
        self.assertIn('GitHub write failed', self.sent[-1])
        self.assertTrue((self.dir / 'state/status.md').exists())

    def test_pm_hears_only_new_verdicts_and_changed_source_errors(self):
        intake_db(self.cfg['intake_db'], [exception('A', 'alpha fails', '0.5.0')])
        self.run_triage(FakeGitHub(), ScriptedJudge({'a:': {'evidence': 'missing-steps'}}))
        self.assertEqual(len(self.sent), 1)
        self.run_triage(FakeGitHub(), ScriptedJudge({}))
        self.assertEqual(len(self.sent), 1, 'nothing new, and the missing PostHog key is old news')
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('A', 'alpha fails', '0.5.1')])
        self.run_triage(FakeGitHub(), ScriptedJudge({'a:': tri.ModelOutage('model HTTP 503')}))
        self.assertEqual(len(self.sent), 1, 'a change waiting for the model is not a verdict')

    def test_a_needs_info_a_person_sets_after_triage_removed_its_own_is_a_hold(self):
        issue = self.outsider(2, 'Crash somewhere', [], body='it crashed')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'crash': {'evidence': 'missing-version'}}))
        gh._issues = [dict(issue, labels=['needs-info'], body='Frame Control 0.5.0 Windows: crashes')]
        self.run_triage(gh, ScriptedJudge({'crash': {}}))
        before = list(gh.writes)
        gh._issues = [dict(issue, labels=['bug', 'route:ui', 'needs-info'], body='Frame Control 0.5.0 Windows: crashes!')]
        self.run_triage(gh, ScriptedJudge({'crash': {}}))
        self.assertEqual(gh.writes, before)

    def test_a_retried_write_sees_labels_added_since(self):
        class FlakyOnce(FakeGitHub):
            fail = True

            def add_labels(self, *a, **k):
                if self.fail:
                    self.fail = False
                    raise src.SourceError('HTTP 502')
                super().add_labels(*a, **k)
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FlakyOnce(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        gh._issues = [dict(issue, labels=['wontfix'])]
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        self.assertEqual([w for w in gh.writes if w[0] == 'label'], [])

    def test_dry_run_keeps_no_verdicts(self):
        discord_db(self.cfg['discord_db'], [('bug', 'Token exploit in pairing', 'exploit 0.5.0', '')])
        self.run_triage(FakeGitHub(), ScriptedJudge({}), dry_run=True)
        self.assertEqual(self.store.cases(), [])
        self.run_triage(FakeGitHub(), ScriptedJudge({}))
        self.assertIn(self.by_title('Token exploit')['id'], self.sent[-1])
        self.assertIn('Discord security [pm-review]', self.sent[-1])
        self.assertNotIn('Token exploit', self.sent[-1])

    def test_an_outsider_issue_absorbs_its_unpublished_private_twin(self):
        discord_db(self.cfg['discord_db'], [('bug', 'Upload stalls sometimes', 'upload stalls', '')])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'sometimes': {'evidence': 'missing-version'}}))
        private = self.by_title('sometimes')
        gh._issues = [self.outsider(2, 'Upload stalls at 40%')]
        self.run_triage(gh, ScriptedJudge({'at 40': {'duplicate_of': private['id']}}))
        self.assertEqual(self.store.get(private['id'])['parent'], self.by_title('at 40')['id'])
        self.assertEqual([w[1:] for w in gh.writes if w[0] in ('label', 'create')],
                         [(2, ('agent:fix', 'bug', 'route:ui'))])

    def test_a_published_issue_later_found_duplicate_leaves_the_fix_lane(self):
        gh = FakeGitHub(issues=[self.outsider(2, 'Upload stalls'), self.outsider(3, 'Upload hangs')])
        self.run_triage(gh, ScriptedJudge({'upload': {}}))
        gh._issues = [dict(gh._issues[0], labels=['bug', 'agent:fix', 'route:ui']),
                      dict(gh._issues[1], labels=['bug', 'agent:fix', 'route:ui'], body='Frame Control 0.5.0, Windows!')]
        self.run_triage(gh, ScriptedJudge({'hangs': {'duplicate_of': '#2'}}))
        self.assertEqual(gh.writes[-1], ('label', 3, (), ('-', 'agent:fix')))

    def test_verdicts_wait_for_a_delivered_message(self):
        intake_db(self.cfg['intake_db'], [exception('A', 'alpha fails', '0.5.0')])

        def broken(msg):
            raise RuntimeError('t3 thread send exited 1')
        with self.assertRaises(RuntimeError):
            tri.run_once(self.cfg, self.store, FakeGitHub(), ScriptedJudge({'a:': {'kind': 'question'}}),
                         lambda: FakeIndex(), broken, log=lambda *a: None, run=no_x)
        self.run_triage(FakeGitHub(), ScriptedJudge({}))
        self.assertIn('alpha fails', self.sent[-1].lower() + self.by_title('A:')['title'].lower())
        self.assertIn(self.by_title('A:')['id'], self.sent[-1])
        self.run_triage(FakeGitHub(), ScriptedJudge({}))
        self.assertEqual(len(self.sent), 1, 'reported once')

    def test_a_write_that_keeps_failing_is_reported_once(self):
        class Locked(FakeGitHub):
            def add_labels(self, *a, **k):
                raise src.SourceError('HTTP 403 issue is locked')
        gh = Locked(issues=[self.outsider(2, 'Keyboard input lost')])
        for _ in range(3):
            self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        self.assertEqual(len(self.sent), 1)

    def test_an_opened_issue_reaches_the_pm_after_a_failed_send(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        judge = ScriptedJudge({'transfer': {'title': 'Transfers drop', 'summary': 'Transfers drop.'}})

        def broken(msg):
            raise RuntimeError('t3 thread send exited 1')
        with self.assertRaises(RuntimeError):
            tri.run_once(self.cfg, self.store, FakeGitHub(), judge, lambda: FakeIndex(), broken,
                         log=lambda *a: None, run=no_x)
        self.run_triage(FakeGitHub(), judge)
        self.assertNotIn('901', ''.join(self.sent), 'an opened issue alone needs nothing from the PM')
        self.assertEqual(self.store.unreported(), [], 'and is not reported later either')

    def test_triage_takes_its_agent_fix_off_when_a_case_leaves_the_lane(self):
        issues = [self.outsider(n, t) for n, t in ((2, 'Mirror freezes'), (3, 'Mirror lags'), (4, 'Mirror flickers'))]
        gh = FakeGitHub(issues=issues)
        self.run_triage(gh, ScriptedJudge({'mirror': {}}))
        gh._issues = [dict(i, labels=['agent:fix', 'bug', 'route:ui'], body=i['body'] + '!') for i in issues]
        self.run_triage(gh, ScriptedJudge({'freezes': {'already_fixed': 'fixed-on-main', 'fixed_by': ['#45']},
                                           'lags': {'in_scope': False},
                                           'flickers': {'evidence': 'missing-steps'}}, ))
        removed = {w[1]: w for w in gh.writes[-3:]}
        self.assertEqual(removed[2], ('label', 2, (), ('-', 'agent:fix')))
        self.assertEqual(removed[3], ('label', 3, (), ('-', 'agent:fix')))
        self.assertEqual(removed[4], ('label', 4, ('needs-info',), ('-', 'agent:fix')))

    def test_a_store_from_an_older_version_is_migrated(self):
        path = self.dir / 'old.sqlite'
        db = sqlite3.connect(path)
        db.executescript(cases.SCHEMA.replace("  public_title TEXT NOT NULL DEFAULT '',\n", '')
                         .replace("  reported_hash TEXT NOT NULL DEFAULT '',\n", ''))
        db.close()
        old = cases.Store(path)
        self.addCleanup(old.close)
        self.assertEqual(old.unreported(), [])

    def test_no_absorb_into_an_issue_that_leaves_the_lane_and_no_stale_retriage(self):
        issue = self.outsider(2, 'Upload stalls at 40%')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'at 40': {'kind': 'question'}}))           # issue seen first
        discord_db(self.cfg['discord_db'], [('bug', 'Upload stalls sometimes', 'upload stalls', '')])
        self.run_triage(gh, ScriptedJudge({'sometimes': {'evidence': 'missing-version'}}))
        private = self.by_title('sometimes')
        gh._issues = [dict(issue, body='still out of scope?')]
        self.run_triage(gh, ScriptedJudge({'at 40': {'duplicate_of': private['id'], 'kind': 'question'}}))
        self.assertEqual(self.store.get(private['id'])['parent'], '', 'no absorb into an issue outside the lanes')
        # Both change in one run, issue first: it absorbs the case, which is not re-triaged from a stale copy.
        gh._issues = [dict(issue, body='Frame Control 0.5.0 Windows!')]
        os.remove(self.cfg['discord_db'])
        discord_db(self.cfg['discord_db'], [('bug', 'Upload stalls sometimes', 'upload stalls on 0.5.0', '')])
        self.run_triage(gh, ScriptedJudge({'at 40': {'duplicate_of': private['id']}, 'sometimes': {}}))
        after = self.store.get(private['id'])
        self.assertEqual((after['status'], after['parent']), ('duplicate', self.by_title('at 40')['id']))

    def test_an_issue_triage_opened_returns_to_the_lane_when_confirmed_again(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'transfer': {'title': 'Transfers drop', 'summary': 'Transfers drop.'}}))
        gh._issues = [own_issue(901, ['bug', 'agent:fix', 'route:ui'])]
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.1')])
        self.run_triage(gh, ScriptedJudge({'transfer': {'evidence': 'missing-steps'}}))
        gh._issues = [own_issue(901, ['bug', 'route:ui'])]
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.2')])
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({'transfer': {}}))
        c = self.by_title('TransferError')
        self.assertIn(('label', 901, ('agent:fix',)), [w[:3] for w in gh.writes[n:]],
                      'confirmed again: #901 should be back in the fix lane')

    def test_a_duplicate_of_a_maintainer_issue_leaves_that_issue_alone(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'transfer': {'title': 'Transfers drop', 'summary': 'Transfers drop.'}}))
        # The maintainer's own issue #5 (not collected as a case), labelled agent:fix by the maintainer.
        mine = {'number': 5, 'title': 'Transfer drops on flaky wifi', 'body': 'transfer dropped', 'author': 'saphid',
                'labels': ['bug', 'agent:fix'], 'is_bot': False, 'url': 'u5', 'state': 'OPEN'}
        gh._issues = [own_issue(901, ['bug', 'agent:fix', 'route:ui']), mine]
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.1')])
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({'transfer': {'duplicate_of': '#5'}}))
        c = self.by_title('TransferError')
        self.assertNotIn(5, [w[1] for w in gh.writes[n:]], 'triage never added agent:fix to #5')
        self.assertIn(901, [w[1] for w in gh.writes[n:]], 'the duplicate #901 should leave the lane')

    def test_an_agent_fix_a_person_put_back_is_theirs(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        gh._issues = [dict(issue, labels=['bug', 'route:ui'])]          # a person took agent:fix off
        self.run_triage(gh, ScriptedJudge({}))
        gh._issues = [dict(issue, labels=['bug', 'route:ui', 'agent:fix'])]   # ...and later put it back
        self.run_triage(gh, ScriptedJudge({}))
        gh._issues = [dict(issue, labels=['bug', 'route:ui', 'agent:fix'], body=issue['body'] + ' (edited)')]
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({'keyboard': {'evidence': 'missing-steps'}}))
        self.assertFalse([w for w in gh.writes[n:] if len(w) > 3 and 'agent:fix' in w[3]],
                         'the agent:fix now on #2 is the person\'s')

    def test_migration_does_not_resend_old_verdicts(self):
        path = self.dir / 'old.sqlite'
        db = sqlite3.connect(path)
        db.executescript(cases.SCHEMA.replace("  reported_hash TEXT NOT NULL DEFAULT '',\n", ''))
        db.execute("INSERT INTO cases(id,source,source_id,privacy,kind,dedupe_key,content_hash,triaged_hash,status,"
                   "first_seen,updated) VALUES('c-1','discord','1','private','bug','k','h','h','needs-info',1,1)")
        db.commit()
        db.close()
        old = cases.Store(path)
        self.addCleanup(old.close)
        self.assertEqual(old.unreported(), [])

    def test_round5_person_removed_agent_fix_on_triage_issue_stays_off(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        gh = FakeGitHub()
        judge = ScriptedJudge({'transfer': {'title': 'Transfers drop', 'summary': 'Transfers drop.'}})
        self.run_triage(gh, judge)
        gh._issues = [own_issue(901, ['bug', 'route:ui'])]   # a person took agent:fix off
        n = len(gh.writes)
        self.run_triage(gh, judge)
        self.assertEqual(gh.writes[n:], [])

    def test_round5_unread_issue_labels_do_not_count_as_gone(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        gh._issues = []                                        # closed for a while, or the read failed
        self.run_triage(gh, ScriptedJudge({}))
        gh._issues = [dict(issue, labels=['bug', 'agent:fix', 'route:ui'], body=issue['body'] + ' (edited)')]
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({'keyboard': {'evidence': 'missing-steps'}}))
        self.assertEqual(gh.writes[n:], [('label', 2, ('needs-info',), ('-', 'agent:fix'))])

    def test_round5_issue_opened_by_an_older_version_is_owned_after_migration(self):
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.0')])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'transfer': {'title': 'Transfers drop', 'summary': 'Transfers drop.'}}))
        self.store.db.execute("DELETE FROM actions WHERE kind='create-labels'")   # as an older version stored it
        self.store.db.commit()
        self.store.close()
        self.store = cases.Store(self.dir / 'state/cases.sqlite')                 # every run opens it afresh
        gh._issues = [own_issue(901, ['bug', 'agent:fix', 'route:ui'])]
        os.remove(self.cfg['intake_db'])
        intake_db(self.cfg['intake_db'], [exception('TransferError', 'transfer dropped', '0.5.1')])
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({'transfer': {'evidence': 'missing-steps'}}))
        self.assertIn(('label', 901, (), ('-', 'agent:fix')), gh.writes[n:])

    def test_round6_pm_dismiss_takes_owned_agent_fix_off(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        gh._issues = [dict(issue, labels=['bug', 'agent:fix', 'route:ui'])]
        tri.main(['--config', str(self.write_cfg()), 'dismiss', self.by_title('Keyboard')['id']])
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes[n:], [('label', 2, (), ('-', 'agent:fix'))])

    def test_round6_a_broken_key_or_posthog_reply_only_fails_that_source(self):
        import http.client
        discord_db(self.cfg['discord_db'], [('bug', 'Wifi drops', 'wifi drops on Frame Control 0.5.0 windows', '')])
        self.cfg['posthog_op'] = {'host': 'h', 'vault': 'v', 'document': 'd', 'member': 'keychain/x.json'}
        seen = []

        def cut_short(cmd, **kw):
            seen.append(cmd)
            if 'op-agent' in ' '.join(cmd):
                return subprocess.CompletedProcess(cmd, 0, b'\x1f\x8b\x08\x00' + b'\x00' * 20, b'')
            return no_x(cmd, **kw)
        self.run_triage(FakeGitHub(), ScriptedJudge({'wifi': {'evidence': 'missing-steps'}}), x=cut_short)
        self.assertTrue(any('op-agent' in ' '.join(c) for c in seen), 'the op-agent read uses the injected run')
        self.assertIn('in-app Report a problem (PostHog key not readable from 1Password', self.sent[-1])
        self.assertEqual(self.by_title('Wifi')['status'], 'needs-info')

        def bad_status(req, timeout):
            raise http.client.BadStatusLine('x')
        os.environ['POSTHOG_PERSONAL_API_KEY'] = 'phx_synthetic'
        try:
            q = src.posthog_query_with_key(None, opener=bad_status)
        finally:
            os.environ.pop('POSTHOG_PERSONAL_API_KEY')
        with self.assertRaises(src.SourceError) as e:
            q('SELECT 1')
        self.assertNotIn('phx_synthetic', str(e.exception))

    def test_round7_a_person_puts_agent_fix_back_after_triage_took_it_off(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        gh._issues = [dict(issue, labels=['bug', 'agent:fix', 'route:ui'])]
        tri.main(['--config', str(self.write_cfg()), 'dismiss', self.by_title('Keyboard')['id']])
        self.run_triage(gh, ScriptedJudge({}))                      # takes its own agent:fix off
        n = len(gh.writes)
        for _ in range(2):                                         # a person puts it back
            self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes[n:], [])

    def test_round7_a_failed_issue_read_only_fails_github(self):
        class Broken(FakeGitHub):
            def issues(self, state='open'):
                raise subprocess.TimeoutExpired('gh', 180)
        discord_db(self.cfg['discord_db'], [('bug', 'Wifi drops', 'wifi drops on Frame Control 0.5.0 windows', '')])
        gh = Broken()
        judge = ScriptedJudge({'wifi': {'evidence': 'missing-steps'}})
        self.run_triage(gh, judge)
        self.assertIn('GitHub issues (failed (TimeoutExpired))', self.sent[-1])
        self.assertIn('discord', [c['source'] for c in self.store.cases()], 'the other sources are still read')
        # Without the open issues the duplicate check is blind: nothing is judged or written.
        self.assertEqual((self.by_title('Wifi')['status'], judge.calls, gh.writes), ('new', [], []))

    def test_round8_label_history_is_kept_and_one_change_per_verdict(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {'evidence': 'missing-steps'}}))    # +needs-info (owned)
        # The reporter adds steps (new verdict); a person already put bug, agent:fix, route:ui on.
        gh._issues = [dict(issue, body='Frame Control 0.5.0 on Windows. steps',
                           labels=['needs-info', 'bug', 'agent:fix', 'route:ui'])]
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))                               # removal-only: -needs-info
        gh._issues = [dict(gh._issues[0], labels=['bug', 'route:ui'])]                     # a person takes agent:fix off
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes[n:], [], 'one change per verdict: the person\'s removal stands')
        gh._issues = [dict(gh._issues[0], labels=['bug', 'route:ui', 'agent:fix'])]        # ...and puts it back
        for _ in range(2):
            self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes[n:], [], 'the agent:fix a person put back is theirs')

    def test_a_bug_without_a_stated_version_asks_for_it(self):
        gh = FakeGitHub(issues=[self.outsider(2, 'Keyboard input lost', body='it stopped working on Windows')])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        case = self.by_title('Keyboard')
        self.assertEqual((case['status'], case['evidence']), ('needs-info', 'missing-version'))
        self.assertIn('Which version of Frame Control', case['draft'])
        self.assertEqual([w for w in gh.writes if w[0] == 'label'], [('label', 2, ('needs-info',))])

    def test_pm_hears_a_short_delta_only_for_what_needs_the_pm(self):
        intake_db(self.cfg['intake_db'], [
            exception('A', 'alpha fails', '0.5.0'),                                   # needs-info, no one to ask
            ('problem_report', {'kind': 'bug', 'title': 'Beta', 'message': 'beta fails', 'app_version': '0.4.0',
                                'os': 'Linux', 'report_id': 'R1', 'contact': 'x@example.com',
                                'contact_followup': True}, None, []),               # email follow-up draft
        ])
        discord_db(self.cfg['discord_db'], [('other', 'gm', 'gm', '')])               # noise
        judge = ScriptedJudge({'a:': {'evidence': 'missing-steps'},
                               'beta': {'evidence': 'missing-steps', 'draft': 'Which steps lead to it?'}})
        self.run_triage(FakeGitHub(), judge)
        msg = self.sent[-1]
        self.assertTrue(msg.startswith('**Intake triage: 1 new for you**'), msg)
        self.assertIn('email, no posting route: do not send', msg)
        self.assertNotIn('alpha', msg.lower())
        self.assertNotIn('gm', msg)
        self.assertNotIn('x@example.com', msg)
        for _ in range(2):
            self.run_triage(FakeGitHub(), judge)
        self.assertEqual(len(self.sent), 1, 'never repeated, nothing new')

    def test_closed_noise_duplicate_and_fixed_cases_never_message_the_pm(self):
        intake_db(self.cfg['intake_db'], [])
        discord_db(self.cfg['discord_db'], [])
        self.run_triage(FakeGitHub(), ScriptedJudge({}))       # the first run reports the unread sources once
        n = len(self.sent)
        os.remove(self.cfg['discord_db'])
        intake_db(self.cfg['intake_db'], [
            ('problem_report', {'kind': 'bug', 'title': 'Synthetic deployment check', 'message': 'automated test',
                                'app_version': '0.5.0', 'os': 'Linux', 'report_id': 'S1'}, None, []),
            ('problem_report', {'kind': 'bug', 'title': 'Mirror freezes', 'message': 'mirror freezes',
                                'app_version': '0.4.0', 'os': 'Linux', 'report_id': 'R1', 'contact': 'x@example.com',
                                'contact_followup': True}, 'fixed', ['https://github.com/saphid/frame-control/pull/40']),
            ('problem_report', {'kind': 'bug', 'title': 'Upload stalled', 'message': 'transfer stalled upload',
                                'app_version': '0.4.0', 'os': 'Linux', 'report_id': 'R2', 'contact': 'y@example.com',
                                'contact_followup': True}, None, []),
        ])
        discord_db(self.cfg['discord_db'], [('other', 'gm', 'gm', '')])
        judge = ScriptedJudge({'synthetic': {'kind': 'noise', 'draft': 'Thanks!'},
                               'upload stalled': {'already_fixed': 'fixed-in-release', 'fixed_by': ['#40'],
                                                  'draft': 'Please update to 0.5.0.'}})
        self.run_triage(FakeGitHub(), judge)
        self.assertEqual(self.by_title('Upload stalled')['status'], 'fixed-in-release')
        self.assertEqual(self.sent[n:], [], 'noise, closed and fixed cases need nothing from the PM')
        self.assertEqual(self.store.unreported(), [], 'and are never sent later')

    def write_cfg(self):
        p = self.dir / 'config.json'
        p.write_text(json.dumps(self.cfg))
        return p

    def assert_clean(self, gh):
        """The PII guard test: nothing written to GitHub carries a name, handle, email or private text."""
        for text in gh.texts():
            self.assertEqual(cases.pii_problems(text, NAMES, [SECRET_LINE]), [], text)
            self.assertNotIn('@', text)
            for n in NAMES:
                self.assertNotIn(n.lower(), text.lower())


class Round9(Base):
    outsider, write_cfg = Output.outsider, Output.write_cfg

    def test_B_other_products_version(self):
        got = {t: cases.extract_version(t) for t in (
            'Steam Link stuck on 1.3.9', 'my headset firmware is now on 1.0.5', 'SteamVR still on 1.0.4')}
        self.assertEqual(got, {t: '' for t in got})

    def test_C_dismiss_after_report_changed_keeps_owned_agent_fix(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))           # +bug,agent:fix,route:ui (owned)
        # The reporter edits the body; the PM dismisses the case before the next run.
        gh._issues = [dict(issue, body='Frame Control 0.5.0 on Windows. more detail',
                           labels=['bug', 'agent:fix', 'route:ui'])]
        tri.main(['--config', str(self.write_cfg()), 'dismiss', self.by_title('Keyboard')['id']])
        n = len(gh.writes)
        for _ in range(2):
            self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes[n:], [('label', 2, (), ('-', 'agent:fix'))])

    def test_D_person_removal_reverted_when_first_verdict_changed_nothing(self):
        # A person already put the fix-lane labels on; triage's verdict agrees, so it writes nothing.
        issue = self.outsider(2, 'Keyboard input lost', ['bug', 'agent:fix', 'route:ui'])
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))
        n = len(gh.writes)
        # Same report; a person takes agent:fix off.
        gh._issues = [dict(issue, labels=['bug', 'route:ui'])]
        for _ in range(2):
            self.run_triage(gh, ScriptedJudge({}))
        self.assertEqual(gh.writes[n:], [])

class Round9b(Base):
    outsider = Output.outsider

    def test_E_changed_report_held_by_model_failures_keeps_owned_agent_fix(self):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))           # +bug,agent:fix,route:ui (owned)
        gh._issues = [dict(issue, body='Frame Control 0.5.0 on Windows. now it is fine actually',
                           labels=['bug', 'agent:fix', 'route:ui'])]
        for _ in range(4):
            self.run_triage(gh, ScriptedJudge({'keyboard': tri.ModelError('bad answer')}))
        c = self.by_title('Keyboard')
        self.assertNotIn('agent:fix', self.store.labels_added(c['id'], 2))

class Round10(Base):
    outsider = Output.outsider

    def run_case(self, second_verdict):
        issue = self.outsider(2, 'Keyboard input lost')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'keyboard': {}}))                 # +bug,agent:fix,route:ui (owned)

        class Failing(FakeGitHub):
            def add_labels(self, *a, **k):
                raise src.SourceError('gh failed')
        fail = Failing(issues=[dict(issue, body='Frame Control 0.5.0 on Windows. v2',
                                    labels=['bug', 'agent:fix', 'route:ui'])])
        self.run_triage(fail, ScriptedJudge({'keyboard': second_verdict}))  # leaves the lane; write fails
        gh._issues = [dict(issue, body='Frame Control 0.5.0 on Windows. v3', labels=['bug', 'agent:fix', 'route:ui'])]
        n = len(gh.writes)
        self.run_triage(gh, ScriptedJudge({'keyboard': tri.ModelOutage('down')}))   # changed again, model down
        return gh.writes[n:]

    def test_needs_info_case_loses_owned_agent_fix_after_its_report_changed(self):
        self.assertEqual(self.run_case({'evidence': 'missing-steps'}), [('label', 2, (), ('-', 'agent:fix'))])

    def test_pm_review_case_loses_owned_agent_fix_after_its_report_changed(self):
        self.assertEqual(self.run_case({'kind': 'question'}), [('label', 2, (), ('-', 'agent:fix'))])

class Round11(Base):
    outsider = Output.outsider

    def test_needs_info_stays_when_changed_report_is_held_by_model_failures(self):
        issue = self.outsider(5, 'Crash somewhere', body='it crashed')
        gh = FakeGitHub(issues=[issue])
        self.run_triage(gh, ScriptedJudge({'crash': {'evidence': 'missing-steps'}}))   # +needs-info (owned)
        gh._issues = [dict(issue, body='it crashed on Frame Control 0.5.0, steps: open mirror', labels=['needs-info'])]
        n = len(gh.writes)
        for _ in range(4):
            self.run_triage(gh, ScriptedJudge({'crash': tri.ModelError('bad answer')}))
        self.assertEqual(gh.writes[n:], [], 'no verdict on the new report: needs-info must stay')

def issue_form(what, ver, os_):
    """The repo's bug issue form (.github/ISSUE_TEMPLATE) as GitHub renders it."""
    return (f"### What happened?\n\n{what}\n\n### Steps to reproduce\n\n_No response_\n\n### Expected behavior\n\n"
            f"_No response_\n\n### Frame Control version\n\n{ver}\n\n### Computer and SteamOS build\n\n{os_}")


class FinalRound(Base):
    outsider = Output.outsider

    def test_macos_version_in_the_os_field_is_not_ours(self):
        body = issue_form('Upload stalls at 50%.', '_No response_', 'MacBook Pro M3\nmacOS Sequoia\nVersion 15.1.1')
        gh = FakeGitHub(issues=[self.outsider(2, 'Upload stalls', ['bug'], body=body)])
        self.run_triage(gh, ScriptedJudge({'upload': {'area': 'ui'}}))
        c = self.by_title('Upload')
        self.assertEqual((c['app_version'], c['status'], c['evidence']), ('', 'needs-info', 'missing-version'))
        self.assertNotIn('agent:fix', str(gh.writes))

    def test_the_form_field_beats_an_older_version_in_the_description(self):
        body = issue_form('This worked in Frame Control 0.4.0 but uploads stall now.', 'v0.5.0', 'Windows 11')
        gh = FakeGitHub(issues=[self.outsider(2, 'Upload stalls', ['bug'], body=body)])
        self.run_triage(gh, ScriptedJudge({'upload': {}}))
        self.assertEqual(self.by_title('Upload')['app_version'], '0.5.0')

    def test_a_labelled_version_is_not_asked_for_again(self):
        gh = FakeGitHub(issues=[self.outsider(2, 'Upload stalls', ['bug'],
                                              body='Uploads stall at 50%. My Frame Control version is 0.5.0.')])
        self.run_triage(gh, ScriptedJudge({'upload': {}}))
        self.assertEqual(self.by_title('Upload')['status'], 'published')

    def test_extraction_cases(self):
        for text, want in (('Frame Control is on 0.5.0', '0.5.0'),
                           ('Mirroring drops every minute.\nVersion 1.3.9 of Steam Link, Windows 11', ''),
                           ('Bug report: since Frame Control 0.4.0\n\n| | |\n|---|---|\n'
                            '| Frame Control version | 0.5.0 |\n\nIt froze', '0.5.0'),
                           (issue_form('mirror stalls on Frame Control 0.5.0', '_No response_', 'Windows 11'), '0.5.0'),
                           ('worked in Frame Control 0.4.0, broke in Frame Control 0.5.0', '0.5.0')):
            self.assertEqual(cases.extract_version(text), want, text)


class PmDelta(Base):
    outsider, write_cfg = Output.outsider, Output.write_cfg

    def test_1_failed_write_note_survives_a_failed_send(self):
        class Locked(FakeGitHub):
            def add_labels(self, *a, **k):
                raise src.SourceError('HTTP 403 issue is locked')
        gh = Locked(issues=[self.outsider(2, 'Keyboard input lost')])
        judge = ScriptedJudge({'keyboard': {}})

        def broken(msg):
            raise RuntimeError('t3 thread send exited 1')
        with self.assertRaises(RuntimeError):
            tri.run_once(self.cfg, self.store, gh, judge, lambda: FakeIndex(), broken, log=lambda *a: None, run=no_x)
        for _ in range(2):
            self.run_triage(gh, judge)
        self.assertTrue(any('GitHub write failed' in m for m in self.sent),
                        'the failed write the failed send carried never reaches the PM')

    def test_2_cap_held_case_is_one_line(self):
        intake_db(self.cfg['intake_db'], [exception(f'Err{i}', f'distinct failure number {i}', '0.5.0')
                                          for i in range(6)])
        judge = ScriptedJudge({'err': lambda p: {'title': 'Distinct failure ' + p['case']['title'][3],
                                                 'summary': 'A distinct failure.'}})
        self.run_triage(FakeGitHub(), judge)
        msg = self.sent[-1]
        cid = self.store.cases("status='held'")[0]['id']
        self.assertEqual(msg.count(f'`{cid}`'), 1, 'one line per item')

    def test_3_overflow_drafts_reach_the_pm(self):
        gh = FakeGitHub(issues=[self.outsider(n, f'Crash number {n}', body='it crashed') for n in range(2, 27)])
        judge = ScriptedJudge({'crash': lambda p: {'evidence': 'missing-steps',
                                                   'draft': f"Steps for {p['case']['title']}?"}})
        self.run_triage(gh, judge)
        unsent = [c for c in self.store.cases("status='needs-info'") if c['id'] not in self.sent[-1]]
        self.run_triage(gh, judge)
        self.assertEqual(unsent, [], 'every new draft reaches the PM')

    def test_4_absorbed_case_resends_its_old_draft(self):
        intake_db(self.cfg['intake_db'], [
            ('problem_report', {'kind': 'bug', 'title': 'Upload stalls sometimes', 'message': 'upload stalls',
                                'app_version': '0.5.0', 'os': 'Linux', 'report_id': 'R1',
                                'contact': 'x@example.com', 'contact_followup': True}, None, [])])
        gh = FakeGitHub()
        self.run_triage(gh, ScriptedJudge({'sometimes': {'evidence': 'missing-steps',
                                                         'draft': 'Which steps lead to it?'}}))
        private = self.by_title('sometimes')
        gh._issues = [self.outsider(2, 'Upload stalls at 40%')]
        self.run_triage(gh, ScriptedJudge({'at 40': {'duplicate_of': private['id']}}))
        self.assertEqual(len(self.sent), 1, 'the draft already sent is not sent again')


class Guard(unittest.TestCase):
    def test_each_kind_of_personal_data_is_caught(self):
        cases_ = {
            'email address': 'mail a.person+frame@example.co.uk',
            '@handle': 'thanks @zephyrcat',
            'IP address': 'headset at 192.168.1.44',
            'phone number': 'call +61 412 345 678',
            'home path with account name': r'C:\Users\quentin\AppData\Local',
            'chat account id': 'from <@123456789012345678>',
            'street address': 'lives at 12 Example Street',
            'coordinates': 'at -33.8688, 151.2093',
            'hardware address': 'wifi 3c:22:fb:12:34:56',
            'device identifier': 'serial: FRM123456',
            'link outside the public repo and site': 'see https://discord.com/channels/1/2',
            'known name or handle': 'Quentin Marlowe says hi',
            'verbatim private text': 'note: ' + SECRET_LINE,
        }
        for reason, text in cases_.items():
            self.assertIn(reason, cases.pii_problems(text, NAMES, [SECRET_LINE]), text)

    def test_clean_technical_text_passes(self):
        text = ('Transfers fail after a short network stall on Frame Control 0.5.0 (Windows). See '
                'https://github.com/saphid/frame-control/issues/12 and https://framecontrol.fun/docs.')
        self.assertEqual(cases.pii_problems(text, NAMES, [SECRET_LINE]), [])

    def test_route_map_and_extraction(self):
        self.assertEqual(cases.route_for_paths(['app/updater.js']), 'updater')
        self.assertEqual(cases.route_for_paths(['app/main.js', 'app/preload.js', 'ui/a.py']), 'electron')
        self.assertIsNone(cases.route_for_paths(['nowhere.txt']))
        self.assertEqual(cases.extract_version('Windows 11, Frame Control version 0.4.62, python 3.12.1'), '0.4.62')
        self.assertEqual(cases.extract_platform('on my MacBook'), 'macOS')
        self.assertLess(cases.version_key('0.4.9'), cases.version_key('v0.4.10'))
        labelled = (('Frame Control 0.4.10.', '0.4.10'), ('frame-control v0.5.0', '0.5.0'), ('FC 0.4.2 breaks', '0.4.2'),
                    ('OpenXR runtime 1.0.34, frame-control v0.5.0', '0.5.0'),
                    ('The app crashes on SteamOS 3.7.13 every launch, Frame Control 0.4.0', '0.4.0'),
                    ('Frame Control (version 0.4.8) crashes', '0.4.8'), ('| Frame Control version | 0.4.1 |', '0.4.1'),
                    ('### Frame Control version\n\n0.4.8\n\n### OS\n\nWindows 11', '0.4.8'),
                    ('Crashes when I press Pair.\nVersion: 0.4.8', '0.4.8'),
                    ('Black screen on mirror\nVersion 0.4.8\nOS: Windows 11', '0.4.8'),
                    ('Electron version: 33.2.1\nApp version: 0.5.0', '0.5.0'))
        # Free text is never guessed from: anything without a label is unknown.
        unlabelled = ('I am on 0.9.2', 'Crashes on 0.5.0', 'the app is on 0.5.0', 'running 0.5.0, steamvr 2.8',
                      'Frame Control broke after updating from 0.4.8 to 0.5.0', 'App crashes. Version: 0.5.0',
                      'SteamVR version 1.2.3', 'Steam Link (version 1.3.9) crashes', 'using 1.0.2 of ALVR',
                      'headset firmware version 1.0.3', '| Steam Link | 1.3.9 |', 'Steam Link version\n1.3.9',
                      'my frame is on 1.0.3', 'macOS Sequoia 15.1.1, Node.js v20.11.1, SteamVR 2.8.3',
                      'Pairing fails: unsupported protocol version 1.0.2\n\n### Frame Control version\n\n_No response_')
        for text, want in labelled + tuple((t, '') for t in unlabelled):
            self.assertEqual(cases.extract_version(text), want, text)


if __name__ == '__main__':
    unittest.main()
