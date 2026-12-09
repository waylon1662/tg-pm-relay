"""relay3 逻辑层(可热重载,2026-11-29 拆分):转发/过滤/命令。

核心 relay3.py 负责连接与状态,通过 register(C) 注入上下文 C。
改本文件(或 spam_filter.py)后核心会自动重载,连接不断、不用重启。
手动重载:在任意话题发 /reload。
"""

import asyncio
import datetime
import functools
import json
import random
import urllib.parse
import urllib.request
import re
import time

from telethon import Button, events
from telethon.errors import MessageNotModifiedError, ReactionsTooManyError
from telethon.tl.functions.account import (
    GetAuthorizationsRequest, GetNotifySettingsRequest, UpdateNotifySettingsRequest)
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.functions.contacts import BlockRequest, GetBlockedRequest, SearchRequest, UnblockRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import (
    CreateForumTopicRequest,
    EditForumTopicRequest,
    ForwardMessagesRequest,
    GetForumTopicsRequest,
    ReadDiscussionRequest,
    ReportSpamRequest,
    SendReactionRequest,
)
from telethon.tl.types import (
    InputFolderPeer,
    InputNotifyForumTopic,
    InputNotifyPeer,
    InputPeerNotifySettings,
    MessageActionTopicCreate,
    MessageEntityCode,
    MessageMediaWebPage,
    PeerChannel,
    PeerUser,
    ReactionCustomEmoji,
    BotCommand,
    BotCommandScopeDefault,
    ReactionEmoji,
    UpdateMessageReactions,
    User,
)

from spam_filter import ad_score

C = None  # 核心注入的上下文(register 时赋值)


def register(ctx):
    global C
    C = ctx
    # 多账号(2026-12-05):每个 userbot 账号有自己的状态字典与事件处理,
    # 机器人侧共用一个。旧字段(C.topics 等)是主账号别名,兼容 check_missed。
    if not hasattr(C, "accounts"):
        C.accounts = {"main": C.main_acct} if hasattr(C, "main_acct") else {}
    if not getattr(C, "ME_IDS", None):
        C.ME_IDS = {a.me_id for a in C.accounts.values() if getattr(a, "me_id", None)}
    # 编辑/删除/已读/表情同步映射(2026-12-02 移植自 xxzhil/Pm-Relay):
    # 热重载后模块是新的,内存索引从 state 重建(按账号,含镜像侧)。
    for _acct in C.accounts.values():
        _acct.sync_index.clear()
        for _v in list(_acct.sync_map.values()):
            try:
                _acct.sync_index.setdefault(int(_v[2]), set()).add(int(_v[1]))
            except Exception:
                pass
        _midx = getattr(_acct, "mirror_sync_index", None)
        if _midx is not None:
            _midx.clear()
            for _v in list(getattr(_acct, "mirror_sync_map", {}).values()):
                try:
                    _midx.setdefault(int(_v[2]), set()).add(int(_v[1]))
                except Exception:
                    pass
    # 主账号别名(check_missed 等旧调用方仍按单账号字段读)
    C.sync_map = C.main_acct.sync_map
    C.sync_rev = C.main_acct.sync_rev
    C.quarantined = C.main_acct.quarantined
    if not hasattr(C, "start_ts"):
        C.start_ts = time.time()
    reaction_mine.clear()
    reaction_slots.clear()
    C.siy_enabled = _cfg("siy_enabled", True) is not False
    C.dm_enabled = _cfg("dm_enabled", True) is not False
    # 转发后是否立刻把私聊标已读(对方立刻看到双勾)。默认关:不暴露已读状态。
    C.mark_read_on_forward = _cfg("mark_read_on_forward", False) is True
    # 防撤回(2026-12-05):对方删自己私聊消息时保留话题副本并标记。默认关(原行为:同步删副本)。
    C.anti_recall = _cfg("anti_recall", False) is True
    # 在用暂停(2026-12-05 用户 改定案):默认关——子账号不论是否在线都镜像到主群;
    # 设 true 才开启按在线状态暂停镜像(检测到本人在用非主账号时暂停),
    # 关时在用检测轮询也不启动(省请求)。
    C.presence_pause = _cfg("presence_pause", False) is True
    # 镜像话题自动标已读(2026-12-05 用户 定案):主群里带前缀的镜像话题
    # 收到镜像消息后自动标已读,不让大号群出现未读数字角标。默认关。
    # 只标主群镜像话题,不动私聊已读回执(mark_read_on_forward 不受影响)。
    C.mirror_auto_read = _cfg("mirror_auto_read", False) is True
    # 陌生人人机验证(2026-12-09 合并自 xxzhil/Pm-Relay 的思路,自有实现):
    # stranger_mode="verify" 时新陌生人首条私聊先验证(最外层,先于广告
    # 打分/隔离),通过后才进后续流程;默认 "report" 保持原有隔离复查行为。
    # verify_keyword 可选固定词覆盖:设了用固定词,没设(默认)每次待验证
    # 生成一个 4 位随机关键词写进提示,对方原样回复或发任意贴纸均可通过;
    # verify_timeout 秒内不验证暂存消息丢弃、随机词作废。
    _mode = str(_cfg("stranger_mode", "report") or "report").strip().lower()
    C.stranger_mode = _mode if _mode in ("verify", "report") else "report"
    C.verify_keyword = str(_cfg("verify_keyword", "") or "").strip()
    try:
        C.verify_timeout = max(10, int(_cfg("verify_timeout", 600) or 600))
    except Exception:
        C.verify_timeout = 600
    # 已验证/主动私聊名单按账号隔离存 state;旧核心(热重载部署)没建字段时
    # 在这里从 state 子字典挂上,待验证暂存只放内存(挂 acct,热重载不丢)。
    for _a in C.accounts.values():
        _sub = None
        try:
            _sub = C.state.setdefault("accounts", {}).setdefault(_a.tag, {})
        except Exception:
            pass
        for _k in ("verified", "initiated", "reverify"):
            if not hasattr(_a, _k):
                setattr(_a, _k, _sub.setdefault(_k, {}) if isinstance(_sub, dict) else {})
        if not hasattr(_a, "pending_verify"):
            _a.pending_verify = {}
    # 镜像侧回复跨群同步(2026-12-05 用户 定案):在大号群镜像话题回复后,
    # 用小号 userbot 身份直接发到小号自己群对应话题(纯内容、无「📤 我:」前缀,
    # 看起来就是 用户 自己在小号群回的);在小号自己群回复则仍由机器人同步
    # 一份「📤 我:」副本到大号群。见 _cross_post_outbound。
    handlers = []
    # 每个账号在自己的客户端上注册私聊侧事件(用 partial 把账号绑进 handler)。
    # 编辑/删除同步:群编辑/群删除只注册在 bot 侧,私聊编辑/删除只注册在
    # userbot 侧——两边都会收到同一条更新,注册两边会重复执行。
    # 多账号时各 userbot 都在群里:群侧更新每个账号都会收到,靠各自的
    # sync_map 查找过滤(话题消息号全群唯一,非属主账号查不到映射自然跳过)。
    for acct in C.accounts.values():
        pairs = [
            (on_user_incoming, events.NewMessage(incoming=True)),
            (on_user_outgoing, events.NewMessage(outgoing=True)),
            (on_user_edited, events.MessageEdited(incoming=True)),
            (on_user_deleted, events.MessageDeleted),
            # 已读同步:对方已读私聊 -> 话题消息标已读(双勾),只注册在 userbot 侧。
            (on_user_read, events.MessageRead),
            # 贴表情同步:只注册在 userbot 侧(userbot 同时在群和私聊里,bot 不在私聊里)。
            # Raw 监听 UpdateMessageReactions 作兜底(实测从未到达);
            # 真正生效的是编辑事件路径——私聊反应变化走 UpdateEditMessage,
            # 且对方给本账号发出的消息贴表情时事件是 out 方向,不能设 incoming 过滤。
            (on_user_reaction, events.Raw(types=UpdateMessageReactions)),
            (on_user_edited_reaction, events.MessageEdited),
        ]
        for fn, ev in pairs:
            cb = functools.partial(fn, acct=acct)
            acct.client.add_event_handler(cb, ev)
            handlers.append((acct.client, cb))
    ctx.bot_client.add_event_handler(on_bot_incoming, events.NewMessage(incoming=True))
    ctx.bot_client.add_event_handler(on_bot_callback, events.CallbackQuery)
    ctx.bot_client.add_event_handler(on_bot_edited, events.MessageEdited(incoming=True))
    ctx.bot_client.add_event_handler(on_bot_deleted, events.MessageDeleted)
    handlers += [
        (ctx.bot_client, on_bot_incoming),
        (ctx.bot_client, on_bot_callback),
        (ctx.bot_client, on_bot_edited),
        (ctx.bot_client, on_bot_deleted),
    ]
    old_task = getattr(ctx, "_update_task", None)
    if old_task is not None:
        old_task.cancel()
    ctx._update_task = asyncio.create_task(_update_loop())
    # 在用检测(2026-12-05):每个开启镜像的非主账号一个轮询任务;
    # 热重载时先取消旧任务再重建(状态字段在 acct 上,不丢)。
    # presence_pause 关时不启动轮询(2026-12-05 用户 改定案:全部镜像);
    # 暂停期间排队的待补镜像顺手补发掉,不然关掉暂停后没人再触发恢复补发。
    for _t in getattr(ctx, "_presence_tasks", []) or []:
        _t.cancel()
    ctx._presence_tasks = [
        asyncio.create_task(_presence_loop(_a))
        for _a in C.accounts.values()
        if _a is not C.main_acct and _mirror_enabled(_a) and C.presence_pause
    ]
    if not C.presence_pause:
        for _a in C.accounts.values():
            if _a is not C.main_acct and getattr(_a, "mirror_pending", None):
                asyncio.create_task(_flush_mirror_pending(_a))
    # 人机验证过期清理:verify 模式才跑,热重载时先取消旧任务。
    _old_sweep = getattr(ctx, "_verify_sweep_task", None)
    if _old_sweep is not None:
        _old_sweep.cancel()
    ctx._verify_sweep_task = (
        asyncio.create_task(_verify_sweeper()) if C.stranger_mode == "verify" else None)
    asyncio.create_task(_set_bot_commands())
    # 镜像话题自动标已读:开关开时,启动/热重载后把现有镜像话题全部
    # 标已读一次,清掉已累积的未读角标(幂等,失败只记日志)。
    if C.mirror_auto_read:
        asyncio.create_task(_mirror_auto_read_cleanup())
    # 启动时一次性任务(话题对账):热重载时不再重复跑。
    if not getattr(ctx, "_startup_done", False):
        ctx._startup_done = True
        asyncio.create_task(_startup_tasks())
    return handlers


# ---------- 多账号辅助(2026-12-05) ----------

def _multi():
    return len(getattr(C, "accounts", {}) or {}) > 1


def _acct_or_main(acct):
    return acct if acct is not None else C.main_acct


def _acct_by_tag(tag):
    return (getattr(C, "accounts", {}) or {}).get(tag)


def _acct_by_me_id(me_id):
    for a in (getattr(C, "accounts", {}) or {}).values():
        if getattr(a, "me_id", None) == me_id:
            return a
    return None


def _main_group_id():
    return int(getattr(C.main_acct, "group_id", None) or C.GROUP_ID)


def _acct_by_group(group_id):
    """群 ID -> 该群所属账号(主群返回主账号)。找不到返回 None。
    账号集合启动后不变,结果缓存到 C 上(2026-12-05 性能)。"""
    cache = getattr(C, "_group_acct_cache", None)
    if cache is None:
        cache = {}
        for a in (getattr(C, "accounts", {}) or {}).values():
            cache.setdefault(int(getattr(a, "group_id", 0) or 0), a)
        try:
            C._group_acct_cache = cache
        except Exception:
            pass
    return cache.get(int(group_id))


def _known_group_ids():
    cached = getattr(C, "_group_ids_cache", None)
    if cached is not None:
        return cached
    ids = {int(getattr(a, "group_id", 0) or 0) for a in (getattr(C, "accounts", {}) or {}).values()}
    ids.discard(0)
    ids.add(_main_group_id())
    try:
        C._group_ids_cache = ids
    except Exception:
        pass
    return ids


def _mirror_enabled(acct):
    """该账号是否开启镜像:非主账号 + 配置开 + 自己的群与主群不同
    (同群时消息已经在主群里,再镜像一份会重复)。"""
    return (
        acct is not None
        and acct is not C.main_acct
        and bool(getattr(acct, "mirror_enabled", False))
        and int(getattr(acct, "group_id", 0) or 0) != _main_group_id()
    )


def _mirror_applies(acct):
    """此刻是否应该镜像:开启镜像且不在「在用暂停」状态。
    presence_pause 关时(2026-12-05 用户 改定案)不看在用状态,全部镜像。"""
    if not _mirror_enabled(acct):
        return False
    if not getattr(C, "presence_pause", False):
        return True
    return not getattr(acct, "presence_active", False)


def _side_maps(acct, mirror=False):
    """取一侧(自己群 / 镜像群)的映射字典组。mirror=True 取 The Lobby 副本侧。"""
    if mirror:
        return (
            acct.mirror_topics, acct.mirror_titles, acct.mirror_fwd_map,
            acct.mirror_sent_map, acct.mirror_sync_map, acct.mirror_sync_rev,
            acct.mirror_sync_index, acct.mirror_verified_topics,
        )
    return (
        acct.topics, acct.titles, acct.fwd_map, acct.sent_map,
        acct.sync_map, acct.sync_rev, acct.sync_index, acct.verified_topics,
    )


def _side_group(acct, mirror=False):
    return _main_group_id() if mirror else int(acct.group_id)


def _topic_owner(group_id, topic_id):
    """(群, 话题 ID) 反查 (账号, 用户 ID, 是否镜像侧)。
    话题号只在群内唯一,跨群会撞,必须带群查。"""
    group_id = int(group_id)
    topic_id = int(topic_id)
    if group_id == _main_group_id():
        for uid, tid in C.main_acct.topics.items():
            if int(tid) == topic_id:
                return C.main_acct, int(uid), False
        for acct in (getattr(C, "accounts", {}) or {}).values():
            if acct is C.main_acct:
                continue
            for uid, tid in getattr(acct, "mirror_topics", {}).items():
                if int(tid) == topic_id:
                    return acct, int(uid), True
        return None, None, False
    acct = _acct_by_group(group_id)
    if acct is None:
        return None, None, False
    for uid, tid in acct.topics.items():
        if int(tid) == topic_id:
            return acct, int(uid), False
    return None, None, False


def _sync_pair_by_topic(group_id, topic_msg_id):
    """(群, 话题消息 ID) 反查 (账号, 同步映射, 是否镜像侧)。消息号只在群内唯一。"""
    group_id = int(group_id)
    key = str(topic_msg_id)
    if group_id == _main_group_id():
        pair = C.main_acct.sync_map.get(key)
        if pair:
            return C.main_acct, pair, False
        for acct in (getattr(C, "accounts", {}) or {}).values():
            if acct is C.main_acct:
                continue
            pair = getattr(acct, "mirror_sync_map", {}).get(key)
            if pair:
                return acct, pair, True
        return None, None, False
    acct = _acct_by_group(group_id)
    if acct is None:
        return None, None, False
    pair = acct.sync_map.get(key)
    if pair:
        return acct, pair, False
    return None, None, False


def _copies_of(acct, user_id, dm_msg_id):
    """一条私聊消息在各群的副本:[(群ID, 副本消息ID, 是否镜像侧), ...]。
    自己群副本在前,The Lobby 镜像副本在后;没有的侧不出现。"""
    out = []
    own = acct.sync_rev.get(f"{user_id}:{dm_msg_id}")
    if own:
        out.append((int(acct.group_id), int(own), False))
    mir = getattr(acct, "mirror_sync_rev", {}).get(f"{user_id}:{dm_msg_id}")
    if mir:
        out.append((_main_group_id(), int(mir), True))
    return out


def _sibling_copy(acct, user_id, dm_msg_id, mirror):
    """已知一侧副本,找另一侧的副本消息 ID;没有返回 None。
    sync_rev 只记 "in" 方向,"out" 方向靠扫另一侧 sync_map 兜底。"""
    _t, _ti, _fm, _sm, sync_map, sync_rev, _si, _vt = _side_maps(acct, not mirror)
    v = sync_rev.get(f"{user_id}:{dm_msg_id}")
    if v:
        return int(v)
    for tmid, pair in sync_map.items():
        if int(pair[1]) == int(user_id) and int(pair[2]) == int(dm_msg_id):
            return int(tmid)
    return None


def _parse_callback(data):
    """解析按钮 callback 数据,返回 (kind, action, acct, uid) 或 None。
    新格式 q:block:main:123 / t:report:alt:123;旧格式 q:block:123
    (升级前已发出的信息卡按钮)按主账号处理,不能让旧按钮失效。"""
    parts = (data or "").split(":")
    if len(parts) == 4 and parts[0] in ("q", "t") and parts[3].isdigit():
        acct = _acct_by_tag(parts[2]) or C.main_acct
        return parts[0], parts[1], acct, int(parts[3])
    if len(parts) == 3 and parts[0] in ("q", "t") and parts[2].isdigit():
        return parts[0], parts[1], C.main_acct, int(parts[2])
    return None


def _acct_note(acct):
    """多账号时给提示文案加账号标注;单账号时为空串(保持旧文案不变)。"""
    return f"[{acct.label}] " if _multi() and acct.label else ""


def _acct_index(acct):
    """账号在 accounts 列表里的序号(0=主账号),找不到返回 0。"""
    for i, a in enumerate((getattr(C, "accounts", {}) or {}).values()):
        if a is acct:
            return i
    return 0


_DM_CMD_RE = re.compile(r"^/dm(\d*)$")


def _dm_account_for_cmd(first_cmd):
    """解析主动私聊指令对应的账号:/dm=主账号,/dm2=第二个,/dm3=第三个……
    返回账号对象;不是 /dm 类指令返回 None;序号超出已启用账号数返回 False
    (调用方提示未启用)。"""
    m = _DM_CMD_RE.match(first_cmd or "")
    if not m:
        return None
    idx = int(m.group(1)) - 1 if m.group(1) else 0
    accts = list((getattr(C, "accounts", {}) or {}).values())
    if 0 <= idx < len(accts):
        return accts[idx]
    return False


# ---------- 版本自查(2026-12-01):启动时查一次,之后每 6 小时查一次 GitHub 最新提交 ----------
UPDATE_REPO = "waylon1662/tg-pm-relay"


def _update_notify_enabled():
    """relay.json 里 update_notify=false 时只记日志、不往群里发提示。"""
    import json
    import os

    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("update_notify", True) is not False
    except Exception:
        return True


def _fetch_latest_commit():
    import json
    import urllib.request

    url = f"https://api.github.com/repos/{UPDATE_REPO}/commits?per_page=1"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "tg-pm-relay", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    c = data[0]
    return c["sha"], c["commit"]["message"].split("\n")[0], c["commit"]["committer"]["date"]


async def check_update():
    try:
        sha, msg, date = await asyncio.to_thread(_fetch_latest_commit)
    except Exception as e:
        C.log(f"版本自查失败: {e!r}")
        return
    last = C.state.get("update_check_sha")
    if last is None:
        C.state["update_check_sha"] = sha
        C.save_json(C.STATE_PATH, C.state)
        C.log(f"版本自查:已记录当前版本 {sha[:7]}")
        return
    if sha != last:
        C.state["update_check_sha"] = sha
        C.save_json(C.STATE_PATH, C.state)
        C.log(f"版本自查:发现新版本 {sha[:7]} {msg}")
        if not _update_notify_enabled():
            return
        try:
            await C.bot_client.send_message(
                C.GROUP_ID,
                f"🔔 转发脚本有新版本\n最新提交:{msg}({date[:10]})\n仓库:https://github.com/{UPDATE_REPO}",
            )
        except Exception as e:
            C.log(f"版本提示发送失败: {e!r}")
    else:
        C.log("版本自查:已是最新")


async def _update_loop():
    while True:
        await check_update()
        await asyncio.sleep(6 * 3600)


BOT_COMMANDS = [
    ("dm", "主动私聊陌生人:/dm @用户名 [消息]"),
    ("block", "拉黑当前话题的对方"),
    ("unblock", "解除拉黑:/unblock [ID]"),
    ("blocklist", "查看拉黑名单"),
    ("report", "举报并拉黑当前话题的对方"),
    ("unverify", "取消验证:对方下次私聊将被拦截重新验证,不删话题"),
    ("release", "放行被隔离的人:/release <ID>(隔离话题里用)"),
    ("reload", "热重载逻辑层"),
    ("topics", "列出所有话题和直达链接"),
]


async def _set_bot_commands():
    """给机器人设命令菜单:聊天框打 / 自动跳出命令列表供点选(带说明)。"""
    cmds = list(BOT_COMMANDS)
    # 多账号时每个非主账号一条 /dmN(N=序号+1),说明里带账号昵称
    for i, a in enumerate(list((getattr(C, "accounts", {}) or {}).values())[1:], start=2):
        who = a.label or f"第{i}个账号"
        cmds.insert(i - 1, (f"dm{i}", f"用{who}主动私聊:/dm{i} @用户名 [消息]"))
    try:
        await C.bot_client(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(),
            lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in cmds],
        ))
        C.log("机器人命令菜单已设置")
    except Exception as e:
        C.log(f"设置机器人命令菜单失败: {e!r}")


