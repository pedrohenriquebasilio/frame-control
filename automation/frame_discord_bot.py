#!/usr/bin/env python3
"""Frame Control Discord bot: answers mentions, /ask, /report, release posts, owner-only PM requests.

Runs on lxso2 as frame-discord-bot.service. The token is read into memory from 1Password via
op-agent on lxso1 at start and never written anywhere. The Message Content
intent is only for noticing a typed "@frame"; other messages are dropped unread by the model. See
docs/discord-bot.md for the trust model and operations.
"""
import argparse
import asyncio
import json
import logging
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
    # The only privileged identity: exact ids, all required. Nothing else (server owner, roles,
    # Manage Server, names) grants anything. Startup checks the app and guild before syncing.
    'application_id': None,
    'guild_id': 1580157673855262783,
    'owner_user_id': None,
    # Channels (by name) where the bot answers mentions and commands and takes reports. Start with the private test
    # channel; add 'help' etc. after the test run.
    'channels': ['bot-test'],
    'releases_channel_id': None,      # exact #releases announcement channel, never selected by name
    'post_releases': False,
    'release_poll_seconds': 600,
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


def load_config(path=CONFIG_FILE, *, offline=False):
    cfg = dict(DEFAULTS)
    if Path(path).exists():
        cfg.update(json.loads(Path(path).read_text()))
    if offline:
        return cfg
    if not cfg['pm_thread']:
        cfg['pm_thread'] = intake_triage.load_config().get('pm_thread', '')
    try:
        return core.validate_ids(cfg)
    except core.ConfigError as e:
        raise SystemExit(f'config refused: {e}') from None


NO_MENTIONS = discord.AllowedMentions.none()
OWNER_ONLY = 'Only the bot owner can use this.'


class StartupRefused(RuntimeError):
    """The token belongs to another app, or the bot is not in the configured guild."""


