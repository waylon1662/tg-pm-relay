#!/usr/bin/env python3
"""
pm-relay 机器人版(单程序):一个进程里同时登录你的账号(userbot)与机器人。

分工:
  - 陌生人私聊 -> userbot 读 -> 机器人发进话题(机器人身份,引用框)
  - 你的话题回复 -> 机器人读 -> userbot 以你的名义发给对方(引用框)
  - 垃圾私聊 -> userbot 直接转发垃圾话题 + 拉黑 + 归档
  - 媒体经"转发给对方账号再重发"中转(保真),中转消息随即删除,不留痕
  - 两个客户端在同一进程内直接传话,不再走私聊协议,你看不到传话消息

配置: 同目录 relay.json {group_id, api_config, bot_id, bot_username, handoff_group_id(可选), orig_relay_log(可选)}
      同目录 bot-token.txt(机器人 token,chmod 600)
状态: 同目录 state3.json(topics/blocked/spam_seen/spam_topic/fwd_map/sent_map)
会话: relay.session(你的账号)/ bot.session(机器人)
去重记录追加到原版 relay.log,切回原版时补查不会重复转发。
逻辑层在 relay_logic.py,可热重载(改文件自动生效,或话题发 /reload),连接不断。
"""

import asyncio
import importlib
import importlib.util
import json
import os
import random
import sys
import time
import types

from telethon import TelegramClient, events
from telethon.tl.functions.account import UpdateStatusRequest
from telethon.tl.functions.contacts import BlockRequest, UnblockRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import CreateForumTopicRequest, EditForumTopicRequest, ForwardMessagesRequest
from telethon.tl.types import InputFolderPeer, MessageActionTopicCreate, MessageMediaWebPage

import spam_filter
from spam_filter import is_spam

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "relay.json")
STATE_PATH = os.path.join(BASE, "state3.json")
USER_SESSION = os.path.join(BASE, "relay")
BOT_SESSION = os.path.join(BASE, "bot")
TOKEN_PATH = os.path.join(BASE, "bot-token.txt")
ORIG_RELAY_LOG = ""  # 可选:旧版 relay.log 路径(在 relay.json 里 orig_relay_log 配置,留空则不写去重记录)

DEFAULT_IGNORE = {777000, 424000}


def log(*args):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), *args, flush=True)


def dedup_log(line):
    if not ORIG_RELAY_LOG:
        return
    try:
        with open(ORIG_RELAY_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + line + "\n")
    except Exception as e:
        log(f"追加原版 relay.log 失败: {e!r}")


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


cfg = load_json(CONFIG_PATH, {})
GROUP_ID = cfg.get("group_id")
if not GROUP_ID:
    sys.exit("relay.json 里缺少 group_id")
BOT_ID = int(cfg.get("bot_id", 0))
if not BOT_ID:
    sys.exit("relay.json 里缺少 bot_id")
BOT_USERNAME = cfg.get("bot_username", "")
if not BOT_USERNAME:
    sys.exit("relay.json 里缺少 bot_username")
HANDOFF_ID = cfg.get("handoff_group_id")  # 媒体中转群(入站);未配置时回退机器人私聊中转(2026-11-26)

mibot_cfg = load_json(cfg.get("api_config") or cfg.get("mibot_config") or os.path.join(BASE, "tg-api.json"), {})
ORIG_RELAY_LOG = cfg.get("orig_relay_log", "")
API_ID = mibot_cfg.get("api_id")
API_HASH = mibot_cfg.get("api_hash")
if not API_ID or not API_HASH:
    sys.exit("读不到 api_id/api_hash,请确认 api_config 路径正确")

try:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        BOT_TOKEN = f.read().strip()
except FileNotFoundError:
    sys.exit("缺少 bot-token.txt")
if not BOT_TOKEN:
    sys.exit("bot-token.txt 是空的")

IGNORE_IDS = DEFAULT_IGNORE | set(cfg.get("ignore_ids", []))

state = load_json(STATE_PATH, {"topics": {}, "blocked": {}, "spam_seen": []})
topics = state.setdefault("topics", {})    # str(user_id) -> topic_id
blocked = state.setdefault("blocked", {})  # str(user_id) -> {"name","at"}
spam_seen = state.setdefault("spam_seen", [])
fwd_map = state.setdefault("fwd_map", {})  # str(话题消息ID) -> 私聊消息ID
sent_map = state.setdefault("sent_map", {})  # str(私聊消息ID) -> 话题消息ID
titles = state.setdefault("titles", {})  # str(user_id) -> 话题当前标题,供改名同步(2026-11-25)

user_client = TelegramClient(USER_SESSION, int(API_ID), str(API_HASH))
bot_client = TelegramClient(BOT_SESSION, int(API_ID), str(API_HASH))