def _cfg(key, default=None):
    """读 relay.json 里的开关/配置(热重载时重读,改开关不用重启)。"""
    import json
    import os

    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f).get(key, default)
    except Exception:
        return default


async def _startup_tasks():
    """启动时跑一次:话题对账(补映射、清理失效话题)。"""
    if not _cfg("reconcile_enabled", False):
        C.log("话题对账未开启(relay.json reconcile_enabled),跳过")
        return
    try:
        await reconcile_topics()
    except Exception as e:
        C.log(f"启动对账异常(忽略,不影响中继): {e!r}")


async def _reconcile_one_group(gid, reader, attribute):
    """对一个群做对账。attribute(card_acct_tag_or_None) -> (acct, topics_dict) 或 None。
    返回 (found 映射 {(tag,uid):tid}, complete)。只补不删(清理在外层按群做)。"""
    found = {}
    offset_date = None
    offset_id = 0
    offset_topic = 0
    complete = False
    while True:
        res = await reader(GetForumTopicsRequest(
            peer=gid, offset_date=offset_date,
            offset_id=offset_id, offset_topic=offset_topic, limit=100))
        batch = getattr(res, "topics", []) or []
        if not batch:
            complete = True
            break
        for t in batch:
            if t.id == 1:
                continue  # General 话题不是用户话题,别拿它的消息当信息卡
            uid = None
            card_tag = None
            try:
                # 信息卡是话题的第一条消息,必须从最早的开始读
                # (get_messages(reply_to=) 给的是最新几条,读不到卡)。
                # 老话题的信息卡是本号发的、新的是机器人发的,不按发送者过滤,
                # 按卡片形状认:同时含"用户名"和 ID。
                async for m in reader.iter_messages(
                        gid, limit=6, reply_to=t.id, reverse=True):
                    txt = getattr(m, "text", "") or ""
                    if "用户名" not in txt:
                        continue
                    mm = re.search(r"ID:\s*(\d+)", txt)
                    if mm:
                        uid = mm.group(1)
                        am = re.search(r"^账号:\s*(.+)$", txt, re.MULTILINE)
                        if am:
                            for a in C.accounts.values():
                                if am.group(1).strip() == a.label:
                                    card_tag = a.tag
                                    break
                        break
            except Exception:
                pass
            if uid:
                dest = attribute(card_tag)
                if dest is None:
                    continue
                acct, tmap = dest
                key = (acct.tag, uid, tmap is getattr(acct, "mirror_topics", None))
                if key not in found or t.id > found[key][2]:
                    found[key] = (acct, tmap, t.id)
        if len(batch) < 100:
            complete = True
            break
        last = batch[-1]
        offset_date = getattr(last, "date", None)
        offset_id = getattr(last, "id", 0)
        offset_topic = getattr(last, "id", 0)
    return found, complete


async def reconcile_topics():
    """启动对账:按每个话题第一条信息卡里的 'ID:<user_id>' 重建映射。
    标题只要名字(不带 ID 后缀),所以从信息卡反推。补齐缺失映射;
    只清理经确认已失效的话题映射(逐个验活)。只有完整取完话题列表
    才做清理,取不到或取一半时只补齐、不清理。
    多账号(2026-12-05):逐群对账——每个账号在自己的群里对自己的话题;
    The Lobby 里主账号的话题 + 各账号的镜像话题(信息卡"账号:<label>"
    行归户,没带归主账号)。已拉黑的人不重建映射。"""
    try:
        total_found = 0
        added = 0
        removed = 0
        cleanup = _cfg("reconcile_cleanup", False)

        async def apply_found(found, gid, complete, cleanup_maps):
            nonlocal added, removed
            for (tag, uid, _is_mirror), (acct, tmap, tid) in found.items():
                if uid in acct.blocked:
                    continue  # 已拉黑的人不重建映射(2026-12-02)
                if tmap.get(uid) != tid:
                    tmap[uid] = tid
                    added += 1
            # 清理失效映射默认关闭:群话题列表不含空话题,"不在列表"不等于话题没了,
            # 误删会丢映射。relay.json 里 "reconcile_cleanup": true 才清理,
            # 且逐个验活(话题创建消息还在才算活)。
            if complete and found and cleanup:
                for acct, tmap in cleanup_maps:
                    for uid in list(tmap):
                        key = (acct.tag, uid, tmap is getattr(acct, "mirror_topics", None))
                        if key not in found and not await _topic_alive(tmap[uid], gid):
                            del tmap[uid]
                            removed += 1

        # 每个账号自己的群(主账号的群就是 The Lobby,下面单独处理)
        for acct in C.accounts.values():
            if acct is C.main_acct:
                continue
            gid = int(acct.group_id)
            if gid == _main_group_id():
                continue  # 与主群共用时由 The Lobby 对账覆盖

            def _attr(card_tag, _acct=acct):
                if card_tag is not None and card_tag != _acct.tag:
                    return None  # 自己群里出现别的账号的卡,不归户
                return _acct, _acct.topics

            found, complete = await _reconcile_one_group(gid, acct.client, _attr)
            total_found += len(found)
            await apply_found(found, gid, complete, [(acct, acct.topics)])
        # The Lobby:主账号话题 + 各账号镜像话题
        def _attr_main(card_tag):
            if card_tag is None or card_tag == C.main_acct.tag:
                return C.main_acct, C.main_acct.topics
            a = _acct_by_tag(card_tag)
            if a is None:
                return None
            return a, a.mirror_topics

        found, complete = await _reconcile_one_group(
            _main_group_id(), C.main_acct.client, _attr_main)
        total_found += len(found)
        cleanup_maps = [(C.main_acct, C.main_acct.topics)] + [
            (a, a.mirror_topics) for a in C.accounts.values() if a is not C.main_acct
        ]
        await apply_found(found, _main_group_id(), complete, cleanup_maps)
        if added or removed:
            C.save_json(C.STATE_PATH, C.state)
        C.log(f"话题对账完成: 各群共 {total_found} 个用户话题,补齐 {added} 个"
              f",清理失效 {removed} 个")
    except Exception as e:
        C.log(f"话题对账失败(用现有映射继续): {e!r}")


def display_name(user):
    name = ((user.first_name or "") + " " + (user.last_name or "")).strip()
    return name or (user.username or str(user.id))


def _plain(t):
    if t is None:
        return ""
    if isinstance(t, str):
        return t
    if isinstance(t, dict):
        return _plain(t.get("text"))
    return _plain(getattr(t, "text", None))


def message_text(msg):
    text = getattr(msg, "text", None) or ""
    try:
        todo = getattr(getattr(msg, "media", None), "todo", None)
        if todo is not None:
            parts = [_plain(getattr(todo, "title", None))]
            items = getattr(todo, "items", None) or getattr(todo, "list", None)
            if items is None and hasattr(todo, "to_dict"):
                try:
                    d = todo.to_dict()
                    items = d.get("items") or d.get("list") or []
                except Exception:
                    items = []
            for it in items or []:
                parts.append(_plain(it.get("title") or it.get("text") if isinstance(it, dict) else getattr(it, "title", None) or getattr(it, "text", None)))
            todo_text = " ".join(p for p in parts if p)
            if todo_text:
                return (text + " " + todo_text).strip() if text else todo_text
    except Exception:
        pass
    return text


def _emoji_ad(msg):
    """纯自定义表情拼字的 ToDo 广告(2026-12-01 漏网:Vikram Ray 的 ToDo 标题/条目
    全是 ✨ 占位 + MessageEntityCustomEmoji,真实文案在表情图里,文本过滤看不见)。
    判定:ToDo 且自定义表情实体 >=8 个,且去掉 ✨/空白后没有真实文字。"""
    try:
        todo = getattr(getattr(msg, "media", None), "todo", None)
        if todo is None:
            return False
        texts = [_plain(getattr(todo, "title", None))]
        items = getattr(todo, "items", None) or getattr(todo, "list", None) or []
        for it in items:
            texts.append(_plain(getattr(it, "title", None) or getattr(it, "text", None)))
        real = "".join(texts)
        for ch in "✨⭐🌟💫\u200b\u200c\u200d\u2060\ufeff \t\n":
            real = real.replace(ch, "")
        if real:
            return False
        count = 0
        holders = [getattr(todo, "title", None)] + [getattr(it, "title", None) for it in items]
        for h in holders:
            for e in getattr(h, "entities", None) or []:
                if type(e).__name__ == "MessageEntityCustomEmoji":
                    count += 1
        return count >= 8
    except Exception:
        return False


def _cap(d, limit=3000):
    # 2026-12-05 性能:逐个 pop 最老的键(dict 保插入序),不再每次 list(d) 全表拷贝
    while len(d) > limit:
        d.pop(next(iter(d)))


_SAVE_DEBOUNCE_SEC = 0.5


def _save_state_soon():
    """防抖落盘(2026-12-05 性能):fwd/sent/sync 映射每条消息都变,
    全量写 state3.json 满载约 13ms 且阻塞事件循环,合并成 0.5 秒一次。
    关键映射(topics/blocked/quarantined/titles/spam_topic)的变更仍走
    C.save_json 立即落盘,顺带把待落盘的映射一起写掉。
    崩溃取舍:最多丢 0.5 秒内的映射更新——只影响这几条消息的引用锚点
    与编辑/删除同步;转发去重靠 relay.log(同步写),不会重复转发。
    热重载安全(2026-12-05 已测):待落盘任务挂在 ctx 上、register 不取消它,
    旧模块的任务照常触发并保存同一份 state(含新模块的更新),不用补刷。
    进程退出由核心 serve 的 finally 停机落盘兜底(SIGKILL/断电仍丢 <=0.5 秒)。"""
    if getattr(C, "_save_flush_task", None) is not None:
        return

    async def _flush():
        try:
            await asyncio.sleep(_SAVE_DEBOUNCE_SEC)
            C.save_json(C.STATE_PATH, C.state)
        finally:
            C._save_flush_task = None

    try:
        C._save_flush_task = asyncio.create_task(_flush())
    except RuntimeError:
        C.save_json(C.STATE_PATH, C.state)  # 无事件循环(离线脚本)时同步保存


def resolve_anchor(quote_dm, acct=None, mirror=False):
    """私聊被引用消息 ID -> 话题副本消息 ID(按账号+侧查,私聊消息号跨账号会撞)。"""
    acct = _acct_or_main(acct)
    if not quote_dm:
        return None
    _t, _ti, fwd_map, sent_map, _sm, _sr, _si, _vt = _side_maps(acct, mirror)
    v = sent_map.get(str(quote_dm))
    if v:
        return int(v)
    for gid, dmid in fwd_map.items():
        if dmid == quote_dm:
            return int(gid)
    return None


def resolve_quote_dm(topic_msg_id, acct=None, mirror=False):
    """话题被引用消息 ID -> 私聊原消息 ID(按账号+侧查)。"""
    acct = _acct_or_main(acct)
    _t, _ti, fwd_map, sent_map, _sm, _sr, _si, _vt = _side_maps(acct, mirror)
    v = fwd_map.get(str(topic_msg_id))
    if v:
        return int(v)
    for dmid, gid in sent_map.items():
        if int(gid) == topic_msg_id:
            return int(dmid)
    return None


