"""relay3 逻辑层(可热重载,2026-11-29 拆分):转发/过滤/命令。

核心 relay3.py 负责连接与状态,通过 register(C) 注入上下文 C。
改本文件(或 spam_filter.py)后核心会自动重载,连接不断、不用重启。
手动重载:在任意话题发 /reload。
"""

import asyncio
import json
import random
import urllib.parse
import urllib.request
import re
import time

from telethon import Button, events
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.functions.contacts import BlockRequest, GetBlockedRequest, SearchRequest, UnblockRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import (
    CreateForumTopicRequest,
    EditForumTopicRequest,
    ForwardMessagesRequest,
    GetForumTopicsRequest,
    ReadDiscussionRequest,
    SendReactionRequest,
)
from telethon.tl.types import (
    InputFolderPeer,
    InputNotifyPeer,
    InputPeerNotifySettings,
    MessageActionTopicCreate,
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
    # 编辑/删除/已读/表情同步映射(2026-12-02 移植自 xxzhil/Pm-Relay):
    # 热重载后模块是新的,内存索引从 state 重建。
    if not hasattr(C, "sync_map"):
        C.sync_map = C.state.setdefault("sync_map", {})
    if not hasattr(C, "sync_rev"):
        C.sync_rev = C.state.setdefault("sync_rev", {})
    if not hasattr(C, "start_ts"):
        C.start_ts = time.time()
    _sync_index.clear()
    for _v in list(C.sync_map.values()):
        try:
            _sync_index.setdefault(int(_v[2]), set()).add(int(_v[1]))
        except Exception:
            pass
    reaction_mine.clear()
    if not hasattr(C, "quarantined"):
        C.quarantined = C.state.setdefault("quarantined", {})
    C.siy_enabled = _cfg("siy_enabled", True) is not False
    C.dm_enabled = _cfg("dm_enabled", True) is not False
    # 转发后是否立刻把私聊标已读(对方立刻看到双勾)。默认关:不暴露已读状态。
    C.mark_read_on_forward = _cfg("mark_read_on_forward", False) is True
    ctx.user_client.add_event_handler(on_user_incoming, events.NewMessage(incoming=True))
    ctx.user_client.add_event_handler(on_user_outgoing, events.NewMessage(outgoing=True))
    ctx.bot_client.add_event_handler(on_bot_incoming, events.NewMessage(incoming=True))
    ctx.bot_client.add_event_handler(on_bot_callback, events.CallbackQuery)
    # 编辑/删除同步:群编辑/群删除只注册在 bot 侧,私聊编辑/删除只注册在
    # userbot 侧——两边都会收到同一条更新,注册两边会重复执行。
    ctx.bot_client.add_event_handler(on_bot_edited, events.MessageEdited(incoming=True))
    ctx.user_client.add_event_handler(on_user_edited, events.MessageEdited(incoming=True))
    ctx.bot_client.add_event_handler(on_bot_deleted, events.MessageDeleted)
    ctx.user_client.add_event_handler(on_user_deleted, events.MessageDeleted)
    # 已读同步:对方已读私聊 -> 话题消息标已读(双勾),只注册在 userbot 侧。
    ctx.user_client.add_event_handler(on_user_read, events.MessageRead)
    # 贴表情同步:只注册在 userbot 侧(userbot 同时在群和私聊里,bot 不在私聊里)。
    ctx.user_client.add_event_handler(on_user_reaction, events.Raw(types=UpdateMessageReactions))
    old_task = getattr(ctx, "_update_task", None)
    if old_task is not None:
        old_task.cancel()
    ctx._update_task = asyncio.create_task(_update_loop())
    asyncio.create_task(_set_bot_commands())
    # 启动时一次性任务(话题对账):热重载时不再重复跑。
    if not getattr(ctx, "_startup_done", False):
        ctx._startup_done = True
        asyncio.create_task(_startup_tasks())
    return [
        (ctx.user_client, on_user_incoming),
        (ctx.user_client, on_user_outgoing),
        (ctx.bot_client, on_bot_incoming),
        (ctx.bot_client, on_bot_callback),
        (ctx.bot_client, on_bot_edited),
        (ctx.user_client, on_user_edited),
        (ctx.bot_client, on_bot_deleted),
        (ctx.user_client, on_user_deleted),
        (ctx.user_client, on_user_read),
        (ctx.user_client, on_user_reaction),
    ]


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
    ("release", "放行被隔离的人:/release <ID>(隔离话题里用)"),
    ("reload", "热重载逻辑层"),
    ("topics", "列出所有话题和直达链接"),
]


async def _set_bot_commands():
    """给机器人设命令菜单:聊天框打 / 自动跳出命令列表供点选(带说明)。"""
    try:
        await C.bot_client(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(),
            lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in BOT_COMMANDS],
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


