# pm-assist 变更历史

## v1.32.0 — 无感支持第 1 步：PM 只收一条定时消息，其余转到后台

**上线记录（2026-12-29 22:36）**：镜像 `pm-assist:1.32.0-e6dcc98`，发布目录 `releases/quiet-support-e6dcc98`，上一版 `1.31.0-347bd01`，一次切换通过。只换业务镜像，挂载、`.env`、Hub 都没动。发布检查：1047 项测试在 Linux 全部通过；线上库副本上用假渠道对比了打开前后的待审建议推送和早报（没打开的项目收到的一样），画出了 12-30 早上那条定时消息（4 件，约 2.7 KB，没有内部用词），并演练了旧镜像在开着开关的库上照常启动。22:37 用同一份演练过的 `turn_on.py` 只给 719 改设置：`quiet_support` 打开，`absorb_daily_calls` 20，`absorb_daily_chars` 2000000，`_微信聊天` 目录加进不吸收清单（已登记的 28 份不再待读）；本田、雅迪和全局值没动。`absorb_mode` 仍是「每天发确认卡」，改成自动要先由用户确认。备份 `backups/20261229T143502Z-pre-quiet-support-hm87yaom`，回退在发布目录执行 `python3 ship.py rollback`。没验证：第一条定时消息的自动发送（2026-12-30 9 点）和飞书里真人点按钮。

起因：2026-12-29 用户要求「洗盘、提醒等概念不要让 PM 去理解太多，悄无声息地提供支持」。12-18 到 12-29 系统给 719 的 PM 主动发了 95 条消息，八类功能各发各的。本版只做「先静下来」，资料一到就问能不能关、自动读资料在下一版。

- 新开关 `quiet_support`（「无感支持」，默认关，按项目打开）。没打开的项目一切照旧。
- 新模块 `briefing.py`：打开的项目，工作日 9 点起每人一条「早上好，719 有 N 件事」，负责几个项目的合成一条，只列要紧的：能不能关的、逾期和今天到期的、一周内到期或有矛盾的新事、不知道归哪个项目的会议、建档问题。直接点按钮，或在对话里说「第 2 件做完了」。没有要紧的不发；没列出来的只说还有几件。
- 问几件随项目档案的完成比例变：低于 50% 每天最多 8 件（以补档案为主），50%–79% 6 件，都是早上、下午各一条；80% 及以上 4 件，只有早上一条。三个数字可按项目改（`quiet_items_*`）。同一件事连问两次没回应，改为一周提一次。
- 打开以后不再单独推送：早报和状态汇报、到期提醒卡、后台来源的待审建议卡、建档问答卡、停滞卡、周小结、试用期小结、信任建议、会议登记回执和待分拣卡；服务上线、下线通知只留在网页通知里，没打开的其他项目也不再给这个人发空早报。改文件的确认卡、账号审批、交接、资料吸收确认卡不变。
- 会议和资料里读到的事不再逐条审：先记着，不进待办清单。对话里新增 `query_unconfirmed`，答问题时能查到，并注明出处和「还没有确认」。
- 洗盘改为每周在后台整理一次，只提合并重复和关闭旧条目；它猜的日期、负责人不再采用，也不发报告。失败的第二天自动重试（原来失败了当天早报不提示、也不重试）。
- `absorb_daily_calls`、`absorb_daily_chars` 可以按项目设。建档问题「哪些资料或内容不用进台账？」改成「不用管？」。
- 新表 `briefings`，由 `init_db` 补上，不需要迁移；旧版本忽略它，可以直接换回 1.31.0。没有新依赖，`.env` 和挂载不变。

## v1.31.0 — 到期提醒：工作日早上把逾期和快到期的待办发给 PM

**上线记录（2026-12-29 17:53）**：镜像 `pm-assist:1.31.0-347bd01`，发布目录 `releases/due-reminder-347bd01`，上一版 `1.30.0-81d857d`，一次切换通过。只换业务镜像，挂载、`.env`、Hub 都没动。发布检查：1011 项测试在 Linux 通过；线上库副本上打开 719 和本田的开关，核对了收件人、条数和卡片大小，没有产生任何待发消息，并演练了旧镜像在开着开关的库上照常启动。上线后 `live.py` 通过。17:54 给 719 和本田打开「到期提醒」（雅迪和全局值仍为关），17:58 第一张卡发送成功：9 条，都是 719 的，本田当天没有要提的。备份 `backups/20261229T095118Z-pre-due-reminder-a3v0823g`，回退在发布目录执行 `python3 ship.py rollback`。没验证：飞书里真人点「完成」「改期」「作废」「撤回」，工作日 9 点的自动发送（第一次在 2026-12-30）。

起因：2026-12-29 用户反馈助手不会提醒待办到期。原来没有任何按截止日期主动推送的功能：早报里的「超期」由模型在 300 字的状态汇报里顺带提，会漏也会写错（当天 719 有 7 条逾期，早报只提了 2 条，其中 1 条早已改期）；定时任务要用户自己建。

- 新模块 `due_reminder.py`：工作日 9 点起每个 PM 一张卡，列已逾期、今天到期和下一个工作日到期的待办，多个项目合并，本人名下的在前，别人负责的单独一节。只查库，不调模型；没有要提的不发。
- 卡上直接「完成」「改期」「作废」，都能「撤回」。人点的就是决定，不再走待审建议；改动走 `todo.update` 操作并记审计。只有收到卡的人能点，已经在别处改过的不覆盖。
- 每 5 分钟检查一次、每人每天记一笔，不靠 9 点整的定时：服务 9 点以后才起来的，当天照样补发。周末和待审建议的免打扰时段不发；不认节假日。
- 设置新增「待办提醒」组：`due_reminder`（默认关，可按项目打开）、`due_reminder_hour`（9）、`due_reminder_late_days`（30，逾期更久的只报条数）。
- 新表 `due_reminders`，由 `init_db` 补上，不需要迁移；旧版本忽略它，可以直接换回 1.30.0。没有新依赖，`.env` 和挂载不变。
- 早报没有改。

**待验收**：在卡上点「改期」「撤回」各一次，在 `/todo show` 里核对。其他项目要用时在后台「项目」页打开「到期提醒」。

## v1.30.0 — 飞书和网页对话里也能改项目文件，同样要点确认卡

**上线记录（2026-12-28 21:16）**：镜像 `pm-assist:1.30.0-81d857d`，发布目录 `releases/chat-file-write-81d857d`，上一版 `1.29.0-e704753`，一次切换通过。只换业务镜像，挂载、`.env`、Hub 和项目的写入开关都没动。发布检查：988 项测试在 Linux 通过；线上库副本上核对了写工具只给开放写入的项目的私聊主对话（群聊、子任务没有），并演练了旧镜像回退。上线后 `live.py` 通过：719 逐次确认且可写，本田仍拒绝。备份 `backups/20261228T131528Z-pre-chat-file-write-x3ir21gt`，回退在发布目录执行 `python3 ship.py rollback`。没验证：真实模型会不会用好这几个工具，群晖上真正写一次文件。

起因：2026-12-28 晚在飞书私聊里让 PM 助理建测试文件，没有弹确认卡。原来写入只开放给外部 AI（MCP），对话里只有修改预览，而且模型把预览说成「接受后就会保存」，实际没有接受的入口。

- 项目打开写入（`/workspace write` 或后台）后，PM 私聊和网页对话多了 `write_file`、`edit_file`、`delete_file`、`list_file_changes`，和 MCP 共用 `ops_files` / `file_changes` 同一条路：版本核对、备份、撤回、审计、排除规则都一样。
- **对话里提出的改动一律发确认卡**，项目设成「直接写入」也一样。子任务、后台任务和群聊不能改文件。
- 版本号由服务端按本轮读到的内容带上，模型不用抄；没读过的文件不能改，只读了一部分的不能整份覆盖。
- `preview_edit` 只在还有项目没打开写入时给，说明和系统提示写明只能看、没有接受或保存的入口。差异改用代码块显示（原来在飞书里被当成标题和列表），网页对话也认代码块。
- 界面上「外部 AI 改文件」改叫「AI 改文件」。对话的工具记录里不记文件正文。
- 没有数据迁移、新依赖，`.env` 和挂载不变，可以直接换回 1.29.0。

**上线后验证**（719 已是逐次确认）：飞书私聊发「在 02每日草稿与沟通/1228 下建一份写入测试.md，内容写：写入测试」，应收到确认卡；点「同意写入」后在 File Station 核对内容、所有者和权限；再让它改一句、撤回、移到回收目录。

## v1.29.0 — 后台能改项目工作区设置、查看和撤回外部 AI 的文件改动

**上线记录（2026-12-28 18:20）**：镜像 `pm-assist:1.29.0-e704753`，发布目录 `releases/workspace-admin-e704753`，上一版 `1.28.0-e2afc61`，一次切换通过。只换业务镜像。发布检查：981 项测试在 Linux 通过；线上库副本上演练了改设置、列改动、PM 权限和旧镜像回退。上线后 `live.py` 通过：719 可写、本田仍拒绝。备份 `backups/20261228T101859Z-pre-workspace-admin-quhek06r`，回退在发布目录执行 `python3 ship.py rollback`。切换前 719 的写入已是「逐次确认」，还没有写过文件；真实客户端写入、飞书确认卡和群晖权限待用测试文件验证。

- **设置**：后台「配置 → 项目工作区 · NAS」每个已绑定的项目多了「设置」：允许模型读取、外部 AI 改文件（不能改 / 逐次确认，后台不提供「直接写入」）、敏感排除规则。只给管理员。打开了但目录没有可写挂载时写明「现在还写不了」和原因。
- **改动记录**：同一处的「改动记录」和「项目」页的「AI 改过的文件」列出最近 50 条，能看差异、同意、拒绝、撤回。项目的 PM 和管理员可用，走 `file.history` / `file.approve` / `file.reject` / `file.restore`，权限和审计在操作层；人在后台点撤回就是确认，不再发确认卡。关掉模型读取以后，后台照样能看记录（给 AI 看的不变）。
- 规则只有一份：`/workspace model|write|exclude` 命令和后台都走 `workspace.configure`，先全部检查再一次写入。排除规则按增减保存，两人先后改不会互相冲掉；超过 50 条会报错，原来是悄悄丢掉多出来的。
- 接口：`PATCH /admin/api/workspaces/{id}`、`GET /admin/api/projects/{name}/file-changes`、`GET /admin/api/file-changes/{id}`、`POST /admin/api/file-changes/{id}/approve|reject|restore`。
- 没有数据迁移、没有新依赖，`.env` 和挂载不变，可以直接换回 1.28.0。

## v1.28.0 — 外部 AI 经 MCP 读写项目文件

**上线记录（2026-12-28 16:07）**：镜像 `pm-assist:1.28.0-e2afc61`，发布目录 `releases/mcp-workspace-e2afc61`，上一版 `1.27.0-06696a6`。只换业务镜像，一次切换通过；`.env`、挂载、Hub、chatlog-mcp 都没动，没有数据迁移和新依赖。只上线了读：两个已绑定目录的项目 `write_mode` 都是 off，没有可写挂载。发布检查：978 项测试在 Linux 通过；线上库副本上经 MCP 操作列目录、查找、读文件（719、本田）正常，写入被拒，旧镜像能直接在新表结构上启动。上线后 `live.py` 通过，公网 `/mcp`、`/api/ingest` 返回 401。备份 `backups/20261228T080624Z-pre-mcp-workspace-0171mmyf`，回退在发布目录执行 `python3 ship.py rollback`。

仍未验证：真实客户端（claude.ai 等）经登录授权读文件；写入所需的群晖权限、Synology Drive 同时保存、飞书真实发确认卡。下面「上线步骤」第 1–3 步已完成，第 4 步（用测试文件走一遍）未做。

**写入挂载记录（2026-12-28）**：17:49 用 `releases/write-mount-719/mount719.py` 只给 719 目录加了可写挂载并重建 business，镜像和 `.env` 不变，约 2 分钟就绪。先在一次性容器里试过，再在线上容器核对：719 可写、和读取的是同一个目录，本田仍拒绝，原来的只读挂载不变。当时 `write_mode` 都是 off，当天稍后 719 打开为 confirm。备份 `backups/20261228T094648Z-pre-write-mount-719/compose.yaml`，写回并重建 business 即撤掉。

说明见 `docs/架构/操作层.md` 第 9 节。默认不开放写入；读取随本版上线即可用。

- **读**：MCP 新增 `file_list`、`file_find`、`file_search`、`file_read`、`file_history`（`pm.read`）。对话里的 `list_directory`、`find_files`、`search_text`、`read_document` 改为调同一组操作，权限、排除规则和返回内容不变。
- **写**：MCP 新增 `file_write`（新建或整份覆盖）、`file_edit`（改几处）、`file_delete`（移到回收目录）、`file_restore`（撤回），要 `pm.write`，且至少一个项目打开了写入才列出。带版本核对、备份、审计、撤回和中断恢复。
- **开关**：`/workspace write 项目 off|confirm|direct`（管理员，默认 off；改绑到不同目录时自动重置为 off）；`/workspace changes 项目 [W编号]` 查看和撤回。
- **确认卡**：`confirm` 方式下改动带差异发给提出的人，由本人或同项目 PM/管理员点「同意写入」才写；差异按飞书单卡字节上限（约 27 KB）动态显示。AI 不能批准自己的改动。
- **权限**：MCP 面向 PM，管理员经 MCP 同样通过 `access.agent_identity` 按本人加入项目的 PM 身份取数（与飞书/网页对话一致）。
- `ops.call` 把 `WorkspaceError` 的原因代码和提示原样带出（原来一律变成 `invalid_argument`、丢掉提示）。卡片视图新增 `code` 块。
- 数据库：新表 `file_changes`，`project_workspaces` 加 `write_mode` 列，都由 `init_db` 补上，不需要迁移；旧版本忽略它们，可以直接换回旧镜像。
- 没有新增 Python 依赖。

**上线步骤**

1. 照常发布业务镜像（以不带迁移的 `releases/auth-simplify-7c18013/ship.py` 为模板，基线镜像改成线上的 `1.27.0-06696a6`）。这一步不改挂载，上线后 MCP 就能读，写入仍关闭。
2. 要开放写入的项目，在 `compose.yaml` 的 business `volumes` 加一行可写挂载，只挂这个项目的目录。以 719 为例（目录以 `/workspace status 719` 显示的为准）：
   ```yaml
   - /volume2/homes/duyingfang/work/719:/workspace-write/volume2/homes/duyingfang/work/719:rw
   ```
   原来的只读挂载不动。先备份 `compose.yaml`，再重建 business。以后发版的 `ship.py` 若逐条核对 volumes，要把这一行加进预期。
3. 管理员在飞书私聊发 `/workspace write 719 confirm`（2026-12-25 定：要审批，不用 `direct`）；回复里没有「现在还写不了」就是挂载正确。
4. 用一份测试文件走一遍：新建、修改、撤回、移到回收目录、恢复；在 File Station 里核对内容、所有者和权限。
5. claude.ai 等客户端重新打开对话，工具清单里才会出现新工具；授权要带 `pm.write`。

**回退**

- 只停写入：`/workspace write 719 off`，立即生效。彻底关掉就再从 `compose.yaml` 删掉可写挂载并重建 business。
- 退回上一版：`compose.yaml` 的镜像改回 `1.27.0-06696a6`、删掉可写挂载，重建 business。不用撤回数据库。已经写进 NAS 的文件不会跟着变回去，要先用 `/workspace changes` 逐条撤回。

## Hub 补丁 — 自助注册一次最多 20 个回调，Gemini 能接入

**上线记录（2026-12-22 21:14）**：提交 `fe85e72`，发布目录 `releases/gemini-dcr-fe85e72`（`hubfix.py`）。只换 Hub 的 `hub_oauth_clients.py` 并重启 Hub，业务（`1.27.0-06696a6`）、chatlog-mcp（`0996ed5`）和 `hub_config.json` 都没动，版本号不变。检查：Hub 129 项测试；Hub 库副本上按 Gemini 的注册请求原样注册成功、对两个 MCP 的授权都跳到飞书登录。上线后经网关：三个兄弟应用和 PM 网页的登录、claude.ai 预先登记的客户端对两个资源的授权、JWKS 和元数据都正常，21 个回调被拒并写明上限 20；公网 `/mcp`、`/chatlog/mcp` 401。备份 `backups/20261222T131418Z-pre-gemini-dcr-hub-*`，回退在发布目录执行 `python3 hubfix.py rollback`。

- 现象（2026-12-22 晚）：Gemini 连 PM 助理的 MCP 和 chatlog-mcp 都失败。Hub 日志里两次 `POST /hub/oauth/register` 都是 400，原因 `redirect_uris must list 1 to 5 URIs`：Gemini 自助注册时一次登记 6 个回调（`oauth-redirect`、`oauth-redirect-sandbox`、`oauth-redirect-test` 三个 googleusercontent.com 子域，各有 `/r/` 和 `/a/`），Hub 最多收 5 个。两个 MCP 共用 Hub 登录，所以一起失败；claude.ai 已有的连接不受影响。
- 改动：上限改为 20 个（只防滥用；每个地址照样逐个校验，授权时逐字核对）。`client_secret_post`、续期本来就支持。
- 测试：`tests/test_hub_oauth.py` 的 `test_gemini_registration` 按 Gemini 的注册请求原样（6 个回调、`client_secret_post`、不带 scope）走完注册、飞书登录、同意、换令牌、续期，并确认登记过的其他回调可用、没登记的不行；改动前这条测试以同样的 400 失败。
- 仍未验证：Gemini 授权时带不带 `resource`。Hub 配了两个资源，不带会显示「resource is required」错误页；上线后看 Hub 日志。

## v1.27.0 — 飞书群归入项目、claude.ai 能用修改类工具、Hub 回调不再按主机白名单

**上线记录（2026-12-22）**：镜像 `pm-assist:1.27.0-06696a6`，发布目录 `releases/chat-projects-06696a6`，上一版 `1.26.0-7c18013`。发布目录的 `chain.sh` 在 NAS 上等三项检查通过后依次切换 Hub（12:53，换 3 个 `hub_oauth*.py`）、业务（12:56，执行迁移 `chatlog_links`）、chatlog-mcp（12:56，`chatlog-mcp:0996ed5`，compose 加 `CHATLOG_PROJECTS_URL`），三步都一次通过，没有回退。
- 检查：业务 946 项（Linux）、Hub 128 项、chatlog-mcp 138 项测试通过；chatlog-mcp 用真实归档建临时索引对账一致（34 个会话）。线上库副本上：迁移、表结构比对、后台和 PM 的查看范围、密钥核对、群同步全流程（服务密钥、上报、登记、项目开关、单独关闭、服务器上的本地关闭、关掉开关后的项目）、MCP 资源元数据声明 `pm.read`、`pm.write`；撤回迁移后旧镜像能启动、台账与演练前一致。Hub 在 Hub 镜像里用线上配置和库副本演练：两个旧白名单字段只提醒、claude.ai 预先登记的客户端照常跳飞书登录、自己注册的客户端可用任意 https 回调、未登记的回调只给错误页不跳转。
- 上线后：网关上 `/api/chatlog/sync` 无凭证和错误凭证都是 401，`/mcp` 401 带 resource_metadata，`/chatlog/mcp` 401；首次同步上报 34 个群，PM 助理登记 0 个、随项目开放 0 个，chatlog-mcp 本地开放的群前后都是 0 个；所有项目「对 AI 开放聊天记录」都是关。
- 回退：按倒序在发布目录执行 `python3 hubstep.py mcp-rollback`、`python3 ship.py rollback`（停业务、撤回迁移、换回旧镜像）、`python3 hubstep.py hub-rollback`。
- 待用户做：claude.ai 里删掉 PM 助理连接器再加一次（重新申请才会带上 pm.write）；在后台「项目」页把群登记到项目，再打开「对 AI 开放聊天记录」。