async def _delete_topic(topic_id, group_id=None):
    """用 Bot API deleteForumTopic 真删话题(Telethon 无此接口,2026-12-02 实测可用)。"""
    gid = int(group_id) if group_id else _main_group_id()

    def _call():
        data = urllib.parse.urlencode(
            {"chat_id": gid, "message_thread_id": int(topic_id)}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{C.BOT_TOKEN}/deleteForumTopic", data=data)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode())

    try:
        res = await asyncio.to_thread(_call)
        ok = bool(res.get("ok"))
        C.log(f"删除话题 topic={topic_id} ok={ok} {res.get('description', '')}")
        return ok
    except Exception as e:
        C.log(f"删除话题失败 topic={topic_id}: {e!r}")
        return False


async def _block_cleanup(user_id, acct=None):
    """拉黑后同步清理:删话题映射并真删话题(2026-12-02)。
    自己群和 The Lobby 镜像话题一起删。
    返回 (自己群话题ID, 话题是否都删成功, 原来有没有话题)——删失败要
    如实报错(2026-12-09),不能恒称「话题已删除」。"""
    acct = _acct_or_main(acct)
    key = str(user_id)
    tid = acct.topics.pop(key, None)
    acct.titles.pop(key, None)
    mtid = getattr(acct, "mirror_topics", {}).pop(key, None)
    getattr(acct, "mirror_titles", {}).pop(key, None)
    _reverify_state(acct).pop(key, None)
    _verify_state(acct)[2].pop(key, None)
    C.save_json(C.STATE_PATH, C.state)
    ok = True
    if tid:
        ok = await _delete_topic(tid, acct.group_id) and ok
    if mtid:
        ok = await _delete_topic(mtid, _main_group_id()) and ok
    return tid, ok, bool(tid or mtid)


async def _do_block(user_id, acct=None, report=False, confirm_group=None):
    """拉黑(或举报+拉黑)并同步删话题,确认发到 General(话题已删)。
    官方黑名单是按账号的,只拉黑话题所属账号那一份。
    confirm_group:确认消息发到哪个群(默认账号自己的群)。"""
    acct = _acct_or_main(acct)
    key = str(user_id)
    name = key
    try:
        entity = await acct.client.get_entity(user_id)
        if entity is not None:
            name = display_name(entity)
    except Exception:
        pass
    acct.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
    C.save_json(C.STATE_PATH, C.state)
    reported = False
    if report:
        # 举报必须在拉黑之前发(拉黑后可能报不了);失败不影响拉黑
        reported = await report_user(acct, user_id)
    await block_user(acct, user_id)
    _tid, _del_ok, _had_topic = await _block_cleanup(user_id, acct)
    # 若此人还在隔离名单里(话题内拉黑/信息卡按钮入口):广告副本与
    # 「疑似广告」说明立即一起删;拉黑确认提示 30 秒后自动删(2026-12-08)
    qinfo = acct.quarantined.pop(key, None)
    if qinfo is not None:
        C.save_json(C.STATE_PATH, C.state)
        await _delete_entry_copies(qinfo)
        await _delete_entry_notices(qinfo)
    if report and reported:
        verb = "已举报并拉黑"
    elif report:
        verb = "已拉黑(举报失败)"
    else:
        verb = "已拉黑"
    confirm_gid = int(confirm_group) if confirm_group else int(acct.group_id)
    if _had_topic and _del_ok:
        topic_note = ",话题已删除"
    elif _had_topic:
        topic_note = ",但话题删除失败(请检查机器人「管理话题」权限,可手动删除)"
    else:
        topic_note = ""
    sent = await C.bot_client.send_message(
        confirm_gid,
        f"🚫 {_acct_note(acct)}{verb} {name}(ID {user_id}){topic_note}\n"
        "对方已拉入 Telegram 官方黑名单,无法再给你发消息。\n"
        f"解除:在任意话题发 /unblock {user_id}",
    )
    if getattr(sent, "id", None):
        _schedule_notice_delete(confirm_gid, [sent.id])
    C.log(f"{verb} user={user_id} acct={acct.tag}")
    return name


async def report_user(acct, user_id):
    """向 Telegram 举报该用户为垃圾信息(2026-12-05 补真举报,此前
    「拉黑+举报」只拉黑没举报)。用 ReportSpamRequest(peer):一次调用、
    不依赖消息 ID;新版 ReportRequest 要先走举报选项流程,更脆弱,不用。
    必须在拉黑之前调用;失败只记日志,返回是否成功,不影响拉黑。"""
    try:
        peer = await acct.client.get_input_entity(user_id)
        await acct.client(ReportSpamRequest(peer=peer))
        C.log(f"Telegram 已举报 user={user_id} acct={acct.tag}")
        return True
    except Exception as e:
        C.log(f"Telegram 举报失败 user={user_id} acct={acct.tag}: {e!r}")
        return False


async def block_user(acct, user_id):
    try:
        peer = await acct.client.get_input_entity(user_id)
        await acct.client(BlockRequest(id=peer))
        C.log(f"Telegram 已拉黑 user={user_id} acct={acct.tag}")
    except Exception as e:
        C.log(f"Telegram 拉黑失败 user={user_id} acct={acct.tag}: {e!r}")


async def unblock_user(acct, user_id):
    try:
        peer = await acct.client.get_input_entity(user_id)
        await acct.client(UnblockRequest(id=peer))
        C.log(f"Telegram 已解除拉黑 user={user_id} acct={acct.tag}")
    except Exception as e:
        C.log(f"Telegram 解除拉黑失败 user={user_id} acct={acct.tag}: {e!r}")


def is_contact_user(user):
    return bool(getattr(user, "contact", False) or getattr(user, "mutual_contact", False))


async def _delete_later(client, msg_ids, delay, group_id=None):
    """延迟删除群消息。指令 1 秒后删;/topics 列表 300 秒后删,
    处理确认提示 30 秒后删(2026-12-08 用户 定;隔离说明处理后立即删)。"""
    await asyncio.sleep(delay)
    try:
        await client.delete_messages(int(group_id) if group_id else _main_group_id(), msg_ids)
    except Exception as e:
        C.log(f"自动删除失败 ids={msg_ids}: {e!r}")


NOTICE_DELETE_DELAY = 30  # 处理确认提示自动删除秒数(2026-12-08)


async def _delete_msgs_now(gid, ids):
    """立即删群消息(广告副本清理用);失败只记日志。"""
    ids = [int(i) for i in (ids or []) if i]
    if not ids:
        return
    try:
        await C.bot_client.delete_messages(int(gid), ids)
    except Exception as e:
        C.log(f"删除消息失败 gid={gid} ids={ids}: {e!r}")


def _schedule_notice_delete(gid, ids):
    """处理确认提示 30 秒后自动删(后台任务;进程重启没删可接受,
    不做持久化)。"""
    ids = [int(i) for i in (ids or []) if i]
    if not ids:
        return
    asyncio.create_task(_delete_later(C.bot_client, ids, NOTICE_DELETE_DELAY, int(gid)))


async def _delete_entry_copies(info):
    """删隔离条目里记的广告副本(各群一份);老条目没记 copies 就跳过。"""
    for gid, ids in (info.get("copies") or {}).items():
        await _delete_msgs_now(gid, ids)


def _entry_notice_ids(info):
    """隔离说明消息 ID(按群):notices(全部)∪headers(最新一份,
    兼容老条目只有 headers)。"""
    seen = {}
    for gid, ids in (info.get("notices") or {}).items():
        seen.setdefault(str(gid), set()).update(int(i) for i in ids if i)
    for gid, mid in (info.get("headers") or {}).items():
        if mid:
            seen.setdefault(str(gid), set()).add(int(mid))
    return {gid: sorted(ids) for gid, ids in seen.items()}


async def _delete_entry_notices(info):
    """立即删隔离说明消息(处理后与广告副本一起清理,2026-12-08)。"""
    for gid, ids in _entry_notice_ids(info).items():
        await _delete_msgs_now(gid, ids)


def _del_cmd(msg):
    """指令消息 1 秒后自动删(2026-12-02:所有指令都自动删,机器人提示留着)。
    用发出这条指令的那个账号删(多账号时 用户 可能用任一账号发指令),
    在指令所在的群里删。"""
    acct = _acct_by_me_id(getattr(msg, "sender_id", None)) or C.main_acct
    gid = getattr(msg, "chat_id", None) or _main_group_id()
    asyncio.create_task(_delete_later(acct.client, [msg.id], 1, gid))


async def maybe_archive(user, acct=None):
    acct = _acct_or_main(acct)
    # 联系人免归档;但自有账号之间的私聊照常归档+静音(2026-12-05 用户 定案,
    # 覆盖联系人豁免)
    if is_contact_user(user) and user.id not in C.ME_IDS:
        return
    try:
        peer = await acct.client.get_input_entity(user)
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")
        return
    try:
        await acct.client(
            EditPeerFoldersRequest(
                folder_peers=[InputFolderPeer(peer=peer, folder_id=1)]
            )
        )
        C.log(f"已自动归档非联系人私聊 user={user.id}")
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")
    # 归档后顺手静音(2026-12-02 用户 要求):归档聊天不再弹通知
    try:
        await acct.client(
            UpdateNotifySettingsRequest(
                peer=InputNotifyPeer(peer=peer),
                settings=InputPeerNotifySettings(mute_until=2**31 - 1),
            )
        )
        C.log(f"已静音归档私聊 user={user.id}")
    except Exception as e:
        C.log(f"静音失败 user={user.id}: {e!r}")


async def _topic_alive(topic_id, group_id=None):
    try:
        msg = await C.bot_client.get_messages(
            int(group_id) if group_id else _main_group_id(), ids=topic_id)
        return msg is not None
    except Exception:
        return True


def _landed_in_topic(sent, topic_id):
    """发送返回的消息是否真的落进了目标话题(2026-12-05 实测:
    话题被删后往旧 topic_id 发消息不报错,消息静默落进 General,
    返回对象的 reply_to 为 None;正常落话题的 reply_to 带
    forum_topic=True 且 reply_to_msg_id/reply_to_top_id 等于话题 ID)。"""
    rt = getattr(sent, "reply_to", None) if sent is not None else None
    if rt is None or not getattr(rt, "forum_topic", False):
        return False
    tid = int(topic_id)
    return tid in (getattr(rt, "reply_to_top_id", None),
                   getattr(rt, "reply_to_msg_id", None))


def _invalidate_topic(acct, mirror, user_id, reason=""):
    """话题没了(被手动删/落点校验发现):清掉该侧映射与已验证标记,
    下一条消息 ensure_topic 会重建话题。返回旧 topic_id(没有则 None)。"""
    topics, titles, _fm, _sm, _sym, _sr, _si, verified = _side_maps(acct, mirror)
    key = str(user_id)
    old = topics.pop(key, None)
    titles.pop(key, None)
    verified.discard(key)
    if old is not None:
        C.log(f"话题映射失效 user={user_id} topic={old} "
              f"{'镜像侧' if mirror else '自己群'} acct={acct.tag}{reason},下条消息重建话题")
        C.save_json(C.STATE_PATH, C.state)
    return old


async def _create_forum_topic(title, group_id=None):
    result = await C.bot_client(
        CreateForumTopicRequest(
            peer=int(group_id) if group_id else _main_group_id(),
            title=title, icon_color=0x6FB9F0)
    )
    updates = getattr(result, "updates", [])
    if not isinstance(updates, list):
        updates = getattr(updates, "updates", [])
    for upd in updates:
        msg = getattr(upd, "message", None)
        if msg is not None and isinstance(
            getattr(msg, "action", None), MessageActionTopicCreate
        ):
            return msg.id
    raise RuntimeError("创建话题失败:未在返回中找到话题消息")


async def ensure_spam_topic(acct=None):
    """每账号(每群)一个垃圾话题;镜像的隔离消息进主账号群的垃圾话题。"""
    acct = _acct_or_main(acct)
    gid = int(acct.group_id)
    async with C.topic_lock:
        topic_id = getattr(acct, "spam_topic", None)
        if topic_id:
            if await _topic_alive(topic_id, gid):
                return topic_id
            C.log(f"垃圾话题已失效 topic={topic_id} group={gid},重建")
        topic_id = await _create_forum_topic("🗑 垃圾消息", gid)
        acct.spam_topic = topic_id
        # 同步回 state 子字典(acct.spam_topic 是值拷贝,不是引用)
        try:
            C.state["accounts"][acct.tag]["spam_topic"] = topic_id
        except Exception:
            pass
        C.save_json(C.STATE_PATH, C.state)
        header = (
            "🗑 垃圾消息\n"
            "命中广告打分阈值的私聊会被转到这里,不单独建话题,等你复查。\n"
            "确认是广告:发 /block <ID> 拉黑,或 /report <ID> 举报并拉黑;\n"
            "误杀:发 /release <ID> 放行,对方的消息会恢复正常中继。"
        )
        await C.bot_client.send_message(gid, header, reply_to=topic_id)
        C.log(f"新建垃圾话题 topic={topic_id} group={gid} acct={acct.tag}")
        return topic_id


MIRROR_MUTE_SETTLE_SEC = 2.0  # 镜像话题静音确认后等推送侧生效的秒数,再发内容


async def _mirror_topic_muted(topic_id):
    """读回主账号对该镜像话题的通知设置,确认已静音(mute_until 在未来)。
    读回的 mute_until 是 timezone-aware datetime(别当 int 比较)。"""
    try:
        peer = await C.main_acct.client.get_input_entity(_main_group_id())
        s = await C.main_acct.client(
            GetNotifySettingsRequest(
                peer=InputNotifyForumTopic(peer=peer, top_msg_id=int(topic_id))))
        mu = getattr(s, "mute_until", None)
        if mu is None:
            return False
        if isinstance(mu, (int, float)):
            return mu > time.time()
        if mu.tzinfo is None:
            mu = mu.replace(tzinfo=datetime.timezone.utc)
        return mu > datetime.datetime.now(tz=datetime.timezone.utc)
    except Exception as e:
        C.log(f"读回镜像话题静音状态失败 topic={topic_id}: {e!r}")
        return False


async def _mute_mirror_topic(topic_id):
    """镜像话题建好后用主账号静音(2026-12-05 用户 定):主群里带前缀的
    镜像副本不弹通知,自己群的话题照常通知。peer 用 InputNotifyForumTopic
    (群=主群、top_msg_id=话题 ID),mute_until 设远期(与归档静音同一写法)。
    静音后读回确认,未生效重试一次;返回是否确认静音。
    静音失败只记日志,不影响转发。"""
    for attempt in (1, 2):
        try:
            peer = await C.main_acct.client.get_input_entity(_main_group_id())
            await C.main_acct.client(
                UpdateNotifySettingsRequest(
                    peer=InputNotifyForumTopic(peer=peer, top_msg_id=int(topic_id)),
                    settings=InputPeerNotifySettings(mute_until=2**31 - 1),
                )
            )
        except Exception as e:
            C.log(f"镜像话题静音失败 topic={topic_id}: {e!r}")
            continue
        if await _mirror_topic_muted(topic_id):
            C.log(f"镜像话题已静音 topic={topic_id} group={_main_group_id()}")
            return True
        C.log(f"镜像话题静音未生效(第{attempt}次) topic={topic_id}")
    return False


async def _ensure_mirror_muted(topic_id, fresh=False):
    """确保镜像话题在任何内容进入之前已静音且生效(2026-12-05 用户 定:
    建话题→静音生效→才发信息卡和消息副本)。
    fresh(刚建):静音+读回确认,确认后等 MIRROR_MUTE_SETTLE_SEC 让推送侧
    生效——静音走主账号连接、发内容走机器人连接,同秒发送会竞态弹通知
    (2026-12-05 实测:静音已落盘但首条仍弹了通知)。
    已有话题:本进程未确认过才读回,已静音直接过,未静音则静音+确认+等。
    静音失败只记日志,不阻塞转发。"""
    confirmed = getattr(C, "_mirror_muted_confirmed", None)
    if confirmed is None:
        confirmed = C._mirror_muted_confirmed = set()
    tid = int(topic_id)
    if tid in confirmed:
        return
    try:
        if not fresh and await _mirror_topic_muted(tid):
            confirmed.add(tid)
            return
        if await _mute_mirror_topic(tid):
            confirmed.add(tid)
            await asyncio.sleep(MIRROR_MUTE_SETTLE_SEC)
    except Exception as e:
        C.log(f"镜像话题静音确认失败 topic={tid}: {e!r}")


async def _mark_mirror_topic_read(topic_id, max_msg_id):
    """把主群镜像话题标已读(清未读角标,2026-12-05 用户 定案)。
    用主账号走 messages.readDiscussion(msg_id=话题号)只标该话题,
    不影响主群其他话题和 General;失败只记日志,不影响转发。
    注意:不能用 send_read_acknowledge——它对群组走 channels.readHistory,
    会把整个主群标已读。"""
    try:
        await C.main_acct.client(ReadDiscussionRequest(
            peer=_main_group_id(), msg_id=int(topic_id),
            read_max_id=int(max_msg_id)))
    except Exception as e:
        C.log(f"镜像话题标已读失败 topic={topic_id}: {e!r}")


def _schedule_mirror_read(topic_id, max_msg_id):
    """镜像话题刚发了消息:排一个标已读任务(fire-and-forget,不拖慢转发)。
    开关关时直接返回。"""
    if not getattr(C, "mirror_auto_read", False):
        return
    try:
        asyncio.create_task(_mark_mirror_topic_read(topic_id, max_msg_id))
    except Exception as e:
        C.log(f"镜像话题标已读排队失败 topic={topic_id}: {e!r}")


async def _mirror_auto_read_cleanup():
    """开关开时,启动/热重载后把现有镜像话题全部标已读一次,
    清掉已累积的未读角标。逐话题取最新一条消息号标已读
    (read_max_id 不能给假大值,否则之后的新消息会被误判已读);
    单个话题失败只记日志,不阻塞其他话题。"""
    if not getattr(C, "mirror_auto_read", False):
        return
    gid = _main_group_id()
    done = 0
    for acct in C.accounts.values():
        if acct is C.main_acct or not _mirror_enabled(acct):
            continue
        for _uid, tid in list(getattr(acct, "mirror_topics", {}).items()):
            try:
                msgs = await C.main_acct.client.get_messages(
                    gid, reply_to=int(tid), limit=1)
                latest = msgs[0] if isinstance(msgs, list) and msgs else msgs
                if latest is not None and getattr(latest, "id", None):
                    await _mark_mirror_topic_read(tid, latest.id)
                    done += 1
            except Exception as e:
                C.log(f"镜像话题存量标已读失败 topic={tid}: {e!r}")
    if done:
        C.log(f"镜像话题存量标已读完成: {done} 个话题")


async def ensure_topic(user, acct=None, mirror=False):
    """确保对方在该侧(自己群 / The Lobby 镜像)有话题,返回话题 ID。
    mirror=True 时在主群建镜像话题(标题带账号昵称前缀),不重复归档;
    镜像话题建好后自动静音(见 _mute_mirror_topic)。"""
    acct = _acct_or_main(acct)
    topics, titles, _fm, _sm, _sym, _sr, _si, verified = _side_maps(acct, mirror)
    gid = _side_group(acct, mirror)
    key = str(user.id)
    if key in topics and key in verified:
        if mirror:
            await _ensure_mirror_muted(topics[key])
        return topics[key]
    async with C.topic_lock:
        if key in topics:
            if key in verified:
                if mirror:
                    await _ensure_mirror_muted(topics[key])
                return topics[key]
            topic_id = topics[key]
            if await _topic_alive(topic_id, gid):
                verified.add(key)
                if mirror:
                    await _ensure_mirror_muted(topic_id)
                return topic_id
            C.log(f"话题已失效 user={user.id} topic={topic_id} group={gid},删掉映射重建话题")
            del topics[key]
            C.save_json(C.STATE_PATH, C.state)
        try:
            fresh = await acct.client.get_entity(user.id)
            if fresh is not None:
                user = fresh
        except Exception as e:
            C.log(f"刷新用户信息失败 user={user.id}: {e!r}")
        # 前缀只加在镜像侧(The Lobby 副本);自己群的话题用纯显示名(2026-12-05 实测修复)
        title = ((acct.title_prefix if mirror else "") + display_name(user))[:128]
        topic_id = await _create_forum_topic(title, gid)
        topics[key] = topic_id
        titles[key] = title
        verified.add(key)
        C.save_json(C.STATE_PATH, C.state)
        if mirror:
            # 镜像话题建好先静音并确认生效,再发信息卡(2026-12-05 用户 定:
            # 建话题→静音生效→才发信息卡和消息副本)
            await _ensure_mirror_muted(topic_id, fresh=True)
        uname = f"@{user.username}" if user.username else "(无用户名)"
        header = (
            f"👤 {display_name(user)}\n"
            f"用户名:{uname}\n"
            f"ID:{user.id}\n"
        )
        if _multi() and acct.label:
            header += f"账号:{acct.label}\n"
        header += "—— 直接在这个话题里打字/发图回复,就会以本号名义发给对方 ——"
        card = await C.bot_client.send_message(
            gid, header, reply_to=topic_id,
            buttons=[[
                Button.inline("🚫 拉黑", f"t:block:{acct.tag}:{user.id}".encode()),
                Button.inline("🚫 拉黑+举报", f"t:report:{acct.tag}:{user.id}".encode()),
            ]],
        )
        if mirror and card is not None and getattr(card, "id", None):
            _schedule_mirror_read(topic_id, card.id)
        C.log(f"新建{'镜像' if mirror else ''}话题 user={user.id} topic={topic_id} group={gid} acct={acct.tag}")
        if not mirror:
            await maybe_archive(user, acct)
        return topic_id


async def maybe_rename_topic(user, topic_id, acct=None):
    """对方改名后同步话题标题(2026-11-25)。失败也记录标题,避免每条消息重试。
    自己群和镜像话题一起改名。"""
    acct = _acct_or_main(acct)
    key = str(user.id)
    # 自己群用纯显示名,镜像侧才带前缀,两侧分别比对/记录(2026-12-05 实测修复)
    name = display_name(user)
    own_title = name[:128]
    mirror_title = (acct.title_prefix + name)[:128]
    targets = []
    if own_title and acct.titles.get(key) != own_title:
        targets.append((int(acct.group_id), topic_id, own_title, acct.titles))
    mtid = getattr(acct, "mirror_topics", {}).get(key)
    if mtid and mirror_title and acct.mirror_titles.get(key) != mirror_title:
        targets.append((_main_group_id(), mtid, mirror_title, acct.mirror_titles))
    if not targets:
        return
    for gid, tid, t, store in targets:
        try:
            await C.bot_client(
                EditForumTopicRequest(peer=gid, topic_id=tid, title=t)
            )
            C.log(f"话题改名同步 user={user.id} topic={tid} group={gid} -> {t!r}")
        except Exception as e:
            C.log(f"话题改名失败 user={user.id} topic={tid} group={gid}: {e!r}")
        store[key] = t  # 失败也记录,避免每条消息重试
    C.save_json(C.STATE_PATH, C.state)


def _forwarded_msg_id(result, rid):
    """从 ForwardMessagesRequest 返回的 Updates 里取新消息 ID:
    先按 random_id 对 UpdateMessageID,没有再退回任一新消息的 id。"""
    updates = getattr(result, "updates", []) or []
    if not isinstance(updates, list):
        updates = getattr(updates, "updates", []) or []
    fallback = None
    for upd in updates:
        if getattr(upd, "random_id", None) == rid:
            return getattr(upd, "id", None)
        msg = getattr(upd, "message", None)
        if msg is not None and getattr(msg, "id", None):
            fallback = msg.id
    return fallback


async def _forward_spam(sender, message_id, topic_id, acct=None, group_id=None):
    """把私聊原消息原生转发进垃圾话题,返回副本的新消息 ID(取不到返回 None)。"""
    acct = _acct_or_main(acct)
    rid = random.getrandbits(63)
    result = await acct.client(
        ForwardMessagesRequest(
            from_peer=sender.id,
            id=[message_id],
            to_peer=int(group_id) if group_id else int(acct.group_id),
            top_msg_id=topic_id,
            random_id=[rid],
        )
    )
    return _forwarded_msg_id(result, rid)


_LINK_RE = re.compile(r"(https?://|t\.me/|www\.)", re.IGNORECASE)


def _behavior_score(msg, text=None):
    """行为信号打分(只对新陌生人首条消息):首条带链接/转发/媒体带链接等。
    与文字分叠加,配合隔离复查使用(误杀可放行,所以可以加严)。
    text 可由调用方传入已算好的 message_text,避免重复计算。"""
    score = 0
    reasons = []
    if text is None:
        text = message_text(msg) or ""
    has_link = bool(_LINK_RE.search(text))
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    if has_link:
        score += 2
        reasons.append("首条带链接")
    if getattr(msg, "fwd_from", None) is not None:
        score += 2
        reasons.append("首条是转发消息")
    if media is not None and has_link:
        score += 1
        reasons.append("媒体带链接")
    elif media is not None and not text.strip():
        score += 1
        reasons.append("首条纯媒体")
    return score, reasons


# ---------- 广告隔离复查(2026-12-02 移植自 xxzhil/Pm-Relay) ----------
# 命中广告阈值的私聊进隔离复查话题,不自动拉黑,等复查:
# /block <ID> 拉黑、/release <ID> 放行、/report <ID> 举报并拉黑。

async def quarantine_message(sender, message, score, reasons, acct=None):
    """把疑似广告进隔离复查话题,并记入该账号的 quarantined,附 /block /report /release。
    每账号进自己群的垃圾话题;开启镜像的账号同时镜像一份到 The Lobby 的
    垃圾话题(说明里标注账号),两边按钮都能处理。说明消息的 ID 按群记在
    quarantined 条目的 headers/notices 里,广告副本 ID 记 copies、原私聊
    ID 记 dm_ids,处理后清理/放行补转用(2026-12-06/08)。
    同一个人只发一次说明+按钮(2026-12-07):已在隔离里的人再发消息,只把
    副本追加进同一条目,不再重复发说明——选择是按人不是按条消息。
    失败(比如话题创建失败)时返回 False,调用方应把消息按正常流程转发。"""
    acct = _acct_or_main(acct)
    key = str(sender.id)
    prev = acct.quarantined.get(key)
    need_header = prev is None or not prev.get("headers")
    q = prev or {"name": display_name(sender), "at": time.strftime("%Y-%m-%d %H:%M"), "count": 0}
    q["count"] += 1
    q["reasons"] = reasons
    q["sample"] = (getattr(message, "text", None) or "")[:200]
    dm_ids = q.setdefault("dm_ids", [])
    if int(message.id) not in dm_ids:
        dm_ids.append(int(message.id))
    acct.quarantined[key] = q
    C.save_json(C.STATE_PATH, C.state)
    try:
        headers = q.setdefault("headers", {})
        notices = q.setdefault("notices", {})
        copies = q.setdefault("copies", {})
        topic_id = await ensure_spam_topic(acct)
        if need_header:
            uname = f"@{sender.username}" if getattr(sender, "username", None) else "无"
            header = (
                f"🚫 疑似广告(评分 {score})\n"
                f"👤 {display_name(sender)} {uname} (ID {sender.id})\n"
            )
            if _multi() and acct.label:
                header += f"账号:{acct.label}\n"
            header += (
                f"原因:{'、'.join(reasons) if reasons else '纯表情拼字'}\n"
                "点下面的按钮处理(命令也还能用:/block /report /release <ID>)"
            )
            buttons = [[
                Button.inline("🚫 拉黑", f"q:block:{acct.tag}:{sender.id}".encode()),
                Button.inline("🚫 拉黑+举报", f"q:report:{acct.tag}:{sender.id}".encode()),
                Button.inline("✅ 放行", f"q:release:{acct.tag}:{sender.id}".encode()),
            ]]
            sent = await C.bot_client.send_message(
                int(acct.group_id), header, reply_to=topic_id, buttons=buttons)
            if getattr(sent, "id", None):
                headers[str(int(acct.group_id))] = sent.id
                notices.setdefault(str(int(acct.group_id)), []).append(sent.id)
        copy_id = await _forward_spam(sender, message.id, topic_id, acct, int(acct.group_id))
        if copy_id:
            copies.setdefault(str(int(acct.group_id)), []).append(copy_id)
        # 镜像一份到 The Lobby 的垃圾话题(在用暂停时不镜像)
        if _mirror_applies(acct):
            try:
                mtopic = await ensure_spam_topic(C.main_acct)
                if need_header:
                    msent = await C.bot_client.send_message(
                        _main_group_id(), header, reply_to=mtopic, buttons=buttons)
                    if getattr(msent, "id", None):
                        headers[str(_main_group_id())] = msent.id
                        notices.setdefault(str(_main_group_id()), []).append(msent.id)
                mcopy_id = await _forward_spam(sender, message.id, mtopic, acct, _main_group_id())
                if mcopy_id:
                    copies.setdefault(str(_main_group_id()), []).append(mcopy_id)
            except Exception as e:
                C.log(f"隔离镜像失败 user={sender.id}: {e!r}")
        C.save_json(C.STATE_PATH, C.state)
        suffix = "" if acct is C.main_acct else f" acct={acct.tag}"
        C.dedup_log(f"垃圾私聊 user={sender.id} -> spam topic={topic_id} msg={message.id}{suffix}")
        C.log(f"疑似广告进隔离复查 user={sender.id} score={score} reasons={reasons} acct={acct.tag}")
        await maybe_archive(sender, acct)
        return True
    except Exception as e:
        C.log(f"隔离复查失败 user={sender.id}: {e!r}")
        return False


async def _release_backfill(entity, info, topic_id, acct):
    """放行时把隔离期间的消息补转进正常话题,返回 (成功条数, 失败条数)。

    新条目记了原私聊 dm_ids:取原文走正常 post_inbound(+镜像),映射齐全。
    老条目没记 dm_ids:把垃圾话题里的副本原生转发进正常话题兜底
    (自己群副本->自己群正常话题,镜像副本->镜像正常话题)。"""
    dm_ids = []
    for mid in info.get("dm_ids") or []:
        try:
            mid = int(mid)
        except (TypeError, ValueError):
            continue
        if mid not in dm_ids:
            dm_ids.append(mid)
    done = failed = 0
    if dm_ids:
        try:
            fetched = await acct.client.get_messages(entity, ids=dm_ids)
        except Exception as e:
            C.log(f"放行补转取原消息失败 user={entity.id}: {e!r}")
            fetched = []
        msgs = fetched if isinstance(fetched, (list, tuple)) else [fetched]
        by_id = {int(m.id): m for m in msgs if m is not None and getattr(m, "id", None)}
        for dm_id in dm_ids:
            msg = by_id.get(dm_id)
            if msg is None or getattr(msg, "action", None) is not None \
                    or getattr(msg, "out", False):
                failed += 1
                continue
            try:
                await post_inbound(entity, msg, topic_id, acct)
                await _mirror_inbound(entity, msg, acct)
                done += 1
            except Exception as e:
                failed += 1
                C.log(f"放行补转失败 user={entity.id} msg={dm_id}: {e!r}")
        return done, failed

    copies = info.get("copies") or {}
    targets = [(int(acct.group_id), int(topic_id))]
    if acct is not C.main_acct and _mirror_applies(acct):
        try:
            mtopic = await ensure_topic(entity, acct, mirror=True)
            targets.append((_main_group_id(), int(mtopic)))
        except Exception as e:
            failed += len(copies.get(str(_main_group_id())) or [])
            C.log(f"放行补转建镜像话题失败 user={entity.id}: {e!r}")
    for index, (gid, dest_topic) in enumerate(targets):
        for copy_id in copies.get(str(gid)) or []:
            try:
                rid = random.getrandbits(63)
                result = await C.bot_client(
                    ForwardMessagesRequest(
                        from_peer=gid,
                        id=[int(copy_id)],
                        to_peer=gid,
                        top_msg_id=dest_topic,
                        random_id=[rid],
                    )
                )
                new_id = _forwarded_msg_id(result, rid)
                if new_id:
                    C.skip_bot_relay.add((gid, int(new_id)))
                if index == 0:
                    done += 1
            except Exception as e:
                failed += 1
                C.log(f"放行补转副本失败 user={entity.id} gid={gid} copy={copy_id}: {e!r}")
    return done, failed


async def quarantine_command(topic_id, target_id, cmd, acct=None, group_id=None):
    """在隔离复查话题里对某个被隔离的人执行命令:/block <id> /unblock <id> /release <id> /report <id>
    acct 给定时(按钮)只对该账号执行;不给时(手打命令)自动找该 ID 所在的账号:
    拉黑/举报/放行找隔离名单,解封找拉黑名单;两个账号都有就都处理;
    都找不到时拉黑/举报按主账号执行(旧行为),放行/解封回提示。
    提示发回命令所在的群(group_id,默认主群)。"""
    gid = int(group_id) if group_id else _main_group_id()

    async def note(msg, auto_delete=False):
        sent = await C.bot_client.send_message(gid, msg, reply_to=topic_id)
        if auto_delete and getattr(sent, "id", None):
            _schedule_notice_delete(gid, [sent.id])
        return sent

    key = str(target_id)
    if acct is not None:
        targets = [acct]
    elif cmd == "/unblock":
        targets = [a for a in C.accounts.values() if key in a.blocked]
    else:
        targets = [a for a in C.accounts.values() if key in a.quarantined]
        if not targets and cmd in ("/block", "/report"):
            targets = [C.main_acct]
    if not targets:
        await note("ℹ️ 这个人不在拉黑名单里" if cmd == "/unblock" else "ℹ️ 这个人不在隔离名单里")
        return
    for acct in targets:
        await _quarantine_command_one(topic_id, target_id, cmd, acct, note)


async def _quarantine_command_one(topic_id, target_id, cmd, acct, note):
    key = str(target_id)
    tag = _acct_note(acct)
    if cmd == "/block":
        name = key
        try:
            entity = await acct.client.get_entity(target_id)
            if entity is not None:
                name = display_name(entity)
        except Exception:
            pass
        acct.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
        qinfo = acct.quarantined.pop(key, None)
        C.save_json(C.STATE_PATH, C.state)
        await block_user(acct, target_id)
        await _block_cleanup(target_id, acct)
        if qinfo is not None:
            await _delete_entry_copies(qinfo)
            await _delete_entry_notices(qinfo)
        await note(f"🚫 {tag}已拉黑 {name}(ID {target_id}),之后的消息不再转发", auto_delete=True)
        C.log(f"隔离话题拉黑 user={target_id} acct={acct.tag}")
    elif cmd == "/unblock":
        if key in acct.blocked:
            info = acct.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(acct, target_id)
            await note(f"✅ {tag}已解除拉黑 {info.get('name', '')}(ID {target_id})")
            C.log(f"隔离话题解除拉黑 user={target_id} acct={acct.tag}")
        else:
            await note("ℹ️ 这个人不在拉黑名单里")
    elif cmd == "/release":
        if key not in acct.quarantined:
            await note("ℹ️ 这个人不在隔离名单里")
            return
        info = acct.quarantined.pop(key)
        C.save_json(C.STATE_PATH, C.state)
        try:
            entity = await acct.client.get_entity(target_id)
        except Exception:
            entity = None
        if entity is None:
            await note(f"⚠️ 找不到用户 {target_id},放行失败")
            acct.quarantined[key] = info
            C.save_json(C.STATE_PATH, C.state)
            return
        try:
            tid = await ensure_topic(entity, acct)
        except Exception as e:
            await note(f"⚠️ 建正常话题失败:{e}")
            acct.quarantined[key] = info
            C.save_json(C.STATE_PATH, C.state)
            return
        # 放行:隔离消息补转进正常话题,垃圾话题里的副本与说明立即清理;
        # 确认提示 30 秒后自动删(2026-12-08)
        done, failed = await _release_backfill(entity, info, tid, acct)
        await _delete_entry_copies(info)
        await _delete_entry_notices(info)
        fail_note = f",{failed} 条补转失败(原文还在私聊里)" if failed else ""
        await note(
            f"✅ {tag}已放行 {info.get('name', '')}(ID {target_id}),"
            f"已建正常话题并补转 {done} 条隔离消息{fail_note},之后的消息正常中继",
            auto_delete=True,
        )
        C.log(f"隔离放行 user={target_id} topic={tid} 补转={done} 失败={failed} acct={acct.tag}")
    elif cmd == "/report":
        # 举报:确认是广告,本地拉黑。不在隔离名单里的人也能举报(直接报 ID)。
        name = key
        try:
            entity = await acct.client.get_entity(target_id)
            if entity is not None:
                name = display_name(entity)
        except Exception:
            pass
        if name == key:
            name = (acct.blocked.get(key) or {}).get("name") or key
        acct.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
        qinfo = acct.quarantined.pop(key, None)
        C.save_json(C.STATE_PATH, C.state)
        await block_user(acct, target_id)
        await _block_cleanup(target_id, acct)
        if qinfo is not None:
            await _delete_entry_copies(qinfo)
            await _delete_entry_notices(qinfo)
        await note(f"🚫 {tag}已举报并拉黑 {name}(ID {target_id})", auto_delete=True)
        C.log(f"隔离话题举报 user={target_id} acct={acct.tag}")


async def on_bot_callback(event):
    """隔离复查按钮:点拉黑/拉黑+举报/放行直接处理,不用记命令。"""
    if event.sender_id not in C.ME_IDS:
        try:
            await event.answer("只有主人能点这个")
        except Exception:
            pass
        return
    try:
        data = (event.data or b"").decode()
    except Exception:
        return
    parsed = _parse_callback(data)
    if not parsed:
        return
    kind, action, acct, uid = parsed
    if kind == "t":
        # 信息卡按钮:拉黑/拉黑+举报(话题会随之删除)
        if action not in ("block", "report"):
            return
        label = "已拉黑+举报" if action == "report" else "已拉黑"
        try:
            await _do_block(uid, acct, report=(action == "report"),
                            confirm_group=getattr(event, "chat_id", None))
        except Exception as e:
            C.log(f"信息卡按钮处理失败 action={action} user={uid}: {e!r}")
            try:
                await event.answer(f"处理失败:{e}")
            except Exception:
                pass
            return
        try:
            await event.answer(label)
        except Exception:
            pass
        return
    cmd = {"block": "/block", "report": "/report", "release": "/release"}.get(action)
    if not cmd:
        return
    label = {"block": "已拉黑", "report": "已拉黑+举报", "release": "已放行"}[action]
    gid = int(getattr(event, "chat_id", None) or _main_group_id())
    topic_id = (C.main_acct.spam_topic if gid == _main_group_id()
                else getattr(_acct_by_group(gid) or acct, "spam_topic", None))
    # 说明消息处理后立即删除(拉黑/举报/放行都一样,2026-12-08),不用再改已处理
    try:
        await quarantine_command(topic_id, uid, cmd, acct, gid)
    except Exception as e:
        C.log(f"按钮处理失败 action={action} user={uid}: {e!r}")
        try:
            await event.answer(f"处理失败:{e}")
        except Exception:
            pass
        return
    try:
        await event.answer(label)
    except Exception:
        pass


# ---------- 编辑/删除/已读/表情双向同步(2026-12-02 移植自 xxzhil/Pm-Relay) ----------
# 只有本次启动后发出的消息才有映射(映射存在 state 里,重部署/删 state 后丢失),
# 旧消息编辑/删除了同步不了。映射只保留最近 2000 对。
SYNC_MAP_MAX_PAIRS = 2000
# 注:私聊删除定位用的索引已按账号拆到 acct.sync_index(2026-12-05),此处不再保留全局索引。
# 贴表情同步用:本账号在每条消息上贴了什么,用来从聚合计数里减掉自己的,
# 剩下的就是对方贴的。只放内存,不持久化。key (side, msg_id),side "t"=话题
# "d"=私聊;value set of ("e", emoticon) | ("c", document_id)。
# reaction_mine 按(处理账号, side, msg_id)记脚本已贴的并集(防回环);
# reaction_slots 按(实际贴的账号, side, msg_id)记每个账号各自贴的集合——
# 私聊里对方贴的反应(无论外人还是另一个自有账号)镜像到副本时一律用
# 机器人贴(2026-12-05 用户 定案:按点赞人 client 贴要求点赞人在群里,
# 应用范围太小,统一按陌生人处理;本人账号代贴会和自己点的混淆),
# slots 里记 "bot" 键;贴的人和记的人可以不同,故分开记。
reaction_mine = {}
reaction_slots = {}


class _BotApplier:
    """机器人贴表情用的伪账号:_apply_reaction 只用 .tag 和 .client。
    client 每次取 C.bot_client(热重载/测试替换后跟得上)。"""

    tag = "bot"

    @property
    def client(self):
        return C.bot_client


BOT_APPLIER = _BotApplier()


def is_replay(message):
    """重放的旧消息(早于启动前 30 分钟):重启后 session 追赶离线消息会重放,
    跳过它,防止旧编辑被重复同步。"""
    date = getattr(message, "date", None)
    if date is None:
        return False
    try:
        return date.timestamp() < C.start_ts - 1800
    except Exception:
        return False


def _remember_sync_pair(topic_msg_id, user_id, dm_msg_id, direction, acct=None, mirror=False):
    """记一对中继消息的映射。direction "out":话题里用户打的字 -> 发给对方的私聊消息;
    direction "in":对方私聊原消息 -> 话题里的副本。映射按账号+侧存:
    自己群副本记 sync_*,The Lobby 镜像副本记 mirror_sync_*。"""
    acct = _acct_or_main(acct)
    _t, _ti, _fm, _sm, sync_map, sync_rev, sync_index, _vt = _side_maps(acct, mirror)
    sync_map[str(topic_msg_id)] = [direction, int(user_id), int(dm_msg_id)]
    if direction == "in":
        sync_rev[f"{user_id}:{dm_msg_id}"] = int(topic_msg_id)
    sync_index.setdefault(int(dm_msg_id), set()).add(int(user_id))
    if len(sync_map) > SYNC_MAP_MAX_PAIRS:
        for k in list(sync_map)[:500]:
            _forget_sync_pair(topic_msg_id=int(k), acct=acct, mirror=mirror, save=False)
    _save_state_soon()


def _forget_sync_pair(topic_msg_id=None, user_id=None, dm_msg_id=None, acct=None,
                      mirror=False, group_id=None, save=True):
    """删一对映射(同步删除后清理,避免下次再查到已删的消息)。只删指定侧。"""
    if topic_msg_id is not None:
        if acct is None:
            acct, _pair, mirror = _sync_pair_by_topic(
                group_id if group_id is not None else _main_group_id(), topic_msg_id)
            if acct is None:
                if save:
                    _save_state_soon()
                return
        _t, _ti, _fm, _sm, sync_map, sync_rev, sync_index, _vt = _side_maps(acct, mirror)
        pair = sync_map.pop(str(topic_msg_id), None)
        if pair:
            _u, _d = pair[1], pair[2]
            if pair[0] == "in":
                sync_rev.pop(f"{_u}:{_d}", None)
            s = sync_index.get(_d)
            if s:
                s.discard(_u)
                if not s:
                    sync_index.pop(_d, None)
    elif user_id is not None and dm_msg_id is not None:
        acct = _acct_or_main(acct)
        _t, _ti, _fm, _sm, sync_map, sync_rev, sync_index, _vt = _side_maps(acct, mirror)
        tid = sync_rev.pop(f"{user_id}:{dm_msg_id}", None)
        if tid is not None:
            sync_map.pop(str(tid), None)
        s = sync_index.get(int(dm_msg_id))
        if s:
            s.discard(int(user_id))
            if not s:
                sync_index.pop(int(dm_msg_id), None)
    if save:
        _save_state_soon()


async def _mark_dm_read(user_id, dm_id, acct=None):
    """对方私聊消息已进话题,标为已读:对方那边那条消息的勾变双勾。
    失败只记日志,不影响中继。"""
    acct = _acct_or_main(acct)
    try:
        await acct.client.send_read_acknowledge(user_id, max_id=int(dm_id))
    except Exception as e:
        C.log(f"标已读失败 user={user_id} dm={dm_id}: {e!r}")


async def _mark_topic_read(user_id, topic_id, max_topic_msg_id, acct=None, group_id=None):
    """对方已读私聊 -> 把话题里对应的消息标为已读:你的话题消息变双勾。
    先按话题标已读(messages.readDiscussion,话题是 thread,msg_id=话题号);
    服务器不接受时退回整群标已读(channels.readHistory)。"""
    acct = _acct_or_main(acct)
    gid = int(group_id) if group_id else int(acct.group_id)
    try:
        await acct.client(ReadDiscussionRequest(
            peer=gid, msg_id=int(topic_id), read_max_id=int(max_topic_msg_id)))
    except Exception:
        try:
            await acct.client.send_read_acknowledge(gid, max_id=int(max_topic_msg_id))
        except Exception as e2:
            C.log(f"已读同步失败 user={user_id} topic={topic_id} group={gid}: {e2!r}")


def _reaction_key(reaction):
    """把一个 Reaction 对象转成可比较的 key;付费星星等不同步,返回 None。"""
    if reaction is None:
        return None
    cls = reaction.__class__.__name__
    if cls == "ReactionEmoji":
        return ("e", reaction.emoticon)
    if cls == "ReactionCustomEmoji":
        return ("c", int(reaction.document_id))
    return None  # ReactionPaid / ReactionEmpty 等不同步


def _reaction_keys_from_results(results):
    keys = set()
    for rc in results or []:
        if getattr(rc, "count", 0) > 0:
            k = _reaction_key(getattr(rc, "reaction", None))
            if k:
                keys.add(k)
    return keys


def _agg_from_message(msg):
    """从一条消息对象取当前反应聚合集(编辑事件带来的完整消息用)。"""
    reactions = getattr(msg, "reactions", None)
    results = getattr(reactions, "results", None) if reactions else None
    return _reaction_keys_from_results(results)


def _parse_dm_reactors(reactions, acct_id, peer_id):
    """私聊(1:1)反应 -> (agg, reactors):reactors[key]=set(点赞人 user_id)。
    识别依据(2026-12-05 实测私聊也下发):recent_reactions 的 peer_id +
    ReactionCount.chosen_order(本账号是否贴过);1:1 里 chosen 之外多出的
    count 必是对方贴的,据此补全。recent_reactions 字段缺失时不做 count
    推断,识别不到的 key 不进 reactors(调用方回退由本账号贴,不误判归属)。"""
    agg = set()
    reactors = {}
    if reactions is None:
        return agg, reactors
    recent = getattr(reactions, "recent_reactions", None)
    has_recent = recent is not None
    for pr in recent or []:
        k = _reaction_key(getattr(pr, "reaction", None))
        pid = getattr(getattr(pr, "peer_id", None), "user_id", None)
        if k and pid:
            reactors.setdefault(k, set()).add(int(pid))
    for rc in getattr(reactions, "results", None) or []:
        if getattr(rc, "count", 0) <= 0:
            continue
        k = _reaction_key(getattr(rc, "reaction", None))
        if not k:
            continue
        agg.add(k)
        s = reactors.setdefault(k, set())
        if getattr(rc, "chosen_order", None) is not None:
            s.add(int(acct_id))
        if has_recent and rc.count > len(s):
            s.add(int(peer_id))
    return agg, reactors


def _parse_group_reactors(reactions, acct_id):
    """群消息反应 -> (agg, reactors):reactors[key]=set(点赞人 user_id)。
    依据 recent_reactions 的 peer_id + chosen_order(本账号是否贴过);
    群里点赞人可能很多,不做 count 推断(推不出是谁)。识别不到的 key
    不进 reactors,调用方回退聚合差集,不误判。"""
    agg = set()
    reactors = {}
    if reactions is None:
        return agg, reactors
    for pr in getattr(reactions, "recent_reactions", None) or []:
        k = _reaction_key(getattr(pr, "reaction", None))
        pid = getattr(getattr(pr, "peer_id", None), "user_id", None)
        if k and pid:
            reactors.setdefault(k, set()).add(int(pid))
    for rc in getattr(reactions, "results", None) or []:
        if getattr(rc, "count", 0) <= 0:
            continue
        k = _reaction_key(getattr(rc, "reaction", None))
        if not k:
            continue
        agg.add(k)
        if getattr(rc, "chosen_order", None) is not None:
            reactors.setdefault(k, set()).add(int(acct_id))
    return agg, reactors


def _slots_union(side, msg_id):
    """某条消息上脚本经各账号(含机器人代贴)贴过的表情并集(reaction_mine
    的口径)。机器人贴的必须算进去,否则话题侧会把机器人代贴的反应当成
    用户 点的再同步回私聊。"""
    out = set()
    for tag in list((getattr(C, "accounts", {}) or {}).keys()) + ["bot"]:
        out |= reaction_slots.get((tag, side, int(msg_id)), set())
    return out


def _reactions_to_tl(keys):
    out = []
    for k in sorted(keys, key=lambda x: (x[0], str(x[1]))):
        if k[0] == "e":
            out.append(ReactionEmoji(emoticon=k[1]))
        elif k[0] == "c":
            out.append(ReactionCustomEmoji(document_id=int(k[1])))
    return out


async def _apply_reaction(acct, peer, msg_id, keys, side, via=None):
    """把贴表情设成 keys(空集=全部取消)。实际发送用 via 账号的 client
    (默认 acct 自己):私聊里对方贴的反应镜像到副本时一律由机器人代贴
    (via=BOT_APPLIER,2026-12-05 用户 定案:自有账号也按陌生人处理)。
    先乐观更新 reaction_slots 防自己触发的更新回环,失败再还原;
    reaction_mine 按(处理账号 acct, side, msg_id)记各账号已贴的并集。
    非 Premium 账号每条消息只能贴 1 种表情(reactions_uniq_max=1,
    2026-12-05 实测 ReactionsTooManyError):聚合集 >1 时退化为只贴
    排序第一种,至少同步上一种;按实际贴上的那一种记。"""
    applier = via if via is not None else acct
    skey = (applier.tag, side, int(msg_id))
    old = reaction_slots.get(skey, set())
    reaction_slots[skey] = set(keys)

    def _sync_mine():
        reaction_mine[(acct.tag, side, int(msg_id))] = _slots_union(side, msg_id)

    _sync_mine()
    try:
        if keys:
            await applier.client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=_reactions_to_tl(keys)))
        else:
            await applier.client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=None))
        C.log(f"反应同步 acct={acct.tag} via={applier.tag} {side} msg={msg_id} -> {sorted(keys)}")
    except ReactionsTooManyError:
        if len(keys) <= 1:
            reaction_slots[skey] = old
            _sync_mine()
            C.log(f"反应同步失败 acct={acct.tag} via={applier.tag} {side} msg={msg_id}: ReactionsTooManyError(单表情仍超限)")
            return
        one = {sorted(keys, key=lambda x: (x[0], str(x[1])))[0]}
        try:
            await applier.client(SendReactionRequest(
                peer=peer, msg_id=int(msg_id), reaction=_reactions_to_tl(one)))
            reaction_slots[skey] = set(one)
            _sync_mine()
            C.log(f"反应同步(退化单表情) acct={acct.tag} via={applier.tag} {side} msg={msg_id} -> {sorted(one)}")
        except Exception as e:
            reaction_slots[skey] = old
            _sync_mine()
            C.log(f"反应同步失败 acct={acct.tag} via={applier.tag} {side} msg={msg_id}: {e!r}")
    except Exception as e:
        reaction_slots[skey] = old
        _sync_mine()
        C.log(f"反应同步失败 acct={acct.tag} via={applier.tag} {side} msg={msg_id}: {e!r}")


