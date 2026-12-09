<div align="center">

# tg-pm-relay — Automatic Telegram DM Forwarding (Forum Topics)

[![GitHub stars](https://img.shields.io/github/stars/waylon1662/tg-pm-relay?style=flat-square)](https://github.com/waylon1662/tg-pm-relay/stargazers)
[![Release](https://img.shields.io/github/v/release/waylon1662/tg-pm-relay?style=flat-square)](https://github.com/waylon1662/tg-pm-relay/releases)
[![Last commit](https://img.shields.io/github/last-commit/waylon1662/tg-pm-relay?style=flat-square)](https://github.com/waylon1662/tg-pm-relay/commits)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Telethon 1.46](https://img.shields.io/badge/Telethon-1.46-2CA5E0?style=flat-square&logo=telegram&logoColor=white)](https://github.com/LonamiWebs/Telethon)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue?style=flat-square)](LICENSE)

[简体中文](README.md) | [English](README.en.md)

</div>

Automatically forwards strangers' Telegram DMs into your private forum group, one topic per person. Type a reply in the topic and it is sent back to them in your own name. For people who don't want strangers bothering their main account directly but still need to handle DMs in one place.

## One-Click Deploy

```bash
git clone https://github.com/waylon1662/tg-pm-relay.git
cd tg-pm-relay
python3 install.py
```

Just follow the step-by-step prompts (in Chinese): enter api_id, bot token, scan the QR code to log in, auto-create the group, write the config, and set up the service. Single account by default; multi-account is optional.

## Table of Contents

- [One-Click Deploy](#one-click-deploy)
- [Features](#features)
- [How It Works](#how-it-works)
- [Installation](#installation)
- [Commands (send in a topic)](#commands-send-in-a-topic)
- [Ad Quarantine Review](#ad-quarantine-review)
- [Opening a Topic with siy](#opening-a-topic-with-siy)
- [Startup Reconciliation](#startup-reconciliation)
- [Multi-Account Support](#multi-account-support)
- [Replay Protection](#replay-protection)
- [Ops Scripts (scripts/)](#ops-scripts-scripts)
- [Hot Reload](#hot-reload)
- [Notes](#notes)
- [Files](#files)
- [Contact](#contact)
- [Acknowledgements](#acknowledgements)

## Features

- **One topic per person**: a stranger's first DM automatically creates a topic titled with their name; the title follows their name changes.
- **Two-way quotes**: quote replies from either side carry a real quote box, so you can jump to the exact message.
- **Two-way sync** (edits / deletes / read receipts / reactions; only for messages sent after the current startup — mappings live in `sync_map`/`sync_rev` in `state3.json`, so old messages can't sync after a redeploy):
  - Edits/deletes: edits and deletions you make in a topic and edits/deletions the other party makes in the DM sync to the other side; for media only the caption syncs (Telegram doesn't support replacing media via edit). Deleting the other party's copy in a topic only clears the mapping, not their original message; if they delete a message you sent them, your copy in the topic stays. By default, when the other party deletes a message they sent, the topic copy is deleted too; with anti-recall on (`"anti_recall": true` in `relay.json`, off by default) the copy is kept — text copies get "（对方已撤回）" ("recalled by the other party") appended, media/captionless messages get a recall notice instead.
  - Read receipts: when the other party reads your message, it gets double ticks in the topic. The reverse is off by default (they can't see that you've read theirs); `"mark_read_on_forward": true` marks DMs as read as soon as they land in a topic.
  - Reactions: synced both ways, including custom emoji and un-reacting; paid star reactions (⭐) are not synced. Reactions from the other party are applied to the topic copy by the bot (attribution in the DM itself is always correct); your own reactions are applied by your account. Non-Premium accounts can only have one reaction per message, so over-limit sets degrade to just the first one.
- **Auto-recreate deleted topics**: if you manually delete a topic, the next message from that person recreates it automatically — nothing lands in General or gets lost.
- **Stranger human verification** (optional, off by default): with `"stranger_mode": "verify"` in `relay.json`, a new stranger's first DM must pass verification first (outermost gate, before spam scoring): your account sends a prompt, and they pass by sending any sticker or replying with the 4-character random keyword in the prompt (monospace, tap to copy); held messages are then delivered into a new topic. No verification within `verify_timeout` (default 600s) means the held messages are dropped. Contacts, people with an existing topic, already-verified people, and people you messaged first are exempt. Send `/unverify` in a topic to mark them for re-verification (the topic is kept: their next DM is intercepted by verification, and held messages land in the original topic once they pass; marked contacts are intercepted too, handy for testing). The default `"report"` keeps the original quarantine-review behavior.
- **Spam filter**: keyword scoring (`spam_filter.py`); DMs that hit the ad threshold go to a "🗑 垃圾消息" (Spam) topic for quarantine review instead of being auto-blocked — you handle them with buttons (Block / Block + Report / Release). Existing conversations with a topic are exempt.
- **Auto-archive + mute**: after a non-contact gets a topic (or lands in quarantine), that DM is automatically archived and permanently muted; contacts are never archived or muted.
- **Media fidelity**: photos/videos/files are re-sent as the original file — no download-and-reupload, no recompression (photos still go through Telegram's own processing).
- **Start a DM**: send `/dm @username your message` in any topic to auto-create a topic and send the first message in your name; their replies land in the topic automatically.
- **Hot reload**: edits to `relay_logic.py` or `spam_filter.py` take effect automatically without dropping connections (`/reload` in a topic reloads manually); if the new code is broken, the old logic is kept and the service stays up.
- **Keeps push notifications**: your account stays offline so the always-on connection doesn't suppress DM push notifications on your phone.
- **Version check**: checks this repo's latest commit at startup and every 6 hours, and posts a notice in the topic group when a new version is out; `"update_notify": false` turns the notice off (log only).
- **Multi-account support** (optional, off by default): one process hosts multiple accounts, each with its own topic group and the full feature set; non-main accounts mirror to the main account's group by default regardless of online status, and you can reply right from the main group; optionally pause mirroring based on online status (`presence_pause`, off by default). See "Multi-Account Support" below.

## How It Works

One process logs in several clients at once (Telethon; with multi-account, one userbot client per account plus one bot client):

- **Your account (userbot)**: reads strangers' DMs, sends replies in your name, performs blocks/archiving;
- **The bot (Bot API)**: posts in the topic group as the bot and reads your topic replies.

A bot can't read your personal account's DMs, so the userbot has to exist; the bot is the face in the topics, which makes them look like normal chats (quote boxes and attribution line up). Strangers only see your account, never the bot, and never need to talk to the bot first.

## Installation

The one-click deploy wizard is recommended:

```bash
git clone https://github.com/waylon1662/tg-pm-relay.git
cd tg-pm-relay
python3 install.py
```

The wizard walks you through (prompts are in Chinese): install dependencies → enter api_id/api_hash → enter the bot token (auto-validated) → scan a QR code to log in your account (the QR auto-refreshes when it expires; phone number + code is available if scanning isn't) → auto-create the topic group and make the bot an admin → write all config files → generate and start the systemd service. Single account by default; multi-account is optional (the wizard asks once, default off). Add `--dry-run` to preview the flow without installing. Secrets are only typed into your local terminal and never written to any log; the generated session files are login credentials — never share them.

<details>
<summary><b>Manual Installation (Alternative)</b></summary>

If you'd rather not use the wizard, install manually:

1. **Create a bot**: create one with @BotFather and get its token; turn off its Group Privacy (`/setprivacy` → Disable), otherwise it can't read group messages.
2. **Create a topic group**: make a private group, enable Topics, add the bot and promote it to admin (it needs the manage-topics permission).
3. **Get api_id/api_hash**: log in at https://my.telegram.org and create an app to get your api_id and api_hash.
4. **Fill in the config** (copy each example file and rename):
   - `relay.json.example` → `relay.json`: fill in `group_id` (topic group ID, negative), `bot_id`, `bot_username`; `handoff_group_id` is optional (media relay group; if unset, media is relayed via bot DM); `update_notify` is optional (version-check notices, on by default, `false` = log only); `anti_recall` is optional (anti-recall, off by default). Only the main account is enabled by default; multi-account is optional (see below).
   - `tg-api.json.example` → `tg-api.json`: fill in `api_id` and `api_hash`.
   - `bot-token.txt.example` → `bot-token.txt`: just the bot token, one line.
5. **Install dependencies and log in for the first time**:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ./venv/bin/python relay3.py
   ```
   On first run you'll log in your account with phone number + code (the bot logs in automatically with its token). This generates `relay.session` and `bot.session` — **these two files are login credentials; never share them**.
6. **Run it persistently** (optional): write a systemd service based on `tg-relay3.service.example`, or keep it running with `nohup` / tmux.

</details>

## Commands (send in a topic)

Type `/` in the chat box to get a command menu with descriptions, or just type the command:

| Command | Description |
|---|---|
| `/dm @username [message]` | Start a DM with a stranger; auto-creates a topic. Without a message, only creates the topic |
| `siy <name>` | Only open a topic, send nothing; name can be @username / ID / display name (searches your chats + global search) |
| `/block` | Block the other party in the current topic (Telegram's official blocklist) |
| `/unblock [ID]` | Unblock |
| `/blocklist` | Show the blocklist |
| `/report` | Report and block the other party in the current topic |
| `/unverify` | Cancel verification: topic kept; their next DM is intercepted for re-verification |
| `/reload` | Manually hot-reload the logic layer |
| `/topics` | List all topics with direct links |

## Ad Quarantine Review

DMs that hit the ad-score threshold are no longer auto-blocked. They go to a "🗑 垃圾消息" (Spam) quarantine topic with the score and reasons attached, waiting for your review. Each quarantine notice has three buttons — one tap handles it, no commands to remember:

- **🚫 拉黑 (Block)**: confirmed spam, block them; the ad copies and quarantine notice in the Spam topic are deleted immediately
- **🚫 拉黑+举报 (Block + Report)**: actually report them via Telegram's official report API first, then block (same for the buttons on topic info cards); the ad copies and quarantine notice in the Spam topic are deleted immediately
- **✅ 放行 (Release)**: false positive — create a normal topic, backfill the quarantined messages into it, delete the copies and notice from the Spam topic immediately, and relay their messages normally from then on

The confirmation prompt auto-deletes after 30 seconds. Only taps from the account owner count. Commands still work: `/block <ID>`, `/report <ID>`, `/release <ID>`, `/unblock <ID>`.

Score = text score (wordlist in `spam_filter.py`) + behavior signals: a new stranger's first message with a link +2, forwarded message +2, media with a link +1 more, media only +1; a total ≥3 goes to quarantine. Further messages from a quarantined person keep going to the quarantine topic until you handle them. Contacts and people who already have a topic are exempt.

## Opening a Topic with siy

When you want to reach someone without sending a message first:

- Send `siy <name>` in any topic (@username / numeric ID / display name all work); once the topic is open, typing in it sends the DM
- **Reply** to someone's message in any group with just `siy` to open/continue a topic for them; the siy message in the group turns into a topic link and auto-deletes after 5 seconds

`"siy_enabled": false` in `relay.json` turns it off (on by default); `"dm_enabled": false` turns off `/dm`.

## Startup Reconciliation

With `"reconcile_enabled": true` in `relay.json`, every startup rebuilds the topic mappings from the ID in each topic's first info card — so mappings recover even if `state3.json` is lost. It only adds mappings, never deletes (cleaning up stale mappings needs `"reconcile_cleanup": true` as well).

## Multi-Account Support

**Optional feature, off by default — add accounts and enable them as described when you need it.** The repo's default config only enables the main account (single account works out of the box), and the second account entry in `relay.json.example` is a disabled example; without an `accounts` config at all, behavior is exactly the original single-account one and mirroring logic never triggers by mistake.

Once enabled, one process can host multiple Telegram accounts at the same time (e.g. a main account + alt accounts):

- **Separate group per account**: each account has its own forum group; forwarding, replies, spam quarantine, two-way sync, and archive/mute all happen in each account's own group without interfering.
- **Mirroring to the main group**: messages from a non-main account land in its own group and are automatically mirrored to the main account's topic group, with topic titles prefixed by the account's nickname (e.g. "小号·Their Name" — "Alt·Their Name"; the main account has no prefix, and topics in the account's own group have no prefix either). Type a reply in a mirror topic in the main group and it goes out in that account's name — and also appears directly in that account's own group topic as that account (not as a bot copy; it looks like you replied there yourself). Reply in the account's own group instead, and the bot mirrors a copy to the main group's mirror topic. Edits/deletes/reactions sync across all three sides.
- **Mirror topics auto-mute**: a mirror topic is muted and the mute confirmed before any content is forwarded in, so the main group never pops notifications.
- **Mirror auto-read** (optional; enable with `"mirror_auto_read": true` in `relay.json`, off by default): new messages in mirror topics are auto-marked read, clearing the unread badge (Telegram has no per-topic badge-hiding setting; this is the only way, and it doesn't affect DM read-receipt behavior).
- **DMs between your own accounts**: when your accounts DM each other, messages only go to the receiving account's own group topic — never mirrored to the main group — and are still auto-archived + muted, with no self-talk loops.
- **Presence detection (optional, off by default)**: by default, sub-accounts mirror to the main group regardless of online status. To pause based on online status, set `"presence_pause"` to `true` in `relay.json`: when you're detected as actively using a non-main account (your phone is active on that account), mirroring from that account to the main group pauses — you can see those messages on that account directly, no need for a second copy in the main group. It resumes automatically after a stretch with no activity signals.
- **Starting DMs**: `/dm` is the main account; `/dm2`, `/dm3`, … map to the other accounts by their order in the `accounts` list.

**How presence detection works**: an account never checks itself — the userbot reports itself offline to keep phone push notifications alive, which would pollute a self-check. Instead, **the other accounts' clients check each other**: if a bystander account sees the target account online, it counts as in use (by default the main account checks all non-main accounts; if the main account is unavailable, another account takes over). When no accurate status is available, it falls back to two signals: the target account's session activity time and outbound messages sent by the target account. State changes are logged with the signal source, so false positives are easy to audit.

**Presence detection has delay — it is not real-time**: online status is confirmed by polling (every `presence_poll_sec` seconds, plus fallback signals like session activity), which inherently lags — even with all accounts in the same group and online status confirmed via group membership, pausing and resuming never take effect instantly: the first minute or two after you pick up your phone may still mirror, and after you put it down, resuming waits for the detection window to pass. If the delay bothers you, leave it off (mirror everything).

⚠️ **Prerequisite: with presence pause on (`presence_pause` set to `true`), the accounts must be able to see each other's online status. Prepare in this order:**

1. **First, pull all accounts into the same group** (the main group): add the main group to each account's "Always Share" exceptions under Last Seen privacy (Settings → Privacy and Security → Last Seen), so group members can see each other, and new accounts get shared automatically when they join. `setup_account.py` does the pulling and exception-adding automatically at deploy time (if a direct add is blocked by privacy settings, it falls back to an invite link and verifies the member is actually in the group).
2. **Then add the accounts as each other's contacts**: set Last Seen to contacts-visible so bystanders can also see the online status. The script doesn't do this step; set it manually.

If neither is done (privacy set to "Nobody" with no exceptions), the primary signal fails and only fallback signals (session activity / outbound messages) remain, making detection duller (pause/resume timing gets imprecise). With it off (`false`, the default), this prerequisite doesn't apply (everything mirrors, online status is ignored).

Config: add an entry to the `accounts` list in `relay.json` (the first entry is the main account, no topic-title prefix by default). The second entry in `relay.json.example` is `"enabled": false` (off) by default; after preparing as described under Deployment Notes below, flip it to `true` to enable:

```json
"accounts": [
  {"tag": "main", "session": "relay", "enabled": true},
  {"tag": "alt", "session": "relay2", "enabled": false, "label": "小号",
   "group_id": -100xxxxxxxxxx, "mirror": true,
   "presence_window_min": 10, "presence_poll_sec": 60, "mirror_backfill": false}
]
```

Fields:

| Field | Description |
|---|---|
| `tag` | Unique account identifier |
| `session` | That account's session filename |
| `enabled` | Whether it's on |
| `label` | Account nickname; the topic-title prefix is label + "·", and info cards / topic lists / logs all use it. If unset, the account's Telegram display name is used after login |
| `group_id` | That account's own forum group ID (negative); if it equals the main group, no mirroring |
| `mirror` | Whether to mirror to the main group (default: off for the main account, on for others) |
| `presence_window_min` | Presence-detection window in minutes (default 10) — mirroring resumes only after this long with no activity signals |
| `presence_poll_sec` | Presence-detection polling interval in seconds (default 60) |
| `mirror_backfill` | Whether messages from a paused period are backfilled after resuming (default false, no backfill) |

Deployment notes (per new account): the one-click script `setup_account.py` is recommended (creates the account's own forum group, adds the bot as admin, joins the new account to the main group and the media relay group, and sets "Always Share" privacy exceptions on both sides — all automatic, idempotent, safe to re-run; if a direct add is blocked by privacy settings it falls back to an invite link and verifies membership). Full steps and a live-test checklist are in [DEPLOY-multi-account.md](DEPLOY-multi-account.md) (Chinese), and the presence-detection design is in [multi-account-presence-design.md](multi-account-presence-design.md) (Chinese).

<details>
<summary><b>The manual equivalent</b></summary>

1. Create the account's own forum group (enable Topics), add the bot and promote it to admin (needs the manage-topics permission).
2. Add the account to the main group and the media relay group (needed for mirroring/media relay).
3. Generate the account's session with `login_session.py`: `./venv/bin/python login_session.py relay2`, then enter phone number + code as prompted (the two-step verification password is only typed in the terminal).
4. Set up shared online status between accounts as described in the prerequisite above (first add the main group to the "Always Share" exceptions under Last Seen privacy, then add each other as contacts and set it to contacts-visible).
5. Set that account's `enabled` to `true` in `relay.json` and restart the service (multi-account is a core-layer change; hot reload alone isn't enough). Check the logs to confirm every account logged in and mirroring is on.

</details>

## Replay Protection

Old messages replayed by Telegram after a restart (older than 30 minutes before startup) are skipped, so old replies aren't re-sent. For messages missed during downtime, run `check_missed.py` (stop the service first, or use `--dry-run` for a read-only preview).

## Ops Scripts (scripts/)

Three small general-purpose scripts that run locally or remotely (ssh), with output and exit codes suited to cron, systemd timers, or any AI assistant's polling hooks — the scripts run on their own and only notify a human when something's wrong, so no AI has to watch them constantly:

- `scripts/backup.sh`: backs up `state3.json` + all sessions (keeps the latest 7). Exit code 0 = success, non-zero = failure.
- `scripts/health_check.sh`: checks whether the relay service is running. Exit code 0 = running, 1 = not running, 2 = check failed.
- `scripts/quarantine_check.sh`: checks whether anyone is still waiting in quarantine review. Exit code 0 = nobody, 2 = someone waiting (prints the list), 1 = check failed.

Each script's header has full usage and environment-variable docs (for remote mode, set `REMOTE=user@host`, etc.). Examples:

```bash
# Daily backup
0 4 * * * /path/to/tg-pm-relay/scripts/backup.sh
# Check every 5 minutes, notify only when it's down (replace notify with your own command)
*/5 * * * * /path/to/tg-pm-relay/scripts/health_check.sh || notify "relay is down"
```

## Hot Reload

Forwarding/filtering/command logic lives in `relay_logic.py`, and the filter wordlist in `spam_filter.py`. The core, `relay3.py`, only handles connections and state. Save either file and it reloads in about 5 seconds without dropping connections; if the new code has a syntax error, the old logic is kept automatically and the error is logged. Changing the core file itself still requires a process restart.

## Notes

- **Contacts get topics too**: contacts' DMs are also forwarded into topics, but exempt from spam filtering and auto-archive+mute, and the first time a topic is created the last 50 messages of history are backfilled (both directions).
- **Tunable spam filter**: the wordlist and threshold are in `spam_filter.py`; edits hot-reload automatically. If a legit message gets caught, just reply in the original DM, or send `/unblock <ID>` to unblock.
- **Account safety**: never commit `relay.session`, `bot.session`, `bot-token.txt`, or `tg-api.json` to git or send them to anyone (the repo's `.gitignore` already excludes them).
- This is a personal-use tool; please assess Telegram's Terms of Service and account risks yourself.

## Files

| File | Description |
|---|---|
| `install.py` | Interactive one-click deploy wizard (dependencies → credentials → QR login → auto-create group → write config → set up service; `--dry-run` previews the flow) |
| `test_install.py` | Offline tests for the wizard |
| `relay3.py` | Core: connections, state, hot-reload mechanism (usually no need to edit) |
| `relay_state.py` | State structure and account-config parsing (multi-account state migration, pure logic) |
| `relay_logic.py` | Logic layer: forwarding, filtering, commands (hot-reloadable) |
| `login_session.py` | Interactive login script that generates a session for a new account at deploy time |
| `setup_account.py` | One-click multi-account deploy: create groups / join groups / privacy exceptions (idempotent, safe to re-run) |
| `check_missed.py` | Backfill check for messages missed during downtime (stop the service first, or `--dry-run` for a read-only preview) |
| `spam_filter.py` | Spam-filter wordlist and scoring (hot-reloadable) |
| `tests/` | Offline tests (197 tests, `python -m unittest discover -s tests`; plus 22 wizard tests in `test_install.py`, 219 total) |
| `DEPLOY-multi-account.md` / `multi-account-presence-design.md` | Multi-account deployment steps and presence-detection design (Chinese) |
| `state3.json` | Runtime state (topic mappings / blocklist, auto-generated, don't edit by hand) |

## Contact

Bug reports and suggestions are welcome via Telegram DM: [@Waylon_x](https://t.me/Waylon_x)

## Acknowledgements

The original forwarding script (relay.py) this project is based on is by [@xxzhil](https://github.com/xxzhil); it was reworked here into a bot-driven topic version and is maintained on top of it. Two-way sync (edits/deletes/read receipts/reactions), ad quarantine review, siy topic opening, replay protection, and startup reconciliation are ported from [@xxzhil](https://github.com/xxzhil)'s [Pm-Relay](https://github.com/xxzhil/Pm-Relay). Thanks to the original author for sharing it as open source.