**飞书群归入项目**（`chatlog_links.py`，迁移 `chatlog_links`）
- chatlogger 归档的飞书群在后台「项目」页的「群聊（chatlogger）」一节登记到项目，一个群可以登记到几个项目。本项目的 PM 和管理员能登记、移出、单独关闭和恢复；PM 只能登记自己在 chatlogger 里配置过的群（管理员不限）。这四个操作（`chatlog.groups`、`chatlog.link`、`chatlog.unlink`、`chatlog.close`）`model=False`：不给模型用，MCP 不列出、不能调。`ops.Op` 新增 `model` 字段，以后绑定、开放范围这类操作照此登记。
- 新的项目级设置「对 AI 开放聊天记录」（`chatlog_ai_open`，「聊天记录」组，默认关）：打开后登记在本项目下的群随项目对 AI 客户端只读开放，单独关闭的群除外。开放只决定 AI 能不能查到，谁能查仍是在 chatlogger 里配置了这个群的人，不扩大可见范围。随项目开放的规则只在 `chatlog_links.open_by_project` 一处，同步应答和后台显示共用。
- chatlog-mcp 每分钟 `POST /api/chatlog/sync` 上报群目录（群名、状态、配置人的飞书 open_id、最后消息时间、条数、服务器上的本地开关，不含消息正文，一次最多 5000 个），PM 助理答登记到启用项目的群、各自的项目、是否随项目开放，以及数据有效期（`ttl` 600 秒）。服务凭 `KEY_CHECK_CLIENTS` 里的服务密钥认领，哪个服务能调哪个接口登记在 `key_check.ENDPOINTS`，服务认证只在 `key_check.require_service` 一处（`/api/keys/check` 也改走它）。不认识的渠道跳过，不让整批失败。
- chatlog-mcp（chatlogger 仓库 `0996ed5`）：开放 = 本地开 ∪（随项目开放 − 本地关）；同步失败超过 ttl 时随项目开放的群一律按关闭算，本地开的照旧；`list_chats`、`search_messages` 加 `project` 参数，只缩小范围，项目名写错和项目下没有你能读的群回答一样，提示里只列你能读的群所在的项目；带项目查出的翻页游标不能拿去不带项目翻页；调 PM 助理不跟随重定向（服务密钥不会被带到别处）。命令行 `expose list`、`stats` 先同步一次再显示，新命令 `projects`。
- 新表 `chatlog_groups`（上报的群目录和群级单独关闭 `ai_off`）、`chatlog_links`（群 ↔ 项目）。迁移可撤回：`python migrate.py down chatlog_links`（两张表删掉，登记要重做）。

**claude.ai 能用修改类工具**
- `/mcp` 的受保护资源元数据声明 `pm.read`、`pm.write` 两个 scope（原来只声明 `pm.read`，claude.ai 只申请读权限，修改类工具不出现）。`/mcp` 本身仍只要求 `pm.read`，写操作要不要 `pm.write` 照旧按操作判断。已经接上的 claude.ai 连接器要删掉重加，才会重新申请。

**Hub：回调地址不再按主机白名单限制**（`hub_oauth_clients.py`、`hub_oauth_settings.py`、`hub_oauth.py`）
- 自己注册的客户端（ChatGPT、Gemini 等）回调可以是任意 https 地址或本机地址，不用再在 Hub 配置里加域名；用描述链接接入的客户端，Hub 可以去任何公网 https 网站取描述。`oauth.redirect_hosts`、`oauth.trusted_client_hosts` 不再起作用，留着不报错，启动时各提醒一次。
- 同意页写明客户端来源（Hub 预先登记、自己注册、由某网站发布描述）、授权发到哪个域名和完整地址；不是 Hub 预先登记的客户端另有一段提醒：只有自己刚在某个应用里点了「连接」、发送地址就是那个应用的网站时才点「同意」。
- 保留的底线：回调只能是 https 或本机地址（不收明文 http 的公网地址和 `cursor://` 这类自定义协议）；登记后的回调逐字核对；取描述前先解析域名，解析出的每个地址都要是公网地址（不访问内网、本机、云元数据地址），解析失败按暂时不可用；每次授权都要本人在同一个浏览器里登录并点「同意」，自助注册有次数上限。
- 登录方式不变（2026-12-22 定）：连接 AI 客户端仍只认飞书，Hub 不接登录名口令；只有登录名口令的账号用个人密钥。

- 部署：业务执行一个迁移；chatlog-mcp 的 compose 加 `CHATLOG_PROJECTS_URL=http://business:8000/api/chatlog/sync`（服务密钥沿用 `key_check.env`）；Hub 换 `hub_oauth.py`、`hub_oauth_clients.py`、`hub_oauth_settings.py`，`hub_config.json` 不用改。上线后群仍然全部关闭：登记哪些群、哪个项目打开「对 AI 开放聊天记录」由 PM 在后台决定。

## v1.26.0 — 认证精简：飞书令牌只放 Hub、网页经 Hub 单点登录、个人密钥合成一种

**上线记录（2026-12-22）**：与 1.25.0 一起上线，镜像 `pm-assist:1.26.0-7c18013`，发布目录 `releases/auth-simplify-7c18013`（`ship.py` 管业务，`hubstep.py` 管 Hub、chatlogger、chatlog-mcp，每步自带备份和失败回退），上一版 `1.24.0-f51a939`。说明见 `HUB_API.md`、`docs/架构/个人密钥.md`。

- 发布检查：业务 925 项测试在 Linux 通过；Hub 124 项测试在 Hub 镜像里通过；chatlog-mcp 109 项通过，真实归档建临时索引对账 34 个会话无不符。线上库副本上演练了经 Hub 登录及回落、会话顺延、PM 范围、密钥核对（造一把、核对、错服务密钥 401、越权用途 403、吊销后拒绝）、各项目洗盘输入，旧镜像在同一副本上照常启动（可回退）；Hub 令牌库副本上演练了迁移（1 人，chatlogger 和 wikilogger 两个应用）。第一次检查被一条按日期失效的测试拦下（`test_bootstrap` 草稿过期，测试时钟固定在 12-09，库按真实时间写建议时间，12-19 起失败，1.24.0 的代码同样失败），修了测试（`6b68d79`）后通过。
- 切换顺序和备份（`backups/` 下）：08:01 Hub（app/ 里换 5 个 Hub 文件，`hub_config.json` 加 `pm-web`，`20261222T000149Z-pre-auth-hub-uc8tie_0`）→ 08:04 chatlogger（NAS 检出 040488c → dbeba0c 并重建，chatlogger 项改 `tokens: "hub"`，库里旧令牌列已清空，`20261222T000358Z-pre-auth-chatlogger-jquno_6t`，旧镜像标为 `chatlogger:pre-auth-040488c`）→ 08:08 业务（`.env` 加 `HUB_URL`、`HUB_CLIENT_SECRET`、`KEY_CHECK_CLIENTS`、`CHATLOG_MCP_URL`，删 `HUB_ADMIN_API_KEY`，`20261222T000818Z-pre-auth-business-wsneaiis`）→ 08:09 chatlog-mcp（镜像 `chatlog-mcp:dbeba0c`，服务密钥放 `key_check.env`（0600），`20261222T000938Z-pre-auth-chatlog-mcp-zyhgpt8x`）。四步都一次通过，没有回退。
- 上线后（公网经 Cloudflare）：`/app/login` 307 到 Hub（`client_id=pm-web`、`prompt=none`），Hub 不认得时回 `/app/hub-callback?error=login_required` 留在登录页，`/app/login?out=1` 200，`/admin/` 跳新登录页；`/api/ingest`、`/api/keys/check`、`/mcp`、`/chatlog/mcp`（带 resource_metadata）、`/feed/board` 无凭证 401，`/hub/api/user-token` 404；chatlogger 首页跳 Hub、伪造 state 的回调 400。四个容器切换后日志无异常。飞书里的人工验收待做：网页和 chatlogger 真实登录、30 天免登录、生成「聊天记录只读」密钥并在 Claude Code 或 Codex 里查聊天记录。

- **飞书令牌只放 Hub**：Hub 按人保管一份飞书授权（`feishu_grants`），应用登记在 `client_users`；`tokens: "hub"` 的应用（chatlogger）不再拿刷新令牌，用时调 `POST /hub/api/feishu-token` 现取访问令牌。Hub 每小时续一次最近 30 天用过、刷新令牌 48 小时内到期的授权（`feishu_keepalive`），不再 7 天不用就断；续期本身不算「用过」。旧表建库时幂等迁移，旧应用（wikilogger、minute-archivist，`tokens` 不写即 legacy）照旧。
- **网页经 Hub 单点登录**：Hub 下发 `hub_session`（30 天顺延，`sso.login_days`）；`/hub/authorize` 认得浏览器时直接带码回去（`tokens: "none"` 只要身份，或 `hub` 且飞书授权还能用），`prompt=none` 只试免登录，`prompt=login` 强制走飞书，`/hub/logout` 作废会话。PM 助理网页成为 Hub 的应用 `pm-web`：登录页先静默问 Hub，不认得就留在登录页（口令账号照样登）；`pm_session` 默认 30 天、在网页路径上顺延（新设置 `web_session_days`）；state 带随机数防登录伪造；删掉直连飞书的登录代码和 `ADMIN_REDIRECT_URI`，旧回调 `/admin/oauth/callback` 只跳登录页。
- **个人密钥合成一种**：新用途「聊天记录只读」（`chatlog.read`）；`POST /api/keys/check` 给别的服务核对密钥（服务凭 `KEY_CHECK_CLIENTS` 的服务密钥，能核对哪些用途登记在 `key_check.SERVICES`），返回飞书 open_id 和密钥前缀。chatlog-mcp 改认 `pk_`，取消自己的 `clg_` 令牌（线上一把没发过）。
- **删掉 Hub 管理员取令牌接口**：`POST /hub/api/user-token`、`/accounts`、`HUB_ADMIN_API_KEY` 和 `tools/` 里的两个取令牌脚本（自 2026-12-15 迁到 NAS 后没有调用；脚本是给阿里云旧服务器写的）。原来经它测的取令牌、续期、并发和旧客户端兼容改由应用取令牌接口测。
- 新配置：业务 `.env` 加 `HUB_URL`、`HUB_CLIENT_SECRET`（`HUB_PUBLIC_URL`、`HUB_CLIENT_ID` 有默认值）、`KEY_CHECK_CLIENTS`、`CHATLOG_MCP_URL`；`hub_config.json` 加 `pm-web`，chatlogger 项加 `"tokens": "hub"` 和 `logout_uri`。不需要业务库迁移；Hub 令牌库建表时自动迁移，旧表保留。

## v1.25.0 — 各入口统一去重，已有重复待办可合并

2026-12-22 08:08 随 1.26.0 一起上线（2026-12-18 合入 main）。说明见 `docs/项目自动化/洗盘.md` 第 7 节。

- **根因**：发现时线上的 v1.12.0 洗盘输入只有在用事项、不带待办，却要求模型建议新增待办；v1.13.0 起带了待办，但只带前 30 条（总数也按 30 条报给模型）、不带还在等审的建议和刚关闭的待办。各入口入队都只按标题完全相同去重，也没有待办合并。
- **统一对账**：`reconcile.py` 成为判断重复的唯一一处，比对在用条目、`reconcile_closed_days`（默认 14）天内关闭的条目、近 90 天提过的建议；提供 `check` / `run` / `screen` 三个入口。
- **各入口接上**：`candidates.queue` 和收集器入队前一律 `screen`（会议行动项、建档里程碑等）；洗盘、资料吸收、会议 AI 建议入队前 `run`（像的一次模型调用判断新增、并入还是重复）；对话工具当场退回重复的并指明是哪条；命令、后台和 MCP 直接新建时照建但提示像哪条。
- **洗盘输入**多三段参考：疑似重复的在用条目、还在等审的新增、近期关闭的待办；「共几条待办」按全部算。
- **合并**：新台账操作 `merge_todo`，和 `merge_fact` 共用一套实现，被合入的待办作废并注明去向，可撤回；洗盘和对话都能提合并建议，新操作 `todo.merge` / `fact.merge` 供人和外部 AI 直接合并（记审计）。
- **待审卡的「可能重复」提示**从标题完全相同改为相似度三档（同名、几乎一样、相近）。判断重复的阈值和口径集中到 `similarity.py`（设置键不变）。
- **会议行动项关联已有待办**：行动项是会议原话，待办是台账里那条。行动项和一条待办基本一样（在用或近期关闭）时不新建，自动关联过去（会议成了那条待办的出处，待办不改）；只是相近的提「关联到 #T…」的待审建议（新台账操作 `link_todo`，可撤回），被忽略后改提新增。对话里也可以用 `link_todo` 提关联。
- 新设置 `reconcile_closed_days`；删掉不再使用的 `db.find_open_todo_by_title`、`db.find_active_fact_by_title`。不需要迁移。

## v1.24.0 — 用个人密钥调 MCP；日程订阅和只读看板

**上线记录（2026-12-18）**：1.12.1–1.24.0 一起上线，镜像 `pm-assist:1.24.0-f51a939`，发布目录 `releases/mcp-keys-f51a939`，上一版 `1.12.0-8465979`，切换前备份 `backups/20261218T020306Z-pre-mcp-keys-q2f_b12s`。
- 新依赖（mcp 2.3.0、python-multipart 0.0.34、PyJWT[crypto] 2.15.1 等 18 个 wheel）固定哈希离线安装；httpx2 要求 idna≥3.18，idna 由 3.16 升到 3.22，其余已装的包不变。
- 发布检查：845 项测试在 Linux 通过；线上库副本上 7 个迁移全部执行（636 条旧洗盘/早报报告移到 `project_reports`，3 个聊天归成已结束会话，雅迪 4 条项目预设并入「项目背景」，23 场会议回填投递方式），表结构无缺失，个人密钥、日程订阅、只读看板和 MCP（个人密钥只读）在副本上实际调通；回滚演练：`migrate.py down project_reports` 后旧镜像能在库上启动，台账、用户、对话与迁移前一致。
- 一并配置：`.env` 加 `MCP_PUBLIC_URL`、`MCP_JWKS_URL=http://hub:8002/hub/oauth/jwks`；`app/hub_config.json` 的 `oauth.resources` 加 `https://pm.tmhcorps.cn/mcp`（pm.read、pm.write）；网关 `nginx.conf` 给 `/feed/` 单独一节 `access_log off`（http 段原已全局关闭）。数据库在 NAS 本机 btrfs 卷上，每日备份和发布脚本都用 SQLite backup 接口。
- 第一次切换（09:57）因发布脚本按大小写取 `WWW-Authenticate` 头误判失败，自动撤回迁移并切回 1.12.0（约 4 分钟），修正后第二次切换（10:04）通过。
- 上线后：公网 `/mcp` 无令牌 401 并给出 resource_metadata，`/.well-known/oauth-protected-resource/mcp` 指向 Hub，`/feed/*` 无效密钥 401，`/app/login` 200，`/api/ingest` 401；业务访问日志里的密钥只留前缀。飞书里的人工验收（各版本「验证」一节）待做。

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-18 合入 main）。设计见《个人密钥》第 6、7 节。

**日程订阅和只读看板**（`feeds.py`）
- **新用途** `calendar`（日程订阅）、`board`（只读看板），都可以把密钥放进链接；启用的账号都能开。生成密钥时直接返回带密钥的链接（`links`，只显示一次），网页端和后台都显示。
- **`/feed/calendar.ics`**：iCalendar 全天事件，本人项目的里程碑，PM 另有待办截止日。**`/feed/board`**：每个项目的逾期和快到期待办、近期里程碑、高优先级风险、最近两周的决策；成员只看里程碑。
- **操作** `feed.calendar` / `feed.board`（入口 `via=link`），内部调 `todo.query`、`fact.query`，权限与其他入口一致；只查本人负责或加入的项目。
- 链接响应不缓存、不带 Referer、不收录；看板禁止脚本和外链。仓库里的 nginx 配置给 `/feed/` 关掉了访问日志。

**用个人密钥调 MCP**

- **新用途** `mcp.read`（MCP 只读）、`mcp.write`（MCP 读写），登记在 `mcp_server.py`；启用的账号都能开，服务没配 `MCP_PUBLIC_URL` 时不显示。给只能填固定请求头、走不了 OAuth 的客户端用。
- **`/mcp` 认个人密钥**：`Authorization: Bearer pk_…` 交给 `user_keys.authenticate`，用途换成 `pm.read` / `pm.write`，之后的工具清单、权限、项目范围和审计与 OAuth 一样。Hub 令牌照旧。
- **使用记录**带来源地址：MCP 应用外层加了中间件记请求来源。
- `user_keys.authenticate` 可接受几个用途（开通其中任一即可），返回实际通过的用途。
- 不需要迁移。

## v1.23.0 — 个人密钥

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-18 合入 main）。设计见《个人密钥》（`docs/架构/个人密钥.md`）。

- **个人密钥**（`user_keys.py`）：一人可有多把，每把按用途授权，库里只存 SHA-256 哈希和前缀，明文只在生成时显示一次。用途由使用它的模块登记（`user_keys.scope`），现在只有 `ingest`（会议投递）。
- **自助管理**：网页端右上角「个人密钥」生成、重新生成（旧的默认再用 24 小时）、吊销，看最后使用时间、来源和次数；飞书私聊 `/key` 查看、`/key revoke` 吊销。
- **管理员**：后台新增「密钥」页，看所有人的密钥、替人生成、吊销，对方收到通知。
- **操作** `key.list` / `key.create` / `key.rotate` / `key.revoke`，写 `op_log`（不含明文）。生成和重新生成只在已登录的网页端；MCP 只开放 `key_list`。
- **会议投递**改用个人密钥认证（`intake.authenticate` 调 `user_keys.authenticate`），回执、渠道、错误码不变；密钥放进 URL 返回 400。记录来源 IP。
- **INGEST_KEYS 兼容**：启动时导入库里（来源 `config`），库里吊销的不再生效，从 `.env` 删掉的下次启动自动吊销。不用改配置。
- **日志脱敏**：uvicorn 日志里的 `key=pk_…` 只留前缀。
- **设置**（「系统」组）：`user_key_max_per_user`（10）、`user_key_rotate_grace_hours`（24）、`user_key_expire_days`（0 = 不过期）。
- **迁移** `user_keys`（可回滚，回滚后网页生成的密钥丢失，`.env` 里的照旧能用）。

## v1.22.0 — 会议投递改进；对话串话、多余追问和卡片超时

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。会议投递按《会议投递现状与改进》落地；对话和卡片的六项按《根因分析》落地。

**会议投递**
- **统一投递入口** `intake.submit`：API、飞书私聊、MCP、网页投递走同一套；`transport` 记入口，`channel` 取资料头。跨渠道去重。
- **回执走发件箱**：发送和原地更新都经 `notify`，失败重试；重启后补发分拣通知（新发一条，不改旧回执）。
- **改到其他项目**：回执卡片按钮、`/meeting move` 和 `meeting.move` 共用 `meetings.move`。
- **字段检查**按产物类型；`role` 改为可选，从人员库、干系人表按姓名回填（只在紧凑卡片显示），不让 AI 猜。
- **会议 AI 建议**（`meeting_suggest`，按项目）：会议也生成决议、风险等待审建议，复用资料吸收的当日额度；只有转写稿或个人会议不生成；不重复生成行动项待办。
- **操作** `meeting.submit` / `meeting.status` / `meeting.move`（`ops_meetings.py`）。
- **迁移** `meeting_intake`（可回滚）：`meeting_sources.transport`，`meetings.sorting_notified_at` / `suggested_at`。