class Bot(discord.Client):
    def __init__(self, cfg):
        # Without message_content Discord blanks the text of "@frame hi" typed by hand, because only
        # a mention picked from its list counts. on_message drops everything not addressed to the bot.
        super().__init__(intents=discord.Intents(guilds=True, guild_messages=True, message_content=True),
                         activity=discord.CustomActivity(name='Mention me with a question'))
        self.cfg = cfg
        self.tree = app_commands.CommandTree(self)
        self.guild_obj = discord.Object(id=int(cfg['guild_id']))
        self.store = core.Store(cfg['state_dir'])
        self.limits = core.RateLimiter(core.DEFAULT_LIMITS)
        self.answerer, self.talk, self.vocab, self.tasks = None, None, frozenset(), set()
        self.owner_verified = False   # set only by verify_identity(); privileged paths fail closed until then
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
        self.talk = core.Conversation(self.answerer.index, capped)
        self.vocab = frozenset(self.answerer.index.idf)
        log.info('knowledge loaded: %d passages', len(chunks))

    async def verify_identity(self):
        """Before any command sync: the token must be the configured application and the bot must
        be in the configured guild. The owner must be a member of that guild, or every privileged
        path stays closed."""
        self.owner_verified = False
        app = await self.application_info()
        if app.id != self.cfg['application_id'] or self.application_id != self.cfg['application_id']:
            raise StartupRefused('token is not for the configured application_id')
        try:
            guild = await self.fetch_guild(self.cfg['guild_id'])
        except discord.HTTPException:
            raise StartupRefused('bot is not in the configured guild_id') from None
        if guild.id != self.cfg['guild_id']:
            raise StartupRefused('guild id mismatch')
        try:
            member = await guild.fetch_member(self.cfg['owner_user_id'])
            self.owner_verified = member.id == self.cfg['owner_user_id'] and not member.bot
        except discord.HTTPException:
            self.owner_verified = False
        log.info('identity checked: app and guild match; owner %s',
                 'verified' if self.owner_verified else 'NOT verified, privileged commands closed')

    async def setup_hook(self):
        await self.verify_identity()
        await asyncio.to_thread(self.load_knowledge)
        self.add_view(ReportView(self))   # buttons on older replies keep working after a restart
        self.tree.copy_global_to(guild=self.guild_obj)
        synced = await self.tree.sync(guild=self.guild_obj)
        log.info('synced %d commands to the guild', len(synced))
        task = asyncio.create_task(self.release_loop())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def on_ready(self):
        log.info('connected as %s to %d guild(s)', self.user, len(self.guilds))

    # ---- policy
    def is_owner(self, inter):
        """Checked at every privileged command and again when its form is submitted."""
        return core.owner_allowed(self.cfg, inter.guild_id, getattr(inter.user, 'id', None),
                                  inter.application_id, self.owner_verified)

    async def refuse_owner(self, inter):
        log.warning('privileged path refused')
        if inter.response.is_done():
            await inter.followup.send(OWNER_ONLY, ephemeral=True)
        else:
            await inter.response.send_message(OWNER_ONLY, ephemeral=True)

    def channel_ok(self, inter):
        """Allowed channels by name; a thread counts only through its parent, because any
        member can name a thread."""
        if (inter.application_id != self.cfg['application_id'] or inter.guild is None
                or inter.guild.id != self.cfg['guild_id']):
            return False
        return self.listed(inter.channel)

    def listed(self, ch):
        if isinstance(ch, discord.Thread):
            ch = ch.parent
        return isinstance(ch, discord.TextChannel) and ch.name in self.cfg['channels']

    async def refuse_channel(self, inter):
        where = ', '.join('#' + c for c in self.cfg['channels'])
        await inter.response.send_message(f'I only work in {where} for now.', ephemeral=True)

    async def refuse_rate(self, inter, wait):
        await inter.response.send_message(f'Slow down a little: try again in {wait} s.', ephemeral=True)

    # ---- conversation
    async def on_message(self, message):
        """Someone mentioned the bot or replied to it. Everything else is ignored."""
        if (message.author.bot or message.webhook_id or message.guild is None
                or message.guild.id != self.cfg['guild_id'] or self.talk is None or self.user is None
                or message.type not in (discord.MessageType.default, discord.MessageType.reply)
                or not (self.user.id in [u.id for u in message.mentions] or core.typed_name(message.content))):
            return
        # The same exact-id check as every owner command.
        owner = core.owner_allowed(self.cfg, message.guild.id, message.author.id, self.application_id,
                                   self.owner_verified)
        if not owner and not self.listed(message.channel):
            return
        wait = self.limits.check('owner-chat' if owner else 'chat', message.author.id)
        if wait:
            if not self.limits.check('slow', message.author.id):
                await self.say(message, f'Slow down a little: try again in {wait} s.')
            return
        try:
            async with message.channel.typing():
                await self.converse(message, owner)
        except Exception as e:  # noqa: BLE001 - one bad message never stops the bot
            log.warning('reply failed: %s', type(e).__name__)
            try:
                await self.say(message, 'Something went wrong on my side. Please try again in a minute.')
            except discord.HTTPException:
                pass

    async def say(self, message, text, **kw):
        await message.reply(text[:2000], mention_author=False, allowed_mentions=NO_MENTIONS, suppress_embeds=True, **kw)

    async def replied_to(self, message):
        """The message this one replies to, or None."""
        ref = message.reference
        if ref is None or ref.message_id is None or ref.channel_id != message.channel.id:
            return None
        if isinstance(ref.resolved, discord.Message):
            return ref.resolved
        try:
            return await message.channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return None

    async def converse(self, message, owner):
        text = core.strip_self(message.content, self.user.id)
        usable = [a for a in message.attachments
                  if a.content_type in core.IMAGE_TYPES and a.size <= core.IMAGE_MAX_BYTES]
        images = [core.data_url(a.content_type, await a.read()) for a in usable[:core.IMAGE_MAX_COUNT]]
        parent = await self.replied_to(message)
        if not text and not images:
            if parent is not None and parent.author.id != self.user.id:
                return await self.say(message, "I only answer what's written to me. Mention me with the question and "
                                               'I will look it up.')
            if message.attachments:
                return await self.say(message, 'I can only read PNG, JPEG, WebP or GIF images up to 5 MB. '
                                               'Tell me in words what is going on?')
            return await self.say(message, 'Hi! Mention me with a question about Frame Control, attach a screenshot '
                                           'if it helps, or use `/report` to send a bug or an idea.')
        earlier = []
        if parent is not None and parent.author.id == self.user.id:
            before = await self.replied_to(parent)
            if before is not None:
                earlier.append(core.strip_self(before.content, self.user.id))
            earlier.append(parent.content)
        out = await asyncio.to_thread(self.talk.reply, text, earlier, images)
        if owner and out['kind'] in ('request', 'idea'):
            return await self.owner_request(message, parent, text, out['title'])
        buttons = {'view': ReportView(self)} if out['kind'] in ('problem', 'idea', 'request', 'unknown') else {}
        await self.say(message, out['text'], **buttons)
        log.info('replied kind=%s images=%d', out['kind'], len(images))

    async def owner_request(self, message, parent, text, title):
        """The owner's own words go to the PM thread. That is all the bot does with them."""
        title = title or text[:80]
        rid = core.owner_request_id(title)
        about = parent if parent is not None and parent.author.id not in (self.user.id, message.author.id) else None
        if message.attachments:
            text += f'\n[{len(message.attachments)} attachment(s) on the Discord message]'
        sent = await self.send_pm(core.owner_chat_message(text, message.jump_url, rid,
                                                          about.jump_url if about else '',
                                                          about.content if about else ''))
        await asyncio.to_thread(self.store.log_owner_request, 'chat', title, sent, rid)
        await self.say(message, f'Passed to the project manager ({rid}).' if sent else
                       f"I couldn't reach the project manager ({rid}), so nothing was sent. Please try again later.")
        log.info('owner request %s sent=%s', rid, sent)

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
                 'The maintainer reviews it. If it is new, it becomes a public GitHub issue without your name.']
        if related:
            lines.append('These open issues look similar; add details there if one matches:')
            lines += [f'• [#{i["number"]} {i["title"][:80]}](<{i["url"]}>)' for i in related]
        await inter.followup.send('\n'.join(lines), ephemeral=True, allowed_mentions=NO_MENTIONS,
                                  suppress_embeds=True)
        log.info('report %s kind=%s new=%s', rid, kind, new)

    async def send_pm(self, text):
        if not self.cfg['pm_thread']:
            log.warning('no PM thread configured')
            return False
        try:
            await asyncio.to_thread(intake_triage.notify_pm, self.cfg['pm_thread'], text)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning('PM send failed: %s', type(e).__name__)
            return False

    async def release_loop(self):
        await self.wait_until_ready()
        if not self.cfg['post_releases']:
            self.store.pause_releases()
            return
        while not self.is_closed():
            try:
                await self.post_releases()
            except Exception as e:  # noqa: BLE001 - try again next poll
                log.warning('release check failed: %s', type(e).__name__)
            await asyncio.sleep(int(self.cfg['release_poll_seconds']))

    def release_channel(self):
        if self.cfg['post_releases'] is not True:
            return None
        guild = self.get_guild(self.cfg['guild_id'])
        if not guild or not guild.me:
            return None
        ch = guild.get_channel(self.cfg['releases_channel_id'])
        if not isinstance(ch, discord.TextChannel) or ch.name != 'releases' or not ch.is_news():
            return None
        perms = ch.permissions_for(guild.me)
        return ch if perms.view_channel and perms.send_messages else None

    async def post_releases(self):
        ch = self.release_channel()
        if not ch:
            self.store.pause_releases()
            log.warning('configured #releases channel unavailable or not writable')
            return
        pending = await asyncio.to_thread(core.new_releases, self.store)
        log.info('checked public releases for #releases: %d new', len(pending))
        for rel in pending:
            tag, message = rel['tag_name'], core.release_message(rel)
            if not self.store.claim_release(tag):
                continue
            try:
                await ch.send(message, nonce=tag, allowed_mentions=NO_MENTIONS, suppress_embeds=True)
            except Exception:
                log.error('release %s delivery unconfirmed; check the channel before any retry', tag)
                raise
            self.store.mark_release(tag)
            log.info('posted release %s', tag)


