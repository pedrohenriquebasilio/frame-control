# Intake triage

Intake triage puts every report about Frame Control into one private **case queue** on lxso2. GitHub Issues tracks actionable work. Only a subset of bug reports can enter the automated fix lane.

Code: `automation/cases.py` (schema, store, route map, privacy guard), `automation/triage_sources.py` (one read-only adapter per source), `automation/intake_triage.py` (triage, output, CLI). Tests: `tests/test_intake_triage.py`.

## Sources

| Source (`source`) | Where it is read | Privacy | Notes |
|---|---|---|---|
| In-app error reports (`posthog`) | bug-intake ledger `~/.local/state/frame-control-intake/intake.sqlite`, opened read-only | private | One case per error fingerprint with a retained report. Carries the intake worker's statuses and PR links. The intake service, its model, webhook and dispatcher are not changed. |
| Report a problem, bug (`app-feedback`) | the same ledger (`problem_report`, kind `bug`) | private | Dedupe key `report:<report id>`. |
| Report a problem, idea/question/other and the day-5 thank-you card (`app-feedback`) | PostHog HogQL: `problem_report` events whose kind is not `bug` | private | The bug intake never admits these kinds, so this is the only place they surface. The PostHog personal API key is read at run time from 1Password (Agents vault, the keychain-export document, member `keychain/frame-control-posthog.json`) by `op-agent` on lxso1 over SSH. It is parsed in memory and never written to a file, log or argument. `POSTHOG_PERSONAL_API_KEY` or a 0600 `~/.config/frame-control-cases/posthog-personal.key` override it. The contact address is never stored; only whether follow-up was allowed. |
| Website feedback form (`feedback-form`) | GitHub issues whose body starts with the form's marker line | public | The form files issues with the owner's token, so the marker, not the author, identifies them. |
| GitHub issues (`github-issue`) | open issues by anyone but the maintainer, including the gate's `untriaged` ones | public | The maintainer's own planning issues are not triaged. |
| Outside PRs (`github-pr`) | open PRs by anyone but the maintainer, or from a fork | public | Classified and summarised by code (kind from the title, routes from changed paths, checks, mergeable). Never labelled, fixed or merged. |
| Discord (`discord`) | the Discord monitor's `~/.local/state/frame-discord-monitor/monitor.sqlite3`, read-only | private | Items the monitor already classified. Its own reply drafts already reach the PM, so triage adds no Discord drafts. |
| Discord bot reports (`discord-bot`) | the Discord bot's outbox `~/.local/state/frame-discord-bot/bot.sqlite3`, read-only | private | `/report` and the owner's **Report as bug**, one case each. Reporters are salted hashes; member names come back only for the privacy guard. One in-scope request is enough for an enhancement. See [discord-bot.md](discord-bot.md). |
| X (`x`) | `frame_wants` state on lxso1 through one fixed read-only query over SSH | private | One case per want cluster, with its count of distinct posters. |

A source that fails is reported in the PM message; the other sources still run. If the open-issue list can't be read, triage judges nothing and writes nothing that run, because the duplicate check would be blind. The cases wait for the next run.

## Case schema

One row per source item in `~/.local/state/frame-control-cases/cases.sqlite` (directory 0700, file 0600). Never in the repo.

| Field | Meaning |
|---|---|
| `id` | `c-` + 10 hex characters from a hash of source and source id. It shows nothing about the source. |
| `source`, `source_id`, `privacy` | where it came from; `public` (already on GitHub) or `private` |
| `kind` | `bug`, `idea`, `question`, `security`, `noise` |
| `status` | `new`, `needs-info`, `duplicate`, `fixed-in-release`, `fixed-on-main`, `actionable`, `published`, `pm-review`, `held`, `closed` |
| `area` | a key of the route map (below) |
| `app_version`, `platform` | The version comes from a structured field (PostHog `app_version`, the bug-intake ledger), then the form's own field (the issue form's "Frame Control version", the website form's table row; a filled-in field wins), then an explicit label: "Frame Control 0.4.8", "frame-control v0.5.0", "FC 0.4.2", "Frame Control version is 0.5.0". With several labels, the highest wins. Outside forms only, "Version:" / "App version" at the start of a line also counts, unless another product follows ("Version 1.3.9 of Steam Link"). Free text is never guessed from. A confirmed bug with no version becomes `needs-info`, and its reply draft asks for the version. The platform is extracted from the text. |
| `evidence`, `severity` | from the judgement: `sufficient` or the biggest gap; `low`..`critical` |
| `summary`, `public_title`, `repro` | the only text that may reach GitHub, model-written and guard-checked |
| `dedupe_key`, `parent`, `reporters` | exact dedupe key; the case this one merged into (always the root of a duplicate chain); this item's own count of distinct reporters. The total for a case adds its duplicates at any depth (`Store.total_reporters`). |
| `links`, `issue`, `fixed_by` | public links; the GitHub issue that carries the case; PR refs that fixed it |
| `draft`, `note` | reply draft for the PM (never sent); why triage decided what it did |

