#!/usr/bin/env python3
"""
pm-relay 机器人版(单程序):一个进程里同时登录 用户 账号(userbot)与机器人 @your_bot_username。

分工:
  - 陌生人私聊 -> userbot 读 -> 机器人发进话题(机器人身份,引用框)
  - 用户 话题回复 -> 机器人读 -> userbot 以 用户 名义发给对方(引用框)
  - 垃圾私聊 -> userbot 直接转发垃圾话题 + 拉黑 + 归档
  - 媒体经"转发给对方账号再重发"中转(保真),中转消息随即删除,不留痕
  - 两个客户端在同一进程内直接传话,不再走私聊协议,用户 看不到传话消息

配置: 同目录 relay.json {group_id, mibot_config, bot_id, bot_username}
      同目录 bot-token.txt(机器人 token,chmod 600)
状态: 同目录 state3.json(topics/blocked/spam_seen/spam_topic/fwd_map/sent_map)
会话: relay.session(用户 账号)/ bot.session(机器人)
去重记录追加到原版 relay.log,切回原版时补查不会重复转发。
逻辑层在 relay_logic.py,可热重载(改文件自动生效,或话题发 /reload),连接不断。

多账号支持(2026-12-05):relay.json 里加 "accounts" 列表可启用多个 userbot
账号,共用同一个机器人。每个账号有自己的论坛群(group_id),全套功能在
各自群里;非主账号的消息进自己群后自动同步一份到主账号的 The Lobby
(mirror),话题标题带账号昵称前缀区分,The Lobby 里的副本也能直接回复。
检测到 用户 正在用某个非主账号时暂停镜像(在用检测,见 relay_logic.py)。
加账号 = accounts 列表加一条 + 用 login_session.py 生成对应 session。
没配 accounts 时行为与旧版单账号完全一致。状态结构见 relay_state.py。
"""

import asyncio
import importlib
import importlib.util
import json
import os
import random
import shutil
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

import relay_state

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "relay.json")
STATE_PATH = os.path.join(BASE, "state3.json")
BOT_SESSION = os.path.join(BASE, "bot")
TOKEN_PATH = os.path.join(BASE, "bot-token.txt")
ORIG_RELAY_LOG = os.path.join(BASE, "relay.log")

DEFAULT_IGNORE = {777000, 424000}


def log(*args):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), *args, flush=True)


def dedup_log(line):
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
    # 紧凑输出(2026-12-05 性能):state 满载时 indent 版 293KB/13.5ms,
    # 紧凑版 183KB/12.4ms;解析方都是 json.load,不受格式影响。
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


cfg = load_json(CONFIG_PATH, {})
GROUP_ID = cfg.get("group_id")
if not GROUP_ID:
    sys.exit("relay.json 里缺少 group_id")
BOT_ID = int(cfg.get("bot_id", 0))
BOT_USERNAME = cfg.get("bot_username", "your_bot_username")
HANDOFF_ID = cfg.get("handoff_group_id")  # 媒体中转群(入站);未配置时回退机器人私聊中转(2026-11-26)

mibot_cfg = load_json(cfg.get("mibot_config", os.path.join(BASE, "tg-api.json")), {})
API_ID = mibot_cfg.get("api_id")
API_HASH = mibot_cfg.get("api_hash")
if not API_ID or not API_HASH:
    sys.exit("读不到 api_id/api_hash,请确认 mibot_config 路径正确")

try:
    with open(TOKEN_PATH, "r", encoding="utf-8") as f:
        BOT_TOKEN = f.read().strip()
except FileNotFoundError:
    sys.exit("缺少 bot-token.txt")
if not BOT_TOKEN:
    sys.exit("bot-token.txt 是空的")

IGNORE_IDS = DEFAULT_IGNORE | set(cfg.get("ignore_ids", []))

# ---------- 账号与状态(2026-12-05 多账号支持) ----------
# 旧版平铺 state 在内存里先迁移成 accounts.main;磁盘上的旧文件在
# main() 启动时先备份再保存新结构(见 _persist_migrated_state),
# 这样 check_missed --dry-run 只导入本模块时不会写状态文件。
state = load_json(STATE_PATH, {})
_state_migrated = relay_state.migrate_state(state)
state.setdefault("spam_seen", [])
spam_seen = state["spam_seen"]

ACCOUNT_CFGS = relay_state.account_configs(cfg)