async def _edit_dm_text(acct, user_id, dm_id, new_text, entities=None):
    # MessageNotModifiedError 是良性的:多半是反应变化触发的编辑事件、
    # 文本没变,不算失败、不打日志(2026-12-05 反应同步修复时一并处理)。
    try:
        await acct.client.edit_message(
            user_id, dm_id, text=new_text, formatting_entities=entities or None)
    except MessageNotModifiedError:
        return
    except Exception:
        try:
            await acct.client.edit_message(user_id, dm_id, text=new_text)
        except MessageNotModifiedError:
            return


async def _edit_copy_text(group_id, msg_id, new_text, entities=None):
    try:
        await C.bot_client.edit_message(
            int(group_id), int(msg_id), text=new_text,
            formatting_entities=entities or None)
    except MessageNotModifiedError:
        return
    except Exception:
        try:
            await C.bot_client.edit_message(int(group_id), int(msg_id), text=new_text)
        except MessageNotModifiedError:
            return


async def on_bot_edited(event):
    """机器人侧看到用户在话题里编辑了自己发过的消息 -> 同步编辑对方私聊里的对应消息,
    并同步另一侧的副本(三向同步)。只注册在 bot 侧(userbot 侧也会收到
    同一条编辑,注册两边会重复执行)。bot 自己编辑的副本 sender 是 bot,
    不在 ME_IDS 里,不会回环。"""
    msg = event.message
    gid = int(getattr(event, "chat_id", 0) or 0)
    if gid not in _known_group_ids():
        return
    # 注意:这里不能做反应同步——Telegram 不给 bot 账号下发消息的 reactions
    # (2026-12-05 实测 bot 视角 msg.reactions 恒为 None),话题侧反应同步
    # 走 userbot 的 on_user_edited_reaction 群分支。
    sender = await event.get_sender()
    if sender is None or sender.id not in C.ME_IDS:
        return  # 只处理用户自己的编辑(bot 自己的/别人的不动)
    if is_replay(msg):
        return
    rt = getattr(msg, "reply_to", None)
    topic_id = getattr(rt, "reply_to_top_id", None) if rt else None
    if not topic_id:
        topic_id = (getattr(msg, "reply_to_msg_id", None)
                    if getattr(rt, "forum_topic", False) else None)
    if not topic_id:
        return
    if (gid, msg.id) in C.skip_bot_relay:
        C.skip_bot_relay.discard((gid, msg.id))
        return  # 服务自己发进话题/自己编辑的消息不参与同步(消费掉登记,防误伤后续真编辑)
    acct, pair, mirror = _sync_pair_by_topic(gid, msg.id)
    if not pair or pair[0] != "out":
        return  # 没映射(启动前发的),或对方发来的副本(不替对方改他原消息)
    _owner_acct, user_id, _m = _topic_owner(gid, topic_id)
    if user_id is None or pair[1] != user_id:
        return
    dm_id = pair[2]
    try:
        new_text = getattr(msg, "text", None) or ""
        media = getattr(msg, "media", None)
        if isinstance(media, MessageMediaWebPage):
            media = None
        if media and not new_text:
            return  # 媒体消息只改了图/清了说明,没法同步
        if not new_text:
            return
        entities = getattr(msg, "entities", None) or None
        await _edit_dm_text(acct, user_id, dm_id, new_text, entities)
        # 另一侧副本一起改。镜像侧副本是机器人发的「📤 我:」副本,bot 改;
        # 自己群侧副本(2026-12-05 起)是 userbot 直发的纯内容,bot 改不了,
        # 用 acct.client 改(改前登记 skip_bot_relay,防这次编辑被当成
        # 用户 的新编辑再同步一遍);改失败(历史机器人副本)退回 bot 改。
        sib = _sibling_copy(acct, user_id, dm_id, mirror)
        if sib:
            sib_gid = int(acct.group_id) if mirror else _main_group_id()
            try:
                if mirror:
                    C.skip_bot_relay.add((sib_gid, sib))
                    try:
                        await acct.client.edit_message(
                            sib_gid, sib, text=new_text,
                            formatting_entities=entities or None)
                    except Exception:
                        try:
                            await acct.client.edit_message(
                                sib_gid, sib, text=new_text)
                        except Exception:
                            C.skip_bot_relay.discard((sib_gid, sib))
                            await _edit_copy_text(
                                sib_gid, sib, f"📤 我:{new_text}", entities)
                else:
                    await _edit_copy_text(
                        sib_gid, sib, f"📤 我:{new_text}", entities)
            except Exception as e:
                C.log(f"编辑同步另一侧副本失败 group={sib_gid} msg={sib}: {e!r}")
        C.log(f"编辑已同步 topic={topic_id} msg={msg.id} -> user={user_id} dm={dm_id}")
    except Exception as e:
        C.log(f"编辑同步失败 topic={topic_id} msg={msg.id}: {e!r}")


