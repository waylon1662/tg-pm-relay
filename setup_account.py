#!/usr/bin/env python3
"""新账号一键部署(多账号支持):session 登录完成后自动完成接入准备。

用法(VPS 上,先停 tg-relay3 服务,见 DEPLOY-multi-account.md):
  python login_session.py relay2        # 1. 先登录新账号生成 session
  python setup_account.py --tag alt     # 2. 本脚本一键部署

本脚本依次做(每步失败立即停并报错,不静默跳过):
  1. 用新账号建它自己的论坛群(megagroup + topics);relay.json 里该账号
     已有 group_id(或传 --group-id)时跳过建群(幂等)。
  2. 把机器人加进该群并设为管理员(开话题/删话题 manage_topics、
     管理消息 delete_messages)。
  3. 把新账号加入 The Lobby 和媒体中转群:优先主账号 InviteToChannel
     直接拉入,拉完用 GetParticipantRequest 验证真在群里(隐私限制下
     拉入接口可能返回成功却没加进去);验证不在群里、受隐私限制或
     主账号解析不到新账号实体时改走邀请链接(主账号 ExportChatInvite
     生成,或用 --lobby-invite/--handoff-invite 传入现成链接),新账号
     ImportChatInvite 加入后同样验证一次,仍不在群里报错停下。
     已在群里视为成功。
  4. 给新账号的「最后上线」隐私加例外:把 The Lobby 加进「始终共享」
     (InputPrivacyValueAllowChatParticipants)。先读现有规则再合并,
     只加这一条,不改隐私级别、不覆盖已有例外;已有则跳过。
  5. 同样给主账号补一条(已有则跳过)。
  6. 打印可直接粘进 relay.json 的 accounts 配置片段。

在用检测靠多账号互查在线状态,第 4/5 步的群例外是其前提
(见 multi-account-presence-design.md)。
"""

import argparse
import asyncio
import json
import os
import sys

from telethon import TelegramClient
from telethon.errors import UserAlreadyParticipantError, UserPrivacyRestrictedError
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
    ChatAdminRights,
    InputPrivacyKeyStatusTimestamp,
    InputPrivacyValueAllowAll,
    InputPrivacyValueAllowBots,
    InputPrivacyValueAllowChatParticipants,
    InputPrivacyValueAllowCloseFriends,
    InputPrivacyValueAllowContacts,
    InputPrivacyValueAllowPremium,
    InputPrivacyValueAllowUsers,
    InputPrivacyValueDisallowAll,
    InputPrivacyValueDisallowBots,
    InputPrivacyValueDisallowChatParticipants,
    InputPrivacyValueDisallowContacts,
    InputPrivacyValueDisallowUsers,
    InputUser,
    PrivacyValueAllowAll,
    PrivacyValueAllowBots,
    PrivacyValueAllowChatParticipants,
    PrivacyValueAllowCloseFriends,
    PrivacyValueAllowContacts,
    PrivacyValueAllowPremium,
    PrivacyValueAllowUsers,
    PrivacyValueDisallowAll,
    PrivacyValueDisallowBots,
    PrivacyValueDisallowChatParticipants,
    PrivacyValueDisallowContacts,
    PrivacyValueDisallowUsers,
)

BASE = os.path.dirname(os.path.abspath(__file__))

# 媒体中转群(relay.json 里有 handoff_group_id 时以配置为准)
DEFAULT_HANDOFF_GROUP_ID = None  # 媒体中转群 ID:在 relay.json 的 handoff_group_id 里配置

BOT_ADMIN_RIGHTS = ChatAdminRights(manage_topics=True, delete_messages=True)


class StepError(Exception):
    """某一步失败:带步骤名,主流程捕获后打印并退出,不继续后面的步骤。"""

    def __init__(self, step, msg):
        super().__init__(f"[{step}] {msg}")
        self.step = step


# ---------- 纯逻辑(无网络,可离线测试) ----------

