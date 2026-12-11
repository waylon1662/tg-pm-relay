# Changelog

[简体中文](CHANGELOG.md) | [English](CHANGELOG.en.md)

This file records the changes in every tg-pm-relay release, newest first. Changes to switch defaults are called out separately.

## v2026.12.11 (2026-12-11)

### Fixed

- **Fixed "muted people get no push when they @/reply in groups" (group mention reminders)**: the bug — when the script archives a non-contact's DM it also permanently mutes *the person*, and Telegram mutes per person: a muted person gets no push for @s or replies in any group. Telegram has no "mute DMs but not group mentions" switch (nor an "archive-chat mute" switch on iOS). The fix — the userbot watches group messages: when a muted person @s you or replies to one of your messages, the bot posts a reminder in a new "🔔 群提醒" (Group Reminders) topic in the main group — who, which group, reply or @, a quote of the message, and a "查看原消息" (View original) button that jumps to the group message. It covers all muted people (the list is rebuilt at startup by scanning archived chats and extended whenever a DM is archived+muted; anyone you manually unmute drops out at the next scan); only muted people trigger it, so there are no duplicates, and each message reminds only once. Pure local script detection, no AI, no tokens, about 2–5 seconds of delay. The reminder topic is deliberately not muted (otherwise the reminders themselves would never push) and is not in the DM routing map, so replying in it never sends a DM to anyone.

### Tests

- Offline tests up to 257 (`tests/` 235 + `test_install.py` 22), covering group-reminder @/reply detection, muted-list gating, reminder text and jump links, reminder-topic routing isolation, and muted-list scanning and recording.

## v2026.12.09.1 (2026-12-09)

### Removed

- **Stranger human verification removed**: verification cannot stop the server push for a stranger's first DM, so the whole feature is gone (including the `/unverify` command and the `stranger_mode`/`verify_timeout`/`verify_keyword` settings). Inbound flow is back to spam scoring → quarantine review / topic forwarding. Rebuild-and-retry on missing topics and honest topic-deletion errors stay.

## v2026.12.09 (2026-12-09)

### Added

- **Rebuild-and-retry on missing topic**: when forwarding into a deleted topic raises `MESSAGE_THREAD_NOT_FOUND`, the mapping is invalidated, the topic rebuilt, and the send retried once so the message is not lost (alongside the existing landing check).
- **Honest topic-deletion errors**: block confirmations no longer always claim "topic deleted"; failures now say so and suggest checking the bot's "Manage Topics" permission, and no deletion is claimed when there was no topic.

### Tests

- Offline tests grew to 222 (200 in `tests/` + 22 in `test_install.py`), covering deletion errors and topic rebuild retry.

## v2026.12.08 (2026-12-08)

### Improvements

- **One quarantine notice per person**: a person entering quarantine gets only one "suspected ad" notice with action buttons; later messages only append copies instead of repeating the choice for every message.
- **Immediate cleanup after block/report**: after Block or Block + Report, the ad copies and the "suspected ad" notice in the Spam topic are deleted immediately.
- **Release backfills and cleans up**: after Release, quarantined messages are backfilled into the normal topic (including the main-group mirror topic in multi-account setups), and the copies and notice in the Spam topic are deleted immediately; legacy quarantine entries without original DM records fall back to forwarding the Spam-topic copies.
- **Faster confirmation cleanup**: Block, Block + Report, and Release confirmation prompts now auto-delete after 30 seconds.
- **Bilingual docs and license**: README and CHANGELOG are now available in Simplified Chinese and English (Chinese by default), the README layout was polished, and a GPL-3.0 license was added.

### Tests

- Offline tests grew to 219 (197 in `tests/` + 22 in `test_install.py`), covering quarantine cleanup, release backfill, and confirmation-prompt deletion timing.

## v2026.12.05 (2026-12-05)

### New