async def on_user_edited(event, acct=None):
    """对方在私聊里编辑了消息 -> 同步编辑各群里的对应副本(机器人发的,用 bot 改)。
    自己群和 The Lobby 镜像副本都改(三向同步)。"""
    acct = _acct_or_main(acct)
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None or getattr(sender, "bot", False):
        return
    if is_replay(event.message):
        return
    copies = _copies_of(acct, sender.id, event.message.id)
    if not copies:
        return
    try:
        new_text = getattr(event.message, "text", None) or ""
        media = getattr(event.message, "media", None)
        if isinstance(media, MessageMediaWebPage):
            media = None
        if media and not new_text:
            return
        if not new_text and not media:
            return
        entities = None if media else (getattr(event.message, "entities", None) or None)
        for gid, topic_msg_id, _mirror in copies:
            try:
                await _edit_copy_text(gid, topic_msg_id, new_text, entities)
            except Exception as e:
                C.log(f"对方编辑同步副本失败 group={gid} msg={topic_msg_id}: {e!r}")
        C.log(f"对方编辑已同步 user={sender.id} dm={event.message.id} -> {len(copies)} 个副本")
    except Exception as e:
        C.log(f"对方编辑同步失败 user={sender.id} dm={event.message.id}: {e!r}")


async def on_bot_deleted(event):
    """群里删除同步:只注册在 bot 侧(userbot 侧也会收到同一条删除,注册两边会重复执行)。
    用户删自己发的消息 -> 删对方私聊里的对应消息,并删另一侧副本(三向同步);
    删的是对方发来的副本时只清本侧映射,不删对方原消息、不动另一侧副本。"""
    chat_id = getattr(event, "chat_id", None)
    if chat_id is None or int(chat_id) not in _known_group_ids():
        return
    gid = int(chat_id)
    deleted = list(getattr(event, "deleted_ids", []) or [])
    if not deleted:
        return
    changed = False
    # 话题被删时,删除事件里带话题创建消息的 ID(2026-12-05 实测:
    # MessageDeleted ids 含 topic_id 本身)。命中已知话题就失效映射,
    # 否则 ensure_topic 的已验证快路径会一直往死话题发、消息落进 General。
    for mid in deleted:
        oacct, ouid, omirror = _topic_owner(gid, mid)
        if oacct is not None and ouid is not None:
            _invalidate_topic(oacct, omirror, ouid, reason="(话题被删)")
            changed = True
        gacct = C.main_acct if gid == _main_group_id() else _acct_by_group(gid)
        if gacct is not None and getattr(gacct, "spam_topic", None) is not None \
                and int(gacct.spam_topic) == int(mid):
            gacct.spam_topic = None
            try:
                C.state["accounts"][gacct.tag]["spam_topic"] = None
            except Exception:
                pass
            C.log(f"垃圾话题被删 group={gid} acct={gacct.tag},下次需要时重建")
            changed = True
    for mid in deleted:
        acct, pair, mirror = _sync_pair_by_topic(gid, mid)
        if not pair:
            continue
        if pair[0] == "out":
            try:
                await acct.client.delete_messages(pair[1], pair[2])
                C.log(f"删除已同步 topic msg={mid} -> user={pair[1]} dm={pair[2]}")
            except Exception as e:
                C.log(f"删除同步失败 topic msg={mid}: {e!r}")
            sib = _sibling_copy(acct, pair[1], pair[2], mirror)
            if sib:
                sib_gid = int(acct.group_id) if mirror else _main_group_id()
                try:
                    if mirror:
                        # 自己群侧副本是 userbot 直发的(2026-12-05 起):
                        # 发送者本人删最稳,失败再退机器人管理员删(历史副本)。
                        try:
                            await acct.client.delete_messages(sib_gid, [sib])
                        except Exception:
                            await C.bot_client.delete_messages(sib_gid, [sib])
                    else:
                        await C.bot_client.delete_messages(sib_gid, [sib])
                except Exception as e:
                    C.log(f"删除同步另一侧副本失败 group={sib_gid} msg={sib}: {e!r}")
                _forget_sync_pair(topic_msg_id=sib, acct=acct, mirror=not mirror, save=False)
        # "in" 的只清本侧映射,不删对方原消息
        _forget_sync_pair(topic_msg_id=mid, acct=acct, mirror=mirror, save=False)
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)


RECALL_MARK = "（对方已撤回）"


async def _mark_recalled(acct, user_id, dm_msg_id, gid, topic_msg_id, mirror):
    """防撤回标记:话题副本保留,标成「对方已撤回」。
    文字副本(机器人发的)编辑追加标记(原 entities 偏移不变,格式保留);
    媒体无文字/编辑失败时在话题里发一条提示兜底。两侧副本各标各的。"""
    marked = False
    msg = None
    try:
        msg = await C.bot_client.get_messages(int(gid), ids=int(topic_msg_id))
    except Exception as e:
        C.log(f"防撤回取副本失败 user={user_id} dm={dm_msg_id} group={gid}: {e!r}")
    text = (getattr(msg, "text", None) or "") if msg is not None else ""
    if text:
        if text.rstrip().endswith(RECALL_MARK):
            marked = True  # 已有标记,不重复追加(重复事件兜底)
        else:
            try:
                await _edit_copy_text(gid, topic_msg_id, text + "\n" + RECALL_MARK,
                                      getattr(msg, "entities", None) or None)
                marked = True
            except Exception as e:
                C.log(f"防撤回编辑副本失败 user={user_id} dm={dm_msg_id} group={gid}: {e!r}")
    if not marked:
        topic_id = _side_maps(acct, mirror)[0].get(str(user_id))
        try:
            notice = await C.bot_client.send_message(
                int(gid), "⚠️ 对方撤回了一条消息",
                reply_to=int(topic_id) if topic_id and int(topic_id) != 1 else None)
            if mirror and topic_id and int(topic_id) != 1 \
                    and notice is not None and getattr(notice, "id", None):
                _schedule_mirror_read(topic_id, notice.id)
        except Exception as e:
            C.log(f"防撤回提示发送失败 user={user_id} dm={dm_msg_id} group={gid}: {e!r}")
    C.log(f"防撤回:保留副本 user={user_id} dm={dm_msg_id} -> group={gid} msg={topic_msg_id}")


async def on_user_deleted(event, acct=None):
    """私聊删除同步:只注册在 userbot 侧(bot 不在私聊里)。
    对方删自己的消息 -> 删话题里的对应副本;
    防撤回开启(relay.json anti_recall=true)时改为保留副本并标记「对方已撤回」。
    对方删的是我发给他的消息时,话题里那条留着(自己的发送记录不替对方擦)。
    群里的删除事件 userbot 侧也会收到,这里直接忽略(归 bot 侧处理)。
    私聊删除事件不带 chat 信息,靠映射反查:一个私聊消息号同时对应多个人时无法定位,直接跳过。
    防撤回的映射处理:标记后照样清同步映射——①重复删除事件再来时查不到副本,
    不会重复标记;②私聊原消息已不存在,后续编辑/已读/表情同步对它无意义。
    引用回复走 fwd_map/sent_map(与同步映射独立),不受影响。"""
    acct = _acct_or_main(acct)
    chat_id = getattr(event, "chat_id", None)
    if chat_id is not None:
        return
    deleted = list(getattr(event, "deleted_ids", []) or [])
    if not deleted:
        return
    changed = False
    for mid in deleted:
        users = acct.sync_index.get(int(mid), set())
        if len(users) != 1:
            if len(users) > 1:
                C.log(f"私聊删除无法定位:消息号 {mid} 同时对应 {len(users)} 个人,跳过")
            continue
        user_id = next(iter(users))
        copies = _copies_of(acct, user_id, mid)
        if not copies:
            continue  # 对方删的是我发给他的消息,话题里那条留着不动
        for gid, topic_msg_id, mirror in copies:
            if getattr(C, "anti_recall", False):
                await _mark_recalled(acct, user_id, mid, gid, topic_msg_id, mirror)
            else:
                try:
                    await acct.client.delete_messages(gid, topic_msg_id)
                    C.log(f"对方删除已同步 user={user_id} dm={mid} -> group={gid} msg={topic_msg_id}")
                except Exception as e:
                    C.log(f"对方删除同步失败 user={user_id} dm={mid} group={gid}: {e!r}")
            _forget_sync_pair(user_id=user_id, dm_msg_id=mid, acct=acct,
                              mirror=mirror, save=False)
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)


async def on_user_read(event, acct=None):
    """对方已读私聊 -> 把话题里对应的消息标为已读,你的话题消息变双勾。
    只注册在 userbot 侧(私聊是 userbot 的会话)。只处理私聊;群里的已读事件不处理。
    靠映射找已读到的最远一条话题消息,按话题标已读(见 _mark_topic_read)。
    只有本次启动后发出的消息才有映射,旧消息已读了也同步不了。"""
    acct = _acct_or_main(acct)
    if getattr(event, "contents", False):
        return  # 内容已读(语音播放等),不是消息已读
    if not event.is_private:
        return
    user_id = event.chat_id
    if not user_id or user_id == acct.me_id:
        return
    max_dm = event.max_id
    if not max_dm:
        return
    topic_id = acct.topics.get(str(user_id))
    if not topic_id:
        return
    max_topic = 0
    for tmid, pair in acct.sync_map.items():
        if pair[0] == "out" and pair[1] == user_id and pair[2] <= max_dm:
            max_topic = max(max_topic, int(tmid))
    if max_topic:
        await _mark_topic_read(user_id, topic_id, max_topic, acct, int(acct.group_id))
    # 镜像话题里也标已读
    mtopic_id = getattr(acct, "mirror_topics", {}).get(str(user_id))
    if mtopic_id:
        max_mtopic = 0
        for tmid, pair in getattr(acct, "mirror_sync_map", {}).items():
            if pair[0] == "out" and pair[1] == user_id and pair[2] <= max_dm:
                max_mtopic = max(max_mtopic, int(tmid))
        if max_mtopic:
            await _mark_topic_read(user_id, mtopic_id, max_mtopic, acct, _main_group_id())


async def _dm_reaction_sync(acct, user_id, dm_msg_id, agg, reactors=None):
    """私聊侧反应聚合 agg -> 同步到各群副本(自己群 + 镜像侧)。
    按点赞人分开贴(2026-12-05 用户 定案):reactors 给出每个表情是谁
    贴的;本账号自己贴的由本账号贴到副本;对方贴的——无论外人还是另
    一个自有账号——一律由机器人代贴到副本(按点赞人 client 贴要求点
    赞人在群里,应用范围太小,统一按陌生人处理;本人账号代贴会和自
    己点的混淆),取消同理;识别不到点赞人的回退本地账号贴,不误判。
    每份副本按 reaction_slots 逐账号比对,已一致的不重复贴(防回环)。"""
    copies = _copies_of(acct, user_id, dm_msg_id)
    if not copies:
        # "out" 方向的副本不在 sync_rev 里,按 sync_map 扫一遍兜底
        for tmid, pair in list(acct.sync_map.items()):
            if int(pair[1]) == int(user_id) and int(pair[2]) == int(dm_msg_id):
                copies = [(int(acct.group_id), int(tmid), False)]
                break
    if not copies:
        return
    acct_keys, peer_keys, unknown_keys = set(), set(), set()
    for k in agg:
        rs = (reactors or {}).get(k, set())
        if not rs:
            unknown_keys.add(k)
            continue
        if int(acct.me_id) in rs:
            acct_keys.add(k)
        if int(user_id) in rs:
            peer_keys.add(k)
    # 对方贴的一律机器人代贴(自有账号也一样);本账号贴的、识别不到
    # 点赞人的由本账号贴。
    slots = [(acct, acct_keys | unknown_keys), (BOT_APPLIER, peer_keys)]
    for gid, topic_msg_id, mirror in copies:
        side = "m" if mirror else "t"
        for applier, target in slots:
            if target == reaction_slots.get((applier.tag, side, int(topic_msg_id)), set()):
                continue
            await _apply_reaction(acct, gid, topic_msg_id, target, side, via=applier)


async def _topic_reaction_sync(acct, mirror, topic_msg_id, user_id, dm_msg_id, agg, reactors=None):
    """话题侧反应聚合 agg -> 同步到私聊 + 另一侧副本(三向同步)。
    "你贴的"判定:聚合减脚本已贴并集(旧口径)之外,再按点赞人补一刀
    (2026-12-05 用户 实测 bug):副本上已有机器人代贴的同款表情时,
    用户 再点同一个,聚合集不变、差集为 ∅ 会把他的反应吞掉——
    reactors 里有自有账号、且不是脚本经该账号贴的,就算 用户 手点的。"""
    side = "m" if mirror else "t"
    mine = reaction_mine.get((acct.tag, side, int(topic_msg_id)), set())
    other = agg - mine  # 你贴的(聚合口径)
    if reactors:
        me_ids = {int(x) for x in (getattr(C, "ME_IDS", None) or set())}
        # 每个表情在副本上由脚本经哪些账号贴过(按 user_id 记)
        applier_ids = {}
        for tag, a in (getattr(C, "accounts", {}) or {}).items():
            mid = getattr(a, "me_id", None)
            if not mid:
                continue
            for k in reaction_slots.get((tag, side, int(topic_msg_id)), set()):
                applier_ids.setdefault(k, set()).add(int(mid))
        bot_id = getattr(C, "BOT_ID", None)
        if bot_id:
            for k in reaction_slots.get(("bot", side, int(topic_msg_id)), set()):
                applier_ids.setdefault(k, set()).add(int(bot_id))
        for k in agg:
            rs = reactors.get(k, set())
            if (rs & me_ids) - applier_ids.get(k, set()):
                other.add(k)
    if other != reaction_mine.get((acct.tag, "d", int(dm_msg_id)), set()):
        await _apply_reaction(acct, user_id, dm_msg_id, other, "d")
    sib = _sibling_copy(acct, user_id, dm_msg_id, mirror)
    if sib:
        sib_side = "t" if mirror else "m"
        sib_gid = int(acct.group_id) if mirror else _main_group_id()
        if other != reaction_mine.get((acct.tag, sib_side, sib), set()):
            await _apply_reaction(acct, sib_gid, sib, other, sib_side)


async def on_user_reaction(event, acct=None):
    """贴表情同步:双击消息贴的表情(❤️👍等)在话题和私聊之间双向同步。
    更新给的是聚合计数,先减掉本账号自己贴过的(reaction_mine),剩下的就是
    对方贴的,再原样贴到对面;两边最终收敛成所有表情的并集,删除同理。
    只注册在 userbot 侧(userbot 同时在群和私聊里)。只有本次启动后发出
    的消息才有映射,旧消息贴表情同步不了。
    多账号时各 userbot 都在群里、都会收到话题反应更新:只有话题属主
    账号的 sync_map 里有这条映射,另一账号查不到自然跳过,不会重复同步。
    私聊侧靠 recent_reactions + chosen_order 识别点赞人(2026-12-05):
    本账号贴的由本账号镜像到副本,对方贴的(自有账号也一样)由机器人
    代贴;话题侧在话题里用非属主账号贴的仍按属主账号同步到私聊,
    属已知边缘情况。
    ⚠️ 2026-12-05 实测:Telegram 给 userbot 的反应变化实际走编辑更新
    (UpdateEditMessage/UpdateEditChannelMessage,完整消息带 reactions),
    UpdateMessageReactions 在本部署从未到达——真正生效的是编辑事件路径
    (on_user_edited_reaction / on_bot_edited 里的反应块);这里保留 Raw
    监听作兜底,两条路径靠 reaction_mine 收敛、不会重复贴。"""
    acct = _acct_or_main(acct)
    update = event
    if not isinstance(update, UpdateMessageReactions):
        return
    peer = update.peer
    msg_id = int(update.msg_id)
    results = update.reactions.results if getattr(update, "reactions", None) else []
    agg = _reaction_keys_from_results(results)

    def _channel_of(group_id):
        return abs(group_id) - 1000000000000 if group_id and group_id < -1000000000000 else None

    # 话题里的反应 -> 同步到私聊 + 另一侧副本(三向同步)
    if isinstance(peer, PeerChannel):
        own_ch = _channel_of(int(acct.group_id))
        main_ch = _channel_of(_main_group_id())
        ch = int(peer.channel_id)
        if ch == own_ch:
            mirror = False
        elif ch == main_ch and acct is not C.main_acct:
            mirror = True
        else:
            return
        top_msg_id = getattr(update, "top_msg_id", None)
        if not top_msg_id:
            return  # 不在话题里(主群),没有映射
        _t, _ti, _fm, _sm, sync_map, _sr, _si, _vt = _side_maps(acct, mirror)
        pair = sync_map.get(str(msg_id))
        if not pair:
            return
        _gagg, greactors = _parse_group_reactors(
            getattr(update, "reactions", None), acct.me_id)
        await _topic_reaction_sync(
            acct, mirror, msg_id, int(pair[1]), int(pair[2]), _gagg, greactors)
        return
    # 私聊里的反应 -> 同步到各群副本
    if isinstance(peer, PeerUser):
        user_id = int(peer.user_id)
        if not user_id or user_id == acct.me_id:
            return
        _agg, reactors = _parse_dm_reactors(
            getattr(update, "reactions", None), acct.me_id, user_id)
        await _dm_reaction_sync(acct, user_id, msg_id, _agg, reactors)
        return