async def reconcile_topics():
    """启动对账:按每个话题第一条信息卡里的 'ID:<user_id>' 重建映射。
    标题只要名字(不带 ID 后缀),所以从信息卡反推。补齐缺失映射;
    只清理经确认已失效的话题映射(逐个验活)。只有完整取完话题列表
    才做清理,取不到或取一半时只补齐、不清理。"""
    try:
        found = {}
        all_topic_ids = set()
        offset_date = None
        offset_id = 0
        offset_topic = 0
        complete = False
        while True:
            res = await C.user_client(GetForumTopicsRequest(
                peer=C.GROUP_ID, offset_date=offset_date,
                offset_id=offset_id, offset_topic=offset_topic, limit=100))
            batch = getattr(res, "topics", []) or []
            if not batch:
                complete = True
                break
            for t in batch:
                all_topic_ids.add(t.id)
                if t.id == 1:
                    continue  # General 话题不是用户话题,别拿它的消息当信息卡
                uid = None
                try:
                    # 信息卡是话题的第一条消息,必须从最早的开始读
                    # (get_messages(reply_to=) 给的是最新几条,读不到卡)。
                    # 老话题的信息卡是本号发的、新的是机器人发的,不按发送者过滤,
                    # 按卡片形状认:同时含"用户名"和 ID。
                    async for m in C.user_client.iter_messages(
                            C.GROUP_ID, limit=6, reply_to=t.id, reverse=True):
                        txt = getattr(m, "text", "") or ""
                        if "用户名" not in txt:
                            continue
                        mm = re.search(r"ID:\s*(\d+)", txt)
                        if mm:
                            uid = mm.group(1)
                            break
                except Exception:
                    pass
                if uid and (uid not in found or t.id > found[uid]):
                    found[uid] = t.id
            if len(batch) < 100:
                complete = True
                break
            last = batch[-1]
            offset_date = getattr(last, "date", None)
            offset_id = getattr(last, "id", 0)
            offset_topic = getattr(last, "id", 0)
        added = 0
        blocked = C.state.get("blocked", {})
        for uid, tid in found.items():
            if uid in blocked:
                continue  # 已拉黑的人不重建映射(2026-12-02)
            if C.topics.get(uid) != tid:
                C.topics[uid] = tid
                added += 1
        removed = 0
        # 清理失效映射默认关闭:群话题列表不含空话题,"不在列表"不等于话题没了,
        # 误删会丢映射。relay.json 里 "reconcile_cleanup": true 才清理,
        # 且逐个验活(话题创建消息还在才算活)。
        if complete and found and _cfg("reconcile_cleanup", False):
            for uid in list(C.topics):
                if uid not in found and not await _topic_alive(C.topics[uid]):
                    del C.topics[uid]
                    removed += 1
        if added or removed:
            C.save_json(C.STATE_PATH, C.state)
        C.log(f"话题对账完成: 群内 {len(found)} 个用户话题,补齐 {added} 个"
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
    if len(d) > limit:
        for k in list(d)[: len(d) - limit]:
            del d[k]


def resolve_anchor(quote_dm):
    """私聊被引用消息 ID -> 话题副本消息 ID。"""
    if not quote_dm:
        return None
    v = C.sent_map.get(str(quote_dm))
    if v:
        return int(v)
    for gid, dmid in C.fwd_map.items():
        if dmid == quote_dm:
            return int(gid)
    return None


def resolve_quote_dm(topic_msg_id):
    """话题被引用消息 ID -> 私聊原消息 ID。"""
    v = C.fwd_map.get(str(topic_msg_id))
    if v:
        return int(v)
    for dmid, gid in C.sent_map.items():
        if int(gid) == topic_msg_id:
            return int(dmid)
    return None


async def _delete_topic(topic_id):
    """用 Bot API deleteForumTopic 真删话题(Telethon 无此接口,2026-12-02 实测可用)。"""
    def _call():
        data = urllib.parse.urlencode(
            {"chat_id": C.GROUP_ID, "message_thread_id": int(topic_id)}).encode()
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


async def _block_cleanup(user_id):
    """拉黑后同步清理:删话题映射并真删话题(2026-12-02)。"""
    key = str(user_id)
    tid = C.topics.pop(key, None)
    C.titles.pop(key, None)
    C.save_json(C.STATE_PATH, C.state)
    if tid:
        await _delete_topic(tid)
    return tid


async def _do_block(user_id, report=False):
    """拉黑(或举报+拉黑)并同步删话题,确认发到 General(话题已删)。"""
    key = str(user_id)
    name = key
    try:
        entity = await C.user_client.get_entity(user_id)
        if entity is not None:
            name = display_name(entity)
    except Exception:
        pass
    C.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
    C.save_json(C.STATE_PATH, C.state)
    await block_user(user_id)
    await _block_cleanup(user_id)
    verb = "已举报并拉黑" if report else "已拉黑"
    await C.bot_client.send_message(
        C.GROUP_ID,
        f"🚫 {verb} {name}(ID {user_id}),话题已删除\n"
        "对方已拉入 Telegram 官方黑名单,无法再给你发消息。\n"
        f"解除:在任意话题发 /unblock {user_id}",
    )
    C.log(f"{verb} user={user_id}")
    return name


async def block_user(user_id):
    try:
        peer = await C.user_client.get_input_entity(user_id)
        await C.user_client(BlockRequest(id=peer))
        C.log(f"Telegram 已拉黑 user={user_id}")
    except Exception as e:
        C.log(f"Telegram 拉黑失败 user={user_id}: {e!r}")


async def unblock_user(user_id):
    try:
        peer = await C.user_client.get_input_entity(user_id)
        await C.user_client(UnblockRequest(id=peer))
        C.log(f"Telegram 已解除拉黑 user={user_id}")
    except Exception as e:
        C.log(f"Telegram 解除拉黑失败 user={user_id}: {e!r}")


def is_contact_user(user):
    return bool(getattr(user, "contact", False) or getattr(user, "mutual_contact", False))


async def _delete_later(client, msg_ids, delay):
    """延迟删除群消息。指令 1 秒后删;提示留着不删(2026-12-02)。"""
    await asyncio.sleep(delay)
    try:
        await client.delete_messages(C.GROUP_ID, msg_ids)
    except Exception as e:
        C.log(f"自动删除失败 ids={msg_ids}: {e!r}")


def _del_cmd(msg):
    """指令消息 1 秒后自动删(2026-12-02:所有指令都自动删,机器人提示留着)。"""
    asyncio.create_task(_delete_later(C.user_client, [msg.id], 1))


async def maybe_archive(user):
    if is_contact_user(user):
        return
    try:
        peer = await C.user_client.get_input_entity(user)
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")
        return
    try:
        await C.user_client(
            EditPeerFoldersRequest(
                folder_peers=[InputFolderPeer(peer=peer, folder_id=1)]
            )
        )
        C.log(f"已自动归档非联系人私聊 user={user.id}")
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")
    # 归档后顺手静音(2026-12-02 Nolan 要求):归档聊天不再弹通知
    try:
        await C.user_client(
            UpdateNotifySettingsRequest(
                peer=InputNotifyPeer(peer=peer),
                settings=InputPeerNotifySettings(mute_until=2**31 - 1),
            )
        )
        C.log(f"已静音归档私聊 user={user.id}")
    except Exception as e:
        C.log(f"静音失败 user={user.id}: {e!r}")


async def _topic_alive(topic_id):
    try:
        msg = await C.bot_client.get_messages(C.GROUP_ID, ids=topic_id)
        return msg is not None
    except Exception:
        return True


async def _create_forum_topic(title):
    result = await C.bot_client(
        CreateForumTopicRequest(peer=C.GROUP_ID, title=title, icon_color=0x6FB9F0)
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


async def ensure_spam_topic():
    async with C.topic_lock:
        topic_id = C.state.get("spam_topic")
        if topic_id:
            if await _topic_alive(topic_id):
                return topic_id
            C.log(f"垃圾话题已失效 topic={topic_id},重建")
        topic_id = await _create_forum_topic("🗑 垃圾消息")
        C.state["spam_topic"] = topic_id
        C.save_json(C.STATE_PATH, C.state)
        header = (
            "🗑 垃圾消息\n"
            "命中广告打分阈值的私聊会被转到这里,不单独建话题,等你复查。\n"
            "确认是广告:发 /block <ID> 拉黑,或 /report <ID> 举报并拉黑;\n"
            "误杀:发 /release <ID> 放行,对方的消息会恢复正常中继。"
        )
        await C.bot_client.send_message(C.GROUP_ID, header, reply_to=topic_id)
        C.log(f"新建垃圾话题 topic={topic_id}")
        return topic_id


async def ensure_topic(user):
    key = str(user.id)
    if key in C.topics and key in C.verified_topics:
        return C.topics[key]
    async with C.topic_lock:
        if key in C.topics:
            if key in C.verified_topics:
                return C.topics[key]
            topic_id = C.topics[key]
            if await _topic_alive(topic_id):
                C.verified_topics.add(key)
                return topic_id
            C.log(f"话题已失效 user={user.id} topic={topic_id},删掉映射重建话题")
            del C.topics[key]
            C.save_json(C.STATE_PATH, C.state)
        try:
            fresh = await C.user_client.get_entity(user.id)
            if fresh is not None:
                user = fresh
        except Exception as e:
            C.log(f"刷新用户信息失败 user={user.id}: {e!r}")
        title = display_name(user)[:128]
        topic_id = await _create_forum_topic(title)
        C.topics[key] = topic_id
        C.titles[key] = title
        C.verified_topics.add(key)
        C.save_json(C.STATE_PATH, C.state)
        uname = f"@{user.username}" if user.username else "(无用户名)"
        header = (
            f"👤 {display_name(user)}\n"
            f"用户名:{uname}\n"
            f"ID:{user.id}\n"
            f"—— 直接在这个话题里打字/发图回复,就会以本号名义发给对方 ——"
        )
        await C.bot_client.send_message(
            C.GROUP_ID, header, reply_to=topic_id,
            buttons=[[
                Button.inline("🚫 拉黑", f"t:block:{user.id}".encode()),
                Button.inline("🚫 拉黑+举报", f"t:report:{user.id}".encode()),
            ]],
        )
        C.log(f"新建话题 user={user.id} topic={topic_id}")
        await maybe_archive(user)
        return topic_id


async def maybe_rename_topic(user, topic_id):
    """对方改名后同步话题标题(2026-11-25)。失败也记录标题,避免每条消息重试。"""
    key = str(user.id)
    new_title = display_name(user)[:128]
    if not new_title or C.titles.get(key) == new_title:
        return
    try:
        await C.bot_client(
            EditForumTopicRequest(peer=C.GROUP_ID, topic_id=topic_id, title=new_title)
        )
        C.log(f"话题改名同步 user={user.id} topic={topic_id} -> {new_title!r}")
    except Exception as e:
        C.log(f"话题改名失败 user={user.id} topic={topic_id}: {e!r}")
    C.titles[key] = new_title
    C.save_json(C.STATE_PATH, C.state)


async def _forward_spam(sender, message_id, topic_id):
    await C.user_client(
        ForwardMessagesRequest(
            from_peer=sender.id,
            id=[message_id],
            to_peer=C.GROUP_ID,
            top_msg_id=topic_id,
            random_id=[random.getrandbits(63)],
        )
    )


_LINK_RE = re.compile(r"(https?://|t\.me/|www\.)", re.IGNORECASE)


def _behavior_score(msg):
    """行为信号打分(只对新陌生人首条消息):首条带链接/转发/媒体带链接等。
    与文字分叠加,配合隔离复查使用(误杀可放行,所以可以加严)。"""
    score = 0
    reasons = []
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

async def quarantine_message(sender, message, score, reasons):
    """把疑似广告进隔离复查话题,并记入 state['quarantined'],附 /block /report /release。
    失败(比如话题创建失败)时返回 False,调用方应把消息按正常流程转发。"""
    key = str(sender.id)
    q = C.quarantined.get(key) or {"name": display_name(sender), "at": time.strftime("%Y-%m-%d %H:%M"), "count": 0}
    q["count"] += 1
    q["reasons"] = reasons
    q["sample"] = (getattr(message, "text", None) or "")[:200]
    C.quarantined[key] = q
    C.save_json(C.STATE_PATH, C.state)
    try:
        topic_id = await ensure_spam_topic()
        uname = f"@{sender.username}" if getattr(sender, "username", None) else "无"
        header = (
            f"🚫 疑似广告(评分 {score})\n"
            f"👤 {display_name(sender)} {uname} (ID {sender.id})\n"
            f"原因:{'、'.join(reasons) if reasons else '纯表情拼字'}\n"
            "点下面的按钮处理(命令也还能用:/block /report /release <ID>)"
        )
        await C.bot_client.send_message(
            C.GROUP_ID, header, reply_to=topic_id,
            buttons=[[
                Button.inline("🚫 拉黑", f"q:block:{sender.id}".encode()),
                Button.inline("🚫 拉黑+举报", f"q:report:{sender.id}".encode()),
                Button.inline("✅ 放行", f"q:release:{sender.id}".encode()),
            ]],
        )
        await _forward_spam(sender, message.id, topic_id)
        C.dedup_log(f"垃圾私聊 user={sender.id} -> spam topic={topic_id} msg={message.id}")
        C.log(f"疑似广告进隔离复查 user={sender.id} score={score} reasons={reasons}")
        await maybe_archive(sender)
        return True
    except Exception as e:
        C.log(f"隔离复查失败 user={sender.id}: {e!r}")
        return False


async def quarantine_command(topic_id, target_id, cmd):
    """在隔离复查话题里对某个被隔离的人执行命令:/block <id> /unblock <id> /release <id> /report <id>"""

    async def note(msg):
        await C.bot_client.send_message(C.GROUP_ID, msg, reply_to=topic_id)

    key = str(target_id)
    if cmd == "/block":
        name = key
        try:
            entity = await C.user_client.get_entity(target_id)
            if entity is not None:
                name = display_name(entity)
        except Exception:
            pass
        C.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
        C.quarantined.pop(key, None)
        C.save_json(C.STATE_PATH, C.state)
        await block_user(target_id)
        await _block_cleanup(target_id)
        await note(f"🚫 已拉黑 {name}(ID {target_id}),之后的消息不再转发")
        C.log(f"隔离话题拉黑 user={target_id}")
    elif cmd == "/unblock":
        if key in C.blocked:
            info = C.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(target_id)
            await note(f"✅ 已解除拉黑 {info.get('name', '')}(ID {target_id})")
            C.log(f"隔离话题解除拉黑 user={target_id}")
        else:
            await note("ℹ️ 这个人不在拉黑名单里")
    elif cmd == "/release":
        if key not in C.quarantined:
            await note("ℹ️ 这个人不在隔离名单里")
            return
        info = C.quarantined.pop(key)
        C.save_json(C.STATE_PATH, C.state)
        try:
            entity = await C.user_client.get_entity(target_id)
        except Exception:
            entity = None
        if entity is None:
            await note(f"⚠️ 找不到用户 {target_id},放行失败")
            C.quarantined[key] = info
            C.save_json(C.STATE_PATH, C.state)
            return
        try:
            tid = await ensure_topic(entity)
        except Exception as e:
            await note(f"⚠️ 建正常话题失败:{e}")
            C.quarantined[key] = info
            C.save_json(C.STATE_PATH, C.state)
            return
        await note(
            f"✅ 已放行 {info.get('name', '')}(ID {target_id}),"
            f"已建正常话题,之后的消息正常中继"
        )
        C.log(f"隔离放行 user={target_id} topic={tid}")
    elif cmd == "/report":
        # 举报:确认是广告,本地拉黑。不在隔离名单里的人也能举报(直接报 ID)。
        name = key
        try:
            entity = await C.user_client.get_entity(target_id)
            if entity is not None:
                name = display_name(entity)
        except Exception:
            pass
        if name == key:
            name = (C.blocked.get(key) or {}).get("name") or key
        C.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
        C.quarantined.pop(key, None)
        C.save_json(C.STATE_PATH, C.state)
        await block_user(target_id)
        await _block_cleanup(target_id)
        await note(f"🚫 已举报并拉黑 {name}(ID {target_id})")
        C.log(f"隔离话题举报 user={target_id}")


async def on_bot_callback(event):
    """隔离复查按钮:点拉黑/拉黑+举报/放行直接处理,不用记命令。"""
    if event.sender_id != C.ME_ID:
        try:
            await event.answer("只有主人能点这个")
        except Exception:
            pass
        return
    try:
        data = (event.data or b"").decode()
    except Exception:
        return
    parts = data.split(":")
    if len(parts) != 3 or parts[0] not in ("q", "t") or not parts[2].isdigit():
        return
    action, uid = parts[1], int(parts[2])
    if parts[0] == "t":
        # 信息卡按钮:拉黑/拉黑+举报(话题会随之删除)
        if action not in ("block", "report"):
            return
        label = "已拉黑+举报" if action == "report" else "已拉黑"
        try:
            await _do_block(uid, report=(action == "report"))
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
    topic_id = C.state.get("spam_topic")
    try:
        await quarantine_command(topic_id, uid, cmd)
    except Exception as e:
        C.log(f"按钮处理失败 action={action} user={uid}: {e!r}")
        try:
            await event.answer(f"处理失败:{e}")
        except Exception:
            pass
        return
    # 把按钮所在的那条说明改成已处理并去掉按钮,免得重复点。
    try:
        msg = await event.get_message()
        if msg is not None:
            await C.bot_client.edit_message(
                C.GROUP_ID, msg.id,
                text=(msg.text or "") + f"\n✔ {label}",
                buttons=None,
            )
    except Exception as e:
        C.log(f"按钮说明改已处理失败: {e!r}")
    try:
        await event.answer(label)
    except Exception:
        pass


# ---------- 编辑/删除/已读/表情双向同步(2026-12-02 移植自 xxzhil/Pm-Relay) ----------
# 只有本次启动后发出的消息才有映射(映射存在 state 里,重部署/删 state 后丢失),
# 旧消息编辑/删除了同步不了。映射只保留最近 2000 对。
SYNC_MAP_MAX_PAIRS = 2000
_sync_index = {}  # dm_msg_id -> {user_id,...}:私聊删除事件不带 chat,靠它定位是哪个人的私聊
# 贴表情同步用:本账号在每条消息上贴了什么,用来从聚合计数里减掉自己的,
# 剩下的就是对方贴的。只放内存,不持久化。key (side, msg_id),side "t"=话题
# "d"=私聊;value set of ("e", emoticon) | ("c", document_id)。
reaction_mine = {}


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


def _remember_sync_pair(topic_msg_id, user_id, dm_msg_id, direction):
    """记一对中继消息的映射。direction "out":话题里用户打的字 -> 发给对方的私聊消息;
    direction "in":对方私聊原消息 -> 话题里的副本。"""
    C.sync_map[str(topic_msg_id)] = [direction, int(user_id), int(dm_msg_id)]
    if direction == "in":
        C.sync_rev[f"{user_id}:{dm_msg_id}"] = int(topic_msg_id)
    _sync_index.setdefault(int(dm_msg_id), set()).add(int(user_id))
    if len(C.sync_map) > SYNC_MAP_MAX_PAIRS:
        for k in list(C.sync_map)[:500]:
            _forget_sync_pair(topic_msg_id=int(k), save=False)
    C.save_json(C.STATE_PATH, C.state)


def _forget_sync_pair(topic_msg_id=None, user_id=None, dm_msg_id=None, save=True):
    """删一对映射(同步删除后清理,避免下次再查到已删的消息)。"""
    if topic_msg_id is not None:
        pair = C.sync_map.pop(str(topic_msg_id), None)
        if pair:
            _u, _d = pair[1], pair[2]
            if pair[0] == "in":
                C.sync_rev.pop(f"{_u}:{_d}", None)
            s = _sync_index.get(_d)
            if s:
                s.discard(_u)
                if not s:
                    _sync_index.pop(_d, None)
    elif user_id is not None and dm_msg_id is not None:
        tid = C.sync_rev.pop(f"{user_id}:{dm_msg_id}", None)
        if tid is not None:
            C.sync_map.pop(str(tid), None)
        s = _sync_index.get(int(dm_msg_id))
        if s:
            s.discard(int(user_id))
            if not s:
                _sync_index.pop(int(dm_msg_id), None)
    if save:
        C.save_json(C.STATE_PATH, C.state)


def _topic_user(topic_id):
    """话题 ID 反查用户 ID(编辑/删除同步要知道往哪个私聊发)。"""
    for uid, tid in C.topics.items():
        if int(tid) == int(topic_id):
            return int(uid)
    return None


async def _mark_dm_read(user_id, dm_id):
    """对方私聊消息已进话题,标为已读:对方那边那条消息的勾变双勾。
    失败只记日志,不影响中继。"""
    try:
        await C.user_client.send_read_acknowledge(user_id, max_id=int(dm_id))
    except Exception as e:
        C.log(f"标已读失败 user={user_id} dm={dm_id}: {e!r}")


async def _mark_topic_read(user_id, topic_id, max_topic_msg_id):
    """对方已读私聊 -> 把话题里对应的消息标为已读:你的话题消息变双勾。
    先按话题标已读(messages.readDiscussion,话题是 thread,msg_id=话题号);
    服务器不接受时退回整群标已读(channels.readHistory)。"""
    try:
        await C.user_client(ReadDiscussionRequest(
            peer=C.GROUP_ID, msg_id=int(topic_id), read_max_id=int(max_topic_msg_id)))
    except Exception:
        try:
            await C.user_client.send_read_acknowledge(C.GROUP_ID, max_id=int(max_topic_msg_id))
        except Exception as e2:
            C.log(f"已读同步失败 user={user_id} topic={topic_id}: {e2!r}")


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


def _reactions_to_tl(keys):
    out = []
    for k in sorted(keys, key=lambda x: (x[0], str(x[1]))):
        if k[0] == "e":
            out.append(ReactionEmoji(emoticon=k[1]))
        elif k[0] == "c":
            out.append(ReactionCustomEmoji(document_id=int(k[1])))
    return out


async def _apply_reaction(peer, msg_id, keys, side):
    """把本账号在 (peer, msg_id) 上的贴表情设成 keys(空集=全部取消)。
    先乐观更新 reaction_mine 防自己触发的更新回环,失败再还原。"""
    old = reaction_mine.get((side, int(msg_id)), set())
    reaction_mine[(side, int(msg_id))] = set(keys)
    try:
        if keys:
            await C.user_client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=_reactions_to_tl(keys)))
        else:
            await C.user_client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=None))
    except Exception as e:
        reaction_mine[(side, int(msg_id))] = old
        C.log(f"反应同步失败 {side} msg={msg_id}: {e!r}")


