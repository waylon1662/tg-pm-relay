# tg-pm-relay — Telegram 私聊自动转发（话题版）

把陌生人的 Telegram 私聊自动转发进你的私有话题群，一人一个话题；你在话题里打字回复，消息会以你本人的名义发回给对方。适合不想让陌生人直接打扰主号、又要统一处理私聊的人。

## 功能

- **一人一话题**：陌生人首条私聊自动建话题，话题标题是对方名字；对方改名后标题自动同步。
- **双向引用**：对方引用你、你引用对方，都带真正的引用框，能定位到具体哪一条。
- **垃圾过滤**：关键词打分过滤（`spam_filter.py`），命中广告的私聊进「🗑 垃圾消息」话题，并自动拉入 Telegram 官方黑名单、自动归档；已有话题的老对话免检，不误伤熟人。
- **媒体保真**：图片/视频/文件按原文件转发重发，不下载再上传、不重压缩（照片仍受 Telegram 平台统一处理）。
- **主动私聊**：任意话题发 `/dm @用户名 想说的话`，自动建话题并以你的名义发首条，对方回复自动进话题。
- **热重载**：改 `relay_logic.py` 或 `spam_filter.py` 后自动生效，连接不断；话题发 `/reload` 可手动重载；新代码写错时保留旧逻辑，服务不会挂。
- **保推送**：脚本让账号保持离线状态，避免常连在线压掉手机私聊推送。

## 原理

一个进程里同时登录两个客户端（Telethon）：

- **你的账号（userbot）**：读陌生人私聊、以你的名义发回复、执行拉黑/归档；
- **机器人（Bot API）**：在话题群里以机器人身份发消息、读你的话题回复。

机器人读不到你个人号的私聊，所以 userbot 必须存在；机器人在话题里露脸，让话题看起来像正常私聊（引用框、署名都对得上）。陌生人只看到你的账号，看不到机器人，也不需要先和机器人对话。

## 安装

1. **建话题群**：建一个私有群，开启「话题」功能，把你的机器人拉进群并设为管理员（需要管理话题权限）。
2. **建机器人**：找 @BotFather 建一个机器人，拿到 token；关闭它的 Group Privacy（`/setprivacy` 设为 Disable），否则它读不到群消息。
3. **拿 api_id/api_hash**：到 https://my.telegram.org 登录后创建应用，拿到 api_id 和 api_hash。
4. **填配置**（复制示例文件改名）：
   - `relay.json.example` → `relay.json`：填 `group_id`（话题群 ID，负数）、`bot_id`、`bot_username`；`handoff_group_id` 可选（媒体中转群，不填则用机器人私聊中转）；`orig_relay_log` 可选（旧版去重日志路径，一般留空）。
   - `tg-api.json.example` → `tg-api.json`：填 `api_id`、`api_hash`。
   - `bot-token.txt.example` → `bot-token.txt`：只放机器人 token 一行。
5. **装依赖并首次登录**：
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ./venv/bin/python relay3.py
   ```
   首次运行会让你输手机号+验证码登录你的账号（机器人用 token 自动登录）。登录成功后生成 `relay.session` 和 `bot.session`，**这两个文件等于登录凭证，千万不要外泄**。
6. **常驻运行**（可选）：参考 `tg-relay3.service.example` 写 systemd 服务，或用 `nohup` / tmux 挂着。

## 命令（在话题里发）

| 命令 | 说明 |
|---|---|
| `/dm @用户名 [消息]` | 主动私聊陌生人，自动建话题；不带消息则只建话题 |
| `/block` | 拉黑当前话题的对方（进 Telegram 官方黑名单） |
| `/unblock [ID]` | 解除拉黑 |
| `/blocklist` | 看拉黑名单 |
| `/reload` | 手动热重载逻辑层 |

## 热重载

转发/过滤/命令逻辑都在 `relay_logic.py`，过滤词表在 `spam_filter.py`。核心 `relay3.py` 只管连接和状态。改这两个文件保存后约 5 秒自动重载，连接不断；新代码有语法错误时自动保留旧逻辑并在日志里报错。改核心文件本身仍需重启进程。

## 注意事项

- **联系人不转发**：判断只看是不是联系人，不看谁先发消息。想让某人不进转发，先把他加为联系人。
- **垃圾过滤可调**：词表和阈值在 `spam_filter.py`，改完自动热重载。误杀的正常消息去原私聊回复即可，或发 `/unblock <ID>` 解除拉黑。
- **账号安全**：`relay.session`、`bot.session`、`bot-token.txt`、`tg-api.json` 不要提交到 git、不要发给别人（仓库的 `.gitignore` 已默认排除）。
- 本脚本是个人自用工具，请自行评估 Telegram 服务条款与账号风险。

## 文件说明

- `relay3.py` — 核心：连接、状态、热重载机制（一般不用改）
- `relay_logic.py` — 逻辑层：转发、过滤、命令（可热重载）
- `spam_filter.py` — 垃圾过滤词表与打分（可热重载）
- `state3.json` — 运行状态（话题映射/拉黑名单，自动生成，不要手改）

## 致谢

本项目的原版转发脚本（relay.py）出自 [@xxzhil](https://github.com/xxzhil)，在此基础上改造为机器人话题版并持续维护。感谢原作者的开源分享。
