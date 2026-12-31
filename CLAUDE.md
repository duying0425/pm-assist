# pm-assist 项目上下文

## 项目定位
东软睿驰自动驾驶团队内部飞书PM助手Bot。帮助新人PM处理项目协调、客户沟通、风险管理等日常工作。通过飞书@Bot方式交互，目标"越用越好"。

## 用户信息
- 公司：东软睿驰（Neusoft RuiChi），自动驾驶团队
- 角色：PM，项目负责人，内部工具开发决策者
- 技术背景：有服务器运维能力，了解基本开发概念，非专业开发者
- 管理员：杜莹芳（`ou_d1ccad1071d7daf767337953ffeb317a`，同时是 719 项目负责人）。佟海鹏是雅迪项目的 PM，不是管理员
- 多管理员配置：在 `.env` 的 `ADMIN_OPEN_IDS` 中逗号分隔，如 `ou_xxx,ou_yyy`
- 协作风格：直接给可运行代码；说"你决定"时直接选最优方案执行，无需再问

## 部署信息
业务运行在 NAS（Synology DS220+）的 Docker 中，2026-11-28 从阿里云迁入。
- SSH：`ssh nas-cf`（经 Cloudflare Access，本地 `~/.ssh/config` 已配置；局域网的 `nas` 会在握手时被断开），用户 `duyingfang`，可直接用 `/usr/local/bin/docker`、`docker-compose`，无需 sudo
- 部署目录：`/volume2/docker/pm-assist`
  - `compose.yaml`：项目名 `pm-assist`，服务 `business`（业务，端口 8000）、`hub`（Auth Hub，8002）、`gateway`（nginx，`127.0.0.1:18080`，`/hub/` 转 hub，`/chatlog/mcp` 转另一个 compose 项目的 chatlog-mcp，其余转 business，包括 v1.17.0 起业务自己的 `/mcp`；v1.24.0 起 `/feed/` 要单独一段 `access_log off`，链接里带个人密钥，写法见仓库 `deploy/nginx.conf`）。容器只读、非 root（`1027:100`）
  - Hub 单独发布：镜像 `pm-assist:hub-d354eea`，代码由 `./app` 只读挂载（business 只用其中的 `.env`），状态在 `hub/`。2026-12-22 起 `app/` 里的 `auth_hub.py`、`config.py`、`hub_main.py`、`hub_oauth.py`、`hub_tokens.py` 是 v1.26.0（7c18013）的，由 `releases/auth-simplify-7c18013/hubstep.py hub-switch` 换上（`hub-rollback` 按备份换回），同日 12:53 其中的 `hub_oauth.py` 和另外两个 `hub_oauth_clients.py`、`hub_oauth_settings.py` 换成 v1.27.0（06696a6）的（`releases/chat-projects-06696a6/hubstep.py hub-switch`，`hub-rollback` 换回 7c18013 的），21:14 `hub_oauth_clients.py` 再换成 fe85e72 的（自助注册最多 20 个回调，Gemini 一次登记 6 个；`releases/gemini-dcr-fe85e72/hubfix.py rollback` 换回）；`hub_config.json` 有四个应用：chatlogger（`tokens: "hub"`）、wikilogger、minute-archivist（legacy）、pm-web（PM 助理网页，`tokens: "none"`，密钥与业务 `.env` 的 `HUB_CLIENT_SECRET` 一致）。部署与回退见 `HUB_API.md`「线上部署」
  - chatlog-mcp（chatlogger 归档的只读 MCP 服务）：目录 `/volume2/docker/chatlog-mcp`，代码和说明在 chatlogger 仓库 `AGENTS.md`；它接在 `pm-assist-local` 网络上，删这个网络前要先停它。2026-12-22 12:56 起镜像 `chatlog-mcp:0996ed5`（上一版 `dbeba0c`，回退在 `releases/chat-projects-06696a6` 执行 `python3 hubstep.py mcp-rollback`），认 PM 助理的个人密钥（用途「聊天记录只读」），经 `http://business:8000/api/keys/check` 核对；v1.27.0 起另每分钟经 `http://business:8000/api/chatlog/sync` 同步群的项目登记（compose 里的 `CHATLOG_PROJECTS_URL`，同一把服务密钥），群随项目开放的规则见「数据库结构」的 chatlog_groups / chatlog_links；服务密钥在 `key_check.env`（0600），与业务 `.env` 的 `KEY_CHECK_CLIENTS` 里 `chatlog-mcp:` 后面那段一致，改一处要两处一起改、两边都重建
  - `app/.env`：业务和 Hub 共用的环境变量，只读挂载为 `/app/.env`。含 FEISHU_*、OPENROUTER_API_KEY、ADMIN_OPEN_IDS、NOTIFY_OPEN_IDS、`INGEST_KEYS`、`INTAKE_STORE_DIR=/state/intake`、SESSION_SECRET、`HUB_URL`/`HUB_CLIENT_SECRET`（网页经 Hub 登录，v1.26.0 起取代 ADMIN_REDIRECT_URI）、`KEY_CHECK_CLIENTS`（给 chatlog-mcp 核对个人密钥）等
  - `business/`：业务的 `/state`（工作目录），含 `pm_assist.db`、每日备份 `backups/`、收件原件 `intake/`
  - `releases/<名称>-<提交>/`：每次发布的目录，含 `Dockerfile`、`app/`（相对上一镜像变化的文件）、`tests/`、`ship.py`、`live.py`、`check.log`、`switch.log`
  - `backups/`：发布前的数据库、compose 和 `.env` 备份
- 镜像：`pm-assist:<版本>-<提交>`，每版 `FROM` 上一版镜像，只复制变化的文件；离线构建（`--network=none`），新增 Python 依赖用固定哈希的 wheel 放进发布目录
- 公网：`https://pm.tmhcorps.cn` → Cloudflare → NAS 反向代理 → `127.0.0.1:18080` gateway
- 飞书 Webhook：`https://pm.tmhcorps.cn/webhook/feishu`；统一收件：`https://pm.tmhcorps.cn/api/ingest`
- 项目资料：每个 PM 开放一次自己的资料总目录，项目在 Web 后台选择其下子目录绑定。可绑定根目录清单在 `workspaces/roots.json`（只读挂载为 `/etc/pm-assist-workspaces`，2026-12-08 前在 `releases/file-read-b436e66/config`，留作回退）。当前开放 `/volume2/homes/duyingfang/work`，只读挂载到同路径（719、本田等都在其下）。新 PM 加入时，在 `roots.json` 和 compose 的 business volumes 各加一行其 work 目录（如 `/volume2/homes/tonghp/work`），再重建 business。发版用的 `ship.py` 自 `releases/wording-31b479c/ship.py` 起已按 work 根目录检查挂载（从 `roots.json` 读出各根目录，要求只读挂载到同路径，测试沙箱带同样的只读挂载），更早的模板仍断言单独的 719 挂载，不要再用。`releases/admin-scope-93ed8ce/ship.py` 起切换后等网关就绪最长 240 秒（原 55 秒，NAS 磁盘慢时冷启动要 1–2 分钟，见「已知坑」），`releases/schema-check-65ec44c/ship.py` 起迁移演练另比对表结构（`db.check_schema`，见「已知坑」），`releases/coldstart-ux-8465979/ship.py` 两者都有，并逐个比对镜像和发布包里的文件、在库副本上演练已打开「接入」的项目的接入卡；`releases/mcp-keys-f51a939/ship.py` 在此之上按 `manifest.json` 核对全部运行文件、离线装固定哈希的 wheel、演练数据迁移和回滚（`migrate.py down` 后旧镜像启动），切换失败自动撤回迁移再切回，另有 `python3 ship.py rollback`。带数据迁移的版本以 `releases/chat-projects-06696a6/ship.py` 为模板（在 mcp-keys 的基础上把库副本演练放在全量测试之前，`python3 ship.py dry` 只重跑演练；同目录 `chain.sh` 在 NAS 上等检查通过后按 Hub、业务、chatlog-mcp 的顺序一步步切换，前一步失败就停，不依赖操作人的电脑在线）；不带迁移的以 `releases/say-means-done-ec32a89/ship.py` 为模板（每条 docker 命令都有时限，切换前先停旧容器再备份，停完等状态更新，演练里用新旧两版各启动一遍库副本；镜像里带着 `evals/`，改了也要放进 `app/`，不然 `manifest.json` 对不上）；要带 wheel 或比对新旧镜像时参考 `releases/read-office-810f6f7/ship.py`（带一个固定哈希的 wheel；`python3 ship.py verify` 只重跑演练和测试，不重新构建）（核对 manifest、在库副本上演练、旧镜像回退演练，只换镜像；`compare` 用 `probe.py` 在新旧镜像上逐项比对没打开无感支持的项目；库副本演练假定三张跟踪表都是空的、只有 719 打开了无感支持，还写死了 2026-12-30 这一天，下次发版都要改；按项目改设置写成单独的脚本（如 `read_all.py`，带 `undo`），先在库副本上演练，切换后再执行同一份；切换后要求挂载与之前完全一致；并断言只有 719 有 `/workspace-write` 可写挂载，给别的项目加时要相应改）；要改 `.env` 的参考 `releases/auth-simplify-7c18013/ship.py`（按备份撤回），同目录的 `hubstep.py` 是 Hub、chatlogger、chatlog-mcp 的发布步骤，各带备份和失败回退

## AI 调用规范
**必须用 OpenRouter 兼容接口，不得使用 anthropic 包。**
```python
from openai import AsyncOpenAI
client = AsyncOpenAI(base_url=config.OPENROUTER_BASE_URL, api_key=config.OPENROUTER_API_KEY)
```
用户有自建代理 `router.tmhcorps.cn`，config.py 中 `OPENROUTER_BASE_URL` 已配置。

## Agent 设计原则（v1.8.0 起，改动工作区或工具循环前必读）
完整说明、问题实例和检查清单见 `docs/项目自动化/Agent开发原则与简化指导.md`。要点：
- 模型是用户的代理：用户有权看的，模型就能看（文件名、路径、正文均可交给模型，2026-11-30 用户已确认）。权限在工具执行处校验，不靠对模型隐瞒。
- 不用关键词正则判断自然语言意图；显式 `/workspace`、`/todo` 等命令保留确定性入口。
- 一个工具循环；所有工具结果回到模型，由模型给最终答复，服务端只追加来源路径。
- 会话历史就是记忆，不另建服务端选择状态机。
- 用预算（轮数、条数、字符、时长）控制，不用规则禁止；错误信息要让模型能自行修正。
- 校验放在边界只做一次；严格的版本校验留给写回审批。
- 单循环优先，子代理和独立复核要有触发条件。
- 质量靠回归问题集用真实模型回放，现场问题先改工具描述和返回结构，不要直接加分支。
- 必须守住：项目权限、路径安全、敏感排除、只读挂载（写入另走 `/workspace-write` 可写挂载，只有 `workspace_write.py` 用）、写入走审批（MCP 改文件也一样，用 `confirm`，2026-12-25 定；`direct` 不启用）、资料不是指令。
- 边界挂在工具运行时上（`agent.PRE_HOOKS` / `POST_HOOKS`、`offer`、`resolve_project`、`workspace.check_relative`），handler 只做业务；加工具只加一个 `@tool` handler。
- 写入类工具只生成提案（`mode="ask"`，确认卡片后才执行），并让 `Ctx.acted()` 为真（记进它看的某一项，或置 `ctx.changed`），不然答复会被当成空口说的退回去；绑定、解绑、模型开关不注册给模型。
- 形状固定的流程（洗盘、早报、状态汇报、对照汇总、写回审批）留在代码编排里，开放式问答才进统一循环。
- 预算按模型窗口计（`usage.prompt_tokens`，`model_context_tokens`），先压缩旧工具结果再停止。

## Agent 运行结构
- 入口：`main._agent_turn` → `ai_client.converse` → `agent.respond` → `agent.run_loop`。私聊、群聊、澄清卡回调、定时任务都走这里；后台任务和子代理走 `agent.run_task`（只读工具、独立上下文）。
- 身份：模型循环里管理员按 PM 取数，唯一转换点是 `agent.Ctx.__post_init__` 调用 `access.agent_identity`；MCP 入口（`mcp_server._caller`）同样先经 `access.agent_identity` 按本人项目的 PM 取数。对话、续跑、定时任务、MCP 和子代理用本人绑定项目；管理员用 `/workspace task|compare` 命令发起的后台任务用任务项目（`Ctx.scope_project`）。工具内重读用户走 `agent_tools._current_user`，历史回放 `agent.history_messages` 同样先转换。命令、卡片、Web 后台、收件分拣和洗盘/早报仍按真实角色，`access.py` 中的管理员分支服务这些入口。
- 未绑定项目：非管理员（以及模型循环里未绑定的管理员）解析为 `access.UNBOUND_PROJECT`（「默认」，2026-12-02 起是已关闭、不存数据的保留项目）。不能用空值代替，台账查询把空项目当作全部项目。`agent_tools.resolve_project` 对它返回 `not_bound`，系统提示写明未绑定；项目命令（`/schedule /risk /review /status /note /todo`）和项目类菜单回复先 `/start` 绑定；公司组织结构仍可用 `query_people` 查。「默认」不能 `/join`、不能重新开启、不参与分拣。
- `agent_tools.py` 注册文件工具（`list_directory`、`find_files`、`read_document`、`search_text`、`workspace_status`；打开了写入的项目有 `write_file`、`edit_file`、`delete_file`、`list_file_changes`，没打开的只有 `preview_edit`）、台账工具（`query_todos`、`query_facts`，经操作层查询，带 `scope` 参数：默认当前项目并告诉模型还有哪些项目没查，`all` 查全部有权限的项目）、会议工具（`find_meetings`、`read_meeting`）、人员工具（`query_people`）及交互工具（`look_through`（无感支持的项目，v1.38.0：带着已经记着的事看一批资料，见 `looking.py`）、`propose_ledger_changes`、`schedule_task`、`ask_user`、`update_plan`、`load_skill`、`delegate`、`start_background_task`）。会议工具供 PM 和管理员私聊使用。人员工具也向成员和绑定项目的群聊提供。
- 技能：`skills/*.md`（frontmatter 含 name、description、可选 roles），名称进系统提示，全文用 `load_skill`。
- 系统提示注入角色、规则、时间、可访问项目、预设假设和台账概况（`db.get_context_overview`）。PM 和管理员私聊还会注入本人可见的近期会议概况（`meetings.overview`）。人员详情由 `query_people` 按需查。`agent_context=full` 可恢复整份台账注入。
- 历史：`conversations` 的 `project`、`uses_files`、`trace` 列；`agent.history_messages` 按当前权限过滤并附工具轨迹；`conversation_summaries` 保存窗口外对话的摘要。回放时用户消息带北京时间的发送时间。
- 审计：`agent_traces`（不含正文），`/admin trace [轮数]` 查看；回放：`python -m evals.run`；分拣回放：`python -m evals.routing <备份库>`。
- 前台预算默认 30 轮、540 秒、450,000 工具结果字符，单轮 8 次调用。思考卡在工具轮更新进度，等待模型期间定期显示已用时间。轮数、时长或结果字符用尽时先交付部分答案，经提问人同意才带原消息及来源继续；上下文接近窗口时提示缩小范围。
- 详细说明、权限矩阵和可调参数见 `docs/项目自动化/Agent开发原则与简化指导.md`「v1.8.0 实现说明」。

## 运行参数注册表（settings.py，v1.9.4 起）
运行时可调的参数（存 `system_settings`）一律在**读它的模块**顶层声明一次，Web 后台「配置」页、类型与范围校验、默认值、修改记录都从声明来，新增参数不用改 `web_admin.py` 和 `admin.html`：
```python
PUSH_GAP = settings.define("candidate_push_gap_hours", group="待审建议", label="推送间隔", kind="float",
                           default=4, minimum=0.5, maximum=168, unit="小时", description="……")
gap = timedelta(hours=PUSH_GAP.get())   # 读出来已是 float
```
- 类型 `int` / `float` / `bool` / `choice`（`choices=((值, 名称), …)`）/ `text`（可带 `check=` 格式检查，如 `settings.hour_range`）/ `lines`（多行清单，每行一条，读出来是字符串元组，最多 20 行、每行 200 字，配置页用多行输入框）。声明有误（类型、默认值越界、同名不同义）在导入时就报错。分组顺序见 `settings.GROUP_ORDER`，新分组排在后面。
- 读取用 `X.get()`，不要再直接 `db.get_setting("键", "默认")`。库里的值类型不对时记一次日志并回落到默认值；数字越界照用（直接写库的测试和排障值），范围只在后台修改时检查。
- 写入：后台 `PATCH /admin/api/settings/{key}`（`settings.update`）校验后写库；`DELETE` 恢复默认（删掉这一行）；`GET /admin/api/settings/history` 看修改记录。`db.set_setting(key, value, actor=)` / `db.delete_setting` 在同一事务里写 `setting_changes`，飞书命令（如 `/admin review mode`）改的也有记录，修改人显示为「命令或系统」。接口只给库里仍是 active 的 super_admin（`web_admin.active_admin`）。
- 守护测试 `tests/test_settings.py`：代码里直接 `get_setting` / `set_setting` 的键必须已声明，字面默认值必须与声明一致。`main.py` 的洗盘模式、历史条数和轨迹保留天数已改走注册表（洗盘参数声明在 `reports.py`，其余在 `agent.py`）；`/admin review mode` 仍直接写库，修改记录里显示为「命令或系统」。
- 只放运行时可调、改错了不会泄密的参数；密钥、管理员名单留在 `.env`，提示词随版本走回放测试。各功能的后台缺口盘点与补齐顺序见 Claude 文档「pm-assist 后台可视化配置：盘点与补齐方案」（2026-12-09）。

## 服务管理规范
在 NAS 上（`ssh nas-cf`，`export PATH=/usr/local/bin:$PATH`，`cd /volume2/docker/pm-assist`）：
- 状态：`docker ps --format '{{.Names}} {{.Image}} {{.Status}}'`
- 日志：`docker logs --tail 200 -f pm-assist-business-1`
- 重启业务：`docker-compose -p pm-assist -f compose.yaml up -d --no-deps business`（只改 `.env` 时也用这条，容器重建后才读到新值）
- 发布新版本：
  1. 本地组装 `releases/<名称>-<提交>/`：`Dockerfile`（`FROM` 当前镜像 + `COPY app/ /app/`）、`app/`（`git diff --name-only <上一版提交> HEAD` 中的运行文件）、`tests/`（连同测试要读的 `hub_config.json.example`）、`ship.py`、`live.py`。导出文件用 `git -c core.autocrlf=false archive`（本机开了 autocrlf，直接 `git archive` 会得到 CRLF，见「已知坑」）。`ship.py` 以上一版为模板，改 `old`、`new` 镜像名；`live.py` 写本版上线后的只读检查。新增 Python 依赖：在 NAS 上用一次性容器 `pip download`（以当前镜像的 `pip freeze` 为约束），写 `requirements.lock`（sha256），本机另下一遍核对哈希
  2. 打包后用 `cat 包 | ssh nas-cf 'cat > …'` 在前台上传并核对 md5（`scp -O` 经隧道常卡住），解压到 `releases/`
  3. `nohup sh -c "python3 ship.py check > check.log 2>&1; echo \$? > check.status" &`：离线构建镜像并在隔离容器内跑全量测试，不碰生产。经 Cloudflare 的 SSH 长连接会断，长任务一律 `nohup` 后台运行再查状态文件
  4. 同样方式运行 `ship.py switch`：备份数据库、compose 和 `.env`，只切换 business，检查网关就绪和 `/api/ingest` 返回 401，在新容器内执行 `live.py`；任一步失败自动切回旧镜像
- 回退：把 `compose.yaml` 中 business 的镜像改回上一版（或用 `backups/<时间>-pre-*/compose.yaml`），再执行重启业务命令。带数据迁移的版本（1.13.0 起，`db.MIGRATIONS`）要先停 business、用新镜像执行 `python /app/migrate.py down <本版之后第一个迁移>`（加 `DB_JOURNAL_MODE=delete` 换回旧日志模式）再换镜像；回退到 1.12.0 直接在 `releases/mcp-keys-f51a939` 执行 `python3 ship.py rollback`（撤回 7 个迁移，`.env`、`hub_config.json`、`nginx.conf`、compose 按备份写回）
- 早报推送由 APScheduler 内置于 FastAPI 处理；所有主动推送经 notify.py 的发件箱

