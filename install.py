#!/usr/bin/env python3
"""tg-pm-relay 交互式一键部署向导(给没有 AI 助手的用户用)。

在 VPS 上运行:  python3 install.py
按中文提示一步步完成:装依赖 → 填 api_id/api_hash → 填机器人 token
→ 登录账号(二维码优先) → 建论坛群/校验已有群 → 生成 relay.json
(单账号默认,多账号可选) → systemd 托管 → 验证。

可选参数:
  --dry-run   只打印将要做的事,不写任何文件、不登录、不联网
  --help      查看说明

安全约定:api_hash、bot token、验证码、两步验证密码只在本机终端
输入,不打印到任何日志文件;tg-api.json / bot-token.txt / relay.json
一律以 0600 权限写入。
"""

import argparse
import asyncio
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))

TG_API_PATH = os.path.join(BASE, "tg-api.json")
BOT_TOKEN_PATH = os.path.join(BASE, "bot-token.txt")
RELAY_JSON_PATH = os.path.join(BASE, "relay.json")
REQUIREMENTS_PATH = os.path.join(BASE, "requirements.txt")
SERVICE_EXAMPLE_PATH = os.path.join(BASE, "tg-relay3.service.example")
SERVICE_NAME = "tg-relay3"

DEFAULT_GROUP_TITLE = "私聊转发"


class WizardError(Exception):
    """向导某一步失败:消息是给用户看的中文说明,不带堆栈。"""


# ---------- 纯逻辑(无网络、无交互,可离线测试) ----------

def python_version_ok(version=None):
    """Python 版本是否 >= 3.10。"""
    v = tuple((version or sys.version_info)[:2])
    return v >= (3, 10)


def parse_yes_no(text, default=False):
    """解析 y/n 输入;空输入或不认识的输入返回 default。"""
    t = str(text).strip().lower()
    if t in ("y", "yes", "是", "好", "好啊"):
        return True
    if t in ("n", "no", "否", "不", "不用"):
        return False
    return default


def validate_api_id(text):
    """校验 api_id:必须是正整数,返回 int。"""
    t = str(text).strip()
    if not t.isdigit():
        raise WizardError("api_id 必须是纯数字(在 my.telegram.org 的 API development tools 里能看到)。")
    value = int(t)
    if value <= 0:
        raise WizardError("api_id 必须是正整数。")
    return value


def validate_api_hash(text):
    """校验 api_hash:32 位十六进制字符串。"""
    t = str(text).strip()
    if len(t) != 32 or not all(c in "0123456789abcdefABCDEF" for c in t):
        raise WizardError("api_hash 格式不对:应为 32 位十六进制字符串,请从 my.telegram.org 完整复制。")
    return t


_TOKEN_RE = re.compile(r"^(\d{6,}):([A-Za-z0-9_-]{30,})$")


def validate_bot_token(text):
    """校验 bot token 格式:数字:一串字母数字,形如 123456789:AAE...。"""
    t = str(text).strip()
    if not _TOKEN_RE.match(t):
        raise WizardError(
            "bot token 格式不对:应形如 123456789:AAE...。"
            "请在 @BotFather 里复制完整的 token(冒号前后都别漏)。")
    return t


def bot_id_from_token(token):
    """从 token 冒号前的数字取机器人 ID。"""
    return int(str(token).split(":", 1)[0])


def build_tg_api(api_id, api_hash):
    """生成 tg-api.json 内容。"""
    return {"api_id": int(api_id), "api_hash": str(api_hash)}


def build_account_entry(tag, session, group_id=None, label="", is_main=False):
    """生成 relay.json 里一条 accounts 条目。

    主账号只需要 tag/session/enabled(群 ID 用顶层 group_id);
    非主账号带自己的 group_id 与多账号默认值(镜像开、在用窗口
    10 分钟、轮询 60 秒、不补镜像)。
    """
    entry = {"tag": str(tag), "session": str(session), "enabled": True}
    if not is_main:
        entry["label"] = str(label or "")
        entry["group_id"] = int(group_id)
        entry["mirror"] = True
        entry["presence_window_min"] = 10
        entry["presence_poll_sec"] = 60
        entry["mirror_backfill"] = False
    return entry


