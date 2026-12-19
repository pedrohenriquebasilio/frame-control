#!/usr/bin/env python3
"""Frame Control Discord bot: /ask, /report, release posts and maintainer handoff.

Runs on lxso2 as frame-discord-bot.service. The token is read into memory from 1Password via
op-agent on lxso1 at start and never written anywhere. No privileged intents. See
docs/discord-bot.md for the trust model and operations.
"""
import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import discord
from discord import app_commands

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discord_bot_core as core  # noqa: E402
import intake_triage  # noqa: E402

log = logging.getLogger('frame-discord-bot')
CONFIG_FILE = Path.home() / '.config/frame-discord-bot/config.json'
DEFAULTS = {
    'guild_id': 1580157673855262783,
    # Channels (by name) where the bot answers and takes reports. Start with the private test
    # channel; add 'help' etc. after the test run.
    'channels': ['bot-test'],
    'releases_channel': 'releases',
    'post_releases': False,           # flip on after the test run
    'release_poll_seconds': 600,
    'maintainer_ids': [],             # extra to the server owner and Manage Server holders
    'repo_dir': str(Path(__file__).resolve().parent.parent),
    'state_dir': str(core.STATE_DIR),
    'token_op_ref': '',               # op://Agents/<item-id>/credential
    'op_host': 'lxso1',
    'model': 'claude-sonnet-5-5',
    'effort': 'low',
    'model_url': 'https://lxso2.tail4e5636.ts.net:8443/v1/responses',
    'model_key_file': '~/.config/cliproxyapi/local/client-key',
    'daily_model_cap': 300,
    'pm_thread': '',                  # empty: read from intake triage's config
}


def load_config(path=CONFIG_FILE):
    cfg = dict(DEFAULTS)
    if Path(path).exists():
        cfg.update(json.loads(Path(path).read_text()))
    if not cfg['pm_thread']:
        cfg['pm_thread'] = intake_triage.load_config().get('pm_thread', '')
    cfg['maintainer_ids'] = {int(i) for i in cfg['maintainer_ids']}
    return cfg


def read_token(cfg):
    if os.environ.get('FRAME_DISCORD_BOT_TOKEN'):   # local testing only
        return os.environ['FRAME_DISCORD_BOT_TOKEN']
    ref = cfg['token_op_ref']
    if not ref.startswith('op://') or "'" in ref:
        raise SystemExit('token_op_ref is not set in the config')
    p = subprocess.run(['ssh', '-n', '-o', 'BatchMode=yes', cfg['op_host'], f"/usr/local/bin/op-agent read '{ref}'"],
                       capture_output=True, text=True, timeout=60)
    token = p.stdout.strip()
    if p.returncode or not token:
        raise SystemExit(f'op-agent read failed (exit {p.returncode})')
    return token


NO_MENTIONS = discord.AllowedMentions.none()


