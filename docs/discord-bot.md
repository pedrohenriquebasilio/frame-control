# Discord bot

The Frame Control Discord server has a bot with its own account. Mention it (`@Frame Control`), type `@frame`, or reply to it and it answers. It answers questions from the public docs, reads screenshots, takes bug reports and ideas into intake triage, posts releases, and lets one verified owner hand a message or a bot improvement to the PM thread.

Code: `automation/discord_bot_core.py` (all logic, no Discord import), `automation/frame_discord_bot.py` (Discord glue), `automation/discord_bot_post.py` (posts an approved reply as the bot), `automation/systemd/frame-discord-bot.service`. Tests: `tests/test_discord_bot.py`, plus the `discord-bot` source tests in `tests/test_intake_triage.py`.

## Why a dedicated bot and not Hermes

[Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research) is a self-hosted, general-purpose agent with a messaging gateway for Telegram, Discord, Slack, WhatsApp and Signal. Alex already runs it as `hermes-gateway` on lxso1 and lxso2. It's built for one trusted owner. It gates access with an allowlist (`DISCORD_ALLOWED_USERS`), runs a full tool loop (terminal, browser, files, kanban; up to 90 turns), and shares memory and skills across platforms. In a public server, that would let any member's text reach an agent that has shell access on the fleet. Scoping it down far enough to be safe would remove almost everything that makes it Hermes.

What the server needs is narrow: answer from the docs, record reports, announce releases. So this is a small `discord.py` bot (mentions and slash commands, its own application and token). Its model calls have no tools.

The code lives in this repo, not a new one, because it reuses `cases.pii_problems` (the privacy guard), the triage model client (`intake_triage.Judge`) and PM notifier, and the triage case queue. It reads the docs and the support matrix from the same checkout. It deploys next to intake triage on lxso2.

## What it does

| Command | Who | What happens |
|---|---|---|
| `@Frame Control` or a reply to the bot | anyone, allowed channels | Answers in a reply to the message. Questions are answered from the same corpus and with the same citation check as `/ask`. Greetings and thanks get one or two sentences. For a problem, an idea or a request for work, it gives what the docs say and adds buttons that open the `/report` form, prefilled for the person who wrote the message. Up to two PNG, JPEG, WebP or GIF images (5 MB each) are described by the model first, and the answer is written from that description. |
| `@Frame Control` or a reply to the bot | owner, any channel the bot can see | The same answers, plus one thing: when the owner asks for work or suggests an idea, the owner's words go to the PM thread and the bot replies with the reference. If the owner is replying to a member's message, its link goes along. The PM message asks for an issue and review first and authorises no deploy, restart or Frame change. |
| `/ask question` | anyone, allowed channels | Finds the closest passages (BM25 over README, public `docs/*.md`, the support matrix and a compat-db summary) and asks the model to answer **only** from them. The public reply quotes the question, gives the answer and lists numbered source links. With no match, no model is called. If the model is down, over the daily cap or can't answer from the passages, the bot replies with links to the closest docs. |
| `/report kind` | anyone, allowed channels | Opens a form (title, details). The report goes into the bot's private outbox, and the member gets a private reply with a reference and up to 3 open GitHub issues that look similar. Intake triage picks it up as the `discord-bot` source. |
| **Report as bug** (message menu) | owner | Files someone else's message the same way. The form is prefilled and the owner edits it first. |
| **Send to PM thread** (message menu) | owner | Sends the message link, an owner note and the member's text, fenced and labelled untrusted, to the PM thread via `t3 thread send`. Nothing starts a thread or a worker on its own. |
| `/framebot-improve` | owner | A longer form of asking the bot for a change. A form (title, what should change and why) goes to the PM thread as an owner-verified request. The bot ranks up to 100 recently updated public issues locally. It sends up to five matching issue numbers and states to the PM. No words from the request go to GitHub search. The message tells the PM to find and update a matching issue, or file a tracking issue with no private details, then review and scope it before any implementation. It says nothing in it authorises a deploy, a restart or a change on the Frame. Limit: 10 per day. Every request is logged with its title in `owner_requests`. |
| `/framebot-status` | owner | Passage count, model calls today against the cap, stored reports, release posting state. |
| release posts | optional | Every 10 minutes the bot checks the public Frame Control releases feed. It posts new stable releases to the configured `#releases` announcement channel. The first check records a baseline and sends nothing. |

## The owner, and nobody else

Only one identity is privileged: the exact Discord user `owner_user_id`, acting in the guild `guild_id`, through the application `application_id`. All three are required in the config, and the bot refuses to start without them. Nothing else counts: not the server owner, **Manage Server** or Administrator, roles, display names or DMs. A `maintainer_ids` list in the config stops the bot from starting, so nobody can believe it grants access.

