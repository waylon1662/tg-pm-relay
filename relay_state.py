"""relay3 状态结构与账号配置(纯逻辑,无 Telethon 依赖,可离线测试)。

2026-12-05 多账号支持:state3.json 里按账号隔离的映射(topics/blocked/
quarantined/titles/fwd_map/sent_map/sync_map/sync_rev)收进
state["accounts"][tag] 子字典;旧版平铺结构自动迁移到主账号(main),不丢数据。
spam_seen/update_check_sha 等全局键保持平铺。

2026-12-05 每账号独立群 + 镜像到主群:每个账号有自己的论坛群(group_id),
非主账号的消息进自己群后自动同步一份到主账号的 The Lobby(mirror)。
镜像侧的映射(mirror_topics/mirror_titles/mirror_fwd_map/mirror_sent_map/
mirror_sync_map/mirror_sync_rev)同样按账号隔离存;垃圾话题(spam_topic)
改为每账号(每群)一个,旧版全局 spam_topic 自动迁到主账号名下。

加账号的方法:relay.json 的 accounts 列表里加一条
{"tag": "唯一标识", "session": "session 文件名", "enabled": true,
 "group_id": 该账号自己的论坛群 ID},再用 login_session.py 生成对应 session。
每条可带可选的 "label"(账号昵称):话题标题前缀 = label + "·",
信息卡「账号:」行、/topics 标注、日志都用它。label 不填时登录后自动
用该账号的 Telegram 显示名(first_name + last_name)兜底;主账号(列表
第一条)label 不填则不带标题前缀,现有话题标题不变。

镜像与在用检测的可选配置(每条账号):
  "mirror": 是否镜像到主群(默认主账号关、其他账号开;账号自己的群
            与主群相同时不镜像,避免同群重复)
  "presence_window_min": 在用检测窗口分钟数(默认 10):检测到本人在用
            该账号时暂停镜像,连续这么久无活跃信号才恢复。在用检测不
            自己查自己(userbot 发 offline=True 保推送,自查被污染),
            由其他账号互查在线状态,主账号优先、不可用时其他账号接替;
            细节见 multi-account-presence-design.md
  "presence_poll_sec": 在用检测轮询间隔秒数(默认 60)
  "mirror_backfill": 暂停镜像期间的消息恢复后是否补镜像(默认 false,不补)

本模块只被核心 relay3.py 在启动时引用(逻辑层热重载不重读它),
改本文件需要重启服务才生效。
"""

import asyncio
import signal

# 按账号隔离的状态键。spam_topic 是 int/None(每群一个垃圾话题),其余是 dict。
ACCOUNT_STATE_KEYS = (
    "topics", "blocked", "quarantined", "titles",
    "verified", "initiated",  # 人机验证:已验证/主动私聊过(2026-12-09)
    "fwd_map", "sent_map", "sync_map", "sync_rev",
    "mirror_topics", "mirror_titles", "mirror_fwd_map", "mirror_sent_map",
    "mirror_sync_map", "mirror_sync_rev",
    "spam_topic",
)

DEFAULT_ACCOUNT = {
    "tag": "main", "label": "", "session": "relay", "title_prefix": "",
    "group_id": None, "mirror": False,
    "presence_window_min": 10, "presence_poll_sec": 60,
    "mirror_backfill": False,
}


def _fill_default(k):
    return None if k == "spam_topic" else {}


def account_configs(cfg):
    """从 relay.json 解析账号列表。

    没有 accounts 键时返回默认单账号(兼容旧版配置与 GitHub 公开版默认行为)。
    enabled=false 的账号跳过;全部被关时退回默认单账号,避免无账号可用。
    label 取配置值,没配为 ""(登录后由核心用 Telegram 显示名兜底);
    title_prefix 由配置的 label 派生(label + "·"),没配 label 时为 ""
    ——主账号默认无前缀,现有话题标题不变;非主账号没配 label 时,
    核心在登录拿到显示名后会把前缀补上(见 relay3._start_account)。

    group_id:该账号自己的论坛群;没配时用顶层 group_id(主群),
    即与旧版多账号行为一致(共用一个群)。mirror 默认主账号关、
    其他账号开;group_id 与主群相同时逻辑层不会镜像(同群不重复)。
    """
    cfg = cfg or {}
    default_group = cfg.get("group_id")
    raw = cfg.get("accounts")
    if not raw:
        d = dict(DEFAULT_ACCOUNT)
        d["group_id"] = default_group
        return [d]
    out = []
    for i, a in enumerate(raw):
        if not isinstance(a, dict) or a.get("enabled", True) is False:
            continue
        tag = a.get("tag") or ("main" if i == 0 else f"acct{i}")
        label = a.get("label") or ""
        mirror = a.get("mirror")
        if mirror is None:
            mirror = i != 0
        out.append({
            "tag": str(tag),
            "label": str(label),
            "session": a.get("session") or ("relay" if i == 0 else f"relay{i + 1}"),
            "title_prefix": (str(label) + "·") if label else "",
            "group_id": a.get("group_id") or default_group,
            "mirror": mirror is True,
            "presence_window_min": int(a.get("presence_window_min") or 10),
            "presence_poll_sec": int(a.get("presence_poll_sec") or 60),
            "mirror_backfill": a.get("mirror_backfill") is True,
        })
    if not out:
        d = dict(DEFAULT_ACCOUNT)
        d["group_id"] = default_group
        return [d]
    return out