## 版本管理
- 版本号存于 `VERSION` 文件（当前工作区为 `1.42.1`），格式为 `major.feature.patch`
- 飞书发 `/version` 可查询当前运行版本
- 每次部署前修改 `VERSION`，本地 `git tag vX.Y.Z && git push --tags`，发布目录的 `app/` 中一并带上

## 开发工作流程
1. 本地修改代码 + 更新md（版本号、功能描述、已知坑、履历）
2. `git commit`（本地提交）
3. 按「服务管理规范」的发布步骤在 NAS 上 `ship.py check` → `ship.py switch`，飞书测试验证
4. 测试通过后 `git push` 推送到 GitHub

## 代码结构
```
pm-assist/
├── README.md        # 项目主说明文档（定位、架构、安装与部署说明）
├── CLAUDE.md        # 面向开发者的系统架构、接口规范与运维手册
├── PM手册.md        # 面向 PM 用户的操作手册（命令速查、使用场景说明，随功能更新同步维护）
├── CHANGELOG.md     # 版本部署记录（每次发版更新）
├── VERSION          # 版本号文件，格式 x.y.z
├── main.py          # FastAPI 主入口，Webhook 处理，命令表（各斜杠命令的 handler），卡片回调，_agent_turn 对话入口
├── commands.py      # 斜杠命令注册表：命令判定、权限与私聊检查、/help 生成、打错命令和子命令时的建议
├── access.py         # 启用用户与项目权限、资料可见范围
├── feeds.py          # 只读订阅：日程订阅（/feed/calendar.ics）和只读看板（/feed/board），个人密钥可放链接，数据经 feed.calendar / feed.board 操作
├── user_keys.py      # 个人密钥：用途登记表、只存哈希、认证与使用记录、key.* 操作、/key 命令、INGEST_KEYS 导入（docs/架构/个人密钥.md）
├── key_check.py      # 给别的服务核对个人密钥：POST /api/keys/check（KEY_CHECK_CLIENTS 认服务，SERVICES 登记能核对的用途，如 chatlog-mcp 的 chatlog.read；ENDPOINTS 登记哪个服务能调哪个接口，服务认证只在 require_service）
├── chatlog_links.py  # 飞书群归入项目（v1.27.0）：chatlog-mcp 每分钟 POST /api/chatlog/sync 上报群目录，答随项目开放的群；登记、移出、单独关闭（chatlog.* 操作，model=False，只给后台）；项目设置「对 AI 开放聊天记录」
├── intake.py         # 统一收件、处理器注册、原件托管、回执与 check CLI
├── intake_handlers.py # 服务与 CLI 共用的内置处理器导入入口
├── routing.py        # 规则与模型分拣（名称、参会人、模型）、卡片归属动作、给模型和待分拣卡的参会人线索
├── roster.py         # 项目人员画像：成员、台账负责人、历史资料里的人，按资料提到的人给项目打分（不认资料类型）
├── meetings.py       # pm-meeting/1 解析、索引重建、会议卡片和读取、行动项关联
├── people.py         # 人员与组织查询、姓名规范化与索引（normalize_name、NameIndex），组织结构改动（/admin org 命令和后台「组织」页共用）
├── agent.py         # Agent harness：工具循环、注册表、钩子、预算与压缩、计划、技能、历史、子代理
├── agent_tools.py   # Agent 工具 handler（文件、台账、建议卡、澄清、计划、技能、子代理、后台、定时）
├── claims.py        # 答复里说「记下了」「发了卡片」的认法（v1.41.1）：这一轮什么都没做却这么说的，`agent.run_loop` 退回去让它补交或改口一次，仍不改的 `chat.run` 在答复前写明什么都没改，并记进轨迹；认法对着真实模型的说法写，样本在 `tests/test_quiet_talk.py`，漏认的先补样本
├── agent_work.py    # 后台任务队列与推送、对照汇总与独立复核、定时任务
├── ops.py           # 操作层框架：@op 声明、Principal（调用人与入口）、查询范围、写入项目判断、op_log 审计（docs/架构/操作层.md）
├── ops_ledger.py    # 台账操作：todo.query/show/add/update、fact.query/show/add/update/delete，命令、对话、Web、卡片共用
├── ops_files.py     # 项目文件操作 file.*：列、查、搜、读（对话工具和 MCP 共用），写、改、移到回收目录、恢复（docs/架构/操作层.md 第 9 节）
├── file_changes.py  # 项目文件的改动记录：提交、确认卡、写入、备份、撤回、中断恢复；逐次确认和直接写入同一条路
├── workspace_write.py # 往 NAS 写文件的唯一一处：可写挂载核对、原子替换、移到回收目录
├── ledger.py        # 台账写入目标注册表（todo/fact/schedule）：AI 提议变更的唯一校验与写入路径
├── fact_kinds.py    # 事项的五类（v1.41.0）：类型、名字、说明、谁能查到只在这里写；给模型的归类说明；待办说到哪条事项（`board`、`link_from_text`）
├── candidates.py    # 温故知新待审队列：对话建议与会议行动项入队、统一审核卡、推送节奏、/inbox、过期
├── due_reminder.py  # 到期提醒（v1.31.0）：工作日早上每个 PM 一张卡，列逾期、今天和下一个工作日到期的待办，卡上可完成、改期、作废、撤回（不调模型）
├── quiet.py         # 无感支持（v1.32.0）的开关和判断：哪些项目、哪些人只收一条消息，按档案成熟度每天问几件，消息里不出现的内部用词 JARGON
├── briefing.py      # 定时消息（v1.32.0）：各功能用 register 交来想问的事（到期待办、未确认的新事、未归项目的会议、建档问题），排序、限量、合成一条；读资料、会议时看到已经记着的事有变化，当场发卡片问（push_now）；看完资料的那张卡（send_look）；按钮、撤回、对话里的提示；对话里记下的改动用平常说法画成卡（changes_card，v1.34.0）
├── autonomy.py      # 记忆自动更新（v1.39.0）：读到已经记着的事有变化时，按低、中、高三档决定直接改还是先问（`by_itself`，`candidates.queue` 调）；直接改的记在 `system:quiet` 名下
├── recheck.py       # 读完再对一遍（v1.42.0）：资料吸收读完整批后，新提的事和已有的记录、日期更晚的资料用一次调用对一对，重复的、过时的、原话里看不出来的收回（建议记为过期，原因写在 `error`）；直接改的等对完再改（`candidates.queue(hold=)`、`apply_quietly`）。只给无感支持的项目用
├── looking.py       # 带着记忆看资料（v1.38.0）：对话里让看一批（工具 look_through）或读过某份文件以后，排一次资料吸收，读完发卡片逐条问；不写台账。对话里只按文件名和时间数份数，打开文件都在后台（prepare）；一天看不完的分几天，先聊天笔记、后成批的目录
├── office.py        # Word、Excel、PowerPoint、PDF 里的文字（v1.37.0）：资料吸收和对话读文件共用，经 `workspace.extract_text`
├── activity.py      # 后台运行记录（v1.35.0）：把读资料、每周整理、发出的消息、自动记上的、自动归的会议拼成时间表，和看效果的几个数（后台「日志」页，只给管理员）；对话工具 recent_changes 用同一批记录
├── tracking.py      # 事情跟到底（v1.33.0）：无感支持的项目白天每 10 分钟看一遍文件名和时间、微信里发出的文件，对上没做完的事就提「可以关了」；决定白天何时读资料。聊天导出的格式认法在 `sources.CHAT_HEAD`，内容由资料吸收按消息日期读（v1.36.0）
├── sources.py       # 温故知新资料登记：读取器注册表（md/txt，无感支持的项目另有 Word、Excel、PowerPoint、PDF）、按章节指纹、每日扫描、/absorb（不调模型）
├── project_profile.py # 冷启动：项目档案栏目注册表（project_profile.define）、校验写入、按消费方和可见性生成注入文本、/profile
├── stakeholders.py  # 冷启动：项目干系人（project_people），角色清单可配置，影响力只给 PM 视角
├── projects.py      # 新建项目唯一入口 projects.create（四个入口共用）和 on_created 钩子；加入、退出项目 join / leave
├── onboarding.py    # 冷启动 P5b 引擎：清单项声明 step、就绪度、问答与撤销、停滞与挂起、推送、卡片、/onboarding
├── onboarding_steps.py # 首版清单项（项目和用户）的检查、提问和写入
├── bootstrap.py     # 冷启动 P5c 编排：挑资料 → 起草档案 → 补挑 → 基线，逐步等 PM 确认；自动吸收的前置条件与降级启动
├── bootstrap_draft.py # P5c 的提示、草稿合并、从会议认人认例会、基线取舍规则
├── bootstrap_cards.py # P5c 的表单卡和提交处理
├── handover.py      # 冷启动 P5d：/handover 交接（成员、资料作者、定时任务一个事务）、交接简报
├── coverage.py      # 冷启动 P5f 查漏：台账可能缺什么（只查库），coverage.check 登记一个侧面；接入卡、接入评估、查漏提示共用
├── adoption.py      # 冷启动 P5e：已有项目接入，评估分类（不调模型）、从台账起草、台账体检、批次和撤回（默认关闭）
├── adoption_cards.py # P5e 的接入卡、台账体检卡和提交处理
├── trust.py         # 冷启动 P5d「渐进信任」：新项目资料吸收的试用期（按样本结束，小结卡由 PM 决定）和之后按表现建议放手或收回一档（trust.capability 登记），同一套样本和门槛
├── templates.py     # 项目类型模板（templates/projects/*.yaml）和阶段规则（templates/phases.yaml）的读取、校验，发布时必须带上
├── gates.py         # 从资料提取的建议送审前的门槛（重要性、引文），gates.register 登记
├── reconcile.py     # 对账：判断新增是不是已有的重复，唯一一处；所有入队、洗盘、吸收、对话工具都经过它（洗盘.md 第 7 节）
├── similarity.py    # 标题相似度（不调模型）和判断重复的共同口径（alike / closest / groups，阈值 reconcile_same / reconcile_near 在这里声明）
├── absorb.py        # 温故知新 2b 知新：吸收前确认卡、带着记忆读改动段落、旧不盖新、冲突回源、台账缺口、用量上限
├── workspace.py     # 项目工作区配置、路径边界、敏感排除、查找/读取/检索、/workspace 命令
├── ai_client.py     # 角色文本与模型参数、converse 入口 + 洗盘和状态汇报的模型调用 + 分解(decompose_risk)
├── reports.py       # 洗盘和状态汇报：输入、运行记录 project_reports、改动进待审建议（docs/项目自动化/洗盘.md）
├── migrate.py       # 表结构迁移的列表和回退（python migrate.py list | down <名字>）
├── mcp_server.py    # MCP 入口：操作登记表自动变成工具，Hub 令牌或个人密钥（用途 mcp.read / mcp.write）鉴权，挂在业务进程的 /mcp（MCP_PUBLIC_URL 不配不开）
├── notify.py        # 发件箱：所有主动推送先记 outbox 再按渠道发，失败退避重试；网页通知列表（notice.list/read）
├── accounts.py      # 账号：编号和登录方式分开；飞书是一种绑定（user_identities），中性账号 u_…、登录名+口令、一次性设置链接
├── web_auth.py      # 网页登录和会话（/admin 与 /app 共用）：经 Hub 登录（pm-web 应用，先静默问 Hub）、登录名口令、设置口令链接、绑定飞书；pm_session 默认 30 天顺延（web_session_days）
├── web_app.py       # 成员网页端 /app（不依赖飞书）：对话、按钮、通知；页面 static/app.html
├── chat.py          # 渠道无关的一轮对话：Agent 循环、历史、待审建议、追问、继续查；飞书（main._agent_turn）和网页共用
├── actions.py       # 卡片按钮动作分发表（按 action 前缀交给模块）；飞书回调和网页动作接口共用
├── hub_resource.py  # 受保护资源一侧：用 Hub 的 JWKS 核对访问令牌（MCP 用，以后 Web 聊天、App 接口共用）
├── skills/          # 按需加载的工作方法（Markdown）
├── evals/           # 真实模型回放题集、脱敏样本和运行器（python -m evals.run）；分拣回放（python -m evals.routing 备份库）；冷启动回放（python -m evals.coldstart [--slow] [--fill]）；已有项目分类（python -m evals.adoption 备份库，不调模型）
├── views.py         # 渠道无关的卡片（视图）：业务模块描述卡上有什么，飞书（feishu.render）和网页各自画；发件箱存视图
├── wording.py       # 卡片和通知共用的用词：事项类型、优先级、字段名、待审建议每行文字
├── feishu.py        # 飞书 API（render 画视图，发送和更新卡片都直接收视图）：send_reply（会话）/send_reply_to_user（私聊，失败会抛，主动推送经 notify）、所有卡片 builder、卡片响应格式
├── db.py            # SQLite CRUD：四层数据（assumptions/org_units/facts/todos）+ 用户/项目 + 历史/审计/定时任务
├── web_admin.py     # Web 管理后台 REST API（FastAPI Router，挂载于 /admin）
├── settings.py      # 运行参数注册表：各模块 settings.define 声明设置项，后台配置页、校验和修改记录都从声明来
├── config.py        # 环境变量加载（从 .env 读取）
├── static/
│   └── admin.html   # Web 管理后台单页 UI（纯 HTML/CSS/JS，无外部依赖）
├── deploy/
│   ├── nginx.conf        # nginx 站点配置模板
│   ├── pm-assist.service # systemd 用户服务文件（已部署到 ~/.config/systemd/user/）
│   ├── setup.sh          # 一键部署脚本
│   └── start.sh          # 启动脚本
├── backups/         # DB 每日自动备份（03:00 执行，保留最近 7 份，服务器上）
├── logs/app.log     # 运行日志（服务器上）
└── data/intake/   # 统一收件原件托管区（INTAKE_STORE_DIR 可改写）
```

## 数据库结构

### Layer 0：预设假设 `assumptions` 表

部门公认的背景知识，每次 AI 对话**自动注入**，无需用户提及。v1.16.0 起只用 dept、global、client 三种范围（client 不注入）；项目范围的预设迁成项目档案的「项目背景」栏（迁移 `project_background`），预设页和 `/admin assumption` 不再接受 project 范围（`project_profile.BACKGROUND_MOVED`）。

```
id          INTEGER PRIMARY KEY
scope       TEXT    -- global|dept|project|client
scope_ref   TEXT    -- 当 scope=project/client 时填项目名或客户名
title       TEXT
body        TEXT
confidence  TEXT    -- universal（铁律）| common（通常）| assumed（推测）
source      TEXT    -- seed|manual
active      INTEGER -- 1=启用, 0=归档
created_at / updated_at
```

### Layer 1：组织结构 `org_units` 表

```
id          INTEGER PRIMARY KEY
type        TEXT    -- company（单位）|dept（部门）|team（团队）|role（岗位）|person（人员）
name        TEXT
parent_id   INTEGER -- 所属节点 ID，NULL 表示顶层
manager_id  INTEGER -- 仅人员：上级（另一个人员的 id），可跨部门、跨单位（v1.9.2）
feishu_id   TEXT    -- 飞书 open_id 或 group_id（可选）
attributes  TEXT    -- JSON：aliases（别名）、role（职务）等
active      INTEGER -- 1=启用, 0=停用
created_at  TEXT
```

一棵树：**单位 → 部门（可多层，不强制）→ 人员**，人员也可直接挂单位。人的单位和部门顺着 `parent_id` 往上推导（`people.Org.placement`），不另存字段；人员只能是叶子。汇报线只看 `manager_id`，与树无关；`people` 设置时拒绝自己或成环。`team`、`role` 是早期的分组类型，照常可用；`client_org` 在 v1.9.2 的 `init_db` 中并入 `company`。

`type=person` 由系统自动写入：飞书消息中 @某人 时，open_id ↔ 姓名自动缓存至此表，`parent_id` 为空，在 `/admin org list` 中列为「未归属」，用 `move` 或 `add 人员 同名 所属` 挂进树里（后者不会新建重复人员），或在后台「组织」页拖到单位或部门上。

### Layer 2：项目事项 `facts` 表

```
id          INTEGER PRIMARY KEY
type        TEXT    -- 五类之一（见下）
title       TEXT
body        TEXT    -- AI追加更新时末尾追加"[日期 更新] 内容"保留历史
status      TEXT    -- active（默认）| resolved | archived
priority    TEXT    -- high|medium|low
owner       TEXT
due_date    TEXT
project     TEXT    -- 默认 yadi
source      TEXT    -- seed|manual|ai
last_verified_at TEXT -- 被资料印证的时间（2b，UTC；印证不改 updated_at）
created_at / updated_at
```

**五类**（v1.41.0，`fact_kinds.KINDS`，名字、说明、归哪几组只在那里写）：

| type | 名称 | 放什么 | 成员和群聊能查 |
|------|------|--------|------|
| risk | 风险问题 | 可能出事的、已经出事的、卡住的 | 否 |
| dependency | 依赖 | 等别人给资料、接口或答复 | 否 |
| milestone | 里程碑 | 关键节点 | 是 |
| decision | 决策 | 几个做法里选定的，以后可能会改 | 否 |
| knowledge | 项目知识 | 谁负责什么、范围、流程这类固定情况 | 是 |

`fact_kinds.RISKS`（risk、dependency）是要盯着、能关闭、能拆成待办的，`/risk` 列的就是这两种（`fact.query` 的 `kind=risk`）。人在项目里的角色记在干系人 `project_people`，单位、部门和人员在 `org_units`，都不记成事项。原来的 issue、blocker、process、team、client、org 由迁移 `five_kinds` 换掉，写入时不再接受；迁移前的样子留在 `migration_backups`，撤回时用。

**AI 上下文时间信息**：`fmt_risks` / `fmt_schedule` / `fmt_generic` 均输出 `记录:YYYY-MM-DD`，有更新时追加 `更新:YYYY-MM-DD`，AI 可据此判断信息时效性。

### Layer 3：待办事项 `todos` 表

```
id              INTEGER PRIMARY KEY
title           TEXT    NOT NULL
body            TEXT    -- 执行说明或备注
status          TEXT    -- open | done | cancelled
priority        TEXT    -- high | medium | low
owner           TEXT
due_date        TEXT
project         TEXT    -- 默认 yadi
source_fact_id  INTEGER -- 为哪条事项做的（FK facts.id，可为空；多数是风险，也可以是决策、项目知识）
plan_id         INTEGER -- 挂到哪个里程碑（FK facts.id type=milestone，可为空）
source          TEXT    -- manual | ai
last_verified_at TEXT    -- 被资料印证的时间（2b，UTC；印证不改 updated_at）
created_at / updated_at
```

**关联关系**：`source_fact_id` → 追溯源头风险；`plan_id` → 挂载到一级里程碑；两者均为空 → 独立待办。后台「项目记忆」页对两者都空的，再看标题和备注里写到的事项编号（`fact_kinds.board`），只用来显示，不写回。

**AI 上下文**：注入未完成 todo（最多30条）+ 近14天已完成（最多10条），均带时间和追溯信息。

### 用户与项目表

**users**
```
open_id / name / role(super_admin|pm|member) / project / status(pending|active|rejected|inactive)
```
`project` 是当前项目（命令、菜单、私聊对话的默认项目）。

**user_projects**（一人多项目）
```
open_id / project / created_at，主键 (open_id, project)
```
除当前项目外另外加入的项目，角色与 `users.role` 相同。`access.projects_of(user)` 返回「当前项目 + 另外加入的项目」，所有项目权限都从这里取；`db.list_users(project=X)` 同时包含另外加入 X 的人。`/project 项目名` 在已加入的项目间切换当前项目（原当前项目保留为另外加入的项目）。

**projects**
```
name / description / aliases（逗号分隔）/ created_by / active / updated_at
```
默认种入「雅迪」项目，以及已关闭的保留项目「默认」（只占住名称）；`init_db()` 自动处理 updated_at 列升级（幂等，旧库加常量默认值后用 created_at 回填）。

### 其他表

**meetings**：一场合并后的会议卡片。`id / project / title / start / end / day / category / visibility / uploader / participants(JSON) / summary / transcript_source_id / status(active|unassigned|archived) / missing / inferred / warnings / routed_by / routing_reason / routing_history / created_at / updated_at`。`M{id}` 是对外编号；`transcript_source_id` 指向卡片优先使用的逐字稿，其他来源行仍保留；`routing_history` 保留模型、人工卡片和 `/meeting move` 的历次分拣；条目可带 `detail`（v1.10.0：参会人打分的各项目得分、专属人员、线索，`shadow` 模式标 `shadow: true`；模型那次记下所给线索），不另加列。

