#!/usr/bin/env python3
"""setup_account.py 离线测试(2026-12-05):假客户端,不连 Telegram。

覆盖:ID 转换、邀请链接解析、隐私规则转换与合并(读旧规则->加例外->
去重/冲突报错)、配置片段生成、幂等判断、建群/拉机器人/入群/隐私例外
各步的假客户端行为(含隐私受限走链接、已在群里视为成功)。

跑法: python -m unittest test_setup_account -v   (需要 telethon 环境)
"""

import asyncio
import os
import sys
import types
import unittest

from telethon.errors import (
    UserAlreadyParticipantError,
    UserNotParticipantError,
    UserPrivacyRestrictedError,
)
from telethon.tl.functions.account import GetPrivacyRequest, SetPrivacyRequest
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    EditAdminRequest,
    GetParticipantRequest,
    InviteToChannelRequest,
)
from telethon.tl.functions.messages import (
    ExportChatInviteRequest,
    ImportChatInviteRequest,
)
from telethon.tl.types import (
    InputPrivacyValueAllowChatParticipants,
    InputPrivacyValueAllowContacts,
    InputPrivacyValueAllowUsers,
    InputPrivacyValueDisallowChatParticipants,
    PrivacyValueAllowChatParticipants,
    PrivacyValueAllowContacts,
    PrivacyValueAllowUsers,
    PrivacyValueDisallowChatParticipants,
)
from telethon.tl.types.account import PrivacyRules

BASE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(BASE, "relay_logic.py")):
    BASE = os.path.dirname(BASE)  # 仓库布局:测试在 tests/ 下,源码在上一级
sys.path.insert(0, BASE)

import setup_account as sa

LOBBY_MARKED = -1001234567890
LOBBY_BARE = 1234567890


def run(coro):
    return asyncio.run(coro)


# ---------- 假客户端 ----------

class FakeClient:
    """按请求类型分发的假 Telethon 客户端,记录所有调用。"""

    def __init__(self, name="fake"):
        self.name = name
        self.calls = []            # [(请求类名, request)]
        self.handlers = {}         # 请求类 -> async callable(request) 或异常实例
        self.entities = {}         # get_entity 的 key -> 实体(或异常实例)
        self.me = types.SimpleNamespace(id=999, first_name="小号", username="alt_user")

    async def __call__(self, request):
        self.calls.append((type(request).__name__, request))
        h = self.handlers.get(type(request))
        if isinstance(h, Exception):
            raise h
        if h is not None:
            return await h(request)
        return types.SimpleNamespace()

    async def get_entity(self, key):
        v = self.entities.get(key)
        if isinstance(v, Exception):
            raise v
        if v is None:
            raise ValueError(f"no entity for {key!r}")
        return v

    async def get_me(self):
        return self.me

    def called(self, cls):
        return [r for n, r in self.calls if n == cls.__name__]


def fake_user(uid, access_hash=777):
    return types.SimpleNamespace(id=uid, access_hash=access_hash,
                                 first_name="U", username=f"u{uid}")


# ---------- 纯函数 ----------

class TestIdConvert(unittest.TestCase):
    def test_marked_to_bare(self):
        self.assertEqual(sa.bare_chat_id(LOBBY_MARKED), LOBBY_BARE)

    def test_bare_to_marked(self):
        self.assertEqual(sa.marked_chat_id(LOBBY_BARE), LOBBY_MARKED)

    def test_round_trip(self):
        self.assertEqual(sa.bare_chat_id(sa.marked_chat_id(12345)), 12345)
        self.assertEqual(sa.bare_chat_id(12345), 12345)


class TestParseInviteHash(unittest.TestCase):
    def test_plus_link(self):
        self.assertEqual(sa.parse_invite_hash("https://t.me/+AbCdEfGh"), "AbCdEfGh")

    def test_joinchat_link(self):
        self.assertEqual(sa.parse_invite_hash("https://t.me/joinchat/AbCdEfGh"), "AbCdEfGh")

    def test_trailing_slash(self):
        self.assertEqual(sa.parse_invite_hash("https://t.me/+AbCdEfGh/"), "AbCdEfGh")

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            sa.parse_invite_hash("")


class TestExistingGroupId(unittest.TestCase):
    CFG = {"accounts": [{"tag": "main", "session": "relay"},
                        {"tag": "alt", "session": "relay2", "group_id": -100999}]}

    def test_cli_wins(self):
        self.assertEqual(sa.existing_group_id(self.CFG, "alt", -100111), -100111)

    def test_from_entry(self):
        self.assertEqual(sa.existing_group_id(self.CFG, "alt"), -100999)

    def test_none_when_not_set(self):
        self.assertIsNone(sa.existing_group_id(self.CFG, "main"))
        self.assertIsNone(sa.existing_group_id({}, "alt"))