- **Multi-account support (optional, off by default)**: each account gets its own forum group and the full feature set; non-main accounts' messages are mirrored to the main account's group (topic titles carry the account-nickname prefix; the main account has none), and mirror copies can be replied to directly with three-way sync. Once enabled, everything syncs regardless of online status by default; pausing mirroring based on online status (`presence_pause`) is an optional switch (off by default) — online status is confirmed by polling and inherently lags, and enabling it requires your own accounts to share online status with each other.
- **Anti-recall (optional, `anti_recall` off by default)**: when on, topic copies are kept when the other party deletes a message — text copies are marked "（对方已撤回）" ("recalled by the other party"), media/captionless messages get a recall notice.
- **No mirroring for DMs between your own accounts**: DMs between your own accounts only go to the receiving account's own group topic, never mirrored to the main account's group, and are still auto-archived + muted.
- **Mirror-side reply rework**: replying in a mirror topic in the main account's group now posts directly into the sub-account's own group topic as that sub-account, instead of syncing a bot copy.
- **Mirror topics auto-mute**: mirror topics are muted before any content is forwarded in, so no notifications pop; optional `mirror_auto_read` (off by default) auto-marks mirror topics read so no unread badge remains.
- **One-click deploy wizard `install.py`**: an interactive command-line wizard that walks you through entering api_id, the bot token, QR-code login, auto-creating the group, writing config, and setting up the service. The deploy command is now at the top of the README.
- **README rework**: multi-account off-by-default spelled out, feature intro trimmed, contact info added (Telegram @Waylon_x for bug reports and suggestions).

### Fixed

- **Reaction sync fix**: reaction changes now ride on edit events (the previously listened-for `UpdateMessageReactions` never actually arrives in practice, so it never worked before); reactions from the other party are now applied to copies by the bot (your own reactions are still applied by your account); same-emoji follow-up reactions in topics are now identified by reactor (no longer swallowed when the bot already applied the same emoji); non-Premium accounts are limited to one reaction per message, and over-limit sets degrade to just the first one.
- **Auto-recreate deleted topics**: after a topic is manually deleted, new messages no longer land in General — the stale mapping is invalidated and the topic is recreated automatically.
- **Block + Report actually reports**: "Block + Report" now calls the official report API before blocking (previously it only blocked).
- **Performance + shutdown flush**: state saving is now debounced/batched, the spam filter is precompiled, and the state file is written compactly; pending state is flushed on shutdown.

## v2026.12.02 (2026-12-02)

- **Two-way sync**: edits, deletes, read receipts, and reactions sync between topics and DMs in both directions (only for messages sent after the current startup; for media only captions sync).
- **Ad quarantine review**: DMs hitting the ad threshold go to a quarantine topic instead of being auto-blocked; the notice carries "Block / Block + Report / Release" buttons for one-tap handling (commands still work).
- **Behavior-signal scoring**: a new stranger's first message scores +2 for containing a link, +2 for being a forward, +1 more for media with a link, +1 for media only; combined with the text score, ≥3 goes to quarantine.
- **siy topic opening**: send `siy <name>` in a topic (@username/ID/display name), or reply to someone's message in any group with just `siy`, to only open a topic without sending a message.
- **Replay protection**: after a restart, old messages from more than 30 minutes before startup are skipped — no duplicate forwards or re-sends.
- **Startup reconciliation**: with `reconcile_enabled` on, every startup rebuilds topic mappings from the ID in each topic's first info card (add-only, never deletes; mappings recover even if `state3.json` is lost).
- **Command menu + /topics**: type `/` in the chat box to pick commands (with descriptions); `/topics` lists all topics with direct links.
- **Ops scripts**: added `scripts/backup.sh`, `scripts/health_check.sh`, `scripts/quarantine_check.sh` (general-purpose versions, local + ssh remote, suited to cron / AI-assistant polling).

Two-way sync, quarantine review, siy, replay protection, and startup reconciliation are ported from @xxzhil's Pm-Relay — thanks to the original author.

## v2026.12.01 (2026-12-01)

- Fix: when creating a topic, the info card wrongly reported people who have a username as "(no username)" (the other party's profile is now refreshed before taking the username for the card).
- New: version check. At startup and every 6 hours it checks this repo's latest commit and posts a notice in the topic group when a new version is out, so long-running deployments get notified without restarting. To opt out of notices, add `"update_notify": false` to relay.json (log only).

How to update: pull the latest relay_logic.py over your local file (hot reload takes effect automatically, connections stay up).