**对话串话**
- **服务端标记统一登记**：新模块 `marks.py`（来源页脚、修改预览、个人记忆、检索范围、系统附注、发送时间等），答复出口、历史回放和摘要输入都用 `marks.strip` 剥离。
- **回放历史**时助手消息只留模型原话，最近 5 轮的工具记录和页脚放进系统提示「最近几轮的工具记录」，模型看得到但不会抄进答复。模型照抄服务端标记时记入 `agent_trace` 的 `leaked_marks`。
- 会议来源、个人记忆页脚加了标题；旧历史里没标题的行也能剥掉。不需要迁移数据。

**记一条和查一下、追问和称呼**
- 工具加 `cost`、`avoid`：全文检索、查人员、委派、后台任务标为耗时，系统提示单列「不该用时」。
- 用户明确要记一条时按原话提建议，负责人默认本人，不先去核实人名和文件；只在用户说了角色时才关联人员。
- 检索没扫完（工具返回 `complete=false`）时，答复末尾加「检索范围：」说明，不再说「没找到」当结论。
- 答复最多一个问题，放在最后；不知道性别时不用他/她。`agent.reply_style` 计数，评测题集新增对应检查和两道记待办题。
- **按项目设置对话里直接入库**（`candidate_chat_direct`，默认关）：PM 在私聊里亲口要加的新待办直接写入，卡片上可「撤回」。

**卡片响应**
- **按钮统一登记**（`actions.register`，最长前缀优先）：业务模块、`account_cards.py`（账号和项目审批）、`ledger_cards.py`（详情、已失效按钮）、澄清选项。`main.py` 里的审批、详情处理和权限判断搬出去。
- **时限从收到回调算起**：事件去重、认人、读写库都在专用线程池里，全部算在 2.5 秒里（原来去重和认人不计时）。
- **同样的点击只处理一次**：同一卡片上同一按钮（参数和表单相同）处理中或 15 秒内再来，直接回上次的结果或「上一次点击还在处理」（新表 `card_clicks`，只增不改）。
- **超时的结果经发件箱改卡片**：`notify.replace`（发件箱类别 `card_update`，不进通知列表和未读数），失败按退避重试；只有提示没有卡片的结果另发一条消息。`slow=True` 的动作马上换成去掉按钮的「正在处理」卡片。
- `feishu.update_message_card` 看飞书返回的 `code`，HTTP 200 但业务出错、网络错误都算失败。
- **数据库开 WAL**：读写互不阻塞，写锁等待从 5 秒改为 10 秒（在线程里等）。`DB_JOURNAL_MODE=delete` 可改回。
- 角色中文名统一到 `access.ROLE_NAMES`。

- **行为变化**：会议投递回执和 AI 建议见上；卡片点击超时不再报错而是提示「正在处理」并随后更新；同一按钮连点只生效一次；对话答复里不再出现工具记录和服务端标记。
- **上线注意**：WAL 要求数据库在服务所在机器的本地磁盘上，不能放在网络共享上；WAL 下备份只能用 SQLite backup API（`main._do_db_backup` 已是），发布脚本若直接复制 `.db` 文件要改成 backup API 或先 checkpoint。迁移 `meeting_intake` 启动时自动执行；新表 `card_clicks` 由启动时建表，回滚旧版不受影响。
- **验证**：人工验收：飞书投递一份会议纪要，回执卡点「改到其他项目」；私聊说「帮我记一条：周五前确认样品」，答复里没有工具记录、只问一个问题；连点待审建议卡的「入库」，只入库一次。

## v1.21.0 — 网页端对话：和飞书同一套一轮对话

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 6 步（渠道解耦）的第四部分。

- **一轮对话抽出来**：新模块 `chat.py`。一句话 → Agent 循环 → 答复写进历史、待审建议进收件箱、追问记下、「继续查」存进度，返回答复和后续卡片（`chat.Turn`）。飞书（`main._agent_turn`）只管「思考中」卡片、进度刷新和把卡发出去；网页端直接拿结果。原来散在 `main.py` 里的追问/建议块解析、「已记录」措辞提示、说话人描述都搬到这里。
- **追问卡和「继续查」卡改成视图**（`chat.clarify_view`、`chat.continuation_view`），飞书里看到的一样；原 `feishu.build_clarify_card`、`build_continuation_card` 删除。
- **按钮分发表独立**：新模块 `actions.py`（原 `main._CARD_MODULES`），飞书回调和网页共用；`actions.VIEW_PREFIXES` 标出卡片已是视图、网页端能点的模块（待审建议、资料吸收）。
- **网页端**：`/app/` 改为对话页（`static/app.html`）：发消息、看答复和后续卡片并点按钮（入库/忽略、追问选项、继续查）、右侧通知列表（点开看卡片、标已读）、「新对话」。接口 `POST /app/api/chat`、`/app/api/action`、`/app/api/new`，`GET /app/api/notices`、`POST /app/api/notices/read`。网页端的对话和本人的飞书私聊是同一个会话（历史、会话存档共用）；没在飞书私聊过的人用 `web:账号编号`。
- **新操作** `conversation.end`（/clear 和网页「新对话」共用，只开放给命令和网页）；`/clear` 改调 `sessions.end`。
- **网页端暂不支持**：斜杠命令（提示到飞书里发）；打字「保存」「跳过」确认待审建议（网页上直接点按钮）；启动问题、接入、交接、信任等卡片的按钮（这些卡还是飞书 JSON，网页端只显示文字）。
- **行为变化**：飞书里无。网页端从只有账号信息变成能对话。
- **验证**：人工验收：用口令账号登录 `/app/` 问一个项目问题，看答复；让它建议加一条待办，在网页上点「入库」，飞书 /inbox 里这条已处理；用飞书私聊过的账号在网页上接着问，`/history` 里同一个会话。

## v1.20.0 — 视图模型：卡片内容和飞书画法分开

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 6 步（渠道解耦）的第三部分。

- **视图**：新模块 `views.py`。一张卡片是一个普通 dict：标题、色调、是否可转发，加一串块（文字、小标题、带行尾按钮的一行、分隔线、按钮行）。按钮的 value 就是点了以后交给业务模块的参数，和飞书卡片回调共用。`views.plain` 给通知摘要。
- **飞书画法**：`feishu.render(view)` 把视图画成 schema 2.0 卡片。飞书出口都直接认视图：发消息（`_message`）、原地更新卡片（`update_message_card`）、卡片回调的回包（`main._feishu_answer`），业务模块不用再管飞书 JSON。
- **已改成视图的卡片**：待审建议卡（`candidates.view`，原 `feishu.build_candidates_card`）、资料吸收确认卡（`absorb.card`，原 `feishu.build_absorb_card`）。画出来的飞书卡片和原来一样。其余卡片仍直接拼飞书 JSON，以后改到时再换。
- **用词集中**：新模块 `wording.py`，事项类型、优先级、字段名，以及待审建议每一行怎么写（原来在 `feishu.py` 里）；`adoption`、`trust`、`bootstrap_cards` 改从这里取。
- **发件箱存视图**：推送内容是视图时原样存（`{"view": …}`），网页通知列表（`notice.list`）多返回 `view`，网页端自己画、按钮也能点（下一版）。
- **行为变化**：无，飞书里看到的卡片不变。
- **验证**：人工验收：私聊发 /inbox，待审建议卡和原来一样，点「入库」「忽略」「下一批」都正常；/absorb run 项目 生成的确认卡点「今天不吸收」后变灰。

## v1.19.0 — 中性账号：飞书改为绑定，网页可用登录名和口令登录

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 6 步（渠道解耦）的第二部分。

- **账号和登录方式分开**：新模块 `accounts.py`，新表 `user_identities`（登录方式：飞书、登录名口令）和 `account_invites`（一次性设置口令链接），迁移 `user_identities`，可撤回。老账号不迁数据：编号仍是当初的飞书 open_id，没有绑定记录时就当作本人的飞书账号。新建的非飞书账号编号是 `u_` 加 16 位十六进制。
- **飞书进来先换编号**：飞书消息的发送人和 @ 到的人、卡片按钮的操作人、机器人菜单、Hub 令牌（MCP）、飞书网页登录，都先经 `accounts.from_feishu` 换成账号编号；发飞书私信（发件箱、资料回执）前经 `accounts.feishu_id` 换回。绑定了飞书的中性账号在飞书里的消息会认成同一个人。
- **管理员建账号**：后台「用户」页新增「新建账号（不用飞书）」（姓名、角色 member/pm、项目），建好后生成设置口令的一次性链接（72 小时，只能用一次，再生成会让旧链接作废），由管理员自己发给对方；每个启用的账号都有「口令链接」按钮，也用于重设口令。用户列表显示每人的登录方式。操作 `account.create`、`account.invite` 只限后台管理员本人，不开放给 MCP 和对话。
- **网页登录**：新模块 `web_auth.py`，后台和成员网页端共用一套会话。登录页 `/app/login` 有「用飞书登录」和登录名口令两种；口令用 scrypt 存，至少 10 位，同一登录名连续错 5 次锁 15 分钟。飞书授权回调仍是飞书后台登记的 `/admin/oauth/callback`，去哪里和是否绑定写在签名的 state 里。
- **成员网页端**：新模块 `web_app.py`，`/app/` 目前只有账号信息、绑定飞书和退出（对话和通知在后续版本）；`/app/api/me` 返回本人信息。中性账号登录后可以「绑定飞书」（经飞书授权证明是本人；这个飞书账号已经是系统里的人时拒绝，避免两份数据混在一起）。
- **通知渠道**：没绑定飞书的账号，发件箱记为 `channel=web`、直接算已送达，在网页端看；绑定后改走飞书。
- **行为变化**：`/admin/login` 现在跳到 `/app/login?next=/admin/`，多点一次「用飞书登录」，也可以用口令登录后台（须是 PM 或管理员）。没绑飞书的账号暂时用不了 MCP（Hub 只支持飞书登录）。
- **顺手修的**：`CLAUDE.md` 里「notify.py 已删除」的过时说明。
- **新依赖**：`python-multipart`（网页表单；`mcp` 已经带进来，这里写明）。
- **配置**：`.env` 可选 `WEB_PUBLIC_URL`（默认 `https://pm.tmhcorps.cn`），设置口令链接用。
- **验证**：`python migrate.py list` 能看到 `user_identities`；回退 `python migrate.py down user_identities`（新建的 `u_` 账号留在 users 表里，没有登录方式）。人工验收：后台新建一个账号并打开口令链接设置口令，用它登录 `/app/`；再点「绑定飞书」用另一个飞书号授权，之后用那个飞书号给机器人发 `/me`，应显示新账号的名字；`/admin/` 用飞书和口令各登录一次。

## v1.18.0 — 发件箱：主动推送先记录再发送，失败自动重试

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 6 步（渠道解耦）的第一部分。

- **发件箱**：新模块 `notify.py`，新表 `outbox`（迁移 `outbox`，可撤回）。审批结果、洗盘和状态汇报、早报、待审建议卡、资料吸收确认卡、分拣卡、项目启动和接入卡、定时任务提醒、服务上下线通知，全部先记一条（收件人、类别、项目、内容、纯文本摘要）再发飞书。
- **失败重试**：飞书发送失败（网络错误、HTTP 错误或飞书返回码不为 0）在 1、5、30 分钟后各补发一次，还不行记为 failed；超过 12 小时的旧提醒不再补发。原来失败只记日志，消息就丢了。每分钟一个定时任务 `outbox_retry` 补发；记录保留 30 天，每天备份时清理。
- **调用方简化**：各处不再自己捕获发送异常；待审建议卡和资料分拣卡「记进发件箱就算交付」，发送失败不会在下一轮推送时再发一张重复的。
- **网页通知**：新操作 `notice.list`（本人通知、未读数、翻页）和 `notice.read`（标已读），网页端和 MCP 直接用。只看得到、只标得了自己的。
- **飞书出口合一**：`feishu.py` 的发消息函数共用一个 `_post`；`send_reply_to_user` 现在会检查飞书返回码，失败时抛错（发件箱据此重试），`send_card_to_user` 改为它的别名；会话里的 `send_reply` 照旧只记日志。新函数 `feishu.card_text` 取卡片里的文字当摘要。
- **行为变化**：除上面的重试外，用户看到的消息不变。机器人菜单的即时回复仍直接发，不进发件箱。
- **验证**：`python migrate.py list` 能看到 `outbox`；回退 `python migrate.py down outbox`。人工验收：在后台批准一个申请，`outbox` 表多一条 `status=sent`；临时断网后发 `/review`，恢复后 1～5 分钟内补到洗盘报告。

## v1.17.0 — MCP：外部 AI 经操作层使用 PM 助理

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 5 步，说明见 `docs/架构/操作层.md` 第 8 节、`HUB_API.md`「受保护资源：PM 助理的 MCP」。

- **工具从操作登记表生成**：`mcp_server.py` 把每个操作变成一个 MCP 工具（`todo_query`、`fact_update`、`handover_plan`、`memory_remember`……共 20 个），参数就是操作的 JSON Schema，调用走 `ops.call`，权限、项目范围、参数转换和审计与命令、对话、Web 完全一样。以后加操作不用改 MCP。
- **鉴权用现有 Hub**：Hub 签发的访问令牌由新模块 `hub_resource.py` 用 Hub 公钥核对（签名、`typ`、`iss`、`aud`、`exp`），`sub`（飞书 open_id）对应已启用的账号。scope `pm.read` 只能查，加 `pm.write` 才列出、才能调写操作；删除类操作标 destructiveHint。
- **调用者按私聊算**：台账视角、当前项目与私聊一致（新函数 `access.private_project`，私聊和 MCP 共用）；会话存档用本人和机器人的私聊，没私聊过就不列。写操作记 `op_log`，`via=mcp`。
- **挂在业务进程上**：`/mcp` 和 `/.well-known/oauth-protected-resource/mcp` 两条路由，网关「其余转 business」已覆盖。`MCP_PUBLIC_URL` 不配置就不开放，现有行为不变。
- **顺手修的**：`stakeholders.py` 去掉一个没用的导入；私聊定当前项目的逻辑从 `main._resolve_project` 移到 `access.private_project`，MCP 共用。
- **操作多一个标记**：`@op(..., destructive=True)`，`fact.delete`、`conversation.delete`、`memory.forget` 已标。
- **新依赖**：`mcp>=2.3,<3`（与 chatlogger 的 chatlog-mcp 同一大版本），带进 httpx2、jsonschema、sse-starlette、opentelemetry-api 等；离线构建镜像要把这些 wheel 放进发布目录。
- **开放步骤**：`hub_config.json` 的 `oauth.resources` 加 `https://pm.tmhcorps.cn/mcp`（scope `pm.read`，要写就加 `pm.write`）；业务 `.env` 加 `MCP_PUBLIC_URL=https://pm.tmhcorps.cn/mcp`，建议 `MCP_JWKS_URL=http://hub:8002/hub/oauth/jwks`；重启 business。
- **验证**：`curl https://pm.tmhcorps.cn/.well-known/oauth-protected-resource/mcp` 返回 Hub 地址；在 claude.ai 加自定义连接器 `https://pm.tmhcorps.cn/mcp`，飞书登录后问「我的 719 有哪些未完成待办」；用成员账号登录，看不到风险和决策；改一条待办后 Web 后台能看到，`op_log` 里 `via=mcp`。

## v1.16.0 — 记忆分三层：对话存档、个人记忆、项目背景并入档案

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 4 步；设计见 `docs/项目自动化/记忆与会话存档.md`，实现与设计的出入在其第 12 节。

- **对话存档**：消息归入会话（新表 `chat_sessions`、`session_summaries`，`conversations.session_id`，迁移 `chat_sessions` 可撤回）。`/clear` 只结束当前会话，不再删除（2026-12-17 你定的）；真删除用 `/history delete S12`，或 `/history delete all 确认`。空闲超过 `session_idle_hours`（默认 12 小时）自动开新会话，带上上一会话的摘要。新命令 `/history`、`/history search|show|delete`；新工具 `search_conversations`、`read_conversation`，按当前权限过滤，成员也能用。每 30 分钟给结束的会话写摘要。
- **按项目回放**：当前会话里换了项目问，别的项目那几轮不再回放；窗口外的折叠摘要也按项目分开。修了「问 other 时带上刚才 719 的对话」这类串项目。
- **个人记忆**：新表 `memories`。对话里说「记住……」「忘掉……」，模型调 `remember`、`forget`（只在本人亲口说的这一轮主对话里有；定时任务、续跑、后台都没有），答复末尾写明记了什么。系统提示注入本人记忆，最多 20 条、2,000 字；群聊只带偏好和纠正；带项目的只在那个项目里。新命令 `/memory`、`/memory delete`、`/me`，Web 接口 `/api/me/profile`、`/api/me/memories`。
- **我的档案**：「当前对话用户」一行在私聊里附上组织结构里的别名、职务、部门、上级和项目角色；群聊只写本群项目。
- **项目背景并入项目档案**：项目范围的预设迁成档案新栏目「项目背景」（迁移 `project_background`，可撤回），原预设停用，不再单独注入。预设页和 `/admin assumption` 只管部门、全局、客户范围；PM 在项目页的档案里改项目背景。接入评估改读这一栏。
- **群换绑项目**：结束本群当前会话（原来是删掉群聊记录）。
- **顺手修的**：菜单里的「清空对话」原来会把 PM 所在群的记录也删掉，现在只清本人私聊；`project_profile.py` 去掉一个没用的导入；`agent_tools` 里三处构造调用方合成一个 `_principal`。
- **验证**：先 `python migrate.py list` 看迁移；回退用 `python migrate.py down project_background`（再往前是 `chat_sessions`）。人工验收：私聊说「记住周报先写风险」后 `/memory` 能看到；`/clear` 后 `/history` 能找到刚才的会话；在 719 和 other 之间来回问，答复不串项目；项目页档案里能看到「项目背景」。

## v1.15.0 — 冷启动合并：试用期并入渐进信任，交接改为操作

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 3 步的第二部分。

- **渐进信任一个模块**：`trial.py` 并入 `trust.py`，试用期是资料吸收这项能力的第一轮评估，之后的放手和收回接着用同一套样本、门槛和采纳率判断（`trust._verdict`）。设置项、标记、卡片按钮（`trial_*`、`trust_*`）都不变，已发出的卡照常能点。
- **交接是三个操作**：`handover.brief`、`handover.plan`、`handover.execute`（新的 `action` 模式：模块自己管事务，执行后同样记 `op_log`）。`/handover` 命令和确认卡都改调操作，以后 MCP、Web 直接用。回复文字不变；没有权限点「交接」时提示「只有原 PM 和管理员可以处理这次交接」（原来一样）。
- 接入评估（`adoption.py`、`adoption_cards.py`）这次没有并入启动流程：要省下评估文档估计的 400 多行，得去掉接入评估的 8 个后台设置项，这会改变管理员能调的东西，等你决定。

## v1.14.0 — 操作层：台账的命令、对话、Web、卡片共用一套操作

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 3 步的第一部分（台账），说明见 `docs/架构/操作层.md`。

- **操作层**：新增 `ops.py`（`@op` 声明名字、参数、读写、权限，`ops.call` 统一判权限、整理参数、写事务、审计）和 `ops_ledger.py`（`todo.*`、`fact.*` 共 9 个操作）。`/todo`、`/risk`、`/schedule`、`/admin fact`、菜单、Agent 的 `query_todos`/`query_facts`、Web 的 `/api/todos`/`/api/facts`、卡片详情按钮都改为调操作，删掉各自的查库和判权限代码。
- **查询范围说清楚**：对话查台账默认当前项目，结果里告诉模型还有哪些有权限的项目没查；新参数 `scope=all` 查全部有权限的项目。没绑定项目时报「先绑定」，不再静默查全部。
- **审计**：新表 `op_log`，每次经操作层的写入一行（谁、从哪个入口、哪个项目、哪条、参数摘要）。
- **行为变化**：旧写法 `/admin add` 写到管理员当前项目（原来写到已关闭的「默认」项目）并校验类型；`/admin list|update|disable|enable|delete` 改为 `/admin fact` 的别名，回复文字跟着变；Web 改待办或事项时不带任何字段返回 400，优先级和状态取值会校验；编号写成 `#T12`、`F3` 也认。
- 删除 `db` 里旧的 blocks、risks 兼容函数（只剩旧库迁移用的状态映射）。
- 没有改已有表结构，新表在 `init_db` 建，回退旧版本不受影响。

