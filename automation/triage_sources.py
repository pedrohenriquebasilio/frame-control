"""Read-only adapters that turn each intake source into case observations.

Each collector returns (observations, identities). An observation is the dict that
cases.Store.upsert takes; identities are names, handles and account names seen in the
source, used only in memory by the privacy guard. No collector writes to its source:
the bug-intake and Discord databases are opened read-only, X is read through a fixed
read-only query on lxso1, and GitHub is read with `gh`.
"""
import base64
import io
import json
import os
import re
import sqlite3
import tarfile
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import cases

HOME = Path.home()
INTAKE_DB = HOME / '.local/state/frame-control-intake/intake.sqlite'
DISCORD_DB = HOME / '.local/state/frame-discord-monitor/monitor.sqlite3'
DISCORD_BOT_DB = HOME / '.local/state/frame-discord-bot/bot.sqlite3'
X_HOST = 'lxso1'
X_DB = '~/.local/state/scan-twitter-frame-wants/frame-wants.sqlite3'
FEEDBACK_MARK = '> Sent from the website feedback form.'
FEEDBACK_USER = re.compile(r'Username supplied by the sender \(not verified\): `([^`]+)`')
TEXT_MAX = 6000


class SourceError(RuntimeError):
    """A source could not be read this run. Other sources still run."""


def _ro(path):
    path = Path(path)
    if not path.exists():
        raise SourceError(f'{path.name} not found')
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def _cut(text, n=TEXT_MAX):
    text = str(text or '')
    return text if len(text) <= n else text[:n] + ' …'


# ------------------------------------------------------- PostHog via bug intake
def collect_intake(path=INTAKE_DB):
    """In-app error reports and Report a problem (kind=bug) from the bug-intake ledger.

    Wraps the existing pipeline read-only: one observation per error fingerprint with a
    retained report, carrying the intake worker's own statuses and PR links so triage can
    reuse its findings instead of redoing them.
    """
    db = _ro(path)
    try:
        groups = {}
        for r in db.execute('SELECT id, fingerprint, created, payload FROM reports ORDER BY created'):
            try:
                event = json.loads(r['payload'])['event']
                props = event['properties']
            except (ValueError, KeyError, TypeError):
                continue
            if props.get('deployment_smoke'):
                continue
            groups.setdefault(r['fingerprint'], []).append((r['id'], r['created'], event['event'], props))
        out = []
        for fp, reports in groups.items():
            _, _, name, props = reports[-1]
            total = db.execute('SELECT count(*) FROM history_events WHERE fingerprint=?', (fp,)).fetchone()[0]
            activity = db.execute('SELECT kind, value FROM history_activity WHERE fingerprint=? ORDER BY recorded',
                                  (fp,)).fetchall()
            statuses = [a['value'] for a in activity if a['kind'] == 'status']
            prs = sorted({a['value'] for a in activity if a['kind'] == 'pr'})
            versions = sorted({str(p.get('app_version') or '') for *_, p in reports} - {''}, key=cases.version_key)
            platforms = sorted({str(p.get('os') or '') for *_, p in reports} - {''})
            if name == '$exception':
                title = f"{props.get('$exception_type', 'Error')}: {str(props.get('$exception_message', ''))[:160]}"
                frames = [f"{e.get('type')}: {e.get('value')}" for e in (props.get('$exception_list') or [])[:3]
                          if isinstance(e, dict)]
                body = '\n'.join([*frames, f"where: {props.get('where', '')}",
                                  f"category: {props.get('error_category', '')}"])
                source, key = 'posthog', 'fp:' + fp
            else:
                title = str(props.get('title') or '')
                body = '\n'.join([str(props.get('message') or ''), 'diagnostics:', _cut(props.get('diagnostics'), 3000)])
                source, key = 'app-feedback', 'report:' + str(props.get('report_id') or fp)
            reply = 'in-app follow-up (address in the private intake ledger)' if (
                props.get('contact') and props.get('contact_followup') in (True, 'true', 1)) else ''
            out.append({
                'source': source, 'source_id': fp, 'privacy': 'private', 'kind': 'bug', 'title': _cut(title, 300),
                'text': _cut(body), 'app_version': versions[-1] if versions else '',
                'platform': platforms[0] if len(platforms) == 1 else ', '.join(platforms),
                'dedupe_key': key, 'reporters': len(reports), 'links': [],
                'extra': {'event': name, 'occurrences': max(total, len(reports)), 'versions': versions,
                          'platforms': platforms, 'intake_status': statuses[-1] if statuses else '',
                          'intake_prs': prs, 'reply': reply,
                          'hash_parts': [versions, platforms, statuses[-1:] if statuses else []]}})
        return out, []
    finally:
        db.close()