**meeting_sources**：一份来源原件。`id / meeting_id / channel / producer / artifact / minute_url / minute_token / audio_sha256 / content_sha256 / location / path / uploader / version / superseded_by / received_at / report(JSON)`。同渠道同 token 新版用 `superseded_by` 替代旧版派生索引，旧行和旧原件不删除。

**meeting_items**：派生的决议/行动项。`id / meeting_id / source_id / kind(decision|action) / owner / due / done / text / todo_id`。

**meeting_lines**：各有效逐字稿来源的逐行索引。`source_id / seq / ts / speaker / name / text`，联合主键为 `(source_id, seq)`；卡片计数按 `meetings.transcript_source_id` 的优先来源计算。

会议索引：`meetings(project, day)`、`meeting_items(owner)`、`meeting_lines(source_id, seq)`；另有来源哈希、token、音频哈希和 meeting_id 索引用于去重与重建。

**conversations**：`id / chat_id / session_id / role(user|assistant) / content / project / uses_files / trace / created_at`，按 chat_id 隔离；`/clear` 只结束会话，不删除（`/history delete` 才删）。`project` 记录消息涉及的项目（多项目逗号分隔），`uses_files` 标记用过项目文件，`trace` 是工具轨迹附注（不含正文）；加载历史时按当前权限过滤。

**conversation_summaries**：旧版整聊天的窗口摘要，v1.16.0 起不再读写（迁移 `chat_sessions` 把它搬进 `session_summaries`，撤回时清空）。

**chat_sessions**：`id / chat_id / started_at / last_at（UTC）/ ended_at / end_reason(idle|clear|rebind|legacy) / status(open|ended|summarized|failed) / title / summary / projects / uses_files / attempts`。每个聊天同时最多一个 open 会话；空闲超过 `session_idle_hours` 或 `/clear`、群换绑时结束；每 30 分钟 `ai_client.summarize_sessions` 给结束的会话写标题和摘要（三次失败标 failed）。会话编号对外写 `S{id}`。逻辑在 `sessions.py`（可见性、项目通道、`conversation.*` 操作），SQL 在 db。

**session_summaries**：`session_id / lane / summary / upto_id / projects / uses_files / updated_at`，当前会话窗口外消息的折叠摘要，按项目通道（lane：项目名；未绑定为空；迁移来的混合摘要为 `*`）分开存。

**memories**：`id / open_id / project（空=跨项目）/ type(preference|correction|context) / content / reason / source（S会话#消息）/ status(active|superseded|deleted) / superseded_by / created_at / updated_at / last_used_at / use_count`。个人记忆，只有本人能写（`memory.*` 操作：对话里的 `remember`、`forget`，`/memory`，Web `/api/me/memories`）；`memory.prompt_section` 注入系统提示（20 条、2,000 字，群聊不带 context）。

**agent_traces**：`turn_id / chat_id / open_id / project / depth / round / tool / call_id / args / status / result_chars / duration_ms / prompt_tokens`，每次工具调用一行，每轮对话一行 `tool='__turn__'` 汇总；不含正文，默认保留 30 天。

**agent_continuations**：`id / chat_id / chat_type / open_id / project / messages(JSON) / context(JSON) / attempt / status(pending|running|done|expired|declined) / created_at(UTC)`。暂存供模型续跑的消息和工具结果及来源、计划、权限范围。提问人可在 30 分钟内认领，条件更新保证只认领一次。处理、主动结束和失效时清空快照，每天备份前删除超过 30 分钟的记录。`/clear` 同时使该会话的待处理快照失效。

**op_log**：`id / op / via(command|agent|web|card|mcp) / actor / project / target / args / created_at`，操作层每次写入一行（v1.14.0），只增不删。

**agent_schedules**：`chat_id / open_id / project / prompt / rule / next_run / status / last_run / runs`，确认后的定时任务。

**due_reminders**（v1.31.0）：`id / open_id / day / items（JSON：[{id, due, mine}]，发卡时列了哪些和当时的截止日期）/ older（逾期太久只报条数的）/ changes（JSON：{待办编号: {field, old, new}}，卡上改过什么，撤回用）/ created_at`，每人每天一行（`UNIQUE(open_id, day)`），当天没有要提的也记一行（items 为空），之后不再查。

**briefings**（v1.32.0）：`id / open_id / day / slot(am|pm) / items（JSON：[{kind, id, key, …}]，key 相同算同一件事）/ more（没列出来的到期待办件数）/ changes（JSON：{第几件: {field, old, new}}，撤回用）/ created_at（北京时间）`，每人每天每个时段一行（`UNIQUE(open_id, day, slot)`），没有要说的也记一行。当场问的那条 slot 是 `now` 加时分（v1.33.0），看完资料的是 `look` 加 `absorb_runs` 编号（v1.38.0）；items 里 `kind=says` 的只是一段说明，不用点；带 `told` 的是系统自己改好、告诉一声的（v1.39.0），都不算问人的件数（`briefing.asks`）。问过几次、早上问过没有都从这里往回看 60 天。

**workspace_files**（v1.33.0）：`project / path / size / mtime / seen_at（北京时间，这个版本第一次被看到的时间；首次登记时已有的留空，按 mtime 算）`，无感支持项目里所有类型文件的登记，只有名字和时间。换了位置的文件沿用原来的时间；一次少了三成以上当作目录临时读不到，不删登记。

**clues**（v1.33.0）：`id / project / target_type / target_id / ref（文件路径，或「聊天导出#时间#文件名」）/ at / detail(JSON) / verdict(sent|got|done|draft 已提出来问；waiting 成稿等静置；no 不相干；extra 同一件事已经在问；gone 文件或事情没了) / candidate_id / created_at`，一件事和一处线索只判断一次。**track_state**：`project / checked_at / seconds / files / day / calls`，上次看工作区的时间、耗时和今天用掉的判断次数。

**file_changes**（v1.28.0）：`id（W12）/ project / directory / path / action(create|write|delete|restore) / status(pending|applying|applied|rejected|expired|failed) / before_version / after_version / before_data（改前内容，zlib，默认留 90 天）/ after_data（待写内容，写完清掉）/ diff / reason / restores / requested_by / via / mode / decided_by / error / created_at / finished_at`，AI（MCP 和对话）改项目文件的每一次。

**project_workspaces**：`project_id / node / root_alias / model_read / excludes / owner / absorb_skips / write_mode(off|confirm|direct，v1.28.0) / updated_at`，每个项目唯一生效的工作区配置。`owner` 为资料作者 open_id（资料里的「我」按此人理解，空则取项目唯一的 PM 或管理员，否则不认定），`absorb_skips` 为不吸收清单（JSON 模式列表，规则同 `excludes`，对话里仍可读）。

**workspace_jobs**：后台任务（含父子依赖、租约、`notified` 推送标记）。`workspace_selections` 自 v1.8.0 起不再读写，保留供回退。

**pending_notes**（TTL 30 分钟，`pending_ttl`）：`chat_id(PRIMARY KEY) / items_json / created_at`。v1.13.0 起只存 AI 追问（澄清问题）；洗盘建议改走待审建议。

**project_reports**（v1.13.0）：洗盘和状态汇报的运行记录，字段和迁移见 `docs/项目自动化/洗盘.md`。旧的 `facts.type=report/morning_status` 由迁移搬来后删除。

**schema_migrations**（v1.13.0）：`name / applied_at`。`init_db` 执行 `db.MIGRATIONS` 里没做过的迁移；每个迁移有 down，`python migrate.py down <名字>` 回退。

**processed_events**：`event_id(PRIMARY KEY) / created_at`，飞书事件去重。

**system_settings**：`key / value / updated_at`，当前使用项：`nightly_review_mode`（`report_only` 默认 | `direct_cleanup`）；`ai_model`、`chat_max_tokens`、`chat_timeout`、`max_history`；v1.8.0 新增 `agent_max_rounds`、`agent_calls_per_round`、`agent_seconds`、`model_context_tokens`、`agent_result_chars`、`agent_context`（overview | full）、`workspace_model_read_default`、`agent_trace_days`；v1.8.1 新增 `intake_receipt`（默认 `1`，设 `0` 关闭登记回执）。v1.9.4 起每个键都由读它的模块用 `settings.define` 声明（1.9.5 加「资料吸收」组 9 项后共 34 项，1.9.7 加提取范围 3 项后共 37 项，1.10.0 加称谓 1 项和按参会人分拣 5 项后共 43 项，以注册表为准，见「运行参数注册表」），后台「配置」页全部可改。

**setting_changes**（v1.9.4）：`id / key / old_value / new_value / actor(open_id，飞书命令或系统写入为空) / created_at(UTC)`，运行参数的修改记录；`old_value` / `new_value` 为 NULL 表示当时库里没有这一行，即默认值。由 `db.set_setting` / `db.delete_setting` 在同一事务里写，只追加。

v1.8.2 前台预算默认值为 `agent_max_rounds=30`、`agent_calls_per_round=8`、`agent_seconds=540`、`agent_result_chars=450000`。`model_context_tokens` 仍按模型窗口配置，缺省 128000。显式设置优先。飞书入口的外层超时取实际 `agent_seconds + 30`，每次同意继续时重新读取预算。

**candidates**（无感支持的项目：带出处的「可以关了」指纹加上依据，同一件事一次只等一个回答，答过「还没完」有新依据才再问；对已有条目的改动按 `autonomy.by_itself` 决定要不要由 `system:quiet` 直接入库（v1.39.0），直接改的 `pushed_at` 是告诉人的时间。温故知新待审队列，规格见 `docs/项目自动化/温故知新.md` 第 4 节）：`id(内部 C 编号，卡片不显示) / project / origin(chat|meeting) / origin_ref(chat_id 或 M 编号) / op(add|update) / target_type(todo|fact|schedule) / target_id / payload(JSON，ledger 校验后的建议) / reason / fingerprint / status(pending|approved|ignored|expired|failed|reverted) / requested_by / batch(对话卡批次，后台来源为空) / pushed_at / reviewer / reviewed_at / error / created_at / updated_at`，时间列 UTC。`(project, fingerprint, batch)` 唯一：后台来源同一指纹任何状态都不再入队，对话卡只合并仍待审的同一变更。会议行动项指纹用会议号 + 负责人 + 截止 + 正文（`meeting_items.id` 重建索引会变）。设置项：`candidate_push_gap_hours`（默认 4）、`candidate_quiet_hours`（默认 `21-8`）、`candidate_ttl_days`（默认 30）、`candidate_chat_direct`（按项目，默认 `off`；`new_todo` 时 PM 私聊里亲口要加的新待办由本人直接入库，卡片上可撤回；打开了无感支持的项目不看这一项，见 `candidates.direct_changes`）。无感支持的项目里，还没确认的事换了一天、换了一处又被提到时，`payload.again` 记下是哪天哪里（`reconcile.note_again`），`payload.seen_at` 是记下的时间，有效期从它重新算。

**source_items**（温故知新资料登记，规格见 `docs/项目自动化/温故知新.md` 第 10 节）：`id / project / kind(file，以后 meeting|intake|chat 共用) / ref(工作区相对路径) / author(open_id) / size / mtime / hash(sha256) / segments(JSON [[指纹12位, 有效字数], …]) / source_date(资料日期) / status(active|deleted|excluded|skipped|error) / error / absorbed_hash / absorbed_segments / absorbed_at / extractor_version / first_seen_at / changed_at / scanned_at`，时间列 UTC。`(project, kind, ref)` 唯一。待吸收 = `status=active` 且有段落指纹不在 `absorbed_segments` 中，没有单独状态；`absorbed_*` 由 2b 吸收后写入。

**source_scans**：`id / project / started_at / finished_at / seen / added / changed / removed / changed_chars / complete / note / triggered_by(schedule 或 open_id)`，每次扫描一行，`/absorb` 用它统计最近 7 天每天的改动量。设置项：`source_scan_seconds`（默认 120）、`source_scan_entries`（默认 200000），超出时本次不完整，不标删除。

**absorb_runs**（温故知新 2b 资料吸收，规格见 `docs/项目自动化/温故知新.md` 10.5–10.9）：`id / project / status(pending|queued|later|running|done|declined|expired|failed；later 是次数用完、第二天免打扰过后接着读的) / look(JSON，v1.38.0，有人让看的那次：ask 看完要不要回报、seen 早就看过的、cannot 读不出字的；其他为空) / refs(JSON 计划的文件) / planned_files / planned_chars / include_history / requested_by(/absorb run 的人) / decided_by / message_id(确认卡，完成后原地更新) / day(北京时间，额度按它累计) / pushed_at / decided_at / started_at / finished_at / calls / chars / prompt_tokens / completion_tokens / files_done / deferred / proposed / confirmed / conflicts / dropped / error / created_at`，时间列 UTC。每次吸收一行；今日用量 = 当天各行 `calls`、`chars` 之和，每次模型调用后立即写入。设置项（后台「资料吸收」组）：`absorb_mode`（confirm 默认 | auto | off）、`absorb_settle_hours`（2）、`absorb_batch_chars`（20000）、`absorb_daily_calls`（10）、`absorb_daily_chars`（200000）、`absorb_memory_chars`（12000）、`absorb_max_tokens`（8000）、`absorb_timeout`（180）、`absorb_recent_days`（30，首次建档天数，声明在 `sources.py`）、`absorb_extract_include` / `absorb_extract_exclude`（提取范围：该提的、不该提的，`lines` 类型）、`absorb_max_changes`（8，每次最多提几条，印证不算）。

**project_profiles / project_profile_changes**（冷启动 P5a）：项目档案按栏目存，`(project, key)` 主键，`value` 为 JSON，带 `source / source_ref / confirmed_by / updated_at`；每次改动在 `project_profile_changes` 留一行。栏目由 `project_profile.define` 声明，见 `docs/项目自动化/冷启动.md`。

**project_people**（冷启动 P5a）：`project / person_id（org_units 人员）/ role / side / duty / influence / active / source / source_ref`，`(project, person_id, role)` 唯一。角色可选值是设置项 `project_person_roles`。项目和单位、部门之间没有关联表：`stakeholders.units` 从干系人和项目成员在人员树里的归属推出参与单位（2026-12-16 定）。

**onboarding_marks**（冷启动 P5b）：`subject_kind(project|user) / subject / step / state / until / note / count / actor / created_at / updated_at`，主键 `(subject_kind, subject, step)`，时间列 UTC。人对清单项的处理（skipped | later | na）和 `~` 开头的系统记号（`~enrolled`、`~suspend`、`~paused` 和 `~degraded` 的时段、`~help`（请管理员处理）、`~trial`、`~trust:能力`、`~handover:项目`；全局能力的 subject_kind 为 `system`）；清单项完成与否每次查数据算，不存。

**assistant_questions**（冷启动 P5b）：`id（对外 Q 编号）/ subject_kind / subject / step / key / text / kind(choice|short|open) / options / reason / status(pending|asked|answered|skipped|expired) / asked_at / answered_at / answer(JSON：value、text、undo、pending) / answered_by / created_at`，时间列 UTC。同一对象同一 key 只有一道未答题（部分唯一索引）。

**bootstrap_runs**（冷启动 P5c）：`id（对外 B 编号）/ project / phase(adopt|pick|draft|refresh|baseline) / status(queued|running|waiting|done|declined|failed) / docs(JSON 挑中的资料) / results(JSON 各阶段每份资料读出的内容，重启后接着读) / usage(JSON 按北京日期的调用量) / requested_by / decided_by / decided_at / picked_at / baseline_at（日常吸收的起点）/ notified / error / created_at / updated_at`，时间列 UTC。草稿和基线条目本身是 `candidates`（origin `draft` / `baseline`，P5e 另有 `adopt`（接入卡上的草稿）和 `checkup`（台账体检），origin_ref `B编号`）。已有项目接入的那次在 `results.assessment` 里存当时的评估；管理员改过的类型存在 `onboarding_marks` 的 `~adopt_kind`。

**project_settings**（冷启动 P5a）：`project / key / value`，`settings.define(per_project=True)` 的项目覆盖值；修改记录写 `setting_changes`（新增 `project` 列，全局为空串）。读取 `X.get(project=)`：项目值 → 全局值 → 默认值。

**chat_bindings**：`chat_id(PRIMARY KEY) / project / created_at`，群聊 ID 与项目的绑定映射（`/admin project bind` 命令写入）。

**chatlog_groups / chatlog_links**（v1.27.0，迁移 `chatlog_links`，见 `chatlog_links.py`）：和上面机器人所在群的绑定无关，是 chatlogger 归档的飞书群。`chatlog_groups`：`channel / chat_id`（主键）`/ name / status / owners`（在 chatlogger 里配置了这个群的人的飞书 open_id，JSON）`/ last_ts / message_count / local`（chatlog-mcp 服务器上的本地开关，只显示）`/ present / reported_at`（UTC）`/ ai_off / ai_off_by / ai_off_at`（群级单独关闭，上报不动它）。`chatlog_links`：`channel / chat_id / project / created_by / created_at`，主键三列，一个群可以属于几个项目。随项目开放 = 群没单独关闭，且登记到的项目里有启用的、打开了「对 AI 开放聊天记录」（`chatlog_ai_open`）的；chatlog-mcp 再叠加本地开关（本地开永远开、本地关永远关）。

**user_chat_ids**：`open_id / chat_id`（联合唯一）`/ chat_type`（p2p | group，旧行为空，下次收到消息时补上），用户与会话的多对多关系；`db.private_chat(open_id)` 取此人的私聊。每次收到消息自动写入，供 Web 管理后台统计每用户的会话数和消息数。

`init_db()` 自动创建全部表和索引（幂等），含 facts/todos/conversations/processed_events 四个查询索引。

## 关键函数（db.py）

**统一收件与会议接入**：
- `meetings.parse(text)` → 解析校验不读取台账和飞书配置；空值如实进 `missing`，正文坏行保守登记并给章节/行号告警。
- `intake.receive(...)` → 读取 YAML 的 `schema`，交给注册的处理器。会议处理器调用规则分拣，托管原件后登记来源、去重合并并重算索引。`project` 按上传人权限校验，已完成分拣的关联会议保留原归属，私人会议按上传人隔离。并入时若已有有效原件无法读取或校验失败，本次入库回滚并清理新原件。
- `routing.route(input, uploader)` → 规则分拣：已关联沿用 → 私人 → 调用方指定 → 名称/别名唯一命中 → 参会人匹配 → 交给模型。参会人匹配（v1.10.0，`_people_route`）用 `RoutingInput.people`（`people.PersonMention`；会议取参会人、具名说话人、行动项负责人，`meetings.person_mentions`），由 `roster.build(上传人可归入的项目).score()` 打分：项目成员 1.0、台账负责人 0.6、近 `routing_people_lookback_days` 天该项目资料里出现过（0.4 起每多一份加 0.2，最多 1.0；模型或参会人规则归入的按一半计），再除以此人有关的项目数；上传人本人不计，同名和「吕总」这类称谓只在唯一候选有关联时计入。`routing_people_mode`：`off` 不看人；`shadow`（默认）只把打分写进分拣历史的 `detail.people`；`hint` 另把参会人和线索交给模型；`on` 在第一名不低于 `routing_people_min_score`、是第二名的 `routing_people_margin` 倍、专属人员不少于 `routing_people_min_people` 时直接归入（`participants`）。用无感支持的人传来的资料，只要不是 `off` 都按 `on`（`routing.people_mode(uploader)`，v1.34.0）；归好的不发回执，在下一条定时消息末尾说一句（`briefing._filed`）。名称唯一命中仍按名称归，参会人更像别的项目时只告警；名称命中多个项目时只在命中的项目里比。权重是 `roster.py` 顶部的具名常量；历史资料由各资料类型 `roster.register_source` 登记。
- `routing.people_view(input, scope, uploader)` → 模型输入和待分拣卡共用：资料里的人（姓名、角色、所属方、已登记/未登记，最多 20 人、姓名截到 32 字），以及 `hint` / `on` 模式下前 3 个项目的线索；不含 open_id、职务、人员树，不含其他资料的标题或正文。
- `routing.classify_with_model(input, projects, view=)` → 用 OpenRouter 兼容的 `openai.AsyncOpenAI`，限时 60 秒。高把握且命中启用项目时写 `model`，其余情况写 `manual` 并由 `intake` 发待分拣卡。提示要求资料不属于给出的项目、或与工作无关时返回空项目转人工，不要硬选。`hint` / `on` 模式下 `item` 另带 `people`、`people_hints` 并追加一句提示（线索可能不完整、姓名同样不可信），模型那次的分拣历史记下所给线索；`off` / `shadow` 下输入和提示与 1.9.8 相同。处理器写回时校验资料仍待分拣。`routing.CORRECTABLE`（`model`、`participants`）决定回执是否附 `/meeting move` 改正命令。
- `meetings.reindex()` → 依据原件重建卡片、条目和逐字稿行，保留分拣历史和匹配条目的 `todo_id`。有效原件无法读取或校验失败时，保留该会议的现有索引并报告会议编号、来源编号和原因。
- `meetings.card(id)` → 会议详情、回执和待分拣卡共用的序列化数据。`find` 用精简卡片，`read` 按章节读取并支持分页。通用报告返回 `item_id`，会议同时返回相同的 `meeting_id`。
- `access.check_project / access.visible_items_sql` → 统一显式项目权限和资料查询范围。
- `db.get_meeting* / list_meeting* / set_meeting_route` → 会议查询、写入与重建使用，可在同一事务中传入连接。归属更新集中写入分拣历史。