## v1.13.0 — 洗盘重做：报告进运行记录，改动进待审建议

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 2 步，说明见 `docs/项目自动化/洗盘.md`。

- **报告不再是台账事项**：洗盘和状态汇报记在新表 `project_reports`（运行记录：输入条数、是否截断、模式、触发人、用量、失败原因），保留 180 天（`report_keep_days`）。旧的 `facts.type=report/morning_status` 由迁移搬过去后删除，事项查询不用再排除这两类。
- **改动进待审建议**：洗盘提出的关闭、归档、补字段、合并、新增待办和风险，和对话建议、会议行动项一样进收件箱（origin `review`），统一审核卡逐条「入库」「忽略」，30 天有效，可撤回。直接清洗模式由系统以 `system:review` 自动入库，同样记在审核记录里、可在收件箱撤回。新增台账操作「合并事项」（`merge_fact`）。
- **输入有上限并带待办**：输入是项目档案 + 在用事项（F 编号）+ 进行中待办（T 编号），重要的在前，超出 `review_input_chars`（默认 3 万字）截断并在报告里注明只看了多少条。洗盘可以提「待办已完成」。每次最多 `review_max_changes`（默认 20）条改动。状态汇报读同一份输入。
- **审核卡一人一张**：待审建议推送和随报告立即发出时，负责多个项目的人收一张跨项目的合并卡（原来是每个项目一张）。没绑定项目的管理员不收洗盘改动的推送，在 `/inbox` 看（原来随早报收全部项目的洗盘建议卡）。
- **删掉旧流程**：洗盘建议卡、合并卡、清洗卡（卡片 2、3、5、6）和 `pending_notes` 里的四种旧待确认；已发出的旧卡按钮点了提示「去收件箱」。`pending_notes` 只留 AI 追问。
- **迁移框架**：`db.MIGRATIONS` + 表 `schema_migrations`，启动时执行未做过的迁移；`python migrate.py list | down <名字>` 查看和回退。
- 新增设置 `review_input_chars`、`review_max_changes`、`report_keep_days`。
- 顺带：台账编号 F/T 前缀严格区分；清理 `ai_client.py`、`main.py` 里 pyflakes 报的未用变量和导入。

回退：先在服务目录执行 `python migrate.py down project_reports`，再换回旧镜像。

## v1.12.1 — 止血：按编号改台账只在本项目内生效，群聊按群绑定和成员视角

2026-12-18 10:04 随 1.24.0 一起上线（2026-12-17 合入 main）。评估文档「建议顺序」第 1 步。

- **按编号改台账只在本项目内**：/todo done、cancel、show、update，新建待办时挂的 risk N、plan N，/risk show、close、reopen、owner，/schedule show，以及模型建议，按编号取条目时都核对项目（`access.in_project`、`ledger.scoped`），别的项目的编号按「找不到」处理。/risk close 等只认风险类条目。
- **洗盘**：合并和清洗建议只收本项目事项，合并须同一项目；不再给「完成待办」「取消待办」（洗盘输入不含待办）；直接清洗与卡片确认走同一条写入路径，点卡片时再核一次项目。报告六节和其余建议照旧。
- **群聊**：没绑定的群不拿提问人自己的项目回答，回复先绑定（PM 发言照旧自动绑定）；群里台账一律按成员视角（`access.ledger_viewer`），PM 和管理员也不给待办、风险、决策。
- **修复**：菜单「我的信息」自 v1.9.0 起因 `feishu.py` 未导入 `access` 报错无回复。
- 删除 23 个没有调用方的函数。没有改表结构，没有新设置项。

本地全量 652 项测试通过（新增 `tests/test_project_scope.py`）。没有验证的：在飞书里用成员账号在未绑定群提问、用 PM 账号在已绑定群问风险。

## v1.12.0 — 冷启动体验优化：先读后问、按阶段提问、查漏

2026-12-16 23:24 上线，镜像 `pm-assist:1.12.0-8465979`，上一版 `1.11.1-6801224`。从 PM 视角把新项目、没接资料的项目、台账过时的项目、台账多而新的项目各走一遍后改的，说明见 `docs/项目自动化/冷启动.md`「P5f 已完成的内容」。

- **先读后问**：有资料可读时只先问项目类型和当前阶段，资料里没有的必填项再列在草稿卡上一次填完。
- **按阶段提问**：新文件 `templates/phases.yaml` 定义每个阶段不问什么、换什么问法、挑资料先看什么；「收尾」的项目不再提问和提醒。
- **一次填完**：有文字题的问答卡改为表单，提交一次；写错的留在卡上说明原因，其余照记。
- **查漏**：新不代表全。台账多的项目（B、C 类）接入时列出「可能缺的」，默认读几份当前在用的资料，只补台账里没有的；已有的事有新进展时给那一条追加一句，清单卡上单列「已有条目的新进展」。后台「接入评估」同样显示（新模块 `coverage.py`）。
- **修复**：对账时并入已有条目的更新，在基线清单卡上只显示标题、看不到要写进去的内容（v1.11.0 起就有），现在写明追加什么或从什么改成什么。
- **照实说结果**：必填项没齐时结果卡不再写「建档完成」，写明还差什么、还有几份资料没读。
- **请管理员处理**：要管理员做的事（绑工作区等）点一下就转告，附上要发的命令；接好以后自动接着做。
- **台账体检可批量**：例外的单独选，其余一次选定。
- **少打扰**：提问和提醒只在工作日 9 点以后发，前面的没答完不往上加；停滞提醒最多两次，之后自动挂起 30 天。
- 新增设置 `onboarding_ask_hour`、`onboarding_auto_suspend_days`。没有改表结构。
- 冷启动回放加 `--fill`（查漏），台账里已有的又提一遍、或风险和待办召回低于 60% 就算没通过。真实模型第一轮两遍里有一遍把已有风险的后续答复提成了另一条风险，改提示后连跑 5 遍全过。

本地全量 641 项测试通过（3 项在 Windows 上跳过），发布检查 563 项在 Linux 通过。没有验证的：真实项目上的查漏、在飞书里点新的表单卡。

## v1.11.1 — 起草档案时重要资料优先

部署：2026-12-16 21:09 在 NAS 切换，镜像 `pm-assist:1.11.1-6801224`，发布目录 `releases/draft-merge-6801224`，上一版 `1.11.0-3292d95`，切换前备份 `backups/20261216T130933Z-pre-draft-merge-q81jfhz1`。发布检查 533 项测试在 Linux 通过，库副本上新的定时推送没有发出卡片；上线后 `live.py`、公网 `/api/ingest` 和未登录的后台接口（401）均通过。20:58 第一次切换（镜像 `1.11.1-437b388`）因打包漏了 `VERSION` 被版本检查拦下，自动退回 v1.11.0，没有改动数据；原因和防范见 CLAUDE.md「已知坑」。

v1.11.0 验收有一遍漏掉了「目标与验收标准」：几份资料合并时新的在前，会议和计划里的中间节点把任务书里的目标挤出了 5 条上限。

- 清单类栏目和干系人按资料的重要程度合并（挑资料时排好、PM 确认过的顺序），权威资料仍在最前；会随时间变的「当前阶段」「例会」照旧新的在前（`Field.latest`）。资料少、不用模型挑的时候，先立的在前。
- 「核心成员」只作兜底：任何一份资料写了更具体的角色就用具体的，出处也换成那一份。
- 一个栏目放不下的内容在草稿卡上写明还有几条，不再悄悄丢掉。
- 起草提示带上每个栏目要回答的问题（选了项目类型模板的用模板的问法），并说明中间节点不算目标。

611 项测试在 Windows 通过（跳过 3 项）。真实模型验收快节奏 3 遍、慢节奏 2 遍全部通过，档案召回和角色准确率都是 100%（v1.11.0 是 50%～83% 和 50%）。

## v1.11.0 — 冷启动：启动清单、起草建档、交接与已有项目接入

部署：2026-12-16 12:44 在 NAS 切换，镜像 `pm-assist:1.11.0-3292d95`，发布目录 `releases/coldstart-3292d95`，上一版 `1.10.1-ddf8c8e`，切换前备份 `backups/20261216T044345Z-pre-coldstart-hbe1u15z`。发布检查 527 项测试在 Linux 通过（不含 Hub OAuth 的测试）；库副本上新增的表和列无缺失，79 项设置无无效值，已有 3 个项目的冷启动开关全部关闭，新的定时推送连跑 3 天没有发出卡片、没有写任何数据；上线后 `live.py`、公网 `/api/ingest` 和未登录的后台接口（401）均通过。

真实模型验收（`python -m evals.coldstart`，合成项目，各一遍）：慢节奏通过（档案召回 83%、干系人准确率 100%、里程碑召回和准确率 100%）；快节奏未通过（档案召回 50%，缺「目标与验收标准」三条，要求 70%；其余达标）。已有项目分类（库副本）：雅迪 B 台账多但过时、719 C 台账多且较新、本田 A 台账少资料多。飞书里的卡片还没有现场点过。

把新项目和新 PM 的起步做成固定流程：助手列出缺什么、读几份资料起草、逐步等人确认。需求见 Claude 文档《pm-assist 冷启动改善方案》，落地说明见 `docs/项目自动化/冷启动.md`。已有项目的接入开关 `onboarding_existing_mode` 默认关闭，上线后不主动打扰任何人。

- 早报改为只发给负责该项目的人和 `NOTIFY_OPEN_IDS`，管理员不因为是管理员而收到（2026-12-15 定）。
- 项目的参与单位从关联的人推出来（`stakeholders.units`）：干系人和项目成员在组织结构里归属哪个单位、部门，项目就显示哪些参与单位；用在 `/profile`、对话提示、交接简报和后台「项目」页，不另外登记。
- 起草每天最多调用次数 `bootstrap_daily_calls` 默认 20（开发时为 12）。

### P5e：已有项目接入

落地说明见 `docs/项目自动化/冷启动.md`「P5e 已完成的内容」。

- 启动清单上线前就有的项目可以接入（`adoption.py`、`adoption_cards.py`）。项目级开关 `onboarding_existing_mode` 默认关闭；「只评估」只在后台显示分类，「接入」才随早报给 PM 发卡。改回关闭立刻停止发卡、提问和起草。
- 接入评估不调模型，按台账厚薄、资料多少、过时比例和活跃程度分五类，各有做法；后台「项目」页新增「接入评估」，管理员可以改类型。
- 接入卡：从现有台账、项目预设和近 4 周会议起草档案和干系人，PM 改好确认才写入；可以选「先不接入」。新命令 `/onboarding adopt 项目`。
- 台账体检卡：过时内容多的项目逐条处理超期、久未更新的待办和没写日期的里程碑。
- 待审建议可以撤回（`candidates.undo`，状态 `reverted`）；后台「接入和建档记录」按批次列出并逐条撤回，后来又改过的不能撤。
- 以前审过的资料吸收建议满 20 条的，试用期直接按历史采纳率给结论。
- 新增 8 项设置（「项目启动」组）。没有改表结构。
- 分类评估脚本 `python -m evals.adoption <备份库.db>`，没有用生产数据跑过。
- 新增测试 37 项；全量 523 项在本机 Windows 通过（跳过 2 项符号链接用例）。没有在真实飞书里点过卡片。

### P5d：新 PM、交接与试用期

落地说明见 `docs/项目自动化/冷启动.md`「P5d 已完成的内容」。

- 新命令 `/handover 项目 新PM [原PM]`（`handover.py`）：先出确认卡，点了才改成员、资料作者和定时任务，原 PM 的去留由发起人选。原 PM 只能交给已经在项目里的 PM，管理员可以替别人交接。
- 交接简报：新 PM 接手后收到，`/handover 项目` 随时可看；新激活的 PM 加入已有内容的项目时也发一份。新技能 `handover`，`project-kickoff` 增加章程、启动会议程、角色职责表的写法。
- 新项目资料吸收的试用期（`trial.py`）：审过 20 条且满 7 天才给结论，不够自动顺延，挂起和降级的时间不算；`/onboarding trial 项目` 看进展。启动阶段最后改为「已转正」。
- 信任建议卡（`trust.py`）：资料吸收、会议按参会人分拣两项，表现好建议放手一档，变差建议收回；只给建议，由人点。
- 修正：资料作者按份使用，项目换人后旧资料里的「我」仍是原作者；`/absorb owner` 改正作者时已登记的资料一起改。
- 修正：定时任务按任务自己的项目执行，原来用的是本人的当前项目。
- `user_chat_ids` 新增 `chat_type` 列；新增 7 项设置（「项目启动」组）。卡片按钮分发收成一张表。
- 新增测试 38 项；全量 486 项在本机 Windows 通过（跳过 2 项符号链接用例）。没有在真实飞书里点过卡片。

### P5c：起草档案与基线建档

落地说明见 `docs/项目自动化/冷启动.md`「P5c 已完成的内容」。

- 新项目接好工作区后，助手先挑几份资料请 PM 确认，再起草项目档案和干系人，PM 在一张卡上改好确认后，再列出待办、风险、里程碑的基线清单，一张卡确认入库（`bootstrap.py`、`bootstrap_draft.py`、`bootstrap_cards.py`，新表 `bootstrap_runs`）。草稿放太久才确认时，会先问要不要补读新资料。`/onboarding draft 项目` 可以手动发起。
- 项目类型模板三份（`templates/projects/`）：客户量产交付、研发平台、通用，给出问法、资料线索、典型例会、里程碑骨架、必须登记的角色和提取范围；也可以照自己负责的已有项目来。
- 新项目在档案和基线做完之前不自动吸收资料（项目级设置 `absorb_requires_profile`，已有项目默认关闭）；停滞时可以点「先开始吸收资料」，只提重要的，档案补齐后自动恢复。
- 资料吸收的提示带上项目档案；提取范围可按项目设置；新增重要性下限（默认不启用）。
- 新增送审门槛（`gates.py`）、对账（`reconcile.py`、`similarity.py`），目前基线建档使用。
- 登记过的干系人计入参会人分拣的打分；模型分拣时项目说明带上档案的一句话定位。
- 修正：给模型看的待审建议里，档案和干系人两类原来显示为空内容。
- 冷启动回放 `python -m evals.coldstart`（正常节奏和 `--slow`），没有用真实模型跑过。
- 新增测试 54 项；全量 448 项在本机 Windows 通过（跳过 2 项符号链接用例）。

### P5b：启动清单与问答建档

落地说明见 `docs/项目自动化/冷启动.md`「P5b 已完成的内容」。

- 新建的项目自动进入启动流程（`onboarding.py`、`onboarding_steps.py`，新表 `onboarding_marks`、`assistant_questions`）：启动卡、首张问答卡、每天最多 3 题、停滞提醒、挂起与恢复；就绪度达到 80% 后只问档案复核题。已有项目默认不走启动流程，行为不变，可在后台「项目」页按项目打开。
- 回答问题：卡片按钮，或私聊里直接说（新工具 `answer_question`）。档案栏目、已有人员的干系人登记、本人别名直接写入，可撤销；关键日期、不认识的人、单位和部门进待审建议。
- 新用户激活后收到欢迎卡、关于本人的问题、首次使用提示和前几周的小结；还没有可用工作区的新 PM，另给管理员发配置提醒。
- 新命令 `/onboarding`（私聊）；早报加一行启动进度；系统提示在私聊里加「启动清单」一节；新技能 `project-kickoff`。
- 后台「项目」页新增启动清单和待答问题，管理员另有「启动中的项目」表；刷新页面保留当前选中的项目。「项目启动」组新增 9 项设置，其中 4 项可按项目设置。
- 早报只发给负责该项目的人（项目的 PM 和自己加入了该项目的管理员）及 `NOTIFY_OPEN_IDS`，不再发给所有管理员；手动 `/review run`、`/status run` 的收件人不变。
- 新增 `tests/test_onboarding.py` 52 项；全量 379 项在本机 Windows 通过（跳过 2 项符号链接用例）。没有用真实模型回放。

### P5a：项目档案、干系人、项目级设置

方案见 Claude 文档《pm-assist 冷启动改善方案》，落地说明见 `docs/项目自动化/冷启动.md`。

- 项目级设置：`settings.define(..., per_project=True)` 的项可以按项目覆盖（新表 `project_settings`，`setting_changes` 加 `project` 列），读取顺序是项目值、全局值、默认值。`absorb_mode` 和新的 `profile_inject` 可按项目设置。
- 项目档案（`project_profile.py`，新表 `project_profiles`、`project_profile_changes`）：12 个栏目用 `project_profile.define` 声明（定位、客户、阶段、目标为必填），按栏目存、带修改记录；`/profile` 查看和填写；对话系统提示在项目背景后加「项目档案」一节，按查看人过滤（成员和群聊看不到 PM 专用栏目和影响力），总长受 `profile_prompt_chars` 限制。档案和干系人都为空的项目不加这一节，现有项目行为不变。
- 项目干系人（`stakeholders.py`，新表 `project_people`）：人员树里的人在项目里的角色、所属方、职责和影响力；角色清单是设置项 `project_person_roles`。`query_people` 的人员带 P 编号和项目角色。
- 待审建议新增 `update_profile`、`link_person` 两类（卡片分组「🗂 项目档案与干系人」）；带新人员的干系人建议只给管理员审。
- 新建项目的四个入口（`/admin project add`、管理员 `/join`、创建项目审批卡、后台新建）统一走 `projects.create`，提交后调用 `projects.on_created` 钩子。
- 后台新增「项目」页：档案表单（从栏目声明生成）、干系人登记、本项目设置；PM 只能管自己负责的项目。「配置」页标出可按项目设置的项和各项目的覆盖值。
- 回放题集新增 `coldstart-p5a` 3 题（`needs: profile` 只为这几题种入档案；`"as": "member"` 以成员身份提问），未用真实模型跑。
- 新增 `tests/test_coldstart_base.py` 23 项，`test_evals` 1 项；修复 `_handle_join` 里局部变量遮住 `projects` 模块的问题。
## v1.10.1 — 洗盘建议卡片按本人项目发送并区分项目

部署：2026-12-16 10:15 在 NAS 切换，镜像 `pm-assist:1.10.1-ddf8c8e`，发布目录 `releases/suggestion-scope-ddf8c8e`，上一版 `1.10.0-9a1c009`，切换前备份 `backups/20261216T021431Z-pre-suggestion-scope-t9ye2qsd`。发布检查 319 项测试在 Linux 通过；库副本两遍 `init_db` 后表结构无缺失（3 处已知差异、2 张旧表），43 项设置无无效值，21 场会议只记录模式重跑分拣正常。上线检查确认 VERSION 1.10.1、管理员可审项目为 719 和本田、混排建议卡每条标注项目、后台 PM 权限和根目录可读正常，公网 `/api/ingest` 返回 401，切换日志无报错。

起因：2026-12-16 早报后管理员的洗盘建议卡片混入了雅迪（PM 佟海鹏）的新增待办，卡片又没有标注项目。原因是早报和 `/review run` 的管理员建议卡片取了全部活跃项目的建议，与待审建议、收件箱按 `access.review_projects` 只发本人项目的规则不一致。

- 洗盘建议卡片统一按 `access.review_projects` 发送：PM 只收自己当前和另外加入的项目，管理员只收自己加入的项目（未绑定项目的管理员仍收全部）；一人一张，多个项目的建议合并在一张卡里。
- 每条洗盘建议都带上项目；卡片混排多个项目时每行标注「项目：…」，只有一个项目时标题带项目名（如「洗盘建议 · 719」）。合并建议也带项目，保存时按项目写入。
- 早报、`/review run` 和管理员的全项目洗盘共用这套发送逻辑；早报报告卡片本身的收件人不变。
- 新增测试：`tests/test_multi_project.py` 3 项（按项目限定收件人、绑定管理员不收未加入项目、混排卡片标注项目）。

