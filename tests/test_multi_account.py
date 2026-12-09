#!/usr/bin/env python3
"""多账号支持离线测试(2026-12-05):纯逻辑,不连 Telegram,不用真实 session。

覆盖:state 迁移、账号配置解析(含 label 兜底与标题前缀派生)、多账号话题
路由、回复按账号发送、同步映射隔离、按钮 callback 解析(含旧格式兼容)、
/dmN 账号解析、check_missed 去重正则、register() 的 handler 注册数量。

跑法: python -m unittest test_multi_account -v   (需要 telethon 环境)
"""

import asyncio
import copy
import datetime
import os
import sys
import types
import unittest

from telethon.errors import ReactionsTooManyError
from telethon.tl.types import (
    MessageActionTopicCreate, ReactionEmoji, UserStatusOffline,
    UserStatusOnline, UserStatusRecently)

BASE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(BASE, "relay_logic.py")):
    BASE = os.path.dirname(BASE)  # 仓库布局:测试在 tests/ 下,源码在上一级
sys.path.insert(0, os.path.join(BASE, "hot"))  # 本地 spam_filter.py 在 hot/ 下
sys.path.insert(0, BASE)  # 根目录的 relay_logic.py 优先于 hot/ 旧版

import relay_state
import relay_logic as logic

logic.MIRROR_MUTE_SETTLE_SEC = 0  # 测试不等推送生效等待(专用顺序测试会临时改回)


# ---------- 假客户端/假上下文 ----------

class FakeSent:
    def __init__(self, mid, reply_to=None):
        self.id = mid
        self.reply_to = reply_to


def _landed_reply(rt_id):
    """模拟正常落进话题的返回消息 reply_to 形状(2026-12-05 实测:
    reply_to_msg_id=话题ID, forum_topic=True)。"""
    if rt_id is None:
        return None
    return types.SimpleNamespace(
        reply_to_msg_id=int(rt_id), reply_to_top_id=None, forum_topic=True)


class FakeClient:
    """记录所有调用的假 Telethon 客户端。"""

    def __init__(self, name):
        self.name = name
        self.calls = []
        self.handlers = []
        self._next_id = 1000

    def _nid(self):
        self._next_id += 1
        return self._next_id

    async def send_message(self, peer, text, **kw):
        self.calls.append(("send_message", peer, text))
        return FakeSent(self._nid(), _landed_reply(kw.get("reply_to")))

    async def send_file(self, peer, media, **kw):
        self.calls.append(("send_file", peer, media))
        return FakeSent(self._nid(), _landed_reply(kw.get("reply_to")))

    async def edit_message(self, peer, mid, **kw):
        self.calls.append(("edit_message", peer, mid))

    async def delete_messages(self, peer, ids, **kw):
        self.calls.append(("delete_messages", peer, ids))

    async def get_entity(self, uid):
        self.calls.append(("get_entity", uid))
        return types.SimpleNamespace(id=int(uid) if str(uid).isdigit() else 1,
                                     first_name="测试", last_name="", username=None)

    async def get_input_entity(self, x):
        return ("peer", x)

    async def get_messages(self, peer, ids=None):
        self.calls.append(("get_messages", peer, ids))
        if ids is None:
            return None
        if isinstance(ids, (list, tuple)):
            return [types.SimpleNamespace(
                id=int(i), text=f"假消息{i}", entities=None, media=None,
                reply_to=None, action=None, out=False) for i in ids]
        return types.SimpleNamespace(
            id=ids, text="假消息", entities=None, media=None, reply_to=None)

    async def send_read_acknowledge(self, peer, max_id=None):
        self.calls.append(("read_ack", peer, max_id))

    async def __call__(self, request):
        self.calls.append(("tl", type(request).__name__))
        return types.SimpleNamespace(updates=[])

    def add_event_handler(self, cb, event):
        self.handlers.append((cb, event))

    def remove_event_handler(self, cb):
        self.handlers = [h for h in self.handlers if h[0] is not cb]


class StatusClient(FakeClient):
    """旁观者查询用假客户端:get_entity 返回带指定 status 的实体。"""

    def __init__(self, name, status, connected=True):
        super().__init__(name)
        self._status = status
        self._connected = connected

    def is_connected(self):
        return self._connected

    async def get_entity(self, uid):
        self.calls.append(("get_entity", uid))
        return types.SimpleNamespace(
            id=int(uid), first_name="目标", last_name="", username=None,
            status=self._status)


class AuthClient(FakeClient):
    """目标账号自查用假客户端:GetAuthorizations 返回指定会话列表。"""

    def __init__(self, name, authorizations):
        super().__init__(name)
        self._auths = authorizations

    async def __call__(self, request):
        self.calls.append(("tl", type(request).__name__))
        return types.SimpleNamespace(authorizations=self._auths)


MAIN_GROUP = -1001234567890
ALT_GROUP = -1009999999999


def make_acct(tag, label, prefix, me_id, group_id=MAIN_GROUP, mirror=False):
    return types.SimpleNamespace(
        tag=tag, label=label, title_prefix=prefix, session_name="relay" if tag == "main" else "relay2",
        group_id=group_id, mirror_enabled=mirror,
        presence_window_min=10, presence_poll_sec=60, mirror_backfill=False,
        presence_active=False, presence_last_signal=0.0,
        mirror_pending=[], relay_sent_ids=set(),
        client=FakeClient(tag), me_id=me_id,
        topics={}, blocked={}, quarantined={}, titles={},
        fwd_map={}, sent_map={}, sync_map={}, sync_rev={}, sync_index={},
        mirror_topics={}, mirror_titles={}, mirror_fwd_map={}, mirror_sent_map={},
        mirror_sync_map={}, mirror_sync_rev={}, mirror_sync_index={},
        spam_topic=22 if tag == "main" else 33,
        verified_topics=set(), mirror_verified_topics=set(),
        inbound_q=asyncio.Queue(), outbound_q=asyncio.Queue(),
        inbound_lock=asyncio.Lock(), outbound_lock=asyncio.Lock(),
        bot_peer=None, handoff_peer=None,
    )


def make_ctx():
    main = make_acct("main", "", "", 111)  # 主账号默认无 label、无前缀
    alt = make_acct("alt", "二号", "二号·", 222, group_id=ALT_GROUP, mirror=True)
    logs = []
    ctx = types.SimpleNamespace(
        accounts={"main": main, "alt": alt},
        main_acct=main,
        user_client=main.client,
        bot_client=FakeClient("bot"),
        state={"accounts": {"main": {"spam_topic": 22}, "alt": {"spam_topic": 33}}},
        topics=main.topics, blocked=main.blocked, spam_seen=[],
        fwd_map=main.fwd_map, sent_map=main.sent_map, titles=main.titles,
        STATE_PATH="/tmp/test-state3.json",
        GROUP_ID=-1001234567890, BOT_ID=123456789, BOT_TOKEN="x",
        HANDOFF_ID=None, IGNORE_IDS=set(),
        topic_lock=asyncio.Lock(),
        inbound_lock=main.inbound_lock, outbound_lock=main.outbound_lock,
        inbound_q=main.inbound_q, outbound_q=main.outbound_q,
        skip_bot_relay=set(), verified_topics=main.verified_topics,
        log=lambda *a: logs.append(a),
        dedup_log=lambda line: logs.append(("dedup", line)),
        save_json=lambda p, d: logs.append(("save", p)),
        is_spam=lambda t: False,
        ME_ID=111, ME_IDS={111, 222},
        BOT_PEER=None, HANDOFF_PEER=None,
        request_reload=None,
        start_ts=0,
    )
    return ctx, main, alt, logs


OLD_STATE = {
    "topics": {"1001": 4, "1002": 11},
    "blocked": {"2001": {"name": "甲", "at": "2026-11-13 21:43"}},
    "spam_seen": [1, 2],
    "fwd_map": {"1277": 11296},
    "sent_map": {"11299": 1280},
    "spam_topic": 22,
    "titles": {"1001": "某人"},
    "sync_map": {"1734": ["out", 1001, 11553]},
    "sync_rev": {"1001:11554": 1735},
    "quarantined": {},
    "update_check_sha": "abc",
}


class TestMigration(unittest.TestCase):
    def test_old_to_new(self):
        s = copy.deepcopy(OLD_STATE)
        self.assertTrue(relay_state.migrate_state(s))
        main = s["accounts"]["main"]
        self.assertEqual(main["topics"], {"1001": 4, "1002": 11})
        self.assertEqual(main["blocked"], {"2001": {"name": "甲", "at": "2026-11-13 21:43"}})
        self.assertEqual(main["fwd_map"], {"1277": 11296})
        self.assertEqual(main["sync_map"], {"1734": ["out", 1001, 11553]})
        # 旧版全局 spam_topic 迁到主账号名下(每群一个垃圾话题)
        self.assertEqual(main["spam_topic"], 22)
        # 镜像侧映射补空
        self.assertEqual(main["mirror_topics"], {})
        self.assertEqual(main["mirror_sync_map"], {})
        # 全局键保持平铺
        self.assertEqual(s["update_check_sha"], "abc")
        self.assertEqual(s["spam_seen"], [1, 2])
        # 顶层不再有按账号键
        for k in relay_state.ACCOUNT_STATE_KEYS:
            self.assertNotIn(k, s)

    def test_idempotent(self):
        s = copy.deepcopy(OLD_STATE)
        relay_state.migrate_state(s)
        snapshot = copy.deepcopy(s)
        self.assertFalse(relay_state.migrate_state(s))
        self.assertEqual(s, snapshot)

    def test_new_structure_fills_missing_keys(self):
        s = {"accounts": {"alt": {"topics": {"9": 9}}}}
        self.assertTrue(relay_state.migrate_state(s))
        self.assertEqual(s["accounts"]["alt"]["topics"], {"9": 9})
        for k in relay_state.ACCOUNT_STATE_KEYS:
            self.assertIn(k, s["accounts"]["alt"])

    def test_fresh_state(self):
        s = {}
        self.assertTrue(relay_state.migrate_state(s))
        self.assertEqual(s["accounts"]["main"]["topics"], {})


class TestAccountConfigs(unittest.TestCase):
    def test_no_accounts_key(self):
        cfgs = relay_state.account_configs({"group_id": 1})
        self.assertEqual(len(cfgs), 1)
        self.assertEqual(cfgs[0]["tag"], "main")
        self.assertEqual(cfgs[0]["session"], "relay")
        # 主账号默认无 label、无标题前缀(现有话题标题不变)
        self.assertEqual(cfgs[0]["label"], "")
        self.assertEqual(cfgs[0]["title_prefix"], "")
        # 主账号群 = 顶层 group_id,镜像默认关
        self.assertEqual(cfgs[0]["group_id"], 1)
        self.assertFalse(cfgs[0]["mirror"])

    def test_group_and_mirror_defaults(self):
        cfg = {"group_id": -1001, "accounts": [
            {"tag": "main", "session": "relay"},
            {"tag": "alt", "session": "relay2", "group_id": -1002},
            {"tag": "third", "session": "relay3", "mirror": False,
             "presence_window_min": 5, "presence_poll_sec": 30,
             "mirror_backfill": True},
        ]}
        cfgs = relay_state.account_configs(cfg)
        # 主账号没配 group_id -> 顶层;镜像默认关
        self.assertEqual(cfgs[0]["group_id"], -1001)
        self.assertFalse(cfgs[0]["mirror"])
        # 非主账号配了自己的群;镜像默认开
        self.assertEqual(cfgs[1]["group_id"], -1002)
        self.assertTrue(cfgs[1]["mirror"])
        self.assertEqual(cfgs[1]["presence_window_min"], 10)
        self.assertEqual(cfgs[1]["presence_poll_sec"], 60)
        self.assertFalse(cfgs[1]["mirror_backfill"])
        # 显式关镜像 + 自定义在用检测参数
        self.assertEqual(cfgs[2]["group_id"], -1001)  # 没配 -> 顶层(共用主群)
        self.assertFalse(cfgs[2]["mirror"])
        self.assertEqual(cfgs[2]["presence_window_min"], 5)
        self.assertEqual(cfgs[2]["presence_poll_sec"], 30)
        self.assertTrue(cfgs[2]["mirror_backfill"])

    def test_alt_disabled(self):
        cfg = {"accounts": [
            {"tag": "main", "enabled": True},
            {"tag": "alt", "enabled": False},
        ]}
        cfgs = relay_state.account_configs(cfg)
        self.assertEqual([c["tag"] for c in cfgs], ["main"])

    def test_alt_enabled(self):
        cfg = {"accounts": [
            {"tag": "main", "session": "relay"},
            {"tag": "alt", "label": "二号", "session": "relay2"},
        ]}
        cfgs = relay_state.account_configs(cfg)
        self.assertEqual(len(cfgs), 2)
        # 前缀由 label 派生:label + "·"
        self.assertEqual(cfgs[1]["label"], "二号")
        self.assertEqual(cfgs[1]["title_prefix"], "二号·")
        self.assertEqual(cfgs[1]["session"], "relay2")
        # 主账号没配 label → 无前缀
        self.assertEqual(cfgs[0]["label"], "")
        self.assertEqual(cfgs[0]["title_prefix"], "")

    def test_label_empty_no_prefix(self):
        # 没配 label 的账号:配置阶段 label 与前缀都为空,
        # 登录后核心用 Telegram 显示名兜底 label(见 fallback_label)。
        cfg = {"accounts": [
            {"tag": "main", "session": "relay"},
            {"tag": "alt", "session": "relay2"},
        ]}
        cfgs = relay_state.account_configs(cfg)
        self.assertEqual(cfgs[1]["label"], "")
        self.assertEqual(cfgs[1]["title_prefix"], "")

    def test_main_with_label_gets_prefix(self):
        cfg = {"accounts": [{"tag": "main", "label": "主号昵称", "session": "relay"}]}
        cfgs = relay_state.account_configs(cfg)
        self.assertEqual(cfgs[0]["title_prefix"], "主号昵称·")

    def test_all_disabled_fallback(self):
        cfg = {"accounts": [{"tag": "alt", "enabled": False}]}
        cfgs = relay_state.account_configs(cfg)
        self.assertEqual(cfgs[0]["tag"], "main")


class TestFallbackLabel(unittest.TestCase):
    def test_first_and_last(self):
        u = types.SimpleNamespace(first_name="用户", last_name="Brooks", username="x", id=1)
        self.assertEqual(relay_state.fallback_label(u), "用户 Brooks")

    def test_first_only(self):
        u = types.SimpleNamespace(first_name="主号", last_name=None, username="x", id=1)
        self.assertEqual(relay_state.fallback_label(u), "主号")

    def test_username_fallback(self):
        u = types.SimpleNamespace(first_name="", last_name="", username="waylon_x", id=1)
        self.assertEqual(relay_state.fallback_label(u), "waylon_x")

    def test_id_fallback(self):
        u = types.SimpleNamespace(first_name=None, last_name=None, username=None, id=111222333)
        self.assertEqual(relay_state.fallback_label(u), "111222333")