class TestBuildSnippet(unittest.TestCase):
    def test_defaults(self):
        s = sa.build_account_snippet({}, "alt", "relay2", -100123)
        self.assertEqual(s["tag"], "alt")
        self.assertEqual(s["session"], "relay2")
        self.assertTrue(s["enabled"])
        self.assertEqual(s["group_id"], -100123)
        self.assertTrue(s["mirror"])
        self.assertEqual(s["presence_window_min"], 10)
        self.assertEqual(s["presence_poll_sec"], 60)
        self.assertFalse(s["mirror_backfill"])
        self.assertNotIn("label", s)

    def test_entry_values_preserved(self):
        cfg = {"accounts": [{"tag": "alt", "mirror": False,
                             "presence_window_min": 5, "mirror_backfill": True,
                             "label": "小号"}]}
        s = sa.build_account_snippet(cfg, "alt", "relay2", -100123)
        self.assertFalse(s["mirror"])
        self.assertEqual(s["presence_window_min"], 5)
        self.assertTrue(s["mirror_backfill"])
        self.assertEqual(s["label"], "小号")

    def test_label_param_wins(self):
        s = sa.build_account_snippet({}, "alt", "relay2", -100123, label="二号")
        self.assertEqual(s["label"], "二号")


class TestToInputRules(unittest.TestCase):
    def test_simple_and_chat_rules(self):
        rules = [PrivacyValueAllowContacts(),
                 PrivacyValueAllowChatParticipants(chats=[111])]
        out = sa.to_input_rules(rules, {})
        self.assertIsInstance(out[0], InputPrivacyValueAllowContacts)
        self.assertIsInstance(out[1], InputPrivacyValueAllowChatParticipants)
        self.assertEqual(out[1].chats, [111])

    def test_allow_users_with_access_hash(self):
        rules = [PrivacyValueAllowUsers(users=[42])]
        out = sa.to_input_rules(rules, {42: fake_user(42, access_hash=555)})
        self.assertIsInstance(out[0], InputPrivacyValueAllowUsers)
        self.assertEqual(out[0].users[0].user_id, 42)
        self.assertEqual(out[0].users[0].access_hash, 555)

    def test_allow_users_missing_hash_raises(self):
        with self.assertRaises(sa.StepError):
            sa.to_input_rules([PrivacyValueAllowUsers(users=[42])], {})

    def test_unknown_rule_raises(self):
        with self.assertRaises(sa.StepError):
            sa.to_input_rules([object()], {})


class TestMergeAllowChat(unittest.TestCase):
    def test_append_new_rule(self):
        rules = [InputPrivacyValueAllowContacts()]
        out, changed = sa.merge_allow_chat(rules, LOBBY_BARE)
        self.assertTrue(changed)
        self.assertEqual(len(out), 2)
        self.assertIsInstance(out[0], InputPrivacyValueAllowContacts)  # 级别不动
        self.assertEqual(out[1].chats, [LOBBY_BARE])

    def test_append_to_existing_allow(self):
        rules = [InputPrivacyValueAllowContacts(),
                 InputPrivacyValueAllowChatParticipants(chats=[111])]
        out, changed = sa.merge_allow_chat(rules, LOBBY_BARE)
        self.assertTrue(changed)
        self.assertEqual(out[1].chats, [111, LOBBY_BARE])

    def test_already_present_no_change(self):
        rules = [InputPrivacyValueAllowChatParticipants(chats=[LOBBY_BARE])]
        out, changed = sa.merge_allow_chat(rules, LOBBY_BARE)
        self.assertFalse(changed)
        self.assertEqual(out[0].chats, [LOBBY_BARE])

    def test_disallow_conflict_raises(self):
        rules = [InputPrivacyValueDisallowChatParticipants(chats=[LOBBY_BARE])]
        with self.assertRaises(sa.StepError):
            sa.merge_allow_chat(rules, LOBBY_BARE)


# ---------- 假客户端步骤 ----------

class TestEnsureOwnGroup(unittest.TestCase):
    def test_existing_skips_create(self):
        c = FakeClient()
        c.entities[-100999] = types.SimpleNamespace(id=999)
        gid = run(sa.ensure_own_group(c, "标题", -100999))
        self.assertEqual(gid, -100999)
        self.assertEqual(c.called(CreateChannelRequest), [])

    def test_existing_unresolvable_raises(self):
        c = FakeClient()
        with self.assertRaises(sa.StepError):
            run(sa.ensure_own_group(c, "标题", -100999))

    def test_create_forum_megagroup(self):
        c = FakeClient()

        async def create(req):
            return types.SimpleNamespace(chats=[types.SimpleNamespace(id=555000111)])
        c.handlers[CreateChannelRequest] = create
        gid = run(sa.ensure_own_group(c, "小号私聊", None))
        self.assertEqual(gid, sa.marked_chat_id(555000111))
        req = c.called(CreateChannelRequest)[0]
        self.assertTrue(req.megagroup)
        self.assertTrue(req.forum)
        self.assertEqual(req.title, "小号私聊")