## Hub OAuth 登录 — MCP 客户端用飞书账号登录（2026-12-15）

部署：2026-12-15 17:56 在 NAS 切换，只重启 Hub 和重载网关，business 未动，版本号不变。Hub 镜像 `pm-assist:hub-d354eea`，发布目录 `releases/hub-oauth-d354eea`，切换前备份 `backups/20261215T095538Z-pre-hub-oauth-u34n32qt`。发布检查 95 项 Hub 测试在 Linux 通过；上线后三个接入应用的登录跳转、OAuth 元数据、公钥、chatlog MCP 的 401 指引均从公网核对。真实飞书登录和 claude.ai 接入待用户验证。

- Hub 兼做 OAuth 2.1 授权服务器，claude.ai、Claude Code 等用飞书账号登录，拿一小时有效的令牌访问 `https://pm.tmhcorps.cn/chatlog/mcp`。说明见 `HUB_API.md`「OAuth 2.1 授权服务器」。
- 第一次切换（17:50）自动回退：claude.ai 对 NAS 返回「本地区不可用」，Hub 取不到 Claude 的客户端元数据文档。改为在配置里预先登记 Claude 的两个客户端，并把这项检查提前到切换之前。

## v1.10.0 — 按参会人分拣：项目人员画像，默认只记录

部署：2026-12-15 12:32 在 NAS 切换，镜像 `pm-assist:1.10.0-9a1c009`，发布目录 `releases/people-routing-9a1c009`，上一版 `1.9.8-93ed8ce`，一并带上表结构比对补丁（`909e691`）。发布检查 317 项测试在 Linux 通过；线上库副本迁移后表结构无缺失，43 项设置无无效值，21 场会议按只记录模式重新分拣（20 场有参会人打分，没有一场按参会人归入，最慢 22 毫秒）。上线后 `live.py`（含线上库表结构比对和一次不登记的分拣试运行）、公网 `/api/ingest` 和未登录的后台接口（401）均通过，切换前备份 `backups/20261215T043051Z-pre-people-routing-zuemwyje`。飞书现场效果待验证。

起因：标题里没有项目名的会议几乎全靠模型，模型只拿到标题、摘要片段和参与方单位，把握不高就转人工；会议里的参会人姓名完全没用上。2026-12-14 备份库基线：18 场会议中人工分拣 16 场，参会人条目全部带姓名，但只有约四分之一能对上人员库，每个项目的成员只有 PM 本人。

- 姓名索引（`people.normalize_name`、`people.NameIndex`）：全角半角、空格和 `·`、结尾括号里的限定语、英文大小写和词序统一；姓名和别名解析成同一身份，同名为 ambiguous，「吕总」这类称谓为 title，没登记的为 unknown，`S1`、`说话人1` 不算人。检索的 `names_for` 和负责人别名改用索引。称谓清单进后台（「资料与收件」组「称谓」）。
- 资料提到的人（`people.PersonMention`、`RoutingInput.people`）：会议取参会人、具名逐字稿说话人和行动项负责人，解析原件和读卡片两条路径一致；卡片新增 `speakers`、`people`。
- 项目人员画像（新模块 `roster.py`）：项目成员、台账负责人、近 180 天该项目会议里出现过的人三类信号，按区分度、角色和解析把握打分；上传人本人不计，模型或参会人规则归入的历史只按一半计。不认识资料类型，历史资料由各类型 `roster.register_source` 登记。
- 分拣：名称规则之后、模型之前新增参会人匹配（`participants`）。后台「资料与收件」组新增 5 项：模式（关闭 / 只记录 / 只给模型线索 / 可直接归入，默认只记录）、最低得分 1.5、领先倍数 2、专属人数 2、历史回看 180 天。只记录模式下打分写进分拣历史的 `detail.people`，归属不变。名称唯一命中仍按名称，参会人更像别的项目时只告警；名称命中多个项目时只在这些项目里比。
- 模型线索：「只给模型线索」「可直接归入」模式下，模型另拿到参会人（最多 20 人，姓名截到 32 字，不含 open_id、职务）和前 3 个项目的线索，系统提示加一句线索可能不完整、姓名同样不可信；其余模式下模型输入和提示不变。
- 回执和待分拣卡：按参会人归入的会议，首张回执写明依据并附 `/meeting move` 改正命令（`routing.CORRECTABLE`）；待分拣卡列出参会人（未登记的注明），开启线索时另列「参会人线索」，参与方单位只在有值时显示。
- 分拣回放 `python -m evals.routing <备份库>`：在拷贝上按会议顺序、只用当天之前的历史重算，给出覆盖率、准确率、错归清单、阈值对照和未登记叫法统计；`--model` 对规则定不下来的会议各跑一次带线索、不带线索的真实模型。2026-12-15 备份库：21 场会议中可作标准答案的 4 场，规则在所有候选阈值下都定不下来，也没有项目得分（成员只有 PM 本人、历史太少），阈值先用默认值，跑一周只记录后再定。
- 500 场历史时分拣一场约 50 毫秒，查询数不随历史增加（姓名规范化加缓存）。
- 新增测试：`tests/test_routing_people.py` 23 项（含分拣回放 2 项），`tests/test_people.py` 4 项。

## v1.9.8 补丁 — 发布检查比对表结构，补列不再吞错

部署：未单独切换，2026-12-15 随 v1.10.0 上线（改动在 main 的 `909e691`）。2026-12-15 发布目录 `releases/schema-check-65ec44c` 通过 `ship.py check`：镜像 `pm-assist:1.9.8-65ec44c` 是线上 `1.9.8-93ed8ce` 只换 `db.py`（提交 `65ec44c` 在本地分支 `release/1.9.8-schema-check`，不含 main 上未发布的分拣改动）；290 项测试在 Linux 通过（本机 315 项通过）；线上库副本迁移后与新建表结构比对，没有缺表、缺列、缺索引，只有 3 处已知差异和 `knowledge_blocks`、`risks` 两张旧表。

起因：2026-12-02 发现线上 `projects` 表一直缺 `updated_at`：补列语句带表达式默认值，SQLite 拒绝，错误被 `try/except` 吞掉，`/admin project close|open|alias` 因此报错，测试用的新建库却有这一列。`1.8.2-b0079e4` 已补上这一列，本补丁补上防线。

- `db.check_schema(conn)`：在内存里新建一份表结构，与迁移后的库逐列（类型、非空、默认值、主键）、逐索引（含唯一约束）比较。缺表、缺列、缺索引，或列定义不同且不在 `db.KNOWN_SCHEMA_DRIFT` 里的报为问题；旧表、多余列和已知差异只列出。
- 已知差异 3 处，都不影响读写：`conversations.created_at` 允许为空（写入都带时间）；`processed_events.created_at` 允许为空且按 UTC（只用来去重）；`projects.updated_at` 默认值为 `''`（新建项目都显式写时间，种子项目线上早已存在）。
- `init_db(conn=None)` 可在给定连接上建表；`facts.dimension` 补列改为先查列，补列失败时启动直接报错，发布切换会自动回退。
- 发布检查：`ship.py` 的迁移演练在两遍 `init_db` 后跑 `check_schema`，有问题就停止发布（`SCHEMA_OK`）；`live.py` 切换后对线上库再比一次。
- 新增测试 `tests/test_schema.py` 4 项：新建库无差异；删掉 16 个靠迁移补的列再跑 `init_db` 能补回且定义一致（把旧的 `try/except` 写法放回去时报「缺列 projects.updated_at」）；12-02 线上形状的旧表升级后只剩已知差异；缺列、缺索引和未登记的定义差异都能报出。

## v1.9.8 — 后台按项目收权限：PM 只看、只改自己负责的项目

部署：2026-12-10 12:05 切换到 `pm-assist:1.9.8-93ed8ce`（发布目录 `releases/admin-scope-93ed8ce`，上一版 `1.9.7-2509383`，切换前备份 `backups/20261210T040528Z-pre-admin-scope-e1xgvtk2`）。发布检查 286 项测试在 Linux 通过（本机 Windows 286 项通过，跳过 2 项符号链接用例）；在线上库副本上跑了两遍 `init_db`，再在进程内调后台接口：管理员看到全部（事项 30、待办 60、用户 2、预设 19），佟海鹏只看到雅迪（待办 51/60、用户 1/2），日志、配置、组织返回 403。上线检查确认 VERSION 1.9.8、管理员和每个 PM 看到的范围、PM 访问日志/配置/组织返回 403、页面带新的权限判断、注册表 37 项、19 个命令、组织结构和 work 根目录可读；公网 `/api/ingest`、未登录的 `/admin/api/facts` 和 `/admin/api/me` 均返回 401，切换后日志无报错。

第一次切换（09:52）没成功：新容器 55 秒内没就绪，自动回到 1.9.7，回退的容器也用了约 1 分 50 秒才起来，09:52–09:57 飞书 Bot 和后台中断约 5 分钟。原因是 NAS 磁盘慢（冷启动 `import main` 约 33 秒），与本版代码无关。`ship.py` 就绪等待放宽到 240 秒后第二次切换（12:05）成功，新容器 32 秒就绪。

起因：后台的知识库、待办、预设、用户、概览以前不分项目，PM 登录后台能看也能改所有项目的条目，还能看全部用户和应用日志（含所有项目的消息摘要）；会话里的角色是登录那一刻的，停用或降级后 8 小时内仍有效。

- 后台数据接口每次按库里的账号判断（`web_admin.staff_user` / `active_admin`），会话只证明登录过；停用或降为成员后下一次请求就是 403。
- PM 的列表只含自己负责的项目（`access.projects_of`：当前项目和另外加入的项目）；点名别的项目、改或归档别的项目的条目返回 403。新建事项和待办时项目必填并检查（不再默认写进已关闭的「默认」），条目所属的项目不能在后台改，类型和标题也做检查。
- 预设：部门、全局、客户范围的 PM 只读，项目范围的只给负责该项目的人；PM 新增预设只能选自己的项目。
- 概览按 PM 的项目统计（`db.get_system_stats(projects)`），不给全局会话数；用户页列出自己项目里的人，每人显示全部项目。
- 应用日志、改用户、新建项目只给管理员；改用户时检查角色、状态和项目，不能在后台改自己的角色或状态。
- 页面：PM 隐藏组织、配置、日志页，头部显示负责的项目，编辑时项目下拉锁定，共用预设显示「只读」。
- 新增 `tests/test_admin_scope.py` 7 项。

## v1.9.7 — 资料吸收只提台账该有的（范围可在后台改），待审建议卡批量提示说清楚

部署：2026-12-10 09:43 切换到 `pm-assist:1.9.7-2509383`（发布目录 `releases/extract-scope-2509383`，上一版 `1.9.6-2534009`，切换前备份 `backups/20261210T014315Z-pre-extract-scope-tkc6r2uq`）。发布检查 279 项测试在 Linux 通过（本机 Windows 只有 `test_cli_check_runs_without_service_environment` 一项失败，main 上同样失败，与本版无关）；在线上库副本上跑了两遍 `init_db`，注册表读出 37 项设置、无无效值，按设置拼出提取提示，改「不该提的」后提示随之变化、恢复默认后复原，并对本田一页 10 条真实待审建议批量忽略两次：第一次「已忽略 10 项」，第二次「这一页的 10 项都处理过了，没有要忽略的」，卡片保留「下一批」（副本上还有 23 条可审）。上线检查确认 VERSION 1.9.7、注册表 37 项、三项新设置及 `lines` 类型、提示含全部范围清单和「一次最多 8 条」、收件箱式卡片带「下一批」而对话卡不带、配置页多行输入框、719 和本田仍可吸收、组织结构和 work 根目录可读；公网 `/api/ingest` 和未登录的 `/admin/api/settings` 均返回 401，切换后日志无报错。上线时收件箱里仍有按旧规则提的 719 19 条、本田 14 条。

起因：2026-12-10 首次真实吸收，用户看过的前 20 条建议全部忽略：多为技术细节和材料改版记录；本田一次吸收用满当天 10 次调用，约 6 次因输出超长被截断后拆批重读。用户点「本页全部忽略」后再点一次，提示「已忽略 0 项」，以为没忽略掉（实际已全部忽略）。用户要求收紧规则可在后台改。

- 提取范围收紧：台账只记要做的事、定下来的决定、风险问题、关键日期、相关的人和已有条目的变化；技术设计和实现细节、材料修改记录、方案复述、写给 AI 的任务书和交付说明不提；每次最多 8 条（印证不算），多出的服务端截掉。真实模型回放：本田说明 15 条降到 4 条，719 两份 RFC 约 28 条降到 5 条，没有截断。
- 后台「资料吸收」组新增 3 项：「提取范围：该提的」「提取范围：不该提的」（每行一类）、「每次最多提几条」。输出格式和安全规则仍在代码里。注册表新增 `lines` 类型（多行清单），配置页用多行输入框，共 37 项设置。
- 输出被截断时先用已经完整输出的变更，这一批算读过，不再拆半重读（一条完整的都没有才拆批）。
- 待审建议卡：批量按钮提示写明「已忽略 4 项，另外 6 项之前已处理」，本页都处理过时说「这一页的 10 项都处理过了」；私聊推送、`/inbox` 和吸收后发来的卡点完后保留「下一批」和收件箱剩余数。
- 新增测试：`test_candidates` 2 项、`test_absorb` 5 项、`test_settings` 2 项。

### v1.9.6 补丁（2026-12-10）— 资料吸收：解绑或关掉模型读取的项目不再出吸收计划

部署：2026-12-10 09:19 切换到 `pm-assist:1.9.6-2534009`（发布目录 `releases/absorb-fix-2534009`，上一版 `1.9.6-192139e`，切换前备份 `backups/20261210T011937Z-pre-absorb-fix-tfa7u0bj`），只换 `absorb.py`。发布检查 271 项测试在 Linux 通过（本机 Windows 271 项通过，跳过 2 项符号链接用例）；在线上库副本上确认 719、本田仍可吸收，再把 719 的模型读取关掉：不出吸收计划，`/absorb run 719` 直接回原因。本版 `ship.py switch` 起切换前先检查没有排队或进行中的资料吸收（重启会把进行中的标为失败），迁移演练的沙箱也带上 work 根目录的只读挂载。上线检查确认 VERSION 1.9.6、719 和本田仍可吸收、两个项目的首次吸收都已完成、组织结构页和注册表 34 项在、work 根目录可读；公网 `/api/ingest` 返回 401，切换后日志无报错。

起因：以前登记过资料、后来解绑或关掉模型读取的项目，每天仍会出确认卡，点了才失败。

- 出计划、发确认卡、点「开始吸收」和 `/absorb run` 都先确认项目仍可读（`absorb.unreadable`，即 `workspace.service_scope`）：不出计划，已生成未发出的确认卡标为过期，已发出的点「开始吸收」时提示原因，`/absorb run` 直接回原因。
- `tests/test_absorb.py` 新增一项。

## v1.9.6 — 后台组织结构页：看树、拖动改挂、设上级职务别名

部署：2026-12-09 22:55 切换到 `pm-assist:1.9.6-192139e`（发布目录 `releases/org-admin-192139e`，上一版 `1.9.5-ab77da8`，切换前备份 `backups/20261209T145455Z-pre-org-admin-1relz2z5`）。发布检查 270 项测试在 Linux 通过；在线上库副本上跑了两遍 `init_db`，并用 people 的共用操作做了一次新增、挂入、拒绝停用、移回、停用的往返，副本复原；上线检查确认 VERSION 1.9.6、组织树（单位 2、部门 1、团队 11、人员 12，人员都未归属）、四个 /admin/api/org 接口和「组织」页在，公网 `/api/ingest` 和未登录的 `/admin/api/org` 返回 401。main 上的资料吸收小修复 bd6ee4b 未包含在此镜像中，次日随补丁上线（见上）。

起因：组织结构（v1.9.2）只能用飞书 `/admin org` 命令维护，线上 12 名人员都还未归属、未设上级，一条条打命令很慢；用户要求后台也能做。

- 后台新增「组织」页（仅管理员）：多层树，飞书里被 @ 过、还没放进树的人列在「未归属」；把一行拖到单位或部门上即改挂，拖到「移到顶层」即移出；编辑弹窗改名称、所属、职务、上级（可跨部门）、别名；加下级、停用。
- `people.py` 的组织结构改动收成 `add_node` / `change_node` / `remove_node` / `tree`，`/admin org` 命令和后台接口共用同一套规则（不能挂在人员下、不能挂到自己的下级、上级不成环、同处不重名）。`change_node` 先对同一份快照检查全部改动再一次写入，被拒的请求什么都不改。
- 新增接口 `GET/POST /admin/api/org`、`PATCH/DELETE /admin/api/org/{id}`，只给库里仍是 active 的管理员，改动写进应用日志。
- 行为变化：关联了飞书账号的人员不能改名（下次被 @ 时会被飞书名覆盖），提示改用别名；`/admin org move 人员 -` 的回复由「顶层」改为「未归属」；`/admin org alias` 也认顿号分隔；不改表结构。
- 新增 `tests/test_org_admin.py`。

## v1.9.5 — 温故知新第 2b 阶段：带着记忆读资料，读之前先确认

部署：2026-12-09 22:31 切换到 `pm-assist:1.9.5-ab77da8`（发布目录 `releases/absorb-2b-ab77da8`，上一版 `1.9.4-b8d6391`，切换前备份 `backups/20261209T143124Z-pre-absorb-2b-ij1cuea5`）。发布检查 266 项测试在 Linux 通过（本机 Windows 266 项通过，跳过 2 项符号链接用例）；`ship.py check` 在线上库副本上跑了两遍 `init_db`（新增 `absorb_runs` 表、facts/todos 的 `last_verified_at` 列），注册表读出 34 项设置，库里改过的仍只有 `todo_open_limit=50` 和 `nightly_review_mode=report_only`，无无效值或未声明的键；副本上预演了次日的吸收计划：719 待读 221 份约 68.0 万字（约 35 次调用，按默认每天 10 次约 4 天读完），本田 6 份约 5.3 万字（约 3 次）。上线检查确认 VERSION 1.9.5、注册表 34 项含「资料吸收」组、`absorb_runs` 表和 `last_verified_at` 列在、台账目标含替代和人员、`/absorb` 有 `run` 子命令、719 今日余量 10 次 20 万字、台账缺口（待办缺负责人 3、缺截止 9、30 天未更新 2）、组织结构和 work 根目录可读；公网 `/api/ingest` 和未登录的 `/admin/api/settings` 均返回 401，切换后日志无报错。第一张确认卡在次日 06:30 扫描后、免打扰时段（21–8 点）结束时发出。

规格见 `docs/项目自动化/温故知新.md` 10.4–10.10。2a 登记的新资料由 AI 带着已有台账去读，提出的变更进待审建议；用户要求在 AI 提取之前加一道人工确认。