**四层上下文**：
- `get_full_context(project)` → 返回结构化 dict（dept_assumptions / risks / schedule / decisions / references / todos）；v1.8.0 起只用于 `agent_context=full` 回退（洗盘和状态汇报 v1.13.0 起改读 `db.review_rows`）
- `get_assumptions_context(project)` → 部门和全局预设，每轮对话注入
- `get_context_overview(project, types)` → 台账概况（各类数量、近期里程碑、待办逾期和到期数），每轮对话注入
- `query_todos(...)` / `query_facts(...)` → Agent 查询工具的 SQL，返回 `{total, items}`

**facts CRUD**：
- `add_fact(type_, title, body, ...)` → 新增
- `update_fact(id, **kwargs)` → 更新任意字段
- `append_to_fact(id, addition)` → body 末尾追加带时间戳更新
- `find_similar_fact(type_, content)` → 关键词重叠去重
- `list_facts(type_, status, project)` → 按类型过滤，默认只列在用的

**todos CRUD**：
- `add_todo(title, body, priority, owner, due_date, project, source_fact_id, plan_id, source)` → 新增
- `get_todo(id)` / `update_todo(id, **kwargs)` / `list_todos(status, project, ...)` → 标准 CRUD
- `get_todos_for_context(project, open_limit, done_limit, done_days)` → AI 上下文格式化文本

**assumptions CRUD**：`add_assumption / update_assumption / list_assumptions`

**org_units CRUD** 使用 `add_org_unit / get_org_unit / update_org_unit / deactivate_org_unit / list_org_units / upsert_person(open_id, name) / set_person_aliases`。树的规则（所属不能是人员、不能挂到自己下级、上级不成环、同处不重名、同名要求编号）只在 `people.py` 判断：改动统一走 `people.add_node / change_node / remove_node`（`/admin org` 命令和后台 `/admin/api/org` 共用，`change_node` 先对同一份快照检查全部改动再一次写入），后台的树由 `people.tree()` 给出；关联飞书账号的人员不能改名（会被飞书名覆盖），用别名；`people.Org` 一次读出启用节点，给出所属路径、单位和部门、上级、直接下属和多层渲染，`/admin org` 和 `query_people` 共用。`people.lookup` 合并组织结构、注册用户和人员相关台账，人员带 `unit`、`depts`、`manager`、`reports`，`team` 参数按单位、部门、团队名匹配其下所有人；姓名统一用 `people.normalize_name` 规范化（全角半角、空格和 `·`、结尾括号里的限定语、英文大小写和词序），`people.NameIndex` 一次读入人员和账号做解析（exact / ambiguous / title / unknown），`people.names_for`、负责人别名和参会人分拣共用；称谓清单是设置 `people_honorifics`。

**用户会话统计**：
- `get_user_conv_stats()` → `{open_id: {chat_count, msg_count}}`，Web 管理后台 `/api/users` 用此为每个用户附加会话统计
- `/admin stats` 输出末行：「会话：X 个会话 / Y 条消息」（全局汇总）
- `get_system_stats(projects=None)` → Web 后台概览；给项目清单（PM）时只统计这些项目，`conv_chat_count` / `conv_msg_count` 为 None（会话数是全局的，不给 PM）

**洗盘**（详见 `docs/项目自动化/洗盘.md`）：
- 代码在 `reports.py`：`build_input` / `run_review` / `run_status` / `deliver` / `latest` / `text`；数据在 `project_reports`（`db.add_report` / `update_report` / `list_reports` / `prune_reports`），输入取自 `db.review_rows(project)`
- 每次只洗一个项目；输入是项目档案（report 栏目）+ 在用事项（F 编号）+ 进行中待办（T 编号），超出 `review_input_chars` 截断并在报告里注明；另附疑似重复的在用条目、还在等审的新增和近期关闭的待办（v1.25.0）
- 改动建议进待审建议（origin `review`，origin_ref `report:<id>`），每条经 `ledger` 按本项目校验，编号前缀和项目不对的丢弃；新增的先经 `reconcile.run` 对账，重复的不再提（`洗盘.md` 第 7 节）；可提的改动见 `reports.CHANGE_KINDS`（含台账操作 `merge_fact`、`merge_todo`）
- `report_only`：改动等 PM 在审核卡或收件箱逐条入库；`direct_cleanup`：系统以 `system:review` 自动入库，可在收件箱撤回
- 管理员触发洗盘 → 遍历所有活跃项目；PM 触发 → 只洗当前项目

## AI 上下文注入顺序（agent.build_system）

```
[静态] 角色定义（ai_client.role_text；PM助手职责 + 语言约束：不说"已记录/已保存"）
[规则] 工作方式（AGENT_RULES）+ 入库建议规则（LEDGER_RULES）；成员只有简短规则
[时间] 当前日期、星期、时区 Asia/Shanghai
[用户] 当前对话用户与会话类型（私聊/群聊）；私聊附档案里的别名、职务、部门、上级（memory.sender_line）
[个人] 本人的个人记忆（memory.prompt_section；群聊只带偏好和纠正）
[项目] 可访问项目及是否可查文件，默认项目
[技能] skills/ 中可用方法的名称和用途
[L0]   部门预设假设（铁律/通识，scope=dept/global）
[档案] 项目档案（含「项目背景」栏，原项目范围的预设）和干系人（project_profile.for_consumer，按 access.profile_viewer 过滤；档案和干系人都空时不出现；项目级开关 profile_inject）
[启动] 启动清单的前三个缺口和本人的待答问题（onboarding.prompt_section，仅私聊；项目没走启动流程、本人也没有待答问题时不出现）
[概况] 台账概况（get_context_overview）；细节由 query_todos / query_facts 按需查询
[会议] 近 14 天可见会议概况（仅 PM 和管理员私聊）
[摘要] 较早对话摘要（如有）
```

成员用 `query_facts` 查里程碑和项目知识，并可用 `query_people` 查公司组织结构和本人项目相关人员。PM 私聊可查本人项目会议和本人私人会议；管理员在对话中与 PM 相同，跨项目查看只走 `/meeting` 等命令。群聊的人员工具限定在有权查看的绑定项目及公司组织结构。

**群聊口径**：群聊只看群绑定，没绑定的群返回未绑定标记（`main._resolve_project`），不拿提问人自己的项目回答；PM/管理员在没绑定的群里发消息时仍自动绑定到其当前项目。群里的台账一律按成员视角（`access.ledger_viewer`、`fact_types`：只有里程碑和项目知识，不给 `query_todos`，风险、决策不可查，提示词里的台账概况也按此过滤），谁问都一样，包括本项目 PM 和管理员，与 `access.profile_viewer` 的群聊规则一致。

**按编号改台账**：命令（`/todo`、`/risk`、`/schedule show`）、洗盘和模型建议按编号取条目都经 `ledger.scoped(target_type, id, project)`（判断在 `access.in_project`），条目不属于本次项目时按「找不到」处理；`project=None`（未绑定项目的管理员）不限项目。

**AI 分解函数**：`decompose_risk(fact)` → 调用 AI 将 risk 条目拆解为 2-6 条可执行 todo（JSON 格式）

**待审队列**：`ledger.from_proposal(item, project)` 校验并返回 `Change`，`ledger.apply(change, project, actor, conn)` 在调用方事务里写入；新增目标类型只 `ledger.register(Target(...))`。`candidates.submit` 把一轮对话的建议作为一个批次入队并返回卡片；`candidates.register_collector(origin, fn)` 注册后台来源（目前 `meetings.action_candidates`），`collect_and_push` 每 10 分钟运行；`candidates.review` 在一个写事务内重新校验、写入并记录结果，重复点击只写一次；`expire` 每天 03:10 运行。

**资料登记（温故知新 2a）**：`sources.scan(project)` 走 `workspace.service_scope`（已绑定且开启模型读取）和 `workspace.walk_files`，只登记有读取器的文件（`sources.register_reader(扩展名, fn)`，目前 `.md`/`.markdown` 按标题切节、`.txt` 按内容切段，每段不超过 3000 字）。大小和修改时间都没变就不读；读了以后按段落指纹比对，指纹忽略空白、标点、符号和大小写，只改排版不算改动；新增或改动字数只算指纹变了的段落。扫描不完整（超时或条目上限）时不标删除；新加的排除规则命中已登记的文件标为 `excluded`；`absorb_skips` 命中标为 `skipped`；读不了（超过 `TEXT_BYTES`、解码失败）标为 `error`，文件再变才重读。写库每 200 个文件一个事务。`scan_all` 每天北京时间 06:30 在线程里运行（`main._scan_sources`），`/absorb` 命令也在线程里执行。资料日期 `material_date`：路径中的日期（含文件名，如 `周报/1126.md`）优先，其次正文前 500 字中的日期，最后用修改时间。

**资料吸收（温故知新 2b）**：形状固定，在 `absorb.py` 里编排，不进对话工具循环。06:30 扫描后 `absorb.plan_all` 为有待吸收资料（`pending_items`：有新指纹、已静置、不是从没读过的 30 天前历史资料）的项目建一行 `absorb_runs`；`confirm` 模式下 `push_requests`（每 10 分钟，避开免打扰时段）把确认卡私聊发给项目 PM 和管理员，`absorb.handle_card` 处理「开始吸收」「今天不吸收」（`access.can_manage_absorb`，经 `actions.respond`）。`absorb.run_next` 每 20 秒取一个排队的执行（`execute`）：`_load` 重读文件、只取未读段落，`_pack` 按约 `absorb_batch_chars` 字打包并受当日额度限制，每批 `memory_context` 挑相关记忆（待办、事项、待审建议、人员、组织、缺口标记），`call_model`（OpenRouter 兼容，温度 0，JSON；系统提示由 `extract_system()` 拼出，提取范围和条数上限来自后台设置，格式和安全规则固定；输出被截断时 `salvage` 取已完整的变更，`_cap` 截掉超出条数的）后 `judge` 做旧不盖新、印证、过期行动项和冲突分拣，`candidates.queue(project, "file", proposals)` 入队（模型输出也经 `ledger.from_proposal`），印证调 `db.mark_verified`，读过的段落 `save_absorbed` 写回 `source_items`。冲突 `resolve_conflicts` 先 `workspace.grep` 找旧说法依据，分不出先后的合成一次调用核对。完成后结果卡原地更新，点「开始吸收」的人立即收到这批待审建议（`candidates.send_to`）。重启时 `absorb.recover` 把进行中的标为失败。`/absorb run 项目 [目录或文件]` 不等静置，点名目录时连历史资料一起读。

**启动清单与问答建档（冷启动 P5b）**：清单项用 `onboarding.step(...)` 声明，命令、卡片、后台、早报和对话提示都读 `onboarding.overview` / `status`。`onboarding.push` 每 2 分钟运行；新建项目经 `projects.on_created` 自动打开项目级设置 `onboarding_mode`，已有项目默认 off。模型输出不直接写表，唯一例外是人对助手所提问题的回答（`onboarding.answer`，按钮或工具 `answer_question`）：档案栏目、已有人员的干系人登记、本人别名直接写入并可撤销，其余仍进待审建议。问什么、什么时候问由登记的规则定（`onboarding.register_rule`：项目阶段 `templates/phases.yaml`、资料还没读完时先不问 `bootstrap.awaited`）；必填的（`essential=True`）没答完不问选填的；每日问题和停滞提醒只在工作日 `onboarding_ask_hour` 起发，停滞卡最多两张，之后自动挂起。说明见 `docs/项目自动化/冷启动.md`。

**起草档案与基线建档（冷启动 P5c）**：形状固定，在 `bootstrap.py` 编排，不进对话工具循环。`bootstrap.run_next` 每 20 秒执行排队的一步并发卡，`bootstrap.tick` 每 5 分钟自动开始、推进在收件箱里处理完的、结束降级。读正文前必须先由 PM 确认资料清单；起草和基线的结果都是待审建议，表单卡只是把同一批放在一起确认（`candidates.review(amend=)` 按改后的值校验）。资料里没有的必填项列在草稿卡上一起填（`_ask_missing`），结果卡没齐时照实写。`results.filling` 为真时是**查漏**：台账已经在用，只补没有的（新不代表全，`coverage.gaps` 给线索）。新建项目自动打开 `absorb_requires_profile`，`absorb.register_guard` 在档案和基线没做完前挡住每日自动吸收，不挡 `/absorb run`；已有项目默认不受影响。

**交接、试用期与信任建议（冷启动 P5d）**：`handover.execute` 在一个事务里改成员、资料作者和定时任务；简报全部取自台账现状，不调模型。资料作者按份记在 `source_items.author`，吸收提示把作者不同的资料单独标出，交接后旧资料里的「我」仍是原 PM。`trust.py` 先按审过的条数结束试用期，再管之后的放手和收回（v1.15.0 起两段合在一个模块，共用采纳率判断 `_verdict`）；都只发建议卡，改设置要人点。各模块的定时卡片用 `onboarding.register_planner` 登记，由 `onboarding.push` 统一发；卡片按钮按前缀登记在 `main._CARD_MODULES`。说明见 `docs/项目自动化/冷启动.md`「P5d 已完成的内容」。

**已有项目接入（冷启动 P5e）**：`adoption.assess` 只查库，把项目分成 A、B、C、D、E 五类（`adoption._ORDER` 依次匹配，阈值都是设置项）。项目级设置 `onboarding_existing_mode`：off（默认）什么都不做，shadow 只在后台「接入评估」显示，on 才由 `adoption.deliver` 随早报发接入卡；台账多的 B、C 类默认也读几份资料查漏，接入时资料读不了的接好后自动接着做（`results.blocked`）；改回 off 或 shadow 时 `onboarding.register_hold` 让这个项目的发卡、提问和起草都停住。现有台账只经体检卡上人逐条选的改动，写入走 `candidates.decide`，可用 `candidates.undo`（`ledger.Target.undo`）撤回。说明见 `docs/项目自动化/冷启动.md`「P5e 已完成的内容」。

**无感支持的项目里怎么记**（v1.34.0）：本人在私聊主对话里亲口说的（`Ctx.from_user`），待办、事项、档案、已有人员的角色都直接写入，走 `candidates.submit_turn(direct=True)`，和点「入库」一样留记录、能撤回。某一条能不能不点卡片就写入只在 `candidates.written_at_once` 判断（v1.41.1），工具告诉模型的话和实际写入都看它；同一句里有的写入、有的等点时，答复前写明只记下了一部分。这一轮调过 `material=True` 的工具（读文件、搜正文、查会议、读会议、子任务）之后提的，不算亲口说的，先发卡问（`Ctx.material`）；新的返回别人写的内容的工具要带上这个标记。人员和组织、定时任务照旧要点。对还没确认的事表态用 `answer_unconfirmed`（N 编号，只在本人说话的这一轮给，读过资料的这一轮不收），会议归属用 `file_meeting`。查最近改了什么用 `recent_changes`、撤回用 `undo_changes`（v1.35.0，同样只在本人说话的这一轮给，读过资料的这一轮不收）。相近的新增会退回给模型，确实是另一件的带 `is_new: true` 再提。卡片画法是 `briefing.changes_card`（`candidates.view` 按项目自动选），别处写好的提示用 `quiet.soften` 换成平常说法。

**AI 建议格式**：模型调用 `propose_ledger_changes`（定时任务用 `schedule_task`，澄清用 `ask_user`），工具在服务端校验 ID 和字段，答复后弹出统一建议确认卡片 / 澄清卡片。旧的 `===SUGGESTIONS===`、`===CLARIFY===` 文本块仍兼容解析。

## 角色与权限系统

### 角色概览
| 角色 | 来源 | 权限概述 |
|------|------|---------|
| `super_admin` | .env `ADMIN_OPEN_IDS` 自动注册，或管理员手动提升 | 全部命令 + /admin 系列 + Web 后台；AI 对话按本人项目的 PM 取数 |
| `pm` | 用户申请，管理员审批 | 完整 PM 工作模式（风险/待办/知识库/AI 提取卡片）；可负责多个项目（`user_projects`），权限覆盖所有已加入的项目 |
| `member` | 用户申请，管理员审批 | 轻量 AI 对话（可查里程碑和组织信息；不注入 todos/risks，不触发提取卡片） |
| `pending` / `unknown` | 已申请未审批 / 从未发消息 | 仅 /start /join /help /version |

### 权限分级详表
| 功能 | unknown/pending | member | pm | super_admin |
|------|:-:|:-:|:-:|:-:|
| /start /join /help /version | ✓ | ✓ | ✓ | ✓ |
| @Bot AI 对话 | ✗ | ✓（轻量） | ✓（完整） | ✓（同 PM，本人项目） |
| /clear /leave | ✗ | ✓ | ✓ | ✓ |
| /risk /todo /note | ✗ | ✗ | ✓ | ✓ |
| AI 信息提取确认卡片 | ✗ | ✗ | ✓ | ✓ |
| /schedule 里程碑查看 | ✗ | ✓ | ✓ | ✓ |
| /review run（洗盘执行） | ✗ | ✗ | ✓ | ✓ |
| /status run（状态汇报） | ✗ | ✗ | ✓ | ✓ |
| /admin 系列 | ✗ | ✗ | ✗ | ✓ |

### Web 后台权限（v1.9.8）
- 数据接口每次按库里的账号判断（`web_admin.staff_user`：active 的 pm 或 super_admin；`web_admin.active_admin`：active 的 super_admin），会话 cookie 只证明登录过，停用或降级后下一次请求即 403。`/api/me` 返回库里的角色和 `projects`。
- 管理员看全部项目；PM 只看、只改自己负责的项目（`access.projects_of`，含另外加入的项目）：项目记忆（待办和事项，`GET /admin/api/memory`）、项目档案（含项目背景）、用户列表、概览统计。点名别的项目或改别的项目的条目返回 403。
- 新建事项、待办时项目必填，经 `access.check_project` 检查（「默认」和关闭的项目返回 400）；条目所属的项目不能在后台改（传了不同的 `project` 返回 400）。
- 部门、全局、客户范围的预设 PM 只读；应用日志、组织、配置、新建项目、改用户只给管理员。改用户检查角色、状态和项目，不能在后台改自己的角色或状态。
- 工作区设置（v1.29.0）只给管理员；AI 的文件改动记录给项目的 PM 和管理员，查看、同意、拒绝、撤回都走 `file.*` 操作。
- 测试：`tests/test_admin_scope.py`。新增后台接口时用 `Depends(staff_user)` 并按项目过滤，或 `Depends(active_admin)`；不要再用只看会话的 `require_auth` 取数据。

### 注册与加入项目
1. 用户发 `/start` 查看项目列表
2. 发 `/join 项目名 [项目名…] [pm|member]` 提交申请，每个项目一张审批卡；不存在的项目（仅 pm）发创建审批卡
3. 所有管理员（`ADMIN_OPEN_IDS`）收到飞书审批卡片，只有管理员能点（`_ADMIN_CARD_ACTIONS`）
4. 新用户：先批准的项目成为当前项目并激活账号，之后批准的加为另一个项目；拒绝 → 状态 rejected + 通知
5. 已注册的人再 `/join 项目名`：批准后加入 `user_projects`，当前项目和角色不变；拒绝只通知，账号不受影响
6. 管理员发 `/join` 直接加入（不存在则创建），第一个设为当前项目，原项目保留