class TestEnsureBotAdmin(unittest.TestCase):
    def test_invite_and_promote(self):
        c = FakeClient()
        run(sa.ensure_bot_admin(c, "GROUP", "BOT"))
        self.assertEqual(len(c.called(InviteToChannelRequest)), 1)
        edit = c.called(EditAdminRequest)[0]
        self.assertTrue(edit.admin_rights.manage_topics)
        self.assertTrue(edit.admin_rights.delete_messages)

    def test_already_participant_tolerated(self):
        c = FakeClient()
        c.handlers[InviteToChannelRequest] = UserAlreadyParticipantError(None)
        run(sa.ensure_bot_admin(c, "GROUP", "BOT"))
        self.assertEqual(len(c.called(EditAdminRequest)), 1)


class TestEnsureMember(unittest.TestCase):
    def _setup(self):
        main_c = FakeClient("main")
        new_c = FakeClient("new")
        main_c.entities[LOBBY_MARKED] = "LOBBY"
        main_c.entities["alt_user"] = "ALT_ENTITY"
        return main_c, new_c

    def test_direct_invite(self):
        main_c, new_c = self._setup()
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))
        self.assertEqual(len(main_c.called(InviteToChannelRequest)), 1)
        # 拉完必须验证成员身份,验证通过才算成功,不走链接
        self.assertEqual(len(main_c.called(GetParticipantRequest)), 1)
        self.assertEqual(main_c.called(ExportChatInviteRequest), [])
        self.assertEqual(new_c.called(ImportChatInviteRequest), [])

    def test_already_participant(self):
        # 已在群里:拉入报 AlreadyParticipant,验证确认在群后跳过,不走链接
        main_c, new_c = self._setup()
        main_c.handlers[InviteToChannelRequest] = UserAlreadyParticipantError(None)
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))
        self.assertEqual(len(main_c.called(GetParticipantRequest)), 1)
        self.assertEqual(main_c.called(ExportChatInviteRequest), [])
        self.assertEqual(new_c.called(ImportChatInviteRequest), [])

    def test_privacy_restricted_falls_back_to_link(self):
        main_c, new_c = self._setup()
        main_c.handlers[InviteToChannelRequest] = UserPrivacyRestrictedError(None)

        async def export(req):
            return types.SimpleNamespace(link="https://t.me/+HashXYZ")
        main_c.handlers[ExportChatInviteRequest] = export
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))
        imp = new_c.called(ImportChatInviteRequest)
        self.assertEqual(len(imp), 1)
        self.assertEqual(imp[0].hash, "HashXYZ")

    def test_unresolvable_entity_falls_back_to_link(self):
        main_c, new_c = self._setup()
        del main_c.entities["alt_user"]  # 用户名和 ID 都解析不到
        new_c.entities[LOBBY_MARKED] = "LOBBY"  # 加入后新账号能解析到群(自查用)

        async def export(req):
            return types.SimpleNamespace(link="https://t.me/joinchat/HashABC")
        main_c.handlers[ExportChatInviteRequest] = export
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))
        self.assertEqual(main_c.called(InviteToChannelRequest), [])
        self.assertEqual(new_c.called(ImportChatInviteRequest)[0].hash, "HashABC")
        # 主账号解析不到实体时用新账号自查验证
        self.assertEqual(len(new_c.called(GetParticipantRequest)), 1)

    def test_override_link_skips_invite(self):
        main_c, new_c = self._setup()
        new_c.entities[LOBBY_MARKED] = "LOBBY"  # 加入后自查用
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby",
                             invite_link_override="https://t.me/+GivenLink"))
        self.assertEqual(main_c.called(InviteToChannelRequest), [])
        self.assertEqual(main_c.called(ExportChatInviteRequest), [])
        self.assertEqual(new_c.called(ImportChatInviteRequest)[0].hash, "GivenLink")
        self.assertEqual(len(new_c.called(GetParticipantRequest)), 1)

    def test_import_already_participant_ok(self):
        main_c, new_c = self._setup()
        new_c.entities[LOBBY_MARKED] = "LOBBY"  # 自查用
        new_c.handlers[ImportChatInviteRequest] = UserAlreadyParticipantError(None)
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby",
                             invite_link_override="https://t.me/+GivenLink"))

    def test_invite_silent_fail_falls_back_to_link(self):
        # 拉入接口返回成功但验证不在群里(隐私限制静默失败)-> 走链接 -> 验证在群
        main_c, new_c = self._setup()
        checks = {"n": 0}

        async def get_participant(req):
            checks["n"] += 1
            if checks["n"] == 1:
                raise UserNotParticipantError(None)
            return types.SimpleNamespace()
        main_c.handlers[GetParticipantRequest] = get_participant

        async def export(req):
            return types.SimpleNamespace(link="https://t.me/+SilentFail")
        main_c.handlers[ExportChatInviteRequest] = export
        run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))
        self.assertEqual(len(main_c.called(InviteToChannelRequest)), 1)
        self.assertEqual(len(main_c.called(ExportChatInviteRequest)), 1)
        imp = new_c.called(ImportChatInviteRequest)
        self.assertEqual(len(imp), 1)
        self.assertEqual(imp[0].hash, "SilentFail")
        # 拉入后验证一次(不在),链接加入后又验证一次(在)
        self.assertEqual(len(main_c.called(GetParticipantRequest)), 2)

    def test_link_join_still_not_member_raises(self):
        # 走链接加入后验证仍不在群里 -> 明确报错,不静默
        main_c, new_c = self._setup()
        main_c.handlers[InviteToChannelRequest] = UserPrivacyRestrictedError(None)
        main_c.handlers[GetParticipantRequest] = UserNotParticipantError(None)

        async def export(req):
            return types.SimpleNamespace(link="https://t.me/+StillOut")
        main_c.handlers[ExportChatInviteRequest] = export
        with self.assertRaises(sa.StepError):
            run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))
        self.assertEqual(len(new_c.called(ImportChatInviteRequest)), 1)

    def test_override_link_verify_fail_raises(self):
        # 传入现成链接加入后自查不在群里 -> 报错
        main_c, new_c = self._setup()
        # new_c 解析不到群 -> 自查失败
        with self.assertRaises(sa.StepError):
            run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby",
                                 invite_link_override="https://t.me/+GivenLink"))

    def test_export_failure_raises(self):
        main_c, new_c = self._setup()
        main_c.handlers[InviteToChannelRequest] = UserPrivacyRestrictedError(None)
        main_c.handlers[ExportChatInviteRequest] = RuntimeError("boom")
        with self.assertRaises(sa.StepError):
            run(sa.ensure_member(main_c, new_c, new_c.me, LOBBY_MARKED, "The Lobby"))


