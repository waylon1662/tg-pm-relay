#!/usr/bin/env python3
"""群提醒(2026-12-11 全量版)离线测试:纯逻辑,不连 Telegram,不用真实 session。

覆盖:@/回复判定、静音名单门控(静音才提醒、没静音不提醒)、提醒文案与
跳转链接、提醒话题不在私聊路由映射里、静音名单扫描与 maybe_archive 追加、
初始化任务(用户名/名单/话题)。

跑法: python -m unittest test_group_reminder -v   (需要 telethon 环境)
"""

import asyncio
import datetime
import os
import sys
import types
import unittest

from telethon.tl.types import (
    MessageActionTopicCreate,
    MessageEntityMention,
    MessageEntityMentionName,
)

BASE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(BASE, "relay_logic.py")):
    BASE = os.path.dirname(BASE)  # 仓库布局:测试在 tests/ 下,源码在上一级
sys.path.insert(0, os.path.join(BASE, "hot"))  # 本地 spam_filter.py 在 hot/ 下
sys.path.insert(0, BASE)  # 根目录的 relay_logic.py 优先于 hot/ 旧版

import relay_logic as logic

ME_ID = 111
BOT_ID = 9099111348
MAIN_GROUP = -1001234567890
LOON_GROUP = -1005555555555
SENDER_ID = 777001  # 占位:实测用被静音者的真实 ID


# ---------- 假客户端/假上下文 ----------

class FakeClient:
    """记录调用的假 Telethon 客户端(群提醒测试用子集)。"""

    def __init__(self, name):
        self.name = name
        self.calls = []
        self.handlers = []
        self.sent = []  # (peer, text, kwargs)
        self.topic_titles = []  # (peer, title) 建话题
        self._next_id = 1000
        self._next_topic = 500
        self.dialogs = []  # iter_dialogs 用
        self.me_username = None

    def _nid(self):
        self._next_id += 1
        return self._next_id

    async def send_message(self, peer, text, **kw):
        self.sent.append((peer, text, kw))
        return types.SimpleNamespace(id=self._nid(), reply_to=None)

    async def get_messages(self, peer, ids=None):
        return types.SimpleNamespace(
            id=ids, text="假消息", entities=None, media=None,
            reply_to=None, action=None)

    async def get_me(self):
        return types.SimpleNamespace(
            id=ME_ID, username=self.me_username, first_name="大宝贝")

    async def get_input_entity(self, x):
        return ("peer", x)

    async def iter_dialogs(self, folder=None):
        for d in self.dialogs:
            yield d

    async def __call__(self, request):
        self.calls.append(("tl", type(request).__name__))
        if type(request).__name__ == "CreateForumTopicRequest":
            self._next_topic += 1
            self.topic_titles.append((request.peer, request.title))
            action = MessageActionTopicCreate(
                title=request.title, icon_color=0x6FB9F0)
            msg = types.SimpleNamespace(id=self._next_topic, action=action)
            return types.SimpleNamespace(updates=[types.SimpleNamespace(message=msg)])
        return types.SimpleNamespace(updates=[])

    def add_event_handler(self, cb, event):
        self.handlers.append((cb, event))

    def remove_event_handler(self, cb):
        self.handlers = [h for h in self.handlers if h[0] is not cb]


def _dialog(uid, mute_until, is_user=True):
    ns = types.SimpleNamespace(mute_until=mute_until)
    return types.SimpleNamespace(
        id=uid, is_user=is_user,
        dialog=types.SimpleNamespace(notify_settings=ns))


def _acct(tag, me_id, group_id, client):
    return types.SimpleNamespace(
        tag=tag, label="", title_prefix="", session_name="relay",
        group_id=group_id, mirror_enabled=False,
        presence_window_min=10, presence_poll_sec=60, mirror_backfill=False,
        presence_active=False, presence_last_signal=0.0,
        mirror_pending=[], relay_sent_ids=set(), client=client, me_id=me_id,
        topics={}, blocked={}, quarantined={}, titles={},
        fwd_map={}, sent_map={}, sync_map={}, sync_rev={}, sync_index={},
        mirror_topics={}, mirror_titles={}, mirror_fwd_map={}, mirror_sent_map={},
        mirror_sync_map={}, mirror_sync_rev={}, mirror_sync_index={},
        spam_topic=None, verified_topics=set(), mirror_verified_topics=set(),
        inbound_q=asyncio.Queue(), outbound_q=asyncio.Queue(),
        inbound_lock=asyncio.Lock(), outbound_lock=asyncio.Lock(),
        bot_peer=None, handoff_peer=None,
    )