async def on_bot_edited(event):
    """机器人侧看到用户在话题里编辑了自己发过的消息 -> 同步编辑对方私聊里的对应消息。
    只注册在 bot 侧(userbot 侧也会收到同一条编辑,注册两边会重复执行)。"""
    msg = event.message
    if event.chat_id != C.GROUP_ID:
        return
    sender = await event.get_sender()
    if sender is None or sender.id != C.ME_ID:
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
    if msg.id in C.skip_bot_relay:
        return  # 服务自己发进话题的消息不参与同步
    pair = C.sync_map.get(str(msg.id))
    if not pair or pair[0] != "out":
        return  # 没映射(启动前发的),或对方发来的副本(不替对方改他原消息)
    user_id = _topic_user(topic_id)
    if user_id is None or pair[1] != user_id:
        return
    dm_id = pair[2]
    try:
        new_text = getattr(msg, "text", None) or ""
        media = getattr(msg, "media", None)
        if isinstance(media, MessageMediaWebPage):
            media = None
        if media:
            if not new_text:
                return  # 媒体消息只改了图/清了说明,没法同步
            await C.user_client.edit_message(user_id, dm_id, text=new_text)
        elif new_text:
            try:
                await C.user_client.edit_message(
                    user_id, dm_id, text=new_text,
                    formatting_entities=getattr(msg, "entities", None) or None,
                )
            except Exception:
                await C.user_client.edit_message(user_id, dm_id, text=new_text)
        else:
            return
        C.log(f"编辑已同步 topic={topic_id} msg={msg.id} -> user={user_id} dm={dm_id}")
    except Exception as e:
        C.log(f"编辑同步失败 topic={topic_id} msg={msg.id}: {e!r}")