# ------------------------------------------- PostHog problem_report (ideas etc.)
def posthog_key_from_op(source, run=subprocess.run):
    """The PostHog personal API key, read at run time from 1Password through op-agent on
    lxso1 (the fleet's only token host). The document is a keychain-export tarball; the one
    member is parsed in memory. The value never reaches a file, a log or an argument."""
    try:
        p = run(['ssh', '-n', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', source['host'],
                 f"/usr/local/bin/op-agent document get {source['document']} --vault {source['vault']}"],
                capture_output=True, timeout=90)
        if p.returncode:
            raise SourceError(f'op-agent document read exited {p.returncode}')
        with tarfile.open(fileobj=io.BytesIO(p.stdout)) as t:
            member = next(m for m in t.getmembers() if m.isfile() and m.name.lstrip('./') == source['member'])
            obj = json.load(t.extractfile(member))
        key = base64.b64decode(obj['value_base64']).decode().strip()
    except SourceError:
        raise
    except Exception as e:   # noqa: BLE001 - a cut-short or odd document must only fail this source
        raise SourceError(f'PostHog key not readable from 1Password ({type(e).__name__})') from None
    if not key:
        raise SourceError('PostHog key in 1Password is empty')
    return key


def posthog_query_with_key(key_file, host='https://us.posthog.com', project='343535', opener=None,
                           key_source=None, run=subprocess.run):
    """A HogQL query function, or None when no personal API key is available. The key comes
    from POSTHOG_PERSONAL_API_KEY, a 0600 key file, or 1Password at run time (key_source)."""
    key_file = Path(os.path.expanduser(str(key_file))) if key_file else None
    key = (os.environ.get('POSTHOG_PERSONAL_API_KEY') or '').strip()
    if not key and key_file and key_file.exists():
        key = key_file.read_text().strip()
    if not key and key_source:
        key = posthog_key_from_op(key_source, run=run)
    if not key:
        return None

    def query(sql):
        req = urllib.request.Request(f'{host}/api/projects/{project}/query/', method='POST',
                                     data=json.dumps({'query': {'kind': 'HogQLQuery', 'query': sql}}).encode(),
                                     headers={'authorization': 'Bearer ' + key, 'content-type': 'application/json'})
        try:
            with (opener or urllib.request.urlopen)(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise SourceError(f'PostHog HTTP {e.code}') from None
        except Exception as e:   # noqa: BLE001 - protocol errors (BadStatusLine, IncompleteRead...) too
            raise SourceError(f'PostHog unreachable: {type(e).__name__}') from None
    return query


def collect_app_feedback(query, days=30):
    """Report a problem / thank-you card items that the bug intake never admits (idea,
    question, other). Bugs are skipped here: the intake already carries them."""
    if query is None:
        raise SourceError('no PostHog personal API key on this host')
    res = query("SELECT toString(uuid), properties.report_id, properties.kind, properties.title, "
                "properties.message, properties.app_version, properties.os, properties.contact_followup, "
                "properties.contact FROM events WHERE event = 'problem_report' AND properties.kind != 'bug' "
                f"AND timestamp > now() - INTERVAL {int(days)} DAY ORDER BY timestamp LIMIT 500")
    rows = res.get('results') if isinstance(res, dict) else None
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, list) or len(r) != 9:
            continue
        uid, ref, kind, title, message, version, osname, followup, contact = (str(v or '') for v in r)
        out.append({
            'source': 'app-feedback', 'source_id': uid, 'privacy': 'private',
            'kind': {'idea': 'idea', 'question': 'question'}.get(kind, 'question'),
            'title': _cut(title, 300), 'text': _cut(message), 'app_version': version, 'platform': osname,
            'dedupe_key': 'report:' + (ref or uid), 'links': [],
            'extra': {'reply': 'in-app follow-up (address in PostHog)' if contact and followup.lower() == 'true'
                      else ''}})
    return out, []


# ------------------------------------------------------------------ Discord
DISCORD_KINDS = {'bug': 'bug', 'feature': 'idea', 'support': 'question', 'other': 'noise',
                 'unclassified': 'question'}


