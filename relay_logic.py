"""relay3 逻辑层(可热重载,2026-11-29 拆分):转发/过滤/命令。

核心 relay3.py 负责连接与状态,通过 register(C) 注入上下文 C。
改本文件(或 spam_filter.py)后核心会自动重载,连接不断、不用重启。
手动重载:在任意话题发 /reload。
"""

import asyncio
import random
import time

from telethon import events
from telethon.tl.functions.contacts import BlockRequest, UnblockRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import (
    CreateForumTopicRequest,
    EditForumTopicRequest,
    ForwardMessagesRequest,
)
from telethon.tl.types import InputFolderPeer, MessageActionTopicCreate, MessageMediaWebPage

C = None  # 核心注入的上下文(register 时赋值)


def register(ctx):
    global C
    C = ctx
    ctx.user_client.add_event_handler(on_user_incoming, events.NewMessage(incoming=True))
    ctx.bot_client.add_event_handler(on_bot_incoming, events.NewMessage(incoming=True))
    old_task = getattr(ctx, "_update_task", None)
    if old_task is not None:
        old_task.cancel()
    ctx._update_task = asyncio.create_task(_update_loop())
    return [(ctx.user_client, on_user_incoming), (ctx.bot_client, on_bot_incoming)]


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
    """纯自定义表情拼字的 ToDo 广告(2026-12-01 漏网:ToDo 标题/条目全是 ✨ 占位
    + MessageEntityCustomEmoji,真实文案在表情图里,文本过滤看不见)。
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
    """延迟删除群消息(/dm 命令 1 秒、提示 10 秒,2026-11-29)。"""
    await asyncio.sleep(delay)
    try:
        await client.delete_messages(C.GROUP_ID, msg_ids)
    except Exception as e:
        C.log(f"自动删除失败 ids={msg_ids}: {e!r}")


async def maybe_archive(user):
    if is_contact_user(user):
        return
    try:
        peer = await C.user_client.get_input_entity(user)
        await C.user_client(
            EditPeerFoldersRequest(
                folder_peers=[InputFolderPeer(peer=peer, folder_id=1)]
            )
        )
        C.log(f"已自动归档非联系人私聊 user={user.id}")
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")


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
            "命中广告关键词的私聊会被转到这里,不单独建话题,并自动拉入 Telegram 官方黑名单。\n"
            "偶尔扫一眼,误杀的正常消息请在任意话题发 /unblock <对方ID> 解除拉黑,再去原私聊里回复。"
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
            f"—— 直接在这个话题里打字/发图回复,就会以本号名义发给对方 ——\n"
            f"拉黑此人:发 /block(解除 /unblock,看名单 /blocklist)"
        )
        await C.bot_client.send_message(C.GROUP_ID, header, reply_to=topic_id)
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
    C.dedup_log(f"转发私聊 user={sender.id} -> topic={topic_id} msg={msg.id}")
    C.log(f"已发话题 user={sender.id} topic={topic_id} msg={msg.id}")


# ---------- 话题回复 -> 对方(userbot 发) ----------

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
        # 取不到时回退旧中转(机器人转发给你的账号 -> userbot 重发 -> 删中转消息)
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
    C.log(f"回复已发出 topic={topic_id} -> user={user_id}")


async def handle_dm_command(msg, text, from_topic_id):
    """/dm @用户名 [消息]:主动私聊陌生人(2026-11-29)。建话题+以本号发首条,回复自动进话题。"""
    async def note(t, tid=None):
        target = tid or from_topic_id
        if target and int(target) != 1:
            sent_note = await C.bot_client.send_message(C.GROUP_ID, t, reply_to=target)
        else:
            sent_note = await C.bot_client.send_message(C.GROUP_ID, t)
        asyncio.create_task(_delete_later(C.bot_client, [sent_note.id], 10))

    rest = text[3:].strip()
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
        await note(
            f"🚫 已拉黑 {name}(ID {user_id})\n"
            "对方已拉入 Telegram 官方黑名单,无法再给你发消息。\n"
            "解除:在这个话题发 /unblock"
        )
        C.log(f"拉黑 user={user_id}")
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


# ---------- 事件 ----------

async def on_user_incoming(event):
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None:
        return
    if sender.id == C.BOT_ID:
        # 机器人转发来的媒体(话题回复的中转)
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
    if not is_contact and str(sender.id) not in C.topics and (C.is_spam(message_text(event.message)) or _emoji_ad(event.message)):
        try:
            topic_id = await ensure_spam_topic()
            await _forward_spam(sender, event.message.id, topic_id)
            C.dedup_log(f"垃圾私聊 user={sender.id} -> spam topic={topic_id} msg={event.message.id}")
            C.log(f"垃圾私聊 user={sender.id} -> spam topic={topic_id} msg={event.message.id}")
            key = str(sender.id)
            if key not in C.blocked:
                C.blocked[key] = {"name": display_name(sender), "at": time.strftime("%Y-%m-%d %H:%M")}
                C.save_json(C.STATE_PATH, C.state)
                await block_user(sender.id)
                C.log(f"垃圾匹配,自动拉黑 user={sender.id}")
            if key not in C.spam_seen:
                C.spam_seen.append(key)
                C.save_json(C.STATE_PATH, C.state)
                await maybe_archive(sender)
        except Exception as e:
            C.log(f"垃圾转发失败 user={sender.id}: {e!r}")
        return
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
    rt = msg.reply_to
    topic_id = None
    if rt is not None:
        topic_id = getattr(rt, "reply_to_top_id", None) or (
            msg.reply_to_msg_id if getattr(rt, "forum_topic", False) else None
        )
    if not topic_id:
        topic_id = 1  # General 话题的消息没有 reply_to 头,按话题 1 处理(仅 /dm、/reload 命令)
    text0 = (msg.text or "").strip()
    if text0.lower() == "/dm" or text0.lower().startswith("/dm "):
        asyncio.create_task(_delete_later(C.user_client, [msg.id], 1))
        await handle_dm_command(msg, text0, int(topic_id))
        return
    if text0.lower() == "/reload":
        ok, info = await C.request_reload()
        await C.bot_client.send_message(
            C.GROUP_ID,
            "✅ 逻辑已热重载" if ok else f"⚠️ 热重载失败,仍用旧逻辑:{info}",
            reply_to=int(topic_id) if int(topic_id) != 1 else None,
        )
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
    if not media and cmd in ("/block", "/unblock", "/blocklist"):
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