class TestDmAccountForCmd(unittest.TestCase):
    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx

    def test_dm_main(self):
        self.assertIs(logic._dm_account_for_cmd("/dm"), self.main)

    def test_dm2_alt(self):
        self.assertIs(logic._dm_account_for_cmd("/dm2"), self.alt)

    def test_dm3_not_enabled(self):
        self.assertIs(logic._dm_account_for_cmd("/dm3"), False)

    def test_not_dm_cmd(self):
        self.assertIsNone(logic._dm_account_for_cmd("/topics"))
        self.assertIsNone(logic._dm_account_for_cmd("/dmx"))
        self.assertIsNone(logic._dm_account_for_cmd(""))

    def test_acct_index(self):
        self.assertEqual(logic._acct_index(self.main), 0)
        self.assertEqual(logic._acct_index(self.alt), 1)


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        # 同一个人 555 同时跟两个号聊,各有话题
        self.main.topics["555"] = 100
        self.alt.topics["555"] = 200
        self.main.topics["666"] = 101

    def test_topic_owner_no_crosstalk(self):
        # 话题号只在群内唯一:按 (群, 话题) 查
        acct, uid, mirror = logic._topic_owner(MAIN_GROUP, 100)
        self.assertIs(acct, self.main)
        self.assertEqual(uid, 555)
        self.assertFalse(mirror)
        acct, uid, mirror = logic._topic_owner(ALT_GROUP, 200)
        self.assertIs(acct, self.alt)
        self.assertEqual(uid, 555)
        self.assertFalse(mirror)
        # 同一个话题号在别的群查不到(不串群)
        acct, uid, mirror = logic._topic_owner(MAIN_GROUP, 200)
        self.assertIsNone(acct)
        acct, uid, mirror = logic._topic_owner(ALT_GROUP, 999)
        self.assertIsNone(acct)
        self.assertIsNone(uid)

    def test_sync_pair_lookup_across_accounts(self):
        self.main.sync_map["5001"] = ["out", 555, 77]
        self.alt.sync_map["5002"] = ["in", 555, 77]  # 同一私聊消息号 77,不同账号
        acct, pair, mirror = logic._sync_pair_by_topic(MAIN_GROUP, 5001)
        self.assertIs(acct, self.main)
        self.assertFalse(mirror)
        acct, pair, mirror = logic._sync_pair_by_topic(ALT_GROUP, 5002)
        self.assertIs(acct, self.alt)
        self.assertFalse(mirror)
        acct, pair, mirror = logic._sync_pair_by_topic(ALT_GROUP, 5003)
        self.assertIsNone(acct)

    def test_resolve_anchor_isolated(self):
        self.main.sent_map["77"] = 5001
        self.alt.sent_map["77"] = 5002
        self.assertEqual(logic.resolve_anchor(77, self.main), 5001)
        self.assertEqual(logic.resolve_anchor(77, self.alt), 5002)
        self.alt.fwd_map["5002"] = 77
        self.assertEqual(logic.resolve_quote_dm(5002, self.alt), 77)
        self.assertIsNone(logic.resolve_quote_dm(5002, self.main))

    def test_remember_forget_sync_pair_isolated(self):
        logic._remember_sync_pair(6001, 555, 88, "in", self.main)
        logic._remember_sync_pair(6002, 555, 88, "in", self.alt)
        self.assertEqual(self.main.sync_rev["555:88"], 6001)
        self.assertEqual(self.alt.sync_rev["555:88"], 6002)
        self.assertEqual(self.main.sync_index[88], {555})
        logic._forget_sync_pair(user_id=555, dm_msg_id=88, acct=self.main)
        self.assertNotIn("555:88", self.main.sync_rev)
        self.assertEqual(self.alt.sync_rev["555:88"], 6002)  # 副账号的不受影响

    def test_parse_callback_new_and_legacy(self):
        kind, action, acct, uid = logic._parse_callback("t:block:alt:123")
        self.assertEqual((kind, action, uid), ("t", "block", 123))
        self.assertIs(acct, self.alt)
        kind, action, acct, uid = logic._parse_callback("q:release:main:456")
        self.assertIs(acct, self.main)
        # 旧格式(升级前已发出的按钮)默认主账号
        kind, action, acct, uid = logic._parse_callback("t:report:789")
        self.assertEqual((kind, action, uid), ("t", "report", 789))
        self.assertIs(acct, self.main)
        # 非法数据
        self.assertIsNone(logic._parse_callback("x:block:1"))
        self.assertIsNone(logic._parse_callback("t:block:abc"))
        self.assertIsNone(logic._parse_callback(""))


class TestAsyncRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        self.main.topics["555"] = 100
        self.alt.topics["555"] = 200

    async def test_send_outbound_uses_topic_account(self):
        msg = types.SimpleNamespace(id=900, text="你好", entities=None,
                                    media=None, reply_to_msg_id=None)
        await logic.send_outbound(msg, 555, 200, self.alt)
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1], 555)
        self.assertEqual([c for c in self.main.client.calls if c[0] == "send_message"], [])
        # 映射记在副账号名下
        self.assertTrue(self.alt.sent_map)
        self.assertFalse(self.main.sent_map)

    async def test_on_bot_incoming_routes_reply_to_alt(self):
        reply_to = types.SimpleNamespace(reply_to_top_id=200, forum_topic=True)
        msg = types.SimpleNamespace(
            id=901, text="回复副账号话题", entities=None, media=None,
            reply_to=reply_to, reply_to_msg_id=None, action=None, date=None)
        sender = types.SimpleNamespace(id=222)  # 用户 用副账号在群里打字

        class Ev:
            is_private = False
            chat_id = ALT_GROUP  # 副账号自己的群
            message = msg

            async def get_sender(self):
                return sender

        await logic.on_bot_incoming(Ev())
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1], 555)
        self.assertEqual([c for c in self.main.client.calls if c[0] == "send_message"], [])

    async def test_quarantine_typed_unblock_resolves_account(self):
        self.alt.blocked["777"] = {"name": "某人", "at": "2026-12-05 00:00"}
        await logic.quarantine_command(22, 777, "/unblock")  # 不给 acct,自动找
        self.assertNotIn("777", self.alt.blocked)
        tl = [c for c in self.alt.client.calls if c[0] == "tl"]
        self.assertEqual(tl[0][1], "UnblockRequest")
        self.assertEqual([c for c in self.main.client.calls if c[0] == "tl"], [])

    async def test_register_handler_counts(self):
        async def _noop():
            return None

        orig_loop, orig_cmds = logic._update_loop, logic._set_bot_commands
        orig_cfg = logic._cfg
        logic._update_loop = _noop
        logic._set_bot_commands = _noop
        # 显式开在用暂停(默认已改关),不依赖同目录 relay.json 的实际值
        logic._cfg = lambda k, d=None: True if k == "presence_pause" else orig_cfg(k, d)
        try:
            handlers = logic.register(self.ctx)
        finally:
            logic._update_loop, logic._set_bot_commands = orig_loop, orig_cmds
            logic._cfg = orig_cfg
        # 每账号 7 个 userbot handler + 机器人 4 个
        self.assertEqual(len(handlers), 7 * 2 + 4)
        self.assertEqual(len(self.main.client.handlers), 7)
        self.assertEqual(len(self.alt.client.handlers), 7)
        self.assertEqual(len(self.ctx.bot_client.handlers), 4)
        # 热重载移除路径:返回的 (client, cb) 必须能逐个摘掉
        for client, cb in handlers:
            client.remove_event_handler(cb)
        self.assertEqual(self.main.client.handlers, [])
        self.assertEqual(self.alt.client.handlers, [])
        # 在用检测轮询任务:alt 开了镜像应有一个,收尾取消
        self.assertEqual(len(self.ctx._presence_tasks), 1)
        for t in self.ctx._presence_tasks:
            t.cancel()


class TestCheckMissedRegex(unittest.TestCase):
    def test_forward_re(self):
        import check_missed
        m = check_missed.FORWARD_RE.search("[2026-12-05 10:00:00] 转发私聊 user=555 -> topic=100 msg=42")
        self.assertEqual((m.group(1), m.group(2), m.group(3)), ("555", "42", None))
        m = check_missed.FORWARD_RE.search("[2026-12-05 10:00:00] 转发私聊 user=555 -> topic=200 msg=42 acct=alt")
        self.assertEqual((m.group(1), m.group(2), m.group(3)), ("555", "42", "alt"))
        m = check_missed.FORWARD_RE.search("垃圾私聊 user=9 -> spam topic=22 msg=7 acct=alt")
        self.assertEqual(m.group(3), "alt")


class TestMirrorRouting(unittest.IsolatedAsyncioTestCase):
    """镜像:非主账号消息进自己群后同步一份到 The Lobby,副本可回复。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        # 对方 555:自己群话题 200,The Lobby 镜像话题 300(都已验活)
        self.alt.topics["555"] = 200
        self.alt.verified_topics.add("555")
        self.alt.titles["555"] = "二号·对方"
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_verified_topics.add("555")
        self.alt.mirror_titles["555"] = "二号·对方"
        self.sender = types.SimpleNamespace(
            id=555, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    def _dm_msg(self, mid=42, text="你好"):
        return types.SimpleNamespace(
            id=mid, text=text, entities=None, media=None, reply_to=None,
            date=None, fwd_from=None, out=False)

    async def test_inbound_mirrored_to_lobby(self):
        await logic.post_inbound(self.sender, self._dm_msg(), 200, self.alt)
        await logic._mirror_inbound(self.sender, self._dm_msg(), self.alt)
        bot_sends = [c for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        peers = [c[1] for c in bot_sends]
        self.assertEqual(peers, [ALT_GROUP, MAIN_GROUP])  # 先自己群,再镜像
        # 两侧映射各记各的
        self.assertTrue(self.alt.fwd_map)
        self.assertTrue(self.alt.mirror_fwd_map)
        self.assertEqual(self.alt.sync_rev.get("555:42"), list(self.alt.fwd_map.keys())[0] and int(list(self.alt.fwd_map.keys())[0]))
        self.assertTrue(self.alt.mirror_sync_rev.get("555:42"))

    async def test_reply_in_lobby_mirror_routes_and_cross_posts(self):
        reply_to = types.SimpleNamespace(reply_to_top_id=300, forum_topic=True)
        msg = types.SimpleNamespace(
            id=902, text="在 The Lobby 回复", entities=None, media=None,
            reply_to=reply_to, reply_to_msg_id=None, action=None, date=None)
        sender = types.SimpleNamespace(id=111)  # 用户 用主账号在 The Lobby 打字

        class Ev:
            is_private = False
            chat_id = MAIN_GROUP
            message = msg

            async def get_sender(self):
                return sender

        await logic.on_bot_incoming(Ev())
        # 用副账号发给对方,再由副账号 userbot 直发自己群(纯内容,无前缀)
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0][1], 555)
        self.assertEqual(sends[1][1], ALT_GROUP)
        self.assertEqual(sends[1][2], "在 The Lobby 回复")
        # 记在镜像侧映射
        self.assertTrue(self.alt.mirror_sent_map)
        # 机器人不再往副账号自己群发「📤 我:」副本
        bot_sends = [c for c in self.ctx.bot_client.calls
                     if c[0] == "send_message" and c[1] == ALT_GROUP]
        self.assertEqual(bot_sends, [])
        self.assertTrue(self.alt.sent_map)
        # userbot 直发的副本已登记防回环
        copy_id = list(self.alt.sent_map.values())[0]
        self.assertIn((ALT_GROUP, copy_id), self.ctx.skip_bot_relay)

    async def test_topic_owner_mirror_in_lobby(self):
        acct, uid, mirror = logic._topic_owner(MAIN_GROUP, 300)
        self.assertIs(acct, self.alt)
        self.assertEqual(uid, 555)
        self.assertTrue(mirror)
        # 同话题号在副账号群里查不到(不串)
        acct, uid, mirror = logic._topic_owner(ALT_GROUP, 300)
        self.assertIsNone(acct)


class TestThreeWaySync(unittest.IsolatedAsyncioTestCase):
    """三向同步:私聊 ↔ 自己群副本 ↔ The Lobby 镜像副本。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        # 一条入站消息 dm=42:自己群副本 7001,镜像副本 7002
        logic._remember_sync_pair(7001, 555, 42, "in", self.alt)
        logic._remember_sync_pair(7002, 555, 42, "in", self.alt, mirror=True)
        # 一条出站消息 dm=43:自己群副本 7003,镜像副本 7004
        logic._remember_sync_pair(7003, 555, 43, "out", self.alt)
        logic._remember_sync_pair(7004, 555, 43, "out", self.alt, mirror=True)

    def test_copies_of_both_sides(self):
        copies = logic._copies_of(self.alt, 555, 42)
        self.assertEqual(copies, [(ALT_GROUP, 7001, False), (MAIN_GROUP, 7002, True)])
        self.assertEqual(logic._sibling_copy(self.alt, 555, 42, False), 7002)
        self.assertEqual(logic._sibling_copy(self.alt, 555, 42, True), 7001)

    async def test_dm_edit_syncs_both_copies(self):
        sender = types.SimpleNamespace(id=555, bot=False)
        msg = types.SimpleNamespace(id=42, text="改过的", entities=None, media=None, date=None)

        class Ev:
            is_private = True
            message = msg

            async def get_sender(self):
                return sender

        await logic.on_user_edited(Ev(), self.alt)
        edits = [c for c in self.ctx.bot_client.calls if c[0] == "edit_message"]
        self.assertEqual({(c[1], c[2]) for c in edits},
                         {(ALT_GROUP, 7001), (MAIN_GROUP, 7002)})

    async def test_dm_delete_syncs_both_copies(self):
        class Ev:
            chat_id = None
            deleted_ids = [42]

        await logic.on_user_deleted(Ev(), self.alt)
        dels = [c for c in self.alt.client.calls if c[0] == "delete_messages"]
        self.assertEqual({(c[1], c[2]) for c in dels},
                         {(ALT_GROUP, 7001), (MAIN_GROUP, 7002)})
        self.assertNotIn("555:42", self.alt.sync_rev)
        self.assertNotIn("555:42", self.alt.mirror_sync_rev)

    async def test_group_delete_out_syncs_dm_and_sibling(self):
        class Ev:
            chat_id = MAIN_GROUP
            deleted_ids = [7004]  # 在 The Lobby 删了镜像副本(out)

        await logic.on_bot_deleted(Ev())
        # 私聊里的对应消息被删;自己群的副本(userbot 直发)由发送者本人删
        dm_dels = [c for c in self.alt.client.calls if c[0] == "delete_messages"]
        self.assertEqual([(c[1], c[2]) for c in dm_dels],
                         [(555, 43), (ALT_GROUP, [7003])])
        bot_dels = [c for c in self.ctx.bot_client.calls if c[0] == "delete_messages"]
        self.assertEqual(bot_dels, [])
        # 两侧映射都清了
        self.assertNotIn("7003", self.alt.sync_map)
        self.assertNotIn("7004", self.alt.mirror_sync_map)

    async def test_group_delete_in_only_forgets_own_side(self):
        class Ev:
            chat_id = ALT_GROUP
            deleted_ids = [7001]  # 在自己群删了对方发来的副本(in)

        await logic.on_bot_deleted(Ev())
        # 不删对方私聊原消息、不动镜像副本
        self.assertEqual([c for c in self.alt.client.calls if c[0] == "delete_messages"], [])
        self.assertEqual([c for c in self.ctx.bot_client.calls if c[0] == "delete_messages"], [])
        self.assertNotIn("7001", self.alt.sync_map)
        self.assertIn("7002", self.alt.mirror_sync_map)