- **At startup, before any command sync**, the bot checks that its token belongs to `application_id` and that it can see `guild_id`. If either check fails, it stops (exit 2) and syncs nothing. It then looks the owner up as a member of the guild. If that fails, the bot still runs, but every privileged path stays closed until a restart verifies the owner.
- **Each use is checked in code** (`discord_bot_core.owner_allowed`). The command has to come from that guild, that application and that user, and the owner has to have been verified at startup. Anything else fails, including any error while checking. The check runs when the command is invoked and **again when its form is submitted**.
- **Discord hides the commands** from everyone except administrators (`default_member_permissions` 0, no permission granted). They are guild-only. That is cosmetic: the code check above is what enforces access.
- **Nothing privileged acts on its own.** The owner's paths only send a message to the PM thread, or file a report into the same outbox as everyone else's. The PM workflow decides what happens next, under its usual review rules.

## Safety

- **Channels.** Mentions from members, `/ask` and `/report` work only in the listed channels and their threads. A thread is checked by its parent channel, because any member can name a thread.
- **It reads only to notice its name.** The bot uses `guilds`, `guild_messages` and the privileged Message Content intent. Without that intent Discord blanks the text of `@frame hi` typed by hand, because only a mention picked from its list counts. `on_message` drops every message that doesn't mention the bot, reply to it with the ping on, or contain its typed name (`@frame`, `@framecontrol`, `@frame bot`). Dropped text is not logged, stored or sent to the model. Bots, webhooks and `@everyone` are ignored too. The intent has to be on for the application (Developer Portal, Bot, **Message Content Intent**); if it's off, the bot can't connect.
- **A model never decides who is privileged.** The model labels a message (question, problem, request and so on) without being told who wrote it. Code then checks the exact owner id before anything goes to the PM. A member who asks for work, or claims to be the owner, gets the report buttons.
- **The model has no tools.** The question goes in as JSON data and the instructions call it untrusted. The answer has to cite the passages it was given. Code drops answers without valid citations, strips links, bare domains, invites and mentions (`@everyone`, user, role and channel mentions) and caps the length. Every post uses `AllowedMentions.none()`, so even a missed mention pings nobody. Links come only from the corpus.
- **No GitHub, Frame or fleet access.** The bot holds no GitHub token. It reads public issues and releases unauthenticated. It never calls `frame_mcp`, SSH to the headset, or a shell. It runs two subprocesses, both with fixed arguments: the `op-agent` token read at startup and `t3 thread send` (input on stdin) for the owner's handoff and improvement requests. A test checks that nothing else is reachable.
- **Reports reach GitHub only through triage.** Triage dedupes and judges each report. Its privacy guard blocks emails, handles, ids, links and copied private text, and it also blocks the reporter's Discord names, which the bot records for that purpose. The issue cap and the PM approval rules apply unchanged. One in-scope idea is enough to search for an existing issue or open a new enhancement. Reporters are stored as a salted hash, never as a Discord id. Names made only of ordinary words (docs vocabulary, or shorter than 4 characters) aren't recorded for the guard. Otherwise a member named "crash" could hold back every crash issue.
- **No self-modification from public reports.** Intake treats public reports as data. It can flag an existing issue for the PM to review. Neither the Discord monitor nor the bot can give a report the `agent:fix` label. Any fix to the bot is a change under `automation/`. That is a risky route for the PR shepherd (`ROUTE_RISKY` in `frame_pipeline.py`): it gets AI review and lands only with Alex's explicit yes, never by auto-merge. Restarting the service runs the installed code without fetching a different revision.
- **Rate limits.** Mentions: 8 per member per 10 minutes, 90 per hour overall, 40 per hour for the owner; past that, one "slow down" per 10 minutes, then silence. `/ask`: 4 per member per 10 minutes, 60 per hour overall. `/report`: 3 per member per hour, 30 per hour overall. Handoff: 10 per hour. `/framebot-improve`: 10 per day. On top of that, `daily_model_cap` (300) limits model calls per UTC day.
- **Private state.** `~/.local/state/frame-discord-bot/` is 0700 and `bot.sqlite3` is 0600. It holds reports, names for the guard, posted releases, daily model-call counts and a log of owner requests (kind, title, sent or not).
- **Public corpus only.** Pipeline docs (intake, bug intake, PR shepherd, releasing, `docs/ops/`, `docs/evidence/`) are left out. From the compat-db, only package, label, result counts, the latest result and date, and a guard-checked short note are used. Reporter and source fields are never used.

## Model and cost

`claude-sonnet-5-5` at low effort, through the fleet Model Hub Responses API (the same route and key file as intake triage and the Discord and X monitors). It adds no API account and no new spend. The response must come from the pinned model. Switching to a paid API key is new spend and needs Alex's yes first.

## Deployment (lxso2)