class TestEnsurePrivacy(unittest.TestCase):
    def _client_with_rules(self, rules, users=None):
        c = FakeClient()

        async def get_privacy(req):
            return PrivacyRules(rules=rules, chats=[], users=users or [])
        c.handlers[GetPrivacyRequest] = get_privacy
        return c

    def test_adds_exception_and_writes(self):
        c = self._client_with_rules([PrivacyValueAllowContacts()])
        changed = run(sa.ensure_privacy_allow_chat(c, LOBBY_MARKED, "新账号"))
        self.assertTrue(changed)
        sets = c.called(SetPrivacyRequest)
        self.assertEqual(len(sets), 1)
        self.assertIsInstance(sets[0].rules[0], InputPrivacyValueAllowContacts)
        self.assertEqual(sets[0].rules[1].chats, [LOBBY_BARE])

    def test_already_shared_skips_write(self):
        c = self._client_with_rules(
            [PrivacyValueAllowChatParticipants(chats=[LOBBY_BARE])])
        changed = run(sa.ensure_privacy_allow_chat(c, LOBBY_MARKED, "主账号"))
        self.assertFalse(changed)
        self.assertEqual(c.called(SetPrivacyRequest), [])

    def test_preserves_allow_users_exception(self):
        c = self._client_with_rules(
            [PrivacyValueAllowContacts(), PrivacyValueAllowUsers(users=[42])],
            users=[fake_user(42, access_hash=555)])
        run(sa.ensure_privacy_allow_chat(c, LOBBY_MARKED, "新账号"))
        sets = c.called(SetPrivacyRequest)
        self.assertEqual(len(sets[0].rules), 3)
        self.assertEqual(sets[0].rules[1].users[0].access_hash, 555)

    def test_missing_access_hash_aborts_without_write(self):
        c = self._client_with_rules([PrivacyValueAllowUsers(users=[42])], users=[])
        with self.assertRaises(sa.StepError):
            run(sa.ensure_privacy_allow_chat(c, LOBBY_MARKED, "新账号"))
        self.assertEqual(c.called(SetPrivacyRequest), [])

    def test_disallow_conflict_aborts_without_write(self):
        c = self._client_with_rules(
            [PrivacyValueDisallowChatParticipants(chats=[LOBBY_BARE])])
        with self.assertRaises(sa.StepError):
            run(sa.ensure_privacy_allow_chat(c, LOBBY_MARKED, "新账号"))
        self.assertEqual(c.called(SetPrivacyRequest), [])


if __name__ == "__main__":
    unittest.main()