async def on_user_edited(event):
    """对方在私聊里编辑了消息 -> 同步编辑话题里的对应副本(机器人发的,用 bot 改)。"""
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None or getattr(sender, "bot", False):
        return
    if is_replay(event.message):
        return
    topic_msg_id = C.sync_rev.get(f"{sender.id}:{event.message.id}")
    if not topic_msg_id:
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
        if media:
            await C.bot_client.edit_message(
                C.GROUP_ID, topic_msg_id, text=new_text)
        else:
            try:
                await C.bot_client.edit_message(
                    C.GROUP_ID, topic_msg_id, text=new_text,
                    formatting_entities=getattr(event.message, "entities", None) or None,
                )
            except Exception:
                await C.bot_client.edit_message(
                    C.GROUP_ID, topic_msg_id, text=new_text)
        C.log(f"对方编辑已同步 user={sender.id} dm={event.message.id} -> topic msg={topic_msg_id}")
    except Exception as e:
        C.log(f"对方编辑同步失败 user={sender.id} dm={event.message.id}: {e!r}")


async def on_bot_deleted(event):
    """群里删除同步:只注册在 bot 侧(userbot 侧也会收到同一条删除,注册两边会重复执行)。
    用户删自己发的消息 -> 删对方私聊里的对应消息;
    删的是对方发来的副本时只清映射,不删对方原消息。"""
    chat_id = getattr(event, "chat_id", None)
    if chat_id != C.GROUP_ID:
        return
    deleted = list(getattr(event, "deleted_ids", []) or [])
    if not deleted:
        return
    changed = False
    for mid in deleted:
        pair = C.sync_map.get(str(mid))
        if not pair:
            continue
        if pair[0] == "out":
            try:
                await C.user_client.delete_messages(pair[1], pair[2])
                C.log(f"删除已同步 topic msg={mid} -> user={pair[1]} dm={pair[2]}")
            except Exception as e:
                C.log(f"删除同步失败 topic msg={mid}: {e!r}")
        # "in" 的只清映射,不删对方原消息
        _forget_sync_pair(topic_msg_id=mid, save=False)
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)