async def on_user_edited_reaction(event, acct=None):
    """消息被「编辑」时顺带同步反应(2026-12-05 修复),私聊和群话题都走这里。
    Telegram 给 userbot 的反应变化走编辑更新(UpdateEditMessage /
    UpdateEditChannelMessage,完整消息带 reactions 字段),不走
    UpdateMessageReactions——只听 Raw 的旧实现在本部署从未触发
    (用户 实测:私聊贴 👍 后小号群副本没同步)。
    群侧必须用 userbot:Telegram 不给 bot 账号下发 reactions(bot 视角
    msg.reactions 恒为 None,实测),bot 侧编辑 handler 看不到反应。
    这里不设 incoming 过滤:对方给本账号发出的消息贴表情时,编辑事件
    的消息是 out 方向,incoming=True 的文本编辑 handler 收不到。
    文本编辑事件也会进来,agg 没变时靠 reaction_mine 比较直接跳过。
    群侧各 userbot 都会收到同一条编辑:只让话题属主账号处理
    (pair 反查的 acct 与本 handler 的 acct 一致才动),不会重复贴。"""
    acct = _acct_or_main(acct)
    msg = event.message
    if event.is_private:
        user_id = int(getattr(event, "chat_id", 0) or 0)
        if not user_id or user_id == acct.me_id or user_id == C.BOT_ID:
            return
        sender = await event.get_sender()
        if sender is not None and getattr(sender, "bot", False):
            return
        _agg, reactors = _parse_dm_reactors(
            getattr(msg, "reactions", None), acct.me_id, user_id)
        await _dm_reaction_sync(acct, user_id, int(msg.id), _agg, reactors)
        return
    if getattr(event, "is_group", False):
        gid = int(getattr(event, "chat_id", 0) or 0)
        if gid not in _known_group_ids():
            return
        pacct, pair, mirror = _sync_pair_by_topic(gid, msg.id)
        if not pair or pacct is not acct:
            return
        _gagg, greactors = _parse_group_reactors(
            getattr(msg, "reactions", None), acct.me_id)
        await _topic_reaction_sync(
            acct, mirror, msg.id, int(pair[1]), int(pair[2]), _gagg, greactors)


# ---------- 陌生人私聊 -> 话题(机器人发) ----------

def _is_thread_not_found(e):
    """发送进已删话题的另一种形态:直接抛 MESSAGE_THREAD_NOT_FOUND
    (与静默落 General 并存,2026-12-09 合并兜底)。"""
    s = f"{type(e).__name__} {e}".lower()
    return "message_thread_not_found" in s or "message thread not found" in s \
        or "thread not found" in s


async def _rebuild_topic(sender, acct, mirror, reason=""):
    _invalidate_topic(acct, mirror, sender.id, reason=reason)
    return await ensure_topic(sender, acct, mirror=mirror)


async def _handle_bad_landing(sender, acct, mirror, gid, sent):
    """发送落点不对(话题被删、消息静默落进 General,2026-12-05 实测):
    删掉落错的副本(尽力),失效映射并重建话题,返回新 topic_id。
    删除事件失效是主防线,这里是事件漏掉时的兜底。"""
    C.log(f"话题落点异常 user={sender.id} group={gid} sent={getattr(sent, 'id', None)},"
          f"话题可能已被删,失效映射并重建")
    try:
        await C.bot_client.delete_messages(gid, [sent.id])
    except Exception:
        pass
    return await _rebuild_topic(sender, acct, mirror, reason="(落点校验发现话题已删)")


async def post_inbound(sender, msg, topic_id, acct=None, mirror=False):
    """对方私聊 -> 话题副本。mirror=False 发自己群,mirror=True 发 The Lobby 镜像话题。
    去重日志只在自己群侧写(镜像侧不写,避免补查去重重复计数)。
    发送后校验落点:话题被删时消息会静默落进 General(不报错),
    落点不对就失效映射、重建话题、重发一次(2026-12-05)。"""
    acct = _acct_or_main(acct)
    gid = _side_group(acct, mirror)
    _t, _ti, fwd_map, _sm, _sym, _sr, _si, _vt = _side_maps(acct, mirror)
    rt = getattr(msg, "reply_to", None)
    quote_dm = getattr(rt, "reply_to_msg_id", None) if rt else None
    anchor = resolve_anchor(quote_dm, acct, mirror)
    reply_to = anchor or topic_id
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    is_todo = media is not None and getattr(media, "todo", None) is not None
    sent = None
    if media is None or is_todo:
        text = message_text(msg) if is_todo else (msg.text or "")
        entities = None if is_todo else (msg.entities or None)

        async def _send_text(rt_id):
            try:
                return await C.bot_client.send_message(
                    gid, text, reply_to=rt_id, formatting_entities=entities
                )
            except Exception as e:
                if _is_thread_not_found(e):
                    raise
                return await C.bot_client.send_message(gid, text, reply_to=rt_id)

        try:
            sent = await _send_text(reply_to)
        except Exception as e:
            if not _is_thread_not_found(e):
                raise
            topic_id = await _rebuild_topic(
                sender, acct, mirror, reason="(发送报话题不存在)")
            sent = await _send_text(topic_id)
        if sent is not None and getattr(sent, "id", None) \
                and not _landed_in_topic(sent, topic_id):
            topic_id = await _handle_bad_landing(sender, acct, mirror, gid, sent)
            sent = await _send_text(topic_id)
    elif getattr(media, "poll", None) is not None or getattr(media, "dice", None) is not None \
            or getattr(media, "contact", None) is not None or getattr(media, "geo", None) is not None \
            or getattr(media, "venue", None) is not None:
        # 投票/骰子/联系人/位置等小众类型:机器人重发不了,userbot 直接原生转发(无引用框)
        async def _forward_native(tid):
            return await acct.client(
                ForwardMessagesRequest(
                    from_peer=sender.id,
                    id=[msg.id],
                    to_peer=gid,
                    top_msg_id=tid,
                    random_id=[random.getrandbits(63)],
                )
            )

        try:
            result = await _forward_native(topic_id)
        except Exception as e:
            if not _is_thread_not_found(e):
                raise
            topic_id = await _rebuild_topic(
                sender, acct, mirror, reason="(转发报话题不存在)")
            result = await _forward_native(topic_id)
        updates = getattr(result, "updates", [])
        if not isinstance(updates, list):
            updates = getattr(updates, "updates", [])
        for upd in updates:
            m = getattr(upd, "message", None)
            if m is not None and getattr(m, "id", None):
                sent = m
                C.skip_bot_relay.add((gid, m.id))
    else:
        # 常规媒体:转发到中转群(静默,已归档,不打扰)-> 机器人重发进话题 -> 删中转消息
        # 未配置中转群时回退旧方式:转发给机器人私聊中转(2026-11-26)
        # 中转群多账号共用:机器人按转发者身份把媒体放进对应账号的队列。
        handoff_peer = acct.handoff_peer if acct.handoff_peer is not None else acct.bot_peer
        async with acct.inbound_lock:
            await acct.client(
                ForwardMessagesRequest(
                    from_peer=sender.id,
                    id=[msg.id],
                    to_peer=handoff_peer,
                    random_id=[random.getrandbits(63)],
                    silent=True,
                )
            )
            bot_msg = await asyncio.wait_for(acct.inbound_q.get(), timeout=30)

            async def _send_media(rt_id):
                try:
                    return await C.bot_client.send_file(
                        gid,
                        bot_msg.media,
                        caption=bot_msg.text or None,
                        formatting_entities=bot_msg.entities or None,
                        reply_to=rt_id,
                    )
                except Exception as e:
                    if _is_thread_not_found(e):
                        raise
                    return await C.bot_client.send_file(
                        gid, bot_msg.media, caption=bot_msg.text or None, reply_to=rt_id
                    )

            try:
                sent = await _send_media(reply_to)
            except Exception as e:
                if not _is_thread_not_found(e):
                    raise
                topic_id = await _rebuild_topic(
                    sender, acct, mirror, reason="(发送报话题不存在)")
                sent = await _send_media(topic_id)
            if sent is not None and getattr(sent, "id", None) \
                    and not _landed_in_topic(sent, topic_id):
                topic_id = await _handle_bad_landing(sender, acct, mirror, gid, sent)
                sent = await _send_media(topic_id)
            try:
                await acct.client.delete_messages(handoff_peer, [bot_msg.id])
            except Exception:
                pass
    if sent is not None and getattr(sent, "id", None):
        fwd_map[str(sent.id)] = msg.id
        _cap(fwd_map)
        # 不再单独 save:_remember_sync_pair 的防抖落盘会一并写掉 fwd_map
        _remember_sync_pair(sent.id, sender.id, msg.id, "in", acct, mirror)
        if not mirror and getattr(C, "mark_read_on_forward", False):
            await _mark_dm_read(sender.id, msg.id, acct)
        if mirror:
            _schedule_mirror_read(topic_id, sent.id)
    if not mirror:
        suffix = "" if acct is C.main_acct else f" acct={acct.tag}"
        C.dedup_log(f"转发私聊 user={sender.id} -> topic={topic_id} msg={msg.id}{suffix}")
    C.log(f"已发{'镜像' if mirror else ''}话题 user={sender.id} topic={topic_id} msg={msg.id} acct={acct.tag}")


async def _mirror_inbound(sender, msg, acct):
    """把一条已进自己群的入站私聊镜像一份到 The Lobby;在用暂停时按配置排队或跳过。
    presence_pause 关时不看在用状态,全部镜像(2026-12-05 用户 改定案)。"""
    if not _mirror_enabled(acct):
        return
    if getattr(C, "presence_pause", False) and getattr(acct, "presence_active", False):
        if getattr(acct, "mirror_backfill", False):
            acct.mirror_pending.append((int(sender.id), int(msg.id)))
            C.log(f"镜像暂停中,排队待补 user={sender.id} msg={msg.id} acct={acct.tag}")
        else:
            C.log(f"镜像暂停中(本人在用),跳过 user={sender.id} msg={msg.id} acct={acct.tag}")
        return
    try:
        mtopic = await ensure_topic(sender, acct, mirror=True)
        await post_inbound(sender, msg, mtopic, acct, mirror=True)
    except Exception as e:
        C.log(f"镜像入站失败 user={sender.id} msg={msg.id} acct={acct.tag}: {e!r}")


# ---------- 用户 话题回复 -> 对方(userbot 发) ----------

async def _cross_post_outbound(msg, user_id, acct, from_mirror, dm_id):
    """把 用户 在一侧话题的回复同步一份到另一侧话题,保证两个群的对话都完整;
    副本记入另一侧映射,编辑/删除可三向同步。

    分方向(2026-12-05 用户 定案):
    - from_mirror=True(在大号群镜像话题回复):用小号 userbot 身份把内容
      直接发到小号自己群对应话题,纯内容、不带「📤 我:」前缀,看起来就是
      用户 自己在小号群回的。userbot 发的消息机器人会看到,必须登记
      skip_bot_relay 防机器人把它当新回复重复发私聊(防回环,见 on_bot_incoming)。
    - from_mirror=False(在小号自己群回复):维持机器人同步副本到大号群
      (带「📤 我:」),不变。"""
    if not _mirror_enabled(acct):
        return
    other_mirror = not from_mirror
    ogid = _side_group(acct, other_mirror)
    _t, _ti, _fm, sent_map, _sym, _sr, _si, _vt = _side_maps(acct, other_mirror)
    otopic = _t.get(str(user_id))
    if not otopic:
        return  # 另一侧还没话题(镜像未建),等对方下条消息时自然建
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    copy_msg = None
    if from_mirror:
        # 镜像侧回复 -> 自己群:userbot 直接发(纯内容,无前缀)。
        # 带引用时解析自己群侧锚点带上引用,解析不出就发进话题(纯发)。
        anchor = None
        if getattr(msg, "reply_to_msg_id", None):
            quote_dm = resolve_quote_dm(msg.reply_to_msg_id, acct, mirror=True)
            if quote_dm:
                anchor = resolve_anchor(quote_dm, acct, mirror=False)
        reply_to = int(anchor) if anchor else int(otopic)
        try:
            if media is None:
                text = msg.text or ""
                if not text:
                    return
                try:
                    copy_msg = await acct.client.send_message(
                        ogid, text, formatting_entities=msg.entities or None,
                        reply_to=reply_to)
                except Exception:
                    copy_msg = await acct.client.send_message(
                        ogid, text, reply_to=reply_to)
            else:
                src = None
                try:
                    src = await acct.client.get_messages(
                        _side_group(acct, from_mirror), ids=msg.id)
                except Exception:
                    src = None
                if src is not None and getattr(src, "media", None):
                    try:
                        copy_msg = await acct.client.send_file(
                            ogid, src.media,
                            caption=src.text or None,
                            formatting_entities=src.entities or None,
                            reply_to=reply_to)
                    except Exception:
                        copy_msg = await acct.client.send_file(
                            ogid, src.media, caption=src.text or None,
                            reply_to=reply_to)
        except Exception as e:
            C.log(f"回复跨群直发失败 user={user_id} group={ogid}: {e!r}")
            return
        if copy_msg is not None and getattr(copy_msg, "id", None):
            # 防回环:这条是 userbot 发的,机器人侧会看到(sender 是小号,
            # 在 ME_IDS 里),不登记就会被当成 用户 的新回复重复发私聊。
            # 发送一返回就同步登记(与发送之间无 await),机器人事件处理时
            # 必然已在集合里;on_bot_incoming 另有 sync_map 二道防线。
            C.skip_bot_relay.add((ogid, copy_msg.id))
    else:
        try:
            if media is None:
                copy_msg = await C.bot_client.send_message(
                    ogid, f"📤 我:{msg.text or ''}", reply_to=int(otopic))
            else:
                src = None
                try:
                    src = await C.bot_client.get_messages(
                        _side_group(acct, from_mirror), ids=msg.id)
                except Exception:
                    src = None
                if src is not None and getattr(src, "media", None):
                    copy_msg = await C.bot_client.send_file(
                        ogid, src.media,
                        caption=(f"📤 我:{src.text}" if src.text else "📤 我:[媒体]"),
                        reply_to=int(otopic))
        except Exception as e:
            C.log(f"回复跨群副本失败 user={user_id} group={ogid}: {e!r}")
            return
    if copy_msg is not None and getattr(copy_msg, "id", None) \
            and not _landed_in_topic(copy_msg, otopic):
        # 另一侧话题已被删、副本落进 General:删掉落错的副本并失效映射,
        # 下条入站消息会重建话题(这份副本不重发,私聊原消息已发出)
        C.log(f"跨群副本落点异常 user={user_id} group={ogid},失效另一侧话题映射")
        try:
            deleter = acct.client if from_mirror else C.bot_client
            await deleter.delete_messages(ogid, [copy_msg.id])
        except Exception:
            pass
        _invalidate_topic(acct, other_mirror, user_id, reason="(跨群副本落点校验发现话题已删)")
        return
    if copy_msg is not None and getattr(copy_msg, "id", None):
        sent_map[str(dm_id)] = copy_msg.id
        _cap(sent_map)
        _remember_sync_pair(copy_msg.id, user_id, dm_id, "out", acct, other_mirror)
        if other_mirror:
            _schedule_mirror_read(otopic, copy_msg.id)


async def send_outbound(msg, user_id, topic_id, acct=None, group_id=None):
    """话题回复 -> 对方私聊,用话题所属账号发送。group_id 是回复所在的群
    (自己群或 The Lobby 镜像话题),决定记哪侧映射;发完把回复同步一份
    到另一侧话题(镜像侧回复由 userbot 直发自己群,见 _cross_post_outbound)。"""
    acct = _acct_or_main(acct)
    gid = int(group_id) if group_id else int(acct.group_id)
    mirror = gid == _main_group_id() and acct is not C.main_acct
    _t, _ti, _fm, sent_map, _sym, _sr, _si, _vt = _side_maps(acct, mirror)
    quote_dm = resolve_quote_dm(msg.reply_to_msg_id, acct, mirror) if msg.reply_to_msg_id else None
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    sent_dm = None
    if media is None:
        text = msg.text or ""
        if not text:
            return
        try:
            sent_dm = await acct.client.send_message(
                user_id, text, formatting_entities=msg.entities or None, reply_to=quote_dm
            )
        except Exception:
            sent_dm = await acct.client.send_message(user_id, text)
    else:
        # 媒体:userbot 直接从话题取原图重发给对方,不经机器人私聊中转(2026-11-26);
        # 取不到时回退旧中转(机器人转发给 用户 账号 -> userbot 重发 -> 删中转消息)
        async with acct.outbound_lock:
            src = None
            try:
                src = await acct.client.get_messages(gid, ids=msg.id)
            except Exception:
                src = None
            if src is not None and getattr(src, "media", None):
                try:
                    sent_dm = await acct.client.send_file(
                        user_id,
                        src.media,
                        caption=src.text or None,
                        formatting_entities=src.entities or None,
                        reply_to=quote_dm,
                    )
                except Exception:
                    sent_dm = await acct.client.send_file(
                        user_id, src.media, caption=src.text or None
                    )
            else:
                await C.bot_client(
                    ForwardMessagesRequest(
                        from_peer=gid,
                        id=[msg.id],
                        to_peer=acct.me_id,
                        random_id=[random.getrandbits(63)],
                        silent=True,
                    )
                )
                my_msg = await asyncio.wait_for(acct.outbound_q.get(), timeout=30)
                try:
                    sent_dm = await acct.client.send_file(
                        user_id,
                        my_msg.media,
                        caption=my_msg.text or None,
                        formatting_entities=my_msg.entities or None,
                        reply_to=quote_dm,
                    )
                except Exception:
                    sent_dm = await acct.client.send_file(
                        user_id, my_msg.media, caption=my_msg.text or None
                    )
                try:
                    await acct.client.delete_messages(acct.bot_peer, [my_msg.id])
                except Exception:
                    pass
    if sent_dm is not None and getattr(sent_dm, "id", None):
        sent_map[str(sent_dm.id)] = msg.id
        _cap(sent_map)
        _remember_sync_pair(msg.id, user_id, sent_dm.id, "out", acct, mirror)
        # 记下脚本自己发出的私聊消息 ID,供在用检测区分「本人在其他设备发的」
        _rs = getattr(acct, "relay_sent_ids", None)
        if _rs is not None:
            _rs.add(int(sent_dm.id))
            if len(_rs) > 500:
                _rs.clear()
                _rs.add(int(sent_dm.id))
        await _cross_post_outbound(msg, user_id, acct, mirror, int(sent_dm.id))
    C.log(f"回复已发出 topic={topic_id} -> user={user_id} acct={acct.tag}")


async def handle_dm_command(msg, text, from_topic_id, acct=None, group_id=None):
    """/dm @用户名 [消息]:主动私聊陌生人(2026-11-29)。建话题+以本号发首条,回复自动进话题。
    多账号时 /dm 用主账号,/dm2、/dm3……按序号用其他账号(2026-12-05)。
    话题建在账号自己的群;提示发回指令所在的群。"""
    acct = _acct_or_main(acct)
    _idx = _acct_index(acct)
    cmd_name = "/dm" if _idx == 0 else f"/dm{_idx + 1}"
    note_gid = int(group_id) if group_id else int(acct.group_id)

    async def note(t, tid=None):
        target = tid or from_topic_id
        if target and int(target) != 1:
            sent_note = await C.bot_client.send_message(note_gid, t, reply_to=target)
        else:
            sent_note = await C.bot_client.send_message(note_gid, t)

    rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not rest:
        await note(f"用法:{cmd_name} @用户名 你想说的话(只发 {cmd_name} @用户名 则先建话题)")
        return
    parts = rest.split(None, 1)
    target = parts[0]
    body = parts[1].strip() if len(parts) > 1 else ""
    try:
        if target.lstrip("@").isdigit():
            entity = await acct.client.get_entity(int(target.lstrip("@")))
        else:
            entity = await acct.client.get_entity(target)
    except Exception as e:
        await note(f"⚠️ 找不到这个人:{target}({e})")
        return
    if entity is None or getattr(entity, "bot", False):
        await note("⚠️ 对方是机器人或无法识别,没法私聊")
        return
    if entity.id in C.ME_IDS:
        await note("⚠️ 不能给自己发")
        return
    if str(entity.id) in acct.blocked:
        await note(f"⚠️ {display_name(entity)} 在拉黑名单里,先 /unblock {entity.id} 再发")
        return
    is_new_topic = str(entity.id) not in acct.topics
    try:
        topic_id = await ensure_topic(entity, acct)
    except Exception as e:
        await note(f"⚠️ 建话题失败:{e}")
        return
    if is_new_topic and is_contact_user(entity):
        await backfill_history(entity, topic_id, acct)
    if not body:
        await note(f"✅ 已建好 {display_name(entity)} 的话题,去里面打字就能聊了")
        return
    try:
        sent = await acct.client.send_message(entity.id, body)
    except Exception as e:
        await note(f"⚠️ 发送失败:{e}")
        return
    try:
        copy_msg = await C.bot_client.send_message(
            int(acct.group_id), f"📤 我:{body}", reply_to=topic_id)
        if getattr(sent, "id", None):
            acct.sent_map[str(sent.id)] = copy_msg.id
            _cap(acct.sent_map)
            _save_state_soon()
            _rs = getattr(acct, "relay_sent_ids", None)
            if _rs is not None:
                _rs.add(int(sent.id))
            # 镜像话题也建好并同步一份(对方回复进来时两边都有)
            if _mirror_applies(acct):
                try:
                    mtopic = await ensure_topic(entity, acct, mirror=True)
                    mcopy = await C.bot_client.send_message(
                        _main_group_id(), f"📤 我:{body}", reply_to=mtopic)
                    if getattr(mcopy, "id", None):
                        acct.mirror_sent_map[str(sent.id)] = mcopy.id
                        _cap(acct.mirror_sent_map)
                        _remember_sync_pair(mcopy.id, entity.id, sent.id, "out", acct, True)
                except Exception as e:
                    C.log(f"/dm 镜像副本失败 user={entity.id}: {e!r}")
    except Exception:
        pass
    _mark_initiated(acct, entity.id)
    C.log(f"主动私聊 user={entity.id} topic={topic_id} msg={getattr(sent, 'id', '?')} acct={acct.tag}")
    await note(f"✅ 已发给 {display_name(entity)},去他的话题里继续聊")