def bare_chat_id(marked_id):
    """标记 ID(-100xxxxxxxxxx)-> 裸 ID;已是裸 ID/正数则原样返回。"""
    marked_id = int(marked_id)
    if marked_id <= -1000000000000:
        return -marked_id - 1000000000000
    if marked_id < 0:
        return -marked_id
    return marked_id


def marked_chat_id(bare_id):
    """裸 ID -> 超级群标记 ID(-100xxxxxxxxxx)。"""
    return -(1000000000000 + int(bare_id))


def parse_invite_hash(link):
    """从邀请链接提取 hash:t.me/+xxx、t.me/joinchat/xxx 都可。"""
    s = str(link).strip().rstrip("/")
    if not s:
        raise ValueError("邀请链接为空")
    tail = s.rsplit("/", 1)[-1]
    if tail.startswith("+"):
        tail = tail[1:]
    if not tail:
        raise ValueError(f"无法从邀请链接提取 hash: {link!r}")
    return tail


def find_account_entry(cfg, tag):
    """在 relay.json 的 accounts 列表里按 tag 找条目;没有返回 None。"""
    for a in (cfg or {}).get("accounts") or []:
        if isinstance(a, dict) and a.get("tag") == tag:
            return a
    return None


def main_account_entry(cfg):
    """主账号条目 = accounts 第一条;没有 accounts 时返回空 dict(用默认值)。"""
    raw = (cfg or {}).get("accounts") or []
    for a in raw:
        if isinstance(a, dict):
            return a
    return {}


def existing_group_id(cfg, tag, cli_group_id=None):
    """幂等判断:该账号是否已有自己的群 ID。

    --group-id 参数优先;其次 relay.json 里该账号条目自带的 group_id 键
    (注意:account_configs() 会把没配的 group_id 兜底成主群,这里只认
    条目里显式写的,避免把主群误认成该账号自己的群)。
    """
    if cli_group_id:
        return int(cli_group_id)
    entry = find_account_entry(cfg, tag)
    if entry and entry.get("group_id"):
        return int(entry["group_id"])
    return None


def build_account_snippet(cfg, tag, session, group_id, label=""):
    """生成可直接粘进 relay.json 的 accounts 条目。

    mirror/presence 等字段优先沿用 relay.json 里已有条目的值,没有则用
    多账号默认值(非主账号 mirror 开、窗口 10 分钟、轮询 60 秒、不补镜像)。
    """
    entry = find_account_entry(cfg, tag) or {}
    snippet = {
        "tag": tag,
        "session": session,
        "enabled": True,
        "group_id": int(group_id),
        "mirror": entry.get("mirror", True) is True,
        "presence_window_min": int(entry.get("presence_window_min") or 10),
        "presence_poll_sec": int(entry.get("presence_poll_sec") or 60),
        "mirror_backfill": entry.get("mirror_backfill") is True,
    }
    lbl = label or entry.get("label") or ""
    if lbl:
        snippet["label"] = str(lbl)
    return snippet


# 隐私规则:读回的是 PrivacyValue*,写回要 InputPrivacyValue*。
_SIMPLE_RULE_MAP = {
    PrivacyValueAllowAll: InputPrivacyValueAllowAll,
    PrivacyValueDisallowAll: InputPrivacyValueDisallowAll,
    PrivacyValueAllowContacts: InputPrivacyValueAllowContacts,
    PrivacyValueDisallowContacts: InputPrivacyValueDisallowContacts,
    PrivacyValueAllowCloseFriends: InputPrivacyValueAllowCloseFriends,
    PrivacyValueAllowPremium: InputPrivacyValueAllowPremium,
    PrivacyValueAllowBots: InputPrivacyValueAllowBots,
    PrivacyValueDisallowBots: InputPrivacyValueDisallowBots,
}