async def on_user_deleted(event):
    """私聊删除同步:只注册在 userbot 侧(bot 不在私聊里)。
    对方删自己的消息 -> 删话题里的对应副本;
    对方删的是我发给他的消息时,话题里那条留着(自己的发送记录不替对方擦)。
    群里的删除事件 userbot 侧也会收到,这里直接忽略(归 bot 侧处理)。
    私聊删除事件不带 chat 信息,靠映射反查:一个私聊消息号同时对应多个人时无法定位,直接跳过。"""
    chat_id = getattr(event, "chat_id", None)
    if chat_id is not None:
        return
    deleted = list(getattr(event, "deleted_ids", []) or [])
    if not deleted:
        return
    changed = False
    for mid in deleted:
        users = _sync_index.get(int(mid), set())
        if len(users) != 1:
            if len(users) > 1:
                C.log(f"私聊删除无法定位:消息号 {mid} 同时对应 {len(users)} 个人,跳过")
            continue
        user_id = next(iter(users))
        topic_msg_id = C.sync_rev.get(f"{user_id}:{mid}")
        if not topic_msg_id:
            continue  # 对方删的是我发给他的消息,话题里那条留着不动
        try:
            await C.user_client.delete_messages(C.GROUP_ID, topic_msg_id)
            C.log(f"对方删除已同步 user={user_id} dm={mid} -> topic msg={topic_msg_id}")
        except Exception as e:
            C.log(f"对方删除同步失败 user={user_id} dm={mid}: {e!r}")
        _forget_sync_pair(user_id=user_id, dm_msg_id=mid, save=False)
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)


async def on_user_read(event):
    """对方已读私聊 -> 把话题里对应的消息标为已读,你的话题消息变双勾。
    只注册在 userbot 侧(私聊是 userbot 的会话)。只处理私聊;群里的已读事件不处理。
    靠映射找已读到的最远一条话题消息,按话题标已读(见 _mark_topic_read)。
    只有本次启动后发出的消息才有映射,旧消息已读了也同步不了。"""
    if getattr(event, "contents", False):
        return  # 内容已读(语音播放等),不是消息已读
    if not event.is_private:
        return
    user_id = event.chat_id
    if not user_id or user_id == C.ME_ID:
        return
    max_dm = event.max_id
    if not max_dm:
        return
    topic_id = C.topics.get(str(user_id))
    if not topic_id:
        return
    max_topic = 0
    for tmid, pair in list(C.sync_map.items()):
        if pair[0] == "out" and pair[1] == user_id and pair[2] <= max_dm:
            max_topic = max(max_topic, int(tmid))
    if not max_topic:
        return
    await _mark_topic_read(user_id, topic_id, max_topic)


async def on_user_reaction(event):
    """贴表情同步:双击消息贴的表情(❤️👍等)在话题和私聊之间双向同步。
    Telethon 没有现成的反应事件,用 Raw 接 UpdateMessageReactions。
    更新给的是聚合计数,先减掉本账号自己贴过的(reaction_mine),剩下的就是
    对方贴的,再原样贴到对面;两边最终收敛成所有表情的并集,删除同理。
    只注册在 userbot 侧(userbot 同时在群和私聊里)。只有本次启动后发出
    的消息才有映射,旧消息贴表情同步不了。"""
    update = event
    if not isinstance(update, UpdateMessageReactions):
        return
    peer = update.peer
    msg_id = int(update.msg_id)
    results = update.reactions.results if getattr(update, "reactions", None) else []
    agg = _reaction_keys_from_results(results)
    # 话题里的反应 -> 同步到私聊
    if isinstance(peer, PeerChannel):
        group_channel_id = abs(C.GROUP_ID) - 1000000000000 if C.GROUP_ID and C.GROUP_ID < -1000000000000 else None
        if group_channel_id is None or int(peer.channel_id) != group_channel_id:
            return
        top_msg_id = getattr(update, "top_msg_id", None)
        if not top_msg_id:
            return  # 不在话题里(主群),没有映射
        pair = C.sync_map.get(str(msg_id))
        if not pair:
            return
        user_id, dm_msg_id = int(pair[1]), int(pair[2])
        mine = reaction_mine.get(("t", msg_id), set())
        other = agg - mine  # 你贴的
        target = reaction_mine.get(("d", dm_msg_id), set())
        if other == target:
            return  # 已同步,无变化(也是防回环)
        await _apply_reaction(user_id, dm_msg_id, other, "d")
        return
    # 私聊里的反应 -> 同步到话题
    if isinstance(peer, PeerUser):
        user_id = int(peer.user_id)
        if not user_id or user_id == C.ME_ID:
            return
        topic_msg_id = None
        for tmid, pair in list(C.sync_map.items()):
            if int(pair[1]) == user_id and int(pair[2]) == msg_id:
                topic_msg_id = int(tmid)
                break
        if not topic_msg_id:
            return
        mine = reaction_mine.get(("d", msg_id), set())
        other = agg - mine  # 陌生人贴的
        target = reaction_mine.get(("t", topic_msg_id), set())
        if other == target:
            return
        await _apply_reaction(C.GROUP_ID, topic_msg_id, other, "t")
        return


# ---------- 陌生人私聊 -> 话题(机器人发) ----------