def collect_discord(path=DISCORD_DB):
    """Items the Discord monitor has already grouped and classified (Opus 5.5). Its own
    reply drafts already reach the PM, so triage adds no Discord reply drafts."""
    db = _ro(path)
    try:
        db.execute('BEGIN')  # read names and submissions from the same snapshot
        names = [r['name'] for r in db.execute('SELECT name FROM names')]
        out, ideas = [], {}
        for it in db.execute('SELECT * FROM items WHERE kind IS NOT NULL ORDER BY first_sort'):
            kind = DISCORD_KINDS.get(it['kind'], 'question')
            cluster = it['cluster_key'] or ''
            if kind == 'idea' and cluster:
                # One case per want cluster; reporters are distinct members, not messages.
                c = ideas.setdefault(cluster, {'items': [], 'senders': set()})
                c['items'].append(it)
                c['senders'].add(it['sender'])
                continue
            out.append({
                'source': 'discord', 'source_id': it['id'], 'privacy': 'private', 'kind': kind,
                'title': it['summary'] or '', 'text': _cut('\n'.join(filter(None, (it['need'], it['text'])))),
                'app_version': cases.extract_version(it['text']), 'platform': cases.extract_platform(it['text']),
                'dedupe_key': 'idea:' + cluster if kind == 'idea' and cluster else 'discord:' + it['id'],
                'links': [],
                'extra': {'answered': bool(it['answered']), 'coverage': it['coverage'] or '',
                          'cluster': it['cluster_title'] or cluster, 'reply': '',
                          'reply_drafted_by': 'frame-discord-monitor' if kind in ('bug', 'question') else ''}})
        for cluster, c in sorted(ideas.items()):
            first = c['items'][0]
            out.append({
                'source': 'discord', 'source_id': 'cluster:' + cluster, 'privacy': 'private', 'kind': 'idea',
                'title': first['cluster_title'] or cluster.replace('_', ' '),
                'text': _cut('\n'.join(f"{i['need'] or i['summary']}\n{i['text']}" for i in c['items'])),
                'app_version': '', 'platform': '', 'dedupe_key': 'idea:' + cluster,
                'reporters': len(c['senders']), 'links': [],
                'extra': {'coverage': first['coverage'] or '', 'cluster': first['cluster_title'] or cluster,
                          'reply': '', 'hash_parts': [len(c['senders'])]}})
        return out, names
    finally:
        db.close()


def collect_discord_bot(path=DISCORD_BOT_DB):
    """Reports filed with the Discord bot's /report and maintainers' "Report as bug".

    Each report is one case. Reporters are pseudonyms (a salted hash), so the Discord account
    never reaches the case store; member names are returned only for the privacy guard.
    """
    db = _ro(path)
    try:
        db.execute('BEGIN')
        names = [r['name'] for r in db.execute('SELECT name FROM names')]
        out = [{'source': 'discord-bot', 'source_id': r['id'], 'privacy': 'private', 'kind': r['kind'],
                'title': r['title'], 'text': _cut(f"{r['title']}\n{r['text']}"),
                'app_version': r['app_version'] or '', 'platform': r['platform'] or '',
                'dedupe_key': r['dedupe_key'], 'links': [],
                'extra': {'reply': '', 'reporter': r['reporter']}}
               for r in db.execute('SELECT * FROM reports ORDER BY created')]
        return out, names
    finally:
        db.close()


# ----------------------------------------------------------------------- X
X_QUERY = r'''
import json, os, sqlite3
db = sqlite3.connect("file:" + os.path.expanduser(%r) + "?mode=ro", uri=True)
rows = db.execute("""SELECT j.cluster_key, coalesce(c.title, ''), j.kind, j.need, j.coverage, j.existing_feature,
  p.author_id, p.handle, coalesce(p.name, ''), p.created_at FROM judgements j JOIN posts p ON p.id = j.post_id
  LEFT JOIN clusters c ON c.key = j.cluster_key WHERE j.relevant = 1 AND j.cluster_key <> ''""").fetchall()
print(json.dumps(rows))
'''