```sh
git clone https://github.com/saphid/frame-control ~/services/frame-discord-bot
cd ~/services/frame-discord-bot
python3 -m venv .venv && .venv/bin/pip install 'discord.py==2.7.1'
mkdir -p ~/.config/frame-discord-bot
cat > ~/.config/frame-discord-bot/config.json <<'EOF'
{"application_id": <app id>, "guild_id": 1580157673855262783, "owner_user_id": <Alex's user id>,
 "token_op_ref": "op://Agents/<item-id>/credential", "channels": ["bot-test"], "post_releases": false}
EOF
cp automation/systemd/frame-discord-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now frame-discord-bot
journalctl --user -u frame-discord-bot -f
```

The token is in 1Password (Agents vault, "Discord bot token - Frame Control"). At startup the bot reads it into memory with `ssh -n lxso1 op-agent read`, once per start. It is never written to disk, an environment file or the repo. `FRAME_DISCORD_BOT_TOKEN` overrides this for local testing only.

To try answers without Discord: `.venv/bin/python3 automation/frame_discord_bot.py --ask "does antennapod work?"` (`--no-model` for links only).

Install reviewed updates from `main` explicitly and restart the service. Its daily restart reloads the installed docs and compatibility summary. Intake triage reads the outbox at `discord_bot_db` (default `~/.local/state/frame-discord-bot/bot.sqlite3`). Triage's checkout needs this repo's `discord-bot` source to pick reports up.

## Config (`~/.config/frame-discord-bot/config.json`)

| Key | Default | Meaning |
|---|---|---|
| `application_id` | (required) | the Discord application id; startup stops if the token belongs to another app |
| `guild_id` | `1580157673855262783` | the Frame Control server; startup stops if the bot can't see it, and every command checks it |
| `owner_user_id` | (required) | the one Discord user allowed to use privileged commands |
| `token_op_ref` | (required) | `op://` reference of the bot token |
| `channels` | `["bot-test"]` | channel names (and their threads) where mentions, `/ask` and `/report` work |
| `post_releases` | `false` | enable with the JSON boolean `true` after checking the channel |
| `releases_channel_id` | required when enabled | exact Discord ID of the guild's `#releases` announcement channel |
| `model`, `effort`, `daily_model_cap` | `claude-sonnet-5-5`, `low`, `300` | answering model and its daily ceiling |
| `pm_thread` | triage's | PM thread for owner handoffs and improvement requests; read from `~/.config/frame-control-cases/config.json` when empty |
| `maintainer_ids` | not allowed | if set, the bot refuses to start |

## Going live

Deploy [intake triage](intake-triage.md#discord-requests) from the same revision. Confirm it reads the report outbox and omits `agent:fix` for Discord reports before enabling public channels. Keep release posts off until the release channel is ready.

1. Test in `#bot-test`: `/ask` with a docs question, a compat question, an off-topic question and a prompt-injection attempt. Then `/report` for a bug, the same report again (should come back as already sent), the **Report as bug** menu, **Send to PM thread**, `/framebot-improve` and `/framebot-status`. Have a second account, ideally one with Manage Server, try each owner command. It should get "Only the bot owner can use this."
2. After the private test, add the public channels (for example `help`) to `channels` and restart the bot. Configure release posts separately.
3. Let the Discord monitor keep doing what it does. It reads the server through Beeper and drafts replies for the PM. Approved replies are posted as the bot (below).

## Posting as the bot

Agents never write in the server from Alex's own account. An approved support reply goes out as the bot. For an item from the Discord monitor, use its `frame_discord.py post <item id> --approved`, which calls this script. For any other message, on lxso2:

```sh
cd ~/services/frame-discord-bot
echo '{"channel_id": "<id>", "message_id": "<id>", "text": "..."}' | \
  .venv/bin/python3 automation/discord_bot_post.py              # dry run
```

Add `--approved` to send. The channel and message ids are the last two numbers of a Discord message link. Without a `message_id`, `author_id` and `timestamp` find the message. The script checks the application and server, replies once with no pings, reads the reply back, and never retries. Exit 2 means nothing was sent. Exit 1 means the outcome is unknown: read the channel first.

## Release announcements

First check channel integrations, existing announcements and release automation for another publisher. The bot needs **View Channel** and **Send Messages** only in the designated channel. Leave everyone else's permissions alone. Set `releases_channel_id` and `post_releases`, then run `systemctl --user restart frame-discord-bot`. Verify the first check reports zero new releases in the service journal. No test post is needed.

The bot checks the channel ID, name, announcement type and permissions on each poll. It accepts only published, stable `vX.Y.Z` entries with the matching release URL in this repository. The first successful check saves the activation time and the tags in the feed. Older entries that reappear later stay silent. Disabling posts or losing channel access resets the baseline for the next activation.

Each tag is reserved in SQLite before sending. Discord also receives the tag as the message nonce. A timeout may mean that Discord accepted the message. The bot logs unconfirmed delivery and leaves the reservation in place to avoid a duplicate. Check the channel before any manual recovery. The status command counts only confirmed sends.
