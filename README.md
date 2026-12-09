<div align="center">

# tg-pm-relay — Telegram 私聊自动转发（话题版）

[![GitHub stars](https://img.shields.io/github/stars/waylon1662/tg-pm-relay?style=flat-square)](https://github.com/waylon1662/tg-pm-relay/stargazers)
[![Release](https://img.shields.io/github/v/release/waylon1662/tg-pm-relay?style=flat-square)](https://github.com/waylon1662/tg-pm-relay/releases)
[![Last commit](https://img.shields.io/github/last-commit/waylon1662/tg-pm-relay?style=flat-square)](https://github.com/waylon1662/tg-pm-relay/commits)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Telethon 1.46](https://img.shields.io/badge/Telethon-1.46-2CA5E0?style=flat-square&logo=telegram&logoColor=white)](https://github.com/LonamiWebs/Telethon)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue?style=flat-square)](LICENSE)

[简体中文](README.md) | [English](README.en.md)

</div>

把陌生人的 Telegram 私聊自动转发进你的私有话题群，一人一个话题；你在话题里打字回复，消息会以你本人的名义发回给对方。适合不想让陌生人直接打扰主号、又要统一处理私聊的人。

## 一键部署

```bash
git clone https://github.com/waylon1662/tg-pm-relay.git
cd tg-pm-relay
python3 install.py
```

运行后按中文提示一步步走即可：填 api_id、机器人 token、扫码登录、自动建群、写配置、托管服务。单账号默认，多账号可选。

## 目录

- [一键部署](#一键部署)
- [功能](#功能)
- [原理](#原理)
- [安装](#安装)
- [命令（在话题里发）](#命令在话题里发)
- [广告隔离复查](#广告隔离复查)
- [siy 开话题](#siy-开话题)
- [启动对账](#启动对账)
- [多账号支持](#多账号支持)
- [重放防护](#重放防护)
- [运维脚本（scripts/）](#运维脚本scripts)
- [热重载](#热重载)
- [注意事项](#注意事项)
- [文件说明](#文件说明)
- [联系方式](#联系方式)
- [致谢](#致谢)

## 功能

- **一人一话题**：陌生人首条私聊自动建话题，标题为对方名字，对方改名后自动同步。
- **双向引用**：双方的引用回复都带真正的引用框，能定位到具体哪一条。
- **双向同步**（编辑/删除/已读/贴表情，只对本次启动后发出的消息生效；映射在 `state3.json` 的 `sync_map`/`sync_rev`，重部署后旧消息同步不了）：
  - 编辑/删除：话题里改/删自己发的、对方在私聊里改/删，另一侧同步；媒体只同步文字说明（换图 Telegram 不支持编辑）。你在话题里删对方的副本只清映射、不删对方原消息；对方删你发给他的消息，话题里那条保留。对方删自己发来的消息默认副本同步删；开启防撤回（`relay.json` 里 `"anti_recall": true`，默认关）后副本保留，文字末尾标「（对方已撤回）」，媒体/无文字消息发一条撤回提示。
  - 已读：对方已读后话题里变双勾；反方向默认不标已读（对方看不到你已读），`"mark_read_on_forward": true` 可开启一进话题就标已读。
  - 贴表情：双向同步，含自定义表情和取消同步，付费星星（⭐）不同步；对方贴的在话题副本上由机器人代贴（私聊里的归属始终正确），你贴的以本人账号贴；非 Premium 每条限一种，超限自动只贴第一种。
- **话题删后自动重建**：手动删掉某话题后，对方再发消息会自动重建，不会落进 General 或丢消息。
- **陌生人人机验证**（可选，默认关）：`relay.json` 里 `"stranger_mode": "verify"` 开启后，新陌生人首条私聊先验证（最外层，先于广告打分）：本号发提示，对方发任意表情包或原样回复提示里的 4 位随机关键词（等宽格式，点击可复制）才通过，通过后暂存消息才建话题转发；`verify_timeout`（默认 600 秒）内不验证则丢弃。联系人、已有话题、已验证、本号主动私聊过的人免验证。话题里发 `/unverify` 可标记重新验证（不删话题：对方下次私聊会被验证拦截，通过后消息进原话题；联系人被标记后也会被拦截，方便测试）。默认 `"report"` 保持原有隔离复查行为。
- **垃圾过滤**：关键词打分（`spam_filter.py`），命中广告的私聊进「🗑 垃圾消息」话题隔离复查，等你点按钮处理（拉黑/拉黑+举报/放行），不再自动拉黑；已有话题的老对话免检。
- **自动归档+静音**：非联系人建话题或进隔离后，自动归档并永久静音该私聊；联系人不归档、不静音。
- **媒体保真**：图片/视频/文件按原文件转发重发，不下载再上传、不重压缩（照片仍受 Telegram 平台统一处理）。
- **主动私聊**：任意话题发 `/dm @用户名 想说的话`，自动建话题并以你的名义发首条，对方回复自动进话题。
- **热重载**：改 `relay_logic.py` 或 `spam_filter.py` 后自动生效、连接不断（话题发 `/reload` 可手动重载）；新代码写错时保留旧逻辑，服务不会挂。
- **保推送**：账号保持离线状态，避免常连在线压掉手机私聊推送。
- **版本自查**：启动时和每 6 小时查一次本仓库最新提交，有新版本在话题群提示；`"update_notify": false` 可关（只记日志）。
- **多账号支持**（可选，默认关闭）：一个进程同时挂多个账号，每账号独立话题群、全套功能；非主账号消息默认不论是否在线都镜像到主账号群，在主群就能回复；可选按在线状态暂停镜像（`presence_pause`，默认关）。详见下文「多账号支持」。

## 原理

一个进程里同时登录多个客户端（Telethon，多账号时每个账号一个 userbot 客户端 + 一个机器人客户端）：

- **你的账号（userbot）**：读陌生人私聊、以你的名义发回复、执行拉黑/归档；
- **机器人（Bot API）**：在话题群里以机器人身份发消息、读你的话题回复。

机器人读不到你个人号的私聊，所以 userbot 必须存在；机器人在话题里露脸，让话题看起来像正常私聊（引用框、署名都对得上）。陌生人只看到你的账号，看不到机器人，也不需要先和机器人对话。

## 安装

推荐用一键部署向导：

```bash
git clone https://github.com/waylon1662/tg-pm-relay.git
cd tg-pm-relay
python3 install.py
```

向导会按中文提示一步步引导：装依赖 → 填 api_id/api_hash → 填机器人 token（自动校验）→ 扫码登录你的账号（二维码过期自动刷新，扫码不可用时可改手机号+验证码）→ 自动建话题群并把机器人设为管理员 → 写好全部配置文件 → 生成并启动 systemd 服务。单账号默认，多账号可选（向导里会问一句，默认关）。先看流程不想真装可以加 `--dry-run`。密钥只在本机终端输入，不写进任何日志；生成的 session 文件等于登录凭证，千万不要外泄。

<details>
<summary><b>手动安装（备选）</b></summary>

不想用向导的话，也可以按下面步骤手动装：

1. **建机器人**：找 @BotFather 建一个机器人，拿到 token；关闭它的 Group Privacy（`/setprivacy` 设为 Disable），否则它读不到群消息。
2. **建话题群**：建一个私有群，开启「话题」功能，把机器人拉进群并设为管理员（需要管理话题权限）。
3. **拿 api_id/api_hash**：到 https://my.telegram.org 登录后创建应用，拿到 api_id 和 api_hash。
4. **填配置**（复制示例文件改名）：
   - `relay.json.example` → `relay.json`：填 `group_id`（话题群 ID，负数）、`bot_id`、`bot_username`；`handoff_group_id` 可选（媒体中转群，不填则用机器人私聊中转）；`update_notify` 可选（版本自查提示，默认开，设 `false` 则只记日志）；`anti_recall` 可选（防撤回，默认关）。默认只启用主账号，多账号是可选功能（见下文）。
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

</details>

## 命令（在话题里发）

聊天框打 `/` 会自动跳出命令菜单供点选（每个命令带说明），也可以直接打字发：

| 命令 | 说明 |
|---|---|
| `/dm @用户名 [消息]` | 主动私聊陌生人，自动建话题；不带消息则只建话题 |
| `siy 对方名字` | 只开话题、不发消息；名字支持 @用户名/ID/显示名（搜会话+全局搜索） |
| `/block` | 拉黑当前话题的对方（进 Telegram 官方黑名单） |
| `/unblock [ID]` | 解除拉黑 |
| `/blocklist` | 看拉黑名单 |
| `/report` | 举报并拉黑当前话题的对方 |
| `/unverify` | 取消验证：不删话题，对方下次私聊将被拦截重新人机验证 |
| `/reload` | 手动热重载逻辑层 |
| `/topics` | 列出所有话题和直达链接 |

## 广告隔离复查

命中广告打分阈值的私聊不再直接自动拉黑，而是进「🗑 垃圾消息」隔离复查话题（附评分和原因），等你复查。每条隔离说明下面带三个按钮，点一下就处理，不用记命令：

- **🚫 拉黑**：确认是广告，拉黑；垃圾话题里的广告副本与隔离说明立即删除
- **🚫 拉黑+举报**：先走 Telegram 官方举报接口真举报，再拉黑（话题信息卡上的按钮同理）；垃圾话题里的广告副本与隔离说明立即删除
- **✅ 放行**：误杀放行，建正常话题并把隔离期间的消息补转过去，垃圾话题里的副本与隔离说明立即删除，之后的消息正常中继

处理结果的确认提示 30 秒后自动删除。只有账号主人本人点的才算数。命令也还能用：`/block <ID>`、`/report <ID>`、`/release <ID>`、`/unblock <ID>`。

打分 = 文字打分（词表在 `spam_filter.py`）+ 行为信号：新陌生人首条消息带链接 +2、是转发消息 +2、媒体带链接再 +1、纯媒体 +1，叠加 ≥3 进隔离。已隔离的人后续消息继续进隔离话题，直到你处理。联系人和已有话题的人免检。

## siy 开话题

想主动找某人聊、又不想先发消息打扰：

- 任意话题里发 `siy 对方名字`（@用户名/数字 ID/显示名都行），开好话题后去里面打字即私聊发出
- 任意群里**回复**别人消息只发 `siy`，给被回复的人开/续话题；群里那条 siy 会变成话题链接，5 秒后自动删

`relay.json` 里 `"siy_enabled": false` 可关（默认开），`"dm_enabled": false` 可关 `/dm`。

## 启动对账

`relay.json` 里 `"reconcile_enabled": true` 后，每次启动会按每个话题第一条信息卡里的 ID 重建话题映射——`state3.json` 丢了也能恢复。只补映射、不删（清理失效映射需另开 `"reconcile_cleanup": true`）。

## 多账号支持

**可选功能，默认关闭，需要时按说明添加账号并启用。** 仓库默认配置只启用主账号（单账号开箱即用），`relay.json.example` 里第二个账号条目是 disabled 示例；不写 `accounts` 配置时也是原来的单账号行为，完全不变，镜像等逻辑不会误触发。

启用后，一个进程可以同时挂多个 Telegram 账号（比如主号 + 小号）：

- **每账号独立群**：每个账号有自己的论坛群，转发、回复、垃圾隔离、双向同步、归档静音都在各自群里进行，互不串扰。
- **镜像到主群**：非主账号的消息进自己群后，自动同步一份到主账号的话题群，话题标题带账号昵称前缀（如「小号·对方名字」，主账号无前缀；账号自己群里的话题不带前缀）。你在主群镜像话题里打字回复，消息以对应账号的名义发回给对方，同时在该账号自己的群话题里以该账号身份直接出现（不是机器人副本，看起来就像你在那个群里回的）；在该账号自己的群里回复，则由机器人同步一份到主群镜像话题。编辑/删除/贴表情三边同步。
- **镜像话题自动静音**：镜像话题创建时先静音并确认生效，再把内容转发进来，主群不会弹通知。
- **镜像自动标已读**（可选，`relay.json` 里 `"mirror_auto_read": true` 开启，默认关）：主群镜像话题的新消息自动标已读，清掉未读角标（Telegram 没有按话题隐藏角标的设置，这是唯一办法；不影响私聊的已读回执逻辑）。
- **自有账号之间私聊**：你的账号互相发私聊时，只进接收方自己群的话题，不镜像到主群，并照常自动归档+静音，不会自问自答成环。
- **在用检测（可选，默认关）**：默认子账号不论是否在线都镜像到主群。想按在线状态暂停，就把 `relay.json` 里 `"presence_pause"` 改为 `true`：检测到你正在用某个非主账号（手机在那个号上活跃）时，暂停该账号往主群的镜像——你当时在那个号上能直接看到，不需要主群再同步一份；连续一段时间无活跃信号后自动恢复。
- **主动私聊**：`/dm` 是主账号，`/dm2`、`/dm3`…按 `accounts` 列表序号对应其他账号。

**在用检测的原理**：不自己查自己——userbot 会发离线状态保手机推送，自查在线状态会被污染。改由**其他账号的客户端互相查**：旁观者视角看到目标账号在线即判定在用（默认主账号查全部非主账号，主账号不可用时其他账号接替）；查不到准确状态时退回两个兜底信号：目标账号的会话活跃时间、目标账号发出的出站消息。状态切换会记日志并注明信号来源，方便核对误判。

**在用检测有延迟，不是实时**：在线状态靠轮询确认（每 `presence_poll_sec` 秒查一次，再加会话活跃等兜底信号），天然有延迟——就算所有账号都在同一个群里、通过群成员身份确认在线状态也一样，暂停和恢复都不会即时生效：刚拿起手机用的头一两分钟可能仍在镜像，放下后也要等检测窗口走完才恢复。介意延迟就保持默认关（全部镜像）。

⚠️ **前提：开启在用暂停（把 `presence_pause` 改为 `true`）时，各账号要能互相看到在线状态，按下面顺序准备：**

1. **先把所有账号拉进同一个群**（主群）：把主群加进每个账号「最后上线」隐私（设置 → 隐私与安全 → 最后上线）的「始终共享」例外，群成员即互相可见，以后新号进群自动共享。`setup_account.py` 部署时自动完成拉群和加例外（拉入被隐私限制时自动改走邀请链接并验证成员真的在群里）。
2. **再把账号互加为联系人**：把「最后上线」设为联系人可见，旁观者也能看到在线状态。这步脚本不做，需要手动设置。

两种都没做时（隐私设为「无人」且无例外），主信号失效，只剩会话活跃/出站消息等兜底信号，判断会变钝（暂停/恢复的时机不准）。默认关（`false`）时不需要这个前提（全部镜像，不看在用状态）。

配置：在 `relay.json` 的 `accounts` 列表里加一条（第一条是主账号，默认无话题标题前缀）。`relay.json.example` 里第二条默认是 `"enabled": false`（关闭），按下面部署要点准备好后改成 `true` 即启用：

```json
"accounts": [
  {"tag": "main", "session": "relay", "enabled": true},
  {"tag": "alt", "session": "relay2", "enabled": false, "label": "小号",
   "group_id": -100xxxxxxxxxx, "mirror": true,
   "presence_window_min": 10, "presence_poll_sec": 60, "mirror_backfill": false}
]
```

字段说明：

| 字段 | 说明 |
|---|---|
| `tag` | 账号唯一标识 |
| `session` | 该账号的 session 文件名 |
| `enabled` | 是否启用 |
| `label` | 账号昵称，话题标题前缀 = label +「·」，信息卡/话题列表/日志都用它；不填时登录后自动用该账号的 Telegram 显示名 |
| `group_id` | 该账号自己的论坛群 ID（负数）；与主群相同时不镜像 |
| `mirror` | 是否镜像到主群（默认主账号关、其他账号开） |
| `presence_window_min` | 在用检测窗口（分钟，默认 10）——连续这么久无活跃信号才恢复镜像 |
| `presence_poll_sec` | 在用检测轮询间隔（秒，默认 60） |
| `mirror_backfill` | 暂停期间的消息恢复后是否补镜像（默认 false，不补） |

部署要点（每个新账号）：推荐用一键脚本 `setup_account.py`（建自有论坛群、机器人入群设管理员、新账号加入主群与媒体中转群、两边「始终共享」隐私例外全自动，幂等可重跑；拉入被隐私限制时自动改走邀请链接并验证成员真的在群里），完整步骤和实测清单见 [DEPLOY-multi-account.md](DEPLOY-multi-account.md)，在用检测设计见 [multi-account-presence-design.md](multi-account-presence-design.md)。

<details>
<summary><b>手动等价步骤</b></summary>

1. 建该账号自己的论坛群（开启话题功能），把机器人拉进群并设为管理员（需要管理话题权限）。
2. 把该账号加进主群和媒体中转群（镜像转发/媒体中转要用）。
3. 用 `login_session.py` 生成该账号的 session：`./venv/bin/python login_session.py relay2`，按提示输手机号+验证码（两步验证密码只在终端输）。
4. 各账号按上文前提互设共享在线状态（先把主群加进「最后上线」隐私的「始终共享」例外，再互加联系人并设为联系人可见，见上文前提）。
5. 把 `relay.json` 里该账号的 `enabled` 改为 `true`，重启服务（多账号属于核心层改动，不能只靠热重载），看日志确认各账号都登录成功、镜像开关正常。

</details>

## 重放防护

重启后 Telegram 重放的旧消息（早于启动前 30 分钟）会被跳过，不会把旧回复重复发给对方。断线期间漏掉的消息用 `check_missed.py` 补查（先停服务再跑，或 `--dry-run` 只读预演）。

## 运维脚本（scripts/）

三个通用小脚本，本地或远程（ssh）都能跑，输出和退出码都适合挂 cron、systemd timer 或任何 AI 助手的轮询钩子——平时脚本自己跑，出事了再通知人，不用让 AI 一直盯着：

- `scripts/backup.sh`：备份 `state3.json` + 全部 session（保留最近 7 份）。退出码 0 成功、非 0 失败。
- `scripts/health_check.sh`：查 relay 服务是否在运行。退出码 0 在运行、1 不在运行、2 检查失败。
- `scripts/quarantine_check.sh`：查隔离名单还有没有人等复查。退出码 0 无人、2 有人（输出名单）、1 检查失败。

每个脚本头部有完整用法和环境变量说明（远程模式填 `REMOTE=user@host` 等）。示例：

```bash
# 每天备份
0 4 * * * /path/to/tg-pm-relay/scripts/backup.sh
# 每 5 分钟巡检,挂了才发通知(把 notify 换成你自己的通知命令)
*/5 * * * * /path/to/tg-pm-relay/scripts/health_check.sh || notify "relay 挂了"
```

## 热重载

转发/过滤/命令逻辑都在 `relay_logic.py`，过滤词表在 `spam_filter.py`。核心 `relay3.py` 只管连接和状态。改这两个文件保存后约 5 秒自动重载，连接不断；新代码有语法错误时自动保留旧逻辑并在日志里报错。改核心文件本身仍需重启进程。

## 注意事项

- **联系人也进话题**：联系人的私聊同样转发进话题，但免垃圾过滤、免自动归档+静音，首次建话题时自动补最近 50 条历史（双向）。
- **垃圾过滤可调**：词表和阈值在 `spam_filter.py`，改完自动热重载。误杀的正常消息去原私聊回复即可，或发 `/unblock <ID>` 解除拉黑。
- **账号安全**：`relay.session`、`bot.session`、`bot-token.txt`、`tg-api.json` 不要提交到 git、不要发给别人（仓库的 `.gitignore` 已默认排除）。
- 本脚本是个人自用工具，请自行评估 Telegram 服务条款与账号风险。

## 文件说明

| 文件 | 说明 |
|---|---|
| `install.py` | 交互式一键部署向导（装依赖→填凭证→扫码登录→自动建群→写配置→托管服务，`--dry-run` 可只看流程） |
| `test_install.py` | 向导的离线测试 |
| `relay3.py` | 核心：连接、状态、热重载机制（一般不用改） |
| `relay_state.py` | 状态结构与账号配置解析（多账号状态迁移，纯逻辑） |
| `relay_logic.py` | 逻辑层：转发、过滤、命令（可热重载） |
| `login_session.py` | 部署时给新账号生成 session 的交互登录脚本 |
| `setup_account.py` | 多账号一键部署：建群/入群/隐私例外（幂等可重跑） |
| `check_missed.py` | 断线漏发补查（先停服务再跑，或 `--dry-run` 只读预演） |
| `spam_filter.py` | 垃圾过滤词表与打分（可热重载） |
| `tests/` | 离线测试（197 个，`python -m unittest discover -s tests`；另有 `test_install.py` 22 个向导测试，共 219 个） |
| `DEPLOY-multi-account.md` / `multi-account-presence-design.md` | 多账号部署步骤与在用检测设计 |
| `state3.json` | 运行状态（话题映射/拉黑名单，自动生成，不要手改） |

## 联系方式

Bug 反馈和建议欢迎 Telegram 私聊：[@Waylon_x](https://t.me/Waylon_x)

## 致谢

本项目的原版转发脚本（relay.py）出自 [@xxzhil](https://github.com/xxzhil)，在此基础上改造为机器人话题版并持续维护。编辑/删除/已读/贴表情双向同步、广告隔离复查、siy 开话题、重放防护与启动对账移植自 [@xxzhil](https://github.com/xxzhil) 的 [Pm-Relay](https://github.com/xxzhil/Pm-Relay)。感谢原作者的开源分享。