def collect_x(host=X_HOST, path=X_DB, run=subprocess.run):
    """Feature wants the weekly X digest already judged (Opus 5.5), one observation per
    want cluster with its count of distinct posters. Handles stay in memory for the guard."""
    try:
        p = run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', host, 'python3', '-'],
                input=X_QUERY % path, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SourceError(f'X state unreachable: {type(e).__name__}') from None
    if p.returncode:
        raise SourceError(f'X state query exited {p.returncode}')
    try:
        rows = json.loads(p.stdout)
    except ValueError:
        raise SourceError('X state query returned no JSON') from None
    clusters, identities = {}, set()
    for key, title, kind, need, coverage, feature, author, handle, name, created in rows:
        c = clusters.setdefault(key, {'title': title or key.replace('_', ' '), 'needs': [], 'authors': set(),
                                      'kinds': [], 'coverage': coverage, 'feature': feature, 'last': ''})
        c['needs'].append(need)
        c['authors'].add(author)
        c['kinds'].append(kind)
        c['last'] = max(c['last'], created or '')
        identities.update(filter(None, (handle, name)))
    out = []
    for key, c in sorted(clusters.items()):
        questions = c['kinds'].count('question')
        out.append({
            'source': 'x', 'source_id': key, 'privacy': 'private',
            'kind': 'question' if questions > len(c['kinds']) / 2 else 'idea',
            'title': c['title'], 'text': '\n'.join(sorted(set(c['needs']))), 'app_version': '', 'platform': '',
            'dedupe_key': 'idea:' + key, 'reporters': len(c['authors']), 'links': [],
            'extra': {'coverage': c['coverage'], 'existing_feature': c['feature'], 'reply': '',
                      'hash_parts': [len(c['authors'])]}})
    return out, sorted(identities)


# ------------------------------------------------------------------ GitHub
class GitHub:
    """The only GitHub operations triage may perform: read, add labels, open an issue.
    There is deliberately no comment, close, assign or merge method."""

    def __init__(self, repo=cases.REPO, run=subprocess.run):
        self.repo, self.run = repo, run

    def _gh(self, *args, input=None):
        p = self.run(['gh', *args], input=input, capture_output=True, text=True, timeout=180)
        if p.returncode:
            raise SourceError(f"gh {args[0]} {args[1] if len(args) > 1 else ''} exited {p.returncode}: "
                              f"{(p.stderr or '').strip()[-200:]}")
        return p.stdout

    def issues(self, state='open', limit=500):
        out = self._gh('issue', 'list', '--repo', self.repo, '--state', state, '--limit', str(limit), '--json',
                       'number,title,body,labels,author,url,state,createdAt,updatedAt')
        return [{**i, 'labels': [lb['name'] for lb in i.get('labels') or []],
                 'author': (i.get('author') or {}).get('login', ''),
                 'is_bot': bool((i.get('author') or {}).get('is_bot'))} for i in json.loads(out)]

    def prs(self, state='open', limit=100):
        out = self._gh('pr', 'list', '--repo', self.repo, '--state', state, '--limit', str(limit), '--json',
                       'number,title,author,url,isDraft,isCrossRepository,labels,files,additions,deletions,'
                       'mergeable,statusCheckRollup,headRefOid,baseRefName')
        return [{**p, 'labels': [lb['name'] for lb in p.get('labels') or []],
                 'author': (p.get('author') or {}).get('login', ''),
                 'files': [f.get('path', '') for f in p.get('files') or []]} for p in json.loads(out)]

    def releases(self):
        out = self._gh('release', 'list', '--repo', self.repo, '--limit', '100', '--json',
                       'tagName,isDraft,isPrerelease,publishedAt')
        return [r['tagName'] for r in json.loads(out) if not r['isDraft'] and not r['isPrerelease']]

    def labels(self):
        out = self._gh('label', 'list', '--repo', self.repo, '--limit', '300', '--json', 'name')
        return {lb['name'] for lb in json.loads(out)}

    def create_label(self, name, color, description):
        self._gh('label', 'create', name, '--repo', self.repo, '--color', color, '--description', description)

    def add_labels(self, number, labels, remove=()):
        args = ['issue', 'edit', str(int(number)), '--repo', self.repo]
        if labels:
            args += ['--add-label', ','.join(labels)]
        if remove:
            args += ['--remove-label', ','.join(remove)]
        self._gh(*args)

    def find_case_issue(self, cid):
        """An issue triage itself opened for this case: written by the owner account, not
        through the website form (whose marker line always comes first), ending in our line."""
        out = self._gh('issue', 'list', '--repo', self.repo, '--state', 'all', '--search', f'"{cid}" in:body',
                       '--json', 'number,body,author')
        for i in json.loads(out):
            body = (i.get('body') or '').rstrip()
            if ((i.get('author') or {}).get('login') == cases.OWNER and not is_feedback_form(i)
                    and body.splitlines()[-1:] and body.splitlines()[-1].startswith('Opened by intake triage')
                    and body.endswith(f'Case `{cid}`.')):
                return i['number']
        return None

    def create_issue(self, title, body, labels):
        url = self._gh('issue', 'create', '--repo', self.repo, '--title', title, '--body-file', '-',
                       '--label', ','.join(labels), input=body).strip().splitlines()[-1]
        m = re.search(r'/issues/(\d+)$', url)
        if not m:
            raise SourceError('gh issue create returned no issue URL')
        return int(m.group(1))


