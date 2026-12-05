# 多账号部署步骤(新增一个非主账号)

配套设计:multi-account-presence-design.md(在用检测谁查谁)。
一键脚本:setup_account.py(建群/加机器人/入群/隐私例外全自动,幂等可重跑)。
也可以用 install.py 向导添加账号(向导里问「要添加第二个账号吗」时选 y,
登录/建群/入群/隐私例外同样自动完成);本文是手动等价步骤。

## 前提

- 在用检测(可选,默认关)要求各账号互相共享在线状态,按顺序准备:
  ①先把所有账号拉进同一个群(主群)并把主群加进每个账号「最后上线」
  隐私的「始终共享」例外——setup_account.py 会自动完成拉群和加例外;
  ②再把账号互加为联系人并把「最后上线」设为联系人可见(这步脚本不做,
  手动设置)。账号若在「从不共享」例外里放了主群,脚本会报错停下,
  要先手动删掉那条。presence_pause 保持默认关时不需要这个前提。
- 部署期间 tg-relay3 必须停着:setup_account.py 会同时连主账号与
  新账号两个 session,和运行中的服务抢同一 session 文件会冲突。

## 步骤

1. **停服务**
   `systemctl stop tg-relay3`

2. **登录新账号生成 session**(在终端输手机号/验证码/两步验证,
   密码不经过聊天):
   `cd <部署目录> && python login_session.py relay2`
   确认打印出新账号 id。

3. **一键部署**(建自有论坛群、机器人入群设管理员、新账号加入
   The Lobby 与媒体中转群、两边隐私例外):
   `python setup_account.py --tag alt`
   - 群名默认「账号昵称+私聊」,可用 `--title` 改。
   - 中途失败会停在该步并报错;修好后重跑即可(已完成的步骤自动跳过)。
   - 直接拉入受隐私限制时脚本自动改走邀请链接;也可以预先手动建链接,
     用 `--lobby-invite <链接>` / `--handoff-invite <链接>` 传入。
     拉入/链接加入后脚本都会验证新账号真在群里(拉入接口在隐私限制下
     可能返回成功却没加进去),验证不过会报错停下,不会静默跳过。
   - 记下输出的 me_id、group_id 和配置片段。

4. **填 relay.json**:把第 3 步输出的配置片段并入服务器上的 relay.json
   accounts 列表(同 tag 已有条目就替换;注意别整份覆盖服务器上那份,
   它可能有 handoff_group_id 等本地没有的键)。确认 `enabled: true`。

5. **同步代码文件**(首次多账号部署时):relay3.py、relay_logic.py、
   relay_state.py、setup_account.py、login_session.py 到部署目录
   (spam_filter.py 不变)。

6. **启动服务**
   `systemctl start tg-relay3`
   看 relay3.log:state 结构迁移备份、各账号「已登录」、话题群/镜像
   开关行。必须重启,不能只靠热重载(新逻辑依赖新核心 ctx 结构)。

## 实测清单

- [ ] 给新账号发一条私聊 → 它自己的群出现话题并转发;The Lobby 也
      出现一份(标题带账号昵称前缀)。
- [ ] 在 The Lobby 的镜像话题里回复 → 以新账号名义发出,且它自己的
      群话题里有「📤 我:」副本。
- [ ] 在新账号自己的群话题里回复 → 同样能发出,The Lobby 有副本。
- [ ] 编辑/删除/贴表情 → 私聊、自己群、The Lobby 三边同步。
- [ ] (仅 presence_pause 开启时)手机登新账号发一条私聊 → 日志出现
      「在用检测…暂停镜像」;之后的新私聊只进它自己的群,不进 The Lobby。
      默认关时跳过此项:不论是否在线都镜像。
- [ ] (仅 presence_pause 开启时)10 分钟无活跃后 → 日志出现恢复镜像;
      新私聊重新同步到 The Lobby。
- [ ] 拉黑按钮:在任一群的话题信息卡点「拉黑」→ 对应账号官方黑名单
      生效,两边话题清理一致。
- [ ] `grep 在用检测 relay3.log` 核对每次切换的信号来源与查询者。

## 回滚

停服务 → 还原旧 relay3.py/relay_logic.py/relay_state.py + 把
`state3.json.bak-pre-multi-*` 恢复为 state3.json → 启动。
代码和 state 必须一起回滚(旧代码读不了新结构 state)。