class ReportView(discord.ui.View):
    """Under a reply the docs couldn't settle: opens the same form as /report."""

    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    async def open(self, inter, kind):
        if not self.bot.channel_ok(inter):
            return await self.bot.refuse_channel(inter)
        wait = self.bot.limits.check('report', inter.user.id)
        if wait:
            return await self.bot.refuse_rate(inter, wait)
        # Only the person who wrote the message gets it prefilled.
        ref = inter.message.reference if inter.message else None
        asked = (ref.cached_message or ref.resolved) if ref else None
        mine = isinstance(asked, discord.Message) and asked.author.id == inter.user.id
        prefill = core.strip_self(asked.content, self.bot.user.id) if mine else ''
        await inter.response.send_modal(ReportModal(self.bot, kind, prefill=prefill))

    @discord.ui.button(label='Report a bug', custom_id='frame-control:report:bug', style=discord.ButtonStyle.secondary)
    async def bug(self, inter, _button):
        await self.open(inter, 'bug')

    @discord.ui.button(label='Suggest an idea', custom_id='frame-control:report:idea',
                       style=discord.ButtonStyle.secondary)
    async def idea(self, inter, _button):
        await self.open(inter, 'idea')

    @discord.ui.button(label='Ask the maintainer', custom_id='frame-control:report:question',
                       style=discord.ButtonStyle.secondary)
    async def question(self, inter, _button):
        await self.open(inter, 'question')