def _ctx(muted=(), handoff=None):
    main_client = FakeClient("main")
    main = _acct("main", ME_ID, MAIN_GROUP, main_client)
    bot = FakeClient("bot")
    logs = []
    ctx = types.SimpleNamespace(
        accounts={"main": main}, main_acct=main, user_client=main_client,
        bot_client=bot, state={"accounts": {"main": {}}},
        topics=main.topics, blocked=main.blocked, spam_seen=[],
        fwd_map=main.fwd_map, sent_map=main.sent_map, titles=main.titles,
        STATE_PATH="/tmp/test-state3-reminder.json", GROUP_ID=MAIN_GROUP,
        BOT_ID=BOT_ID, BOT_TOKEN="x", HANDOFF_ID=handoff, IGNORE_IDS=set(),
        topic_lock=asyncio.Lock(), inbound_lock=main.inbound_lock,
        outbound_lock=main.outbound_lock, inbound_q=main.inbound_q,
        outbound_q=main.outbound_q, skip_bot_relay=set(),
        verified_topics=main.verified_topics,
        log=lambda *a: logs.append(a), dedup_log=lambda line: None,
        save_json=lambda p, d: logs.append(("save", p)),
        is_spam=lambda t: False, ME_ID=ME_ID, ME_IDS={ME_ID},
        BOT_PEER=None, HANDOFF_PEER=None, request_reload=None, start_ts=0,
    )
    logic.C = ctx
    logic.C.muted_ids = set(muted)
    logic.C.mention_usernames = {"waylon_x"}
    logic.C._reminder_sent = set()
    return ctx, main, bot, logs


def _sender(uid=SENDER_ID, first="测试用户", last="", username=None, bot=False,
            contact=False, mutual_contact=False):
    return types.SimpleNamespace(
        id=uid, first_name=first, last_name=last, username=username, bot=bot,
        contact=contact, mutual_contact=mutual_contact)


def _msg(mid=777, text="123", entities=None, mentioned=False, reply_to=None,
         action=None, media=None):
    return types.SimpleNamespace(
        id=mid, text=text, entities=entities, mentioned=mentioned,
        reply_to_msg_id=reply_to, action=action, media=media)


class FakeEvent:
    def __init__(self, msg, sender, *, private=False, group=True,
                 chat_id=LOON_GROUP, chat_title="Loon-0x00",
                 reply_msg=None, reply_exc=None):
        self.is_private = private
        self.is_group = group
        self.chat_id = chat_id
        self.message = msg
        self._sender = sender
        self._reply_msg = reply_msg
        self._reply_exc = reply_exc
        self._chat_title = chat_title

    async def get_sender(self):
        return self._sender

    async def get_reply_message(self):
        if self._reply_exc is not None:
            raise self._reply_exc
        return self._reply_msg

    async def get_chat(self):
        return types.SimpleNamespace(title=self._chat_title, id=self.chat_id)


def _reminders(bot):
    """机器人已发的提醒消息(去掉建话题时的说明头)。"""
    return [(p, t, kw) for (p, t, kw) in bot.sent if "在 Loon-0x00" in t]


class TestMentions(unittest.TestCase):
    """@ 判定:实体 + mentioned 标记。"""

    def setUp(self):
        self.ctx, self.main, self.bot, self.logs = _ctx()

    def test_mention_name_me(self):
        msg = _msg(entities=[MessageEntityMentionName(0, 9, ME_ID)])
        self.assertTrue(logic._mentions_me(msg))

    def test_mention_name_other(self):
        msg = _msg(entities=[MessageEntityMentionName(0, 9, 999)])
        self.assertFalse(logic._mentions_me(msg))

    def test_mention_username_match(self):
        msg = _msg(text="@Waylon_x 在吗",
                   entities=[MessageEntityMention(0, 9)])
        self.assertTrue(logic._mentions_me(msg))

    def test_mention_username_case_insensitive(self):
        msg = _msg(text="@WAYLON_X 在吗",
                   entities=[MessageEntityMention(0, 9)])
        self.assertTrue(logic._mentions_me(msg))

    def test_mention_username_other(self):
        msg = _msg(text="@someone 在吗",
                   entities=[MessageEntityMention(0, 8)])
        self.assertFalse(logic._mentions_me(msg))

    def test_mentioned_flag(self):
        self.assertTrue(logic._mentions_me(_msg(mentioned=True)))

    def test_plain_text_no_mention(self):
        self.assertFalse(logic._mentions_me(_msg(text="大家好")))