def to_input_rules(rules, users_by_id):
    """把 GetPrivacy 读回的规则转成 SetPrivacy 需要的 Input 规则。

    users_by_id: {user_id: User 对象}(来自 PrivacyRules.users,带
    access_hash),AllowUsers/DisallowUsers 的转换需要它。任何一条规则
    转换不了都抛 StepError——宁可停下,也不能丢规则改掉用户原有隐私。
    """
    out = []
    for r in rules or []:
        cls = type(r)
        if cls in _SIMPLE_RULE_MAP:
            out.append(_SIMPLE_RULE_MAP[cls]())
        elif cls is PrivacyValueAllowChatParticipants:
            out.append(InputPrivacyValueAllowChatParticipants(chats=list(r.chats)))
        elif cls is PrivacyValueDisallowChatParticipants:
            out.append(InputPrivacyValueDisallowChatParticipants(chats=list(r.chats)))
        elif cls in (PrivacyValueAllowUsers, PrivacyValueDisallowUsers):
            input_users = []
            for uid in r.users:
                u = (users_by_id or {}).get(int(uid))
                ah = getattr(u, "access_hash", None) if u is not None else None
                if ah is None:
                    raise StepError(
                        "隐私规则转换",
                        f"用户 {uid} 的 access_hash 拿不到,无法无损转换已有例外,"
                        "已停下(不会丢规则)。请手动处理该账号的隐私例外后重试。",
                    )
                input_users.append(InputUser(int(uid), int(ah)))
            target = (InputPrivacyValueAllowUsers if cls is PrivacyValueAllowUsers
                      else InputPrivacyValueDisallowUsers)
            out.append(target(users=input_users))
        else:
            raise StepError(
                "隐私规则转换",
                f"不认识的隐私规则类型 {cls.__name__},已停下(不会丢规则)。",
            )
    return out


def merge_allow_chat(input_rules, bare_id):
    """把 bare_id 并进「始终共享」群例外。返回 (新规则列表, 是否有变化)。

    - 已在某个 AllowChatParticipants 里 -> 原样返回,changed=False(幂等)。
    - 在 DisallowChatParticipants 里 -> 抛 StepError(与用户已有设置冲突,
      不擅自改,要人工先删掉那条「从不共享」例外)。
    - 已有 AllowChatParticipants -> 把 id 追加进去。
    - 没有 -> 末尾追加一条新的。基础级别规则(AllowAll 等)原样保留。
    """
    bare_id = int(bare_id)
    rules = list(input_rules or [])
    for r in rules:
        if isinstance(r, InputPrivacyValueDisallowChatParticipants) and bare_id in r.chats:
            raise StepError(
                "隐私例外合并",
                f"群 {bare_id} 已在「从不共享」例外里,与要加的「始终共享」冲突,"
                "已停下。请先在该账号隐私设置里删掉那条例外再重试。",
            )
    for r in rules:
        if isinstance(r, InputPrivacyValueAllowChatParticipants):
            if bare_id in r.chats:
                return rules, False
            r.chats = list(r.chats) + [bare_id]
            return rules, True
    rules.append(InputPrivacyValueAllowChatParticipants(chats=[bare_id]))
    return rules, True


# ---------- Telegram 操作(客户端可替换,假客户端可测) ----------

async def ensure_own_group(client, title, existing_id):
    """保证新账号有自己的论坛群,返回标记 ID。

    existing_id 非空时跳过建群,只验证该账号能解析到这个群(解析不到
    说明配置的群不对或账号不在群里,报错停下,不擅自再建一个)。
    """
    if existing_id:
        try:
            await client.get_entity(int(existing_id))
        except Exception as e:
            raise StepError(
                "自有群",
                f"配置里已有 group_id={existing_id} 但新账号解析不到它({e}),"
                "已停下。请核对群 ID、确认该账号在群里,或删掉配置里的 group_id 重新建群。",
            ) from e
        print(f"自有群:已有 group_id={existing_id},跳过建群")
        return int(existing_id)
    try:
        result = await client(CreateChannelRequest(
            title=title, about="", megagroup=True, forum=True))
    except Exception as e:
        raise StepError("自有群", f"建论坛群失败: {e}") from e
    chats = getattr(result, "chats", None) or []
    if not chats:
        raise StepError("自有群", "建群请求返回里没有群实体,已停下,请查 Telegram 侧是否已建群。")
    gid = marked_chat_id(chats[0].id)
    print(f"自有群:已建论坛群「{title}」group_id={gid}")
    return gid