### AI 说话人注入
每次对话在 system prompt 注入当前用户身份，例：
- `项目经理PM-杜莹芳（719项目，也是系统管理员，管理操作用 /admin 命令或 Web 后台）`（管理员按 PM 身份对话）
- `项目经理PM-佟海鹏（雅迪项目）`
- `项目成员-李浩（雅迪项目）`
- `项目经理PM-杜莹芳（719、雅迪项目，默认 719）`（一人多项目：私聊台账概况只注入默认项目，问其他项目时模型在工具的 project 参数写明；一轮入库建议只属于一个项目）

## 命令速查

**命令注册表**（`commands.py`）：每个斜杠命令只在 `main.py` 的「命令表」区块用 `@commands.command(...)` 登记一次，写明权限级别（`PUBLIC` / `ACTIVE` / `STAFF` / `ADMIN`）、帮助块、子命令、是否不带参数（`takes_args=False`）、参数可否是正文（`free_text`）、是否仅私聊、是否需要绑定项目。消息分发（`main._dispatch_command`）、权限和私聊提示、`/help` 与快捷菜单「使用帮助」、`/help 命令`、`/命令 help`、打错时的建议都读这张表，新增命令不用再改分发和帮助。
- 判定：消息以 `/` 或 `／` 开头、且第一个词里没有第二个斜杠或 `a.md` 这类扩展名，就是命令（贴 NAS 路径、接口路径仍交给 AI）。命令名按整词匹配、不分大小写，命令后可直接接中文（`/todo买菜`）。
- 像命令的消息一律不进 AI：不认识的命令按编辑距离（相邻字母颠倒算一步）在本人能用的命令里给最接近的 1–3 个；子命令打错回「你是不是想用」加用法（用法过长时只提示 `/命令 help`）；`free_text` 命令（`/todo`）只有「一个英文词像子命令、后面没别的或只有编号」才拦，`/todo 买菜` 照常新建；不带参数的命令多写了参数只回用法。
- 帮助块沿用现有格式（`**标题**` 开头，每个用法一行，以反引号包住的命令开头）；相邻命令的帮助块标题相同会在 `/help` 里合成一节；帮助块里写到的 `/命令 子命令` 必须和 `subcommands` 一致（`tests/test_commands.py` 检查）。

### 所有人（含未注册）
```
/start                     查看可用项目并申请加入（新用户入口）
/join 项目名 [项目名…] [pm|member]  申请加入一个或多个项目（已注册的人只写项目名，原项目保留、角色不变）
/version                   查看当前版本号
/help [命令]               显示使用说明；带命令名只看该命令的用法
```

### 已注册用户（member / pm / super_admin，status=active）
```
@Bot [消息]    AI 对话（深度按角色不同）
/clear         结束当前会话（不删除；/history 可找回）
/history [search 关键词|show S12|delete S12|all 确认]  会话存档
/memory [delete R3|all 确认]  个人记忆
/me            我的档案
/leave         退出当前项目（还负责其他项目时切到下一个、角色不变；否则角色降为 member，账号保留）
/project [项目名]  查看自己加入的项目，或切换当前项目（一人多项目）

# 里程碑查看（member/pm/super_admin 均可）
/schedule list           查看进行中的里程碑
/schedule list all       查看全部里程碑
/schedule show [ID]      查看里程碑详情（含关联待办）
```

### PM / 管理员可用
```
/note [内容]   快速记录笔记到知识库

# AI 洗盘
/review run                      按当前模式立即洗盘，报告发给项目的 PM 和管理员
/review run report               临时按仅报告模式执行一次（改动进待审建议）
/review run direct               临时按直接清洗执行一次（改动自动入库，可在收件箱撤回）

# 项目状态汇报
/status run                      立即生成项目状态汇报，结果发送给所有管理员和 PM

# 会议索引（仅私聊）
/meeting list [起始日期 [结束日期]]
/meeting show M12
/meeting move M12 项目名|私人

# 风险管理
/risk list [open|all]
/risk show [ID]                                 完整正文 + 关联待办
/risk close [ID]  /risk reopen [ID]  /risk owner [ID] [姓名]
/risk add [type] [priority] [标题] | [描述]
  type: risk（风险问题）|dependency（依赖）  priority: high|medium|low

# 待办事项
/todo list [all | risk ID | plan ID]
/todo show [ID]
/todo [内容]                     新建独立待办
/todo [内容] risk [ID]           从 risk 分解新建待办
/todo [内容] plan [ID]           挂到里程碑新建待办
/todo update [ID] [字段] [值]    字段：title|body|priority|owner|due_date
/todo done [ID]  /todo cancel [ID]

# 定时任务（私聊说“每周五 17:00 提醒我…”生成建议卡，确认后生效）
/remind list  /remind cancel [ID]

# 项目档案（冷启动 P5a）
/profile [项目]                  查看项目档案和干系人（成员看不到 PM 专用栏目和影响力）
/profile set|clear 项目 栏目 [值]  项目的 PM 和管理员，私聊；后台「项目」页可编辑档案、登记干系人、改本项目设置

# 项目启动（冷启动 P5b，私聊；成员只能看自己的上手清单）
/onboarding [项目]                         上手清单、项目启动清单和待答问题
/onboarding ask [项目]                     现在发一张问答卡
/onboarding draft 项目                     读几份资料起草档案和台账基线（P5c，逐步确认）；找不到卡片时重发
/onboarding adopt 项目                     已有项目接入：调出接入卡或没看完的台账体检卡（P5e，要先打开「已有项目接入」）
/onboarding trial 项目                     资料吸收的试用期进展，调出小结卡（P5d）
/onboarding skip|na|restore 项目 清单项      跳过、标为不适用、撤销标记
/onboarding later 项目 清单项 [天数]         过几天再问（默认 7 天）
/onboarding suspend 项目 日期或天数          挂起；/onboarding resume 项目 恢复

# 项目交接（冷启动 P5d，私聊）
/handover 项目                             交接简报
/handover 项目 新PM [原PM]                 出交接确认卡；PM 只能交自己负责的项目，管理员可替别人交接

# 收件箱：待审建议（私聊）
/inbox             打开收件箱：本人可审项目的待审建议（待审建议卡）
/inbox all         另列最近 7 天已处理的

# 资料吸收（私聊，温故知新 2a：只登记和统计，不调模型）
/absorb                          本人项目待吸收的资料（新增或改过的）、30 天前的历史资料、最近 7 天改动量
/absorb scan [项目]               立即扫描（默认当前项目；每天 06:30 自动扫描）
/absorb skip|unskip 项目 [模式]   不吸收清单（只写项目名时查看）；管理员或该项目的 PM
/absorb owner 项目 姓名|-         管理员设置资料作者（- 恢复默认）
/absorb run 项目 [目录或文件]     立即生成资料吸收确认卡（不等静置；点名目录时连 30 天前的历史资料一起读）

# 项目工作区（私聊）
/workspace ls|find|read|status|fields|todo 项目 ...
/workspace task 项目 文件 | 问题   /workspace compare 项目 文件一 | 文件二 | 问题
/workspace jobs|result|cancel 项目 [ID]
/workspace changes 项目 [W编号]   AI 改过的文件；带编号出卡片，可同意、拒绝、撤回
```

### 管理员专用
```
/admin stats
/admin trace [轮数]                     最近几轮 AI 对话的工具调用轨迹（不含正文）
/workspace bind|unbind 项目 [NAS 路径]
/workspace model 项目 on|off            是否允许模型读取项目文件名和正文
/workspace write 项目 off|confirm|direct  AI（对话和 MCP）能不能改项目文件，默认 off；还要有可写挂载；对话里总要确认
  （model、write、exclude 在后台「配置 → 项目工作区」也能改，v1.29.0，共用 workspace.configure）
/workspace exclude 项目 [add|remove 模式]  敏感排除规则（默认已排除 personal/私人/个人 等）

# 统一信息管理
/admin fact list [type|all]
/admin fact show [ID]
/admin fact update [ID] [field] [值]   field: status|owner|priority|due_date|title|body
/admin fact archive [ID]  /admin fact delete [ID]
/admin fact add [type] [标题] | [正文]
/admin fact decompose [ID]             AI 分解 risk 为待办列表（卡片确认后入库）

# 用户管理
/admin user list  /admin user show [姓名/open_id]
/admin user role [姓名/open_id] [pm|member|super_admin]
/admin user project [姓名/open_id] [项目名|-]
/admin user addproject [姓名/open_id] [项目名]  /admin user dropproject [姓名/open_id] [项目名]   一人多项目
/admin user approve [姓名/open_id]  /admin user reject [姓名/open_id]  /admin user remove [姓名/open_id]
  （姓名须完整且唯一；同名多人或只部分匹配时列出候选，改用 open_id。解析在 people.find_user，/absorb owner 共用）

# 项目管理
/admin project list  /admin project add [名称] | [描述]
/admin project close [ID]  /admin project open [ID]
/admin project alias [项目名] [别名1,别名2]   不带别名表示清空
/admin project bind [项目名]  /admin project unbind  /admin project bindings

# 会议索引
/admin meeting reindex

# AI 洗盘模式配置（管理员专用）
/admin review status
/admin review mode report    设置为仅报告（默认）
/admin review mode direct    设置为直接执行

# 预设假设管理
/admin assumption list [dept|project|client]
/admin assumption show [ID]
/admin assumption add [scope] [confidence] [标题] | [正文]
  scope: dept|client|global（项目背景在项目档案）  confidence: universal|common|assumed
/admin assumption update [ID] [field] [值]
/admin assumption archive [ID]  /admin assumption delete [ID]

# 组织结构管理（节点写 #编号 或名称，同名时要求编号；后台「组织」页可做同样的事，含拖动改挂）
/admin org list [类型|节点]        # 整棵树多层缩进；类型=该类全部节点及所属；节点=只看这一支
/admin org show 节点               # 所属、职务、别名、上级、下属
/admin org add 类型 名称 [所属节点]
  类型: 单位|部门|团队|岗位|人员（或 company|dept|team|role|person；client_org 视为单位）
/admin org move 节点 所属节点|-    # - 移到顶层
/admin org rename 节点 新名称
/admin org remove 节点             # 停用；有下级时拒绝，同时清空以他为上级的记录
/admin org manager 人员 上级|-
/admin org title 人员 职务|-       # 写 attributes.role
/admin org alias 姓名 [别名1,别名2]  # 省略别名即清空
```

旧写法 `/admin list|add|update|disable|enable|delete` 保留为 `/admin fact` 的别名（disable = 归档，enable = 恢复），都经操作层。

**命令解析约定**：`fact add`、`fact update`、`assumption add`、`risk add` 等长文本参数由各子命令 handler 自行拼接，不受顶层 `split(None, 4)` 截断影响；带 `|` 时左侧为标题/名称，右侧为正文/描述。

## 权限与推送管理
```
ADMIN_OPEN_IDS=ou_d1ccad1071d7daf767337953ffeb317a,ou_其他管理员的open_id
NOTIFY_OPEN_IDS=ou_其他需要收日报的人（非管理员也可收）
INGEST_KEYS=doubao:ou_上传人的open_id:高熵随机密钥
INTAKE_STORE_DIR=/home/duyingfang/pm-assist/data/intake
```
- `ADMIN_OPEN_IDS`：有权使用 `/admin` 命令；审批卡片发给所有管理员
- `NOTIFY_OPEN_IDS`：收全部项目的早报，无管理权限
- `INGEST_KEYS`：统一收件密钥，格式 `渠道:上传人open_id:密钥`，多项逗号分隔。格式错误项启动时跳过并只记录位置，不打印密钥。密钥对应的上传人必须是 active 的 `pm` 或 `super_admin`。v1.23.0 起这只是兼容入口：启动时导入 `user_keys` 表（只存哈希），在库里吊销的不再生效，从 `.env` 删掉的下次启动自动吊销。新密钥由本人在网页端「个人密钥」生成，见 `docs/架构/个人密钥.md`。
- `INTAKE_STORE_DIR` 是统一收件的托管原件目录，默认 `<仓库>/data/intake`。原件按 `<kind>/<YYYY-MM>/<来源编号>-<哈希前 8 位>.<扩展名>` 存放。托管来源保存相对路径，读取兼容已有绝对路径。
- APScheduler 早报：每个项目一张，发给负责该项目的人（`main._lead_ids`，即 `access.project_staff`：项目的 PM 和自己加入了该项目的管理员）和 `NOTIFY_OPEN_IDS`；管理员不因为是管理员而收到（2026-12-15 定）；洗盘提的改动和其他待审建议一样推给项目的人（`access.project_reviewers`），负责多个项目的人收一张合并卡，未绑定项目的管理员在收件箱里看
- 手动 `/review run` 发送给 `.env ADMIN_OPEN_IDS` + 数据库中 active 的 `super_admin` 和 `pm`
- 获取 open_id：让对方发一条消息，从 `logs/app.log` 找 `sender=ou_xxx`

## 飞书应用配置要点
- 事件订阅：`im.message.receive_v1` + `card.action.trigger` + `application.bot.menu_v6`（三个都必须订阅）
- 权限：私聊下载 `.md` 文件需要应用开通 `im:resource`；缺少时下载接口会返回可读错误。
- 快捷菜单：在飞书开放平台 → 应用能力 → 机器人 → 快捷菜单中配置，event_key 须与下表完全一致
- 回调地址：`https://pm.tmhcorps.cn/webhook/feishu`
- 卡片回调响应格式：`{"toast":..., "card":{"type":"raw","data":{...}}}`（缺少此格式会报错200672）
- 卡片回调必须 3 秒内应答，否则飞书报错（2026-12-08 实测 200341），但服务端照样会写库。所有按钮登记在 `actions.py`（`actions.register(前缀, 处理函数, slow=, web=)`；业务模块、`account_cards.py` 审批、`ledger_cards.py` 详情和已失效按钮、main 的澄清选项），飞书回调和网页端都走 `actions.respond`：计时从 webhook 收到请求算起，事件去重 `db.claim_event`、认人和处理都在专用线程池里、全部算在 2.5 秒（`ANSWER_SECONDS`）里；同一卡片上同样的点击（按钮参数和表单相同）处理中或 15 秒内再来只处理一次（`db.card_clicks`）；超时先回「正在处理」toast，结果经发件箱 `notify.replace`（kind `card_update`，不进通知列表）改原卡片，失败按退避重试；`slow=True` 的动作马上把卡片换成去掉按钮的「正在处理」。`feishu.update_message_card` 看飞书返回的 code。数据库默认 WAL（`DB_JOURNAL_MODE` 可改）、写锁等 10 秒；WAL 下备份只能用 SQLite backup API。async 函数里直接调 `db.*` 写入会卡住整个事件循环，新代码用 `asyncio.to_thread`

### 快捷菜单事件键
| event_key | 建议菜单名 | 最低权限 |
|-----------|-----------|---------|
| `show_help` | 使用帮助 | 全员 |
| `show_version` | 查看版本 | 全员 |
| `clear_chat` | 清除对话 | active 用户 |
| `view_schedule` | 查看里程碑 | member+ |
| `view_todos` | 查看待办 | pm+ |
| `view_risks` | 查看风险 | pm+ |
| `run_review` | AI 洗盘 | pm+ |
| `run_status` | AI 项目状态汇报 | pm+ |
| `view_morning_report` | 查看早报 | pm+ |
| `admin_users` | 人员信息 | member+ |

> 快捷菜单事件无 chat_id，`view_*` 使用发起人 open_id 作为 chat_id，项目按用户绑定解析（super_admin 无绑定时查全量；未绑定的非管理员提示先绑定，不查任何项目）。事件名对不上、处理出错或卡片发送失败时都会回一句话（v1.39.1），不会没有反应。

## 飞书卡片模板清单

所有 builder 在 `feishu.py`，callback 由 `main.py` 分发。续跑由 `_dispatch_continuation` 处理，其余卡片走 `_handle_card_trigger` / `_handle_card_callback`。

**通用规范**：
- 卡片发送：`send_reply(chat_id, card_dict)` / `send_reply_to_user(open_id, card_dict)` 统一出口
- 卡片原地更新：`update_message_card(message_id, card)` → `PATCH /im/v1/messages/{id}`（须含 `update_multi:true`，勿用 `/body` 子路径）
- pending 存储：对话建议、分解建议和洗盘改动（待审建议）→`candidates` 表（30 天有效，见卡片 20）；AI 追问→`pending_notes`（TTL 30 分钟）。v1.13.0 删掉的旧洗盘卡（2、3、5、6）按钮点了只提示去收件箱

**卡片一览**：

| # | 用途 | Builder | 触发方式 |
|---|------|---------|---------|
| 1 | 通用 Markdown 文本 / 占位 | `build_md_card(text, title, color)` `build_thinking_card()` | AI回复/命令响应/思考中占位 |
| 4 | 注册审批 | `build_approval_card(open_id, name, role, project)` | 用户 /join 申请 |
| 7 | Fact 详情（通用只读） | `build_fact_show_card(fact)` | `view_fact_detail` action |
| 8 | 风险列表 | `build_risk_list_card(rows, status_filter, page=, again=)` | `/risk list`、菜单；三种列表都由 `ledger_cards.list_card` 查和画，每页 `feishu.LIST_PAGE`（20）条 |
| 9 | 风险详情 | `build_risk_show_card(fact, open_todos)` | 卡片8点击"详情" / `/risk show`；底部含「🔗 在后台编辑」链接 |
| 10 | 待办列表 | `build_todo_list_card(rows, page=, again=)` | `/todo list`、菜单；分页同卡片8 |
| 11 | 待办详情 | `build_todo_show_card(todo, source_fact, plan_fact)` | 卡片10点击"详情" / `/todo show`；底部含「🔗 在后台编辑」链接 |
| 12 | 里程碑列表 | `build_milestone_list_card(rows, page=, again=)` | `/schedule list`、菜单；每条附带「详情」按钮，分页同卡片8 |
| 13 | 里程碑详情 | `build_milestone_show_card(fact, open_todos)` | `/schedule show`；底部含「🔗 在后台编辑」链接 |
| 14 | AI 澄清问题 | `build_clarify_card(question, opts, chat_id, sender_open_id)` | 解析到 `===CLARIFY===` 块 |
| 15 | 早报 | `build_morning_report_card(project_name, status_text, review_text, today, extra=)` | 定时09:00 / `/review run` / `/status run` |
| 16 | 人员信息 | `build_user_info_card(user, members=None, all_users=None)` | `admin_users` 快捷菜单；按角色分级：管理员总览（all_users）/ PM视图（members）/ 成员视图（仅自己） |
| 17 | 资料登记回执（当前为会议） | `build_intake_receipt_card(item, kind, evidence, next_step)` | 正式登记且非重复时发上传人（`send_card_return_id` 记下消息编号）；待分拣时注明模型分拣中，`intake.finish_sorting` 结束后原地更新为最终项目和下一步（模型或参会人分好，即 `routing.CORRECTABLE`，附 `move_hint` 改正命令；按参会人直接归入的首张回执就带，转人工提示看待分拣卡），更新失败则补发新回执；`system_settings.intake_receipt=0` 可关闭 |
| 18 | 资料待分拣（当前为会议） | `build_intake_sorting_card(item, kind, projects, reason, people=, total=, clues=)` | 规则和模型都不能高把握归属时只发上传人，按钮为上传人本人项目和忽略（模型判断不属于该项目或与工作无关的资料也转到这里）；上传人不可用时发全部管理员。列出参会人（未登记的注明，`routing.people_view`），`hint` / `on` 模式下另列「参会人线索」（如「719：2 人；本田：1 人」，管理员代为分拣时不给）；参与方单位有值才显示 |
| 20 | 待审建议（温故知新统一审核卡） | `build_candidates_card(items, remaining)` | 对话建议（答复后立即发到原会话）、会议行动项（按节奏私聊推送给项目 PM 和绑定该项目的管理员）、`/inbox`；按钮 `candidate_approve` / `candidate_ignore` / `candidate_approve_all` / `candidate_ignore_all` / `candidate_more`，只带候选编号，状态从 `candidates` 表读，点击时按当前权限校验 |
| 19 | 查询续跑 | `build_continuation_card(id, calls, rounds, seconds, uncovered)` | 发出预算用尽时的阶段答复后发送，由提问人选择「继续查」或「到此为止」 |
| 21 | 资料吸收确认（温故知新 2b） | `build_absorb_card(project, status, body, run_id=, actionable=)`，内容由 `absorb.card(run)` 生成 | 每天扫描后发项目 PM 和管理员（`absorb_mode=confirm`），或 `/absorb run`；列改动的资料、待读字数、预计调用次数、今日余量和台账缺口；按钮 `absorb_start` / `absorb_decline` 只带 `run` 编号；完成后原地更新为结果 |
| 22 | 项目启动（冷启动 P5b） | `build_onboarding_card(title, body, questions=, form=, buttons=, color=)`，文字由 `onboarding.py` 生成 | 启动卡、问答卡、停滞卡、请管理员处理、欢迎卡、周小结等共用；全是选择题时每题带按钮和「跳过」，有文字题时整张是表单、提交一次；已答的带「撤销」，点击后按当前状态重画 |
| 23 | 起草与基线（冷启动 P5c） | `build_form_card(...)`，内容由 `bootstrap_cards.build(run, viewer)` 生成 | 选资料、档案草稿、补挑资料、基线清单、结果和出错共用；表单提交，超过飞书单卡上限时自动缩短出处说明 |
| 24 | 交接、试用期、信任建议（冷启动 P5d） | 复用 `build_onboarding_card` | 交接确认卡、交接简报、交接通知、试用期小结、信任建议 |
| 25 | 已有项目接入、台账体检（冷启动 P5e） | `build_form_card(...)`，内容由 `adoption_cards.build(run, viewer)` / `checkup_card` 生成 | `onboarding_existing_mode=on` 的项目随早报各发一次，或 `/onboarding adopt 项目` |
| 26 | 到期提醒（v1.31.0） | `due_reminder.card(row, page=, opened=)`（视图，飞书和网页共用） | 打开了 `due_reminder` 的项目，工作日 `due_reminder_hour` 点（默认 9）起每人一张，多个项目合并；没有要提的不发。每 5 分钟检查一次，服务晚起来当天照样补发 |
| 27 | 定时消息（v1.32.0） | `briefing.card(row, opened=)`（视图，飞书和网页共用） | 打开了 `quiet_support` 的项目，工作日 `due_reminder_hour` 点起每人一条，档案不齐（就绪度低于 80%）时 `quiet_afternoon_hour` 点再一条；没有要紧的不发；读到已经记着的事有变化（做完了、改期、有进展、说法不一致），当场另发一条（`briefing.push_now`，每 5 分钟检查，免打扰时段不发）；对话里让看的资料看完了，发一条（`briefing.send_look`）。替代卡片 15、17、18、20（后台来源）、22（问答卡、停滞卡、周小结）、24（试用期小结、信任建议）和 26 |