def build_relay_config(group_id, bot_id, bot_username, extra_accounts=None):
    """生成 relay.json 内容(单账号默认,多账号条目由 extra_accounts 追加)。

    新开关用仓库默认值:anti_recall=false、presence_pause=false、
    mirror_auto_read=false、stranger_mode=report(人机验证默认关)。
    """
    accounts = [build_account_entry("main", "relay", is_main=True)]
    accounts.extend(extra_accounts or [])
    return {
        "group_id": int(group_id),
        "handoff_group_id": None,
        "bot_id": int(bot_id),
        "bot_username": str(bot_username),
        "mibot_config": "tg-api.json",
        "ignore_ids": [],
        "dm_enabled": True,
        "siy_enabled": True,
        "mark_read_on_forward": False,
        "reconcile_enabled": False,
        "reconcile_cleanup": False,
        "update_notify": True,
        "anti_recall": False,
        "presence_pause": False,
        "mirror_auto_read": False,
        "stranger_mode": "report",
        "verify_timeout": 600,
        "accounts": accounts,
    }


def write_secret_file(path, content):
    """以 0600 权限写文件(文件已存在时也收紧权限)。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, str(content).encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def backup_if_exists(path, now=None):
    """文件存在时备份为 <path>.bak-YYYYmmddHHMMSS,返回备份路径;不存在返回 None。"""
    if not os.path.exists(path):
        return None
    ts = (now or datetime.now()).strftime("%Y%m%d%H%M%S")
    bak = f"{path}.bak-{ts}"
    shutil.copy2(path, bak)
    return bak


DEFAULT_UNIT_TEMPLATE = """[Unit]
Description=tg-pm-relay (Telegram 私聊自动转发)
After=network-online.target

[Service]
WorkingDirectory={workdir}
ExecStart={python} relay3.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def render_systemd_unit(workdir, python_path, template=None):
    """生成 systemd unit 文本。

    有 tg-relay3.service.example 时以它为模板替换占位路径
    (/path/to/tg-pm-relay/venv/bin/python 与 /path/to/tg-pm-relay);
    没有就用内置模板。
    """
    if template:
        out = template.replace("/path/to/tg-pm-relay/venv/bin/python", python_path)
        out = out.replace("/path/to/tg-pm-relay", workdir)
        return out
    return DEFAULT_UNIT_TEMPLATE.format(workdir=workdir, python=python_path)


def verify_bot_token(token, opener=None):
    """调 Bot API getMe 校验 token,返回 (bot_id, username)。

    opener 可注入(测试用假响应);真实调用走 urllib。
    失败抛 WizardError(中文说明),绝不打印含 token 的 URL。
    """
    url = f"https://api.telegram.org/bot{token}/getMe"
    req = urllib.request.Request(url)
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=15) as resp:
            data = json.load(resp)
    except WizardError:
        raise
    except Exception as e:
        raise WizardError(
            f"连不上 Telegram 接口校验 token({type(e).__name__})。"
            "请检查 VPS 网络是否能访问 api.telegram.org 后重试。") from e
    if not data.get("ok"):
        desc = data.get("description") or "未知错误"
        raise WizardError(f"token 校验没通过:{desc}。请确认 token 复制完整、机器人没被 @BotFather 吊销。")
    result = data.get("result") or {}
    return int(result["id"]), str(result.get("username") or "")


# ---------- 交互小工具 ----------

def ask(prompt_text, default=None):
    """普通输入;default 非空时回车用默认值。"""
    suffix = f"(回车={default})" if default else ""
    value = input(f"{prompt_text}{suffix}: ").strip()
    return value or (default or "")


def ask_secret(prompt_text):
    """隐藏输入(不回显),用于 token / 两步验证密码。"""
    return getpass.getpass(f"{prompt_text}(输入时不显示): ").strip()


def ask_yes_no(prompt_text, default=False):
    hint = "[Y/n]" if default else "[y/N]"
    return parse_yes_no(input(f"{prompt_text} {hint}: "), default=default)