class Bot(discord.Client):
    def __init__(self, cfg):
        super().__init__(intents=discord.Intents.default())   # guilds etc.; no message content
        self.cfg = cfg
        self.tree = app_commands.CommandTree(self)
        self.guild_obj = discord.Object(id=int(cfg['guild_id']))
        self.store = core.Store(cfg['state_dir'])
        self.limits = core.RateLimiter(core.DEFAULT_LIMITS)
        self.answerer, self.vocab, self.tasks = None, frozenset(), set()
        self.issues, self.issues_at = [], 0.0
        register(self)

    def load_knowledge(self):
        chunks = core.load_corpus(self.cfg['repo_dir']) + core.compat_summary()
        judge = intake_triage.Judge(self.cfg['model'], self.cfg['effort'], self.cfg['model_url'],
                                    self.cfg['model_key_file'], timeout=90)

        def capped(*a, **k):
            if not self.store.take_model_call(self.cfg['daily_model_cap']):
                raise RuntimeError('daily model cap reached')
            return judge(*a, **k)
        self.answerer = core.Answerer(core.Index(chunks), capped)
        self.vocab = frozenset(self.answerer.index.idf)
        log.info('knowledge loaded: %d passages', len(chunks))

    async def setup_hook(self):
        await asyncio.to_thread(self.load_knowledge)
        self.tree.copy_global_to(guild=self.guild_obj)
        synced = await self.tree.sync(guild=self.guild_obj)
        log.info('synced %d commands to the guild', len(synced))
        task = self.loop.create_task(self.release_loop())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def on_ready(self):
        log.info('connected as %s to %d guild(s)', self.user, len(self.guilds))

    # ---- policy
    def is_maintainer(self, inter):
        u, g = inter.user, inter.guild
        if g is None or g.id != int(self.cfg['guild_id']):
            return False
        return (u.id == g.owner_id or u.id in self.cfg['maintainer_ids']
                or bool(getattr(getattr(u, 'guild_permissions', None), 'manage_guild', False)))

    def channel_ok(self, inter):
        """Allowed channels by name; a thread counts only through its parent, because any
        member can name a thread."""
        if inter.guild is None or inter.guild.id != int(self.cfg['guild_id']):
            return False
        ch = inter.channel
        if isinstance(ch, discord.Thread):
            ch = ch.parent
        return isinstance(ch, discord.TextChannel) and ch.name in self.cfg['channels']

    async def refuse_channel(self, inter):
        where = ', '.join('#' + c for c in self.cfg['channels'])
        await inter.response.send_message(f'I only work in {where} for now.', ephemeral=True)

    async def refuse_rate(self, inter, wait):
        await inter.response.send_message(f'Slow down a little: try again in {wait} s.', ephemeral=True)

    async def open_issues(self):
        loop_now = self.loop.time()
        if loop_now - self.issues_at > 900:
            try:
                self.issues = await asyncio.to_thread(core.open_issues)
                self.issues_at = loop_now
            except Exception as e:  # noqa: BLE001 - hints are optional
                log.warning('open issues unavailable: %s', type(e).__name__)
        return self.issues

    async def file_report(self, inter, kind, title, text, reporter, names):
        await inter.response.defer(ephemeral=True, thinking=True)   # the issue lookup can take seconds
        try:
            rid, new = await asyncio.to_thread(self.store.add_report, kind, title, text, reporter.id, inter.user.id,
                                               names, self.vocab)
        except ValueError:
            await inter.followup.send('Please add a short title and a few words about what happened.',
                                      ephemeral=True)
            return
        related = core.related_issues(await self.open_issues(), title, text)
        lines = [f'Thanks, that is logged ({rid}).' if new else f'You already sent this one ({rid}).',
                 'A maintainer reviews it. If it is new, it becomes a public GitHub issue without your name.']
        if related:
            lines.append('These open issues look similar; add details there if one matches:')
            lines += [f'• [#{i["number"]} {i["title"][:80]}](<{i["url"]}>)' for i in related]
        await inter.followup.send('\n'.join(lines), ephemeral=True, allowed_mentions=NO_MENTIONS,
                                  suppress_embeds=True)
        log.info('report %s kind=%s new=%s', rid, kind, new)

    async def release_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                if self.cfg['post_releases']:
                    await self.post_releases()
            except Exception as e:  # noqa: BLE001 - try again next poll
                log.warning('release check failed: %s', type(e).__name__)
            await asyncio.sleep(int(self.cfg['release_poll_seconds']))

    async def post_releases(self):
        guild = self.get_guild(int(self.cfg['guild_id']))
        ch = guild and discord.utils.get(guild.text_channels, name=self.cfg['releases_channel'])
        if not ch:
            log.warning('releases channel not found')
            return
        for rel in await asyncio.to_thread(core.new_releases, self.store):
            await ch.send(core.release_message(rel), allowed_mentions=NO_MENTIONS, suppress_embeds=True)
            self.store.mark_release(rel['tag_name'])
            log.info('posted release %s', rel['tag_name'])


class ReportModal(discord.ui.Modal):
    def __init__(self, bot, kind, reporter=None, prefill=''):
        super().__init__(title={'bug': 'Report a bug', 'idea': 'Suggest an idea',
                                'question': 'Ask the maintainers'}[kind])
        self.bot, self.kind, self.reporter = bot, kind, reporter
        self.short = discord.ui.TextInput(label='Title', max_length=core.REPORT_TITLE_MAX,
                                          placeholder='Short summary')
        self.body = discord.ui.TextInput(
            label='Details', style=discord.TextStyle.paragraph, max_length=core.REPORT_TEXT_MAX,
            default=prefill[:core.REPORT_TEXT_MAX] or None,
            placeholder='What happened, what you expected, steps. Frame Control version and OS help a lot.')
        self.add_item(self.short)
        self.add_item(self.body)

    async def on_submit(self, inter):
        reporter = self.reporter or inter.user
        names = {getattr(reporter, a, '') for a in ('name', 'global_name', 'display_name', 'nick')}
        await self.bot.file_report(inter, self.kind, self.short.value, self.body.value, reporter, names)