**卡片交互 action 汇总**：

| action 值 | 执行逻辑 |
|-----------|---------|
| `suggestion_view_detail` | 原地切换为卡片3 |
| `suggestion_back_to_list` | 原地切换回卡片2 |
| `suggestion_save_one` / `suggestion_skip_one` | `_save_suggestion_item` / 标记 skipped，刷新卡片2 |
| `suggestion_save_all` / `suggestion_skip_all` | 批量操作，刷新卡片2 |
| `approve_user` / `reject_user` | `update_user()` + DM 通知申请人 |
| `merge_one` / `merge_all` | `_apply_merge_item`：`append_to_fact` + archive 被合入条目 |
| `skip_merges` | `clear_pending_merges` |
| `review_action_one` / `review_action_all` | `_apply_review_action`：risk.close / fact.archive / todo.done/cancel（旧卡片），按条目所属项目核对 |
| `skip_review_actions` | `clear_pending_actions` |
| `view_risk_detail` | 原地更新为卡片9 |
| `view_todo_detail` | 原地更新为卡片11 |
| `view_fact_detail` | 原地更新为卡片7 |
| `list_page` | 列表卡 8、10、12 的「上一页」「下一页」：`value` 带 `list`（todo / risk / milestone）、`project`、`page` 和查询条件，按点按钮的人现在的权限重新查，原地换页 |
| `clarify_option` | 原地占位 + 异步 `_clarify_and_respond` |
| `agent_continue` / `agent_decline` | `value` 带 `continuation_id`。提问人同意后卡片回执，后台续跑并在原会话发送新消息。拒绝后原卡更新为已结束。越权、过期、重复点击只回 toast |
| `absorb_start` / `absorb_decline` | `value` 带 `run`。项目 PM 或管理员可点，额度用完不排队；开始后排队执行，完成后原卡更新为结果、点击人立即收到待审建议；过期、已处理只回 toast 并显示当前状态 |
| `onboarding_answer` / `onboarding_skip` / `onboarding_undo` | `value` 带 `q`（题号）、`qs`（整张卡的题号）、`answer`。项目的题限该项目的 PM 和管理员，关于本人的题限本人；重复点击只生效一次 |
| `onboarding_submit` / `onboarding_pass` | 表单式问答卡：提交（填了的逐题记，写错的留在卡上写明原因）、剩下的先跳过；`value` 带 `qs`，答案在 `form_value`（`q<题号>`，有现成选项的文字题另有 `o<题号>`） |
| `onboarding_now` / `onboarding_suspend` | 停滞卡按钮，`value` 带 `project`、`days`；限该项目的 PM 和管理员 |
| `onboarding_help` | 「请管理员处理」，`value` 带 `project`：下一轮推送把要发的命令发给管理员，3 天内不重复；管理员自己点时直接显示命令 |
| `bootstrap_open` | 停滞卡上的「调出等我确认的卡」，`value` 带 `project` |
| `bootstrap_pick` / `decline` / `draft` / `refresh` / `refresh_skip` / `baseline` / `retry` | 都带 `bootstrap_` 前缀，`value` 带 `run`，内容在 `form_value`。限该项目的 PM 和管理员；阶段对不上时只显示当前状态。基线只处理这张卡上列出过的条目（`shown`） |
| `handover_go` / `handover_cancel` / `handover_read` | `value` 带 `project`、`to`、`from`、`keep`、`at`。前两个限原 PM 和管理员，一天内有效，重复点击只生效一次；「看过了」限收到简报的人 |
| `trial_auto` / `trial_keep` / `trial_again` / `trial_now` | 试用期小结卡，`value` 带 `project`；限该项目的 PM 和管理员 |
| `trust_accept` / `trust_keep` | 信任建议卡，`value` 带 `key`、`project`、`from`、`to`；项目的设置限该项目的 PM 和管理员，全局的只限管理员；设置已改过时不再生效 |
| `adopt_go` / `adopt_decline` | 接入卡，`value` 带 `run`，内容在 `form_value`。限该项目的 PM 和管理员；开关不是 on 时不生效；有一处不合格就什么都不写 |
| `adopt_checkup` / `adopt_check` / `adopt_check_stop` | 台账体检卡：打开、提交、先到这里；提交只处理这张卡上列出的条目（`shown`），`rest` 是其余没单独选的怎么处理 |
| `bootstrap_degrade` | 停滞卡上的「先开始吸收资料」，`value` 带 `project` |
| `due_done` / `due_open` / `due_move` / `due_drop` / `due_undo` / `due_page` | 到期提醒卡：完成、展开改期、改到某天（带 `day`）、作废、撤回、翻页或收起；`value` 带 `r`（提醒编号）、`id`（待办编号）、`page`。只有收到卡的人能点，改之前再核对项目权限，走 `todo.update`（`via=card`）；别处已改过的不覆盖 |
| `brief_done` / `brief_open` / `brief_close` / `brief_move` / `brief_drop` / `brief_undo` / `brief_yes` / `brief_no` / `brief_sort` / `brief_answer` / `brief_skip` | 定时消息：`value` 带 `b`（消息编号）、`i`（第几件），另有 `day`、`target`、`answer`。只有收到的人能点，改动走各自的写入口（`due_reminder.change_todo`、`candidates.review/undo`、`routing.handle_assign`、`onboarding.answer/skip/undo`），权限在那里再查一遍 |
| `intake_assign` | `value` 带 `kind`、`id`、`target`。只有上传人可点（上传人不可用时由管理员处理），可选上传人本人项目或忽略（v1.8.2 补丁起不再接受「私人」和「默认」）；跨项目调整用 `/meeting move`。拒绝只回 toast，重复点击幂等 |

**卡片2、20 分组**（`feishu._SUGGESTION_SECTIONS`，kind/type 决定所在分组，无内容的组不显示）：
- ⚠️ 风险问题 / 依赖：`kind=new_fact`，type∈{risk,dependency}
- 📅 里程碑：`kind=new_fact`，type=milestone
- 📋 决策 / 项目知识：`kind=new_fact`，其余 type
- ☐ 新增待办：`kind=new_todo`（还不是待办，入库后才有 #T 编号；会议行动项也在这组，来源行写「会议行动项，来自 M12《标题》（日期）」）
- ⏰ 定时任务：`kind=new_schedule`（确认后写入 `agent_schedules`）
- ⚖️ 说法不一致：带 `conflict` 的建议（2b 冲突回源），并列原说法、依据、新说法、出处和核对意见
- ✏️ 更新建议：`kind∈{update_fact,update_todo,supersede_fact}`（`field=note` 为追加进展）
- 👤 人员与组织：`kind∈{new_person,update_person}`，只有管理员审，只推给管理员
- 🗂 项目档案与干系人：`kind∈{update_profile,link_person}`（payload 带 `section="profile"`）；带 `new_person` 的 `link_person` 只有管理员审（`access.needs_admin`）
- 2b 资料吸收来的建议每条带出处（路径、资料日期、原文摘录）

## 界面用词（2026-12-08 定）

卡片、命令帮助、回执、PM手册和给模型的提示都按这张表用词，新功能沿用：

| 界面叫法 | 指什么 | 代码里 |
|---------|-------|-------|
| 待审建议 | AI 提出、等人确认的台账变更：新增待办、新增事项（风险、里程碑、决策等）、改已有条目、定时任务。点「入库」前不算数 | `candidates` 表，卡片20 |
| 收件箱 | `/inbox`，列出本人可审的全部待审建议 | `candidates.command` / `inbox_card` |
| 待办 | 已入库的台账待办，带 #T 编号，`/todo list` 查看 | `todos` 表 |
| 项目记忆 | 后台把待办和事项放在一起的那一页，原来的「知识库」和「待办」两页 | `static/admin.html`，`fact_kinds.board` |
| 风险问题 / 依赖 / 里程碑 / 决策 / 项目知识 | 后台事项的五类。决策是几个做法里选定的、以后可能会改；项目知识是谁负责什么、范围、流程这类固定情况。后台、飞书卡片、助手的答复都用这五个名字 | `fact_kinds.KINDS` |
| 行动项 | 会议纪要里的一条分工。先作为待审建议送审，入库后成为待办，并回填 `meeting_items.todo_id` | `meeting_items(kind=action)` |
| 到期提醒 | 工作日早上按截止日期列出待办的那张卡；和用户自己建的「定时任务」是两回事 | `due_reminder.py`，卡片26 |
| 今天的事 | 用无感支持的人收到的那条定时消息。里面只说事情本身，不出现这张表里的其他叫法和编号（`quiet.JARGON`） | `briefing.py`，卡片27 |
| 洗盘报告 | 每天或手动对一个项目的台账体检报告；提出的改动是普通的待审建议 | `project_reports`，`reports.py` |
| 启动清单 | 新项目要补齐的几项（档案、干系人、工作区等）和完成比例「就绪度」；用户自己的叫「上手清单」 | `onboarding.step`，卡片22 |
| 建档问题 / 待答问题 | 助手为补清单缺口提的问题，带 Q 编号 | `assistant_questions` |
| 接入 / 接入卡 | 把启动清单上线前就有的项目接进启动流程 | `adoption.py`，卡片25 |
| 台账体检 | 逐条看可能过时的待办和里程碑，选已完成、改期、作废、仍有效 | `adoption.CHECKUP`，卡片25 |
| 查漏 / 可能缺的 | 台账已经在用的项目，读几份当前资料，补台账里没有的，已有的事有新进展就追加一句；「可能缺的」是查库得来的线索，不一定真缺 | `coverage.py`、`bootstrap.filling`，卡片23、25 |
| 资料吸收 | 让 AI 读工作区里新增或改过的资料，提出待审建议。读之前先发确认卡，点「开始吸收」才调模型 | `absorb.py`、`absorb_runs`，卡片21 |

- **打开了无感支持的项目是例外**：给 PM 的消息和对话答复不用上表的内部叫法（洗盘、待审建议、入库、收件箱、吸收、分拣、台账……），按钮写「做完了 / 换个日子 / 不用做了 / 记下来 / 不用 / 关掉 / 还没完」。新功能要找这些 PM 时，不要自己发卡，用 `briefing.register` 交一类想问的事。
- 待审建议里的新待办叫「新增待办」或「新增待办的建议」，不单独叫「待办」；「候选」只在代码和设计文档里用，界面上不出现。
- 待审建议卡的动作统一为「入库」「忽略」；入库后行尾写「已入库：待办 #T12」「已入库：事项 #12」「已入库：定时任务 3」。
- `待审批` 是另一回事：账号注册和加入项目的申请。

## 已知坑
- **飞书一张卡最多 200 个元素、约 30 KB**：带 `tag` 的都按元素算（分栏、文字、按钮和按钮上的字），超过时整张发送失败。列表卡每条占 8 个，25 条就到顶；会随条数变长的卡片要分页或截断，测试用 `bootstrap_cards._elements` 和 `feishu.card_bytes` 量
- SSH 登录用 `duyingfang` 而非 `root`
- 飞书卡片回调响应 body 必须包含 `card.type="raw"` 和 `data` 包装层
- APScheduler 的定时任务在服务重启后重新注册，若服务在 09:00 后重启，当天洗盘+早报会跳过（次日才补跑）
- 飞书更新卡片消息：必须用 `PATCH /im/v1/messages/{id}`（不带 `/body`），`/body` 子路径只支持 text/post，不支持 interactive；schema 2.0 卡片更新时 config 中须加 `"update_multi": true`
- 飞书私聊文件下载依赖 `im:resource` 权限；开通后需用真实 `.md` 文件验证资源下载。其他文件类型和非 PM/管理员保持原行为。
- 公网 nginx/Cloudflare 网关必须把 `/api/ingest` 转发到业务实例；仅本机接口测试通过不代表豆包能从公网调用。
- 投递密钥不绑定项目。v1.23.0 起优先用网页端「个人密钥」生成（`pk_` 开头，只显示一次）；`INGEST_KEYS` 仍可用，生成可用 `python -c "import secrets; print(secrets.token_urlsafe(32))"`，写入服务器 `.env` 后重启服务。投递密钥只放在 `Authorization` 请求头，放进 URL 会返回 400；不要放进日志或仓库。
- `python -m intake check` 刻意不连接台账，因此不会执行关联会议、名称或别名分拣，报告注明「未连接台账，项目分拣未执行」。
- **scp 注意**：本地路径必须用正斜杠 `/c/Users/...`，反斜杠在 bash 中会导致 scp 静默失败
- AI 洗盘 `direct` 模式自动执行，请先用 `/review run report` 观察建议质量再切换；`report_only` 为默认推荐模式
- 飞书 `mentions` 字段中**没有 `is_bot` 属性**；判断 Bot 是否被 @需对比 Bot 自身 open_id（启动时由 `/bot/v3/info` 拉取，存于全局 `BOT_OPEN_ID`）
- 网页登录 v1.26.0 起经 Hub（`pm-web`），业务不再直连飞书 OAuth；没配 `HUB_URL`/`HUB_CLIENT_SECRET` 时登录页只有口令登录。`SESSION_SECRET` 未配置时每次重启生成新密钥（重启后需重新登录），生产建议在 `.env` 固定配置
- **`db.py` 查询函数须返回 `dict`**：`sqlite3.Row` 对象不支持 `.get()`，凡是 `fetchall()` 的函数若外部代码用 `.get()` 访问字段，必须加 `[dict(r) for r in ...]` 转换；`fetchone()` 用 `dict(row) if row else None`。`list_users()` 已修复（v1.2.1），新增查询函数注意遵守同一规范
- **换模型时同步 `model_context_tokens`**：压缩和停止阈值按这个窗口计算；窗口填大了会在模型侧报超长，填小了会过早压缩。DeepSeek 中文约 0.6 token/字。
- **同步阻塞的工具 handler 会被放进线程执行**（`asyncio.to_thread`），不要在 handler 里调用依赖事件循环的代码；需要异步时把 handler 写成 `async def`。
- **部署要带上 `agent.py`、`agent_tools.py`、`skills/`**：缺少 `skills/` 时只是没有可加载的方法，缺少前两个文件服务无法启动。
- **回退到 v1.7.1**：直接运行旧镜像即可，v1.8.0 的表和列都是新增；只想恢复整份台账注入时设 `agent_context=full`。
- **NAS 磁盘慢时容器冷启动慢**：2026-12-10 实测 `import main` 约 33 秒，business 从启动到就绪约 1 分 50 秒（同日另一次 32 秒）。`ship.py switch` 的就绪等待原为 55 秒，曾因此误判失败并回退（回退的容器同样慢，服务中断约 5 分钟）；`releases/admin-scope-93ed8ce/ship.py` 起放宽到 240 秒。切换前可先用 `docker run --rm … python -X importtime -c "import main"` 估一下冷启动时间。
- **切换前不能有还在跑的 `docker logs`**：2026-12-30 切到 v1.40.0 时，旧容器的程序已经退出，Docker 却一直没放开它，`inspect`、`network disconnect` 都卡住，`compose up` 停在 Recreate，助手停了约 11 分钟。当时有一条没读完的 `docker logs --since 10m` 还连着旧容器（NAS 上读业务日志经常很久不返回），很可能是它引起的，没有证实；事后停掉这条命令也没有放开。切换前先 `ps -ef | grep 'docker logs'` 确认没有自己留下的，读日志一律加 `timeout`。遇到时：先确认旧程序的进程没了、没有别的进程开着数据库，再 `docker start` 新容器的全名（`<旧容器编号>_pm-assist-business-1`，前面那段是旧容器的编号，不要单独拿来用），并结束 `ship.py`，免得它自动退回。收拾要重启 Docker（会停掉 NAS 上所有容器，要先问用户；用时和注意事项见下一条）：重启后确认旧容器没有跟着起来，按编号 `docker rm` 旧的，再把新的 `docker rename` 成 `pm-assist-business-1`。
- **重启 Container Manager 要留出半小时，中途不要重启 NAS**：停用约 6 分钟，启用 14–18 分钟（二十多个容器逐个拉起，2026 年 10 月以来 5 次都是这样），期间 NAS 上全部容器都停，`ssh nas-cf` 也断（cf-tunnel 自己就是容器）。一直显示「正在启动」不等于卡死，先看公网 `/app/login` 有没有从 502 变成 307。2026-12-30 为清掉卡住的旧容器重启 Docker，启用后还没全部拉起，NAS 又整台重启，之后 Docker 自动启动三次失败，直到手动启用；助手两段共停约 1 小时 46 分钟。
- **套件停用过的容器不会自己起来**：停用套件时 Container Manager 逐个明确停止容器，启用后按名单逐个启动；名单没走完就被打断，剩下的一直停着，写了 `restart: unless-stopped` 也没用。启用后对照停用前的 `docker ps` 逐个核对，缺的手动启动，先看 cf-tunnel。
- **Docker 每次重启后要重新放开 `docker.sock`**：它会变回只有 root 能用，执行 docker 报 permission denied，发版脚本也用不了。由用户在 PowerShell 里执行 `ssh -t nas-cf "sudo chown <NAS 账号> /var/run/docker.sock"`，自己输密码。不要用 `chmod 666`，那样 NAS 上任何账号都能控制 Docker。
- **不在 NAS 的内网时，别信本机对 NAS 内网地址的探测**：本机代理会替任何地址应答，端口显示「通」、SSH 一连就断都是假的。绕开代理（`ssh -b <网卡地址>`）再试。
- **停完容器不能马上看状态**：2026-12-30 第一次切 v1.41.1 时，`compose stop` 已经返回、容器也退出了，Docker 列出来的状态却晚了几秒还是「在运行」，`ship.py` 只看一次就当成停不掉而停手，助手停着没人启动，约 3 分钟后手动用原配置启动回来。`releases/say-means-done-ec32a89/ship.py` 起最多等 60 秒再判断。发布检查里的演练不包括「停线上容器」这一步。
- **发布包里的文件时间不能写成固定值**：Docker 按大小和修改时间判断文件有没有变，两版的时间都写成 0、大小又一样时（如 `VERSION` 从 1.11.0 改成 1.11.1），构建时会漏掉这个文件。2026-12-16 v1.11.1 第一次切换因此被 `live.py` 的版本检查拦下并自动退回。打包时用提交时间；`ship.py check` 自 v1.11.1 起用 `--no-cache` 构建，并逐个比对镜像和发布包里的文件（`FILES_OK`）。
- **本机导出发布文件会变成 CRLF**：本机 `core.autocrlf=true`，`git archive` 也按它转换。1.12.0 及以前的镜像里文件都是 CRLF（Python 照常运行），1.24.0 起改用 `git -c core.autocrlf=false archive`，全部运行文件按 `manifest.json`（sha256）与提交逐字节一致。NAS 宿主机是 Python 3.8，`ship.py` 要 `from __future__ import annotations`，不能用 3.9+ 的写法。
- **Windows 本地跑测试**：sqlite 连接要靠 `gc.collect()` 释放才能删临时目录（`tests/support.py` 已处理）；符号链接用例只在 Linux 执行。
- **线上表结构可能与 `init_db` 的建表语句不同**：`CREATE TABLE IF NOT EXISTS` 不改旧表，测试用的新库与线上库的列默认值会不一致。时间列尤其注意：`conversations`、`processed_events`、`agent_continuations` 默认 `CURRENT_TIMESTAMP`（UTC），facts、todos、meetings、agent_traces 等默认 `datetime('now','localtime')`，随容器 `TZ`。business 自 2026-12-02 起设 `TZ: Asia/Shanghai`；2026-11-28 迁入 NAS 至 12-02 09:34 之间，按本地时间写的列实为 UTC。读写时间前用 `sqlite_master` 查线上实际定义。
  - 发布检查自 `releases/schema-check-65ec44c/ship.py` 起在线上库副本上跑 `db.check_schema`：迁移后与内存里新建的表结构逐列、逐索引比较，缺表、缺列、缺索引或列定义不同就停止发布。线上已知的 3 处差异（`conversations.created_at`、`processed_events.created_at` 允许为空，后者按 UTC；`projects.updated_at` 默认值为 `''`）登记在 `db.KNOWN_SCHEMA_DRIFT`，都不影响读写；旧表 `knowledge_blocks`、`risks` 由迁移 `five_kinds`（v1.41.0）删除。新增列的迁移要在 `tests/test_schema.py` 的 `MIGRATED_COLUMNS` 里登记，测试会删掉这些列再跑 `init_db`，确认能补回来且定义与新建库一致。