class ReportModal(discord.ui.Modal):
    def __init__(self, bot, kind, reporter=None, prefill='', owner_only=False):
        super().__init__(title={'bug': 'Report a bug', 'idea': 'Suggest an idea',
                                'question': 'Ask the maintainers'}[kind])
        self.bot, self.kind, self.reporter, self.owner_only = bot, kind, reporter, owner_only
        self.short = discord.ui.TextInput(label='Title', max_length=core.REPORT_TITLE_MAX,
                                          placeholder='Short summary')
        self.body = discord.ui.TextInput(
            label='Details', style=discord.TextStyle.paragraph, max_length=core.REPORT_TEXT_MAX,
            default=prefill[:core.REPORT_TEXT_MAX] or None,
            placeholder='What happened, what you expected, steps. Frame Control version and OS help a lot.')
        self.add_item(self.short)
        self.add_item(self.body)

    async def on_submit(self, inter):
        if self.owner_only and not self.bot.is_owner(inter):
            return await self.bot.refuse_owner(inter)
        if not self.owner_only and not self.bot.channel_ok(inter):
            return await self.bot.refuse_channel(inter)
        reporter = self.reporter or inter.user
        names = {getattr(reporter, a, '') for a in ('name', 'global_name', 'display_name', 'nick')}
        await self.bot.file_report(inter, self.kind, self.short.value, self.body.value, reporter, names)


class HandoffModal(discord.ui.Modal, title='Send to the PM thread'):   # owner only
    note = discord.ui.TextInput(label='Your note for the PM', style=discord.TextStyle.paragraph, max_length=300,
                                required=False)

    def __init__(self, bot, message):
        super().__init__()
        self.bot, self.message = bot, message

    async def on_submit(self, inter):
        if not self.bot.is_owner(inter):
            return await self.bot.refuse_owner(inter)
        await inter.response.defer(ephemeral=True, thinking=True)   # t3 thread send can take seconds
        text = core.handoff_message(self.message.content, self.message.jump_url, self.note.value)
        sent = await self.bot.send_pm(text)
        rid = await asyncio.to_thread(self.bot.store.log_owner_request, 'handoff', self.message.jump_url, sent)
        await inter.followup.send(f'Sent to the PM thread ({rid}).' if sent else f'Handoff failed ({rid}).',
                                  ephemeral=True)