class TestAntiRecall(unittest.IsolatedAsyncioTestCase):
    """防撤回(2026-12-05):对方删自己私聊消息时保留话题副本并标记。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        self.alt.topics["555"] = 88
        self.alt.mirror_topics["555"] = 99
        # 入站消息 dm=42:自己群副本 7001,镜像副本 7002
        logic._remember_sync_pair(7001, 555, 42, "in", self.alt)
        logic._remember_sync_pair(7002, 555, 42, "in", self.alt, mirror=True)
        # 记录编辑调用的文字(FakeClient 默认只记 peer/mid)
        self.edits = []
        bot = self.ctx.bot_client
        orig_edit = bot.edit_message

        async def edit_rec(peer, mid, **kw):
            self.edits.append((peer, mid, kw.get("text")))
            await orig_edit(peer, mid, **kw)

        bot.edit_message = edit_rec

    def _ev(self):
        class Ev:
            chat_id = None
            deleted_ids = [42]

        return Ev()

    async def test_off_keeps_original_delete_behavior(self):
        self.ctx.anti_recall = False
        await logic.on_user_deleted(self._ev(), self.alt)
        dels = [c for c in self.alt.client.calls if c[0] == "delete_messages"]
        self.assertEqual({(c[1], c[2]) for c in dels},
                         {(ALT_GROUP, 7001), (MAIN_GROUP, 7002)})
        self.assertEqual(self.edits, [])
        self.assertNotIn("555:42", self.alt.sync_rev)

    async def test_on_text_copy_marked_both_sides(self):
        self.ctx.anti_recall = True
        await logic.on_user_deleted(self._ev(), self.alt)
        # 副本不删
        self.assertEqual([c for c in self.alt.client.calls if c[0] == "delete_messages"], [])
        self.assertEqual([c for c in self.ctx.bot_client.calls if c[0] == "delete_messages"], [])
        # 两侧副本都编辑追加标记(FakeClient.get_messages 返回 text="假消息")
        self.assertEqual({(p, m) for p, m, _t in self.edits},
                         {(ALT_GROUP, 7001), (MAIN_GROUP, 7002)})
        for _p, _m, t in self.edits:
            self.assertTrue(t.endswith("（对方已撤回）"), t)
        # 不发提示消息
        notes = [c for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertEqual(notes, [])
        # 同步映射已清(防重复标记)
        self.assertNotIn("555:42", self.alt.sync_rev)
        self.assertNotIn("555:42", self.alt.mirror_sync_rev)
        # 日志有防撤回记录
        self.assertTrue(any("防撤回:保留副本" in str(a) for a in self.logs))

    async def test_on_media_without_text_sends_note(self):
        self.ctx.anti_recall = True
        bot = self.ctx.bot_client

        async def get_media(peer, ids=None):
            bot.calls.append(("get_messages", peer, ids))
            return types.SimpleNamespace(
                id=ids, text="", entities=None, media=object(), reply_to=None)

        bot.get_messages = get_media
        await logic.on_user_deleted(self._ev(), self.alt)
        self.assertEqual(self.edits, [])
        notes = [c for c in bot.calls if c[0] == "send_message"]
        self.assertEqual({(c[1], c[2]) for c in notes},
                         {(ALT_GROUP, "⚠️ 对方撤回了一条消息"),
                          (MAIN_GROUP, "⚠️ 对方撤回了一条消息")})
        self.assertEqual([c for c in self.alt.client.calls if c[0] == "delete_messages"], [])

    async def test_on_duplicate_event_no_double_mark(self):
        self.ctx.anti_recall = True
        await logic.on_user_deleted(self._ev(), self.alt)
        first_edits = len(self.edits)
        self.assertEqual(first_edits, 2)
        # 同一删除事件重复到达:映射已清,不再编辑/不发提示
        await logic.on_user_deleted(self._ev(), self.alt)
        self.assertEqual(len(self.edits), first_edits)
        notes = [c for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertEqual(notes, [])

    async def test_on_self_dm_alt_side_marks_own_copy_only(self):
        """自有账号私聊(2026-12-05 用户 报告场景):大号发给小号后删 DM,
        小号侧防撤回只标自己群副本(自有账号不镜像,没有镜像副本);
        大号侧收到同一删除时是 out 方向,不动自己话题里的发送记录。"""
        self.ctx.anti_recall = True
        self.alt.topics["111"] = 28
        self.main.topics["222"] = 4
        # 大号->小号:小号侧 in 映射(副本 7003,小号空间 DM 43),无镜像
        logic._remember_sync_pair(7003, 111, 43, "in", self.alt)
        # 大号侧同一条是 out 映射(话题4副本 7004,大号空间 DM 900)
        logic._remember_sync_pair(7004, 222, 900, "out", self.main)

        class EvAlt:
            chat_id = None
            deleted_ids = [43]

        await logic.on_user_deleted(EvAlt(), self.alt)
        self.assertEqual([(p, m) for p, m, _t in self.edits],
                         [(ALT_GROUP, 7003)])
        self.assertTrue(self.edits[0][2].endswith("（对方已撤回）"))
        self.assertEqual([c for c in self.alt.client.calls
                          if c[0] == "delete_messages"], [])
        self.assertNotIn("111:43", self.alt.sync_rev)

        class EvMain:
            chat_id = None
            deleted_ids = [900]

        await logic.on_user_deleted(EvMain(), self.main)
        # 发送方侧不动:不编辑、不删,发送记录映射保留
        self.assertEqual(len(self.edits), 1)
        self.assertEqual([c for c in self.main.client.calls
                          if c[0] == "delete_messages"], [])
        self.assertIn("7004", self.main.sync_map)


class TestPresence(unittest.IsolatedAsyncioTestCase):
    """在用检测状态机:命中->暂停镜像,窗口内无信号->恢复。
    presence_pause 默认关(2026-12-05 改定案),本组测试显式开启。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.ctx.presence_pause = True
        logic.C = self.ctx
        self.alt.topics["555"] = 200
        self.alt.verified_topics.add("555")
        self.alt.titles["555"] = "二号·对方"
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_verified_topics.add("555")
        self.alt.mirror_titles["555"] = "二号·对方"
        self.sender = types.SimpleNamespace(
            id=555, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    def test_state_machine_pause_and_resume(self):
        acct = self.alt
        self.assertFalse(acct.presence_active)
        # 命中信号 -> 进入在用
        self.assertTrue(logic._presence_note_signal(acct, "测试", now=1000))
        self.assertTrue(acct.presence_active)
        # 窗口内(10 分钟)tick 不恢复
        self.assertFalse(logic._presence_tick(acct, now=1000 + 599))
        self.assertTrue(acct.presence_active)
        # 新信号刷新窗口
        logic._presence_note_signal(acct, "测试", now=1000 + 599)
        self.assertFalse(logic._presence_tick(acct, now=1000 + 599 + 599))
        # 超过窗口无信号 -> 恢复
        self.assertTrue(logic._presence_tick(acct, now=1000 + 599 + 601))
        self.assertFalse(acct.presence_active)
        # 恢复后 tick 不再重复触发
        self.assertFalse(logic._presence_tick(acct, now=1000 + 9999))

    def test_mirror_gate(self):
        self.assertTrue(logic._mirror_enabled(self.alt))
        self.assertTrue(logic._mirror_applies(self.alt))
        self.alt.presence_active = True
        self.assertTrue(logic._mirror_enabled(self.alt))   # 开关仍开
        self.assertFalse(logic._mirror_applies(self.alt))  # 但暂停中
        # 主账号永不镜像
        self.assertFalse(logic._mirror_enabled(self.main))

    def _incoming_event(self, mid=42, text="你好"):
        sender = self.sender
        msg = types.SimpleNamespace(
            id=mid, text=text, entities=None, media=None, reply_to=None,
            date=None, fwd_from=None, out=False)

        class Ev:
            is_private = True
            message = msg

            async def get_sender(self):
                return sender

        return Ev()

    async def test_paused_no_mirror_default_no_backfill(self):
        self.alt.presence_active = True
        await logic.on_user_incoming(self._incoming_event(), self.alt)
        peers = [c[1] for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertEqual(peers, [ALT_GROUP])  # 只进自己群,不镜像
        self.assertEqual(self.alt.mirror_pending, [])  # 默认不排队补

    async def test_paused_backfill_queues_and_flushes(self):
        self.alt.presence_active = True
        self.alt.mirror_backfill = True
        await logic.on_user_incoming(self._incoming_event(), self.alt)
        self.assertEqual(self.alt.mirror_pending, [(555, 42)])
        # 恢复后补镜像
        self.alt.presence_active = False
        await logic._flush_mirror_pending(self.alt)
        self.assertEqual(self.alt.mirror_pending, [])
        peers = [c[1] for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertIn(MAIN_GROUP, peers)  # 补发到了 The Lobby

    async def test_presence_signals_other_session(self):
        # 信号二:其他设备会话最近活跃
        now = logic.time.time()
        auth = types.SimpleNamespace(
            current=False,
            date_active=types.SimpleNamespace(timestamp=lambda: now - 60))
        cur = types.SimpleNamespace(
            current=True,
            date_active=types.SimpleNamespace(timestamp=lambda: now))

        class StubClient(FakeClient):
            async def __call__(self, request):
                return types.SimpleNamespace(authorizations=[cur, auth])

            async def get_me(self):
                return types.SimpleNamespace(status=None)

        self.alt.client = StubClient("alt")
        hits = await logic._presence_signals(self.alt)
        self.assertIn("其他设备会话活跃", hits)

        # 其他会话活跃时间超过窗口 -> 不命中
        auth.date_active = types.SimpleNamespace(timestamp=lambda: now - 3600)
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(hits, [])

    def _online(self, delta_sec=300):
        return UserStatusOnline(
            expires=datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=delta_sec))

    async def test_bystander_online_hit(self):
        # 主账号以旁观者身份看到 alt 在线 -> 命中,来源带查询者
        self.main.client = StatusClient("main", self._online())
        self.alt.client = AuthClient("alt", [])
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(len(hits), 1)
        self.assertIn("旁观者在线状态", hits[0])
        self.assertIn("查询者:main", hits[0])  # main 无 label 时用 tag

    async def test_bystander_fuzzy_falls_back(self):
        # 隐私模糊状态(最近上线)不命中信号一,退回信号二(会话活跃)
        now = logic.time.time()
        auth = types.SimpleNamespace(
            current=False,
            date_active=types.SimpleNamespace(timestamp=lambda: now - 60))
        self.main.client = StatusClient("main", UserStatusRecently())
        self.alt.client = AuthClient("alt", [auth])
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(hits, ["其他设备会话活跃"])

    async def test_bystander_expired_online_no_hit(self):
        # 在线状态已过期 -> 不命中
        self.main.client = StatusClient("main", self._online(-60))
        self.alt.client = AuthClient("alt", [])
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(hits, [])

    async def test_main_unavailable_takes_over(self):
        # 主账号客户端不可用 -> 其他账号接替查询
        alt2 = make_acct("alt2", "三号", "三号·", 333,
                         group_id=-1008888888888, mirror=True)
        self.ctx.accounts["alt2"] = alt2
        self.main.client = StatusClient("main", self._online(), connected=False)
        alt2.client = StatusClient("alt2", self._online())
        self.alt.client = AuthClient("alt", [])
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(len(hits), 1)
        self.assertIn("查询者:三号", hits[0])
        # 主账号被跳过,没有被查询
        self.assertEqual(
            [c for c in self.main.client.calls if c[0] == "get_entity"], [])

    async def test_no_self_check(self):
        # 不自己查自己:alt 自身 get_me 在线也不命中(旧自查信号已删)
        class SelfOnlineClient(AuthClient):
            async def get_me(self):
                return types.SimpleNamespace(status=UserStatusOnline(
                    expires=datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(seconds=300)))

        self.main.client = StatusClient(
            "main", UserStatusOffline(
                was_online=datetime.datetime.now(datetime.timezone.utc)))
        self.alt.client = SelfOnlineClient("alt", [])
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(hits, [])

    async def test_entity_fallback_via_participants(self):
        # get_entity 找不到实体(缓存缺失)-> 从主群成员里找,仍能命中
        online = self._online()

        class ColdClient(FakeClient):
            async def get_entity(self, uid):
                raise ValueError("Could not find the input entity")

            async def iter_dialogs(self, limit=None):
                if False:
                    yield None

            async def iter_participants(self, peer):
                yield types.SimpleNamespace(id=999, status=None)
                yield types.SimpleNamespace(id=222, status=online)

        self.main.client = ColdClient("main")
        self.alt.client = AuthClient("alt", [])
        hits = await logic._presence_signals(self.alt)
        self.assertEqual(len(hits), 1)
        self.assertIn("旁观者在线状态", hits[0])

    async def test_log_contains_querier(self):
        # 状态切换日志注明查询者
        self.main.label = "大号"
        self.main.client = StatusClient("main", self._online())
        self.alt.client = AuthClient("alt", [])
        hits = await logic._presence_signals(self.alt)
        self.assertTrue(logic._presence_note_signal(self.alt, "、".join(hits)))
        text = " ".join(str(x) for x in self.logs)
        self.assertIn("查询者:大号", text)


class TopicBotClient(FakeClient):
    """建话题/改话题用假机器人:记录请求标题,建话题返回话题创建消息。"""

    def __init__(self, name):
        super().__init__(name)
        self.topic_titles = []   # (peer, title) 建话题
        self.edits = []          # (peer, topic_id, title) 改话题
        self._next_topic = 500

    async def __call__(self, request):
        self.calls.append(("tl", type(request).__name__))
        rname = type(request).__name__
        if rname == "CreateForumTopicRequest":
            self._next_topic += 1
            self.topic_titles.append((request.peer, request.title))
            action = MessageActionTopicCreate(
                title=request.title, icon_color=0x6FB9F0)
            msg = types.SimpleNamespace(id=self._next_topic, action=action)
            upd = types.SimpleNamespace(message=msg)
            return types.SimpleNamespace(updates=[upd])
        if rname == "EditForumTopicRequest":
            self.edits.append((request.peer, request.topic_id, request.title))
        return types.SimpleNamespace(updates=[])


class TestTopicTitlePrefix(unittest.IsolatedAsyncioTestCase):
    """话题标题前缀:自己群无前缀,镜像到 The Lobby 才带账号昵称前缀
    (2026-12-05 实测修复:ensure_topic/maybe_rename_topic 曾两侧都加前缀)。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.bot = TopicBotClient("bot")
        self.ctx.bot_client = self.bot
        logic.C = self.ctx
        self._orig_archive = logic.maybe_archive

        async def _noop_archive(user, acct=None):
            return None

        logic.maybe_archive = _noop_archive
        self.sender = types.SimpleNamespace(
            id=777, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    def tearDown(self):
        logic.maybe_archive = self._orig_archive

    async def test_own_topic_no_prefix_mirror_topic_prefixed(self):
        # FakeClient.get_entity 返回 first_name="测试",标题以它为准
        tid = await logic.ensure_topic(self.sender, self.alt)
        self.assertEqual(self.bot.topic_titles, [(ALT_GROUP, "测试")])
        self.assertEqual(self.alt.titles["777"], "测试")
        mtid = await logic.ensure_topic(self.sender, self.alt, mirror=True)
        self.assertEqual(self.bot.topic_titles[-1], (MAIN_GROUP, "二号·测试"))
        self.assertEqual(self.alt.mirror_titles["777"], "二号·测试")
        self.assertNotEqual(tid, mtid)

    async def test_main_account_topic_no_prefix(self):
        await logic.ensure_topic(self.sender, self.main)
        self.assertEqual(self.bot.topic_titles, [(MAIN_GROUP, "测试")])
        self.assertEqual(self.main.titles["777"], "测试")

    async def test_rename_sync_per_side(self):
        # 模拟修复前已建的话题:自己群标题误带前缀,镜像侧正确
        self.alt.topics["555"] = 200
        self.alt.titles["555"] = "二号·对方"
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_titles["555"] = "二号·对方"
        sender = types.SimpleNamespace(
            id=555, first_name="对方", last_name="", username=None)
        await logic.maybe_rename_topic(sender, 200, self.alt)
        # 只改自己群(去掉前缀),镜像侧不动
        self.assertEqual(self.bot.edits, [(ALT_GROUP, 200, "对方")])
        self.assertEqual(self.alt.titles["555"], "对方")
        self.assertEqual(self.alt.mirror_titles["555"], "二号·对方")
        # 对方改名后两侧各改各的
        sender.first_name = "新名字"
        await logic.maybe_rename_topic(sender, 200, self.alt)
        self.assertEqual(self.bot.edits[1:], [
            (ALT_GROUP, 200, "新名字"), (MAIN_GROUP, 300, "二号·新名字")])
        self.assertEqual(self.alt.titles["555"], "新名字")
        self.assertEqual(self.alt.mirror_titles["555"], "二号·新名字")


class TestPresencePauseOff(unittest.IsolatedAsyncioTestCase):
    """在用暂停总开关(2026-12-05 用户 改定案):presence_pause=false 时
    不看在用状态,全部镜像;轮询任务也不启动。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        self.alt.topics["555"] = 200
        self.alt.verified_topics.add("555")
        self.alt.titles["555"] = "对方"
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_verified_topics.add("555")
        self.alt.mirror_titles["555"] = "二号·对方"
        self.sender = types.SimpleNamespace(
            id=555, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    def _incoming_event(self, mid=42, text="你好"):
        sender = self.sender
        msg = types.SimpleNamespace(
            id=mid, text=text, entities=None, media=None, reply_to=None,
            date=None, fwd_from=None, out=False)

        class Ev:
            is_private = True
            message = msg

            async def get_sender(self):
                return sender

        return Ev()

    def test_mirror_gate_pause_off(self):
        self.alt.presence_active = True
        self.ctx.presence_pause = True
        self.assertFalse(logic._mirror_applies(self.alt))  # 开:在用时暂停
        self.ctx.presence_pause = False
        self.assertTrue(logic._mirror_applies(self.alt))   # 关:在用也镜像

    async def test_inbound_mirrored_while_active_when_pause_off(self):
        self.ctx.presence_pause = False
        self.alt.presence_active = True
        await logic.on_user_incoming(self._incoming_event(), self.alt)
        peers = [c[1] for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertIn(ALT_GROUP, peers)    # 自己群照常进
        self.assertIn(MAIN_GROUP, peers)   # 在用状态下仍镜像到 The Lobby

    async def test_register_no_presence_tasks_when_pause_off(self):
        async def _noop():
            return None

        orig_loop, orig_cmds = logic._update_loop, logic._set_bot_commands
        orig_cfg = logic._cfg
        logic._update_loop = _noop
        logic._set_bot_commands = _noop
        logic._cfg = lambda k, d=None: False if k == "presence_pause" else orig_cfg(k, d)
        try:
            logic.register(self.ctx)
        finally:
            logic._update_loop, logic._set_bot_commands = orig_loop, orig_cmds
            logic._cfg = orig_cfg
        self.assertFalse(self.ctx.presence_pause)
        self.assertEqual(self.ctx._presence_tasks, [])

    async def test_register_presence_pause_default_off(self):
        # 配置里没写 presence_pause 时默认关(2026-12-05 改定案):
        # 子账号不论是否在线都镜像,在用检测轮询不启动
        async def _noop():
            return None

        orig_loop, orig_cmds = logic._update_loop, logic._set_bot_commands
        orig_cfg = logic._cfg
        logic._update_loop = _noop
        logic._set_bot_commands = _noop
        logic._cfg = lambda k, d=None: d if k == "presence_pause" else orig_cfg(k, d)
        try:
            logic.register(self.ctx)
        finally:
            logic._update_loop, logic._set_bot_commands = orig_loop, orig_cmds
            logic._cfg = orig_cfg
        self.assertFalse(self.ctx.presence_pause)
        self.assertEqual(self.ctx._presence_tasks, [])


MUTED_UNTIL = datetime.datetime(2038, 1, 19, 3, 14, 7, tzinfo=datetime.timezone.utc)


class NotifyClient(FakeClient):
    """记录 TL 请求对象的假客户端(镜像话题静音断言用)。
    GetNotifySettingsRequest 返回可配置的读回 mute_until:
    readback_seq 给定时按顺序消费,否则恒返回 readback。"""

    def __init__(self, name, fail=False, readback=MUTED_UNTIL, readback_seq=None):
        super().__init__(name)
        self.requests = []
        self.order = None  # 给定 list 时按序记请求类型名(跨客户端顺序断言用)
        self._fail = fail
        self._readback = readback
        self._readback_seq = list(readback_seq) if readback_seq is not None else None

    async def __call__(self, request):
        self.requests.append(request)
        if self.order is not None:
            self.order.append(type(request).__name__)
        if self._fail:
            raise RuntimeError("notify fail")
        if type(request).__name__ == "GetNotifySettingsRequest":
            if self._readback_seq:
                return types.SimpleNamespace(mute_until=self._readback_seq.pop(0))
            return types.SimpleNamespace(mute_until=self._readback)
        return types.SimpleNamespace(updates=[])


class TestMirrorTopicMute(unittest.IsolatedAsyncioTestCase):
    """镜像话题创建时静音(2026-12-05 用户 定):主群里带前缀的镜像话题
    建好即用主账号静音,不弹通知;自己群/主账号话题不动。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.bot = TopicBotClient("bot")
        self.ctx.bot_client = self.bot
        self.main.client = NotifyClient("main")
        logic.C = self.ctx
        self._orig_archive = logic.maybe_archive

        async def _noop_archive(user, acct=None):
            return None

        logic.maybe_archive = _noop_archive
        self.sender = types.SimpleNamespace(
            id=777, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    def tearDown(self):
        logic.maybe_archive = self._orig_archive

    def _mute_requests(self):
        return [r for r in self.main.client.requests
                if type(r).__name__ == "UpdateNotifySettingsRequest"]

    def _get_requests(self):
        return [r for r in self.main.client.requests
                if type(r).__name__ == "GetNotifySettingsRequest"]

    async def test_mirror_topic_muted_on_create(self):
        mtid = await logic.ensure_topic(self.sender, self.alt, mirror=True)
        reqs = self._mute_requests()
        self.assertEqual(len(reqs), 1)
        peer = reqs[0].peer
        self.assertEqual(type(peer).__name__, "InputNotifyForumTopic")
        self.assertEqual(peer.top_msg_id, mtid)             # 静音的是新建话题
        self.assertEqual(peer.peer, ("peer", MAIN_GROUP))   # 群=主群
        self.assertEqual(reqs[0].settings.mute_until, 2**31 - 1)
        self.assertEqual(len(self._get_requests()), 1)      # 静音后读回确认一次

    async def test_mute_readback_retry(self):
        # 第一次读回未静音 -> 重试静音 -> 第二次读回已静音
        self.main.client = NotifyClient("main", readback_seq=[None, MUTED_UNTIL])
        mtid = await logic.ensure_topic(self.sender, self.alt, mirror=True)
        self.assertTrue(mtid)
        self.assertEqual(len(self._mute_requests()), 2)
        self.assertEqual(len(self._get_requests()), 2)

    async def test_mute_before_info_card_order_and_settle(self):
        # 顺序:建话题 -> 静音 -> 读回确认 -> 等推送生效 -> 才发信息卡
        import time as _time
        order = []

        class OrderBotClient(TopicBotClient):
            async def __call__(self, request):
                order.append(type(request).__name__)
                return await super().__call__(request)

            async def send_message(self, peer, text, **kw):
                order.append("bot_send_message")
                return await super().send_message(peer, text, **kw)

        self.bot = OrderBotClient("bot")
        self.ctx.bot_client = self.bot
        self.main.client.order = order
        logic.MIRROR_MUTE_SETTLE_SEC = 0.2
        try:
            t0 = _time.monotonic()
            await logic.ensure_topic(self.sender, self.alt, mirror=True)
            elapsed = _time.monotonic() - t0
        finally:
            logic.MIRROR_MUTE_SETTLE_SEC = 0
        self.assertLess(order.index("CreateForumTopicRequest"),
                        order.index("UpdateNotifySettingsRequest"))
        self.assertLess(order.index("UpdateNotifySettingsRequest"),
                        order.index("GetNotifySettingsRequest"))
        self.assertLess(order.index("GetNotifySettingsRequest"),
                        order.index("bot_send_message"))
        self.assertGreaterEqual(elapsed, 0.2)  # 静音确认后等了推送生效才发卡

    async def test_existing_mirror_topic_already_muted(self):
        # 已有镜像话题且读回已静音:只读回一次,不重复静音;第二次直接过
        self.alt.mirror_topics["777"] = 2182
        self.alt.mirror_verified_topics.add("777")
        mtid = await logic.ensure_topic(self.sender, self.alt, mirror=True)
        self.assertEqual(mtid, 2182)
        self.assertEqual(self._mute_requests(), [])
        self.assertEqual(len(self._get_requests()), 1)
        await logic.ensure_topic(self.sender, self.alt, mirror=True)
        self.assertEqual(len(self._get_requests()), 1)  # 已确认过,不再读回

    async def test_existing_mirror_topic_unmuted_gets_muted(self):
        # 已有镜像话题但读回未静音:补静音+读回确认
        self.alt.mirror_topics["777"] = 2182
        self.alt.mirror_verified_topics.add("777")
        self.main.client = NotifyClient("main", readback_seq=[None, MUTED_UNTIL])
        mtid = await logic.ensure_topic(self.sender, self.alt, mirror=True)
        self.assertEqual(mtid, 2182)
        self.assertEqual(len(self._mute_requests()), 1)
        self.assertEqual(len(self._get_requests()), 2)

    async def test_own_topic_not_muted(self):
        await logic.ensure_topic(self.sender, self.alt)
        self.assertEqual(self._mute_requests(), [])

    async def test_main_topic_not_muted(self):
        await logic.ensure_topic(self.sender, self.main)
        self.assertEqual(self._mute_requests(), [])

    async def test_mute_failure_does_not_break(self):
        self.main.client = NotifyClient("main", fail=True)
        mtid = await logic.ensure_topic(self.sender, self.alt, mirror=True)
        self.assertTrue(mtid)
        self.assertEqual(self.alt.mirror_topics["777"], mtid)  # 话题照常建好


class DeadTopicBotClient(TopicBotClient):
    """模拟话题被删:往死话题发消息返回 reply_to=None(静默落进 General,
    2026-12-05 实测形状),往活话题正常落点。"""

    def __init__(self, name, dead_topics):
        super().__init__(name)
        self.dead_topics = set(int(t) for t in dead_topics)

    def _reply(self, kw):
        rt = kw.get("reply_to")
        if rt is None or int(rt) in self.dead_topics:
            return None
        return _landed_reply(rt)

    async def send_message(self, peer, text, **kw):
        self.calls.append(("send_message", peer, text))
        return FakeSent(self._nid(), self._reply(kw))

    async def send_file(self, peer, media, **kw):
        self.calls.append(("send_file", peer, media))
        return FakeSent(self._nid(), self._reply(kw))


class TestTopicDeletedRecreate(unittest.IsolatedAsyncioTestCase):
    """话题被手动删后重建(2026-12-05 用户 实测):
    删除事件失效映射 + 发送落点校验兜底,下一条消息重建话题。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.bot = TopicBotClient("bot")
        self.ctx.bot_client = self.bot
        logic.C = self.ctx
        self._orig_archive = logic.maybe_archive

        async def _noop_archive(user, acct=None):
            return None

        logic.maybe_archive = _noop_archive
        self.sender = types.SimpleNamespace(
            id=777, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    def tearDown(self):
        logic.maybe_archive = self._orig_archive

    def _del_event(self, chat_id, ids):
        return types.SimpleNamespace(chat_id=chat_id, deleted_ids=list(ids))

    async def test_deleted_event_invalidates_own_mapping(self):
        self.alt.topics["777"] = 500
        self.alt.titles["777"] = "对方"
        self.alt.verified_topics.add("777")
        await logic.on_bot_deleted(self._del_event(ALT_GROUP, [500]))
        self.assertNotIn("777", self.alt.topics)
        self.assertNotIn("777", self.alt.titles)
        self.assertNotIn("777", self.alt.verified_topics)
        # 下一条消息 ensure_topic 重建
        tid = await logic.ensure_topic(self.sender, self.alt)
        self.assertNotEqual(tid, 500)
        self.assertEqual(self.alt.topics["777"], tid)

    async def test_deleted_event_invalidates_mirror_mapping_only(self):
        self.alt.topics["777"] = 500
        self.alt.mirror_topics["777"] = 600
        self.alt.mirror_verified_topics.add("777")
        await logic.on_bot_deleted(self._del_event(MAIN_GROUP, [600]))
        self.assertNotIn("777", self.alt.mirror_topics)
        self.assertNotIn("777", self.alt.mirror_verified_topics)
        self.assertEqual(self.alt.topics["777"], 500)  # 自己群侧不动

    async def test_deleted_event_regular_msg_keeps_mapping(self):
        self.alt.topics["777"] = 500
        await logic.on_bot_deleted(self._del_event(ALT_GROUP, [999]))
        self.assertEqual(self.alt.topics["777"], 500)

    async def test_post_inbound_bad_landing_recreates_and_resends(self):
        # 话题 500 已被删(事件漏掉的兜底场景):发送落进 General 后应
        # 删落错副本、失效映射、重建话题、重发进新话题
        self.bot = DeadTopicBotClient("bot", dead_topics={500})
        self.ctx.bot_client = self.bot
        self.alt.topics["777"] = 500
        self.alt.verified_topics.add("777")
        msg = types.SimpleNamespace(
            id=115, text="233", entities=None, media=None, reply_to=None)
        await logic.post_inbound(self.sender, msg, 500, self.alt)
        new_tid = self.alt.topics["777"]
        self.assertNotEqual(new_tid, 500)
        sends = [c for c in self.bot.calls if c[0] == "send_message"]
        # 信息卡 + 重发副本(第一次落错的发送也在 calls 里,共 3 次 send_message:
        # 落错副本、信息卡、重发副本)
        self.assertEqual(len(sends), 3)
        self.assertEqual(sends[-1][2], "233")
        deletes = [c for c in self.bot.calls if c[0] == "delete_messages"]
        self.assertTrue(deletes)  # 落错的副本被删
        # fwd_map 记录的是重发后的副本
        self.assertIn("115", [str(v) for v in self.alt.fwd_map.values()])

    async def test_post_inbound_normal_landing_no_recreate(self):
        self.alt.topics["777"] = 500
        self.alt.verified_topics.add("777")
        msg = types.SimpleNamespace(
            id=116, text="hi", entities=None, media=None, reply_to=None)
        await logic.post_inbound(self.sender, msg, 500, self.alt)
        self.assertEqual(self.alt.topics["777"], 500)  # 没重建
        sends = [c for c in self.bot.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 1)  # 只发一次
        deletes = [c for c in self.bot.calls if c[0] == "delete_messages"]
        self.assertEqual(deletes, [])

    async def test_landed_in_topic_shapes(self):
        ok = FakeSent(1, _landed_reply(500))
        self.assertTrue(logic._landed_in_topic(ok, 500))
        general = FakeSent(2, None)
        self.assertFalse(logic._landed_in_topic(general, 500))
        wrong = FakeSent(3, _landed_reply(999))
        self.assertFalse(logic._landed_in_topic(wrong, 500))
        # 引用回复形状:reply_to_top_id=话题, reply_to_msg_id=被引消息
        quote = FakeSent(4, types.SimpleNamespace(
            reply_to_msg_id=42, reply_to_top_id=500, forum_topic=True))
        self.assertTrue(logic._landed_in_topic(quote, 500))
        self.assertFalse(logic._landed_in_topic(None, 500))


class ReportFailClient(FakeClient):
    """举报必失败的假客户端(ReportSpamRequest 抛错)。"""

    async def __call__(self, request):
        self.calls.append(("tl", type(request).__name__))
        if type(request).__name__ == "ReportSpamRequest":
            raise RuntimeError("report boom")
        return types.SimpleNamespace(updates=[])


class TestReportBlock(unittest.IsolatedAsyncioTestCase):
    """「拉黑+举报」真举报(2026-12-05 补):report=True 先举报后拉黑,
    举报失败不影响拉黑,report=False 不举报。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        self._orig_del_topic = logic._delete_topic

        async def _fake_del_topic(topic_id, group_id=None):
            return True

        logic._delete_topic = _fake_del_topic

    def tearDown(self):
        logic._delete_topic = self._orig_del_topic

    def _tl_names(self, client):
        return [c[1] for c in client.calls if c[0] == "tl"]

    def _confirm_text(self):
        sends = [c for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        return sends[-1][2] if sends else ""

    async def test_report_before_block(self):
        await logic._do_block(777, self.alt, report=True)
        names = self._tl_names(self.alt.client)
        self.assertIn("ReportSpamRequest", names)
        self.assertIn("BlockRequest", names)
        self.assertLess(names.index("ReportSpamRequest"),
                        names.index("BlockRequest"))
        self.assertIn("已举报并拉黑", self._confirm_text())

    async def test_report_failure_still_blocks(self):
        self.alt.client = ReportFailClient("alt")
        await logic._do_block(777, self.alt, report=True)
        names = self._tl_names(self.alt.client)
        self.assertIn("BlockRequest", names)  # 举报抛错后拉黑照常
        self.assertIn("举报失败", self._confirm_text())

    async def test_no_report_when_flag_off(self):
        await logic._do_block(777, self.alt, report=False)
        names = self._tl_names(self.alt.client)
        self.assertNotIn("ReportSpamRequest", names)
        self.assertIn("BlockRequest", names)
        self.assertIn("已拉黑", self._confirm_text())


class FwdFakeClient(FakeClient):
    """ForwardMessagesRequest 返回带 UpdateMessageID 的 Updates,
    让 _forward_spam 能取到副本新 ID。"""

    async def __call__(self, request):
        self.calls.append(("tl", type(request).__name__))
        if type(request).__name__ == "ForwardMessagesRequest":
            rid = request.random_id[0]
            return types.SimpleNamespace(updates=[
                types.SimpleNamespace(random_id=rid, id=self._nid())])
        return types.SimpleNamespace(updates=[])


class TestQuarantineCleanup(unittest.IsolatedAsyncioTestCase):
    """隔离处理后清理(2026-12-06/08 用户 定):拉黑/举报删副本+说明;
    放行补转隔离消息进正常话题后删副本+说明;确认提示 30 秒删。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        self.scheduled = []

        async def _fake_delete_later(client, ids, delay, group_id=None):
            self.scheduled.append((list(ids), delay, group_id))

        self._orig_delete_later = logic._delete_later
        logic._delete_later = _fake_delete_later
        self._orig_del_topic = logic._delete_topic

        async def _fake_del_topic(topic_id, group_id=None):
            return True

        logic._delete_topic = _fake_del_topic

    def tearDown(self):
        logic._delete_later = self._orig_delete_later
        logic._delete_topic = self._orig_del_topic

    async def _flush(self):
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    def _bot_deletes(self):
        return [c for c in self.ctx.bot_client.calls if c[0] == "delete_messages"]

    def _seed(self, acct, uid=777):
        acct.quarantined[str(uid)] = {
            "name": "广告号", "at": "2026-12-06 10:00", "count": 2,
            "headers": {str(ALT_GROUP): 4002, str(MAIN_GROUP): 4003},
            "notices": {str(ALT_GROUP): [4001, 4002], str(MAIN_GROUP): [4003]},
            "copies": {str(ALT_GROUP): [5001, 5002], str(MAIN_GROUP): [5003]},
        }

    async def test_quarantine_message_records_copies_and_notices(self):
        self.alt.client = FwdFakeClient("alt")
        sender = types.SimpleNamespace(
            id=777, username="ad", first_name="广告", last_name="", contact=False)
        msg = types.SimpleNamespace(id=42, text="加群赚钱", media=None, entities=None)
        ok = await logic.quarantine_message(sender, msg, 5, ["测试"], self.alt)
        self.assertTrue(ok)
        q = self.alt.quarantined["777"]
        self.assertEqual(len(q["copies"][str(ALT_GROUP)]), 1)
        self.assertEqual(len(q["copies"][str(MAIN_GROUP)]), 1)  # 镜像侧副本也记
        self.assertEqual(len(q["notices"][str(ALT_GROUP)]), 1)
        self.assertEqual(len(q["notices"][str(MAIN_GROUP)]), 1)
        self.assertEqual(q["dm_ids"], [42])
        self.assertIn(str(ALT_GROUP), q["headers"])

    async def test_repeat_message_same_user_posts_no_second_header(self):
        # 同一个人只发一次说明+按钮(2026-12-07):第二条只追加副本
        self.alt.client = FwdFakeClient("alt")
        sender = types.SimpleNamespace(
            id=777, username="ad", first_name="广告", last_name="", contact=False)
        msg1 = types.SimpleNamespace(id=42, text="加群赚钱", media=None, entities=None)
        msg2 = types.SimpleNamespace(id=43, text="再来一条", media=None, entities=None)
        ok1 = await logic.quarantine_message(sender, msg1, 5, ["测试"], self.alt)
        ok2 = await logic.quarantine_message(sender, msg2, 1, ["测试"], self.alt)
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        q = self.alt.quarantined["777"]
        self.assertEqual(q["count"], 2)
        self.assertEqual(len(q["copies"][str(ALT_GROUP)]), 2)
        self.assertEqual(len(q["copies"][str(MAIN_GROUP)]), 2)
        # 说明只发了一次:每边 notices 各 1 条
        self.assertEqual(len(q["notices"][str(ALT_GROUP)]), 1)
        self.assertEqual(len(q["notices"][str(MAIN_GROUP)]), 1)

    async def test_block_deletes_copies_and_notices_now(self):
        self._seed(self.alt)
        await logic.quarantine_command(33, 777, "/block", self.alt, ALT_GROUP)
        await self._flush()
        dels = self._bot_deletes()
        self.assertIn(("delete_messages", ALT_GROUP, [5001, 5002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [5003]), dels)
        self.assertIn(("delete_messages", ALT_GROUP, [4001, 4002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [4003]), dels)
        self.assertNotIn(([4001, 4002], 30, ALT_GROUP), self.scheduled)
        self.assertNotIn(([4003], 30, MAIN_GROUP), self.scheduled)
        # 确认消息排了 30 秒删(在命令所在群)
        confirm_sched = [s for s in self.scheduled
                         if s[1] == 30 and s[2] == ALT_GROUP]
        self.assertTrue(confirm_sched)
        self.assertNotIn("777", self.alt.quarantined)
        self.assertIn("777", self.alt.blocked)

    async def test_report_deletes_copies_and_notices_now(self):
        self._seed(self.alt)
        await logic.quarantine_command(33, 777, "/report", self.alt, ALT_GROUP)
        await self._flush()
        dels = self._bot_deletes()
        self.assertIn(("delete_messages", ALT_GROUP, [5001, 5002]), dels)
        self.assertIn(("delete_messages", ALT_GROUP, [4001, 4002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [4003]), dels)
        self.assertNotIn(([4001, 4002], 30, ALT_GROUP), self.scheduled)
        self.assertNotIn("777", self.alt.quarantined)

    async def test_release_backfills_dm_ids_and_cleans_spam_topic(self):
        self._seed(self.alt)
        self.alt.quarantined["777"]["dm_ids"] = [42, 43]
        orig_ensure = logic.ensure_topic

        async def _fake_ensure(entity, acct=None, mirror=False):
            return 600 if mirror else 500

        logic.ensure_topic = _fake_ensure
        try:
            await logic.quarantine_command(33, 777, "/release", self.alt, ALT_GROUP)
        finally:
            logic.ensure_topic = orig_ensure
        await self._flush()
        sends = [c for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertIn(("send_message", ALT_GROUP, "假消息42"), sends)
        self.assertIn(("send_message", ALT_GROUP, "假消息43"), sends)
        self.assertIn(("send_message", MAIN_GROUP, "假消息42"), sends)
        self.assertIn(("send_message", MAIN_GROUP, "假消息43"), sends)
        dels = self._bot_deletes()
        self.assertIn(("delete_messages", ALT_GROUP, [5001, 5002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [5003]), dels)
        self.assertIn(("delete_messages", ALT_GROUP, [4001, 4002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [4003]), dels)
        self.assertNotIn(([4001, 4002], 30, ALT_GROUP), self.scheduled)
        self.assertNotIn(([4003], 30, MAIN_GROUP), self.scheduled)
        confirm_sched = [s for s in self.scheduled
                         if s[1] == 30 and s[2] == ALT_GROUP]
        self.assertTrue(confirm_sched)
        self.assertNotIn("777", self.alt.quarantined)

    async def test_release_legacy_entry_forwards_copies_and_cleans(self):
        self._seed(self.alt)  # 老条目没有 dm_ids,走副本原生转发兜底
        orig_ensure = logic.ensure_topic

        async def _fake_ensure(entity, acct=None, mirror=False):
            return 600 if mirror else 500

        logic.ensure_topic = _fake_ensure
        try:
            await logic.quarantine_command(33, 777, "/release", self.alt, ALT_GROUP)
        finally:
            logic.ensure_topic = orig_ensure
        await self._flush()
        forwards = [c for c in self.ctx.bot_client.calls
                    if c == ("tl", "ForwardMessagesRequest")]
        self.assertEqual(len(forwards), 3)  # 自己群 2 条 + 镜像 1 条
        dels = self._bot_deletes()
        self.assertIn(("delete_messages", ALT_GROUP, [5001, 5002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [5003]), dels)
        self.assertIn(("delete_messages", ALT_GROUP, [4001, 4002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [4003]), dels)
        self.assertNotIn(([4001, 4002], 30, ALT_GROUP), self.scheduled)
        self.assertNotIn("777", self.alt.quarantined)

    async def test_do_block_purges_quarantine_and_schedules_confirm(self):
        self._seed(self.alt)
        await logic._do_block(777, self.alt, report=False)
        await self._flush()
        dels = self._bot_deletes()
        self.assertIn(("delete_messages", ALT_GROUP, [5001, 5002]), dels)
        self.assertIn(("delete_messages", ALT_GROUP, [4001, 4002]), dels)
        self.assertIn(("delete_messages", MAIN_GROUP, [4003]), dels)
        self.assertNotIn(([4001, 4002], 30, ALT_GROUP), self.scheduled)
        sends = [c for c in self.ctx.bot_client.calls if c[0] == "send_message"]
        self.assertTrue(sends)  # 确认消息发了
        confirm_sched = [s for s in self.scheduled
                         if s[1] == 30 and s[2] == ALT_GROUP]
        self.assertTrue(confirm_sched)  # 确认消息排了 30 秒删
        self.assertNotIn("777", self.alt.quarantined)

    async def test_old_entry_without_copies_tolerated(self):
        self.alt.quarantined["777"] = {
            "name": "旧条目", "at": "2026-12-02 10:00", "count": 1,
            "headers": {str(ALT_GROUP): 4001},
        }
        await logic.quarantine_command(33, 777, "/block", self.alt, ALT_GROUP)
        await self._flush()
        # 没记副本就不删副本;headers 兜底的说明立即删,不排 30 秒
        self.assertEqual(self._bot_deletes(),
                         [("delete_messages", ALT_GROUP, [4001])])
        self.assertNotIn(([4001], 30, ALT_GROUP), self.scheduled)
        self.assertIn("777", self.alt.blocked)


class KwFakeClient(FakeClient):
    """记录 kwargs 的假客户端:send 返回带 reply_to_top_id 的落点形状
    (引用回复落进话题:reply_to_msg_id=被引消息, top=话题)。"""

    def __init__(self, name, topic_id=None):
        super().__init__(name)
        self.topic_id = topic_id

    def _reply(self, kw):
        rt = kw.get("reply_to")
        if rt is None:
            return None
        return types.SimpleNamespace(
            reply_to_msg_id=int(rt),
            reply_to_top_id=int(self.topic_id) if self.topic_id else int(rt),
            forum_topic=True)

    async def send_message(self, peer, text, **kw):
        self.calls.append(("send_message", peer, text, kw))
        return FakeSent(self._nid(), self._reply(kw))

    async def send_file(self, peer, media, **kw):
        self.calls.append(("send_file", peer, media, kw))
        return FakeSent(self._nid(), self._reply(kw))


class TestUserbotCrossPost(unittest.IsolatedAsyncioTestCase):
    """镜像侧回复跨群方式(2026-12-05 用户 定案):
    大号群回复 -> userbot 直发自己群(纯内容,无「📤 我:」);
    自己群回复 -> 机器人副本同步到大号群(不变)。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        logic.C = self.ctx
        self.alt.topics["555"] = 200
        self.alt.verified_topics.add("555")
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_verified_topics.add("555")

    def _ev(self, chat_id, msg, sender_id):
        sender = types.SimpleNamespace(id=sender_id)

        class Ev:
            is_private = False
            message = msg

            async def get_sender(self):
                return sender

        Ev.chat_id = chat_id
        return Ev()

    def _topic_msg(self, mid, text, top, reply_to_msg_id=None, media=None):
        return types.SimpleNamespace(
            id=mid, text=text, entities=None, media=media,
            reply_to=types.SimpleNamespace(
                reply_to_top_id=top, forum_topic=True),
            reply_to_msg_id=reply_to_msg_id, action=None, date=None)

    async def test_mirror_reply_userbot_direct_no_loop(self):
        msg = self._topic_msg(902, "大号回复", 300)
        await logic.on_bot_incoming(self._ev(MAIN_GROUP, msg, 111))
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual([(c[1], c[2]) for c in sends],
                         [(555, "大号回复"), (ALT_GROUP, "大号回复")])
        copy_id = list(self.alt.sent_map.values())[0]
        self.assertIn((ALT_GROUP, copy_id), self.ctx.skip_bot_relay)
        self.assertEqual(self.alt.sync_map.get(str(copy_id))[0], "out")
        # 机器人看到 userbot 直发的这条:skip 登记命中,不重复发私聊
        copy_msg = self._topic_msg(copy_id, "大号回复", 200)
        await logic.on_bot_incoming(self._ev(ALT_GROUP, copy_msg, 222))
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 2)
        # 二道防线:skip 登记没了也靠 sync_map 拦住
        self.ctx.skip_bot_relay.clear()
        await logic.on_bot_incoming(self._ev(ALT_GROUP, copy_msg, 222))
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 2)

    async def test_own_reply_still_bot_copy_to_lobby(self):
        msg = self._topic_msg(903, "小号群回复", 200)
        await logic.on_bot_incoming(self._ev(ALT_GROUP, msg, 222))
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual([(c[1], c[2]) for c in sends], [(555, "小号群回复")])
        bot_sends = [c for c in self.ctx.bot_client.calls
                     if c[0] == "send_message" and c[1] == MAIN_GROUP]
        self.assertEqual(len(bot_sends), 1)
        self.assertTrue(bot_sends[0][2].startswith("📤 我:"))
        self.assertTrue(self.alt.mirror_sent_map)

    async def test_mirror_reply_media_userbot_direct(self):
        async def get_media(peer, ids=None):
            self.alt.client.calls.append(("get_messages", peer, ids))
            return types.SimpleNamespace(
                id=ids, text="图注", entities=None, media="MEDIA",
                reply_to=None)

        self.alt.client.get_messages = get_media
        msg = self._topic_msg(904, "图注", 300, media=object())
        await logic.on_bot_incoming(self._ev(MAIN_GROUP, msg, 111))
        files = [c for c in self.alt.client.calls if c[0] == "send_file"]
        self.assertEqual([(c[1], c[2]) for c in files],
                         [(555, "MEDIA"), (ALT_GROUP, "MEDIA")])
        bot_files = [c for c in self.ctx.bot_client.calls if c[0] == "send_file"]
        self.assertEqual(bot_files, [])
        self.assertTrue(self.alt.sent_map)

    async def test_mirror_reply_quote_anchor_carried(self):
        self.alt.client = KwFakeClient("alt", topic_id=200)
        self.alt.fwd_map["7001"] = 42
        self.alt.mirror_fwd_map["7002"] = 42
        msg = self._topic_msg(905, "带引用回复", 300, reply_to_msg_id=7002)
        await logic.on_bot_incoming(self._ev(MAIN_GROUP, msg, 111))
        sends = [c for c in self.alt.client.calls if c[0] == "send_message"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0][3].get("reply_to"), 42)   # 私聊带引用
        self.assertEqual(sends[1][1], ALT_GROUP)
        self.assertEqual(sends[1][3].get("reply_to"), 7001)  # 自己群锚点

    async def test_edit_mirror_reply_syncs_userbot_copy(self):
        logic._remember_sync_pair(7003, 555, 43, "out", self.alt)
        logic._remember_sync_pair(7004, 555, 43, "out", self.alt, mirror=True)
        edits = []

        async def alt_edit(peer, mid, **kw):
            edits.append(("alt", peer, mid, kw.get("text")))

        async def bot_edit(peer, mid, **kw):
            edits.append(("bot", peer, mid, kw.get("text")))

        self.alt.client.edit_message = alt_edit
        self.ctx.bot_client.edit_message = bot_edit
        msg = self._topic_msg(7004, "改后", 300)
        await logic.on_bot_edited(self._ev(MAIN_GROUP, msg, 111))
        # 私聊 + 自己群 userbot 副本都由 userbot 改,副本纯文本无前缀
        self.assertIn(("alt", 555, 43, "改后"), edits)
        self.assertIn(("alt", ALT_GROUP, 7003, "改后"), edits)
        self.assertEqual([e for e in edits if e[0] == "bot"], [])
        # 这次编辑在自己群触发的事件被 skip 登记拦住,不再同步一遍
        n = len(edits)
        msg2 = self._topic_msg(7003, "改后", 200)
        await logic.on_bot_edited(self._ev(ALT_GROUP, msg2, 222))
        self.assertEqual(len(edits), n)

    async def test_edit_own_userbot_copy_syncs_dm_and_mirror(self):
        logic._remember_sync_pair(7003, 555, 43, "out", self.alt)
        logic._remember_sync_pair(7004, 555, 43, "out", self.alt, mirror=True)
        edits = []

        async def alt_edit(peer, mid, **kw):
            edits.append(("alt", peer, mid, kw.get("text")))

        async def bot_edit(peer, mid, **kw):
            edits.append(("bot", peer, mid, kw.get("text")))

        self.alt.client.edit_message = alt_edit
        self.ctx.bot_client.edit_message = bot_edit
        msg = self._topic_msg(7003, "再改", 200)
        await logic.on_bot_edited(self._ev(ALT_GROUP, msg, 222))
        self.assertIn(("alt", 555, 43, "再改"), edits)
        self.assertIn(("bot", MAIN_GROUP, 7004, "📤 我:再改"), edits)


class ReadRecorderClient(NotifyClient):
    """记录 TL 请求 + 支持 get_messages(reply_to=, limit=) 的假主账号客户端
    (镜像话题标已读断言用)。latest_by_topic: {话题ID: 最新消息ID}。
    fail_read=True 时 ReadDiscussionRequest 抛错。"""

    def __init__(self, name, fail_read=False, latest_by_topic=None):
        super().__init__(name)
        self._fail_read = fail_read
        self._latest = latest_by_topic or {}

    async def __call__(self, request):
        if self._fail_read and type(request).__name__ == "ReadDiscussionRequest":
            self.requests.append(request)
            raise RuntimeError("read fail")
        return await super().__call__(request)

    async def get_messages(self, peer, ids=None, **kw):
        self.calls.append(("get_messages", peer, ids, kw))
        if ids is not None:
            return types.SimpleNamespace(
                id=ids, text="假消息", entities=None, media=None, reply_to=None)
        tid = kw.get("reply_to")
        latest = self._latest.get(int(tid)) if tid else None
        if latest is None:
            return []
        return [types.SimpleNamespace(id=latest)]


class TestMirrorAutoRead(unittest.IsolatedAsyncioTestCase):
    """镜像话题自动标已读(2026-12-05 用户 定案):主群镜像话题收到
    镜像消息后用主账号标已读,不出现未读角标;自己群/主账号话题不动;
    私聊已读回执(mark_read_on_forward)不受影响。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.bot = TopicBotClient("bot")
        self.ctx.bot_client = self.bot
        self.main.client = ReadRecorderClient("main")
        self.ctx.mirror_auto_read = True
        logic.C = self.ctx
        self.alt.topics["555"] = 200
        self.alt.verified_topics.add("555")
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_verified_topics.add("555")
        self.sender = types.SimpleNamespace(
            id=555, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)

    async def _flush(self):
        # 让 fire-and-forget 的标已读任务跑完(不能 gather 全部任务:
        # register 还会建 presence 轮询等常驻任务,gather 会挂死)
        for _ in range(30):
            await asyncio.sleep(0)

    def _read_requests(self):
        return [r for r in self.main.client.requests
                if type(r).__name__ == "ReadDiscussionRequest"]

    def _dm_msg(self, mid=42, text="你好"):
        return types.SimpleNamespace(
            id=mid, text=text, entities=None, media=None, reply_to=None,
            date=None, fwd_from=None, out=False)

    async def test_mirror_inbound_marks_read(self):
        await logic.post_inbound(self.sender, self._dm_msg(), 300, self.alt,
                                 mirror=True)
        await self._flush()
        reqs = self._read_requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, MAIN_GROUP)      # 主群
        self.assertEqual(reqs[0].msg_id, 300)           # 标的是镜像话题
        sent_id = int(list(self.alt.mirror_fwd_map.keys())[0])
        self.assertEqual(reqs[0].read_max_id, sent_id)  # 标到刚发的副本

    async def test_own_group_not_marked(self):
        await logic.post_inbound(self.sender, self._dm_msg(), 200, self.alt)
        await self._flush()
        self.assertEqual(self._read_requests(), [])

    async def test_switch_off_no_mark(self):
        self.ctx.mirror_auto_read = False
        await logic.post_inbound(self.sender, self._dm_msg(), 300, self.alt,
                                 mirror=True)
        await self._flush()
        self.assertEqual(self._read_requests(), [])

    async def test_mark_failure_does_not_break(self):
        self.main.client = ReadRecorderClient("main", fail_read=True)
        await logic.post_inbound(self.sender, self._dm_msg(), 300, self.alt,
                                 mirror=True)
        await self._flush()
        self.assertTrue(self.alt.mirror_fwd_map)  # 转发照常完成

    async def test_cross_post_to_mirror_marks_read(self):
        msg = types.SimpleNamespace(id=900, text="小号群回复", entities=None,
                                    media=None, reply_to_msg_id=None)
        await logic._cross_post_outbound(msg, 555, self.alt, False, 43)
        await self._flush()
        reqs = self._read_requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].msg_id, 300)

    async def test_info_card_marks_read(self):
        sender2 = types.SimpleNamespace(
            id=777, first_name="新人", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)
        mtid = await logic.ensure_topic(sender2, self.alt, mirror=True)
        await self._flush()
        reqs = self._read_requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].msg_id, mtid)

    async def test_cleanup_marks_all_mirror_topics(self):
        self.alt.mirror_topics["666"] = 301
        self.main.client = ReadRecorderClient(
            "main", latest_by_topic={300: 5001, 301: 5002})
        await logic._mirror_auto_read_cleanup()
        reqs = self._read_requests()
        self.assertEqual(sorted((r.msg_id, r.read_max_id) for r in reqs),
                         [(300, 5001), (301, 5002)])

    async def test_cleanup_switch_off_noop(self):
        self.ctx.mirror_auto_read = False
        await logic._mirror_auto_read_cleanup()
        self.assertEqual(self._read_requests(), [])

    async def test_register_schedules_cleanup_when_on(self):
        async def _noop():
            return None

        self.alt.mirror_topics["666"] = 301
        self.main.client = ReadRecorderClient(
            "main", latest_by_topic={300: 5001, 301: 5002})
        orig_loop, orig_cmds = logic._update_loop, logic._set_bot_commands
        orig_cfg = logic._cfg
        logic._update_loop = _noop
        logic._set_bot_commands = _noop
        logic._cfg = lambda k, d=None: True if k == "mirror_auto_read" \
            else orig_cfg(k, d)
        try:
            logic.register(self.ctx)
            await self._flush()
        finally:
            logic._update_loop, logic._set_bot_commands = orig_loop, orig_cmds
            logic._cfg = orig_cfg
        self.assertTrue(self.ctx.mirror_auto_read)
        reqs = self._read_requests()
        self.assertEqual(sorted(r.msg_id for r in reqs), [300, 301])


class TestSelfAccountDm(unittest.IsolatedAsyncioTestCase):
    """自有账号之间私聊(2026-12-05 用户 定案):进接收方自己群话题+归档,
    不镜像到大号群;跳过垃圾过滤;联系人豁免被覆盖照常归档。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.bot = TopicBotClient("bot")
        self.ctx.bot_client = self.bot
        logic.C = self.ctx
        # 发送方=大号(111),接收方=小号 alt;大号是小号的联系人(豁免应被覆盖)
        self.self_sender = types.SimpleNamespace(
            id=111, first_name="主号", last_name="", username="test_user",
            bot=False, contact=True, mutual_contact=True)

        async def _get_entity(uid):
            return self.self_sender

        self.alt.client.get_entity = _get_entity

    def _event(self, sender, mid=42, text="自有账号私聊"):
        msg = types.SimpleNamespace(
            id=mid, text=text, entities=None, media=None, reply_to=None,
            date=None, fwd_from=None, out=False)

        class Ev:
            is_private = True
            message = msg

            async def get_sender(self):
                return sender

        return Ev()

    def _archive_calls(self, client):
        return [c for c in client.calls
                if c[0] == "tl" and c[1] == "EditPeerFoldersRequest"]

    async def test_self_dm_into_own_group_no_mirror(self):
        await logic.on_user_incoming(self._event(self.self_sender), self.alt)
        # 自己群建了话题,标题=发送账号显示名、无前缀
        self.assertIn("111", self.alt.topics)
        self.assertEqual(self.alt.titles["111"], "主号")
        # 消息进了自己群,没有镜像到主群、镜像话题未建
        peers = [c[1] for c in self.bot.calls if c[0] == "send_message"]
        self.assertIn(ALT_GROUP, peers)
        self.assertNotIn(MAIN_GROUP, peers)
        self.assertNotIn("111", self.alt.mirror_topics)
        # 归档了(联系人豁免被覆盖)
        self.assertTrue(self._archive_calls(self.alt.client))

    async def test_self_dm_existing_topic_archives(self):
        # 话题已存在时 ensure_topic 不归档,on_user_incoming 补归档
        self.alt.topics["111"] = 400
        self.alt.verified_topics.add("111")
        self.alt.titles["111"] = "主号"
        await logic.on_user_incoming(self._event(self.self_sender), self.alt)
        self.assertTrue(self._archive_calls(self.alt.client))
        self.assertNotIn("111", self.alt.mirror_topics)

    async def test_self_dm_skips_spam_filter(self):
        # 非联系人自有账号+广告文案:也不跑垃圾过滤,直接正常转发
        sender = types.SimpleNamespace(
            id=111, first_name="主号", last_name="", username="test_user",
            bot=False, contact=False, mutual_contact=False)
        calls = []
        orig = logic.ad_score
        logic.ad_score = lambda t: (calls.append(t), (99, ["x"]))[1]
        try:
            await logic.on_user_incoming(
                self._event(sender, text="免费领红包 加微信 赚钱"), self.alt)
        finally:
            logic.ad_score = orig
        self.assertEqual(calls, [])  # ad_score 根本没被调用
        self.assertNotIn("111", self.alt.quarantined)
        self.assertIn("111", self.alt.topics)

    async def test_self_dm_to_main_into_existing_topic(self):
        # 小号发给大号:进大号群已有话题,不产生多余话题,大号侧归档
        self.main.topics["222"] = 4
        self.main.verified_topics.add("222")
        self.main.titles["222"] = "小号"
        alt_sender = types.SimpleNamespace(
            id=222, first_name="小号", last_name="", username=None,
            bot=False, contact=False, mutual_contact=False)
        await logic.on_user_incoming(self._event(alt_sender), self.main)
        peers = [c[1] for c in self.bot.calls if c[0] == "send_message"]
        self.assertIn(MAIN_GROUP, peers)
        self.assertEqual(self.main.topics["222"], 4)
        self.assertTrue(self._archive_calls(self.main.client))

    async def test_cross_post_skips_when_no_mirror_topic(self):
        # 在小号群自有话题回复:无镜像话题时跨群副本自然跳过,不报错不重发
        msg = types.SimpleNamespace(id=900, text="回复大号", entities=None,
                                    media=None, reply_to_msg_id=None)
        await logic._cross_post_outbound(msg, 111, self.alt, False, 43)
        bot_sends = [c for c in self.bot.calls if c[0] == "send_message"]
        self.assertEqual(bot_sends, [])

    async def test_normal_stranger_still_mirrors(self):
        # 普通联系人行为不变:进自己群+镜像(回归)
        self.alt.topics["555"] = 200
        self.alt.verified_topics.add("555")
        self.alt.mirror_topics["555"] = 300
        self.alt.mirror_verified_topics.add("555")
        stranger = types.SimpleNamespace(
            id=555, first_name="对方", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)
        await logic.on_user_incoming(self._event(stranger), self.alt)
        peers = [c[1] for c in self.bot.calls if c[0] == "send_message"]
        self.assertIn(ALT_GROUP, peers)
        self.assertIn(MAIN_GROUP, peers)


class ReactionClient(FakeClient):
    """记录 TL 请求对象的假客户端(表情同步测试用)。"""

    async def __call__(self, request):
        self.calls.append(("tl", request))
        return types.SimpleNamespace(updates=[])


def _reactions(*emoticons, chosen=(), recent=(), counts=None, with_recent=True):
    """构造 MessageReactions 替身:chosen=本账号贴过的表情(chosen_order=0),
    recent=[(peer_id, emoticon)] 点赞人列表,counts={emoticon: count}。
    with_recent=False 时不带 recent_reactions 字段(测识别不到的回退)。"""
    results = []
    for e in emoticons:
        results.append(types.SimpleNamespace(
            count=(counts or {}).get(e, 1),
            reaction=ReactionEmoji(emoticon=e),
            chosen_order=0 if e in chosen else None))
    ns = types.SimpleNamespace(results=results)
    if with_recent:
        ns.recent_reactions = [
            types.SimpleNamespace(
                peer_id=types.SimpleNamespace(user_id=pid),
                reaction=ReactionEmoji(emoticon=e))
            for pid, e in recent]
    return ns


def _sent_reactions(client):
    """从假客户端调用记录里抽出 SendReactionRequest 列表。"""
    return [c[1] for c in client.calls
            if c[0] == "tl" and type(c[1]).__name__ == "SendReactionRequest"]


class TestReactionEditSync(unittest.IsolatedAsyncioTestCase):
    """表情同步走编辑事件(2026-12-05 修复):Telegram 给 userbot 的反应
    变化走 UpdateEditMessage/UpdateEditChannelMessage,UpdateMessageReactions
    从未到达;且对方给本账号发出的消息贴表情时事件是 out 方向。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.main.client = ReactionClient("main")
        self.alt.client = ReactionClient("alt")
        self.ctx.bot_client = ReactionClient("bot")
        self.ctx.user_client = self.main.client
        logic.C = self.ctx
        logic.reaction_mine.clear()
        logic.reaction_slots.clear()

    def _dm_edit_event(self, chat_id, msg_id, emoticons, out=False, **rx_kw):
        msg = types.SimpleNamespace(
            id=msg_id, reactions=_reactions(*emoticons, **rx_kw), out=out,
            text="hi", entities=None, media=None, date=None)
        ev = types.SimpleNamespace(is_private=True, chat_id=chat_id, message=msg)

        async def get_sender():
            return types.SimpleNamespace(id=chat_id, bot=False)

        ev.get_sender = get_sender
        return ev

    async def test_dm_reaction_out_copy(self):
        # 用户 实测场景:alt 在话题发消息 -> 私聊给 main;main 在私聊贴 👍
        # -> alt 自己群的话题副本必须同步上("out" 方向靠 sync_map 兜底找副本)。
        # 对方(哪怕是自有账号 main)贴的反应一律由机器人代贴到副本
        # (2026-12-05 用户 定案:统一按陌生人处理,不再用点赞人 client)。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        ev = self._dm_edit_event(111, 123, ["👍"], out=True, recent=[(111, "👍")])
        await logic.on_user_edited_reaction(ev, self.alt)
        self.assertEqual(_sent_reactions(self.alt.client), [])
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, ALT_GROUP)
        self.assertEqual(reqs[0].msg_id, 54)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["👍"])

    async def test_dm_reaction_in_copy(self):
        # 对方(陌生人)发来的消息被对方贴表情 -> 自己群副本同步,由机器人
        # 代贴(2026-12-05 用户 定案,不再用本人账号)。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        ev = self._dm_edit_event(555, 42, ["❤️"])
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, MAIN_GROUP)
        self.assertEqual(reqs[0].msg_id, 900)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["❤️"])

    async def test_dm_reaction_no_change_no_apply(self):
        # agg 与已同步状态一致时不重复贴(文本编辑事件也会进来)。
        # main 贴的 👍 已由机器人代贴到副本(bot 槽记录),再来事件不重贴。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        logic.reaction_slots[("bot", "t", 54)] = {("e", "👍")}
        logic.reaction_mine[("alt", "t", 54)] = {("e", "👍")}
        ev = self._dm_edit_event(111, 123, ["👍"], out=True, recent=[(111, "👍")])
        await logic.on_user_edited_reaction(ev, self.alt)
        self.assertEqual(_sent_reactions(self.alt.client), [])
        self.assertEqual(_sent_reactions(self.main.client), [])
        self.assertEqual(_sent_reactions(self.ctx.bot_client), [])

    async def test_dm_reaction_removal_syncs(self):
        # 对方(自有账号 main)取消表情(agg 空)-> 机器人去掉它在副本上
        # 代贴的表情。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        logic.reaction_slots[("bot", "t", 54)] = {("e", "👍")}
        logic.reaction_mine[("alt", "t", 54)] = {("e", "👍")}
        ev = self._dm_edit_event(111, 123, [], out=True)
        await logic.on_user_edited_reaction(ev, self.alt)
        self.assertEqual(_sent_reactions(self.alt.client), [])
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].msg_id, 54)
        self.assertIsNone(reqs[0].reaction)

    def _topic_edit_event(self, gid, msg_id, topic_id, emoticons, sender_id, **rx_kw):
        reply_to = types.SimpleNamespace(
            reply_to_top_id=topic_id, reply_to_msg_id=topic_id,
            forum_topic=True)
        msg = types.SimpleNamespace(
            id=msg_id, reactions=_reactions(*emoticons, **rx_kw), reply_to=reply_to,
            text="hi", entities=None, media=None, date=None)
        ev = types.SimpleNamespace(
            is_private=False, is_group=True, chat_id=gid, message=msg)

        async def get_sender():
            return types.SimpleNamespace(id=sender_id, bot=sender_id == 123456789)

        ev.get_sender = get_sender
        return ev

    async def test_topic_reaction_out_copy_to_dm(self):
        # 在 alt 自己群话题的自发消息上贴表情 -> 同步到私聊。
        # 群侧反应同步走 userbot 编辑事件(bot 看不到 reactions)。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.topics["111"] = 28
        ev = self._topic_edit_event(ALT_GROUP, 54, 28, ["👍"], sender_id=222)
        await logic.on_user_edited_reaction(ev, self.alt)
        reqs = _sent_reactions(self.alt.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, 111)
        self.assertEqual(reqs[0].msg_id, 123)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["👍"])

    async def test_topic_reaction_in_copy_to_dm(self):
        # 在转发副本(机器人发的)上贴表情 -> 同步到私聊。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.topics["555"] = 4
        ev = self._topic_edit_event(
            MAIN_GROUP, 900, 4, ["❤️"], sender_id=123456789)
        await logic.on_user_edited_reaction(ev, self.main)
        reqs = _sent_reactions(self.main.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, 555)
        self.assertEqual(reqs[0].msg_id, 42)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["❤️"])

    async def test_apply_reaction_too_many_fallback(self):
        # 非 Premium 账号每条消息只能贴 1 种表情:聚合集 >1 时全集贴会
        # ReactionsTooManyError,退化为只贴一种并按实际贴上的记 mine。
        # 本场景点赞人是 main(自有账号),由机器人代贴、退化同样生效。
        class FlakyClient(ReactionClient):
            async def __call__(self, request):
                self.calls.append(("tl", request))
                if getattr(request, "reaction", None) and len(request.reaction) > 1:
                    raise ReactionsTooManyError(request)
                return types.SimpleNamespace(updates=[])

        self.ctx.bot_client = FlakyClient("bot")
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        ev = self._dm_edit_event(
            111, 123, ["👍", "❤️"], out=True,
            recent=[(111, "👍"), (111, "❤️")])
        await logic.on_user_edited_reaction(ev, self.alt)
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 2)  # 全集失败 + 退化单表情成功
        self.assertEqual(len(reqs[1].reaction), 1)
        self.assertEqual(
            logic.reaction_mine[("alt", "t", 54)],
            {("e", reqs[1].reaction[0].emoticon)})

    async def test_topic_reaction_non_owner_skips(self):
        # 群编辑事件各 userbot 都会收到:非属主账号的 handler 必须跳过,
        # 避免重复贴(属主由 sync_map 反查决定)。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.topics["111"] = 28
        ev = self._topic_edit_event(ALT_GROUP, 54, 28, ["👍"], sender_id=222)
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        self.assertEqual(_sent_reactions(self.alt.client), [])

    # ---- 表情归属(2026-12-05 用户 定案):私聊里对方贴的反应——无论
    # 外人还是另一个自有账号——镜像到副本时一律由机器人代贴(按点赞人
    # client 贴要求点赞人在群里,应用范围太小,统一按陌生人处理);本账
    # 号自己贴的仍由本账号贴到副本;私聊不变。

    async def test_self_dm_peer_reaction_on_main_copy_uses_bot(self):
        # 「你好」场景:alt(自有账号)在私聊点 👍,main 群话题副本由机器人
        # 代贴,不用 alt client(alt 已不在大号群里也贴不了)。
        self.main.sync_map["900"] = ["in", 222, 42]
        self.main.sync_rev["222:42"] = 900
        ev = self._dm_edit_event(222, 42, ["👍"], recent=[(222, "👍")])
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        self.assertEqual(_sent_reactions(self.alt.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, MAIN_GROUP)
        self.assertEqual(reqs[0].msg_id, 900)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["👍"])
        self.assertEqual(
            logic.reaction_slots[("bot", "t", 900)], {("e", "👍")})

    async def test_self_dm_acct_reaction_uses_acct_client(self):
        # 本账号(alt)在私聊点 👍(chosen_order 标记)-> 自己群副本由 alt 贴。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        ev = self._dm_edit_event(
            111, 123, ["👍"], out=True, chosen=("👍",), recent=[(222, "👍")])
        await logic.on_user_edited_reaction(ev, self.alt)
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.alt.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, ALT_GROUP)
        self.assertEqual(reqs[0].msg_id, 54)

    async def test_self_dm_both_reacted_split_acct_and_bot(self):
        # 两账号都点了同一个 👍(count=2):alt 自己点的由 alt 贴到自己群
        # 副本,main 点的由机器人代贴,两份各贴各的。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        ev = self._dm_edit_event(
            111, 123, ["👍"], out=True, chosen=("👍",),
            recent=[(222, "👍"), (111, "👍")], counts={"👍": 2})
        await logic.on_user_edited_reaction(ev, self.alt)
        self.assertEqual(len(_sent_reactions(self.alt.client)), 1)
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, ALT_GROUP)
        self.assertEqual(reqs[0].msg_id, 54)

    async def test_outsider_dm_acct_reaction_local(self):
        # 陌生人私聊:用户 在私聊点 ❤️ -> 话题副本由本地账号贴(不变)。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        ev = self._dm_edit_event(
            555, 42, ["❤️"], chosen=("❤️",), recent=[(111, "❤️")])
        await logic.on_user_edited_reaction(ev, self.main)
        reqs = _sent_reactions(self.main.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, MAIN_GROUP)
        self.assertEqual(reqs[0].msg_id, 900)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["❤️"])

    async def test_unidentified_reactor_falls_back_local(self):
        # 识别不到点赞人(recent_reactions 字段缺失且 chosen 无标记):
        # 回退本地账号代贴,不误判成对方账号。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        ev = self._dm_edit_event(111, 123, ["👍"], out=True, with_recent=False)
        await logic.on_user_edited_reaction(ev, self.alt)
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.alt.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].msg_id, 54)

    async def test_topic_reaction_removal_to_dm(self):
        # 取消表情双向:话题里取消 -> 私聊上本账号的表情也清掉。
        # 前置状态:此前话题贴 👍 已同步到私聊(DM 侧已贴记录在)。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.topics["111"] = 28
        logic.reaction_slots[("alt", "t", 54)] = {("e", "👍")}
        logic.reaction_mine[("alt", "t", 54)] = {("e", "👍")}
        logic.reaction_slots[("alt", "d", 123)] = {("e", "👍")}
        logic.reaction_mine[("alt", "d", 123)] = {("e", "👍")}
        ev = self._topic_edit_event(ALT_GROUP, 54, 28, [], sender_id=222)
        await logic.on_user_edited_reaction(ev, self.alt)
        reqs = _sent_reactions(self.alt.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, 111)
        self.assertEqual(reqs[0].msg_id, 123)
        self.assertIsNone(reqs[0].reaction)

    async def test_both_handlers_no_loop_no_dup(self):
        # 两边都跑脚本(同进程双账号):同一反应被两个 handler 各处理一次,
        # 每份副本只贴一次;重复事件不再贴(不回环、不重复)。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        self.main.sync_map["900"] = ["in", 222, 42]
        self.main.sync_rev["222:42"] = 900
        # main 在私聊点了 👍:alt 视角事件(chosen 无、recent 是 main)
        ev_alt = self._dm_edit_event(111, 123, ["👍"], out=True, recent=[(111, "👍")])
        await logic.on_user_edited_reaction(ev_alt, self.alt)
        # main 视角事件(chosen 有、recent 是 main)
        ev_main = self._dm_edit_event(
            222, 42, ["👍"], chosen=("👍",), recent=[(111, "👍")])
        await logic.on_user_edited_reaction(ev_main, self.main)
        # 重复投递同一批事件(编辑事件会多次进来)
        await logic.on_user_edited_reaction(ev_alt, self.alt)
        await logic.on_user_edited_reaction(ev_main, self.main)
        # alt 群副本由机器人代贴 1 次(main 是对方)、main 群副本由 main
        # 本人贴 1 次(自己点的),alt client 不动
        self.assertEqual(_sent_reactions(self.alt.client), [])
        reqs = _sent_reactions(self.main.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual((reqs[0].peer, reqs[0].msg_id), (MAIN_GROUP, 900))
        bot_reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(bot_reqs), 1)
        self.assertEqual((bot_reqs[0].peer, bot_reqs[0].msg_id), (ALT_GROUP, 54))

    # ---- 外人反应改机器人代贴(2026-12-05 用户 定案):陌生人在私聊贴的
    # 表情镜像到话题副本时用机器人身份,不再用 用户 本人账号(会混淆);
    # 用户 自己贴的仍用本人账号;私聊侧不变。

    async def test_outsider_peer_reaction_uses_bot(self):
        # 陌生人 555 在私聊贴 👍 -> 话题副本由机器人贴,本人账号不动。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        ev = self._dm_edit_event(555, 42, ["👍"], recent=[(555, "👍")])
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, MAIN_GROUP)
        self.assertEqual(reqs[0].msg_id, 900)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["👍"])
        self.assertEqual(
            logic.reaction_slots[("bot", "t", 900)], {("e", "👍")})

    async def test_outsider_peer_reaction_removal_uses_bot(self):
        # 陌生人取消表情(agg 空)-> 机器人去掉它在副本上的反应。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        logic.reaction_slots[("bot", "t", 900)] = {("e", "👍")}
        logic.reaction_mine[("main", "t", 900)] = {("e", "👍")}
        ev = self._dm_edit_event(555, 42, [])
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].msg_id, 900)
        self.assertIsNone(reqs[0].reaction)

    async def test_outsider_mixed_reactors_split_bot_and_acct(self):
        # 陌生人 👍 + 用户 本人 ❤️ 同在一条私聊消息上:副本上机器人贴 👍、
        # 本人账号贴 ❤️,各贴各的。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        ev = self._dm_edit_event(
            555, 42, ["👍", "❤️"], chosen=("❤️",),
            recent=[(555, "👍"), (111, "❤️")])
        await logic.on_user_edited_reaction(ev, self.main)
        bot_reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(bot_reqs), 1)
        self.assertEqual([r.emoticon for r in bot_reqs[0].reaction], ["👍"])
        acct_reqs = _sent_reactions(self.main.client)
        self.assertEqual(len(acct_reqs), 1)
        self.assertEqual([r.emoticon for r in acct_reqs[0].reaction], ["❤️"])

    async def test_bot_applied_reaction_no_loop_to_dm(self):
        # 机器人代贴到副本后,userbot 收到话题编辑事件不能把机器人贴的
        # 当成 用户 点的再同步回私聊(reaction_mine 并集含 bot 槽)。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        self.main.topics["555"] = 4
        ev = self._dm_edit_event(555, 42, ["👍"], recent=[(555, "👍")])
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(len(_sent_reactions(self.ctx.bot_client)), 1)
        # 话题侧事件:副本聚合就是机器人刚贴的 👍
        tev = self._topic_edit_event(
            MAIN_GROUP, 900, 4, ["👍"], sender_id=123456789)
        await logic.on_user_edited_reaction(tev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        self.assertEqual(len(_sent_reactions(self.ctx.bot_client)), 1)

    async def test_outsider_bot_too_many_fallback(self):
        # 机器人也是非 Premium、每条限 1 种:陌生人贴两种表情时机器人
        # 全集贴会 ReactionsTooManyError,退化只贴一种(沿用既有逻辑)。
        class FlakyBotClient(ReactionClient):
            async def __call__(self, request):
                self.calls.append(("tl", request))
                if getattr(request, "reaction", None) and len(request.reaction) > 1:
                    raise ReactionsTooManyError(request)
                return types.SimpleNamespace(updates=[])

        self.ctx.bot_client = FlakyBotClient("bot")
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        ev = self._dm_edit_event(
            555, 42, ["👍", "❤️"], recent=[(555, "👍"), (555, "❤️")])
        await logic.on_user_edited_reaction(ev, self.main)
        reqs = _sent_reactions(self.ctx.bot_client)
        self.assertEqual(len(reqs), 2)  # 全集失败 + 退化单表情成功
        self.assertEqual(len(reqs[1].reaction), 1)
        self.assertEqual(
            logic.reaction_slots[("bot", "t", 900)],
            {("e", reqs[1].reaction[0].emoticon)})

    # ---- 同表情双反应(2026-12-05 用户 实测 bug):对方先贴、用户 后贴
    # 同一个表情时,话题侧聚合差集 agg-mine 为 ∅ 会把 用户 的反应吞掉;
    # 修复:话题侧也按点赞人识别,自有账号手点的(非脚本经该账号贴的)
    # 算 用户 的,同步到私聊。

    async def test_topic_same_emoji_as_bot_syncs_to_dm(self):
        # 对方先在私聊贴 ❤,机器人已代贴到话题副本(bot 槽);用户 再在
        # 副本上点同一个 ❤(聚合仍只有 ❤、count=2)-> 必须同步到私聊。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        self.main.topics["555"] = 4
        logic.reaction_slots[("bot", "t", 900)] = {("e", "❤")}
        logic.reaction_mine[("main", "t", 900)] = {("e", "❤")}
        ev = self._topic_edit_event(
            MAIN_GROUP, 900, 4, ["❤"], sender_id=123456789,
            chosen=("❤",), counts={"❤": 2},
            recent=[(123456789, "❤"), (111, "❤")])
        await logic.on_user_edited_reaction(ev, self.main)
        reqs = _sent_reactions(self.main.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, 555)
        self.assertEqual(reqs[0].msg_id, 42)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["❤"])

    async def test_topic_same_emoji_removal_syncs_to_dm(self):
        # 用户 取消自己在副本上点的 ❤(只剩机器人的,count=1)->
        # 私聊上本账号的 ❤ 也要清掉。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        self.main.topics["555"] = 4
        logic.reaction_slots[("bot", "t", 900)] = {("e", "❤")}
        logic.reaction_slots[("main", "t", 900)] = {("e", "❤")}
        logic.reaction_mine[("main", "t", 900)] = {("e", "❤")}
        logic.reaction_slots[("main", "d", 42)] = {("e", "❤")}
        logic.reaction_mine[("main", "d", 42)] = {("e", "❤")}
        ev = self._topic_edit_event(
            MAIN_GROUP, 900, 4, ["❤"], sender_id=123456789,
            recent=[(123456789, "❤")])
        await logic.on_user_edited_reaction(ev, self.main)
        reqs = _sent_reactions(self.main.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, 555)
        self.assertEqual(reqs[0].msg_id, 42)
        self.assertIsNone(reqs[0].reaction)

    async def test_topic_bot_only_reaction_no_dm_apply_with_reactors(self):
        # 只有机器人代贴的 ❤(点赞人只有机器人)-> 不当成 用户 点的,
        # 不回环同步到私聊(带 reactors 时同样成立)。
        self.main.sync_map["900"] = ["in", 555, 42]
        self.main.sync_rev["555:42"] = 900
        self.main.topics["555"] = 4
        logic.reaction_slots[("bot", "t", 900)] = {("e", "❤")}
        logic.reaction_mine[("main", "t", 900)] = {("e", "❤")}
        ev = self._topic_edit_event(
            MAIN_GROUP, 900, 4, ["❤"], sender_id=123456789,
            recent=[(123456789, "❤")])
        await logic.on_user_edited_reaction(ev, self.main)
        self.assertEqual(_sent_reactions(self.main.client), [])
        self.assertEqual(_sent_reactions(self.ctx.bot_client), [])

    async def test_dm_peer_first_then_acct_same_emoji(self):
        # DM 侧顺序版:对方(main)先贴 ❤ -> 机器人代贴到 alt 副本;
        # alt 再在私聊贴同一个 ❤(count=2)-> alt 自己贴到副本。
        self.alt.sync_map["54"] = ["out", 111, 123]
        self.alt.sent_map["123"] = 54
        ev1 = self._dm_edit_event(111, 123, ["❤"], out=True, recent=[(111, "❤")])
        await logic.on_user_edited_reaction(ev1, self.alt)
        self.assertEqual(len(_sent_reactions(self.ctx.bot_client)), 1)
        ev2 = self._dm_edit_event(
            111, 123, ["❤"], out=True, chosen=("❤",), counts={"❤": 2},
            recent=[(222, "❤"), (111, "❤")])
        await logic.on_user_edited_reaction(ev2, self.alt)
        reqs = _sent_reactions(self.alt.client)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].peer, ALT_GROUP)
        self.assertEqual(reqs[0].msg_id, 54)
        self.assertEqual([r.emoticon for r in reqs[0].reaction], ["❤"])
        # 机器人不重复贴
        self.assertEqual(len(_sent_reactions(self.ctx.bot_client)), 1)

