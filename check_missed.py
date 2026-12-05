#!/usr/bin/env python3
"""补查断连期间漏掉的私聊并补转发进话题群(relay3 版,2026-12-01 重建)。

只能在 tg-relay3 停了的时候正式跑(同用 relay/bot 两个 session,双实例会抢会话):
  systemctl stop tg-relay3 -> 跑本脚本 -> 立刻 systemctl start tg-relay3
例外:--dry-run 只列候选不转发、不写状态,用 session 副本只读跑,不用停 relay。

逻辑与 relay_logic.on_user_incoming 一致:bot/官方号/已拉黑/已注销跳过;
联系人/已有话题免垃圾过滤;陌生人垃圾进隔离复查话题(不自动拉黑,等复查);
其余进各自话题(没有就新建,含信息卡)。relay.log 里已转发过的 (user,msg) 跳过。

CUTOFF = 2026-11-30 18:19 CST:误删事故后 relay.log 去重记录被清空,
禁止全量扫;以后每次事故恢复后把 CUTOFF 推进到恢复时刻再跑。
去重只认 relay.log 的 (user,msg) 对:fwd_map 只存私聊消息 ID、无用户配对,
跨对话 ID 会撞号,不能单独作去重依据。
"""

import asyncio
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

CUTOFF = datetime(2026, 11, 30, 10, 19, tzinfo=timezone.utc)  # 2026-11-30 18:19 CST 误删恢复点
# 多账号后非主账号的去重行带 " acct=<tag>" 后缀(主账号行不变);去重键带账号,
# 避免同一个人跟多个号聊时 (user,msg) 跨账号撞号误判已转发。
FORWARD_RE = re.compile(r"(?:转发私聊|垃圾私聊|补发私聊|补发垃圾私聊|补转发漏掉的私聊) user=(\d+) -> .*?msg=(\d+)(?: acct=(\w+))?")
DRY = "--dry-run" in sys.argv


_done_cache = {}  # path -> (已读字节数, done 集合)