async def ensure_bot_admin(client, group_entity, bot_entity):
    """把机器人加进群并设为管理员(开话题/删话题、管理消息)。幂等。"""
    try:
        await client(InviteToChannelRequest(group_entity, [bot_entity]))
        print("机器人:已加入自有群")
    except UserAlreadyParticipantError:
        print("机器人:已在自有群里,跳过加入")
    except Exception as e:
        raise StepError("机器人入群", f"把机器人加进自有群失败: {e}") from e
    try:
        await client(EditAdminRequest(group_entity, bot_entity, BOT_ADMIN_RIGHTS))
        print("机器人:已设为管理员(manage_topics + delete_messages)")
    except Exception as e:
        raise StepError("机器人管理员", f"给机器人设管理员失败: {e}") from e


async def _join_via_link(new_client, link, group_label):
    """新账号用邀请链接入群;已在群里视为成功。"""
    try:
        h = parse_invite_hash(link)
    except ValueError as e:
        raise StepError("邀请链接入群", str(e)) from e
    try:
        await new_client(ImportChatInviteRequest(h))
        print(f"{group_label}:已用邀请链接加入")
    except UserAlreadyParticipantError:
        print(f"{group_label}:已在群里,跳过")
    except Exception as e:
        raise StepError("邀请链接入群", f"用邀请链接加入{group_label}失败: {e}") from e


async def _is_member(main_client, new_client, group_entity, new_entity, marked_id):
    """验证新账号是否真在群里(拉入接口可能静默失败,不能只看返回)。

    主账号能解析到新账号实体时,用主账号 GetParticipantRequest 查;
    否则用新账号自查:能解析到群、且查得到自己的成员身份才算在群里。
    查不到成员或查询出错一律按「没确认在群里」返回 False,由调用方
    走兜底或报错,不静默放行。
    """
    if group_entity is not None and new_entity is not None:
        try:
            await main_client(GetParticipantRequest(group_entity, new_entity))
            return True
        except Exception:
            return False
    try:
        g = await new_client.get_entity(int(marked_id))
        await new_client(GetParticipantRequest(g, "me"))
        return True
    except Exception:
        return False