topic_lock = asyncio.Lock()
inbound_lock = asyncio.Lock()   # 陌生人媒体中转串行
outbound_lock = asyncio.Lock()  # 媒体回复中转串行
inbound_q = asyncio.Queue()     # 机器人收到的转发媒体(陌生人 -> 话题)
outbound_q = asyncio.Queue()    # userbot 收到的转发媒体(话题 -> 对方)
skip_bot_relay = set()          # userbot 直接发进话题的消息 ID,机器人不要再转回去
_verified_topics = set()
BOT_PEER = None
HANDOFF_PEER = None
ME_ID = None


async def _keep_offline():
    """让账号保持离线状态:脚本会话会让账号显示在线,Telegram 可能因此压掉手机私聊推送(2026-11-25)。"""
    while True:
        try:
            await user_client(UpdateStatusRequest(offline=True))
        except Exception:
            pass
        await asyncio.sleep(60)



# ---------- 逻辑层热重载(2026-11-29) ----------

LOGIC_PATH = os.path.join(BASE, "relay_logic.py")
SPAM_PATH = os.path.join(BASE, "spam_filter.py")

ctx = types.SimpleNamespace(
    user_client=user_client,
    bot_client=bot_client,
    state=state,
    topics=topics,
    blocked=blocked,
    spam_seen=spam_seen,
    fwd_map=fwd_map,
    sent_map=sent_map,
    titles=titles,
    STATE_PATH=STATE_PATH,
    GROUP_ID=GROUP_ID,
    BOT_ID=BOT_ID,
    HANDOFF_ID=HANDOFF_ID,
    IGNORE_IDS=IGNORE_IDS,
    topic_lock=topic_lock,
    inbound_lock=inbound_lock,
    outbound_lock=outbound_lock,
    inbound_q=inbound_q,
    outbound_q=outbound_q,
    skip_bot_relay=skip_bot_relay,
    verified_topics=_verified_topics,
    log=log,
    dedup_log=dedup_log,
    save_json=save_json,
    is_spam=is_spam,
    ME_ID=None,
    BOT_PEER=None,
    HANDOFF_PEER=None,
    request_reload=None,
)

_logic_handlers = []


def _load_logic_module():
    """把 relay_logic.py 加载成全新模块对象;失败抛异常,旧逻辑不受影响。"""
    import spam_filter

    importlib.reload(spam_filter)
    ctx.is_spam = spam_filter.is_spam
    spec = importlib.util.spec_from_file_location("relay_logic", LOGIC_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def request_reload():
    """热重载逻辑层:先加载新模块,成功才换 handler;失败保留旧逻辑。"""
    global _logic_handlers
    try:
        module = _load_logic_module()
    except Exception as e:
        log(f"逻辑热重载失败(保留旧逻辑): {e!r}")
        return False, str(e)
    for client, cb in _logic_handlers:
        try:
            client.remove_event_handler(cb)
        except Exception:
            pass
    try:
        _logic_handlers = module.register(ctx)
    except Exception as e:
        log(f"逻辑注册失败: {e!r}")
        return False, str(e)
    log("逻辑层已热重载")
    return True, ""


ctx.request_reload = request_reload


async def _logic_watcher():
    """盯逻辑文件 mtime,变了就自动热重载。"""
    def mtimes():
        out = []
        for p in (LOGIC_PATH, SPAM_PATH):
            try:
                out.append(os.path.getmtime(p))
            except OSError:
                out.append(0)
        return tuple(out)

    last = mtimes()
    while True:
        await asyncio.sleep(5)
        cur = mtimes()
        if cur != last:
            last = cur
            await request_reload()


async def main():
    global BOT_PEER, HANDOFF_PEER, ME_ID
    await user_client.start()
    asyncio.create_task(_keep_offline())
    me = await user_client.get_me()
    ME_ID = me.id
    log(f"已登录(userbot): {me.first_name} (id={me.id})")
    await bot_client.start(bot_token=BOT_TOKEN)
    bot_me = await bot_client.get_me()
    log(f"已登录(机器人): @{bot_me.username} (id={bot_me.id})")
    BOT_PEER = await user_client.get_input_entity(BOT_USERNAME)
    if HANDOFF_ID:
        HANDOFF_PEER = await user_client.get_input_entity(int(HANDOFF_ID))
        log(f"媒体中转群: {HANDOFF_ID}")
    ctx.ME_ID = ME_ID
    ctx.BOT_PEER = BOT_PEER
    ctx.HANDOFF_PEER = HANDOFF_PEER
    ok, info = await request_reload()
    if not ok:
        sys.exit(f"逻辑层加载失败: {info}")
    asyncio.create_task(_logic_watcher())
    log(f"话题群: {GROUP_ID},已映射陌生人: {len(topics)} 个")
    log("pm-relay 机器人版(单程序)运行中,逻辑层热重载开启")
    await asyncio.gather(
        user_client.run_until_disconnected(),
        bot_client.run_until_disconnected(),
    )


if __name__ == "__main__":
    asyncio.run(main())