class TestReplies(unittest.IsolatedAsyncioTestCase):
    """回复判定:reply_to_msg_id 指回 用户 自己的消息。"""

    def setUp(self):
        self.ctx, self.main, self.bot, self.logs = _ctx()

    async def test_reply_to_me(self):
        ev = FakeEvent(_msg(reply_to=100), _sender(),
                       reply_msg=types.SimpleNamespace(sender_id=ME_ID))
        self.assertTrue(await logic._replies_to_me(ev))

    async def test_reply_to_other(self):
        ev = FakeEvent(_msg(reply_to=100), _sender(),
                       reply_msg=types.SimpleNamespace(sender_id=999))
        self.assertFalse(await logic._replies_to_me(ev))

    async def test_no_reply(self):
        ev = FakeEvent(_msg(), _sender())
        self.assertFalse(await logic._replies_to_me(ev))

    async def test_reply_lookup_fails(self):
        ev = FakeEvent(_msg(reply_to=100), _sender(),
                       reply_exc=ValueError("gone"))
        self.assertFalse(await logic._replies_to_me(ev))

    async def test_reply_msg_none(self):
        ev = FakeEvent(_msg(reply_to=100), _sender(), reply_msg=None)
        self.assertFalse(await logic._replies_to_me(ev))


class TestJumpUrlAndSnippet(unittest.TestCase):
    """跳转链接与原文摘要。"""

    def test_supergroup_url(self):
        self.assertEqual(
            logic._group_jump_url(-1001234567890, 123),
            "https://t.me/c/1234567890/123")
        self.assertEqual(
            logic._group_jump_url(-1005555555555, 777),
            "https://t.me/c/5555555555/777")

    def test_basic_group_no_url(self):
        self.assertIsNone(logic._group_jump_url(-12345, 1))

    def test_bad_input_no_url(self):
        self.assertIsNone(logic._group_jump_url("x", 1))
        self.assertIsNone(logic._group_jump_url(-1001234567890, "x"))

    def test_snippet_short(self):
        self.assertEqual(logic._reminder_snippet(_msg(text="123")), "123")

    def test_snippet_long_truncated(self):
        self.assertEqual(logic._reminder_snippet(_msg(text="x" * 250)),
                         "x" * 200 + "…")

    def test_snippet_media_only(self):
        self.assertEqual(logic._reminder_snippet(_msg(text="")),
                         "［媒体消息］")