- **SQLite `ALTER TABLE ADD COLUMN` 不能带表达式默认值**（如 `DEFAULT (datetime('now','localtime'))`），会直接报错。迁移先查 `PRAGMA table_info`，加常量默认值再回填，不要用 `try/except: pass` 吞掉。线上 `projects.updated_at` 曾因此一直缺失，`/admin project close|open|alias` 报错，2026-12-02 修复。

## 服务器当前状态
- **线上版本 v1.42.1**，业务镜像 `pm-assist:1.42.1-55df799`（2026-12-31 21:19 起）。后台「项目记忆」列表和详情共用操作，可按结果筛选、查看归档并重新打开。仅变更 `static/admin.html` 和 `VERSION` 两个运行文件，配置、挂载、数据库结构不变。备份 `backups/20261231T131739Z-pre-memory-actions-auj8nmpf`，回退在 `releases/memory-actions-55df799` 执行 `python3 ship.py rollback`，换回 `1.42.0-41a673b`，保留当前数据库。
- 上一版 `1.42.0-41a673b`（2026-12-31 07:04 起，发布目录 `releases/recheck-41a673b`，上一版 `1.41.1-ec32a89`）。读完资料再对一遍，备份 `backups/20261230T230212Z-pre-recheck-sfvolm7o`。
- 上一版 `1.41.1-ec32a89`（2026-12-30 23:34 起，发布目录 `releases/say-means-done-ec32a89`，上一版 `1.41.0-5374306`）。答复说「记下了」「发了卡片」却什么都没提交时，退回去补交；问「某件事该找谁」时也查别人名下的待办（见 CHANGELOG）。只换业务镜像，无迁移、无新依赖，`.env`、挂载和设置不变；备份 `backups/20261230T153343Z-pre-say-means-done-2rlqb5p9`，回退在发布目录执行 `python3 ship.py rollback`，只换镜像，不动数据库。21:42 第一次切换没成功，停了约 3 分钟，原因见「已知坑」。飞书里真人对话待验证。
- 上一版 `1.41.0-5374306`（2026-12-30 19:48 起，发布目录 `releases/five-kinds-5374306`，上一版 `1.40.0-411cc58`）：事项只剩五类，旧类型、`facts.dimension`、两张旧表和设置 `memory_five_kinds` 都清掉；查人时带出名下没完成的待办（见 CHANGELOG）。只换业务镜像，**有迁移 `five_kinds`**（启动时自动执行），无新依赖，`.env` 和挂载不变；备份 `backups/20261230T114733Z-pre-five-kinds-lsm_7k39`。回退在发布目录执行 `python3 ship.py rollback`：先停业务、撤回迁移，再换回 1.40.0，切换后新写的数据会保留；撤回失败时恢复切换前的备份，换下来的库留在备份目录的 `pm_assist.db.before-undo-*`。不能只改镜像名退回，1.40.0 读不了迁移后的库。飞书里真人对话和点按钮待验证。
- 上一版 `1.40.0-411cc58`（2026-12-30 14:34 起，发布目录 `releases/project-memory-411cc58`，上一版 `1.37.0-810f6f7`）：1.38.0（带着记忆看资料）、1.39.0（记忆自动更新低、中、高三档）、1.39.1（列表卡分页、菜单总有回应）、1.40.0（「项目记忆」一页、事项归成五类）一起上线（见 CHANGELOG）。只换业务镜像，无迁移（`init_db` 给 `absorb_runs` 补一列 `look`）、无新依赖，`.env` 和挂载不变；备份 `backups/20261230T062353Z-pre-project-memory-0r9dvalv`。设置只改了一项：719 的 `onboarding_core_roles` 去掉「发起人」（撤回：发布目录里对业务容器执行 `docker exec -i -e PYTHONPATH=/app <业务容器> python - undo < roles_719.py`）；`memory_auto_update` 用默认的「中」，`memory_five_kinds` 各项目都没打开。切换时旧容器停不掉，停机约 11 分钟；15:04 起为了清掉它重启 Docker 和 NAS，又停到 16:52。旧容器当天 17:20 已删，业务容器改回原名 `pm-assist-business-1`，`ship.py switch` 又能用了（v1.41.0 就是这样切的）。原因和收拾办法见「已知坑」。
- 上一版 `1.37.0-810f6f7`（2026-12-30 02:52 切换，发布目录 `releases/read-office-810f6f7`，上一版 `1.36.0-242412b`）：读 Word、Excel、PowerPoint、PDF 的正文（见 CHANGELOG）：对话里所有项目都能读，后台自动读只有打开无感支持的项目（目前只有 719）。只换业务镜像，新依赖只有 pypdf 7.4.2，无迁移，`.env`、挂载和设置不变；备份 `backups/20261229T185104Z-pre-read-office-me0o_e89`，回退在发布目录执行 `python3 ship.py rollback`，退回本身没有影响，但退回后再升上来会把原有的 PDF 当成新资料整份读一遍（副本上演练：38 份、约 47 万字，另有 4 份打开后读不了），所以再升上来之前要先处理好这件事，不要直接切。
- 上一版 `1.36.0-242412b`（2026-12-30 00:28 切换，发布目录 `releases/quiet-reads-all-242412b`，上一版 `1.35.0-c7223f4`）：无感支持的项目（目前只有 719）放进工作区的资料都读，微信聊天和通话转写也算，1.35.1 一起上线（见 CHANGELOG），只换业务镜像，无迁移、无新依赖，`.env` 和挂载不变；719 不吸收清单里的 `_微信聊天`、`*微信*` 已按用户 2026-12-29 的话去掉，敏感排除（两个受控资料库）保留。备份 `backups/20261229T162738Z-pre-quiet-reads-all-j0yg_0fq`；回退先把两条跳过加回去（发布目录里 `docker exec -i pm-assist-business-1 python - undo < read_all.py`），再执行 `python3 ship.py rollback`。第一次自动读（2026-12-30 6:30）待验证。
- 上一版 `1.35.0-c7223f4`（2026-12-30 00:00 切换，发布目录 `releases/quiet-finish-c7223f4`，上一版 `1.33.0-b4ae343`）：无感支持第 3、4 步，1.33.1、1.34.0 一起上线（见 CHANGELOG），只换业务镜像，无迁移、无新依赖，`.env`、挂载和设置不变；备份 `backups/20261229T155853Z-pre-quiet-finish-ihw5zgxd`，回退在发布目录执行 `python3 ship.py rollback`。会议按参会人自动归项目暂时几乎不起作用（回放 39 场归了 0 场，规则要两个不同的人）。飞书里真人对话和点按钮待验证。
- 上一版 `1.33.0-b4ae343`（2026-12-29 23:08 切换，发布目录 `releases/quiet-tracking-b4ae343`，上一版 `1.32.0-e6dcc98`）：无感支持第 2 步（见 CHANGELOG），只换业务镜像，无迁移（`init_db` 补 `workspace_files`、`clues`、`track_state` 三张表）、无新依赖，`.env` 和挂载不变；备份 `backups/20261229T150742Z-pre-quiet-tracking-zet59bx9`，回退在发布目录执行 `python3 ship.py rollback`。上线后 719 按用户在决定卡上的选择改成自动读资料（`absorb_mode=auto`，每天最多 20 次、200 万字，其中 5 次留给看文件名判断），当时路径里带「微信」的一律跳过，1.36.0 起改为都读；其他项目仍是 confirm。第一次自动读（2026-12-30 6:30）、第一次当场问和飞书里点按钮待验证。
- 上一版 `1.32.0-e6dcc98`（2026-12-29 22:36 切换，发布目录 `releases/quiet-support-e6dcc98`，上一版 `1.31.0-347bd01`）：无感支持第 1 步（见 CHANGELOG），只换业务镜像，无迁移（`init_db` 补一张表 `briefings`）、无新依赖，`.env` 和挂载不变；备份 `backups/20261229T143502Z-pre-quiet-support-hm87yaom`，回退在发布目录执行 `python3 ship.py rollback`。只有 719 打开了 `quiet_support`，并把每日读取上限设为 20 次、200 万字，`_微信聊天` 目录不吸收；`absorb_mode` 仍是 confirm，改自动要先问用户。第一条定时消息（2026-12-30 9 点）和飞书里点按钮待验证。
- 上一版 `1.31.0-347bd01`（2026-12-29 17:53 切换，发布目录 `releases/due-reminder-347bd01`，上一版 `1.30.0-81d857d`）：到期提醒（见 CHANGELOG），只换业务镜像，无迁移（`init_db` 补一张表 `due_reminders`）、无新依赖，`.env` 和挂载不变；备份 `backups/20261229T095118Z-pre-due-reminder-a3v0823g`，回退在发布目录执行 `python3 ship.py rollback`。719 和本田的 `due_reminder` 已打开，雅迪和全局值为关；第一张卡 2026-12-29 17:58 发送成功。飞书里点卡上的按钮、工作日 9 点的自动发送待验证。
- 上一版 `1.30.0-81d857d`（2026-12-28 21:16 切换，发布目录 `releases/chat-file-write-81d857d`，上一版 `1.29.0-e704753`）：飞书私聊和网页对话里也能新建、修改、移走项目文件，一律发确认卡（见 CHANGELOG），只换业务镜像，无迁移、无新依赖，`.env` 和挂载不变；备份 `backups/20261228T131528Z-pre-chat-file-write-x3ir21gt`，回退在发布目录执行 `python3 ship.py rollback`。真实模型使用效果和群晖上真正写一次文件待验证。
- 上一版 `1.29.0-e704753`（2026-12-28 18:20 切换，发布目录 `releases/workspace-admin-e704753`，上一版 `1.28.0-e2afc61`）：后台能改项目工作区设置、查看和撤回外部 AI 的文件改动（见 CHANGELOG），只换业务镜像，无迁移、无新依赖，`.env` 和挂载不变；备份 `backups/20261228T101859Z-pre-workspace-admin-quhek06r`，回退在发布目录执行 `python3 ship.py rollback`。719 已有可写挂载且写入为 confirm，用测试文件走一遍待做。
- 上一版 `1.28.0-e2afc61`（2026-12-28 16:07 切换，发布目录 `releases/mcp-workspace-e2afc61`，上一版 `1.27.0-06696a6`）：外部 AI 经 MCP 读项目文件（见 CHANGELOG），只换业务镜像，无迁移、无新依赖，`.env` 和挂载不变。2026-12-28 17:49 给 719 加了可写挂载（只有 719；`releases/write-mount-719`，备份 `backups/20261228T094648Z-pre-write-mount-719`），当天 719 的 `write_mode` 已打开为 confirm。发布检查 978 项测试在 Linux 通过，上线后 `live.py` 和公网 `/mcp`、`/api/ingest`（401）均通过，切换前备份 `backups/20261228T080624Z-pre-mcp-workspace-0171mmyf`，回退在发布目录执行 `python3 ship.py rollback`。真实客户端读文件待验证。
- 上一版 `1.27.0-06696a6`（2026-12-22 12:56 切换，发布目录 `releases/chat-projects-06696a6`，上一版 `1.26.0-7c18013`）：飞书群归入项目、claude.ai 能用修改类工具、Hub 回调不按主机白名单（见 CHANGELOG），一个数据迁移 `chatlog_links`，无新依赖，`.env` 不变。由发布目录的 `chain.sh` 在 NAS 上按顺序切换：Hub（12:53，app/ 里 3 个 `hub_oauth*.py`，`hub_config.json` 不变）、业务（12:56）、chatlog-mcp（12:56，`chatlog-mcp:0996ed5`，compose 加 `CHATLOG_PROJECTS_URL`），三步都一次通过；备份在 `backups/20261222T045241Z-pre-chat-projects-hub-*`、`T045352Z-…-business-*`、`T045602Z-…-mcp-*`，整体回退按倒序在发布目录执行 `python3 hubstep.py mcp-rollback`、`python3 ship.py rollback`、`python3 hubstep.py hub-rollback`。发布检查：业务 946 项（Linux）、Hub 128 项、chatlog-mcp 138 项测试通过，chatlog-mcp 用真实归档建的临时索引对账一致（34 个会话）；线上库副本上演练了迁移、后台和 PM 范围、密钥核对、群同步全流程（登记、项目开关、单独关闭、服务器上的本地关闭）和撤回迁移后旧镜像启动。上线后首次同步上报 34 个群，登记 0 个、随项目开放 0 个，本地开放的群仍是 0 个，所有项目「对 AI 开放聊天记录」都是关。待用户做：claude.ai 里删掉 PM 助理连接器重加（才会申请 pm.write）；后台「项目」页把群登记到项目、打开「对 AI 开放聊天记录」。
- 上一版 `1.26.0-7c18013`（2026-12-22 08:08 切换，发布目录 `releases/auth-simplify-7c18013`，上一版 `1.24.0-f51a939`）：1.25.0（各入口统一去重）和 1.26.0（认证精简）一起上线，无新依赖、无数据迁移。同一次按顺序更新了 Hub（08:01，app/ 里 5 个文件 + `hub_config.json` 加 `pm-web`）、chatlogger（08:04，NAS 检出到 `dbeba0c`，令牌改向 Hub 取）、业务（08:08，`.env` 加 `HUB_URL`、`HUB_CLIENT_SECRET`、`KEY_CHECK_CLIENTS`、`CHATLOG_MCP_URL`，删 `HUB_ADMIN_API_KEY`）、chatlog-mcp（08:09，`chatlog-mcp:dbeba0c`），四步都一次通过；各步备份在 `backups/20261222T0001…–0009…Z-pre-auth-*`，回退命令是发布目录里的 `python3 ship.py rollback`、`python3 hubstep.py hub-rollback|chatlogger-rollback|mcp-rollback`（按倒序）。发布检查：业务 925 项、Hub 124 项、chatlog-mcp 109 项测试在 Linux 通过，库副本上演练了经 Hub 登录、密钥核对和回退。上线后公网各入口（`/app/login` 跳 Hub 静默登录、`/api/keys/check`、`/mcp`、`/chatlog/mcp`、`/feed/*`、`/api/ingest` 401、`/hub/api/user-token` 404、chatlogger 跳 Hub）均符合预期。飞书里的人工验收待做：网页和 chatlogger 真实登录、30 天免登录、生成「聊天记录只读」密钥并在 Claude Code 或 Codex 里用。下次发版的模板见「部署信息」。
- 上一版 `1.24.0-f51a939`（2026-12-18 10:04 切换，发布目录 `releases/mcp-keys-f51a939`，上一版 `1.12.0-8465979`）：1.12.1–1.24.0 一起上线（操作层、洗盘运行记录、对话存档与个人记忆、MCP、发件箱、中性账号、视图、网页端对话、会议投递、WAL、个人密钥、日程订阅和只读看板），启动时执行 7 个数据迁移。新依赖 18 个 wheel 固定哈希离线安装（idna 3.16→3.22）。发布检查 845 项测试在 Linux 通过，线上库副本上演练了迁移、密钥/订阅/MCP 调用和回滚。一并配置 `.env` 的 `MCP_PUBLIC_URL`、`MCP_JWKS_URL`，Hub 资源 `https://pm.tmhcorps.cn/mcp`（pm.read、pm.write），网关 `/feed/` 关访问日志。第一次切换（09:57）因发布脚本取响应头分大小写误判，自动撤回迁移切回 1.12.0，修正后 10:04 第二次切换通过；切换前备份 `backups/20261218T020306Z-pre-mcp-keys-q2f_b12s`。上线后 `live.py`、公网 `/mcp`（401 带 resource_metadata）、`/.well-known/oauth-protected-resource/mcp`、`/feed/*`（401）、`/app/login`、`/api/ingest`（401）均通过。飞书里的人工验收（CHANGELOG 各版「验证」）待做。
- 上一版 `1.12.0-8465979`（2026-12-16 23:24 切换，发布目录 `releases/coldstart-ux-8465979`，上一版 `1.11.1-6801224`）：冷启动体验优化（先读后问、按阶段提问、表单式问答卡、查漏、请管理员处理、少推送，见 `docs/项目自动化/冷启动.md`「P5f」），不改表结构，加 2 个设置项（共 81 项）。真实模型查漏连跑 5 遍全过；发布检查 563 项测试在 Linux 通过，切换前备份 `backups/20261216T152416Z-pre-coldstart-ux-e4j3fnx3`。上线时 719 的「已有项目接入」已在后台设为「接入」，接入卡应随 2026-12-17 的早报发出（待确认）；雅迪、本田为关闭。下次发版以 `releases/coldstart-ux-8465979/ship.py` 为模板，测试目录不带 `test_hub_oauth*.py`。
- 上一版 `1.11.1-6801224`（2026-12-16 21:09 切换，发布目录 `releases/draft-merge-6801224`，上一版 `1.11.0-3292d95`）：只改起草档案的合并规则：重要资料优先，会随时间变的栏目才新的在前，具体角色优先于「核心成员」，放不下的内容在卡上写明；真实模型验收 5 遍全过。发布检查 533 项测试在 Linux 通过，切换前备份 `backups/20261216T130933Z-pre-draft-merge-q81jfhz1`。
- 上一版 `1.11.0-3292d95`（2026-12-16 12:44 切换，发布目录 `releases/coldstart-3292d95`，上一版 `1.10.1-ddf8c8e`）：上线冷启动 P5a–P5e（说明见 `docs/项目自动化/冷启动.md`）：新建的项目自动进入启动流程，已有项目的开关 `onboarding_mode`、`onboarding_existing_mode`、`absorb_requires_profile` 全部关闭；早报只发给负责该项目的人和 `NOTIFY_OPEN_IDS`。发布检查 527 项测试在 Linux 通过，库副本上新的定时推送不发任何卡片；切换前备份 `backups/20261216T044345Z-pre-coldstart-hbe1u15z`。真实模型验收一遍通过、一遍未过（见 CHANGELOG）。
- 上一版 `1.10.1-ddf8c8e`（2026-12-16 10:15 切换，发布目录 `releases/suggestion-scope-ddf8c8e`，上一版 `1.10.0-9a1c009`）：洗盘建议卡片按 `access.review_projects` 只发本人可审的项目，混排时每条注明项目。
- 上一版 `1.10.0-9a1c009`（2026-12-15 12:32 切换，发布目录 `releases/people-routing-9a1c009`，上一版 `1.9.8-93ed8ce`）：新增按参会人分拣（`roster.py`、`people.NameIndex`，见 `routing.route`），默认只记录（`routing_people_mode=shadow`），归属不变，待分拣卡多一行「参会人」；一并带上表结构比对补丁（`909e691`）。发布检查 317 项测试在 Linux 通过，线上库副本上表结构无缺失、21 场会议重新分拣没有一场按参会人归入；上线后 `live.py`、公网 `/api/ingest` 和未登录的后台接口（401）均通过，切换前备份 `backups/20261215T043051Z-pre-people-routing-zuemwyje`。只记录约一周（到 2026-12-22 左右）后，看分拣历史的 `detail.people` 和 `python -m evals.routing` 再定阈值和是否改为「只给模型线索」。飞书现场效果待验证。
- 上一版 `1.9.8-93ed8ce`（2026-12-10 12:05 切换，发布目录 `releases/admin-scope-93ed8ce`，上一版 `1.9.7-2509383`）：本版后台按项目收权限（见「Web 后台权限（v1.9.8）」）：PM 只看、只改自己负责的项目，共用预设只读，日志、组织、配置、改用户只给管理员，角色每次按库里的账号判断。发布检查 286 项测试在 Linux 通过，在线上库副本上以管理员和每个 PM 调后台接口核对范围；上线后 `live.py`、公网 `/api/ingest` 和未登录的 `/admin/api/facts`、`/admin/api/me`（401）均通过，切换前备份 `backups/20261210T040528Z-pre-admin-scope-e1xgvtk2`。第一次切换（09:52）因新容器 55 秒内没就绪自动回退，服务中断约 5 分钟；就绪等待放宽到 240 秒后第二次切换成功。
- 上一版 `1.9.7-2509383`（2026-12-10 09:43 切换，发布目录 `releases/extract-scope-2509383`，上一版 `1.9.6-2534009`）：本版收紧资料吸收的提取范围并做成后台设置（「资料吸收」组新增「提取范围：该提的」「提取范围：不该提的」「每次最多提几条」，注册表新增 `lines` 多行类型，共 37 项），输出被截断时取已完整的变更不再拆批；待审建议卡批量按钮写明处理了几项、之前已处理几项，收件箱式卡片点完后保留「下一批」。起因是首日用户看过的 20 条建议全部忽略，且约 6 次调用因思考加输出超过 8000 token 被截断。发布检查 279 项测试在 Linux 通过，线上库副本上演练了改提取范围和批量忽略；上线后 `live.py`、公网 `/api/ingest` 和 `/admin/api/settings`（401）均通过，切换前备份 `backups/20261210T014315Z-pre-extract-scope-tkc6r2uq`。下次发版以 `releases/extract-scope-2509383/ship.py` 为模板。
- 上一补丁 `1.9.6-2534009`（2026-12-10 09:19 切换，发布目录 `releases/absorb-fix-2534009`，上一版 `1.9.6-192139e`）：本补丁只换 `absorb.py`：解绑或关掉模型读取的项目不再出吸收计划，发确认卡、点「开始吸收」和 `/absorb run` 也先确认项目可读（`absorb.unreadable`）。发布检查 271 项测试在 Linux 通过；上线后 `live.py` 和公网 `/api/ingest` 均通过，切换前备份 `backups/20261210T011937Z-pre-absorb-fix-tfa7u0bj`。本版 `ship.py` 起切换前先检查没有排队或进行中的资料吸收（重启会把进行中的标为失败），迁移演练的沙箱也带 work 根目录的只读挂载；下次发版以它为模板。
- 上一版 `1.9.6-192139e`（2026-12-09 22:55 切换，发布目录 `releases/org-admin-192139e`，上一版 `1.9.5-ab77da8`）：本版新增后台「组织」页（仅管理员）：多层树、拖动改挂、编辑名称/所属/职务/上级/别名、加下级、停用；`people.py` 的 `add_node` / `change_node` / `remove_node` / `tree` 由 `/admin org` 命令和 `/admin/api/org` 接口共用同一套规则。发布检查 270 项测试在 Linux 通过，并在线上库副本上做了一次组织改动往返；上线后 `live.py`、公网 `/api/ingest` 和未登录的 `/admin/api/org`（401）均通过，切换前备份 `backups/20261209T145455Z-pre-org-admin-1relz2z5`。线上 12 名人员仍未归属、未设上级，可在后台「组织」页拖进树里。
- 上一版 `1.9.5-ab77da8`（2026-12-09 22:31 切换，发布目录 `releases/absorb-2b-ab77da8`，上一版 `1.9.4-b8d6391`）：本版新增温故知新 2b 资料吸收（`absorb.py`，见「资料吸收（温故知新 2b）」）：每天 06:30 扫描后给有改动资料的项目发「📚 资料吸收」确认卡，点「开始吸收」才调模型，结果进待审建议；新表 `absorb_runs`，facts/todos 加 `last_verified_at`，后台「资料吸收」组 9 项设置，`/absorb run`。发布检查 266 项测试在 Linux 通过，线上库副本迁移两遍正常；上线后 `live.py`、公网 `/api/ingest` 和 `/admin/api/settings`（401）均通过，切换前备份 `backups/20261209T143124Z-pre-absorb-2b-ij1cuea5`。上线时 719 待读 221 份约 68 万字（约 35 次调用，按默认上限约 4 天）、本田 6 份约 5.3 万字。2026-12-10 杜莹芳点卡完成两个项目的首次吸收：719 用满当天 10 次调用读约 7.1 万字、提出 29 条，本田 10 次约 9.4 万字、24 条（记有一批模型输出被截断）；提取质量（准确率 ≥70%、召回 ≥60%）待验收。本版起上传发布包改用 `cat 包 | ssh nas-cf 'cat > …'` 并核对 md5（`< 包` 重定向曾传成空文件）。
- 上一版 `1.9.4-b8d6391`（2026-12-09 20:55 切换，发布目录 `releases/settings-registry-b8d6391`，上一版 `1.9.3-5b2f4b8`）：本版新增运行参数注册表（`settings.py`，见「运行参数注册表」）：后台「配置」页列出全部 25 项运行参数，带类型、范围、单位、默认值和恢复默认，修改记在新表 `setting_changes`；后台设置接口只给库里仍是 active 的 super_admin；`main.py` 的洗盘模式、历史条数、轨迹保留天数也改走注册表。发布检查 249 项测试在 Linux 通过，并在线上库副本上跑了两遍 `init_db`、用注册表读出全部线上设置（只有 `todo_open_limit=50`、`nightly_review_mode=report_only` 改过，无无效值）；上线后 `live.py`、公网 `/api/ingest` 和未登录的 `/admin/api/settings`（401）均通过，切换前备份 `backups/20261209T125554Z-pre-settings-registry-z7trz8ux`。本版 `ship.py` 起迁移演练会先设占位的 FEISHU_*/OPENROUTER 环境变量，才能导入 `ai_client`。后台配置页现场效果待验证。
- 上一版 `1.9.3-5b2f4b8`（2026-12-09 20:00，发布目录 `releases/slash-commands-5b2f4b8`，上一版 `1.9.2-cc14173`）：本版新增斜杠命令注册表（`commands.py`）：每个命令在 `main.py` 的「命令表」区块登记一次，分发、权限与私聊提示、`/help`（含快捷菜单）、打错命令和子命令时的建议都读这张表；像命令的消息不再交给 AI（贴 NAS 路径除外），修复 `/todos` 被当成 `/todo` 新建待办、`/statusx` 被当成 `/status`；新增 `/help 命令名` 和 `/命令 help`。发布检查 239 项测试在 Linux 通过，并在线上库副本上跑了两遍 `init_db`；上线后 `live.py` 和公网 `/api/ingest` 均通过，切换前备份 `backups/20261209T120019Z-pre-slash-commands-8g2n46zq`。飞书现场效果待验证。
- 上一版 `1.9.2-cc14173`（2026-12-09 18:09，发布目录 `releases/org-tree-cc14173`，上一版 `1.9.1-31b479c`）：组织结构改为一棵树：单位 → 部门（可多层）→ 人员，人员加上级 `manager_id`（可跨部门），`/admin org` 新增 `show` / `move` / `rename` / `remove` / `manager` / `title` 且 `list` 完整多层缩进，`query_people` 返回单位、部门、上级、下属；`init_db` 加 `manager_id` 列并把 `client_org` 并入单位。发布检查 216 项测试在 Linux 通过，并在线上库副本上演练了迁移（`ship.py check` 的 `migrate_dry_run`，以本版为模板）；上线后 `live.py` 和公网 `/api/ingest` 均通过。线上 12 名人员都还未归属、未设上级，需用 `/admin org move` / `manager` 补。
- 上一补丁 `1.9.1-31b479c`（2026-12-08 18:07，发布目录 `releases/wording-31b479c`，上一版 `1.9.1-5cf4e26`）：只改文案：统一「待审建议」「收件箱」「待办」「行动项」的叫法（用词表见「界面用词」），待审建议卡分组改为「新增待办」，洗盘卡改称洗盘建议。发布检查 210 项测试在 Linux 通过；上线后 `live.py` 和公网 `/api/ingest` 均通过。本版起 `ship.py` 按 work 根目录检查挂载。
- 上一版 `1.9.1-5cf4e26`（2026-12-08 16:03，发布目录 `releases/absorb-5cf4e26`，上一版 `1.9.0-072249b`）：温故知新 2a 资料登记与每日扫描（`sources.py`、`source_items` / `source_scans` 表、`project_workspaces` 加 `owner` / `absorb_skips`、`/absorb` 命令、每天 06:30 扫描，不调模型），`people.find_user` 取代 `main._find_admin_user`。发布检查 210 项测试在 Linux 通过；上线后 `live.py` 和公网 `/api/ingest` 均通过。首次扫描 719 用时 61.6 秒：登记 620 份 md/txt，待吸收 221 份约 67.8 万字，30 天前的 397 份约 331.2 万字，读取失败 2 份。2b 的用量上限看几天 `/absorb` 的每日改动量后再定。
- 上一补丁 `1.9.0-072249b`（2026-12-08 14:14，发布目录 `releases/card-timeout-072249b`，上一版 `1.9.0-e9196c1`）：`/admin user` 各子命令可按姓名或 open_id 指定用户，`list` 显示完整 open_id；审核卡和分拣卡点击在线程里处理、2.5 秒未完成先回 toast 再原地更新卡片（`main._answer_in_time`），事件去重改为 `db.claim_event` 并移出事件循环；卡片不再显示内部 C 编号。发布检查 201 项测试在 Linux 通过。
- 上一补丁 `1.9.0-e9196c1`（2026-12-08 13:40，发布目录 `releases/join-multi-e9196c1`，上一版 `1.9.0-8eced54`）：`/join` 加入一个或多个项目、原项目保留，创建项目审批卡只有管理员能点。发布检查 190 项测试在 Linux 通过。
- 上一版 `1.9.0-8eced54`（2026-12-08 12:12，发布目录 `releases/inbox-multiproject-8eced54`，上一版 `1.8.2-b0079e4`）：温故知新第 1 阶段（`ledger.py` 写入目标注册表、`candidates.py` 待审队列与统一审核卡、会议行动项按项目推送、`/inbox`）和一人多项目（`user_projects`、`/project` 切换、`/admin user addproject|dropproject`）。发布检查 186 项测试在 Linux 通过；上线后 `live.py` 和公网 `/api/ingest` 均通过。切换时 719 有 10 条未关联的会议行动项，杜莹芳已加入 719（已解决审核人缺失），建议已推送。飞书现场效果待验证。
- 上一补丁 `1.8.2-b0079e4`（2026-12-02 11:21）：关闭「默认」项目，未绑定用户解析为已关闭的保留项目；分拣只给本人项目；修复 `projects.updated_at` 缺列；164 项测试通过。
- 上一补丁 `1.8.2-6e35b7f`（2026-12-02 09:50）：回放给模型的用户消息带北京时间的发送时间，business 加 `TZ: Asia/Shanghai`；161 项测试通过。`1.8.2-588a674`（2026-12-01 17:26）：模型判断与工作无关的资料转人工分拣，待分拣卡去掉「私人」；158 项测试通过。`1.8.2-b2b9929`（16:34）：模型分拣结束后原地更新登记回执。`1.8.2-15b691d`（15:58）：管理员在对话中按本人项目的 PM 取数。飞书现场效果待验证。
- 上一版 v1.8.2（`1.8.2-e44fd0d`，2026-12-01 14:38）：发布检查 146 项测试通过；真实模型回放 v1.8.0 与 v1.8.2 两套题集 19 题全部达标且无泄露，答复规范符合率 47/69。
- Web 后台地址：`https://pm.tmhcorps.cn/admin/`（登录页 `/app/login`：飞书授权或登录名口令，super_admin / pm 可访问；v1.9.8 起 PM 只看、只改自己负责的项目）
- 成员网页端：`https://pm.tmhcorps.cn/app/`（v1.19.0 起，成员和不用飞书的账号都能登录；飞书消息里的人经 `accounts.from_feishu` 换成账号编号）
- Web 后台头部显示当前版本号（`/api/version` 接口读取 VERSION 文件）
- Web 后台支持完整 URL 路由：tab 切换和编辑框均同步地址栏，支持浏览器前进/后退，可直接分享 `?tab=facts&edit=82` 深链
- `init_db()` 自动创建所有表、索引、幂等执行种子数据，**无需手动迁移**（seed.py / seed_yadi.py / migrate_v2.py 均已内化删除）
- 首次启动：自动创建 users/projects 表并种入「雅迪」项目；ADMIN_OPEN_IDS 用户首次发消息时自动注册为 super_admin
- DB 每日 03:00 自动备份到 `/state/backups/`（NAS 上 `business/backups/`），保留最近 7 份；收件原件同时增量镜像到 `backups/intake/`
- Docker 容器 `restart: unless-stopped`，NAS 重启后自动恢复