def is_feedback_form(issue):
    return (issue.get('body') or '').lstrip().startswith(FEEDBACK_MARK)


def collect_issues(issues, owner=cases.OWNER):
    """Open issues from outside the maintainer: outsiders' own issues (including the
    gate's `untriaged` ones) and website feedback-form issues (filed by the form's token
    under the owner's account). The maintainer's own planning issues are not triaged."""
    out, identities = [], set()
    for i in issues:
        if i.get('state', 'OPEN').upper() != 'OPEN' or i.get('is_bot'):
            continue
        form = is_feedback_form(i)
        if i['author'] == owner and not form:
            continue
        body = i.get('body') or ''
        if form:
            m = FEEDBACK_USER.search(body)
            if m:
                identities.add(m.group(1))
        else:
            identities.add(i['author'])
        labels = set(i['labels'])
        kind = ('bug' if 'bug' in labels else 'idea' if 'enhancement' in labels
                else 'question' if 'question' in labels else 'bug')
        text = f"{i['title']}\n\n{body}"
        out.append({
            'source': 'feedback-form' if form else 'github-issue', 'source_id': str(i['number']),
            'privacy': 'public', 'kind': kind, 'title': i['title'], 'text': _cut(body),
            'app_version': cases.extract_version(text), 'platform': cases.extract_platform(text),
            'dedupe_key': f"gh:{i['number']}", 'links': [i['url']],
            'extra': {'number': i['number'], 'labels': sorted(labels), 'untriaged': 'untriaged' in labels,
                      'reply': f"comment on #{i['number']}"}})
    return out, sorted(identities)


def check_state(rollup):
    states = [(c.get('conclusion') or c.get('state') or c.get('status') or '').upper() for c in rollup or []]
    if not states:
        return 'none'
    if any(s in ('FAILURE', 'ERROR', 'TIMED_OUT', 'CANCELLED', 'ACTION_REQUIRED') for s in states):
        return 'failing'
    if all(s in ('SUCCESS', 'NEUTRAL', 'SKIPPED') for s in states):
        return 'passing'
    return 'pending'


def collect_prs(prs, owner=cases.OWNER):
    """Outside contributors' open PRs: classified and summarised by code, never fixed,
    labelled or merged by automation."""
    out, identities = [], set()
    for p in prs:
        if p['author'] == owner and not p.get('isCrossRepository'):
            continue
        identities.add(p['author'])
        title = p['title']
        kind = 'bug' if re.match(r'(?i)\s*(fix|bug|hotfix)\b', title) else 'idea'
        area = cases.route_for_paths(p['files'])
        routes = sorted({a for a in (cases.route_for_paths([f]) for f in p['files']) if a})
        out.append({
            'source': 'github-pr', 'source_id': str(p['number']), 'privacy': 'public', 'kind': kind,
            'title': title, 'text': '', 'app_version': '', 'platform': '', 'dedupe_key': f"pr:{p['number']}",
            'links': [p['url']],
            'extra': {'number': p['number'], 'files': len(p['files']), 'additions': p.get('additions', 0),
                      'deletions': p.get('deletions', 0), 'area': area or '', 'routes': routes,
                      'risky': any(cases.ROUTES[a][1] for a in routes), 'draft': bool(p.get('isDraft')),
                      'checks': check_state(p.get('statusCheckRollup')), 'mergeable': p.get('mergeable', ''),
                      'base': p.get('baseRefName', ''), 'hash_parts': [p.get('headRefOid', '')]}})
    return out, sorted(identities)