def retry_or_exit(step_name, error):
    """某步失败后问用户:重试返回 True,退出抛 WizardError。"""
    print(f"\n[{step_name}] 出错了:{error}")
    if ask_yes_no("重试这一步吗?", default=True):
        return True
    raise WizardError(f"已在「{step_name}」这步退出。修好后重新运行 python3 install.py 即可,已完成的步骤会尽量复用。")


def step_banner(index, title):
    print(f"\n===== 第 {index} 步:{title} =====")


# ---------- 第 1 步:环境检查 ----------

def ensure_dependencies(dry_run=False):
    """检查 Python 版本并安装 requirements.txt 里的依赖(已装跳过)。"""
    if not python_version_ok():
        raise WizardError(
            f"Python 版本太低(当前 {sys.version.split()[0]}),需要 3.10 以上。"
            "请先升级 Python(或用 python3.10+ 运行本脚本)。")
    print(f"Python {sys.version.split()[0]} ✓")
    try:
        import telethon  # noqa: F401
        print("依赖 telethon 已安装 ✓")
        return
    except ImportError:
        pass
    if os.path.exists(REQUIREMENTS_PATH):
        cmd = [sys.executable, "-m", "pip", "install", "-r", REQUIREMENTS_PATH]
        what = "requirements.txt 里的依赖"
    else:
        cmd = [sys.executable, "-m", "pip", "install", "telethon"]
        what = "telethon(同目录没有 requirements.txt,直接装 telethon)"
    if dry_run:
        print(f"[dry-run] 将执行:{' '.join(cmd)}(安装{what})")
        return
    print(f"正在安装{what}……")
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        raise WizardError(
            f"pip 安装失败(退出码 {e.returncode})。常见原因:网络不通、pip 版本太旧。"
            f"可以手动执行:{' '.join(cmd)} 后再跑本向导。") from e
    except FileNotFoundError as e:
        raise WizardError("找不到 pip。请先安装 pip(如 apt install python3-pip)后重试。") from e
    try:
        import telethon  # noqa: F401
    except ImportError as e:
        raise WizardError("依赖装完仍导入不了 telethon,请检查 pip 装到了哪个 Python(建议用 venv)。") from e
    print("依赖安装完成 ✓")


# ---------- 第 2 步:api_id / api_hash ----------