class ImproveModal(discord.ui.Modal, title='Suggest a bot improvement'):   # owner only
    short = discord.ui.TextInput(label='Title', max_length=core.REPORT_TITLE_MAX)
    details = discord.ui.TextInput(label='What should change, and why', style=discord.TextStyle.paragraph,
                                   max_length=core.REPORT_TEXT_MAX)

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, inter):
        if not self.bot.is_owner(inter):
            return await self.bot.refuse_owner(inter)
        await inter.response.defer(ephemeral=True, thinking=True)
        wait = self.bot.limits.check('improve', 'owner')
        if wait:
            return await inter.followup.send(f'Daily limit reached; try again in {wait} s.', ephemeral=True)
        try:
            related = await asyncio.to_thread(core.search_issues, f'{self.short.value} {self.details.value}')
        except Exception as e:  # noqa: BLE001 - the PM searches again anyway
            log.warning('issue search failed: %s', type(e).__name__)
            related = []
        rid = core.owner_request_id(self.short.value)
        text = core.improvement_message(self.short.value, self.details.value, related, rid)
        sent = await self.bot.send_pm(text)
        await asyncio.to_thread(self.bot.store.log_owner_request, 'improve', self.short.value, sent, rid)
        lines = [f'Sent to the PM for review ({rid}). It files or updates a GitHub issue before any work.'
                 if sent else f'Could not reach the PM thread ({rid}); nothing was sent.']
        if related:
            lines.append('Possibly related:')
            lines += [f'• [#{i["number"]} {i["title"][:80]}](<{i["url"]}>) ({i["state"]})' for i in related]
        await inter.followup.send('\n'.join(lines), ephemeral=True, allowed_mentions=NO_MENTIONS,
                                  suppress_embeds=True)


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

    # Privileged commands: hidden from everyone but admins by Discord (no permission granted),
    # guild only, and checked against owner_user_id in code at use and again on submit.
    @tree.context_menu(name='Report as bug')
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def report_message(inter: discord.Interaction, message: discord.Message):
        if not bot.is_owner(inter):
            return await bot.refuse_owner(inter)
        await inter.response.send_modal(ReportModal(bot, 'bug', reporter=message.author, prefill=message.content,
                                                    owner_only=True))

    @tree.context_menu(name='Send to PM thread')
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def handoff(inter: discord.Interaction, message: discord.Message):
        if not bot.is_owner(inter):
            return await bot.refuse_owner(inter)
        if not bot.cfg['pm_thread']:
            return await inter.response.send_message('No PM thread is configured.', ephemeral=True)
        wait = bot.limits.check('handoff', inter.user.id)
        if wait:
            return await bot.refuse_rate(inter, wait)
        await inter.response.send_modal(HandoffModal(bot, message))

    @tree.command(name='framebot-improve', description='Owner: send a bot improvement to the PM for review')
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def improve(inter: discord.Interaction):
        if not bot.is_owner(inter):
            return await bot.refuse_owner(inter)
        await inter.response.send_modal(ImproveModal(bot))

    @tree.command(name='framebot-status', description='Owner: bot health')
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def status(inter: discord.Interaction):
        if not bot.is_owner(inter):
            return await bot.refuse_owner(inter)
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
    cfg = load_config(offline=bool(args.ask))
    if args.ask:
        chunks = core.load_corpus(cfg['repo_dir']) + core.compat_summary()
        judge = None if args.no_model else intake_triage.Judge(cfg['model'], cfg['effort'], cfg['model_url'],
                                                               cfg['model_key_file'], timeout=90)
        print(core.Answerer(core.Index(chunks), judge).answer(args.ask)[0])
        return 0
    try:
        Bot(cfg).run(core.read_token(cfg), log_handler=None)
    except StartupRefused as e:
        log.error('startup refused: %s', e)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