async def post_inbound(sender, msg, topic_id):
    rt = getattr(msg, "reply_to", None)
    quote_dm = getattr(rt, "reply_to_msg_id", None) if rt else None
    anchor = resolve_anchor(quote_dm)
    reply_to = anchor or topic_id
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    is_todo = media is not None and getattr(media, "todo", None) is not None
    sent = None
    if media is None or is_todo:
        text = message_text(msg) if is_todo else (msg.text or "")
        entities = None if is_todo else (msg.entities or None)
        try:
            sent = await C.bot_client.send_message(
                C.GROUP_ID, text, reply_to=reply_to, formatting_entities=entities
            )
        except Exception:
            sent = await C.bot_client.send_message(C.GROUP_ID, text, reply_to=reply_to)
    elif getattr(media, "poll", None) is not None or getattr(media, "dice", None) is not None \
            or getattr(media, "contact", None) is not None or getattr(media, "geo", None) is not None \
            or getattr(media, "venue", None) is not None:
        # 投票/骰子/联系人/位置等小众类型:机器人重发不了,userbot 直接原生转发(无引用框)
        result = await C.user_client(
            ForwardMessagesRequest(
                from_peer=sender.id,
                id=[msg.id],
                to_peer=C.GROUP_ID,
                top_msg_id=topic_id,
                random_id=[random.getrandbits(63)],
            )
        )
        updates = getattr(result, "updates", [])
        if not isinstance(updates, list):
            updates = getattr(updates, "updates", [])
        for upd in updates:
            m = getattr(upd, "message", None)
            if m is not None and getattr(m, "id", None):
                sent = m
                C.skip_bot_relay.add(m.id)
    else:
        # 常规媒体:转发到中转群(静默,已归档,不打扰)-> 机器人重发进话题 -> 删中转消息
        # 未配置中转群时回退旧方式:转发给机器人私聊中转(2026-11-26)
        handoff_peer = C.HANDOFF_PEER if C.HANDOFF_PEER is not None else C.BOT_PEER
        async with C.inbound_lock:
            await C.user_client(
                ForwardMessagesRequest(
                    from_peer=sender.id,
                    id=[msg.id],
                    to_peer=handoff_peer,
                    random_id=[random.getrandbits(63)],
                    silent=True,
                )
            )
            bot_msg = await asyncio.wait_for(C.inbound_q.get(), timeout=30)
            try:
                sent = await C.bot_client.send_file(
                    C.GROUP_ID,
                    bot_msg.media,
                    caption=bot_msg.text or None,
                    formatting_entities=bot_msg.entities or None,
                    reply_to=reply_to,
                )
            except Exception:
                sent = await C.bot_client.send_file(
                    C.GROUP_ID, bot_msg.media, caption=bot_msg.text or None, reply_to=reply_to
                )
            try:
                await C.user_client.delete_messages(handoff_peer, [bot_msg.id])
            except Exception:
                pass
    if sent is not None and getattr(sent, "id", None):
        C.fwd_map[str(sent.id)] = msg.id
        _cap(C.fwd_map)
        C.save_json(C.STATE_PATH, C.state)
        _remember_sync_pair(sent.id, sender.id, msg.id, "in")
        if getattr(C, "mark_read_on_forward", False):
            await _mark_dm_read(sender.id, msg.id)
    C.dedup_log(f"转发私聊 user={sender.id} -> topic={topic_id} msg={msg.id}")
    C.log(f"已发话题 user={sender.id} topic={topic_id} msg={msg.id}")


# ---------- Nolan 话题回复 -> 对方(userbot 发) ----------

async def send_outbound(msg, user_id, topic_id):
    quote_dm = resolve_quote_dm(msg.reply_to_msg_id) if msg.reply_to_msg_id else None
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    sent_dm = None
    if media is None:
        text = msg.text or ""
        if not text:
            return
        try:
            sent_dm = await C.user_client.send_message(
                user_id, text, formatting_entities=msg.entities or None, reply_to=quote_dm
            )
        except Exception:
            sent_dm = await C.user_client.send_message(user_id, text)
    else:
        # 媒体:userbot 直接从话题取原图重发给对方,不经机器人私聊中转(2026-11-26);
        # 取不到时回退旧中转(机器人转发给 Nolan 账号 -> userbot 重发 -> 删中转消息)
        async with C.outbound_lock:
            src = None
            try:
                src = await C.user_client.get_messages(C.GROUP_ID, ids=msg.id)
            except Exception:
                src = None
            if src is not None and getattr(src, "media", None):
                try:
                    sent_dm = await C.user_client.send_file(
                        user_id,
                        src.media,
                        caption=src.text or None,
                        formatting_entities=src.entities or None,
                        reply_to=quote_dm,
                    )
                except Exception:
                    sent_dm = await C.user_client.send_file(
                        user_id, src.media, caption=src.text or None
                    )
            else:
                await C.bot_client(
                    ForwardMessagesRequest(
                        from_peer=C.GROUP_ID,
                        id=[msg.id],
                        to_peer=C.ME_ID,
                        random_id=[random.getrandbits(63)],
                        silent=True,
                    )
                )
                my_msg = await asyncio.wait_for(C.outbound_q.get(), timeout=30)
                try:
                    sent_dm = await C.user_client.send_file(
                        user_id,
                        my_msg.media,
                        caption=my_msg.text or None,
                        formatting_entities=my_msg.entities or None,
                        reply_to=quote_dm,
                    )
                except Exception:
                    sent_dm = await C.user_client.send_file(
                        user_id, my_msg.media, caption=my_msg.text or None
                    )
                try:
                    await C.user_client.delete_messages(C.BOT_PEER, [my_msg.id])
                except Exception:
                    pass
    if sent_dm is not None and getattr(sent_dm, "id", None):
        C.sent_map[str(sent_dm.id)] = msg.id
        _cap(C.sent_map)
        C.save_json(C.STATE_PATH, C.state)
        _remember_sync_pair(msg.id, user_id, sent_dm.id, "out")
    C.log(f"回复已发出 topic={topic_id} -> user={user_id}")


async def handle_dm_command(msg, text, from_topic_id):
    """/dm @用户名 [消息]:主动私聊陌生人(2026-11-29)。建话题+以本号发首条,回复自动进话题。"""
    async def note(t, tid=None):
        target = tid or from_topic_id
        if target and int(target) != 1:
            sent_note = await C.bot_client.send_message(C.GROUP_ID, t, reply_to=target)
        else:
            sent_note = await C.bot_client.send_message(C.GROUP_ID, t)

    rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not rest:
        await note("用法:/dm @用户名 你想说的话(只发 /dm @用户名 则先建话题)")
        return
    parts = rest.split(None, 1)
    target = parts[0]
    body = parts[1].strip() if len(parts) > 1 else ""
    try:
        if target.lstrip("@").isdigit():
            entity = await C.user_client.get_entity(int(target.lstrip("@")))
        else:
            entity = await C.user_client.get_entity(target)
    except Exception as e:
        await note(f"⚠️ 找不到这个人:{target}({e})")
        return
    if entity is None or getattr(entity, "bot", False):
        await note("⚠️ 对方是机器人或无法识别,没法私聊")
        return
    if entity.id == C.ME_ID:
        await note("⚠️ 不能给自己发")
        return
    if str(entity.id) in C.blocked:
        await note(f"⚠️ {display_name(entity)} 在拉黑名单里,先 /unblock {entity.id} 再发")
        return
    is_new_topic = str(entity.id) not in C.topics
    try:
        topic_id = await ensure_topic(entity)
    except Exception as e:
        await note(f"⚠️ 建话题失败:{e}")
        return
    if is_new_topic and is_contact_user(entity):
        await backfill_history(entity, topic_id)
    if not body:
        await note(f"✅ 已建好 {display_name(entity)} 的话题,去里面打字就能聊了")
        return
    try:
        sent = await C.user_client.send_message(entity.id, body)
    except Exception as e:
        await note(f"⚠️ 发送失败:{e}")
        return
    try:
        copy_msg = await C.bot_client.send_message(C.GROUP_ID, f"📤 我:{body}", reply_to=topic_id)
        if getattr(sent, "id", None):
            C.sent_map[str(sent.id)] = copy_msg.id
            _cap(C.sent_map)
            C.save_json(C.STATE_PATH, C.state)
    except Exception:
        pass
    C.log(f"主动私聊 user={entity.id} topic={topic_id} msg={getattr(sent, 'id', '?')}")
    await note(f"✅ 已发给 {display_name(entity)},去他的话题里继续聊")