- 新模块 `absorb.py`：每天 06:30 扫描后为有待吸收资料的项目生成吸收计划，默认把「📚 资料吸收」确认卡私聊发给项目 PM 和管理员（避开免打扰时段），点「开始吸收」才调模型；完成后确认卡原地更新为结果，点击人立即收到这批待审建议。吸收方式可改为每天自动或只手动。
- 只读指纹变了的段落，按约 2 万字打包；每次附带相关记忆（待办、事项、待审建议、人员和组织）以及台账缺口（缺负责人、缺截止、超期、久未更新）。模型输出新增、更新字段、追加进展、替代、印证、人员变更，每条带出处，没有出处的丢弃。
- 服务端判断：旧不盖新（资料比记忆旧时，说法一样算印证，不一样就丢弃；空字段可补）；印证只刷新新列 `last_verified_at`；过期的旧行动项不提；说法不一致的先在工作区检索旧说法依据，分不出先后的再合成一次调用核对，审核卡并列新旧说法。
- 用量控制：静置 2 小时、每项目每天 10 次调用和 20 万字（超出顺延）、首次建档只读 30 天内的资料（`/absorb run 项目 目录` 点名可读更早的）；新表 `absorb_runs` 记每次吸收的计划、确认人、用量和结果。后台「配置」页新增「资料吸收」组 9 项。
- 台账目标新增：追加进展（`update_todo` / `update_fact` 的 `note` 字段）、替代事项（`supersede_fact`，旧条目归档）、人员（`new_person` / `update_person`，只有管理员审、只推给管理员）。待审建议卡新增「⚖️ 说法不一致」「👤 人员与组织」两组，每条显示出处；更新建议的字段名改为中文。
- 待审建议推送改为按每位审核人能审的条目分别发卡；`/inbox` 对管理员另列人员类建议。
- 新命令：`/absorb run 项目 [目录或文件]`；`/absorb` 增加吸收方式、今日余量、最近一次吸收和台账缺口。
- 新增 `tests/test_absorb.py` 17 项（假模型跑全流程、旧不盖新、冲突回源、额度顺延、截断拆批、确认卡权限与过期、人员目标等）。

## v1.9.4 — 运行参数注册表：后台配置页覆盖全部 25 项运行参数

部署：2026-12-09 20:55 切换到 `pm-assist:1.9.4-b8d6391`（发布目录 `releases/settings-registry-b8d6391`，上一版 `1.9.3-5b2f4b8`，切换前备份 `backups/20261209T125554Z-pre-settings-registry-z7trz8ux`）。发布检查 249 项测试在 Linux 通过（本机 Windows 249 项通过，跳过 2 项符号链接用例）；`ship.py check` 在线上库副本上跑了两遍 `init_db`（新增 `setting_changes` 表），用注册表读出线上库的全部设置：库里改过的只有 `todo_open_limit=50` 和 `nightly_review_mode=report_only`，没有无效值、越界值或未声明的键；副本上演练了一次修改和恢复默认，记录两条（副本用后即删）。上线检查确认 VERSION 1.9.4、注册表 25 项按分组排列、`setting_changes` 表在、洗盘模式/历史条数/轨迹保留天数和工具循环预算都从注册表读出、命令表 19 个命令、组织结构和 work 根目录可读；公网 `/api/ingest` 和未登录的 `/admin/api/settings` 均返回 401，切换后日志无报错。

- 合并 1.9.3 后，`main.py` 的三处直接读库（洗盘模式、历史条数、AI 轨迹保留天数）也改走注册表，后台改动对它们立即生效。

起因：后台「配置」页的配置项写死在 `web_admin._SETTINGS_META` 里，只有 11 项；工具循环预算、待审建议推送节奏、资料扫描上限等 14 项代码在读、后台看不到，只能进容器改库。数字框只收 1–200 的整数，`agent_result_chars=450000` 填不进去；改动没有记录，也不能恢复默认。

- 新增 `settings.py` 运行参数注册表：每项在读它的模块里用 `settings.define(...)` 声明一次（类型、默认值、范围、单位、选项、说明），读取改为 `X.get()`。`agent.py`、`ai_client.py`、`candidates.py`、`db.py`、`intake.py`、`sources.py`、`workspace.py`、`routing.py` 改为经注册表读取；`main.py` 未改（三处直接读库由守护测试保证键名和默认值一致）。
- 库里的值类型不对时记一次日志并按默认值运行（原来部分读取处会直接报错）；范围只在后台修改时检查。
- 新表 `setting_changes` 记录每次修改（键、旧值、新值、修改人、时间），`db.set_setting` / 新增的 `db.delete_setting` 在同一事务里写；飞书命令改的也有记录。
- 后台接口：`GET /admin/api/settings` 返回全部声明和当前值；`PATCH` 按声明校验，错误原样提示（如「范围是 30–1800 秒。」）；新增 `DELETE` 恢复默认、`GET /admin/api/settings/history` 修改记录。读写都要求库里仍是 active 的管理员（原来只看会话）。
- 配置页按声明渲染：按分组列出 25 项，数字框带范围和单位，开关和选项用下拉；显示默认值、「已修改」「库里的值无效」标记、最后修改人和时间；每项可恢复默认；工具栏「修改记录」看最近 100 条。三项「注入待办上限」的说明改为只用于洗盘、状态汇报和整份台账模式。
- 新增 `tests/test_settings.py`：声明与解析、坏值回落、修改与恢复默认的记录、后台权限（含已降级的管理员），以及扫描全部代码中直接读写设置的守护测试。

## v1.9.3 — 斜杠命令注册表：打错的命令不再交给 AI

部署：2026-12-09 20:00 切换到 `pm-assist:1.9.3-5b2f4b8`（发布目录 `releases/slash-commands-5b2f4b8`，上一版 `1.9.2-cc14173`，切换前备份 `backups/20261209T120019Z-pre-slash-commands-8g2n46zq`）。发布检查 239 项测试在 Linux 通过（本机 Windows 239 项通过，跳过 2 项符号链接用例）；本版不改表结构，`ship.py check` 仍在线上库副本上跑了两遍 `init_db`（副本用后即删）。上线检查确认 VERSION 1.9.3、命令表按帮助顺序登记 19 个命令、NAS 路径和 `/api/ingest …` 这类消息不算命令、`/todo买菜` 命中 todo、`／Help` 命中 help、参数原样保留、`/hepl` 建议 /help、`/todos` 建议 /todo、成员打 `/inbx` 不会被建议 /inbox、各角色 `/help` 含「/help [命令]」且管理员帮助仍含 `/admin org show|move|manager`、`org_units.manager_id` 在、work 根目录可读；公网 `/api/ingest` 返回 401，切换后日志无报错。

起因：以 `/` 开头的消息只要没被一串 `text == "/x"` / `startswith("/x")` 命中就落到 AI 对话：`/hepl`、`/inbx`、`/Help`、全角 `／help`、`/help me`、`/clear all`、不带内容的 `/note` 都进了 AI；前缀匹配还把 `/todos` 当成 `/todo`，新建了标题为「s」的待办，`/statusx` 被当成 `/status`。

- 新增 `commands.py` 命令注册表，`main.py` 的各命令改为在「命令表」区块登记一次；分发、权限与私聊提示、`/help`（含快捷菜单）、未知命令和子命令打错时的建议都读这张表。`_PROJECT_COMMANDS` 改为命令的 `needs_bound_project`。
- 像命令的消息（`/` 或 `／` 开头，第一个词里没有第二个斜杠或扩展名）一律不进 AI；命令名整词匹配、不分大小写。贴 NAS 路径仍交给 AI。
- 不认识的命令回「没有 /hepl 这个命令。你是不是想用：/help …」，只在本人能用的命令里找；子命令打错（`/risk lsit`、`/admin usr`）回建议和用法；`/todo lsit`、`/todo dome 3` 不再新建待办，`/todo 买菜` 照常；`/clear all`、`/version 1` 等多带参数只回用法；`/note` 不带内容回用法。
- 新增 `/help 命令名` 和统一的 `/命令 help`（`/join help` 不再去申请加入名为 help 的项目）。`/help` 内容不变，只改写 /help 这一行，管理员的 `/join` 行移到 `/join` 下面。
- 其他差异：`/workspace` 在群聊的提示统一为「请在私聊中使用 /workspace。」；未注册的人发 `/leave` 收到「你尚未注册」；命令消息不再拉取引用消息。新增 `tests/test_commands.py`。

## v1.9.2 — 组织结构：单位、多层部门与上级

部署：2026-12-09 18:09 切换到 `pm-assist:1.9.2-cc14173`（发布目录 `releases/org-tree-cc14173`，上一版 `1.9.1-31b479c`，切换前备份 `backups/20261209T100844Z-pre-org-tree-8jpbe7ny`）。发布检查 216 项测试在 Linux 通过（本机 Windows 216 项通过，跳过 2 项符号链接用例）；本版 `ship.py check` 另在线上库的副本上用新镜像跑了两遍 `init_db`（迁移演练，副本用后即删）：`client_org` 1 条并入单位、`manager_id` 列加上、`/admin org list` 正常渲染。上线检查确认 VERSION 1.9.2、`people.Org` 存在、`ORG_HELP` 含 `/admin org manager`、`query_people` 描述含「上级」、`org_units` 有 `manager_id` 列且 `client_org` 为 0 条、`/admin org list` 按线上数据渲染 18 行、work 根目录可读；线上启用节点为单位 2、部门 1、团队 11、人员 12，12 名人员都还未归属（`parent_id` 为空），设了上级的 0 人；公网 `/api/ingest` 返回 401，切换后日志无报错。

起因：原来的 `org_units` 只能表达「挂在哪个节点下」，查不出某人的上级；`/admin org list` 只缩进一层，层级深了看不出结构；单位有 `company` 和 `client_org` 两种写法。2026-12-09 定为精简做法：不建关系表，不做兼任和调岗历史。

- 组织结构是一棵树：**单位 → 部门（可多层，不强制）→ 人员**，人员也可直接挂单位。人的单位和部门顺着树往上推导，不另存字段；人员只能是叶子。
- `org_units` 加 `manager_id`：人员的上级，指向另一个人员，可跨部门、跨单位。设置时拒绝自己和成环；停用某人时一并清空以他为上级的记录。职务仍放 `attributes.role`。
- 升级迁移（`init_db`，幂等）：加 `manager_id` 列；`client_org` 改为 `company`（单位）。旧代码读新库不受影响，可直接回退镜像。
- `/admin org` 命令：类型可写中文（单位、部门、团队、岗位、人员），节点可写名称或 `#编号`，同名时列出各自编号和所属要求改用编号。
  - `list` 显示完整多层缩进的树，人员后带职务和上级，被 @ 过还没放进树的人列在末尾「未归属」；`list 类型` 列出该类全部节点及所属，`list 节点` 只看这一支。
  - 新增 `show`（所属、职务、别名、上级、下属）、`move`（`-` 移到顶层）、`rename`、`remove`（有下级时拒绝）、`manager 人员 上级|-`、`title 人员 职务|-`。
  - `add 人员 姓名 所属` 遇到同名且未归属的人员时直接挂过去，不重复建；同一所属下已有同类型同名节点时拒绝。
- 模型工具 `query_people`：人员多返回 `unit`（单位）、`depts`（部门，自上而下）、`manager`（上级）、`reports`（直接下属）；`team` 参数按单位、部门、团队名匹配其下所有人；组织条目的 `type` 改为中文类型名，并带所属路径 `path`。
- 规则集中在 `people.py`：`people.Org` 一次读出启用节点，`/admin org` 和 `query_people` 共用；`db.py` 新增 `get_org_unit`、`update_org_unit`、`deactivate_org_unit`，`add_org_unit` 可传入事务连接。

### v1.9.1 补丁（2026-12-08）— 统一「待审建议」和「待办」的叫法

部署：2026-12-08 18:07 切换到 `pm-assist:1.9.1-31b479c`（发布目录 `releases/wording-31b479c`，上一版 `1.9.1-5cf4e26`，切换前备份 `backups/20261208T100658Z-pre-wording-42zbjkn8`）。发布检查 210 项测试在 Linux 通过（本机 Windows 210 项通过，跳过 2 项符号链接用例）；本版起 `ship.py` 按 `workspaces/roots.json` 列出的 work 根目录检查只读挂载（不再断言单独的 719 挂载），测试沙箱带上与生产相同的只读挂载并预检根目录可读。上线检查确认 VERSION 1.9.1、待审建议卡分组为「☐ 新增待办」且旧的「☐ 待办事项」已去掉、`/help` 含「收件箱（待审建议）」、`agent._WRITE_RULE` 在 `AGENT_RULES` 中、会议行动项来源写成「会议行动项，来自」、work 根目录可读，待审建议 719 已入库 4 条、待审 8 条；公网 `/api/ingest` 返回 401，切换后日志无报错。

起因：待审队列里的新待办在卡片上列在「☐ 待办事项」下，和台账里正式的待办（#T）同名，分不清哪些已经入库。只改文案，不改逻辑；用词表见 CLAUDE.md「界面用词」。

- 用词定为：AI 提出、等人确认的叫**待审建议**，`/inbox` 叫**收件箱**，**待办**只指已入库、带 #T 编号的台账待办，会议纪要里的分工叫**行动项**，入库后成为待办。
- 待审建议卡：分组「☐ 待办事项」改为「☐ 新增待办」；会议来源写成「会议行动项，来自 M12《标题》（日期）」（已在队列里的仍显示旧文字）；入库后行尾写「已入库：待办 #T12」「已入库：事项 #12」；页底注明「点「入库」后才写进台账，新增待办入库后才会出现在 /todo list」，剩余条数写成「收件箱里还有 N 条待审建议」。
- 洗盘建议卡的标题由「AI 建议」改为「洗盘建议」，与收件箱里的待审建议区分。
- `/help`：「待审建议」一节改为「收件箱（待审建议）」，写明行动项入库后成为待办；`/todo` 用法末尾说明 AI 提出的新待办先进收件箱；`/clear`、`/admin fact decompose` 的说明同步。`/inbox all` 首行改为「收件箱：待审建议 N 条」。
- 回执：`/admin fact decompose` 回复「拆出 N 条待审建议（新增待办），在卡片上点「入库」后才成为待办」；回复「保存」时的统计由「AI 建议 N 项」改为「建议 N 项」；答复前的提示改为「还没入库，已作为待审建议发卡片」。
- 给模型的规则：提出的内容称待审建议，入库前不叫待办；`propose_ledger_changes` 的返回说明同步；会议正文里未入库的行动项标为「未记成待办」。
- PM手册加「几个词的区别」，相关段落和命令表同步。

## v1.9.1 — 温故知新第 2a 阶段：资料登记与每日扫描

部署：2026-12-08 16:03 切换到 `pm-assist:1.9.1-5cf4e26`（发布目录 `releases/absorb-5cf4e26`，上一版 `1.9.0-072249b`，切换前备份 `backups/20261208T080308Z-pre-absorb-ft75z2kc`）。发布检查 210 项测试在 Linux 通过（本机 Windows 210 项通过）；上线检查确认 VERSION 1.9.1、`.md` 和 `.txt` 有读取器、`/absorb` 用法存在、`main._scan_sources` 存在且旧的 `main._find_admin_user` 已去掉、`source_items` / `source_scans` 两张表和 `project_workspaces` 的 `owner` / `absorb_skips` 两列存在、`people.find_user` 按姓名找到杜莹芳，待审建议 719 已入库 2 条、待审 8 条；公网 `/api/ingest` 返回 401，切换后日志无报错。首次扫描（16:06 在容器内手动执行 `sources.scan_all()`，用时 61.6 秒，扫描完整）：已绑定且开启模型读取的只有 719，登记 620 份 md/txt（共约 399.0 万字），待吸收 221 份约 67.8 万字，资料日期在 30 天前的 397 份约 331.2 万字（首次建档不吸收），读取失败 2 份（两份 `card_titles.txt`，无法按文本提取）；资料作者未设置，默认取杜莹芳。

规格见 `docs/项目自动化/温故知新.md` 第 10 节。这一步只登记和统计，不调用模型、不写台账，为 2b「带着记忆读新资料」准备待吸收清单，并先量出每天实际改动量，再定 2b 的模型用量上限。

- 新表 `source_items` 登记每个项目工作区里的 Markdown 和 txt：大小、修改时间、哈希、按段落的指纹和字数、资料日期、作者、状态；`source_scans` 每次扫描记一行。`project_workspaces` 加 `owner`（资料作者）和 `absorb_skips`（不吸收清单）。
- 读取器注册表 `sources.register_reader`：Markdown 按标题切节，txt 按内容切段，每段不超过 3000 字，插入一段文字只影响附近的段落。指纹忽略空白、标点、符号和大小写，只改排版或只是重新保存不算改动；追加写的文件只算新加的章节。
- 每天北京时间 06:30 扫描已绑定且开启模型读取的项目，在线程里运行，写库每 200 个文件一批。大小和修改时间不变就不读；扫描超时或超过条目上限时不标删除；后加的排除规则命中的文件不再读；超过单文件上限或读不了的文件记为读取失败，文件再变才重读。
- 资料日期：路径里的日期（含文件名，如 `周报/1126.md`）优先，其次正文开头的日期，最后用修改时间。30 天以前的资料单独列出，首次建档不吸收。
- 新命令（私聊，PM 和管理员）：`/absorb` 查看待吸收资料、约多少字、最近 7 天每天改动量和最近 10 份文件；`/absorb scan [项目]` 立即扫描；`/absorb skip|unskip 项目 [模式]` 维护不吸收清单（对话里仍可读）；`/absorb owner 项目 姓名|-` 管理员设置资料作者（默认取项目里唯一的 PM 或管理员，有多人时不认定）。
- 按姓名找用户的逻辑从 `main._find_admin_user` 移到 `people.find_user`，`/admin user` 与 `/absorb owner` 共用。

### v1.9.0 补丁（2026-12-08）— 按姓名管理用户，审核卡点击不再超时

部署：2026-12-08 14:14 切换到 `pm-assist:1.9.0-072249b`（发布目录 `releases/card-timeout-072249b`，上一版 `1.9.0-e9196c1`，切换前备份 `backups/20261208T061356Z-pre-card-timeout-cbatjyoy`）。发布检查 201 项测试在 Linux 通过（本机 Windows 201 项通过）；上线检查确认 VERSION 1.9.0、`main._find_admin_user` 按姓名找到杜莹芳、`main._answer_in_time` 为 2.5 秒、`db.claim_event` 存在且旧的 `is_processed` / `mark_processed` 已去掉、`/admin user` 用法写明「姓名或open_id」，719 的 8 条待审建议卡片行都不含 C 编号（待审建议 719 已入库 2 条、待审 8 条）；公网 `/api/ingest` 返回 401，切换后日志无报错。

**审核卡点击不再超时，卡片去掉内部编号**

起因：上线首日在审核卡上点「入库」，飞书报 200341，但数据其实已写入（C10、C8 入库为 #T54、#T55）。日志显示两次点击在进入处理前就卡了 2.25 秒和 5.2 秒，定时任务同时报 "missed by 7 秒"：事件去重和入库都是在事件循环里同步写 SQLite，NAS 写盘慢时整个服务停住，超过飞书 3 秒应答期限。另外卡片上「C1 · M7 · 719」难懂，项目名与标题重复。

- 待审建议卡和分拣卡的点击放到线程里处理，2.5 秒内完成就直接回结果；没完成先回「正在处理，完成后卡片会自动更新」，处理完原地更新卡片，只写一次。事件去重也移出事件循环。
- 卡片不再显示内部 C 编号；来源写成「来自会议 M7《标题》（日期）」，对话建议不注来源；项目名只写在标题，卡片混有多个项目时才逐条标出。点击提示用条目标题（如「已入库「提交报告」」），`/inbox all` 列表同样去掉编号。已在队列里的会议行动项仍显示旧的理由文字。

**/admin user 子命令可按姓名指定用户**

- `/admin user remove` 支持按姓名删除；`role`、`project`、`addproject`、`dropproject`、`approve`、`reject` 同样可写姓名或 open_id。
- 先按 open_id 精确匹配，再按完整姓名匹配；同名多人或只部分匹配时不执行，列出候选姓名和 open_id。删除成功的回复附带被删用户的 open_id。
- `/admin user list` 显示完整 open_id（原来只显示前 16 位），可直接复制给其他子命令用。

### v1.9.0 补丁（2026-12-08）— /join 加入一个或多个项目，原项目保留