async def ensure_member(main_client, new_client, new_me, marked_id,
                        group_label, invite_link_override=""):
    """保证新账号在某个群(The Lobby / 媒体中转群)里。

    优先:主账号 InviteToChannel 直接拉入(主账号需先能解析到新账号
    实体:先按用户名、再按 ID 试)。注意:对方隐私限制下,拉入接口
    可能返回成功却没真加进去,所以拉完必须验证成员身份
    (GetParticipantRequest);验证不在群里、拉入受隐私限制
    (UserPrivacyRestrictedError)或解析不到实体时,改走邀请链接:
    有 --*-invite 参数就用参数的,否则主账号 ExportChatInvite 现生成,
    新账号 ImportChatInvite 加入,加入后同样验证一次;仍不在群里
    明确报错停下,不静默。已在群里视为成功(幂等)。
    """
    if invite_link_override:
        await _join_via_link(new_client, invite_link_override, group_label)
        if not await _is_member(main_client, new_client, None, None, marked_id):
            raise StepError(
                "入群验证",
                f"用邀请链接加入{group_label}后验证仍不在群里,已停下。"
                "请检查链接是否有效、该账号是否被群封禁,或手动拉入后重试。")
        return
    # 主账号侧解析群与新账号实体
    try:
        group_entity = await main_client.get_entity(int(marked_id))
    except Exception as e:
        raise StepError(
            "入群", f"主账号解析不到{group_label}({marked_id}): {e},已停下。") from e
    new_entity = None
    resolve_errors = []
    for key in (getattr(new_me, "username", None), getattr(new_me, "id", None)):
        if not key:
            continue
        try:
            new_entity = await main_client.get_entity(key)
            break
        except Exception as e:  # 解析不到就走链接,不在这里停
            resolve_errors.append(str(e))
    if new_entity is not None:
        invited = False
        try:
            await main_client(InviteToChannelRequest(group_entity, [new_entity]))
            invited = True
        except UserAlreadyParticipantError:
            invited = True  # 已在群里,下面验证确认
        except UserPrivacyRestrictedError:
            print(f"{group_label}:直接拉入受隐私限制,改走邀请链接")
        except Exception as e:
            raise StepError(
                "入群", f"主账号拉新账号进{group_label}失败: {e},已停下。") from e
        if invited:
            if await _is_member(main_client, new_client, group_entity,
                                new_entity, marked_id):
                print(f"{group_label}:新账号已在群里(已验证)")
                return
            print(f"{group_label}:拉入接口返回成功但验证不在群里,改走邀请链接")
    else:
        print(f"{group_label}:主账号解析不到新账号实体({'; '.join(resolve_errors)}),改走邀请链接")
    # 邀请链接路径:主账号生成,新账号加入
    try:
        exported = await main_client(ExportChatInviteRequest(group_entity))
        link = exported.link
    except Exception as e:
        raise StepError(
            "入群", f"主账号生成{group_label}邀请链接失败: {e},已停下。"
            "可手动建链接后用 --lobby-invite/--handoff-invite 传入重试。") from e
    await _join_via_link(new_client, link, group_label)
    if not await _is_member(main_client, new_client, group_entity,
                            new_entity, marked_id):
        raise StepError(
            "入群验证",
            f"用邀请链接加入{group_label}后验证仍不在群里,已停下。"
            "请检查链接是否有效、该账号是否被群封禁,或手动拉入后重试。")


async def ensure_privacy_allow_chat(client, marked_id, who_label):
    """给某账号的「最后上线」隐私加「始终共享:主群成员」例外。

    先读现有规则 -> 转 Input 规则 -> 合并 -> 有变化才 SetPrivacy。
    只加这一条例外,不改级别、不覆盖已有例外。返回是否有变化。
    """
    key = InputPrivacyKeyStatusTimestamp()
    try:
        current = await client(GetPrivacyRequest(key))
    except Exception as e:
        raise StepError("隐私例外", f"读取{who_label}现有隐私规则失败: {e}") from e
    users_by_id = {int(u.id): u for u in (getattr(current, "users", None) or [])}
    input_rules = to_input_rules(getattr(current, "rules", None) or [], users_by_id)
    merged, changed = merge_allow_chat(input_rules, bare_chat_id(marked_id))
    if not changed:
        print(f"隐私例外:{who_label}已共享给主群成员,跳过")
        return False
    try:
        await client(SetPrivacyRequest(key, merged))
    except Exception as e:
        raise StepError("隐私例外", f"给{who_label}写入隐私例外失败: {e}") from e
    print(f"隐私例外:已把主群加进{who_label}的「始终共享」例外")
    return True


# ---------- 主流程 ----------

def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def make_client(session_name, api):
    return TelegramClient(os.path.join(BASE, session_name),
                          int(api["api_id"]), str(api["api_hash"]))


