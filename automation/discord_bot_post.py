#!/usr/bin/env python3
"""Post one approved reply in the Frame Control server as the bot, never as Alex.

Used by the Discord monitor's `post` command and by the PM. Reads one JSON object on stdin:

  {"text": "...", "message_id": "<id>", "channel_id": "<id>"}                     reply to a known message
  {"text": "...", "channel_id": "<id>", "author_id": "<id>", "timestamp": "<ISO>"} find it by author and time

Without --approved it only finds the target and prints the plan. With it, it sends once, never retries,
reads the message back and prints {"status": "sent", "message_id": ...}. Exit 2: refused, nothing sent.
Exit 1: the send failed or could not be confirmed; read the channel before doing anything else.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discord_bot_core as core  # noqa: E402

API = 'https://discord.com/api/v10'
CONFIG_FILE = Path.home() / '.config/frame-discord-bot/config.json'
EPOCH_MS = 1420070400000
LIMIT = 2000
TOLERANCE_MS = 1500      # the bridge may round the message time


class Refused(RuntimeError):
    """Nothing was sent."""


class Api:
    def __init__(self, token):
        self.token = token

    def __call__(self, method, path, body=None):
        req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={'Authorization': 'Bot ' + self.token, 'Content-Type': 'application/json',
                                              'User-Agent': 'DiscordBot (https://github.com/saphid/frame-control, 1)'})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)


def read(api, path, what):
    try:
        return api('GET', path)
    except urllib.error.HTTPError as e:
        raise Refused(f'{what}: Discord answered {e.code}') from None
    except (OSError, ValueError) as e:
        raise Refused(f'{what}: {type(e).__name__}') from None


def created_ms(message_id):
    return (int(message_id) >> 22) + EPOCH_MS


def find_target(api, channel, author, timestamp):
    """The one message by this author at this time. The bot sees ids and times without message text."""
    at = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    if at.tzinfo is None:
        raise Refused('timestamp needs a timezone')
    ms = int(at.timestamp() * 1000)
    near = read(api, f'/channels/{channel}/messages?limit=50&around={(ms - EPOCH_MS) << 22}', 'finding the message')
    hits = [m for m in near if m['author']['id'] == str(author) and abs(created_ms(m['id']) - ms) <= TOLERANCE_MS]
    if len(hits) != 1:
        raise Refused(f'{len(hits)} messages match that author and time; pass message_id instead')
    return hits[0]['id']


def post(api, cfg, req, approved=False):
    text = str(req.get('text') or '').strip()
    if not text or len(text) > LIMIT:
        raise Refused(f'the reply must be 1 to {LIMIT} characters')
    try:
        channel = core.snowflake(req.get('channel_id'), 'channel_id')
        if req.get('message_id'):
            target = str(core.snowflake(req['message_id'], 'message_id'))
        else:
            target = find_target(api, channel, core.snowflake(req.get('author_id'), 'author_id'),
                                 str(req.get('timestamp') or ''))
    except ValueError as e:
        raise Refused(str(e)) from None
    if read(api, '/applications/@me', 'checking the bot').get('id') != str(cfg['application_id']):
        raise Refused('the token is not for the configured application')
    if read(api, f'/channels/{channel}', 'checking the channel').get('guild_id') != str(cfg['guild_id']):
        raise Refused('that channel is not in the configured server')
    me = read(api, '/users/@me', 'checking the bot')['id']
    read(api, f'/channels/{channel}/messages/{target}', 'checking the message')
    plan = {'channel_id': str(channel), 'reply_to': target, 'text': text}
    if not approved:
        return {'status': 'dry-run', **plan}
    # Discord drops a second message with the same nonce for a few minutes.
    nonce = hashlib.sha256(f'{target}:{text}'.encode()).hexdigest()[:24]
    sent = api('POST', f'/channels/{channel}/messages', {
        'content': text, 'nonce': nonce, 'enforce_nonce': True, 'flags': 4,     # 4: no link previews
        'allowed_mentions': {'parse': [], 'replied_user': False},
        'message_reference': {'message_id': target, 'channel_id': str(channel), 'fail_if_not_exists': True}})
    back = api('GET', f'/channels/{channel}/messages/{sent["id"]}')
    ok = back['author']['id'] == me and (back.get('message_reference') or {}).get('message_id') == target
    return {'status': 'sent' if ok else 'unverified', **plan, 'message_id': sent['id']}


def main(argv=None, stdin=sys.stdin, api=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--approved', action='store_true', help='send it; without this nothing is posted')
    ap.add_argument('--config', default=str(CONFIG_FILE))
    args = ap.parse_args(argv)
    try:
        cfg = core.validate_ids(json.loads(Path(args.config).read_text()))
        req = json.load(stdin)
        if not isinstance(req, dict):
            raise Refused('expected one JSON object')
        api = api or Api(core.read_token(cfg))
    except (OSError, ValueError, Refused, subprocess.SubprocessError, SystemExit) as e:
        print(f'refused: {e}', file=sys.stderr)
        return 2
    try:
        out = post(api, cfg, req, approved=args.approved)
    except Refused as e:
        print(f'refused: {e}', file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - after the send started: never retried
        code = f' {e.code}' if isinstance(e, urllib.error.HTTPError) else ''
        print(f'outcome unknown ({type(e).__name__}{code}): read the channel before trying again', file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out['status'] != 'unverified' else 1


if __name__ == '__main__':
    sys.exit(main())