## Triage, in order

1. **Collect and exact dedupe (code).** Same source item: same case. A new item whose dedupe key matches an open case (same error fingerprint, same report id, same idea cluster across Discord and X) becomes its duplicate and adds its reporters to it.
2. **Rules (code).** Outside PRs go to the PM with a code summary. Noise closes. Text that looks like a security report goes to the PM only. X ideas below 2 distinct reporters go to the PM digest. Discord and X ideas the source says Frame Control already covers also go to the PM. A fingerprint the intake worker already marked fixed or released becomes `fixed-in-release` or `fixed-on-main` from where its PR landed.
3. **Already fixed? (code, then Opus 5.5).** `ReleaseIndex` reads `origin/main` in a clean checkout: which merged PRs shipped in which *published* release (drafts do not count), and which are only on main. The judge sees only the PRs the reporter's version does not have, ranked by overlap with the report. It can cite only those refs. Code, not the model, decides `fixed-in-release` or `fixed-on-main` from where each cited PR landed. A bug seen only on versions older than the latest release, with no clear fix, becomes `needs-info` ("needs a report on the latest release").
4. **Judgement (Opus 5.5).** One call per case for kind, scope, duplicate (ranked GitHub issues and open private cases), evidence, severity, area, a public title, summary, reproduction steps and a reply draft. The answer must match a strict JSON schema and cite only what it was given.
5. **Decide (code).** Security: PM only. Noise or out of scope: closed. Duplicate: merged into the root case of the issue or case it matches. If an outsider's issue matches a private case that has no issue yet, the private case merges into the outsider's issue instead, so the reporter's own issue carries the labels and no second issue opens. Bug with missing evidence: `needs-info` (a public issue gets the `needs-info` label). Bug with enough evidence and no fix: `actionable`. An in-scope idea qualifies if it came from Discord, has a public issue or has 2+ reporters. Others go to the PM. Question: PM digest. A public issue that carries a maintainer hold label (`needs-info`, `wontfix`, `invalid`, `duplicate`, `waiting-on-alex`, `hold`, `no-action`, `to-discuss`, `inprogress`) is left for the PM.

Up to 30 judgements per run; the rest wait for the next run. A model outage (429, 5xx, transport) stops judging for the run and charges nothing. Three malformed answers hold the case for the PM.

## Discord requests

Both the monitor and the bot check GitHub before opening an issue, including single requests held by the former reporter threshold. Intake ranks up to ten matches from open issues, closed issues and private cases. The GitHub adapter reads up to 500 issues in each state. A failed issue lookup defers writes. For feature requests, the judge also sees relevant paragraphs from the last three published releases. It can cite a release tag or a merged PR to explain why no new issue is needed.

When a request matches an issue, intake records the issue number and sends the PM the private case reference and issue number for review. The PM can add useful new details after checking the issue. Intake leaves existing conversations and closed issues alone. A changed request can trigger another review. Intake keeps member text and generated Discord summaries out of PM instructions.

Discord reports cannot grant `agent:fix`, even when the judge classifies them as bugs. The owner can separately request an improvement through the [bot](discord-bot.md). That request goes to review.

## Output: what the fix lane consumes

| Case | GitHub write |
|---|---|
| actionable bug from a public issue | add `bug`, `agent:fix`, `route:<area>` to that issue |
| actionable bug from Discord | open a tracking issue with `bug` and `route:<area>` for maintainer review |
| actionable bug from another private source | open a new issue with `bug`, `agent:fix`, `route:<area>` |
| actionable idea | `enhancement` and `route:<area>`, on the existing issue or a new one. Never `agent:fix`: product calls stay with Alex and the PM. |
| needs-info on a public issue | add `needs-info`. When a later edit supplies the evidence, triage removes the `needs-info` it added itself and adds the fix-lane labels. A `needs-info` a person set stays a hold. |
| anything else | no GitHub write |

**The fix-lane contract.** An open issue with `agent:fix` is a confirmed bug that is in scope, not fixed in the latest release or on main at triage time, and not a duplicate. It has exactly one `route:*` label. The body has a summary, numbered reproduction steps when known, the versions and platform seen, the report count by source type, severity, the already-fixed check (latest release and main commit), and `Case c-…`. Risky routes (`route:updater`, `route:release`, `route:automation`, `route:telemetry`) need Alex's yes before a fix lands; the consumer enforces that. An outsider's issue keeps the gate's `untriaged` label; triage does not remove it. Removing `agent:fix` takes an issue out of the lane, and triage does not add it again for the same content. Triage removes only labels it still owns: labels it added that have stayed on the issue since. If a person takes one off and puts it back, it is theirs. When a case leaves the fix lane (fixed, duplicate, closed, needs-info, PM review), triage removes the `agent:fix` it owns. This includes issues triage opened from private reports, which get it back if the case is confirmed again. Triage never touches an issue that no case stands for, such as the maintainer's own. It judges labels only on issues it read as open in the same run, and it makes at most one label change per issue per verdict. So a label a person removes stays off until the report itself changes.