async def backfill_history(entity, topic_id, limit=50, exclude_id=None):
    """联系人首次建话题时补历史:最近 limit 条私聊按时间顺序补进话题(双向,2026-11-29)。"""
    forwarded = set(C.fwd_map.values())
    msgs = []
    async for m in C.user_client.iter_messages(entity, limit=limit):
        if getattr(m, "action", None) is not None:
            continue
        if exclude_id is not None and m.id == exclude_id:
            continue
        if not m.out and m.id in forwarded:
            continue
        msgs.append(m)
    count = 0
    for m in reversed(msgs):
        try:
            if m.out:
                text = (m.text or "").strip()
                if not text:
                    text = "[媒体消息]"
                copy_msg = await C.bot_client.send_message(
                    C.GROUP_ID, f"📤 我:{text}", reply_to=topic_id
                )
                C.sent_map[str(m.id)] = copy_msg.id
                _cap(C.sent_map)
            else:
                await post_inbound(entity, m, topic_id)
            count += 1
            await asyncio.sleep(0.3)
        except Exception as e:
            C.log(f"补历史失败 user={entity.id} msg={m.id}: {e!r}")
    if count:
        C.save_json(C.STATE_PATH, C.state)
    C.log(f"联系人补历史 user={entity.id} topic={topic_id} 补发 {count} 条")
    return count


async def execute_command(cmd, arg, user_id, topic_id):
    async def note(text):
        await C.bot_client.send_message(C.GROUP_ID, text, reply_to=topic_id)

    if cmd == "/blocklist":
        if not C.blocked:
            await note("🚫 拉黑名单是空的")
        else:
            lines = ["🚫 拉黑名单:"]
            for uid, info in C.blocked.items():
                lines.append(f"• {info.get('name', '?')}(ID {uid}) {info.get('at', '')}")
            lines.append("解除:在对方的话题里发 /unblock,或在任意话题发 /unblock <ID>")
            await note("\n".join(lines))
        return
    if cmd == "/unblock" and arg and str(arg).isdigit():
        arg = str(arg)
        if arg in C.blocked:
            info = C.blocked.pop(arg)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(int(arg))
            await note(
                f"✅ 已解除拉黑 {info.get('name', '')}(ID {arg}),"
                "对方已移出 Telegram 黑名单,私聊会重新转发进来"
            )
            C.log(f"解除拉黑 user={arg}")
        else:
            await note(f"ℹ️ ID {arg} 不在拉黑名单里")
        return
    if not user_id:
        await note("⚠️ 请在某个陌生人的话题里发这个命令")
        return
    key = str(user_id)
    if cmd == "/block":
        await _do_block(user_id)
    elif cmd == "/report":
        await _do_block(user_id, report=True)
    elif cmd == "/unblock":
        if key in C.blocked:
            info = C.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(user_id)
            await note(
                f"✅ 已解除拉黑 {info.get('name', '')}(ID {user_id}),"
                "对方已移出 Telegram 黑名单,私聊会重新转发进来"
            )
            C.log(f"解除拉黑 user={user_id}")
        else:
            await note("ℹ️ 这个人不在拉黑名单里")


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


async def resolve_siy_target(query):
    """解析 siy 后面的名字,返回 (user, candidates)。
    user 不为 None 时是唯一匹配;candidates 是多候选时的列表。"""
    query = (query or "").strip()
    if not query:
        return None, []
    if query.isdigit():
        try:
            return await C.user_client.get_entity(int(query)), []
        except Exception:
            return None, []
    uname = query[1:] if query.startswith("@") else query
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname):
        try:
            return await C.user_client.get_entity(uname), []
        except Exception:
            pass
    candidates = []
    seen = set()
    try:
        async for dlg in C.user_client.iter_dialogs(limit=500):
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
            res = await C.user_client(SearchRequest(q=query, limit=10))
            for u in getattr(res, "users", []) or []:
                if getattr(u, "id", None) not in seen:
                    seen.add(u.id)
                    candidates.append(u)
        except Exception as e:
            C.log(f"siy 全局搜索失败: {e!r}")
    if len(candidates) == 1:
        return candidates[0], []
    return None, candidates


def _topic_link(tid):
    """话题直达链接,点开直接进该话题。"""
    group_num = str(abs(C.GROUP_ID))
    if group_num.startswith("100"):
        group_num = group_num[3:]
    return f"https://t.me/c/{group_num}/{tid}"


async def _auto_delete_link(chat_id, msg_id, delay=LINK_DELETE_DELAY):
    """话题链接消息到点自动删。"""
    await asyncio.sleep(delay)
    try:
        await C.user_client.delete_messages(chat_id, msg_id)
    except Exception as e:
        C.log(f"自动删除话题链接失败: {e!r}")


async def _topic_note(text, topic_id):
    """往话题里发一条提示(机器人身份);General 话题(topic 1)不带 reply_to。"""
    if topic_id and int(topic_id) != 1:
        return await C.bot_client.send_message(C.GROUP_ID, text, reply_to=int(topic_id))
    return await C.bot_client.send_message(C.GROUP_ID, text)


async def handle_siy_command(topic_id, query):
    """处理 siy 名字:解析对方,开新话题,回确认(带话题直达链接)。
    开话题本身不给对方发任何消息,对方只在用户在新话题里打字后才收到私聊。
    名字支持:纯数字 ID、@用户名、裸用户名、显示名(搜本地会话+全局搜索)。"""
    query = (query or "").strip()

    async def note(msg):
        await _topic_note(msg, topic_id)

    if not query:
        await note("用法: siy 对方名字 (用户名、ID 或显示名)\n"
                   "例: siy someone 或 siy 123456")
        return
    user, candidates = await resolve_siy_target(query)
    if user is not None:
        if getattr(user, "bot", False) or user.id == C.ME_ID:
            await note("⚠️ 机器人和自己没法开话题私聊")
            return
        if str(user.id) in C.blocked:
            await note(f"⚠️ {display_name(user)}(ID {user.id}) 在拉黑名单里,"
                       "先 /unblock 再开话题")
            return
        try:
            tid = await ensure_topic(user)
        except Exception as e:
            await note(f"⚠️ 开话题失败: {e}")
            return
        uname = f"@{user.username}" if getattr(user, "username", None) else "(无用户名)"
        await note(
            f"✅ 已开新话题: {display_name(user)} {uname} (ID {user.id})\n"
            f"点这里进入: {_topic_link(tid)}\n"
            "直接在那个话题里打字,就会私聊发给对方"
        )
        C.log(f"siy 开话题 user={user.id} topic={tid} query={query!r}")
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