def _load_existing_tg_api():
    """已有 tg-api.json 且格式对时返回 dict,否则返回 None。"""
    try:
        with open(TG_API_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return build_tg_api(validate_api_id(data["api_id"]),
                            validate_api_hash(data["api_hash"]))
    except Exception:
        return None


def ask_api_credentials():
    """引导填写 api_id/api_hash,写入 tg-api.json(0600),返回 dict。"""
    existing = _load_existing_tg_api()
    if existing and ask_yes_no(f"检测到已有 tg-api.json(api_id={existing['api_id']}),直接复用吗?", default=True):
        print("复用已有 tg-api.json ✓")
        return existing
    print("请打开 https://my.telegram.org → 登录 → API development tools,")
    print("创建一个应用(名字随便填),把 api_id 和 api_hash 填进来。")
    while True:
        try:
            api_id = validate_api_id(ask("api_id"))
            api_hash = validate_api_hash(ask("api_hash"))
            break
        except WizardError as e:
            if not retry_or_exit("填写 api_id/api_hash", e):
                raise
    bak = backup_if_exists(TG_API_PATH)
    if bak:
        print(f"旧 tg-api.json 已备份为 {os.path.basename(bak)}")
    data = build_tg_api(api_id, api_hash)
    write_secret_file(TG_API_PATH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    print(f"已写入 tg-api.json(权限 0600)✓")
    return data


# ---------- 第 3 步:bot token ----------

def _load_existing_bot_token():
    try:
        with open(BOT_TOKEN_PATH, encoding="utf-8") as f:
            return validate_bot_token(f.read())
    except Exception:
        return None


def ask_bot_token():
    """引导填写 bot token,getMe 校验后写入 bot-token.txt(0600)。

    返回 (bot_id, bot_username)。
    """
    existing = _load_existing_bot_token()
    if existing and ask_yes_no("检测到已有 bot-token.txt,校验后复用吗?", default=True):
        try:
            bot_id, username = verify_bot_token(existing)
            print(f"复用已有机器人:@{username} (id={bot_id})✓")
            return bot_id, username
        except WizardError as e:
            print(f"已有 token 校验没通过({e}),重新填写。")
    print("请在 Telegram 里打开 @BotFather → /newbot → 按提示起名,")
    print("把给你的 token 整段复制过来。")
    while True:
        try:
            token = validate_bot_token(ask_secret("bot token"))
            print("正在向 Telegram 校验 token……")
            bot_id, username = verify_bot_token(token)
            break
        except WizardError as e:
            if not retry_or_exit("填写 bot token", e):
                raise
    bak = backup_if_exists(BOT_TOKEN_PATH)
    if bak:
        print(f"旧 bot-token.txt 已备份为 {os.path.basename(bak)}")
    write_secret_file(BOT_TOKEN_PATH, token + "\n")
    print(f"机器人校验通过:@{username} (id={bot_id}),已写入 bot-token.txt(权限 0600)✓")
    return bot_id, username


# ---------- 第 4 步:登录 userbot(二维码优先,手机号兜底) ----------

def _print_qr(url):
    """打印登录链接;装了 qrcode 库时顺带打 ASCII 二维码。"""
    print(f"登录链接:{url}")
    try:
        import qrcode
    except ImportError:
        print("(没装 qrcode 库就不打二维码图案了:用手机 Telegram 打开上面的链接,"
              "或在「设置 → 设备 → 关联桌面设备」里扫码——链接也可以转发到手机上点开。)")
        return
    qr = qrcode.QRCode()
    qr.add_data(url)
    qr.print_ascii(invert=True)


async def _login_via_qr(client):
    """二维码登录:链接约 30 秒过期,过期自动刷新,扫码后等 wait() 返回。"""
    from telethon.errors import SessionPasswordNeededError

    print("请用手机 Telegram 扫码:设置 → 设备 → 关联桌面设备。")
    print("二维码约 30 秒过期,过期会自动刷新,以最新一条为准。按 Ctrl+C 可改用手机号登录。")
    qr = await client.qr_login()
    while True:
        _print_qr(qr.url)
        try:
            return await qr.wait()
        except SessionPasswordNeededError:
            print("该账号开了两步验证,请输入两步验证密码。")
            password = ask_secret("两步验证密码")
            return await client.sign_in(password=password)
        except asyncio.TimeoutError:
            print("二维码过期,正在刷新……")
            await qr.recreate()


async def _login_via_phone(client):
    """手机号+验证码登录(两步验证用隐藏输入)。"""
    from telethon.errors import (
        PhoneCodeInvalidError,
        PhoneNumberInvalidError,
        SessionPasswordNeededError,
    )

    while True:
        phone = ask("手机号(带国家区号,如 +8613800000000)")
        try:
            await client.send_code_request(phone)
            break
        except PhoneNumberInvalidError:
            print("手机号格式不对,请带国家区号重输。")
    print("验证码已发送到你的 Telegram(或短信)。")
    while True:
        code = ask("验证码")
        try:
            return await client.sign_in(phone, code)
        except PhoneCodeInvalidError:
            print("验证码不对,请核对后重输。")
        except SessionPasswordNeededError:
            print("该账号开了两步验证,请输入两步验证密码。")
            password = ask_secret("两步验证密码")
            return await client.sign_in(password=password)


async def _login_userbot_async(session_name, api):
    from telethon import TelegramClient

    client = TelegramClient(os.path.join(BASE, session_name),
                            int(api["api_id"]), str(api["api_hash"]))
    try:
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"session「{session_name}」已登录:{me.first_name} (id={me.id}),复用 ✓")
            return me.id, (me.first_name or "")
        print(f"session「{session_name}」还没登录,现在登录(登录态只保存在本机 session 文件里)。")
        use_qr = ask_yes_no("用二维码登录吗?(选否走手机号+验证码)", default=True)
        if use_qr:
            try:
                me = await _login_via_qr(client)
            except KeyboardInterrupt:
                print("\n已取消扫码,改用手机号登录。")
                me = await _login_via_phone(client)
        else:
            me = await _login_via_phone(client)
        session_path = os.path.join(BASE, f"{session_name}.session")
        if os.path.exists(session_path):
            try:
                os.chmod(session_path, 0o600)
            except OSError:
                pass
        print(f"登录成功:{me.first_name} (id={me.id}),session 已保存为 {session_name}.session ✓")
        return me.id, (me.first_name or "")
    finally:
        await client.disconnect()


def login_userbot(session_name, api):
    """登录一个 userbot 账号,返回 (me_id, 显示名)。失败给重试/退出选项。"""
    while True:
        try:
            return asyncio.run(_login_userbot_async(session_name, api))
        except WizardError:
            raise
        except KeyboardInterrupt:
            raise WizardError("已取消登录。")
        except Exception as e:
            if not retry_or_exit(f"登录账号({session_name})", f"{type(e).__name__}: {e}"):
                raise


# ---------- 第 5 步:论坛群(新建或校验已有) ----------

async def _setup_new_group_async(session_name, api, bot_username, title):
    """新建论坛群 + 机器人入群设管理员(复用 setup_account 的逻辑)。"""
    import setup_account
    from telethon import TelegramClient

    client = TelegramClient(os.path.join(BASE, session_name),
                            int(api["api_id"]), str(api["api_hash"]))
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise WizardError(f"session「{session_name}」未登录,请先完成上一步登录。")
        gid = await setup_account.ensure_own_group(client, title, None)
        entity = await client.get_entity(gid)
        try:
            bot_entity = await client.get_entity(bot_username)
        except Exception as e:
            raise WizardError(f"解析不到机器人 @{bot_username}({e}),请确认机器人用户名无误、且已在 @BotFather 创建。") from e
        await setup_account.ensure_bot_admin(client, entity, bot_entity)
        return gid
    except setup_account.StepError as e:
        raise WizardError(str(e)) from e
    finally:
        await client.disconnect()


async def _verify_existing_group_async(session_name, api, bot_username, group_id):
    """校验已有群:能解析、话题已开、机器人是管理员(不是就尝试拉入并设管理员)。"""
    import setup_account
    from telethon import TelegramClient
    from telethon.errors import UserNotParticipantError
    from telethon.tl.functions.channels import GetParticipantRequest
    from telethon.tl.types import ChannelParticipantAdmin, ChannelParticipantCreator

    client = TelegramClient(os.path.join(BASE, session_name),
                            int(api["api_id"]), str(api["api_hash"]))
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise WizardError(f"session「{session_name}」未登录,请先完成上一步登录。")
        try:
            entity = await client.get_entity(int(group_id))
        except Exception as e:
            raise WizardError(
                f"解析不到群 {group_id}({e})。请确认群 ID 正确(形如 -100xxxxxxxxxx)、"
                "且登录账号在群里。") from e
        if not getattr(entity, "forum", False):
            raise WizardError(
                "这个群没开启话题功能。请在群设置里打开「话题」(Topics)后重试,"
                "或改选自动新建论坛群。")
        try:
            bot_entity = await client.get_entity(bot_username)
        except Exception as e:
            raise WizardError(f"解析不到机器人 @{bot_username}({e})。") from e
        is_admin = False
        try:
            p = await client(GetParticipantRequest(entity, bot_entity))
            is_admin = isinstance(p.participant,
                                  (ChannelParticipantAdmin, ChannelParticipantCreator))
        except UserNotParticipantError:
            is_admin = False
        except Exception:
            is_admin = False
        if is_admin:
            print(f"机器人 @{bot_username} 已是该群管理员 ✓")
        else:
            print(f"机器人 @{bot_username} 还不是该群管理员,正在拉入并设为管理员……")
            await setup_account.ensure_bot_admin(client, entity, bot_entity)
        return int(group_id)
    except setup_account.StepError as e:
        raise WizardError(
            f"{e}\n也可以手动处理:把 @{bot_username} 拉进群并设为管理员"
            "(需开启「管理话题」权限),再回来选「用已有群」。") from e
    finally:
        await client.disconnect()


def setup_group(session_name, api, bot_username):
    """建群或校验已有群,返回群 ID(标记 ID,-100 开头)。"""
    while True:
        try:
            print("论坛群用来一人一话题地收私聊。")
            choice = ask("1=自动新建论坛群(推荐)  2=用已有群", default="1")
            if choice == "2":
                raw = ask("已有群的 ID(形如 -100xxxxxxxxxx)")
                try:
                    gid = int(raw)
                except ValueError:
                    raise WizardError("群 ID 必须是数字(形如 -100xxxxxxxxxx)。")
                return asyncio.run(_verify_existing_group_async(
                    session_name, api, bot_username, gid))
            title = ask("新群群名", default=DEFAULT_GROUP_TITLE)
            return asyncio.run(_setup_new_group_async(
                session_name, api, bot_username, title))
        except WizardError as e:
            if not retry_or_exit("准备论坛群", e):
                raise
        except KeyboardInterrupt:
            raise WizardError("已取消。")
        except Exception as e:
            if not retry_or_exit("准备论坛群", f"{type(e).__name__}: {e}"):
                raise


# ---------- 多账号添加(可选,默认关) ----------

async def _add_account_async(main_session, alt_session, api, bot_username,
                             main_group_id, title):
    """给新增账号:建自有群+机器人管理员 → 加入主群 → 两边隐私例外。

    复用 setup_account 的 ensure_own_group / ensure_bot_admin /
    ensure_member / ensure_privacy_allow_chat。返回自有群 ID。
    """
    import setup_account
    from telethon import TelegramClient

    alt_client = TelegramClient(os.path.join(BASE, alt_session),
                                int(api["api_id"]), str(api["api_hash"]))
    main_client = TelegramClient(os.path.join(BASE, main_session),
                                 int(api["api_id"]), str(api["api_hash"]))
    try:
        await alt_client.connect()
        if not await alt_client.is_user_authorized():
            raise WizardError(f"session「{alt_session}」未登录,请先完成该账号登录。")
        alt_me = await alt_client.get_me()
        await main_client.connect()
        if not await main_client.is_user_authorized():
            raise WizardError(f"主账号 session「{main_session}」未登录,已停下。")

        own_gid = await setup_account.ensure_own_group(alt_client, title, None)
        own_entity = await alt_client.get_entity(own_gid)
        try:
            bot_entity = await alt_client.get_entity(bot_username)
        except Exception as e:
            raise WizardError(f"新账号解析不到机器人 @{bot_username}({e})。") from e
        await setup_account.ensure_bot_admin(alt_client, own_entity, bot_entity)

        await setup_account.ensure_member(
            main_client, alt_client, alt_me, int(main_group_id), "主群")
        await setup_account.ensure_privacy_allow_chat(alt_client, int(main_group_id), "新账号")
        await setup_account.ensure_privacy_allow_chat(main_client, int(main_group_id), "主账号")
        return own_gid
    except setup_account.StepError as e:
        raise WizardError(str(e)) from e
    finally:
        await alt_client.disconnect()
        await main_client.disconnect()


def add_extra_account(index, api, bot_username, main_group_id):
    """添加第 index 个额外账号(index 从 1 起),返回 accounts 条目。"""
    tag = "alt" if index == 1 else f"alt{index}"
    session = f"relay{index + 1}"
    print(f"\n--- 添加账号 {tag}(session={session})---")
    _me_id, display_name = login_userbot(session, api)
    title = ask("该账号自有论坛群群名", default=f"{display_name or tag}私聊")
    while True:
        try:
            own_gid = asyncio.run(_add_account_async(
                "relay", session, api, bot_username, main_group_id, title))
            break
        except WizardError as e:
            if not retry_or_exit(f"账号 {tag} 接入", e):
                raise
        except Exception as e:
            if not retry_or_exit(f"账号 {tag} 接入", f"{type(e).__name__}: {e}"):
                raise
    label = ask("账号昵称(镜像到主群时话题名前缀,回车用 TG 显示名)", default="")
    print(f"账号 {tag} 接入完成,自有群 group_id={own_gid} ✓")
    return build_account_entry(tag, session, own_gid, label=label)


# ---------- 第 6 步:写 relay.json ----------

def write_relay_config(cfg):
    """备份旧 relay.json 后以 0600 写入新配置。"""
    bak = backup_if_exists(RELAY_JSON_PATH)
    if bak:
        print(f"旧 relay.json 已备份为 {os.path.basename(bak)}")
    write_secret_file(RELAY_JSON_PATH,
                      json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    print("已写入 relay.json(权限 0600)✓")


# ---------- 第 7 步:systemd 托管 ----------

def _sudo_prefix():
    """root 返回 [],有 sudo 返回 ['sudo'],都没有返回 None。"""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if shutil.which("sudo"):
        return ["sudo"]
    return None


def install_systemd(unit_text):
    """装 systemd 服务并 enable+start。装不了时打印手动方法。返回是否已启动。"""
    unit_path = f"/etc/systemd/system/{SERVICE_NAME}.service"
    prefix = _sudo_prefix()
    if not shutil.which("systemctl") or prefix is None:
        print("当前环境装不了 systemd 服务(没有 systemctl 或 sudo),请手动处理:")
        print(f"1) 把下面内容存为 {unit_path}:")
        print(unit_text)
        print("2) 执行:sudo systemctl daemon-reload && "
              f"sudo systemctl enable --now {SERVICE_NAME}")
        print(f"或者直接前台运行:cd {BASE} && {sys.executable} relay3.py")
        return False
    try:
        subprocess.run(prefix + ["tee", unit_path], input=unit_text,
                       text=True, check=True, capture_output=True)
        subprocess.run(prefix + ["systemctl", "daemon-reload"], check=True)
        subprocess.run(prefix + ["systemctl", "enable", "--now", SERVICE_NAME], check=True)
    except subprocess.CalledProcessError as e:
        raise WizardError(
            f"systemd 安装失败(退出码 {e.returncode})。可以手动执行:"
            f"sudo systemctl daemon-reload && sudo systemctl enable --now {SERVICE_NAME}") from e
    print(f"systemd 服务 {SERVICE_NAME} 已安装并启动 ✓")
    return True


def setup_systemd():
    """生成 unit 并(经用户确认)安装。返回服务是否已由 systemd 启动。"""
    template = None
    if os.path.exists(SERVICE_EXAMPLE_PATH):
        with open(SERVICE_EXAMPLE_PATH, encoding="utf-8") as f:
            template = f.read()
    unit_text = render_systemd_unit(BASE, sys.executable, template)
    if not ask_yes_no("安装 systemd 服务并立即启动吗?(选否稍后可手动启动)", default=True):
        print("跳过 systemd。手动启动命令:")
        print(f"  cd {BASE} && {sys.executable} relay3.py")
        print("或把下面内容存为 /etc/systemd/system/"
              f"{SERVICE_NAME}.service 后 enable:")
        print(unit_text)
        return False
    return install_systemd(unit_text)


# ---------- 第 8 步:收尾验证 ----------

def verify_service(started_by_systemd):
    """检查服务状态与最近日志,打印成功提示和基本用法。"""
    if started_by_systemd:
        try:
            r = subprocess.run(["systemctl", "is-active", SERVICE_NAME],
                               capture_output=True, text=True, timeout=10)
            state = r.stdout.strip()
        except Exception:
            state = "unknown"
        print(f"服务状态:{state}")
        try:
            r = subprocess.run(["journalctl", "-u", SERVICE_NAME, "-n", "15",
                                "--no-pager"], capture_output=True, text=True, timeout=10)
            tail = (r.stdout or "").strip()
            if tail:
                print("最近日志(最后 15 行):")
                print(tail)
            if "已登录" in tail:
                print("日志里已看到登录成功 ✓")
        except Exception:
            print(f"(读不到 journal 日志,可手动看:journalctl -u {SERVICE_NAME} -f)")
        if state != "active":
            print("⚠️ 服务没在运行,请看上面的日志排查;修好后执行 "
                  f"systemctl restart {SERVICE_NAME}。")
    else:
        print("未用 systemd 托管:手动运行 "
              f"cd {BASE} && {sys.executable} relay3.py 后看日志确认登录成功。")
    print("""
===== 部署完成 =====
基本用法:
- 陌生人私聊会自动转发进论坛群,一人一个话题;在话题里回复即以你本人名义发回。
- 在任意话题发 /dm @用户名 内容:主动给某人发私聊并建话题。
- /topics 看话题列表;/block 拉黑;/report 拉黑+举报;/release 放行隔离的广告。
- 配置文件:relay.json(改完逻辑层会自动热重载;改账号/群 ID 需重启服务)。
""")


# ---------- dry-run 计划 ----------

def print_dry_run_plan():
    print("[dry-run] 只打印计划,不写文件、不登录、不联网。\n")
    ensure_dependencies(dry_run=True)
    print("\n[dry-run] 第 2 步:引导填 api_id/api_hash(去 my.telegram.org 获取),")
    print("         校验格式后以 0600 写入 tg-api.json(已有则先备份)。")
    print("\n[dry-run] 第 3 步:引导填 bot token(去 @BotFather 创建),调 getMe 校验,")
    print("         显示机器人用户名后以 0600 写入 bot-token.txt(已有则先备份)。")
    print("\n[dry-run] 第 4 步:登录 userbot——优先二维码(打印 tg://login 链接,"
          "有 qrcode 库打 ASCII 码,过期自动刷新),不可用时回退手机号+验证码+两步验证;")
    print("         生成 relay.session(已有且已登录则复用)。")
    print("\n[dry-run] 第 5 步:论坛群——默认自动新建(开话题、机器人入群设管理员);")
    print("         或选已有群并校验话题已开、机器人是管理员。")
    print("\n[dry-run] 第 6 步:生成 relay.json(单账号默认;问一句是否添加第二个账号,"
          "默认否),内容形如:")
    demo = build_relay_config(-1001234567890, 123456789, "your_bot_username")
    print(json.dumps(demo, ensure_ascii=False, indent=2))
    print("\n[dry-run] 第 7 步:按 tg-relay3.service.example 生成 systemd unit"
          f"(WorkingDirectory={BASE},ExecStart={sys.executable} relay3.py),")
    print("         有 sudo 就装到 /etc/systemd/system 并 enable+start,否则打印手动命令。")
    print("\n[dry-run] 第 8 步:验证服务 active、看最近日志,打印成功提示和基本用法。")
    print("\n[dry-run] 计划打印完毕,没有做任何改动。")


# ---------- 主流程 ----------

def run_wizard(dry_run=False):
    print("tg-pm-relay 一键部署向导")
    print("全程在本机完成:密钥只进本机文件(0600),不外发。按 Ctrl+C 可随时退出。")
    if dry_run:
        print_dry_run_plan()
        return

    step_banner(1, "环境检查")
    ensure_dependencies()

    step_banner(2, "填写 api_id / api_hash")
    api = ask_api_credentials()

    step_banner(3, "填写机器人 token")
    bot_id, bot_username = ask_bot_token()

    step_banner(4, "登录你的 Telegram 账号(userbot)")
    login_userbot("relay", api)

    step_banner(5, "准备论坛群")
    group_id = setup_group("relay", api, bot_username)

    step_banner(6, "生成配置 relay.json")
    extra_accounts = []
    index = 0
    while ask_yes_no("要添加第二个账号吗?(多账号为可选功能)", default=False):
        index += 1
        extra_accounts.append(add_extra_account(index, api, bot_username, group_id))
    cfg = build_relay_config(group_id, bot_id, bot_username, extra_accounts)
    write_relay_config(cfg)

    step_banner(7, "systemd 托管")
    started = setup_systemd()

    step_banner(8, "验证")
    verify_service(started)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="tg-pm-relay 交互式一键部署向导:装依赖 → 填 api_id/api_hash → "
                    "填机器人 token → 登录账号(二维码优先) → 建论坛群 → 生成 "
                    "relay.json(单账号默认,多账号可选) → systemd 托管 → 验证。",
        epilog="示例:python3 install.py        # 正式部署(交互式)\n"
               "      python3 install.py --dry-run  # 只看计划,不做任何改动")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印将要做的事,不写文件、不登录、不联网")
    args = parser.parse_args(argv)
    try:
        run_wizard(dry_run=args.dry_run)
    except WizardError as e:
        print(f"\n部署未完成:{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    except Exception as e:  # 不裸抛堆栈,给用户一句人话
        print(f"\n部署未完成:遇到未预料的错误({type(e).__name__}: {e})。"
              "请把这句报错和出错步骤记下来反馈。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