async def backfill_history(entity, topic_id, acct=None, limit=50, exclude_id=None):
    """联系人首次建话题时补历史:最近 limit 条私聊按时间顺序补进话题(双向,2026-11-29)。"""
    acct = _acct_or_main(acct)
    forwarded = set(acct.fwd_map.values())
    msgs = []
    async for m in acct.client.iter_messages(entity, limit=limit):
        if getattr(m, "action", None) is not None:
            continue
        if exclude_id is not None and m.id == exclude_id:
            continue
        if not m.out and m.id in forwarded:
            continue
        msgs.append(m)
    count = 0
    mtopic_id = None
    for m in reversed(msgs):
        try:
            if m.out:
                text = (m.text or "").strip()
                if not text:
                    text = "[媒体消息]"
                copy_msg = await C.bot_client.send_message(
                    int(acct.group_id), f"📤 我:{text}", reply_to=topic_id
                )
                acct.sent_map[str(m.id)] = copy_msg.id
                _cap(acct.sent_map)
                if _mirror_applies(acct):
                    if mtopic_id is None:
                        mtopic_id = await ensure_topic(entity, acct, mirror=True)
                    mcopy = await C.bot_client.send_message(
                        _main_group_id(), f"📤 我:{text}", reply_to=mtopic_id
                    )
                    acct.mirror_sent_map[str(m.id)] = mcopy.id
                    _cap(acct.mirror_sent_map)
            else:
                await post_inbound(entity, m, topic_id, acct)
                await _mirror_inbound(entity, m, acct)
            count += 1
            await asyncio.sleep(0.3)
        except Exception as e:
            C.log(f"补历史失败 user={entity.id} msg={m.id}: {e!r}")
    if count:
        C.save_json(C.STATE_PATH, C.state)
    C.log(f"联系人补历史 user={entity.id} topic={topic_id} 补发 {count} 条")
    return count


async def execute_command(cmd, arg, user_id, topic_id, acct=None, group_id=None):
    """话题内命令。acct 为话题所属账号;/blocklist 与带 ID 的 /unblock
    跨账号处理(名单按账号标注,解封对所在账号都解)。提示发回指令所在的群。"""
    acct = _acct_or_main(acct)
    gid = int(group_id) if group_id else int(acct.group_id)

    async def note(text):
        return await C.bot_client.send_message(gid, text, reply_to=topic_id)

    if cmd == "/blocklist":
        if not any(a.blocked for a in C.accounts.values()):
            await note("🚫 拉黑名单是空的")
        else:
            lines = ["🚫 拉黑名单:"]
            for a in C.accounts.values():
                for uid, info in a.blocked.items():
                    lines.append(f"• {_acct_note(a)}{info.get('name', '?')}(ID {uid}) {info.get('at', '')}")
            lines.append("解除:在对方的话题里发 /unblock,或在任意话题发 /unblock <ID>")
            await note("\n".join(lines))
        return
    if cmd == "/unblock" and arg and str(arg).isdigit():
        arg = str(arg)
        hit = [a for a in C.accounts.values() if arg in a.blocked]
        if hit:
            for a in hit:
                info = a.blocked.pop(arg)
                C.save_json(C.STATE_PATH, C.state)
                await unblock_user(a, int(arg))
                await note(
                    f"✅ {_acct_note(a)}已解除拉黑 {info.get('name', '')}(ID {arg}),"
                    "对方已移出 Telegram 黑名单,私聊会重新转发进来"
                )
                C.log(f"解除拉黑 user={arg} acct={a.tag}")
        else:
            await note(f"ℹ️ ID {arg} 不在拉黑名单里")
        return
    if not user_id:
        await note("⚠️ 请在某个陌生人的话题里发这个命令")
        return
    key = str(user_id)
    if cmd == "/block":
        await _do_block(user_id, acct, confirm_group=gid)
    elif cmd == "/report":
        await _do_block(user_id, acct, report=True, confirm_group=gid)
    elif cmd == "/unblock":
        if key in acct.blocked:
            info = acct.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(acct, user_id)
            await note(
                f"✅ 已解除拉黑 {info.get('name', '')}(ID {user_id}),"
                "对方已移出 Telegram 黑名单,私聊会重新转发进来"
            )
            C.log(f"解除拉黑 user={user_id} acct={acct.tag}")
        else:
            await note("ℹ️ 这个人不在拉黑名单里")
    elif cmd == "/unverify":
        # 取消验证(2026-12-09 改):只清已验证/主动私聊记录并标记待重新
        # 验证,话题和映射保留、不删话题(拿来测试验证拦截用)。对方下次
        # 私聊即使已有话题/是联系人,也先被最外层人机验证拦截,通过后
        # 暂存消息转发进原话题。确认发回本话题,30 秒后自动删。
        verified, initiated, pending = _verify_state(acct)
        verified.pop(key, None)
        initiated.pop(key, None)
        pending.pop(key, None)
        _reverify_state(acct)[key] = {"at": time.strftime("%Y-%m-%d %H:%M")}
        C.save_json(C.STATE_PATH, C.state)
        sent = await note(
            f"🔐 {_acct_note(acct)}已标记重新验证(ID {user_id}),话题保留不删;"
            "对方下次私聊会被人机验证拦截,通过后消息进本话题"
            "(联系人也会被拦截,方便测试)"
        )
        if getattr(sent, "id", None):
            _schedule_notice_delete(gid, [sent.id])
        C.log(f"取消验证(待重新验证) user={user_id} acct={acct.tag}")


# ---------- siy 开话题(2026-12-02 移植自 xxzhil/Pm-Relay) ----------
# 只开话题、不给对方发任何消息。话题里发 "siy 对方名字",或任意群里
# 回复别人消息只发 siy。relay.json 里 "siy_enabled": false 可关。
SIY_CMD_RE = re.compile(r"^siy\s+(.+)$", re.IGNORECASE | re.DOTALL)
LINK_DELETE_DELAY = 5  # 回复 siy 后群里的话题链接消息停留秒数,到点自动删


def _name_matches(user, query):
    q = query.lower()
    parts = [getattr(user, "first_name", "") or "",
             getattr(user, "last_name", "") or "",
             getattr(user, "username", "") or ""]
    return any(q in (p or "").lower() for p in parts if p)


async def resolve_siy_target(query, acct=None):
    """解析 siy 后面的名字,返回 (user, candidates)。
    user 不为 None 时是唯一匹配;candidates 是多候选时的列表。
    在指定账号的会话/联系人里搜(多账号时 siy 在哪个账号的话题里发就用哪个)。"""
    acct = _acct_or_main(acct)
    query = (query or "").strip()
    if not query:
        return None, []
    if query.isdigit():
        try:
            return await acct.client.get_entity(int(query)), []
        except Exception:
            return None, []
    uname = query[1:] if query.startswith("@") else query
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname):
        try:
            return await acct.client.get_entity(uname), []
        except Exception:
            pass
    candidates = []
    seen = set()
    try:
        async for dlg in acct.client.iter_dialogs(limit=500):
            if not getattr(dlg, "is_user", False):
                continue
            u = dlg.entity
            if u is None or getattr(u, "id", None) in seen:
                continue
            if _name_matches(u, query):
                seen.add(u.id)
                candidates.append(u)
    except Exception as e:
        C.log(f"siy 本地搜索失败: {e!r}")
    if not candidates:
        try:
            res = await acct.client(SearchRequest(q=query, limit=10))
            for u in getattr(res, "users", []) or []:
                if getattr(u, "id", None) not in seen:
                    seen.add(u.id)
                    candidates.append(u)
        except Exception as e:
            C.log(f"siy 全局搜索失败: {e!r}")
    if len(candidates) == 1:
        return candidates[0], []
    return None, candidates


def _topic_link(tid, group_id=None):
    """话题直达链接,点开直接进该话题。"""
    group_num = str(abs(int(group_id) if group_id else _main_group_id()))
    if group_num.startswith("100"):
        group_num = group_num[3:]
    return f"https://t.me/c/{group_num}/{tid}"


async def _auto_delete_link(chat_id, msg_id, acct=None, delay=LINK_DELETE_DELAY):
    """话题链接消息到点自动删(用发出 siy 的账号删)。"""
    acct = _acct_or_main(acct)
    await asyncio.sleep(delay)
    try:
        await acct.client.delete_messages(chat_id, msg_id)
    except Exception as e:
        C.log(f"自动删除话题链接失败: {e!r}")


async def _topic_note(text, topic_id, group_id=None):
    """往话题里发一条提示(机器人身份);General 话题(topic 1)不带 reply_to。"""
    gid = int(group_id) if group_id else _main_group_id()
    if topic_id and int(topic_id) != 1:
        return await C.bot_client.send_message(gid, text, reply_to=int(topic_id))
    return await C.bot_client.send_message(gid, text)


async def handle_siy_command(topic_id, query, acct=None, group_id=None):
    """处理 siy 名字:解析对方,开新话题,回确认(带话题直达链接)。
    开话题本身不给对方发任何消息,对方只在用户在新话题里打字后才收到私聊。
    名字支持:纯数字 ID、@用户名、裸用户名、显示名(搜本地会话+全局搜索)。
    多账号时:在哪个账号的话题里发 siy,就给哪个账号开话题(General 里默认主账号);
    话题建在账号自己的群,确认发回指令所在的群。"""
    acct = _acct_or_main(acct)
    query = (query or "").strip()
    note_gid = int(group_id) if group_id else int(acct.group_id)

    async def note(msg):
        await _topic_note(msg, topic_id, note_gid)

    if not query:
        await note("用法: siy 对方名字 (用户名、ID 或显示名)\n"
                   "例: siy someone 或 siy 123456")
        return
    user, candidates = await resolve_siy_target(query, acct)
    if user is not None:
        if getattr(user, "bot", False) or user.id in C.ME_IDS:
            await note("⚠️ 机器人和自己没法开话题私聊")
            return
        if str(user.id) in acct.blocked:
            await note(f"⚠️ {display_name(user)}(ID {user.id}) 在拉黑名单里,"
                       "先 /unblock 再开话题")
            return
        try:
            tid = await ensure_topic(user, acct)
        except Exception as e:
            await note(f"⚠️ 开话题失败: {e}")
            return
        uname = f"@{user.username}" if getattr(user, "username", None) else "(无用户名)"
        await note(
            f"✅ {_acct_note(acct)}已开新话题: {display_name(user)} {uname} (ID {user.id})\n"
            f"点这里进入: {_topic_link(tid, acct.group_id)}\n"
            "直接在那个话题里打字,就会私聊发给对方"
        )
        C.log(f"siy 开话题 user={user.id} topic={tid} query={query!r} acct={acct.tag}")
        return
    if candidates:
        lines = [f"找到 {len(candidates)} 个匹配,请用 @用户名或 ID 重新指定:"]
        for u in candidates[:10]:
            uname = f"@{u.username}" if getattr(u, "username", None) else "(无用户名)"
            lines.append(f"• {display_name(u)} {uname} ID {u.id}")
        lines.append("例: siy someone 或 siy 123456")
        await note("\n".join(lines))
        return
    await note(f"找不到 “{query}”,请确认对方的 @用户名、ID 或显示名是否正确")


async def handle_reply_siy(event, acct=None):
    """回复 siy:在任何群里回复别人消息,只发 siy,就给被回复的人开/续话题。
    成功后把群里那条 siy 原地改成话题链接,LINK_DELETE_DELAY 秒后自动删。
    返回 True 表示这条就是回复 siy 触发;False 表示不是有效的回复触发。
    用发出 siy 的那个账号开话题。"""
    acct = _acct_or_main(acct)
    rt = event.message.reply_to
    if rt is None or getattr(rt, "reply_to_msg_id", None) is None:
        return False
    try:
        replied = await event.get_reply_message()
    except Exception:
        return False
    if replied is None:
        return False
    if isinstance(getattr(replied, "action", None), MessageActionTopicCreate):
        return False
    try:
        sender = await replied.get_sender()
    except Exception:
        return False
    if sender is None or not isinstance(sender, User):
        return False
    if getattr(sender, "bot", False) or sender.id in C.ME_IDS:
        return False
    if str(sender.id) in acct.blocked:
        return False
    try:
        existed = str(sender.id) in acct.topics
        tid = await ensure_topic(sender, acct)
        uname = f"@{sender.username}" if getattr(sender, "username", None) else "(无用户名)"
        verb = "已在旧话题继续" if existed else "已开新话题"
        await C.bot_client.send_message(
            int(acct.group_id),
            f"✅ {_acct_note(acct)}{verb}: {display_name(sender)} {uname} (ID {sender.id})\n"
            f"点这里进入: {_topic_link(tid, acct.group_id)}\n"
            "直接在那个话题里打字,就会私聊发给对方",
            reply_to=tid,
        )
        link_text = (
            f"✅ {'旧话题' if existed else '已开话题'}: {display_name(sender)}\n"
            f"点这里进入: {_topic_link(tid, acct.group_id)}"
        )
        try:
            await event.message.edit(link_text)
        except Exception as e:
            C.log(f"编辑 siy 触发消息失败,改删: {e!r}")
            try:
                await event.message.delete()
            except Exception:
                pass
        else:
            asyncio.create_task(_auto_delete_link(event.chat_id, event.message.id, acct))
        C.log(f"回复 siy 开话题 user={sender.id} topic={tid} chat={event.chat_id} acct={acct.tag}")
    except Exception as e:
        C.log(f"回复 siy 处理失败 user={sender.id}: {e!r}")
    return True


async def on_user_outgoing(event, acct=None):
    """号端发出的消息:群里只认回复 siy;私聊出站是在用检测信号三
    (本人在其他设备用这个号发了私聊 -> 暂停镜像)。
    中继群话题里的正常回复由机器人侧处理,这里只认回复 siy。"""
    acct = _acct_or_main(acct)
    if event.is_private:
        # 本号主动私聊过的人免验证:延迟判定,等脚本自己的发送
        # (验证提示/话题回复)先记入映射,剩下的才是本人手动发的。
        peer_id = getattr(getattr(event.message, "peer_id", None), "user_id", None)
        if peer_id and peer_id != C.BOT_ID and peer_id not in C.ME_IDS \
                and peer_id not in C.IGNORE_IDS and not is_replay(event.message):
            asyncio.create_task(
                _initiated_outgoing_check(acct, int(peer_id), int(event.message.id)))
        # presence_pause 关时不记在用信号(2026-12-05 用户 改定案:全部镜像)
        if (getattr(C, "presence_pause", False) and _mirror_enabled(acct)
                and not is_replay(event.message)):
            asyncio.create_task(
                _presence_outgoing_check(acct, int(event.message.id)))
        return
    if not event.is_group:
        return
    if is_replay(event.message):
        return
    text = (event.message.text or "").strip()
    if getattr(C, "siy_enabled", True) and text.lower() == "siy":
        await handle_reply_siy(event, acct)


async def _initiated_outgoing_check(acct, peer_id, msg_id):
    """私聊出站延迟判定(人机验证免验名单):脚本自己发的(验证提示/
    话题回复//dm)都已记入 relay_sent_ids 或 sent_map,不算主动私聊;
    都不是,说明是本人在其他设备手动发的,记 initiated 免验证。"""
    await asyncio.sleep(3)
    if msg_id in getattr(acct, "relay_sent_ids", set()):
        return
    if str(msg_id) in acct.sent_map or str(msg_id) in getattr(acct, "mirror_sent_map", {}):
        return
    _v, _i, pending = _verify_state(acct)
    entry = pending.get(str(peer_id))
    if entry is not None and entry.get("prompt_id") == msg_id:
        return
    _mark_initiated(acct, peer_id)


async def _presence_outgoing_check(acct, msg_id):
    """私聊出站消息延迟判定:等 3 秒让脚本自己的发送先记入 sent_map/
    relay_sent_ids;都不是,说明是本人在其他设备发的,记为在用信号。"""
    await asyncio.sleep(3)
    if str(msg_id) in acct.sent_map or msg_id in getattr(acct, "relay_sent_ids", set()):
        return
    _presence_note_signal(acct, "私聊出站消息")


# ---------- 在用检测(2026-12-05):用户 正在用某非主账号时暂停镜像 ----------
# 设计见 multi-account-presence-design.md。核心原则:不自己查自己——
# userbot 每 60 秒发 offline=True 保手机推送(见 relay3._keep_offline),
# 自查在线状态会被污染。改由其他账号的会话以旁观者身份互查:
# 任一旁观者看到目标在线(UserStatusOnline 且未过期)即视为「在用」;
# 默认主账号查全部非主账号,主账号客户端不可用时其他账号接替。
# 信号优先级:①旁观者在线状态 ②目标账号其他设备会话活跃
# (GetAuthorizations,自查兜底)③私聊出站消息(见上,自查兜底)。
# 目标账号「最后上线」隐私设为无人时旁观者只能看到模糊状态,
# 信号①自动失效、退回②③,不报错。建议自有账号互加联系人、
# 隐私设为联系人可见,信号①才有效。
# 连续 presence_window_min 分钟无信号才恢复镜像。状态切换都记日志
# (注明信号来源与查询者),方便事后核对误判。
# relay.json presence_pause=false 时整套在用暂停关闭(2026-12-05 用户 改定案):
# 轮询任务不启动、出站信号不记、镜像不看在用状态;改为镜像话题自动静音防打扰。

def _presence_note_signal(acct, source, now=None):
    """记一次在用信号;从未在用切到在用时记日志。返回是否刚切换。"""
    now = time.time() if now is None else now
    acct.presence_last_signal = now
    if not getattr(acct, "presence_active", False):
        acct.presence_active = True
        C.log(f"在用检测:账号[{acct.label}] 检测到本人在用({source}),暂停镜像")
        return True
    return False


def _presence_tick(acct, now=None):
    """窗口判定:在用状态下连续无信号超过窗口 -> 恢复。返回是否刚恢复。"""
    now = time.time() if now is None else now
    if not getattr(acct, "presence_active", False):
        return False
    window = int(getattr(acct, "presence_window_min", 10) or 10) * 60
    if now - float(getattr(acct, "presence_last_signal", 0) or 0) > window:
        acct.presence_active = False
        C.log(f"在用检测:账号[{acct.label}] 已连续 {window // 60} 分钟无活跃信号,恢复镜像")
        return True
    return False


def _presence_client_ok(client):
    """客户端是否可用(已连接)。Telethon 的 is_connected 是同步方法;
    没有该方法的(测试假客户端)视为可用。"""
    fn = getattr(client, "is_connected", None)
    if fn is None:
        return True
    try:
        return bool(fn())
    except Exception:
        return False


def _presence_bystanders(target):
    """目标账号的候选查询者(有序):主账号优先,其余按 accounts 顺序;
    排除目标自己、me_id 未知或客户端不可用的账号(不可用时由后面的接替)。"""
    out = []
    accts = list((getattr(C, "accounts", {}) or {}).values())
    main = getattr(C, "main_acct", None)
    ordered = ([main] if main is not None else []) + [a for a in accts if a is not main]
    for a in ordered:
        if a is target or getattr(a, "me_id", None) is None:
            continue
        if not _presence_client_ok(getattr(a, "client", None)):
            continue
        out.append(a)
    return out


async def _presence_entity_via(querier, target):
    """用查询者客户端解析目标账号实体(旁观者视角)。
    实体不在该会话缓存时先 iter_dialogs 暖缓存再重试(见 AGENTS.md
    实体缓存教训);仍失败则从主群成员里找(自有账号都在 The Lobby,
    成员列表给的是带 status 的完整 User);都失败返回 None
    (本轮该查询者不可用,换下一个)。"""
    client = querier.client
    try:
        return await client.get_entity(int(target.me_id))
    except Exception:
        pass
    try:
        async for _ in client.iter_dialogs(limit=200):
            pass
        return await client.get_entity(int(target.me_id))
    except Exception:
        pass
    try:
        async for u in client.iter_participants(_main_group_id()):
            if int(getattr(u, "id", 0) or 0) == int(target.me_id):
                return u
    except Exception:
        pass
    return None


def _presence_status_online(status, now=None):
    """旁观者看到的状态是否「在线且未过期」。隐私模糊状态
    (UserStatusRecently 等)不算在线。鸭子类型,不依赖 Telethon 类型。"""
    if type(status).__name__ != "UserStatusOnline":
        return False
    exp = getattr(status, "expires", None)
    if exp is None:
        return True
    now = time.time() if now is None else now
    try:
        return exp.timestamp() > now
    except Exception:
        return True


async def _presence_bystander_signal(target):
    """信号一:其他账号互查目标在线状态。任一旁观者看到在线即命中,
    返回带查询者标识的信号名;没查到/全不可用返回 None(退回兜底信号)。"""
    for querier in _presence_bystanders(target):
        ent = await _presence_entity_via(querier, target)
        if ent is None:
            continue
        if _presence_status_online(getattr(ent, "status", None)):
            who = querier.label or querier.tag
            return f"旁观者在线状态(查询者:{who})"
    return None


async def _presence_signals(acct):
    """轮询信号一(旁观者互查)+二(会话活跃),返回命中的信号名列表
    (空=没检测到在用)。信号三(出站消息)走事件,不在这里轮询。"""
    hits = []
    now = time.time()
    window = int(getattr(acct, "presence_window_min", 10) or 10) * 60
    # 信号一:旁观者互查在线状态(不自己查自己)
    try:
        hit = await _presence_bystander_signal(acct)
        if hit:
            hits.append(hit)
    except Exception as e:
        C.log(f"在用检测旁观者查询失败 acct={acct.tag}: {e!r}")
    # 信号二:其他设备会话最近活跃(GetAuthorizations,自查兜底)
    try:
        res = await acct.client(GetAuthorizationsRequest())
        for auth in getattr(res, "authorizations", []) or []:
            if getattr(auth, "current", False):
                continue  # 本 userbot 会话不算
            da = getattr(auth, "date_active", None)
            if da is not None and now - da.timestamp() < window:
                hits.append("其他设备会话活跃")
                break
    except Exception as e:
        C.log(f"在用检测查会话失败 acct={acct.tag}: {e!r}")
    return hits