async def handle_reply_siy(event):
    """回复 siy:在任何群里回复别人消息,只发 siy,就给被回复的人开/续话题。
    成功后把群里那条 siy 原地改成话题链接,LINK_DELETE_DELAY 秒后自动删。
    返回 True 表示这条就是回复 siy 触发;False 表示不是有效的回复触发。"""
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
    if getattr(sender, "bot", False) or sender.id == C.ME_ID:
        return False
    if str(sender.id) in C.blocked:
        return False
    try:
        existed = str(sender.id) in C.topics
        tid = await ensure_topic(sender)
        uname = f"@{sender.username}" if getattr(sender, "username", None) else "(无用户名)"
        verb = "已在旧话题继续" if existed else "已开新话题"
        await C.bot_client.send_message(
            C.GROUP_ID,
            f"✅ {verb}: {display_name(sender)} {uname} (ID {sender.id})\n"
            f"点这里进入: {_topic_link(tid)}\n"
            "直接在那个话题里打字,就会私聊发给对方",
            reply_to=tid,
        )
        link_text = (
            f"✅ {'旧话题' if existed else '已开话题'}: {display_name(sender)}\n"
            f"点这里进入: {_topic_link(tid)}"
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
            asyncio.create_task(_auto_delete_link(event.chat_id, event.message.id))
        C.log(f"回复 siy 开话题 user={sender.id} topic={tid} chat={event.chat_id}")
    except Exception as e:
        C.log(f"回复 siy 处理失败 user={sender.id}: {e!r}")
    return True


async def on_user_outgoing(event):
    """号端发出的消息(只处理群里):回复 siy 触发。
    中继群话题里的正常回复由机器人侧处理,这里只认回复 siy。"""
    if not event.is_group:
        return
    if is_replay(event.message):
        return
    text = (event.message.text or "").strip()
    if getattr(C, "siy_enabled", True) and text.lower() == "siy":
        await handle_reply_siy(event)


async def handle_topics_command(topic_id):
    """/topics:只列群里现有的话题(昵称+@用户名+ID+直达链接),人多时找话题不用翻。
    已删话题的旧映射、已拉黑的人都不列(2026-12-02)。"""
    # 群里实际存在的话题
    existing = set()
    try:
        offset_date = None
        offset_id = 0
        offset_topic = 0
        while True:
            res = await C.user_client(GetForumTopicsRequest(
                peer=C.GROUP_ID, offset_date=offset_date,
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
    # 官方黑名单(有些人是直接 BlockRequest 拉黑的,state 里没记)
    official_blocked = set()
    try:
        blk = await C.user_client(GetBlockedRequest(offset=0, limit=100))
        for b in getattr(blk, "blocked", []):
            pid = getattr(b.peer_id, "user_id", None)
            if pid:
                official_blocked.add(str(pid))
    except Exception:
        pass
    blocked = C.state.get("blocked", {})
    items = [
        (uid, tid) for uid, tid in sorted(C.topics.items(), key=lambda kv: int(kv[1]))
        if uid not in blocked and uid not in official_blocked
        and (existing is None or int(tid) in existing)
    ]
    if not items:
        await _topic_note("还没有任何话题", topic_id)
        return
    lines = [f"📋 共 {len(items)} 个话题:"]
    for uid, tid in items:
        name = C.titles.get(uid)
        username = None
        try:
            ent = await C.user_client.get_entity(int(uid))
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
        lines.append(f"◆ {name} {uname} (ID {uid})\n{_topic_link(tid)}")
    sent = await _topic_note("\n\n".join(lines), topic_id)
    # 列表 5 分钟后自动删,不占地方(2026-12-02)
    asyncio.create_task(_delete_later(C.bot_client, [sent.id], 300))


# ---------- 事件 ----------

async def on_user_incoming(event):
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None:
        return
    if sender.id == C.BOT_ID:
        # 机器人转发来的媒体(Nolan 话题回复的中转)
        if getattr(event.message, "fwd_from", None) is not None:
            await C.outbound_q.put(event.message)
        return
    if getattr(sender, "bot", False):
        return
    if sender.id in C.IGNORE_IDS:
        return
    is_contact = is_contact_user(sender)
    if str(sender.id) in C.blocked:
        C.log(f"已拉黑,丢弃私聊 user={sender.id}")
        return
    if is_replay(event.message):
        C.log(f"跳过重放的旧私聊 user={sender.id} msg={event.message.id}")
        return
    key = str(sender.id)
    # 广告隔离复查:联系人/已有话题免检;已被隔离的发信人直接进隔离复查。
    # 新陌生人首条消息再叠加行为信号分(带链接/转发/媒体带链接)。
    if not is_contact and key not in C.topics:
        score, reasons = ad_score(message_text(event.message))
        if key not in C.quarantined:
            bscore, breasons = _behavior_score(event.message)
            score += bscore
            reasons += breasons
        if key in C.quarantined or score >= 3 or C.is_spam(message_text(event.message)) or _emoji_ad(event.message):
            if await quarantine_message(sender, event.message, score, reasons):
                return
            # 隔离失败(比如话题创建失败)时按正常流程转发,不丢消息。
    try:
        is_new_topic = str(sender.id) not in C.topics
        topic_id = await ensure_topic(sender)
        await maybe_rename_topic(sender, topic_id)
        if is_new_topic and is_contact:
            await backfill_history(sender, topic_id, exclude_id=event.message.id)
        await post_inbound(sender, event.message, topic_id)
    except Exception as e:
        C.log(f"发话题失败 user={getattr(sender, 'id', '?')}: {e!r}")


async def on_bot_incoming(event):
    msg = event.message
    if event.is_private:
        sender = await event.get_sender()
        if sender is not None and sender.id == C.ME_ID:
            if getattr(msg, "fwd_from", None) is not None:
                await C.inbound_q.put(msg)
        return
    if C.HANDOFF_ID and event.chat_id == int(C.HANDOFF_ID):
        # 中转群:陌生人媒体经此交给机器人重发进话题(2026-11-26)
        sender = await event.get_sender()
        if sender is not None and sender.id == C.ME_ID:
            if getattr(msg, "fwd_from", None) is not None:
                await C.inbound_q.put(msg)
        return
    if event.chat_id != C.GROUP_ID:
        return
    if getattr(msg, "action", None) is not None:
        return
    if msg.id in C.skip_bot_relay:
        C.skip_bot_relay.discard(msg.id)
        return
    sender = await event.get_sender()
    if sender is None or sender.id != C.ME_ID:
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
    if first_cmd == "/dm":
        if not getattr(C, "dm_enabled", True):
            try:
                note = await C.bot_client.send_message(
                    C.GROUP_ID, "⚠️ 主动私聊已关闭(relay.json 里把 dm_enabled 设为 true 开启)",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        _del_cmd(msg)
        await handle_dm_command(msg, text0, int(topic_id))
        return
    if first_cmd == "/topics":
        _del_cmd(msg)
        await handle_topics_command(int(topic_id))
        return
    if first_cmd == "/reload":
        _del_cmd(msg)
        ok, info = await C.request_reload()
        await C.bot_client.send_message(
            C.GROUP_ID,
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
                    C.GROUP_ID, "⚠️ siy 开话题已关闭(relay.json 里把 siy_enabled 设为 true 开启)",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        _del_cmd(msg)
        await handle_siy_command(int(topic_id), m.group(1) if m else "")
        return
    # 隔离复查话题里的带 ID 命令:/block <id> /unblock <id> /release <id> /report <id>
    if int(topic_id) == C.state.get("spam_topic"):
        parts0 = text0.split()
        if len(parts0) == 2 and parts0[0].split("@")[0].lower() in ("/block", "/unblock", "/release", "/report") \
                and parts0[1].isdigit():
            _del_cmd(msg)
            await quarantine_command(int(topic_id), int(parts0[1]), parts0[0].split("@")[0].lower())
            return
    user_id = None
    for uid, tid in C.topics.items():
        if int(tid) == int(topic_id):
            user_id = int(uid)
            break
    if user_id is None:
        return  # Muse 空间等其他话题,不碰
    text = (msg.text or "").strip()
    if text.startswith("."):
        return  # MiBot 命令
    parts = text.split()
    cmd = parts[0].split("@")[0].lower() if parts else ""
    arg = parts[1] if len(parts) > 1 else None
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    if not media and cmd in ("/block", "/unblock", "/blocklist", "/report"):
        _del_cmd(msg)
        await execute_command(cmd, arg, user_id, int(topic_id))
        return
    try:
        await send_outbound(msg, user_id, int(topic_id))
    except Exception as e:
        C.log(f"回复失败 topic={topic_id} user={user_id}: {e!r}")
        try:
            await C.bot_client.send_message(
                C.GROUP_ID, f"⚠️ 回复发送失败:{e}", reply_to=int(topic_id)
            )
        except Exception:
            pass