def _make_account(acfg):
    """建一个账号上下文:独立客户端 + 独立状态字典(引用 state 里的子字典)。"""
    sub = state["accounts"].setdefault(acfg["tag"], relay_state.new_account_state())
    for k in relay_state.ACCOUNT_STATE_KEYS:
        sub.setdefault(k, relay_state._fill_default(k))
    return types.SimpleNamespace(
        tag=acfg["tag"],
        label=acfg["label"],
        title_prefix=acfg["title_prefix"],
        session_name=acfg["session"],
        group_id=int(acfg["group_id"]) if acfg.get("group_id") else GROUP_ID,
        mirror_enabled=bool(acfg.get("mirror")),
        presence_window_min=int(acfg.get("presence_window_min") or 10),
        presence_poll_sec=int(acfg.get("presence_poll_sec") or 60),
        mirror_backfill=bool(acfg.get("mirror_backfill")),
        # 在用检测运行时状态(2026-12-05):检测到本人在用该账号时暂停镜像
        presence_active=False,
        presence_last_signal=0.0,
        mirror_pending=[],           # 暂停期间待补镜像的 (user_id, 私聊消息ID),仅内存
        relay_sent_ids=set(),        # 本脚本经该账号发出的私聊消息 ID(在用检测信号三用)
        client=TelegramClient(
            os.path.join(BASE, acfg["session"]), int(API_ID), str(API_HASH)),
        me_id=None,
        topics=sub["topics"],        # str(user_id) -> topic_id
        blocked=sub["blocked"],      # str(user_id) -> {"name","at"}
        quarantined=sub["quarantined"],
        verified=sub["verified"],    # 人机验证已通过(2026-12-09)
        initiated=sub["initiated"],  # 本号主动私聊过,免验证
        pending_verify={},           # 待验证暂存,仅内存
        titles=sub["titles"],        # str(user_id) -> 话题当前标题,供改名同步
        fwd_map=sub["fwd_map"],      # str(话题消息ID) -> 私聊消息ID
        sent_map=sub["sent_map"],    # str(私聊消息ID) -> 话题消息ID
        sync_map=sub["sync_map"],    # str(话题消息ID) -> [方向, user_id, 私聊消息ID]
        sync_rev=sub["sync_rev"],    # "user_id:私聊消息ID" -> 话题消息ID
        sync_index={},               # 运行时索引:私聊消息ID -> {user_id,...}
        # 镜像侧(The Lobby 副本)映射,结构与上面一一对应
        mirror_topics=sub["mirror_topics"],
        mirror_titles=sub["mirror_titles"],
        mirror_fwd_map=sub["mirror_fwd_map"],
        mirror_sent_map=sub["mirror_sent_map"],
        mirror_sync_map=sub["mirror_sync_map"],
        mirror_sync_rev=sub["mirror_sync_rev"],
        mirror_sync_index={},
        spam_topic=sub["spam_topic"],  # 本账号群的垃圾话题 ID(每群一个)
        verified_topics=set(),
        mirror_verified_topics=set(),
        inbound_q=asyncio.Queue(),   # 机器人收到的转发媒体(陌生人 -> 话题)
        outbound_q=asyncio.Queue(),  # userbot 收到的转发媒体(用户 话题 -> 对方)
        inbound_lock=asyncio.Lock(),   # 陌生人媒体中转串行
        outbound_lock=asyncio.Lock(),  # 用户 媒体回复中转串行
        bot_peer=None,
        handoff_peer=None,
    )


accounts = {}
for _acfg in ACCOUNT_CFGS:
    accounts[_acfg["tag"]] = _make_account(_acfg)
main_acct = accounts[ACCOUNT_CFGS[0]["tag"]]

bot_client = TelegramClient(BOT_SESSION, int(API_ID), str(API_HASH))

topic_lock = asyncio.Lock()
skip_bot_relay = set()          # userbot 直接发进话题的消息 ID,机器人不要再转回去
BOT_PEER = None
HANDOFF_PEER = None
ME_ID = None


def _persist_migrated_state():
    """启动时把迁移后的 state 落盘:先把旧文件备份一份再保存。"""
    if not _state_migrated:
        return
    try:
        if os.path.exists(STATE_PATH):
            bak = STATE_PATH + ".bak-pre-multi-" + time.strftime("%Y%m%d%H%M%S")
            shutil.copy2(STATE_PATH, bak)
            log(f"state 结构迁移:旧文件已备份到 {bak}")
    except Exception as e:
        log(f"state 迁移备份失败(继续保存新结构): {e!r}")
    save_json(STATE_PATH, state)
    log("state 结构迁移完成:旧映射已归到主账号(main)名下")


async def _keep_offline(acct):
    """让账号保持离线状态:脚本会话会让账号显示在线,Telegram 可能因此压掉手机私聊推送(2026-11-25)。"""
    while True:
        try:
            await acct.client(UpdateStatusRequest(offline=True))
        except Exception:
            pass
        await asyncio.sleep(60)



# ---------- 逻辑层热重载(2026-11-29) ----------

LOGIC_PATH = os.path.join(BASE, "relay_logic.py")
SPAM_PATH = os.path.join(BASE, "spam_filter.py")