class ThreadNotFoundBotClient(TopicBotClient):
    """往死话题发消息直接抛 MESSAGE_THREAD_NOT_FOUND(2026-12-09 兜底形态)。"""

    def __init__(self, name, dead_topics):
        super().__init__(name)
        self.dead_topics = set(int(t) for t in dead_topics)

    async def send_message(self, peer, text, **kw):
        rt = kw.get("reply_to")
        if rt is not None and int(rt) in self.dead_topics:
            self.calls.append(("send_message", peer, text))
            raise RuntimeError("MESSAGE_THREAD_NOT_FOUND")
        return await super().send_message(peer, text, **kw)


class TestStrangerVerify(unittest.IsolatedAsyncioTestCase):
    """陌生人人机验证(2026-12-09):最外层第一道门,随机关键词/贴纸通过,
    超时丢弃,名单按账号隔离;/unverify 标记待重新验证不删话题;删话题失败如实报错;
    话题不存在报错时重建重试。"""

    def setUp(self):
        self.ctx, self.main, self.alt, self.logs = make_ctx()
        self.bot = TopicBotClient("bot")
        self.ctx.bot_client = self.bot
        self.ctx.stranger_mode = "verify"
        self.ctx.verify_keyword = ""
        self.ctx.verify_timeout = 600
        logic.C = self.ctx
        self._orig_archive = logic.maybe_archive
        self._orig_del_topic = logic._delete_topic

        async def _noop_archive(user, acct=None):
            return None

        logic.maybe_archive = _noop_archive
        self.sender = types.SimpleNamespace(
            id=777, first_name="陌生人", last_name="", username=None,
            bot=False, contact=False, mutual_contact=False)

    def tearDown(self):
        logic.maybe_archive = self._orig_archive
        logic._delete_topic = self._orig_del_topic

    def _event(self, mid, text="你好", sticker=False, sender=None):
        sender = sender or self.sender
        msg = types.SimpleNamespace(
            id=mid, text=text, entities=None, media=None, reply_to=None,
            date=None, fwd_from=None, out=False,
            sticker=object() if sticker else None)

        class Ev:
            is_private = True
            message = msg

            async def get_sender(self):
                return sender

        return Ev()

    def _prompts(self, acct):
        return [c for c in acct.client.calls
                if c[0] == "send_message" and c[1] == 777]

    async def test_verify_outermost_before_quarantine(self):
        # 广告文案也先验证:不建话题、不进隔离、提示由本号发、带随机词
        await logic.on_user_incoming(
            self._event(1, text="免费领红包 加微信 赚钱"), self.main)
        self.assertNotIn("777", self.main.topics)
        self.assertNotIn("777", self.main.quarantined)
        entry = self.main.pending_verify["777"]
        self.assertEqual(len(entry["keyword"]), 4)
        prompts = self._prompts(self.main)
        self.assertEqual(len(prompts), 1)
        self.assertIn(entry["keyword"], prompts[0][2])
        self.assertIn("表情包", prompts[0][2])
        self.assertIn("点击关键词可复制", prompts[0][2])
        # 机器人没给陌生人发任何消息
        self.assertEqual(
            [c for c in self.bot.calls if c[0] == "send_message"], [])

    async def test_pass_by_random_keyword_delivers_stash(self):
        await logic.on_user_incoming(self._event(1, text="你好呀"), self.main)
        kw = self.main.pending_verify["777"]["keyword"]
        await logic.on_user_incoming(self._event(2, text="在吗"), self.main)
        self.assertNotIn("777", self.main.topics)  # 还没通过,继续暂存
        await logic.on_user_incoming(self._event(3, text=kw), self.main)
        self.assertIn("777", self.main.verified)
        self.assertNotIn("777", self.main.pending_verify)
        self.assertIn("777", self.main.topics)
        texts = [c[2] for c in self.bot.calls if c[0] == "send_message"]
        self.assertIn("你好呀", texts)
        self.assertIn("在吗", texts)
        self.assertNotIn(kw, texts)  # 关键词本身不转发

    async def test_pass_by_sticker(self):
        await logic.on_user_incoming(self._event(1, text="hi"), self.main)
        await logic.on_user_incoming(
            self._event(2, text="", sticker=True), self.main)
        self.assertIn("777", self.main.verified)
        self.assertIn("777", self.main.topics)

    async def test_wrong_keyword_does_not_pass(self):
        await logic.on_user_incoming(self._event(1, text="hi"), self.main)
        await logic.on_user_incoming(self._event(2, text="zzzz"), self.main)
        self.assertIn("777", self.main.pending_verify)
        self.assertNotIn("777", self.main.topics)

    async def test_fixed_keyword_override(self):
        self.ctx.verify_keyword = "open123"
        await logic.on_user_incoming(self._event(1, text="hi"), self.main)
        self.assertEqual(self.main.pending_verify["777"]["keyword"], "open123")
        await logic.on_user_incoming(self._event(2, text="open123"), self.main)
        self.assertIn("777", self.main.verified)

    async def test_timeout_discards_and_new_keyword(self):
        await logic.on_user_incoming(self._event(1, text="hi"), self.main)
        entry = self.main.pending_verify["777"]
        old_kw = entry["keyword"]
        entry["at"] -= 601
        self.assertEqual(logic._expire_pending(self.main), 1)
        self.assertNotIn("777", self.main.pending_verify)
        # 过期后旧词无效,新消息重新开始验证
        await logic.on_user_incoming(self._event(2, text=old_kw), self.main)
        self.assertIn("777", self.main.pending_verify)
        self.assertNotIn("777", self.main.verified)

    async def test_exemptions_and_report_mode(self):
        contact = types.SimpleNamespace(
            id=888, first_name="联系人", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)
        await logic.on_user_incoming(
            self._event(1, sender=contact), self.main)
        self.assertIn("888", self.main.topics)  # 联系人免验证直达
        self.main.verified = {"777": {}}
        await logic.on_user_incoming(self._event(2), self.main)
        self.assertIn("777", self.main.topics)  # 已验证免验
        self.ctx.stranger_mode = "report"
        other = types.SimpleNamespace(
            id=999, first_name="路人", last_name="", username=None,
            bot=False, contact=False, mutual_contact=False)
        await logic.on_user_incoming(self._event(3, sender=other), self.main)
        self.assertIn("999", self.main.topics)  # report 模式不验证
        self.assertEqual(getattr(self.main, "pending_verify", {}), {})

    async def test_pending_isolated_per_account(self):
        await logic.on_user_incoming(self._event(1), self.alt)
        self.assertIn("777", self.alt.pending_verify)
        self.assertNotIn("777", getattr(self.main, "pending_verify", {}))
        kw = self.alt.pending_verify["777"]["keyword"]
        await logic.on_user_incoming(self._event(2, text=kw), self.alt)
        self.assertIn("777", self.alt.verified)
        self.assertIn("777", self.alt.topics)
        self.assertIn("777", self.alt.mirror_topics)  # 通过后照常镜像主群

    async def test_ad_stash_quarantined_after_pass(self):
        orig_score = logic.ad_score
        orig_quar = logic.quarantine_message
        seen = []

        async def _fake_quar(sender, msg, score, reasons, acct=None):
            seen.append(msg.id)
            acct.quarantined[str(sender.id)] = {}
            return True

        logic.ad_score = lambda t: (99, ["x"])
        logic.quarantine_message = _fake_quar
        try:
            await logic.on_user_incoming(self._event(1, text="广告"), self.main)
            self.assertEqual(seen, [])  # 验证前不打分不隔离
            kw = self.main.pending_verify["777"]["keyword"]
            await logic.on_user_incoming(self._event(2, text=kw), self.main)
            self.assertEqual(seen, [1])  # 通过后暂存消息走广告打分进隔离
            self.assertNotIn("777", self.main.topics)
        finally:
            logic.ad_score = orig_score
            logic.quarantine_message = orig_quar

    async def test_unverify_marks_reverify_keeps_topic(self):
        # /unverify 不删话题:只清记录+标记待重新验证,下次私聊被拦截,
        # 通过后暂存消息进原话题(不新建)。
        self.main.verified = {"777": {}}
        self.main.initiated = {"777": {}}
        self.main.topics["777"] = 500
        deleted = []

        async def _fake_del(topic_id, group_id=None):
            deleted.append(topic_id)
            return True

        logic._delete_topic = _fake_del
        await logic.execute_command("/unverify", None, 777, 500, self.main, MAIN_GROUP)
        self.assertNotIn("777", self.main.verified)
        self.assertNotIn("777", self.main.initiated)
        self.assertEqual(self.main.topics["777"], 500)  # 话题保留
        self.assertEqual(deleted, [])  # 没删话题
        self.assertIn("777", self.main.reverify)
        texts = [c[2] for c in self.bot.calls if c[0] == "send_message"]
        self.assertTrue(any("话题保留不删" in t and "会被人机验证拦截" in t
                            for t in texts))
        # 下次私聊:已有话题也被最外层拦截,不转发
        await logic.on_user_incoming(self._event(1, text="测试消息"), self.main)
        self.assertIn("777", self.main.pending_verify)
        texts = [c[2] for c in self.bot.calls if c[0] == "send_message"]
        self.assertNotIn("测试消息", texts)
        # 通过后进原话题 500,不新建话题,标记清除
        kw = self.main.pending_verify["777"]["keyword"]
        await logic.on_user_incoming(self._event(2, text=kw), self.main)
        self.assertEqual(self.main.topics["777"], 500)
        self.assertNotIn("777", self.main.reverify)
        self.assertIn("777", self.main.verified)
        delivered = [c for c in self.bot.calls
                     if c[0] == "send_message" and c[2] == "测试消息"]
        self.assertEqual(len(delivered), 1)

    async def test_unverify_contact_intercepted_and_timeout_keeps_mark(self):
        # 联系人被 /unverify 后同样拦截(方便测试);超时标记保留,
        # 下次私聊重新发提示继续验证。
        contact = types.SimpleNamespace(
            id=888, first_name="联系人", last_name="", username=None,
            bot=False, contact=True, mutual_contact=True)
        self.main.topics["888"] = 501
        await logic.execute_command("/unverify", None, 888, 501, self.main, MAIN_GROUP)
        self.assertIn("888", self.main.reverify)
        await logic.on_user_incoming(
            self._event(1, text="hi", sender=contact), self.main)
        self.assertIn("888", self.main.pending_verify)  # 联系人也被拦截
        entry = self.main.pending_verify["888"]
        entry["at"] -= 601
        self.assertEqual(logic._expire_pending(self.main), 1)
        self.assertIn("888", self.main.reverify)  # 超时标记保留
        await logic.on_user_incoming(
            self._event(2, text="again", sender=contact), self.main)
        self.assertIn("888", self.main.pending_verify)  # 重新开始验证

    async def test_delete_topic_failure_reported_honestly(self):
        self.main.topics["777"] = 500

        async def _fail_del(topic_id, group_id=None):
            return False

        logic._delete_topic = _fail_del
        await logic._do_block(777, self.main, report=False)
        texts = [c[2] for c in self.bot.calls if c[0] == "send_message"]
        self.assertTrue(any("话题删除失败" in t for t in texts))
        self.assertFalse(any("话题已删除" in t for t in texts))

    async def test_block_without_topic_no_delete_claim(self):
        async def _ok_del(topic_id, group_id=None):
            return True

        logic._delete_topic = _ok_del
        await logic._do_block(777, self.main, report=False)
        texts = [c[2] for c in self.bot.calls if c[0] == "send_message"]
        self.assertFalse(any("话题已删除" in t for t in texts))

    async def test_post_inbound_thread_not_found_rebuilds(self):
        bot = ThreadNotFoundBotClient("bot", dead_topics={500})
        self.ctx.bot_client = bot
        self.alt.topics["777"] = 500
        self.alt.verified_topics.add("777")
        msg = types.SimpleNamespace(
            id=115, text="233", entities=None, media=None, reply_to=None)
        await logic.post_inbound(self.sender, msg, 500, self.alt)
        new_tid = self.alt.topics["777"]
        self.assertNotEqual(new_tid, 500)
        texts = [c[2] for c in bot.calls if c[0] == "send_message"]
        self.assertEqual(texts[-1], "233")  # 重建后重发成功,不丢消息




if __name__ == "__main__":
    unittest.main()