def load_done(path):
    """读 relay.log 的去重集合。增量读(2026-12-05 性能):只读上次之后
    追加的部分,避免正式补发时每条候选都全量重读日志(日志无上限增长)。
    文件被截断/轮换(变小)时从头重读;只推进到最后一个换行,半行下次再读。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return set()
    ent = _done_cache.get(path)
    if ent is not None and ent[0] == size:
        return ent[1]
    start = ent[0] if ent is not None and ent[0] < size else 0
    done = set(ent[1]) if start else set()
    try:
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read()
    except OSError:
        return done
    nl = chunk.rfind(b"\n")
    if nl < 0:
        return done
    for line in chunk[: nl + 1].decode("utf-8", "replace").splitlines():
        m = FORWARD_RE.search(line)
        if m:
            done.add((m.group(3) or "main", int(m.group(1)), int(m.group(2))))
    _done_cache[path] = (start + nl + 1, done)
    return done


async def main():
    import relay3

    logic = relay3._load_logic_module()
    C = relay3.ctx
    # 逻辑层函数靠模块全局 C 取上下文,register() 之外要手动注入
    # (此前漏了这行,正式补发路径会因 C=None 崩;dry-run 不调逻辑函数所以没暴露)。
    logic.C = C
    # 本脚本只补查主账号;别名指向主账号的子字典(新 state 结构下不能再用顶层键)。
    C.quarantined = C.main_acct.quarantined
    C.ME_IDS = set()

    tmp = None
    if DRY:
        # 只读模式:用 session 副本连接,不碰正在运行的 relay 会话
        from telethon import TelegramClient

        tmp = tempfile.mkdtemp(prefix="checkmissed-")
        for name in ("relay", "bot"):
            shutil.copy(os.path.join(BASE, name + ".session"), os.path.join(tmp, name + ".session"))
        C.user_client = TelegramClient(os.path.join(tmp, "relay"), int(relay3.API_ID), str(relay3.API_HASH))
        C.bot_client = TelegramClient(os.path.join(tmp, "bot"), int(relay3.API_ID), str(relay3.API_HASH))
        C.main_acct.client = C.user_client

    await C.user_client.start()
    await C.bot_client.start(bot_token=relay3.BOT_TOKEN)
    me = await C.user_client.get_me()
    C.ME_ID = me.id
    C.main_acct.me_id = me.id
    C.ME_IDS = {me.id}
    try:
        C.BOT_PEER = await C.user_client.get_input_entity(relay3.BOT_USERNAME)
        C.main_acct.bot_peer = C.BOT_PEER
    except Exception:
        pass
    if relay3.HANDOFF_ID:
        try:
            C.HANDOFF_PEER = await C.user_client.get_input_entity(int(relay3.HANDOFF_ID))
            C.main_acct.handoff_peer = C.HANDOFF_PEER
        except Exception:
            pass

    done = load_done(relay3.ORIG_RELAY_LOG)
    relay3.log(f"补查启动 dry={DRY},已登录: {me.first_name} (id={me.id}),日志去重 {len(done)} 条")

    candidates = []
    async for dialog in C.user_client.iter_dialogs():
        if not dialog.is_user:
            continue
        sender = dialog.entity
        if sender is None or getattr(sender, "bot", False):
            continue
        if getattr(sender, "deleted", False):
            continue
        if sender.id in C.IGNORE_IDS or sender.id == me.id:
            continue
        if str(sender.id) in C.blocked:
            continue
        async for msg in C.user_client.iter_messages(dialog.id, limit=200):
            if msg.date is None or msg.date <= CUTOFF:
                break
            if getattr(msg, "out", True):
                continue
            if getattr(msg, "action", None) is not None:
                continue  # 服务消息(置顶通知等)不可转发,跳过
            if ("main", sender.id, msg.id) in done:
                continue
            candidates.append((sender, msg))

    candidates.sort(key=lambda sm: sm[1].date)
    relay3.log(f"补查发现疑似漏发 {len(candidates)} 条")
    for sender, msg in candidates:
        preview = (logic.message_text(msg) or "")[:60].replace("\n", " ")
        relay3.log(f"候选 user={sender.id} msg={msg.id} date={msg.date} text={preview!r}")

    if DRY:
        relay3.log("dry-run 结束,未转发任何消息")
        await C.user_client.disconnect()
        await C.bot_client.disconnect()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        return

    for sender, msg in candidates:
        # 处理前再读一次日志:本脚本运行期间实时转发可能已处理同一条
        if ("main", sender.id, msg.id) in load_done(relay3.ORIG_RELAY_LOG):
            continue
        try:
            is_contact = logic.is_contact_user(sender)
            key = str(sender.id)
            if not is_contact and key not in C.topics and (
                key in C.quarantined
                or C.is_spam(logic.message_text(msg)) or logic._emoji_ad(msg)
            ):
                # 与主流程一致:进隔离复查,不自动拉黑;quarantine_message 自带
                # 「垃圾私聊」去重行写入 relay.log。
                from spam_filter import ad_score
                score, reasons = ad_score(logic.message_text(msg))
                if key not in C.quarantined:
                    bscore, breasons = logic._behavior_score(msg)
                    score += bscore
                    reasons += breasons
                ok = await logic.quarantine_message(sender, msg, score, reasons)
                relay3.log(f"补发隔离复查 user={sender.id} msg={msg.id} ok={ok}")
                if not ok:
                    topic_id = await logic.ensure_topic(sender)
                    await logic.post_inbound(sender, msg, topic_id)
                    relay3.log(f"补转发漏掉的私聊 user={sender.id} -> topic={topic_id} msg={msg.id}")
            else:
                topic_id = await logic.ensure_topic(sender)
                # post_inbound 自带「转发私聊」去重行写入 relay.log
                await logic.post_inbound(sender, msg, topic_id)
                relay3.log(f"补转发漏掉的私聊 user={sender.id} -> topic={topic_id} msg={msg.id}")
        except Exception as e:
            relay3.log(f"补发失败 user={sender.id} msg={msg.id}: {e!r}")

    # 逻辑层的映射保存是防抖的(0.5 秒合并落盘),退出前补一次确保不丢尾巴
    try:
        C.save_json(C.STATE_PATH, C.state)
    except Exception as e:
        relay3.log(f"补查结束保存状态失败: {e!r}")
    relay3.log("补查完成")
    await C.user_client.disconnect()
    await C.bot_client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