部署：2026-12-08 13:40 切换到 `pm-assist:1.9.0-e9196c1`（发布目录 `releases/join-multi-e9196c1`，上一版 `1.9.0-8eced54`，切换前备份 `backups/20261208T054022Z-pre-join-multi-b3nqwcej`）。发布检查 190 项测试在 Linux 通过（本机 Windows 190 项通过）；上线检查确认 VERSION 1.9.0、`approve_project` / `reject_project` 只有管理员能点、`/join` 用法说明存在，各项目审核人：雅迪 佟海鹏、719 杜莹芳、本田 杜莹芳；待审建议 719 已入库 2 条、待审 8 条；公网 `/api/ingest` 返回 401，切换后日志无报错。

起因：用户记得加入项目用 `/join`，但 v1.9.0 里已注册的人发 `/join` 被拒绝，管理员发 `/join` 会把当前项目直接换掉（本田被替换成新项目）。上线后杜莹芳用 `/admin user addproject` 加入了 719。

- `/join 项目名 [项目名…] [pm|member]` 可一次申请多个项目，每个项目一张审批卡。已注册的人只写项目名：批准后加为另一个项目，当前项目和角色不变；拒绝只通知本人，账号和已有项目不受影响；写了不同角色会提示角色不变。
- 新用户一次申请多个项目：先批准的成为当前项目并激活账号，后批准的加为另一个项目。
- 管理员发 `/join` 直接加入（不存在则创建），第一个设为当前项目，原项目保留。项目已关闭时提示先 `/admin project open`。
- 创建项目审批卡（`approve_project` / `reject_project`）改为只有管理员能点，与注册审批一致；已注册的 PM 申请新项目时，批准后加为另一个项目，不再改掉当前项目。
- `/start`、`/help` 说明同步；另外加入的项目按加入顺序列出。

## v1.9.0 — 温故知新第 1 阶段（待审队列）与一人多项目

部署：2026-12-08 12:12 切换到 `pm-assist:1.9.0-8eced54`（发布目录 `releases/inbox-multiproject-8eced54`，切换前备份 `backups/20261208T041122Z-pre-inbox-multiproject-gitik87f`）。发布检查 186 项测试在 Linux 通过；上线检查确认 VERSION 1.9.0、`candidates` 和 `user_projects` 表已建、台账写入目标 5 种、会议行动项收集器已注册，公网 `/api/ingest` 返回 401。切换时未关联待办的会议行动项：719 有 10 条、雅迪和本田为 0；719 当前没有 PM 或加入该项目的管理员（杜莹芳的当前项目是本田），这些建议会入队但在有审核人之前不推送。

**待审队列与统一审核卡**（规格见 `docs/项目自动化/温故知新.md`）

- 新增 `candidates` 表作为 AI 建议的待审队列。对话中的入库建议、风险分解建议改为入队后发审核卡，卡片 30 天内有效（原 30 分钟过期），按钮只带 C 编号，点击时按当前权限重新校验并在一个事务里写入，重复点击只写一次，校验失败单条记为失败。
- 新增 `ledger.py` 目标类型注册表（待办、事实、里程碑），对话建议、审核卡共用同一条校验和写入路径；新增目标类型只需注册。
- 会议归入项目后，还没有关联待办的行动项自动入队，按项目推送给 PM 和绑定该项目的管理员：同一项目至少间隔 4 小时，北京时间 21 点到 8 点不推送；确认后回填会议行动项的 `todo_id`，忽略过的不再提起（行动项内容变化后会重新提）。私人会议、未分拣会议和已完成的行动项不入队。
- `/inbox` 列出本人可审项目的待审建议，`/inbox all` 另列最近 7 天已处理的。打字回复「保存 / 跳过」作用于本会话最新的一张审核卡。
- 每 10 分钟收集并推送一次，每天 03:10 把超过 30 天的待审建议标为过期。设置项 `candidate_push_gap_hours`、`candidate_quiet_hours`、`candidate_ttl_days`。洗盘卡仍走原流程，第 4 阶段迁入。

**一人多项目**

- 新增 `user_projects` 表：`users.project` 是当前项目，另外加入的项目记在 `user_projects`，角色相同。权限统一由 `access.projects_of` 给出（文件、台账、会议、人员、历史回放、分拣范围、审核人）。
- `/project` 查看自己的项目，`/project 项目名` 切换当前项目（原当前项目仍保留）。管理员用 `/admin user addproject|dropproject [open_id] [项目名]` 维护。`/leave` 在还负责其他项目时只退出当前项目并切到下一个，角色不变。
- 私聊中模型默认查当前项目，可在工具的 project 参数里指定其他已加入的项目；系统提示说明这一点，一轮入库建议只能属于一个项目。群聊仍只查群绑定的项目。
- PM 可在自己的几个项目之间 `/meeting move` 会议。晨报洗盘和 `/review run all` 的建议按 PM 合并为一张卡（旧卡片按会话只保存一份待确认列表，分开发会互相覆盖）。
- Web 后台暂不维护另外加入的项目。

## v1.8.2 — 会议检索与人员查询

2026-12-01 14:38 在 NAS 上线，镜像 `pm-assist:1.8.2-e44fd0d`（发布目录 `releases/meeting-search-e44fd0d`）。上线前经五轮真实模型回放：前四轮的失败主要来自评测检查本身（关键词列表、按全文计数、评分模型误读规则、展示顺序解析），以及模型自行推算星期出错；修正后第五轮 19 题全部达标且无泄露。

- 系统提示加入上周、本周、下周的日历，星期以日历为准，不再由模型推算（回放中模型曾把 11-28 写成周五）。
- 评测：题目语义和内部名称是发布门槛；通用答复规范记录为符合率，不作为门槛。评分时提供同一会话之前的问答和评测日历。

- PM 和管理员可在私聊按项目、日期、关键词和人员查会议卡片，按章节、说话人、时间段或关键词读取正文和逐字稿。答复可引用 M 编号，实际读取的会议附在答复末尾。
- 新增 `query_people`，按权限查询系统人员、组织结构和项目相关方。人员别名用于匹配待办和会议行动项，管理员可用 `/admin org alias` 维护。
- 会议行动项在确认卡保存后关联待办，重复提议会返回已有的 #T 编号。
- 幂等修正旧项目预设中的雅迪项目名。新增会议、人员回放题及会议样本。客观检查仍决定通过与否，语义和答复规范交给模型按标准评分。调用次数和读入字数记录中位数及超出预期情况。
- 前台查询的默认预算提高到 30 轮、540 秒和 450,000 字符。达到轮数、时长或结果字符上限时先发部分答复，再由提问人决定是否继续。每个问题最多续跑三次。
- 答复先给结论，使用具体日期和规范编号。`/admin trace` 显示内部字段名和疑似用 `#数字` 作行号的位置。

### v1.8.2 补丁（2026-12-01）— 管理员对话按 PM 取数

2026-12-01 15:58 在 NAS 上线，镜像 `pm-assist:1.8.2-15b691d`（发布目录 `releases/admin-scope-15b691d`）。发布检查 153 项测试通过，上线后 `live.py` 与公网 `/api/ingest` 检查通过。PM 的提示和工具未变，本次未跑真实模型回放。

起因：管理员私聊问「今天有会议记录吗」，模型照系统提示中「可查询所有项目」去查了默认和雅迪项目。管理员是管理 agent 后台的角色，不是跨项目的超级 PM。

- 模型循环（私聊、群聊、续跑、定时任务、子代理、后台任务）里管理员按本人绑定项目的 PM 取数：文件、台账、会议、人员和历史回放都只限本人项目，跨项目参数被拒。唯一转换点是 `agent.Ctx.__post_init__` 调用 `access.agent_identity`；工具内重读用户时同样转换，账号停用或项目变更时本轮工具调用被拒。
- 管理员用 `/workspace task|compare` 命令对其他项目发起的后台任务仍可执行，模型只在该任务项目内取数。
- 命令、卡片、Web 后台、收件分拣、洗盘/早报保持管理员权限，`/meeting list` 等命令仍可跨项目。
- 删除系统提示中的管理员权限说明和数据库表结构；说话人改为「项目经理PM-姓名（项目，也是系统管理员，管理操作用 /admin 命令或 Web 后台）」；`workspace_status` 不再向模型返回目录路径。未绑定项目的管理员在对话中按「默认」项目处理，系统提示不再注入全部项目的台账概况。
- 群聊仍按群绑定项目取数，PM 与管理员一致。

### v1.8.2 补丁（2026-12-01）— 模型分拣结果更新到登记回执

2026-12-01 16:34 在 NAS 上线，镜像 `pm-assist:1.8.2-b2b9929`（发布目录 `releases/receipt-update-b2b9929`）。发布检查 156 项测试通过，上线后 `live.py` 与公网 `/api/ingest` 检查通过。提示和工具未变，本次未跑真实模型回放。

起因：M7 登记后，回执显示「待分拣 · 待模型分拣」。17 秒后模型以高把握归入 719，但没有通知上传人，回执一直停在待分拣。上传人以为该弹人工分拣卡而没有弹。

- 回执改为带消息编号发送。项目待分拣时注明「模型分拣中，结果会更新到本卡片」，模型分拣结束后在原卡上更新：模型分好时回执变绿，显示项目、分拣依据和理由，并提示改正命令（会议为 `/meeting move M编号 项目名|私人`）；转人工时显示人工分拣原因，并提示到「待分拣」卡片上选择。原地更新失败时把结果作为新回执发出。
- 回执发送失败只记日志，不再阻断后续的模型分拣和待分拣卡。
- 回执的项目栏与 `/meeting` 一致：待分拣、已忽略、私人或项目名；颜色按资料是否仍待分拣决定。
- 处理器卡片可选提供 `move_hint`，会议卡片已提供。

### v1.8.2 补丁（2026-12-01）— 无关资料转人工，待分拣卡去掉「私人」

2026-12-01 17:26 在 NAS 上线，镜像 `pm-assist:1.8.2-588a674`（发布目录 `releases/unrelated-manual-588a674`）。发布检查 158 项测试通过；发布前用真实模型对 M7、M8 各跑多次核对分拣提示；上线后 `live.py` 与公网 `/api/ingest` 检查通过。第一次切换因 `live.py` 新增断言写错而自动回退到 `1.8.2-b2b9929`，修正后重新切换。

起因：M8 是一通 37 秒的优酷会员推销电话，模型以高把握把它归入「默认」。模型只能在上传人可归入的项目里选，「默认」的描述是「系统默认项目」，于是被当成兜底。

- 模型分拣提示说明「默认」只收与工作有关、但不属于具体项目的资料。与工作无关的资料（推销、广告、私人通话等）不归入任何项目，转人工，待分拣卡上显示模型给的理由。
- 待分拣卡只保留上传人可归入的项目和「忽略」，不再有「私人」；旧卡片点「私人」只弹提示。私人需求今后用单独的项目管理。文件头 `visibility: personal` 和 `/meeting move M编号 私人` 保持原行为。
- 回执的改正命令改为 `/meeting move M编号 项目名`。

### v1.8.2 补丁（2026-12-01）— 历史消息带发送时间，容器改回北京时间

用户 13:41 查询当天的新会议记录时，M7 尚未上传。M7 于 16:11 上传，用户 17:14 再问时查到了 M7。历史回放缺少发送时间，模型误称上一轮漏查了这条记录。

- 回放时在每条用户消息（含本轮提问）前加一行北京时间的 `〔发送时间 YYYY-MM-DD HH:MM〕`。相邻用户消息合并后各自保留时间，遇到空值或无效时间则回放原文。
- `conversations.created_at` 一律是 UTC：线上表默认 `CURRENT_TIMESTAMP`（建表时的旧定义），`db.add_message` 显式写 `datetime('now')`，新建库的定义也改为 `CURRENT_TIMESTAMP`。`agent._sent_at` 按 UTC 读取后换算。
- 发送时间放在用户消息中，以保持系统提示原文可复用和缓存稳定。
- business 容器加 `TZ: Asia/Shanghai`。迁入 NAS 后容器为 UTC，按 `datetime('now','localtime')` 写入的表（facts、todos、meetings、agent_traces 等）和 `datetime.now()`（早报日期、备份文件名、台账概况的今天）都比北京时间少 8 小时；阿里云时期是北京时间。2026-11-28 至 12-02 09:34 之间这些表写入的时间仍是 UTC，未回改。`conversations`、`processed_events`、`agent_continuations` 本来就是 UTC，不受影响。

首次发布 `1.8.2-6d38763` 按进程本地时间读取对话时间，加上北京时区后回放早了 8 小时（上线检查显示 17:14 的提问为 09:14），随即以本修正替换。

部署：2026-12-02 09:34 `1.8.2-6d38763` 上线并加 `TZ: Asia/Shanghai`；09:50 切换到 `pm-assist:1.8.2-6e35b7f`（发布目录 `releases/sent-at-utc-6e35b7f`）。发布检查 161 项测试在 Linux、北京时区下通过；上线检查确认容器时区、SQLite 本地时间和会话回放（01:35 UTC → 09:35），公网 `/api/ingest` 返回 401。未跑真实模型回放。

### v1.8.2 补丁（2026-12-02）— 关闭「默认」项目，未绑定用户不查任何项目

起因：「默认」既是未绑定用户的落点，又收各 PM 的通用资料，任何人 `/join 默认` 后就能看到所有人分进来的会议；未绑定的成员点「查看里程碑」菜单时，项目参数为空，会看到全部项目的里程碑。

- 数据：2026-12-02 按用户确认删除线上「默认」的 185 条早报快照、会议 M8（推销来电，含原件和备份镜像）和 1 条审计记录，项目改为关闭。数据库备份文件未改动。
- 未绑定的非管理员（以及对话中未绑定的管理员）解析为已关闭的保留项目「默认」（`access.UNBOUND_PROJECT`）。项目命令和项目类菜单回复先用 `/start` 绑定；模型工具返回 `not_bound`，系统提示写明未绑定，不再注入台账概况，公司组织结构仍可查。菜单不再把未绑定用户的空项目当作全部项目。
- 「默认」不参与分拣，不能 `/join`、不能用 `/admin project open` 重新开启；新建库把它建成关闭状态，只占住名称。
- 模型分拣提示去掉「默认」，改为资料不属于给出的项目时返回空项目转人工、不要硬选。待分拣卡只剩本人项目和「忽略」。
- 修复线上 `projects` 表缺 `updated_at`：旧迁移用表达式默认值 `ALTER TABLE` 被 SQLite 拒绝且异常被吞掉，`/admin project close|open|alias` 一直报错。改为加常量默认值并用 `created_at` 回填，新建项目显式写入。
- 发布前用真实模型按新提示核对：M7 三次均转人工（与上一版一致），模拟的推销来电和部门例会各三次均返回空项目转人工，没有被塞进 719。

部署：2026-12-02 11:21 切换到 `pm-assist:1.8.2-b0079e4`（发布目录 `releases/default-closed-b0079e4`，切换前备份 `backups/20261202T032109Z-pre-default-closed-rbp5hrd2`）。发布检查 164 项测试在 Linux 通过；上线检查确认「默认」关闭且为空、分拣范围只有 719、`projects.updated_at` 已补齐、未绑定用户的菜单和 `/schedule` 提示绑定、工具返回 `not_bound`，公网 `/api/ingest` 返回 401。

## v1.8.1 — 会议接入与内部分拣

2026-11-30 21:01 在 NAS 上线，镜像 `pm-assist:1.8.1-ac8b1df`（发布目录 `releases/intake-ac8b1df`，新增依赖 PyYAML 以固定哈希的 wheel 离线安装）。

- 新增 `meetings.py` 处理器，用 PyYAML 解析 `pm-meeting/1`，归一摘要、决议、行动项和逐字稿；区分拒收错误与可保守登记的正文告警；提供无 `.env` 也能运行的 `python -m intake check`。
- 新增统一收件接口 `POST /api/ingest`，按 `INGEST_KEYS` 验证渠道和上传人，支持 Markdown/JSON、2 MB 上限和 `dry_run`。按 `schema` 分发到注册处理器，接口报告统一使用 `item_id`，会议保留 `meeting_id`。托管原件按资料类型原子写入 `INTAKE_STORE_DIR`（默认 `data/intake`），SQLite 中保存相对路径。入库失败时回收本次原件，重试可覆盖未登记的同名原件。
- 格式校验只对 `visibility`、时间和文件头结构拒收；`category`、`side`、`artifact`、`mapping` 等推荐取值以外的值告警照收，避免模型生成的一个词导致整份纪要被拒。
- 新增 `meetings`、`meeting_sources`、`meeting_items`、`meeting_lines` 索引与 `projects.aliases`。同渠道内容哈希去重，按 `minute_token` / `audio_sha256` 合并，同渠道同 token 的新版替代派生索引但保留旧原件。
- 内部分拣依次使用已关联会议的原归属、上传人有权指定的项目、项目名称或别名、限时的异步模型和人工卡片。私人会议按上传人隔离。
- PM 和管理员可用私聊 `.md` 文件登记及 `/meeting list`、`/meeting show`、`/meeting move` 核对。`/admin meeting reindex` 跳过有效原件无法读取或校验失败的会议，并保留匹配条目的 `todo_id`。管理员可用 `/admin project alias` 维护别名。
- 统一收件、权限、分拣分别由 `intake.py`、`access.py`、`routing.py` 提供。通用回执和待分拣卡片沿用会议展示文案。携带 `kind`、`id`、`target` 的 `intake_assign` 支持飞书新旧回调，拒绝时仅弹出提示，成功和幂等点击时更新卡片。

### v1.8.1 补丁（2026-11-30）

2026-11-30 21:49 在 NAS 上线，镜像 `pm-assist:1.8.1-89257d7`（发布目录 `releases/intake-patch-89257d7`）。上线后在生产容器内对 M2–M4 重放模型分拣，均返回明确理由，候选只有 719 和默认。

- 分拣只在上传人可归入的项目内进行（本人项目加「默认」；未绑定项目的管理员为全部项目）。名称规则、模型和待分拣卡片都不会把资料归入别人负责的项目；卡片只发给上传人，上传人不可用时才发给管理员。
- 模型分拣输出上限从 300 提高到 1500 token；答复为空或被截断时转人工并写明原因（此前 `deepseek-flash` 有时因推理占满上限而返回空结果）。
- 每日备份增量镜像收件原件到 `backups/intake/`。
- 注册审批需管理员点击；建议卡、洗盘卡、澄清卡需 PM 或管理员，群卡片还需有该群绑定项目的权限。拒绝只回提示。
- 分拣历史时间统一为北京时间。

## v1.8.0 — 统一工具循环（参照 learn-claude-code s01–s17）

- 所有对话入口（私聊、群聊、澄清卡回调、定时任务）共用 `agent.py` 的一个工具循环。模型能看到授权项目内的文件路径、类型、大小、修改时间和路径日期，可读取自己找到的任意文件，答复由模型组织，服务端只在末尾附实际读过的文件来源。
- 删除关键词正则路由、日期快捷入口、强制补读、结果覆盖答复、文件选择状态机和按文件的讨论记忆。追问依靠会话历史：历史保存用户看到的答复和一段工具轨迹附注（不含正文），按项目和当前权限过滤；较早对话自动压缩成摘要。
- 新工具：`find_files` 支持日期范围、类型、排序和子目录；`search_text` 检索正文命中行；`read_document` 按字符偏移续读；`query_todos` / `query_facts` 直接查台账；`propose_ledger_changes` 生成入库确认卡；`ask_user` 发澄清卡；`update_plan` 在进度卡上显示计划；`load_skill` 按需加载 `skills/` 中的工作方法；`delegate` 启动只读子代理；`start_background_task` 交后台执行；`schedule_task` 生成定时任务建议。
- 工具运行时统一做参数容错与类型转换、权限和路径校验、敏感排除、单轮调用上限、时长和上下文预算（按 `usage.prompt_tokens`，超过窗口 60% 时把旧工具结果替换为可重读的占位）。每次调用写入 `agent_traces`（工具名、参数摘要、字符数、状态、耗时，不含正文），管理员可发 `/admin trace` 查看。
- 项目工作区收敛为每个项目一条配置：绑定目录、模型读取开关（`/workspace model 项目 on|off`）、敏感排除规则（`/workspace exclude 项目 add|remove 模式`，默认排除 personal、私人、个人等目录）。v1.7 的 `name-search.json` 只在首次启动时迁移一次。
- 后台任务完成后自动推送到原私聊并写入会话历史；源文件换版后结果照常可取并标注。定时任务确认后到点在原私聊执行一次对话，`/remind list` 查看、`/remind cancel` 取消。
- 飞书 `/help` 和菜单帮助按账号权限列出完整用法，涵盖里程碑、工作区、后台文件任务和管理员命令。
- 新增 `evals/` 真实模型回放题集与运行器，逐题记录工具调用序列、轮数、tokens、耗时和判定结果。