class TestHandlerGating(unittest.IsolatedAsyncioTestCase):
    """handler 门控:只有被静音的人 @/回复 用户 才提醒。"""

    def setUp(self):
        self.ctx, self.main, self.bot, self.logs = _ctx(muted={SENDER_ID})
        self.sender = _sender()

    def _mention_event(self, **kw):
        msg = _msg(entities=[MessageEntityMention(0, 9)],
                   text="@Waylon_x 在吗")
        return FakeEvent(msg, self.sender, **kw)

    def _reply_event(self, **kw):
        msg = _msg(reply_to=100)
        return FakeEvent(msg, self.sender,
                         reply_msg=types.SimpleNamespace(sender_id=ME_ID), **kw)

    async def test_mention_muted_fires_exact_format(self):
        await logic.on_group_reminder(self._mention_event(), acct=self.main)
        rs = _reminders(self.bot)
        self.assertEqual(len(rs), 1)
        peer, text, kw = rs[0]
        self.assertEqual(peer, MAIN_GROUP)
        self.assertEqual(text, "🔔 测试用户在 Loon-0x00 @了你\n「@Waylon_x 在吗」")
        btn = kw["buttons"][0][0]
        self.assertEqual(btn.text, "查看原消息")
        # Telethon 1.46 的 Button.url 是 KeyboardInlineButton,链接在 .type.url
        self.assertEqual(btn.type.url, "https://t.me/c/5555555555/777")
        self.assertEqual(kw["reply_to"], self.ctx.state["reminder_topic"])

    async def test_reply_muted_fires(self):
        await logic.on_group_reminder(self._reply_event(), acct=self.main)
        rs = _reminders(self.bot)
        self.assertEqual(len(rs), 1)
        self.assertEqual(rs[0][1], "🔔 测试用户在 Loon-0x00 回复了你\n「123」")

    async def test_reply_takes_precedence_over_mention(self):
        msg = _msg(reply_to=100, text="@Waylon_x 在吗",
                   entities=[MessageEntityMention(0, 9)])
        ev = FakeEvent(msg, self.sender,
                       reply_msg=types.SimpleNamespace(sender_id=ME_ID))
        await logic.on_group_reminder(ev, acct=self.main)
        rs = _reminders(self.bot)
        self.assertEqual(len(rs), 1)
        self.assertIn("回复了你", rs[0][1])

    async def test_non_muted_no_fire(self):
        self.ctx.muted_ids = set()
        logic.C.muted_ids = set()
        await logic.on_group_reminder(self._mention_event(), acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_private_no_fire(self):
        ev = self._mention_event(private=True, group=False)
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_known_group_no_fire(self):
        ev = self._mention_event(chat_id=MAIN_GROUP, chat_title="The Lobby")
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_handoff_group_no_fire(self):
        self.ctx.HANDOFF_ID = -1007777777777
        ev = self._mention_event(chat_id=-1007777777777, chat_title="中转")
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_service_message_no_fire(self):
        ev = self._mention_event()
        ev.message.action = types.SimpleNamespace()
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_bot_sender_no_fire(self):
        ev = self._mention_event()
        ev._sender = _sender(bot=True)
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_self_sender_no_fire(self):
        ev = self._mention_event()
        ev._sender = _sender(uid=ME_ID, first="大宝贝")
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_no_trigger_no_fire(self):
        ev = FakeEvent(_msg(text="大家好"), self.sender)
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(_reminders(self.bot), [])

    async def test_duplicate_fires_once(self):
        ev = self._mention_event()
        await logic.on_group_reminder(ev, acct=self.main)
        await logic.on_group_reminder(ev, acct=self.main)
        self.assertEqual(len(_reminders(self.bot)), 1)


class TestReminderTopic(unittest.IsolatedAsyncioTestCase):
    """提醒话题:建一次、不进私聊路由映射、复用已有话题。"""

    def setUp(self):
        self.ctx, self.main, self.bot, self.logs = _ctx(muted={SENDER_ID})

    async def test_create_once_and_reuse(self):
        tid1 = await logic.ensure_reminder_topic()
        tid2 = await logic.ensure_reminder_topic()
        self.assertEqual(tid1, tid2)
        self.assertEqual(self.bot.topic_titles,
                         [(MAIN_GROUP, "🔔 群提醒")])
        self.assertEqual(self.ctx.state["reminder_topic"], tid1)

    async def test_not_in_dm_routing(self):
        tid = await logic.ensure_reminder_topic()
        # 提醒话题不在任何账号的 topics 映射里,话题里的回复不会路由到私聊
        self.assertNotIn(tid, self.main.topics.values())
        acct, user_id, mirror = logic._topic_owner(MAIN_GROUP, tid)
        self.assertIsNone(acct)
        self.assertIsNone(user_id)
        self.assertFalse(mirror)


class TestMutedSet(unittest.IsolatedAsyncioTestCase):
    """静音名单:启动扫描 + maybe_archive 追加。"""

    def setUp(self):
        self.ctx, self.main, self.bot, self.logs = _ctx()

    async def test_rebuild_from_archived_dialogs(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        future = now + datetime.timedelta(days=365)
        past = now - datetime.timedelta(days=1)
        self.main.client.dialogs = [
            _dialog(SENDER_ID, future),          # 已归档+已静音 -> 进
            _dialog(111, None),                  # 没静音 -> 不进
            _dialog(222, past),                  # 静音已过期 -> 不进
            _dialog(333, future, is_user=False),  # 群/频道 -> 不进
            _dialog(ME_ID, future),              # 自己 -> 不进
            _dialog(BOT_ID, future),             # 机器人 -> 不进
        ]
        found = await logic._rebuild_muted_ids()
        self.assertEqual(found, {SENDER_ID})
        self.assertEqual(self.ctx.state["muted_ids"], [SENDER_ID])

    async def test_maybe_archive_records_muted_id(self):
        sender = _sender(uid=555, first="陌生人")
        await logic.maybe_archive(sender, self.main)
        self.assertIn(555, logic._muted_ids())
        self.assertIn(555, self.ctx.state["muted_ids"])

    async def test_init_builds_names_scan_and_topic(self):
        self.main.client.me_username = "Waylon_x"
        now = datetime.datetime.now(datetime.timezone.utc)
        self.main.client.dialogs = [
            _dialog(SENDER_ID, now + datetime.timedelta(days=365)),
        ]
        await logic._group_reminder_init()
        self.assertEqual(logic.C.mention_usernames, {"waylon_x"})
        self.assertEqual(logic._muted_ids(), {SENDER_ID})
        self.assertTrue(logic.C._reminder_init_done)
        self.assertIn("reminder_topic", self.ctx.state)
        self.assertEqual(self.bot.topic_titles,
                         [(MAIN_GROUP, "🔔 群提醒")])


if __name__ == "__main__":
    unittest.main()