class HandoffModal(discord.ui.Modal, title='Send to the PM thread'):
    note = discord.ui.TextInput(label='Your note for the PM', style=discord.TextStyle.paragraph, max_length=300,
                                required=False)

    def __init__(self, bot, message):
        super().__init__()
        self.bot, self.message = bot, message

    async def on_submit(self, inter):
        await inter.response.defer(ephemeral=True, thinking=True)   # t3 thread send can take seconds
        text = core.handoff_message(self.message.content, self.message.jump_url, self.note.value)
        try:
            await asyncio.to_thread(intake_triage.notify_pm, self.bot.cfg['pm_thread'], text)
        except Exception as e:  # noqa: BLE001
            await inter.followup.send(f'Handoff failed ({type(e).__name__}).', ephemeral=True)
            return
        await inter.followup.send('Sent to the PM thread.', ephemeral=True)
        log.info('handoff sent')


def register(bot):
    tree = bot.tree

    @tree.command(name='ask', description='Ask a question about Frame Control; answers come from the docs')
    @app_commands.describe(question='Your question')
    async def ask(inter: discord.Interaction, question: app_commands.Range[str, 3, core.QUESTION_MAX]):
        if not bot.channel_ok(inter):
            return await bot.refuse_channel(inter)
        wait = bot.limits.check('ask', inter.user.id)
        if wait:
            return await bot.refuse_rate(inter, wait)
        await inter.response.defer(thinking=True)
        try:
            text, _ = await asyncio.to_thread(bot.answerer.answer, question)
        except Exception as e:  # noqa: BLE001 - never leave "thinking…" hanging
            log.warning('ask failed: %s', type(e).__name__)
            text = 'Something went wrong on my side. Please try again in a minute.'
        quoted = core.clean_answer(question, 200).replace('\n', ' ')
        await inter.followup.send(f'> {quoted}\n{text}', allowed_mentions=NO_MENTIONS, suppress_embeds=True)

    @tree.command(name='report', description='Report a bug, suggest an idea or ask the maintainers')
    @app_commands.choices(kind=[app_commands.Choice(name='Bug', value='bug'),
                                app_commands.Choice(name='Idea or feature request', value='idea'),
                                app_commands.Choice(name='Question for the maintainers', value='question')])
    async def report(inter: discord.Interaction, kind: app_commands.Choice[str]):
        if not bot.channel_ok(inter):
            return await bot.refuse_channel(inter)
        wait = bot.limits.check('report', inter.user.id)
        if wait:
            return await bot.refuse_rate(inter, wait)
        await inter.response.send_modal(ReportModal(bot, kind.value))

    @tree.context_menu(name='Report as bug')
    @app_commands.default_permissions(manage_guild=True)
    async def report_message(inter: discord.Interaction, message: discord.Message):
        if not bot.is_maintainer(inter):
            return await inter.response.send_message('Maintainers only.', ephemeral=True)
        await inter.response.send_modal(ReportModal(bot, 'bug', reporter=message.author, prefill=message.content))

    @tree.context_menu(name='Send to PM thread')
    @app_commands.default_permissions(manage_guild=True)
    async def handoff(inter: discord.Interaction, message: discord.Message):
        if not bot.is_maintainer(inter):
            return await inter.response.send_message('Maintainers only.', ephemeral=True)
        if not bot.cfg['pm_thread']:
            return await inter.response.send_message('No PM thread is configured.', ephemeral=True)
        wait = bot.limits.check('handoff', inter.user.id)
        if wait:
            return await bot.refuse_rate(inter, wait)
        await inter.response.send_modal(HandoffModal(bot, message))

    @tree.command(name='framebot-status', description='Maintainers: bot health')
    @app_commands.default_permissions(manage_guild=True)
    async def status(inter: discord.Interaction):
        if not bot.is_maintainer(inter):
            return await inter.response.send_message('Maintainers only.', ephemeral=True)
        st = await asyncio.to_thread(bot.store.stats)
        await inter.response.send_message(
            f'Passages: {len(bot.answerer.index.docs)} · model calls today: {st["model_calls"]}/'
            f'{bot.cfg["daily_model_cap"]} · reports stored: {st["reports"]} · release posts: '
            f'{"on" if bot.cfg["post_releases"] else "off"} (last {st["last_release"] or "none"}) · '
            f'channels: {", ".join(bot.cfg["channels"])}', ephemeral=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--ask', help='answer one question locally and exit (no Discord)')
    ap.add_argument('--no-model', action='store_true', help='with --ask: links only')
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    logging.getLogger('discord').setLevel(logging.WARNING)
    cfg = load_config()
    if args.ask:
        chunks = core.load_corpus(cfg['repo_dir']) + core.compat_summary()
        judge = None if args.no_model else intake_triage.Judge(cfg['model'], cfg['effort'], cfg['model_url'],
                                                               cfg['model_key_file'], timeout=90)
        print(core.Answerer(core.Index(chunks), judge).answer(args.ask)[0])
        return 0
    Bot(cfg).run(read_token(cfg), log_handler=None)
    return 0


if __name__ == '__main__':
    sys.exit(main())