async def run(args):
    cfg_path = args.config or os.path.join(BASE, "relay.json")
    cfg = load_config(cfg_path)
    with open(cfg.get("mibot_config", os.path.join(BASE, "tg-api.json")),
              encoding="utf-8") as f:
        api = json.load(f)

    entry = find_account_entry(cfg, args.tag) or {}
    session = args.session or entry.get("session") or "relay2"
    main_entry = main_account_entry(cfg)
    main_session = args.main_session or main_entry.get("session") or "relay"
    lobby_id = int(cfg["group_id"])  # 顶层 group_id = The Lobby
    _handoff_raw = (args.handoff_group_id or cfg.get("handoff_group_id")
                    or DEFAULT_HANDOFF_GROUP_ID)
    if not _handoff_raw:
        raise StepError(
            "配置检查",
            "缺少 handoff_group_id:请在 relay.json 里配置媒体中转群 ID,"
            "或用 --handoff-group-id 传入")
    handoff_id = int(_handoff_raw)
    bot_username = cfg.get("bot_username") or "your_bot_username"

    new_client = make_client(session, api)
    main_client = make_client(main_session, api)
    try:
        await new_client.connect()
        if not await new_client.is_user_authorized():
            raise StepError(
                "登录检查",
                f"session「{session}」未登录。请先跑 login_session.py {session} 登录。")
        new_me = await new_client.get_me()
        print(f"新账号:{new_me.first_name} (id={new_me.id})")

        await main_client.connect()
        if not await main_client.is_user_authorized():
            raise StepError("登录检查", f"主账号 session「{main_session}」未登录,已停下。")
        main_me = await main_client.get_me()
        print(f"主账号:{main_me.first_name} (id={main_me.id})")

        # 1. 自有论坛群
        title = args.title or f"{(new_me.first_name or args.tag)}私聊"
        own_group_id = await ensure_own_group(
            new_client, title, existing_group_id(cfg, args.tag, args.group_id))
        own_group_entity = await new_client.get_entity(own_group_id)

        # 2. 机器人入群 + 管理员
        try:
            bot_entity = await new_client.get_entity(bot_username)
        except Exception as e:
            raise StepError("机器人入群", f"新账号解析不到机器人 @{bot_username}: {e}") from e
        await ensure_bot_admin(new_client, own_group_entity, bot_entity)

        # 3. 新账号加入 The Lobby 与媒体中转群
        await ensure_member(main_client, new_client, new_me, lobby_id,
                            "The Lobby", args.lobby_invite)
        await ensure_member(main_client, new_client, new_me, handoff_id,
                            "媒体中转群", args.handoff_invite)

        # 4/5. 隐私例外(新账号 + 主账号)
        await ensure_privacy_allow_chat(new_client, lobby_id, "新账号")
        await ensure_privacy_allow_chat(main_client, lobby_id, "主账号")

        # 6. 输出配置片段
        snippet = build_account_snippet(cfg, args.tag, session, own_group_id,
                                        label=args.label or "")
        print("\n===== 部署完成 =====")
        print(f"新账号 me_id={new_me.id},自有群 group_id={own_group_id}")
        print("把下面这条并入 relay.json 的 accounts 列表(同 tag 已有条目就替换):")
        print(json.dumps(snippet, ensure_ascii=False, indent=2))
        print("然后按 DEPLOY-multi-account.md 重启服务并实测。")
    finally:
        await new_client.disconnect()
        await main_client.disconnect()


def main():
    p = argparse.ArgumentParser(description="新账号一键部署(多账号支持)")
    p.add_argument("--tag", default="alt", help="relay.json accounts 里的 tag(默认 alt)")
    p.add_argument("--session", default="", help="新账号 session 名(默认取 relay.json 条目或 relay2)")
    p.add_argument("--main-session", default="", help="主账号 session 名(默认取 accounts 第一条或 relay)")
    p.add_argument("--title", default="", help="自有论坛群群名(默认:账号昵称+「私聊」)")
    p.add_argument("--group-id", type=int, default=0, help="已有自有群 ID,传了就跳过建群")
    p.add_argument("--label", default="", help="账号昵称(写进配置片段;不填则登录后自动用 TG 显示名)")
    p.add_argument("--lobby-invite", default="", help="The Lobby 现成邀请链接(传了就直接用链接入群)")
    p.add_argument("--handoff-invite", default="", help="媒体中转群现成邀请链接")
    p.add_argument("--handoff-group-id", type=int, default=0, help="媒体中转群 ID(默认取 relay.json 或内置值)")
    p.add_argument("--config", default="", help="relay.json 路径(默认脚本同目录)")
    args = p.parse_args()
    try:
        asyncio.run(run(args))
    except StepError as e:
        print(f"\n部署失败:{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