## v1.7.1 — 多文件任务的独立完成检查

- 后台对照根据各份材料先形成答复，再用独立模型上下文逐项核对用户问题。遗漏可用证据时修订并再检一次。材料不足或仍有疑点时，结果指出所缺依据。

## v1.7.0 — 文件和台账核对工作流

- 模型读取文件后可继续查明确指向的其他文件、按关键词查项目对话台账、加载核对指南、更新计划和生成修改差异。会话中的文件序号和指代继续可用。
- 飞书私聊可以提交单文件后台任务或多文件对照任务。SQLite 保存子任务依赖、认领、状态及结果，文件版本与访问范围在处理和取回时复核。
- 修改预览与核对结果独立于 NAS 原件。可在私聊查询结果或取消后台任务。

## v1.6.0 — 文件讨论记忆

- 私聊围绕同一版本的文件可连续讨论。近期问答保留在当前材料下，超过预算后把较早讨论压缩为笔记。每次回答仍打开实际正文。
- 模型可根据当前问题继续读取材料或转入普通聊天。文件答复直接回答本轮问题，末尾附实际读取的项目相对路径。

## v1.5.4 — 文件任务按正文证据完成

- 飞书私聊可连续查找、解读和核对同一份材料。目录检索未遍历完时，仍可打开用户指向的已展示文件。多份候选支持直接回复序号。
- 内容类任务可从检索继续执行读取，遇到空结果可修正关键词。续问会重新读取选中的文件；同一版本的最近一次问答用于理解指代。

## v1.5.3 — 读取绑定目录正文并回答追问

- 719 的项目文件按实际绑定目录读取。文本正文支持分页，用户在私聊指定文件后可交给当前模型解读。
- 查找后可直接问「这份材料说了什么」。命中多份时可按序号选择，回复标明所读文件的项目相对路径。

## v1.5.2 — 按日期查找 NAS 项目材料

- 飞书私聊支持「找一下1126的材料」。启用名称检索的项目按实际绑定目录查找文件和子目录，命中目录时也列出其中的文件。
- 文件名直接返回给有权限的用户。正文仍按项目的 Markdown 清单授权。

## v1.5.1 — 使用 NAS 目录路径绑定项目

- 飞书支持粘贴绝对路径，Web 后台支持逐层浏览和选择目录。项目可以绑定到已开放的只读根目录或其中的子目录。绑定子目录后查询以该目录为起点，沿用原有文件可读范围。

## v1.5.0 — 项目工作区

- 管理员可在飞书私聊或 Web 后台「配置 → 项目工作区」绑定和解除 NAS 只读目录。
- 项目经理和管理员可在私聊查询生效配置、数据库字段和指定待办，列目录、按文件名搜索及读取获准 Markdown 摘录。自然语言查询可调用相同的只读工具。

## v1.4.1 — 飞书服务启停通知

- 新增可选飞书启停通知。业务进程正常启动或停机时，向已注册且启用的用户私聊发送服务状态。

## 版本部署记录

| 版本 | 状态 | 主要变更 |
|------|------|---------|
| v0.7.6 | 已部署 | 飞书快捷菜单 + /risk 独立命令 + 移除 PRIMARY_ADMIN_OPEN_ID |
| v0.7.7 | 已部署 | /risk show + /todo show/update + approve/reject 通知幂等 + member 权限收敛 + TTL 延长至30分钟 + 帮助文本完整化 |
| v0.7.8 | 已部署 | 飞书消息全卡片化 + /schedule 里程碑命令 + 删除 _strip_md |
| v0.8.0 | 已部署 | 按项目早报卡片+PM推送、风险/待办列表可点击详情、AI标题加粗渲染修复、AI澄清问题卡片 |
| v0.8.1 | 已部署 | 飞书卡片全面升级 schema 2.0；"思考中"卡片原地更新修复：PATCH 端点从 /body 改为 /messages/{id}，注入 update_multi:true |
| v0.8.2 | 已部署 | 管理员 /join 直接绑定项目；无绑定时查全量跨项目上下文；AI 注入用户列表；sender_info 显示管理员项目 |
| v0.8.3 | 已部署 | 保留待确认状态；文字"保存/确认/跳过"可消费 pending；AI 建议命令转确认按钮后再写库 |
| v0.8.4 | 已部署 | 补全 AI 命令集含 risk owner/close/reopen；修复卡片发送失败静默问题，新增 400 响应日志与失败兜底提示 |
| v0.8.5 | 已部署 | 新增 AI 执行口吻防误导：无命令时禁止"已确认/已更新/已保存/已执行"语气，统一提示"仅建议未落库" |
| v0.9.0 | 已部署 | AI 建议整合到主回复：取消单独 extract_facts/extract_todo_intent 调用，AI 在回复中内嵌 ===SUGGESTIONS=== 块；统一建议确认卡片；旧 command_*/save_one/save_all/todo 卡片全部清理 |
| v0.9.1 | 本地完成 | 洗盘卡片修复+优化：合并/清洗建议统一进入 AI 建议卡片；修复快捷菜单 open_id 当 chat_id 发送失败 bug；洗盘报告章节标题改用 ## |
| v0.9.4 | 本地完成 | system prompt 修复：移除"系统会自动弹出确认卡片"误导语、禁止 AI 编造计次、明确 SUGGESTIONS 块触发条件；/clear 彻底清除所有 pending 类型 |
| v0.9.6 | 本地完成 | 提示词系统优化：_ROLE 新增"不应生成建议块"负面列表；_REVIEW_PROMPT_TPL 修复 retry prompt "十节" bug |
| v0.9.8 | 已部署 | 修复定时早报不发建议卡片：_morning_review_and_report 发完早报后调用 _broadcast_review_suggestions |
| v0.9.9 | 已部署 | 洗盘下放 PM 层级：/review run PM 和管理员均可用；早报 PM 卡片加入完整洗盘报告；新增 _broadcast_review_suggestions 多人广播 |
| v1.0.0 | 已部署 | 洗盘报告优化：六节纯自然语言+两节机器可读 JSON；direct 模式从 action_candidates JSON 执行；新增 view_morning_report 快捷菜单；AI 对话超时升至 90s |
| v1.0.1 | 已部署 | 里程碑列表详情按钮；风险/待办/里程碑详情卡片加后台编辑链接；admin_users 人员信息卡片按角色分级展示；/admin stats 加会话统计；修复群聊 @Bot 不响应问题 |
| v1.0.2 | 已部署 | Web 后台飞书 OAuth 认证（super_admin / pm 可访问）；DB 表补充 chat_bindings / user_chat_ids；会话统计 API |
| v1.0.3 | 已部署 | Web 后台完整 URL 路由：tab 切换/编辑框同步地址栏，支持浏览器前进/后退和深链直达 |
| v1.0.4 | 已部署 | /join 支持申请创建新项目：项目不存在时 pm 角色发起创建审批，管理员卡片批准后自动建项目并绑定；super_admin 直接创建无需审批 |
| v1.0.5 | 已部署 | 修复多项目上下文污染：决策/相关方按项目过滤；单聊跟人走（跳过 chat_bindings）；群聊首次 @Bot 自动绑定到 PM/管理员所在项目 |
| v1.0.6 | 已部署 | 修复单聊项目绑定：Feishu p2p 与群聊 chat_id 同为 oc_ 开头，改用 chat_type 字段区分；单聊彻底跳过 chat_bindings |
| v1.0.7 | 已部署 | Web 后台头部显示版本号（/api/version 接口 + header-version 展示）|
| v1.0.8 | 已部署 | 修复群聊 @Bot mention 未剥除导致命令解析错误；群聊切换项目绑定时自动清空对话历史并提示 |
| v1.0.9 | 已部署 | 修复卡片"全部保存"报错 -356：_card() 和 _resp() 的 config 补充 update_multi:true，满足 schema 2.0 卡片更新要求 |
| v1.0.10 | 已部署 | 优化 system prompt 数据边界说明：明确上下文才是事实，历史对话建议不代表已入库，消除 AI 上下文污染误判 |
| v1.0.11 | 已部署 | 修复定时早报只发管理员问题：sqlite3.Row 不支持 .get() 导致 PM 循环崩溃被吞；重构早报发送逻辑为每个项目一张卡，admin+NOTIFY+该项目PM收同一张 |
| v1.1.0 | 已部署 | 洗盘按项目隔离：每次洗盘只处理一个项目数据，报告按项目分开存储；admin 遍历所有活跃项目逐一洗，PM 只洗自己绑定项目 |
| v1.1.1 | 已部署 | Web 后台管理员接口加权限隔离：/api/ 路由校验飞书 OAuth session，非 super_admin 返回 403 |
| v1.2.0 | 已部署 | AI 项目状态汇报独立成命令（/status run + run_status 菜单）；早报卡片改用 AI 生成状态替代静态风险列表；洗盘→状态顺序执行；notify.py 删除内联至 main.py；deploy 脚本更新为用户态 systemd；.env.example 补全 NOTIFY_OPEN_IDS/SESSION_SECRET/ADMIN_REDIRECT_URI |
| v1.2.1 | 已部署 | bug 修复：1) /status run 崩溃——list_users() 返回 sqlite3.Row 不支持 .get()，改为统一返回 dict；2) AI 洗盘新增 todo project 丢失——_apply_review_commands/_apply_review_action/_collect_review_suggestion_items 全链路补传 project 参数；3) 存量 project="默认" 的 todo 直接修正到"雅迪"；4) _enrich_suggestions 兜底从 "yadi" 改为 "" 避免写入不存在的项目名 |
| v1.3.0 | 已部署 | 参数化配置：Web 后台新增「配置」标签页，11 个运行参数分 4 组（AI 模型、AI 洗盘、AI 上下文、系统）可在线热改；通用 GET/PATCH /api/settings/{key} 接口；ai_model/chat_max_tokens/chat_timeout/review_max_tokens/review_timeout/todo_open_limit/todo_done_limit/todo_done_days/max_history/pending_ttl 全部从 DB 读取，修改后下次请求即生效，无需重启 |
| v1.3.1 | 已部署 | Web 后台三项修复/改进：1) 「配置」tab 对 PM 隐藏（仅 super_admin 可见，API 层已有 403，补全 UI 层）；2) 知识库/待办/用户/预设 toolbar 显示当前筛选条数；3) 修复非概览页入口时项目下拉列表为空的 bug（init 预加载条件错误地依赖 editId，去掉该前提） |
| v1.3.2 | 本地完成 | 修复新建项目审批漏洞：approve_project 回调用 update_user（纯 UPDATE）替换 upsert_user，导致申请人没有 DB 记录时操作静默失效，用户审批通过后无法获得 pm 权限和项目绑定；改为 upsert_user 并补全 role=pm / status=active |
| v1.3.3 | 已部署 | 群聊引用消息支持：PM 引用他人消息并 @Bot 时，自动读取 parent_id/root_id 对应的被引用消息，连同引用发送人、发送时间、引用内容和 PM 当前补充/指令一起送给 AI；纯引用无补充也会进入 AI；日志补充 message_id/parent_id/root_id 和引用详情 |
| v1.3.4 | 已部署 | 热修引用消息 mentions 解析：飞书 get message 接口返回的 mentions[].id 是字符串 + id_type，接收事件里的 mentions[].id 是 open_id/user_id/union_id 对象；解析逻辑改为同时兼容两种结构，避免引用消息处理崩溃 |
| v1.3.5 | 已部署 | 统一 AI 场景当前时间注入：新增 _today_str 辅助函数（含 YYYY-MM-DD 及星期），在常规对话（_build_system）、早报状态（generate_project_status）、夜间洗盘（nightly_review）和风险分解（decompose_risk）全场景统一注入当前基准时间 |
| v1.3.6 | 已部署 | 认证跳板全局授权 + 配置热加载：HUB_CLIENTS 从 .env 迁至 hub_config.json（gitignore，含模板 example），每次请求现读、改 scope/注册新应用免重启；授权 scope 改为全局一份（191 项，从飞书已开通权限导出裁剪至 200 上限内），接入应用复用 pm-assist 已开通权限时 hub 零改动、存量 token 无需重新授权；附带修复全量 scope 授权 302 超出 nginx 默认 4k 响应头缓冲导致公网 502（/hub/ 加 proxy_buffer_size 16k） |
| v1.4.0 | 已部署 | Hub 后台用户 Token API：独立 API Key、管理员授权筛选、自动/强制续期、凭证持久化和旧客户端兼容 |

## v1.4.0 — Hub 后台用户 Token API（2026-10-09，已部署）

- 新增 `POST /hub/api/user-token`：独立后台 API Key，返回已授权管理员的 `user_access_token`；有效期不足 5 分钟自动续期，也可 `force_refresh=true` 强制续期。
- 新增 `POST /hub/api/user-token/accounts`：列出已授权管理员的账号元数据，多账号时显式选择。
- Hub 持久化用户授权与刷新凭证，重启后继续使用；按用户串行续期，旧客户端刷新凭证通过摘要映射获取当前凭证，保持原刷新接口兼容。
- 保留首次 OAuth 授权要求；刷新授权失效时明确返回重新授权指引。API 响应禁止缓存，日志不写凭证，SQLite 文件权限为 `0600`。
- 使用说明：[HUB_API.md](HUB_API.md)。
- 验证：服务器 17 项回归检查全部通过；公网 API 强制续期与缓存获取成功，返回 token 通过飞书 user_info 身份核验；`chatlogger` 用轮换前的刷新凭证成功取得并回存当前凭证，token 与后台 API 一致。本次只重启 `pm-hub`。

## Hub 运维脚本补充（2026-10-09）

- 新增 Linux 一键取 token 工具 `tools/get_user_access_token.sh`，用户目录安装位置为 `~/get_user_access_token.sh`；脚本内含中文用法、鉴权来源、自动续期与重新授权说明。
- 使用现有项目虚拟环境和 `.env`，支持强制更新、飞书身份验证、账号选择、指定输出及仅打印 token；JSON 以 `0600` 权限原子保存，失败时保留原文件。
- 后台 API 版本仍为 v1.4.0，独立脚本安装无需服务重启。
- 验证：在 Aliyun 实际获取 token 并通过飞书 user_info 身份核验；输出权限为 `0600`，未注册 client 请求失败后原文件内容不变。

## 已实现功能清单

1. **飞书 Bot 对话**：@Bot 发消息，结合四层知识上下文 + 对话历史用 AI 回答
2. **知识库管理**：`/admin list/add/update/enable/disable/delete`
3. **风险管理**：`/risk list/close/reopen/owner/add`（PM 和管理员均可用）
4. **统一信息管理**：`/admin fact list/show/update/archive/delete/add`
5. **预设假设管理**：`/admin assumption list/show/add/update/archive/delete`
6. **组织结构管理**：`/admin org list/add`
7. **快速记录**：`/note [内容]` 直接存入知识库
8. **AI 智能提取**：用户发消息后台自动提取，每个独立事项单独一条
9. **相似性去重**：提取时匹配已有条目，卡片上区分"新增"和"追加 #ID"
10. **交互卡片确认**：逐条确认，支持"全部保存"/"跳过"；卡片标题动态显示进度
11. **对话历史清除**：`/clear` 命令
12. **定时 AI 洗盘 + 早报推送**：每天 09:00 执行洗盘并立即推送（APScheduler 内置）；支持 report_only/direct 两种模式
13. **待办事项系统**：`/todo` 命令；支持关联 risk 追溯、挂载里程碑；AI 上下文带 todo 信息
14. **AI 分解 risk**：`/admin fact decompose [ID]` 自动将风险拆解为可执行 todo 列表
15. **时间戳上下文**：所有 facts 条目在 AI 上下文中带记录/更新日期
16. **AI 语言约束**：不再说"已记录/已保存"等误导性语言
17. **@mention 缓存**：消息中 @某人 时自动缓存姓名↔open_id 到 org_units 表
18. **版本管理**：`VERSION` 文件 + `/version` 命令
19. **注册与权限系统**：用户自主注册、管理员审批、三角色差异化 AI 上下文、说话人身份注入
20. **飞书 post 富文本消息支持**：同时处理 text 和 post 两种消息类型，解析 at/text/a 节点
21. **"思考中"占位消息**：AI 处理期间先发占位消息，回复就绪后原地 PATCH 更新，90 秒超时兜底
22. **待办意图自动提取**：对话中说"加个待办/提醒"时 AI 自动识别并弹出确认卡片
23. **Web 管理后台**：`https://pm.tmhcorps.cn/admin/`，可视化管理知识库/待办/用户/预设
24. **数据库索引优化**：facts/todos/conversations/processed_events 核心查询字段加索引
25. **AI 洗盘配置与手动执行**：Web 后台切换洗盘模式；飞书 `/review run` 立即洗盘
26. **AI 合并建议卡片确认**：洗盘报告合并候选生成飞书卡片，点击后执行合入并归档
27. **风险/待办清洗卡片确认**：洗盘风险关闭/归档/todo完成/取消建议生成飞书卡片
28. **注册审批卡片显示真实姓名**：调用飞书 contact API 查询申请人姓名
29. **项目绑定管理**：管理员修改用户项目绑定；用户 `/leave` 自助退出
30. **`/start` 新用户入口**：原 /register 改名
31. **飞书机器人快捷菜单支持**：处理 `application.bot.menu_v6` 事件
32. **`/risk` 独立命令**：从 `/admin risk` 下放至根级，PM 和管理员均可使用
33. **`/risk show`、`/todo show/update`**：详情查看和字段更新
34. **审批命令通知 + 幂等**：approve/reject 发飞书通知，防多管理员重复操作
35. **飞书消息统一卡片化**：所有回复走 send_reply() 统一出口；AI 回复 lark_md 卡片
36. **`/schedule` 里程碑命令**：member/PM/管理员均可用；逾期自动标注 ⚠️
37. **飞书卡片全面升级 schema 2.0**：所有卡片添加 schema:2.0，AI 回复支持完整 Markdown
38. **管理员项目绑定与全量 AI 上下文**：/join 对管理员直接生效；无绑定时查全量
39. **AI 建议整合到主回复**：取消独立 extract_facts/extract_todo_intent；AI 内嵌 SUGGESTIONS 块
40. **统一 AI 建议确认卡片**：按类型分组，支持详情查看/按条保存跳过/全部操作
41. **洗盘下放 PM 层级**：/review run PM 和管理员均可用；早报 PM 卡片含完整洗盘报告
42. **洗盘报告优化与模式分离**：六节纯自然语言+两节机器可读 JSON；report_only/direct 模式独立
43. **`view_morning_report` 快捷菜单**：查看最新早报，不触发 AI 调用，读 DB 缓存即时返回
44. **AI 澄清问题卡片**：AI 解析到 ===CLARIFY=== 块时弹出选项卡片，点击后继续作答
45. **Web 后台版本号展示**：`/api/version` 接口读取 VERSION 文件，头部实时显示当前版本号
46. **群聊 Bot @mention 正确剥除**：改用 BOT_OPEN_ID 比对替代失效的 is_bot 字段，@Bot 前置/后置均可正确解析命令
47. **切换项目绑定自动清空会话历史**：`/admin project bind` 成功后自动清除群聊对话历史，避免旧项目上下文污染