async def _flush_mirror_pending(acct):
    """恢复镜像后把暂停期间排队的消息补镜像(mirror_backfill=true 时)。"""
    pending = getattr(acct, "mirror_pending", [])
    if not pending:
        return
    acct.mirror_pending = []
    C.log(f"补镜像 {len(pending)} 条 acct={acct.tag}")
    for user_id, dm_id in pending:
        try:
            sender = await acct.client.get_entity(user_id)
            msg = await acct.client.get_messages(user_id, ids=dm_id)
            if sender is None or msg is None:
                continue
            mtopic = await ensure_topic(sender, acct, mirror=True)
            await post_inbound(sender, msg, mtopic, acct, mirror=True)
        except Exception as e:
            C.log(f"补镜像失败 user={user_id} msg={dm_id} acct={acct.tag}: {e!r}")


async def _presence_loop(acct):
    """每账号一个轮询任务:查信号 -> 更新状态机 -> 恢复时按配置补镜像。"""
    while True:
        await asyncio.sleep(int(getattr(acct, "presence_poll_sec", 60) or 60))
        try:
            hits = await _presence_signals(acct)
            if hits:
                _presence_note_signal(acct, "、".join(hits))
            if _presence_tick(acct) and getattr(acct, "mirror_backfill", False):
                await _flush_mirror_pending(acct)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            C.log(f"在用检测轮询失败 acct={acct.tag}: {e!r}")


async def handle_topics_command(topic_id, group_id=None):
    """/topics:只列指令所在群里现有的话题(昵称+@用户名+ID+直达链接),人多时找话题不用翻。
    已删话题的旧映射、已拉黑的人都不列(2026-12-02)。
    在 The Lobby 里发:列主账号话题 + 各账号的镜像话题(标注账号);
    在某账号自己的群里发:只列该账号的话题。"""
    gid = int(group_id) if group_id else _main_group_id()
    is_main_group = gid == _main_group_id()
    reader = C.main_acct.client if is_main_group else (_acct_by_group(gid) or C.main_acct).client
    # 群里实际存在的话题
    existing = set()
    try:
        offset_date = None
        offset_id = 0
        offset_topic = 0
        while True:
            res = await reader(GetForumTopicsRequest(
                peer=gid, offset_date=offset_date,
                offset_id=offset_id, offset_topic=offset_topic, limit=100))
            batch = getattr(res, "topics", []) or []
            if not batch:
                break
            for t in batch:
                existing.add(t.id)
            if len(batch) < 100:
                break
            last = batch[-1]
            offset_date = getattr(last, "date", None)
            offset_id = getattr(last, "id", 0)
            offset_topic = getattr(last, "id", 0)
    except Exception:
        existing = None  # 取不到时退回只按映射列
    # 官方黑名单(有些人是直接 BlockRequest 拉黑的,state 里没记),按账号取
    official_blocked = {}
    for a in C.accounts.values():
        s = set()
        try:
            blk = await a.client(GetBlockedRequest(offset=0, limit=100))
            for b in getattr(blk, "blocked", []):
                pid = getattr(b.peer_id, "user_id", None)
                if pid:
                    s.add(str(pid))
        except Exception:
            pass
        official_blocked[a.tag] = s
    items = []  # (账号, uid, topic_id, 是否镜像)
    if is_main_group:
        sources = [(C.main_acct, C.main_acct.topics, False)]
        sources += [(a, getattr(a, "mirror_topics", {}), True)
                    for a in C.accounts.values() if a is not C.main_acct]
    else:
        owner = _acct_by_group(gid)
        sources = [(owner, owner.topics, False)] if owner else []
    for a, tmap, is_mirror in sources:
        for uid, tid in tmap.items():
            if uid in a.blocked or uid in official_blocked.get(a.tag, set()):
                continue
            if existing is not None and int(tid) not in existing:
                continue
            items.append((a, uid, tid, is_mirror))
    items.sort(key=lambda x: int(x[2]))
    if not items:
        await _topic_note("还没有任何话题", topic_id, gid)
        return
    lines = [f"📋 共 {len(items)} 个话题:"]
    for a, uid, tid, is_mirror in items:
        name = (a.mirror_titles if is_mirror else a.titles).get(uid)
        username = None
        try:
            ent = await a.client.get_entity(int(uid))
            disp = " ".join(
                x for x in [getattr(ent, "first_name", None), getattr(ent, "last_name", None)] if x
            ).strip()
            if disp:
                name = disp
            username = getattr(ent, "username", None)
        except Exception:
            pass
        name = name or "未知用户"
        uname = f"@{username}" if username else "(无用户名)"
        lines.append(f"◆ {_acct_note(a)}{name} {uname} (ID {uid})\n{_topic_link(tid, gid)}")
    sent = await _topic_note("\n\n".join(lines), topic_id, gid)
    # 列表 5 分钟后自动删,不占地方(2026-12-02)
    asyncio.create_task(_delete_later(C.bot_client, [sent.id], 300, gid))


# ---------- 事件 ----------

# ---------- 陌生人人机验证(2026-12-09 合并自 xxzhil/Pm-Relay 思路) ----------
# stranger_mode="verify" 时验证是最外层第一道门:新陌生人(非联系人/
# 无已有话题/未验证/本号未主动私聊过)首条私聊先不建话题、不转发、
# 不跑广告打分,本号发验证提示(机器人不能主动私聊陌生人,只能本号发),
# 对方发任意贴纸或原样回复本次随机关键词才通过;通过后暂存消息再走
# 后续流程(广告打分/隔离/建话题转发/镜像)。verify_timeout(默认 600 秒)
# 内不验证,暂存消息丢弃、随机词作废。名单与暂存按账号隔离。

_VERIFY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # 去掉易混的 i/l/o/0/1
_VERIFY_STASH_CAP = 20


def _random_keyword():
    return "".join(random.choice(_VERIFY_ALPHABET) for _ in range(4))


def _verify_state(acct):
    """取账号的验证状态(旧核心/测试夹具没建字段时现场补)。"""
    if not hasattr(acct, "verified"):
        acct.verified = {}
    if not hasattr(acct, "initiated"):
        acct.initiated = {}
    if not hasattr(acct, "pending_verify"):
        acct.pending_verify = {}
    return acct.verified, acct.initiated, acct.pending_verify


def _reverify_state(acct):
    """待重新验证名单(/unverify 标记,持久化在 state,按账号隔离)。
    名单里的人下次私聊即使已有话题/是联系人也先被验证拦截;
    超时不验证标记保留,下次再来继续验证;通过或本号主动私聊后清除。"""
    if not hasattr(acct, "reverify"):
        acct.reverify = {}
    return acct.reverify


def _mark_initiated(acct, user_id):
    """记「本号主动私聊过」:之后对方回复免验证(顺带清待重新验证标记)。"""
    _v, initiated, _p = _verify_state(acct)
    key = str(user_id)
    changed = _reverify_state(acct).pop(key, None) is not None
    if key not in initiated:
        initiated[key] = {"at": time.strftime("%Y-%m-%d %H:%M")}
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)


def _is_sticker(msg):
    if getattr(msg, "sticker", None) is not None:
        return True
    media = getattr(msg, "media", None)
    doc = getattr(media, "document", None)
    for attr in getattr(doc, "attributes", None) or []:
        if type(attr).__name__ == "DocumentAttributeSticker":
            return True
    return False


def _verify_needed(acct, sender, is_self, is_contact):
    if getattr(C, "stranger_mode", "report") != "verify":
        return False
    if is_self:
        return False
    key = str(sender.id)
    # /unverify 标记待重新验证:已有话题/联系人也拦截(2026-12-09 改,
    # 不删话题、拿来测试);通过后暂存消息进原话题。
    if key in _reverify_state(acct):
        return True
    if is_contact:
        return False
    if key in acct.topics:
        return False
    verified, initiated, _p = _verify_state(acct)
    return key not in verified and key not in initiated


def _expire_pending(acct, now=None):
    """清掉超时的待验证(暂存丢弃、随机词作废;待重新验证标记保留,
    下次私聊重新发提示继续验证),返回清掉的条数。"""
    _v, _i, pending = _verify_state(acct)
    now = time.time() if now is None else now
    timeout = getattr(C, "verify_timeout", 600)
    dead = [k for k, e in pending.items() if now - e.get("at", now) > timeout]
    for k in dead:
        entry = pending.pop(k)
        C.log(f"人机验证超时丢弃 user={k} 暂存={len(entry.get('msgs', []))} acct={acct.tag}")
    return len(dead)


async def _verify_sweeper():
    while True:
        await asyncio.sleep(30)
        for acct in list(C.accounts.values()):
            try:
                _expire_pending(acct)
            except Exception as e:
                C.log(f"人机验证过期清理失败 acct={acct.tag}: {e!r}")


async def _handle_inbound_message(sender, msg, acct, is_self, is_contact):
    """验证之后(或 report 模式)的后续流程:广告打分/隔离 -> 建话题转发 -> 镜像。"""
    key = str(sender.id)
    # 广告隔离复查:联系人/已有话题免检(按账号判断);已被隔离的发信人直接进隔离复查。
    # 新陌生人首条消息再叠加行为信号分(带链接/转发/媒体带链接)。
    # 自有账号是 用户 自己发的,跳过垃圾过滤/隔离。
    if not is_self and not is_contact and key not in acct.topics:
        _text = message_text(msg)
        score, reasons = ad_score(_text)
        if key not in acct.quarantined:
            bscore, breasons = _behavior_score(msg, _text)
            score += bscore
            reasons += breasons
        # ad_score>=3 与 is_spam 判定等价(2026-12-05 语料验证),不再重复跑一遍过滤
        if key in acct.quarantined or score >= 3 or _emoji_ad(msg):
            if await quarantine_message(sender, msg, score, reasons, acct):
                return
            # 隔离失败(比如话题创建失败)时按正常流程转发,不丢消息。
    try:
        is_new_topic = str(sender.id) not in acct.topics
        topic_id = await ensure_topic(sender, acct)
        await maybe_rename_topic(sender, topic_id, acct)
        # 自有账号不补历史(backfill_history 会镜像,与「不镜像」定案冲突)
        if is_new_topic and is_contact and not is_self:
            await backfill_history(sender, topic_id, acct, exclude_id=msg.id)
        await post_inbound(sender, msg, topic_id, acct)
        if is_self:
            # 自有账号私聊:只进接收方自己群,不镜像;接收侧私聊归档+静音
            # (maybe_archive 对自有账号覆盖联系人豁免;话题已存在时
            # ensure_topic 不会归档,这里每次都补一次,幂等)
            await maybe_archive(sender, acct)
        else:
            await _mirror_inbound(sender, msg, acct)
    except Exception as e:
        C.log(f"发话题失败 user={getattr(sender, 'id', '?')} acct={acct.tag}: {e!r}")


async def _pass_verification(sender, acct, entry):
    """验证通过:记已验证、提示改成通过、暂存消息按顺序走后续流程。"""
    verified, _i, _p = _verify_state(acct)
    verified[str(sender.id)] = {"at": time.strftime("%Y-%m-%d %H:%M")}
    _reverify_state(acct).pop(str(sender.id), None)
    C.save_json(C.STATE_PATH, C.state)
    C.log(f"人机验证通过 user={sender.id} 暂存={len(entry.get('msgs', []))} acct={acct.tag}")
    if entry.get("prompt_id"):
        try:
            await acct.client.edit_message(
                sender.id, entry["prompt_id"], text="✅ 验证通过。")
        except Exception:
            pass
    for msg in entry.get("msgs", []):
        await _handle_inbound_message(sender, msg, acct, False, bool(entry.get("is_contact")))


async def _verify_gate(sender, msg, acct, is_contact=False):
    """验证门:返回 True 表示已接管(暂存/通过),False 表示提示发不出去,
    调用方按正常流程处理不丢消息。"""
    _v, _i, pending = _verify_state(acct)
    key = str(sender.id)
    _expire_pending(acct)
    entry = pending.get(key)
    if entry is not None:
        kw = entry.get("keyword") or ""
        if _is_sticker(msg) or (kw and (msg.text or "").strip() == kw):
            pending.pop(key, None)
            await _pass_verification(sender, acct, entry)
            return True
        if len(entry["msgs"]) < _VERIFY_STASH_CAP:
            entry["msgs"].append(msg)
        else:
            C.log(f"人机验证暂存已满,丢弃 user={sender.id} msg={msg.id} acct={acct.tag}")
        await maybe_archive(sender, acct)
        return True
    keyword = getattr(C, "verify_keyword", "") or _random_keyword()
    timeout = getattr(C, "verify_timeout", 600)
    mins = timeout // 60
    limit = f"{mins} 分钟" if mins and timeout % 60 == 0 else f"{timeout} 秒"
    entry = {"msgs": [msg], "at": time.time(), "keyword": keyword,
             "prompt_id": None, "is_contact": bool(is_contact)}
    pending[key] = entry
    text = (
        "你好，我是私聊助手。\n"
        "陌生人私聊需要先验证你是真人。\n"
        f"请发任意一张表情包，或回复 {keyword} 完成验证（点击关键词可复制）。\n"
        f"{limit}内不验证，这条消息会被直接丢掉。"
    )
    # 关键词用等宽/代码格式:官方客户端点一下即复制(2026-12-09 用户 定)。
    # 实体 offset 按 UTF-16 码元计(Telegram 规范)。
    _prefix = text[:text.index(keyword)]
    _offset = len(_prefix.encode("utf-16-le")) // 2
    try:
        try:
            sent = await acct.client.send_message(
                sender.id, text,
                formatting_entities=[MessageEntityCode(
                    offset=_offset, length=len(keyword))])
        except Exception:
            sent = await acct.client.send_message(sender.id, text)
    except Exception as e:
        pending.pop(key, None)
        C.log(f"验证提示发送失败,按正常流程转发 user={sender.id} acct={acct.tag}: {e!r}")
        return False
    entry["prompt_id"] = getattr(sent, "id", None)
    _rs = getattr(acct, "relay_sent_ids", None)
    if _rs is not None and entry["prompt_id"]:
        _rs.add(int(entry["prompt_id"]))
    C.log(f"人机验证开始 user={sender.id} acct={acct.tag}")
    await maybe_archive(sender, acct)
    return True


async def on_user_incoming(event, acct=None):
    acct = _acct_or_main(acct)
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None:
        return
    if sender.id == C.BOT_ID:
        # 机器人转发来的媒体(用户 话题回复的中转)
        if getattr(event.message, "fwd_from", None) is not None:
            await acct.outbound_q.put(event.message)
        return
    # 自有账号之间的私聊(2026-12-05 用户 定案):不再跳过,改为转发进
    # 接收账号自己群的话题+归档,不镜像到大号群(见下方 is_self 分支)。
    is_self = sender.id in C.ME_IDS
    if getattr(sender, "bot", False):
        return
    if sender.id in C.IGNORE_IDS:
        return
    is_contact = is_contact_user(sender)
    if str(sender.id) in acct.blocked:
        C.log(f"已拉黑,丢弃私聊 user={sender.id} acct={acct.tag}")
        return
    if is_replay(event.message):
        C.log(f"跳过重放的旧私聊 user={sender.id} msg={event.message.id}")
        return
    # 人机验证最外层(2026-12-09 用户 定):新陌生人先验证,通过后才进
    # 广告打分/隔离/转发;广告号没通过连隔离话题都不进。
    if _verify_needed(acct, sender, is_self, is_contact):
        if await _verify_gate(sender, event.message, acct, is_contact):
            return
    await _handle_inbound_message(sender, event.message, acct, is_self, is_contact)


async def on_bot_incoming(event):
    msg = event.message
    if event.is_private:
        sender = await event.get_sender()
        acct = _acct_by_me_id(sender.id) if sender is not None else None
        if acct is not None:
            if getattr(msg, "fwd_from", None) is not None:
                await acct.inbound_q.put(msg)
        return
    if C.HANDOFF_ID and event.chat_id == int(C.HANDOFF_ID):
        # 中转群:陌生人媒体经此交给机器人重发进话题(2026-11-26)
        # 多账号共用中转群:按转发者身份放进对应账号的队列。
        sender = await event.get_sender()
        acct = _acct_by_me_id(sender.id) if sender is not None else None
        if acct is not None:
            if getattr(msg, "fwd_from", None) is not None:
                await acct.inbound_q.put(msg)
        return
    gid = int(getattr(event, "chat_id", 0) or 0)
    if gid not in _known_group_ids():
        return
    if getattr(msg, "action", None) is not None:
        return
    if (gid, msg.id) in C.skip_bot_relay:
        C.skip_bot_relay.discard((gid, msg.id))
        return
    sender = await event.get_sender()
    if sender is None or sender.id not in C.ME_IDS:
        return
    if is_replay(msg):
        return  # 重放的旧回复不重发给对方
    rt = msg.reply_to
    topic_id = None
    if rt is not None:
        topic_id = getattr(rt, "reply_to_top_id", None) or (
            msg.reply_to_msg_id if getattr(rt, "forum_topic", False) else None
        )
    if not topic_id:
        topic_id = 1  # General 话题的消息没有 reply_to 头,按话题 1 处理(仅 /dm、/reload 命令)
    text0 = (msg.text or "").strip()
    first_cmd = text0.split(None, 1)[0].split("@")[0].lower() if text0 else ""
    dm_acct = _dm_account_for_cmd(first_cmd)
    if dm_acct is not None:
        if dm_acct is False:
            try:
                await C.bot_client.send_message(
                    gid,
                    f"⚠️ {first_cmd} 对应的账号未启用(relay.json 的 accounts 里加一条并把 enabled 设为 true)",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        if not getattr(C, "dm_enabled", True):
            try:
                note = await C.bot_client.send_message(
                    gid, "⚠️ 主动私聊已关闭(relay.json 里把 dm_enabled 设为 true 开启)",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        _del_cmd(msg)
        await handle_dm_command(msg, text0, int(topic_id), dm_acct, gid)
        return
    if first_cmd == "/topics":
        _del_cmd(msg)
        await handle_topics_command(int(topic_id), gid)
        return
    if first_cmd == "/reload":
        _del_cmd(msg)
        ok, info = await C.request_reload()
        await C.bot_client.send_message(
            gid,
            "✅ 逻辑已热重载" if ok else f"⚠️ 热重载失败,仍用旧逻辑:{info}",
            reply_to=int(topic_id) if int(topic_id) != 1 else None,
        )
        return
    # siy 指令:整条消息以 siy + 空白开头才触发(或只发 siy 显示用法)。
    # siy_enabled=false 时只提示、不执行、不转发(否则原文会被当成普通回复发给对方)。
    m = SIY_CMD_RE.match(text0)
    if m or text0.lower() == "siy":
        if not getattr(C, "siy_enabled", True):
            try:
                note = await C.bot_client.send_message(
                    gid, "⚠️ siy 开话题已关闭(relay.json 里把 siy_enabled 设为 true 开启)",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        _del_cmd(msg)
        siy_acct, _u, _mir = _topic_owner(gid, int(topic_id))
        await handle_siy_command(int(topic_id), m.group(1) if m else "",
                                 siy_acct or C.main_acct, gid)
        return
    # 隔离复查话题里的带 ID 命令:/block <id> /unblock <id> /release <id> /report <id>
    spam_tid = (C.main_acct.spam_topic if gid == _main_group_id()
                else getattr(_acct_by_group(gid) or C.main_acct, "spam_topic", None))
    if spam_tid and int(topic_id) == int(spam_tid):
        parts0 = text0.split()
        if len(parts0) == 2 and parts0[0].split("@")[0].lower() in ("/block", "/unblock", "/release", "/report") \
                and parts0[1].isdigit():
            _del_cmd(msg)
            await quarantine_command(int(topic_id), int(parts0[1]),
                                     parts0[0].split("@")[0].lower(), None, gid)
            return
    acct, user_id, _mirror = _topic_owner(gid, int(topic_id))
    if user_id is None:
        return  # Muse 空间等其他话题,不碰
    if str(msg.id) in _side_maps(acct, _mirror)[4]:
        return  # 已记录的副本/已处理过的回复,不重复转发(userbot 直发副本防回环二道防线)
    text = (msg.text or "").strip()
    if text.startswith("."):
        return  # MiBot 命令
    parts = text.split()
    cmd = parts[0].split("@")[0].lower() if parts else ""
    arg = parts[1] if len(parts) > 1 else None
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    if not media and cmd in ("/block", "/unblock", "/blocklist", "/report", "/unverify"):
        _del_cmd(msg)
        await execute_command(cmd, arg, user_id, int(topic_id), acct, gid)
        return
    try:
        await send_outbound(msg, user_id, int(topic_id), acct, gid)
    except Exception as e:
        C.log(f"回复失败 topic={topic_id} user={user_id}: {e!r}")
        try:
            await C.bot_client.send_message(
                gid, f"⚠️ 回复发送失败:{e}", reply_to=int(topic_id)
            )
        except Exception:
            pass