ctx = types.SimpleNamespace(
    # 多账号(2026-12-05):accounts 为 tag->账号上下文,main_acct 为默认账号。
    accounts=accounts,
    main_acct=main_acct,
    # 旧字段保留为主账号别名,兼容 check_missed.py 等旧调用方。
    user_client=main_acct.client,
    bot_client=bot_client,
    state=state,
    topics=main_acct.topics,
    blocked=main_acct.blocked,
    spam_seen=spam_seen,
    fwd_map=main_acct.fwd_map,
    sent_map=main_acct.sent_map,
    titles=main_acct.titles,
    STATE_PATH=STATE_PATH,
    GROUP_ID=GROUP_ID,  # 主账号的群(The Lobby),镜像目标
    GROUP_IDS={a.group_id for a in accounts.values()},  # 所有账号的群
    BOT_ID=BOT_ID,
    BOT_TOKEN=BOT_TOKEN,
    HANDOFF_ID=HANDOFF_ID,
    IGNORE_IDS=IGNORE_IDS,
    topic_lock=topic_lock,
    inbound_lock=main_acct.inbound_lock,
    outbound_lock=main_acct.outbound_lock,
    inbound_q=main_acct.inbound_q,
    outbound_q=main_acct.outbound_q,
    skip_bot_relay=skip_bot_relay,
    verified_topics=main_acct.verified_topics,
    log=log,
    dedup_log=dedup_log,
    save_json=save_json,
    is_spam=is_spam,
    ME_ID=None,
    ME_IDS=set(),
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


async def _start_account(acct, fatal):
    """登录一个 userbot 账号。fatal=True(主账号)失败直接退出;
    其他账号失败只记日志并停用该账号,主账号照常跑。
    非主账号不用 start()(未登录时会在 systemd 里挂住等交互输入),
    改 connect + 查授权,没登录就停用并提示先生成 session。"""
    name = acct.label or acct.tag  # 登录前 label 可能还没兜底,日志先用 tag
    try:
        if fatal:
            await acct.client.start()
        else:
            await acct.client.connect()
            if not await acct.client.is_user_authorized():
                log(f"账号[{name}] 尚未登录,请先在 VPS 上跑 "
                    f"login_session.py {acct.session_name} 生成 session,已停用该账号")
                await acct.client.disconnect()
                return False
        me = await acct.client.get_me()
    except Exception as e:
        if fatal:
            raise
        log(f"账号[{name}] 登录失败,已停用该账号: {e!r}")
        return False
    acct.me_id = me.id
    # label 兜底(2026-12-05):配置没填昵称时用账号自己的 Telegram 显示名;
    # 非主账号没配 label 时标题前缀也随之补上(昵称 + "·"),主账号不补,
    # 保持现有话题标题不变。
    if not acct.label:
        acct.label = relay_state.fallback_label(me)
    if acct is not main_acct and not acct.title_prefix:
        acct.title_prefix = acct.label + "·"
    log(f"已登录(userbot/{acct.label}): {me.first_name} (id={me.id})")
    asyncio.create_task(_keep_offline(acct))
    try:
        acct.bot_peer = await acct.client.get_input_entity(BOT_USERNAME)
    except Exception as e:
        log(f"账号[{acct.label}] 取机器人实体失败: {e!r}")
    if HANDOFF_ID:
        try:
            acct.handoff_peer = await acct.client.get_input_entity(int(HANDOFF_ID))
            log(f"账号[{acct.label}] 媒体中转群: {HANDOFF_ID}")
        except Exception as e:
            log(f"账号[{acct.label}] 取中转群实体失败(该账号在中转群里吗?): {e!r}")
    return True


async def main():
    global BOT_PEER, HANDOFF_PEER, ME_ID
    _persist_migrated_state()
    started = []
    for i, acct in enumerate(list(accounts.values())):
        ok = await _start_account(acct, fatal=(i == 0))
        if ok:
            started.append(acct)
        else:
            accounts.pop(acct.tag, None)
    ME_ID = main_acct.me_id
    BOT_PEER = main_acct.bot_peer
    HANDOFF_PEER = main_acct.handoff_peer
    await bot_client.start(bot_token=BOT_TOKEN)
    bot_me = await bot_client.get_me()
    log(f"已登录(机器人): @{bot_me.username} (id={bot_me.id})")
    ctx.ME_ID = ME_ID
    ctx.ME_IDS = {a.me_id for a in accounts.values() if a.me_id}
    ctx.BOT_PEER = BOT_PEER
    ctx.HANDOFF_PEER = HANDOFF_PEER
    ok, info = await request_reload()
    if not ok:
        sys.exit(f"逻辑层加载失败: {info}")
    asyncio.create_task(_logic_watcher())
    for acct in started:
        log(f"账号[{acct.label}] 话题群: {acct.group_id}"
            f"(镜像{'开' if acct.mirror_enabled else '关'}),已映射陌生人: {len(acct.topics)} 个")
    log("pm-relay 机器人版(单程序)运行中,逻辑层热重载开启")
    # 停机落盘(2026-12-05):防抖待落盘的映射在任何退出路径
    # (SIGTERM/SIGINT/客户端断开/异常)都先同步写掉,再断开客户端。
    await relay_state.serve_until_disconnected(
        [a.client for a in started] + [bot_client],
        lambda: relay_state.flush_pending_save(ctx, save_json, STATE_PATH, state, log),
        log,
    )


if __name__ == "__main__":
    asyncio.run(main())