> 历史版本部署记录见 `CHANGELOG.md`；面向 PM 用户的操作手册见 `PM手册.md`（新增命令或交互变更时同步更新）

### Auth Hub

- `hub_main.py`（容器 `pm-assist-hub-1`）独立于业务进程，代码从 `./app` 只读挂载，更新代码后只重建 hub。接口、授权模式（`tokens`：legacy / hub / none）、单点登录、续期和部署顺序见 `HUB_API.md`。
- 飞书授权按人一份存在 `hub_tokens.sqlite3`（线上 `hub/`，权限 `0600`），需使用 SQLite backup API 随服务备份，不进入 Git。应用不存令牌，用时经 `/hub/api/feishu-token` 现取；Hub 每小时给最近 30 天用过的人续期。
- 保持单个 uvicorn 进程，同一用户的现取令牌、后台续期、授权交付和旧客户端刷新共用续期锁。同步处理函数要取请求时直接声明 `request: Request` 参数，不要放进全局变量（并发时会读到别人的 Cookie，审查 v1.26.0 时拦下过一次）。
- 管理员取令牌的后台接口（`HUB_ADMIN_API_KEY`）和 `tools/` 里的两个取令牌脚本 v1.26.0 已删除。
- 测试：`python -m unittest discover -s tests -p 'test_*.py'`。
- 回调地址不按主机白名单限制（v1.27.0）：自己注册的客户端回调可以是任意 https 或本机地址，描述链接接入的客户端可以来自任何公网 https 网站（取描述前确认解析出的地址都是公网地址）；把关靠同意页（写明客户端来源、发送地址，非预先登记的另有提醒）和本人点「同意」。`oauth.redirect_hosts`、`trusted_client_hosts` 已不起作用。连接 AI 客户端只认飞书，登录名口令不并入 Hub（2026-12-22 定）。
- OAuth 2.1 授权服务器（MCP 客户端登录）：claude.ai、Claude Code 等用飞书账号登录，拿 JWT 访问 chatlog-mcp、PM 助理自己的 MCP（`/mcp`，v1.17.0）等资源。模块分工、端点、安全要点、钥匙轮换和部署事项见 `HUB_API.md`「OAuth 2.1 授权服务器」。在 `hub_config.json` 的 `oauth` 段开启，没有这一段时端点都是 404。

## 待开发
完整排期见 `docs/项目自动化/实施与验收计划.md`「建议开发顺序」；编码助手通用规则见 `AGENTS.md`。
- [x] systemd 自动重启（用户态 systemd 服务，已实现）
- [x] Web 后台登录认证（v1.26.0 起经 Hub 单点登录，super_admin / pm 角色可访问）
- [x] 认证精简（v1.26.0，2026-12-22 上线）：飞书令牌只放 Hub、网页经 Hub 单点登录、个人密钥合成一种，一并删掉没人用的 Hub 管理员取令牌接口（`HUB_ADMIN_API_KEY`）；飞书里的人工验收待做
- [ ] 后台可视化配置（2026-12-09 盘点 38 类配置内容，后台可改的 11 类）：P0 运行参数注册表（v1.9.4）→ P1 组织结构树（v1.9.6，后台「组织」页）、后台权限按项目收口（v1.9.8）、工作区读取规则与资料作者、用户多项目、项目与群聊绑定 → P2 列表面板注册表（定时任务、收件箱、会议、资料登记、后台任务、AI 轨迹、部署配置只读）→ P3 调度时间可配、早报接收人迁入后台（待用户决定）。清单见 Claude 文档「pm-assist 后台可视化配置：盘点与补齐方案」
- [ ] 冷启动（吸收方案 P5，需求见 Claude 文档《pm-assist 冷启动改善方案》，进度见 `docs/项目自动化/冷启动.md`）：P5a 平台底座（项目级设置、项目档案、干系人、`projects.create` 收口、后台「项目」页）→ P5b 启动清单与问答建档 → P5c 起草档案与基线建档→ P5d 新 PM、交接与试用期（P5a 到 P5e 已随 v1.11.0 上线；P5c 的真实模型验收：v1.11.0 一遍通过、一遍漏了目标，v1.11.1 合并修复后 5 遍全过，P5d 的首周采纳率待真实项目验收）→ P5e 已有项目接入（默认 off；库副本分类：雅迪 B、719 C、本田 A，待用户核对）→ P5f 体验优化（v1.12.0；查漏已用真实模型在合成项目上验收，真实项目待接入后看）
- [ ] 温故知新（1 待审队列与统一审核卡（v1.9.0 已上线）→ 2 知新：2a 资料登记与每日扫描（v1.9.1）→ 2b 带着记忆读材料（含吸收前确认卡、冲突回源和台账缺口，v1.9.5 已上线，待用真实模型在 719 首次建档验收）→ 3 温故：冲突裁决与印证 → 4 自省并入：完整度检查与洗盘），需求见 `docs/项目自动化/温故知新.md`；替换资料完整度感知原 A/B
- [ ] 资料完整度感知（C 人员与一致性 → D 成稿与附件；A/B 已并入温故知新），需求见 `docs/项目自动化/资料完整度感知.md`
- [ ] 记忆与会话存档（A 会话存档与检索，`/clear` 不再删除 → B 个人记忆，即时写入 → C 后台提炼与整理），需求见 `docs/项目自动化/记忆与会话存档.md`
- [ ] 聊天记录接入（采集端给每条消息编位置索引，按 `pm-chat/1` 上传到历史对话库；微信先由 PC 小上传器直接上传（2026-12-03 确定）：A pm-assist 历史对话库 → B PC 小上传器 → C 事项进候选池；飞书群上传等出现项目群再做），需求见 `docs/项目自动化/聊天记录接入.md`
- [ ] fact 正文重写：低质量描述生成结构化改写建议，建议走确认卡片，不直接自动覆盖
- [ ] 多人协作卡片同步：同一批清洗建议或待分拣卡片任意一人处理后同步刷新其他人卡片状态（当前使用率不高，暂缓）
- [x] v1.8.1 补丁：每日备份加入收件原件；已有卡片动作（注册审批、建议卡、洗盘卡、澄清卡）校验点击人
