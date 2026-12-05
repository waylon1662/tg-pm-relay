#!/usr/bin/env python3
"""生成一个 userbot session 文件(多账号支持:部署时给新增账号登录用)。

用法: python login_session.py relay2
会在同目录生成 relay2.session。交互式输入手机号、验证码、两步验证密码
(密码只在终端输入,不经过聊天、不落盘到任何日志)。

在服务器上跑:python login_session.py relay2
跑完确认打印出该账号的 id,再把 relay.json 里对应账号的 enabled 改成 true。
"""

import asyncio
import json
import os
import sys

from telethon import TelegramClient

BASE = os.path.dirname(os.path.abspath(__file__))


async def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "relay2"
    with open(os.path.join(BASE, "relay.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    with open(cfg.get("mibot_config", os.path.join(BASE, "tg-api.json")), encoding="utf-8") as f:
        api = json.load(f)
    client = TelegramClient(os.path.join(BASE, name), int(api["api_id"]), str(api["api_hash"]))
    await client.start()
    me = await client.get_me()
    print(f"登录成功: {me.first_name} (id={me.id}),session 已保存为 {name}.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