def fallback_label(user):
    """label 兜底:用账号自己的 Telegram 显示名(first_name + last_name),
    没有显示名时退回用户名、再退回 ID。鸭子类型,不依赖 Telethon。"""
    name = " ".join(
        x for x in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if x
    ).strip()
    return name or getattr(user, "username", None) or str(getattr(user, "id", ""))


def new_account_state():
    return {k: _fill_default(k) for k in ACCOUNT_STATE_KEYS}


def migrate_state(state):
    """把旧版平铺的按账号映射迁到 state['accounts']['main']。幂等。

    返回 True 表示内存结构发生了迁移(调用方应在启动时先备份旧
    state3.json 再保存新结构)。已有新结构时只补齐缺失键,不动数据。
    旧版全局 spam_topic(单群时代)迁到主账号名下;旧版没有镜像侧
    映射,补空 dict 即可,不丢数据。
    """
    if not isinstance(state, dict):
        return False
    accounts = state.get("accounts")
    if isinstance(accounts, dict) and accounts:
        changed = False
        for sub in accounts.values():
            if isinstance(sub, dict):
                for k in ACCOUNT_STATE_KEYS:
                    if k not in sub:
                        sub[k] = _fill_default(k)
                        changed = True
        # 顶层若还残留旧平铺键(理论上不该有),并入 main,避免丢数据
        main = accounts.setdefault("main", new_account_state())
        for k in ACCOUNT_STATE_KEYS:
            if k in state:
                if isinstance(state[k], dict):
                    for kk, vv in state[k].items():
                        main[k].setdefault(kk, vv)
                elif k == "spam_topic" and main.get("spam_topic") is None:
                    main["spam_topic"] = state[k]
                del state[k]
                changed = True
        return changed
    # 旧结构:平铺键 -> accounts.main
    main = new_account_state()
    for k in ACCOUNT_STATE_KEYS:
        v = state.pop(k, None)
        if isinstance(v, dict):
            main[k] = v
        elif k == "spam_topic" and v is not None:
            main["spam_topic"] = v
    state["accounts"] = {"main": main}
    return True


# ---------- 停机落盘与服务主循环(2026-12-05) ----------
# 逻辑层的 fwd/sent/sync 映射走 0.5 秒防抖落盘(见 relay_logic._save_state_soon),
# 待落盘任务挂在 ctx._save_flush_task 上。进程退出时若不刷,最后 <=0.5 秒的
# 映射更新会丢——下面两个函数保证任何正常退出路径(SIGTERM/SIGINT/客户端
# 断开/异常)都先把待落盘映射同步写掉。SIGKILL/断电仍会丢这 <=0.5 秒
# (只影响引用锚点与编辑/删除同步,去重靠 relay.log,不会重复转发)。


def flush_pending_save(ctx, save_fn, path, state, log):
    """把防抖待落盘的映射立即同步写掉(停机/退出时用)。绝不抛错。

    先取消 ctx 上挂着的防抖任务(防它在退出途中又触发),再同步保存。
    save_fn 本身是同步文件写(无 await),取消与保存之间不存在竞态丢写:
    取消若恰好落在任务已进入 save_fn 的瞬间,取消不会打断同步写,
    最多多写一次。返回 True=已落盘,False=落盘失败(已记日志)。
    """
    task = getattr(ctx, "_save_flush_task", None) if ctx is not None else None
    if task is not None:
        try:
            if not task.done():
                task.cancel()
        except Exception:
            pass
        try:
            ctx._save_flush_task = None
        except Exception:
            pass
    try:
        save_fn(path, state)
        return True
    except Exception as e:
        try:
            log(f"停机落盘失败: {e!r}")
        except Exception:
            pass
        return False


async def serve_until_disconnected(clients, flush_fn, log):
    """跑到所有客户端断开;SIGTERM/SIGINT 触发断开;任何退出路径先落盘。

    clients: 鸭子类型客户端列表(需有 run_until_disconnected()/disconnect()
    两个协程方法,Telethon 客户端天然满足)。flush_fn: 无参同步落盘函数
    (内部应自带异常兜底,如 flush_pending_save)。log: 日志函数。

    信号处理走 loop.add_signal_handler:收到信号只断开客户端,让
    run_until_disconnected 正常返回,不取消主任务——finally 里的落盘
    (同步写,无 await)因此必跑;随后的断开清理用 shield 包裹且逐个
    兜底,断开失败不会盖掉已完成的落盘。gather 抛异常/主任务被取消
    时同样走 finally 落盘。
    """
    loop = asyncio.get_running_loop()
    clients = list(clients)

    def _request_stop():
        try:
            log("收到停机信号,断开所有客户端...")
        except Exception:
            pass
        for c in clients:
            try:
                asyncio.ensure_future(c.disconnect())
            except Exception:
                pass

    installed = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    try:
        await asyncio.gather(*[c.run_until_disconnected() for c in clients])
    finally:
        for sig in installed:
            try:
                loop.remove_signal_handler(sig)
            except Exception:
                pass
        # 先落盘(同步写,无 await,必跑),再断开清理
        try:
            flush_fn()
        except Exception:
            pass
        for c in clients:
            try:
                await asyncio.shield(c.disconnect())
            except BaseException:
                pass