Triage never comments, replies, closes, assigns or merges. `triage_sources.GitHub` has no method for any of these, and a test checks that. It never writes to Discord, X, email or PostHog.

## Privacy guard

Before any new issue is opened, `cases.pii_problems` checks its title and body for: email addresses, `@handles`, IP addresses, phone numbers, home paths with account names, chat account ids, street addresses, coordinates, hardware addresses, device identifiers, links outside `github.com/saphid/frame-control` and `framecontrol.fun`, every name and handle known from the sources (Discord member names, X handles and names, GitHub logins, feedback-form usernames), and any run of 8 words copied from the private report text. A failing case is `held` with the reason, and the PM sees it. Labels on an existing issue add no text. The names and handles are kept in the private store across runs, so the guard still knows them on a run where their source cannot be read.

## The issue cap and the PM

If one run plans more than **5** new public issues, it opens none, marks them `held`, and lists them for the PM. A held case stays held until the PM acts, even when new reports for it arrive. The PM approves single cases with `intake_triage.py approve CASE...`. Approved cases open on the next run, still behind the privacy guard. `approve` accepts only cases the cap held. Cases held by the privacy guard or by repeated model failures cannot be approved. A case that changed after it was held is triaged again instead of opening. `dismiss` closes cases without output.

Before it opens an issue, triage looks for one it opened earlier for the same case. It accepts only an issue that the owner account wrote, that is not a feedback-form issue, and whose body ends in triage's own `Case c-…` line. A failed GitHub write is reported to the PM and retried on the next run, and the other writes still happen.

A run messages the PM thread through the local T3 CLI (`t3 thread send`) only when something needs the PM. That means a new needs-info reply draft, a new PM-review item (questions, security, ideas below the bar, outside PRs, maintainer holds), a held case (issue cap, privacy guard, model failures), a failed GitHub write, or a change in which sources can't be read. Closed, noise and fixed cases stay quiet. Duplicate and published cases stay quiet except for Discord feature follow-ups linked to an issue. The message is a short delta: one line per item, with its reply draft. Issues opened or labelled are listed only alongside such news. Every other verdict counts as reported without being sent, and nothing already sent is repeated. A verdict counts as reported only once a message carrying it is delivered: after a dry run, `--no-notify` or a failed `t3 thread send`, the next delivered message still carries it. Drafts addressed by email (in-app Report a problem follow-ups) are marked "email, no posting route: do not send". Nothing sends them; only GitHub and Discord replies have a posting route, through the PM. Contact addresses are never in the message.

## Schedule and model

A systemd user timer on lxso2 (`automation/systemd/frame-intake-triage.timer`) runs every 30 minutes. It is a timer and not a T3 workflow next to the shepherd because triage starts no agent threads and waits on nothing. It is a bounded code pass with at most 30 single-shot judgements. The PR shepherd is a T3 workflow because it runs agent repair runs. The two meet only at the `agent:fix` label.

Judgements use Claude Opus 5.5 with high effort, through the fleet Model Hub Responses API: the same route and key file that the Discord and X monitors use. The response must come from the pinned model, or the run rejects it. Everything else is code.

## Deploy and operate (lxso2)

```sh
git clone https://github.com/saphid/frame-control ~/services/frame-intake-triage   # clean checkout, main
install -d -m 700 ~/.config/frame-control-cases ~/.local/state/frame-control-cases
printf '{"pm_thread": "PM_THREAD_ID"}\n' > ~/.config/frame-control-cases/config.json && chmod 600 ~/.config/frame-control-cases/config.json
cp ~/services/frame-intake-triage/automation/systemd/frame-intake-triage.* ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now frame-intake-triage.timer

T=~/services/frame-intake-triage/automation/intake_triage.py
python3 $T run --dry-run      # triage and print the plan; no GitHub writes, no message
python3 $T status             # counts by source, kind and status (also in status.md)
python3 $T list --status held
python3 $T show c-0123456789
python3 $T approve c-0123456789
```

To update, `git -C ~/services/frame-intake-triage pull --ff-only`. Each run fetches `origin` tags and `main` in that checkout for the release index. Config keys and defaults are in `DEFAULTS` in `automation/intake_triage.py`.
