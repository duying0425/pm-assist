# pm-assist 项目上下文

## 项目定位
东软睿驰自动驾驶团队内部飞书PM助手Bot。帮助新人PM处理项目协调、客户沟通、风险管理等日常工作。通过飞书@Bot方式交互，目标"越用越好"。

## 用户信息
- 公司：东软睿驰（Neusoft RuiChi），自动驾驶团队
- 角色：PM，项目负责人，内部工具开发决策者
- 技术背景：有服务器运维能力，了解基本开发概念，非专业开发者
- 管理员：杜莹芳（`ou_d1ccad1071d7daf767337953ffeb317a`）、佟海鹏（open_id 待补充）
- 多管理员配置：在 `.env` 的 `ADMIN_OPEN_IDS` 中逗号分隔，如 `ou_xxx,ou_yyy`
- 协作风格：直接给可运行代码；说"你决定"时直接选最优方案执行，无需再问

## 部署信息
- 服务器：SSH 配置名 `aliyun`（本地 `~/.ssh/config` 中预设），用户 `duyingfang`，Ubuntu 24.04
- 项目目录：`~/pm-assist`（虚拟环境在 `~/pm-assist/venv`）
- 服务管理：systemd 用户服务（`~/.config/systemd/user/pm-assist.service`），开机自启
- 日志：`~/pm-assist/logs/app.log`（systemd 直接追加，无需 nohup 重定向）
- 公网地址：`https://pm.tmhcorps.cn`（Cloudflare 代理 HTTP→HTTPS）
- nginx 配置：`/etc/nginx/conf.d/apps.conf`（与 chat.tmhcorps.cn 共用）
- 飞书 Webhook：`https://pm.tmhcorps.cn/webhook/feishu`
- .env 位置：`~/pm-assist/.env`（含 FEISHU_APP_ID/SECRET/TOKEN、OPENROUTER_API_KEY、ADMIN_OPEN_IDS、NOTIFY_OPEN_IDS、SESSION_SECRET、ADMIN_REDIRECT_URI）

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
- 必须守住：项目权限、路径安全、敏感排除、只读挂载、写入走审批、资料不是指令。
- 边界挂在工具运行时上（`agent.PRE_HOOKS` / `POST_HOOKS`、`offer`、`resolve_project`、`workspace.check_relative`），handler 只做业务；加工具只加一个 `@tool` handler。
- 写入类工具只生成提案（`mode="ask"`，确认卡片后才执行）；绑定、解绑、模型开关不注册给模型。
- 形状固定的流程（洗盘、早报、状态汇报、对照汇总、写回审批）留在代码编排里，开放式问答才进统一循环。
- 预算按模型窗口计（`usage.prompt_tokens`，`model_context_tokens`），先压缩旧工具结果再停止。

## Agent 运行结构（v1.8.0）
- 入口：`main._agent_turn` → `ai_client.converse` → `agent.respond` → `agent.run_loop`。私聊、群聊、澄清卡回调、定时任务都走这里；后台任务和子代理走 `agent.run_task`（只读工具、独立上下文）。
- 工具：`agent_tools.py`（`list_directory`、`find_files`、`read_document`、`search_text`、`workspace_status`、`preview_edit`、`query_todos`、`query_facts`、`propose_ledger_changes`、`schedule_task`、`ask_user`、`update_plan`、`load_skill`、`delegate`、`start_background_task`）。文件工具只在私聊、PM/管理员、项目开启模型读取时提供；群聊只有台账和交互工具；成员只有 `query_facts`（里程碑、人员、相关方、知识）。
- 技能：`skills/*.md`（frontmatter 含 name、description、可选 roles），名称进系统提示，全文用 `load_skill`。
- 系统提示只注入角色、规则、时间、可访问项目、预设假设和台账概况（`db.get_context_overview`）；细节由模型按需查询。`agent_context=full` 可恢复整份台账注入。
- 历史：`conversations` 的 `project`、`uses_files`、`trace` 列；`agent.history_messages` 按当前权限过滤并附工具轨迹；`conversation_summaries` 保存窗口外对话的摘要。
- 审计：`agent_traces`（不含正文），`/admin trace [轮数]` 查看；回放：`python -m evals.run`。
- 详细说明、权限矩阵和可调参数见 `docs/项目自动化/Agent开发原则与简化指导.md`「v1.8.0 实现说明」。

## 服务管理规范
用**用户态 systemd**运行（`~/.config/systemd/user/pm-assist.service`），开机自启，崩溃自动恢复。
- 重启：`systemctl --user restart pm-assist`
- 状态：`systemctl --user status pm-assist`
- 日志：`journalctl --user -u pm-assist -f`（或直接看 `logs/app.log`）
- 部署新代码后：`scp` 上传文件，然后 `systemctl --user restart pm-assist`
- 早报推送由 APScheduler 内置于 FastAPI 处理（早报卡片构建逻辑已内联至 main.py，notify.py 已删除）

## 版本管理
- 版本号存于 `VERSION` 文件（当前 `1.8.0`），语义化：`major.feature.patch`
- 飞书发 `/version` 可查询当前运行版本
- 每次部署前修改 `VERSION`，本地 `git tag vX.Y.Z && git push --tags`，scp 时一并上传

## 开发工作流程
1. 本地修改代码 + 更新md（版本号、功能描述、已知坑、履历）
2. `git commit`（本地提交）
3. `scp` 推送到服务器，`systemctl --user restart pm-assist`，飞书测试验证
4. 测试通过后 `git push` 推送到 GitHub

## 代码结构
```
pm-assist/
├── README.md        # 项目主说明文档（定位、架构、安装与部署说明）
├── CLAUDE.md        # 面向开发者的系统架构、接口规范与运维手册
├── PM手册.md        # 面向 PM 用户的操作手册（命令速查、使用场景说明，随功能更新同步维护）
├── CHANGELOG.md     # 版本部署记录（每次发版更新）
├── VERSION          # 版本号文件，格式 x.y.z
├── main.py          # FastAPI 主入口，Webhook 处理，管理员命令，卡片回调，/todo 命令，_agent_turn 对话入口
├── agent.py         # Agent harness：工具循环、注册表、钩子、预算与压缩、计划、技能、历史、子代理
├── agent_tools.py   # Agent 工具 handler（文件、台账、建议卡、澄清、计划、技能、子代理、后台、定时）
├── agent_work.py    # 后台任务队列与推送、对照汇总与独立复核、定时任务
├── workspace.py     # 项目工作区配置、路径边界、敏感排除、查找/读取/检索、/workspace 命令
├── ai_client.py     # 角色文本与模型参数、converse 入口 + 洗盘(nightly_review) + 状态汇报 + 分解(decompose_risk)
├── skills/          # 按需加载的工作方法（Markdown）
├── evals/           # 真实模型回放题集、脱敏样本和运行器（python -m evals.run）
├── feishu.py        # 飞书 API：send_reply/send_reply_to_user（统一出口）、所有卡片 builder、卡片响应格式
├── db.py            # SQLite CRUD：四层数据（assumptions/org_units/facts/todos）+ 用户/项目 + 历史/审计/定时任务
├── web_admin.py     # Web 管理后台 REST API（FastAPI Router，挂载于 /admin）
├── config.py        # 环境变量加载（从 .env 读取）
├── static/
│   └── admin.html   # Web 管理后台单页 UI（纯 HTML/CSS/JS，无外部依赖）
├── deploy/
│   ├── nginx.conf        # nginx 站点配置模板
│   ├── pm-assist.service # systemd 用户服务文件（已部署到 ~/.config/systemd/user/）
│   ├── setup.sh          # 一键部署脚本
│   └── start.sh          # 启动脚本
├── backups/         # DB 每日自动备份（03:00 执行，保留最近 7 份，服务器上）
└── logs/app.log     # 运行日志（服务器上）
```

## 数据库结构

### Layer 0：预设假设 `assumptions` 表

部门公认的背景知识，每次 AI 对话**自动注入**，无需用户提及。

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
type        TEXT    -- company|dept|team|role|client_org|person
name        TEXT
parent_id   INTEGER -- 父节点 ID，NULL 表示根节点
feishu_id   TEXT    -- 飞书 open_id 或 group_id（可选）
attributes  TEXT    -- JSON，存储额外属性（如 lead、domain）
active      INTEGER -- 1=启用, 0=停用
created_at  TEXT
```

`type=person` 由系统自动写入：飞书消息中 @某人 时，open_id ↔ 姓名自动缓存至此表。

### Layer 2：项目事项 `facts` 表

```
id          INTEGER PRIMARY KEY
type        TEXT    -- 子类型（见下）
dimension   TEXT    -- 一级维度（自动从 type 计算）
title       TEXT
body        TEXT    -- AI追加更新时末尾追加"[日期 更新] 内容"保留历史
status      TEXT    -- active（默认）| resolved | archived
priority    TEXT    -- high|medium|low
owner       TEXT
due_date    TEXT
project     TEXT    -- 默认 yadi
source      TEXT    -- seed|manual|ai
created_at / updated_at
```

**type → dimension 映射**：
| type | dimension |
|------|-----------|
| risk / issue / blocker / dependency | risk |
| milestone | schedule |
| decision / process | decision |
| team | resource |
| client / org | stakeholder |
| knowledge | scope |
| report | system（内部，不对外展示） |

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
source_fact_id  INTEGER -- 来自哪个 risk/issue/blocker（FK facts.id，可为空）
plan_id         INTEGER -- 挂到哪个里程碑（FK facts.id type=milestone，可为空）
source          TEXT    -- manual | ai
created_at / updated_at
```

**关联关系**：`source_fact_id` → 追溯源头风险；`plan_id` → 挂载到一级里程碑；两者均为空 → 独立待办。

**AI 上下文**：注入未完成 todo（最多30条）+ 近14天已完成（最多10条），均带时间和追溯信息。

### 用户与项目表

**users**
```
open_id / name / role(super_admin|pm|member) / project / status(pending|active|rejected|inactive)
```

**projects**
```
name / description / created_by / active / updated_at
```
默认种入「雅迪」项目；`init_db()` 自动处理 updated_at 列升级（幂等）。

### 其他表

**conversations**：`id / chat_id / role(user|assistant) / content / project / uses_files / trace / created_at`，按 chat_id 隔离，`/clear` 清空。`project` 记录消息涉及的项目（多项目逗号分隔），`uses_files` 标记用过项目文件，`trace` 是工具轨迹附注（不含正文）；加载历史时按当前权限过滤。

**conversation_summaries**：`chat_id / summary / upto_id / projects / uses_files`，历史窗口外消息的自动摘要，`/clear` 清空。

**agent_traces**：`turn_id / chat_id / open_id / project / depth / round / tool / call_id / args / status / result_chars / duration_ms / prompt_tokens`，每次工具调用一行，每轮对话一行 `tool='__turn__'` 汇总；不含正文，默认保留 30 天。

**agent_schedules**：`chat_id / open_id / project / prompt / rule / next_run / status / last_run / runs`，确认后的定时任务。

**project_workspaces**：`project_id / node / root_alias / model_read / excludes / updated_at`，每个项目唯一生效的工作区配置。

**workspace_jobs**：后台任务（含父子依赖、租约、`notified` 推送标记）。`workspace_selections` 自 v1.8.0 起不再读写，保留供回退。

**pending_notes**（TTL 30 分钟）：`chat_id(PRIMARY KEY) / items_json / created_at`。同一张表用 key 前缀存四种 pending：AI建议/todo确认/洗盘合并/洗盘清洗。

**processed_events**：`event_id(PRIMARY KEY) / created_at`，飞书事件去重。

**system_settings**：`key / value / updated_at`，当前使用项：`nightly_review_mode`（`report_only` 默认 | `direct_cleanup`）；`ai_model`、`chat_max_tokens`、`chat_timeout`、`max_history`；v1.8.0 新增 `agent_max_rounds`、`agent_calls_per_round`、`agent_seconds`、`model_context_tokens`、`agent_result_chars`、`agent_context`（overview | full）、`workspace_model_read_default`、`agent_trace_days`。

**chat_bindings**：`chat_id(PRIMARY KEY) / project / created_at`，群聊 ID 与项目的绑定映射（`/admin project bind` 命令写入）。

**user_chat_ids**：`open_id / chat_id`（联合唯一），用户与会话的多对多关系。每次收到消息自动写入，供 Web 管理后台统计每用户的会话数和消息数。

`init_db()` 自动创建全部表和索引（幂等），含 facts/todos/conversations/processed_events 四个查询索引。

## 关键函数（db.py）

**四层上下文**：
- `get_full_context(project)` → 返回结构化 dict（dept_assumptions / project_assumptions / risks / schedule / decisions / references / todos）；v1.8.0 起只用于洗盘、状态汇报和 `agent_context=full` 回退
- `get_assumptions_context(project)` → Layer 0/1 预设假设，每轮对话注入
- `get_context_overview(project, dimensions)` → 台账概况（各维度数量、近期里程碑、待办逾期和到期数），每轮对话注入
- `query_todos(...)` / `query_facts(...)` → Agent 查询工具的 SQL，返回 `{total, items}`

**facts CRUD**：
- `add_fact(type_, title, body, ...)` → 新增（自动计算 dimension）
- `update_fact(id, **kwargs)` → 更新任意字段
- `append_to_fact(id, addition)` → body 末尾追加带时间戳更新
- `find_similar_fact(type_, content)` → 关键词重叠去重
- `list_facts(type_, dimension, status, project)` → 支持按 type 或 dimension 过滤

**todos CRUD**：
- `add_todo(title, body, priority, owner, due_date, project, source_fact_id, plan_id, source)` → 新增
- `get_todo(id)` / `update_todo(id, **kwargs)` / `list_todos(status, project, ...)` → 标准 CRUD
- `get_todos_for_context(project, open_limit, done_limit, done_days)` → AI 上下文格式化文本

**assumptions CRUD**：`add_assumption / update_assumption / list_assumptions`

**org_units CRUD**：`add_org_unit / list_org_units / upsert_person(open_id, name)`（@mention 自动缓存）

**用户会话统计**：
- `get_user_conv_stats()` → `{open_id: {chat_count, msg_count}}`，Web 管理后台 `/api/users` 用此为每个用户附加会话统计
- `/admin stats` 输出末行：「会话：X 个会话 / Y 条消息」（全局汇总）

**洗盘相关**：
- `save_nightly_review(content, project)` / `get_latest_nightly_review(project=None)` → 按项目存取洗盘报告；`project=None` 时返回全局最新一条（兜底）
- `get_all_facts_for_review(project)` → 指定项目的 active 非 report facts，供 AI 分析
- `get_setting(key, default)` / `set_setting(key, value)` → 系统配置读写

**洗盘边界**：
- 洗盘对象是 `facts` 表，不包含 `todos`、`assumptions`、`org_units`
- 洗盘**必须带 project**：每次洗盘只处理一个项目的数据，报告按项目分开存储（`facts.project` = 项目名，旧存量 `project='system'` 自然失效）
- 报告结构：六节纯自然语言（建议归档/合并/状态更新/潜在风险/建议新增待办/数据健康总结）+ 两节机器可读 JSON（`===MERGE_CANDIDATES_JSON===` / `===ACTION_CANDIDATES_JSON===`）
- `report_only` 模式：发送报告 + 弹出确认卡片，人工操作，不自动执行任何数据变更
- `direct` 模式：从 `action_candidates` JSON 自动执行动作（close/archive/done/cancel），不发确认卡片
- 合法动作：`(risk,close)` / `(fact,archive)` / `(todo,done)` / `(todo,cancel)`；不执行 delete、新增、正文改写
- 管理员触发洗盘 → 遍历所有活跃项目逐一洗，各项目报告独立发送；PM 触发洗盘 → 仅洗自己绑定的项目（未绑定项目则报错）
- 建议卡片：PM 只收自己项目的建议；管理员收所有项目建议合并为一张卡片

## AI 上下文注入顺序（agent.build_system，v1.8.0）

```
[静态] 角色定义（ai_client.role_text；PM助手职责 + 语言约束：不说"已记录/已保存"）
[规则] 工作方式（AGENT_RULES）+ 入库建议规则（LEDGER_RULES）；成员只有简短规则
[时间] 当前日期、星期、时区 Asia/Shanghai
[用户] 当前对话用户与会话类型（私聊/群聊）
[项目] 可访问项目及是否可查文件，默认项目
[技能] skills/ 中可用方法的名称和用途
[L0]   部门预设假设（铁律/通识，scope=dept/global）
[L1]   项目专属假设（scope=project）
[概况] 台账概况（get_context_overview）；细节由 query_todos / query_facts 按需查询
[用户表] 系统注册用户（仅管理员）
[摘要] 较早对话摘要（如有）
```

**角色差异**：`member` 只有 `query_facts`（里程碑、人员、相关方、知识），概况也只含这些维度；`pm` 全部工具，限本人项目；`super_admin` 全部工具、可查所有项目 + 数据库结构说明 + 注册用户列表。群聊不提供文件工具。

**AI 分解函数**：`decompose_risk(fact)` → 调用 AI 将 risk 条目拆解为 2-6 条可执行 todo（JSON 格式）

**AI 建议格式**：模型调用 `propose_ledger_changes`（定时任务用 `schedule_task`，澄清用 `ask_user`），工具在服务端校验 ID 和字段，答复后弹出统一建议确认卡片 / 澄清卡片。旧的 `===SUGGESTIONS===`、`===CLARIFY===` 文本块仍兼容解析。

## 角色与权限系统

### 角色概览
| 角色 | 来源 | 权限概述 |
|------|------|---------|
| `super_admin` | .env `ADMIN_OPEN_IDS` 自动注册，或管理员手动提升 | 全部功能 + /admin 系列 + AI 数据查询 |
| `pm` | 用户申请，管理员审批 | 完整 PM 工作模式（风险/待办/知识库/AI 提取卡片） |
| `member` | 用户申请，管理员审批 | 轻量 AI 对话（可查里程碑和组织信息；不注入 todos/risks，不触发提取卡片） |
| `pending` / `unknown` | 已申请未审批 / 从未发消息 | 仅 /start /join /help /version |

### 权限分级详表
| 功能 | unknown/pending | member | pm | super_admin |
|------|:-:|:-:|:-:|:-:|
| /start /join /help /version | ✓ | ✓ | ✓ | ✓ |
| @Bot AI 对话 | ✗ | ✓（轻量） | ✓（完整） | ✓（管理员） |
| /clear /leave | ✗ | ✓ | ✓ | ✓ |
| /risk /todo /note | ✗ | ✗ | ✓ | ✓ |
| AI 信息提取确认卡片 | ✗ | ✗ | ✓ | ✓ |
| /schedule 里程碑查看 | ✗ | ✓ | ✓ | ✓ |
| /review run（洗盘执行） | ✗ | ✗ | ✓ | ✓ |
| /status run（状态汇报） | ✗ | ✗ | ✓ | ✓ |
| /admin 系列 | ✗ | ✗ | ✗ | ✓ |

### 注册流程
1. 用户发 `/start` 查看项目列表
2. 发 `/join [项目名] [pm|member]` 提交申请
3. 所有管理员（`ADMIN_OPEN_IDS`）收到飞书审批卡片
4. 点击「批准」→ 用户状态改为 active + 通知用户；点击「拒绝」→ 通知用户被拒

### AI 说话人注入
每次对话在 system prompt 注入当前用户身份，例：
- `管理员-杜莹芳（最高权限，可询问系统数据和数据库信息）`
- `项目经理PM-佟海鹏（雅迪项目）`
- `项目成员-李浩（雅迪项目）`

## 命令速查

### 所有人（含未注册）
```
/start                     查看可用项目并申请加入（新用户入口）
/join [项目名] [pm|member] 提交加入申请
/version                   查看当前版本号
/help                      显示使用说明
```

### 已注册用户（member / pm / super_admin，status=active）
```
@Bot [消息]    AI 对话（深度按角色不同）
/clear         清除当前会话历史
/leave         退出当前项目绑定（角色降为 member，账号保留）

# 里程碑查看（member/pm/super_admin 均可）
/schedule list           查看进行中的里程碑
/schedule list all       查看全部里程碑
/schedule show [ID]      查看里程碑详情（含关联待办）
```

### PM / 管理员可用
```
/note [内容]   快速记录笔记到知识库

# AI 洗盘
/review run                      按当前模式立即洗盘，发送给所有管理员和 PM
/review run report               临时按仅报告模式执行一次（弹卡片）
/review run direct               临时按直接执行模式执行一次（自动清洗）

# 项目状态汇报
/status run                      立即生成项目状态汇报，结果发送给所有管理员和 PM

# 风险管理
/risk list [open|all]
/risk show [ID]                                 完整正文 + 关联待办
/risk close [ID]  /risk reopen [ID]  /risk owner [ID] [姓名]
/risk add [type] [priority] [标题] | [描述]
  type: risk|issue|blocker|dependency  priority: high|medium|low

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

# 项目工作区（私聊）
/workspace ls|find|read|status|fields|todo 项目 ...
/workspace task 项目 文件 | 问题   /workspace compare 项目 文件一 | 文件二 | 问题
/workspace jobs|result|cancel 项目 [ID]
```

### 管理员专用
```
/admin stats
/admin trace [轮数]                     最近几轮 AI 对话的工具调用轨迹（不含正文）
/workspace bind|unbind 项目 [NAS 路径]
/workspace model 项目 on|off            是否允许模型读取项目文件名和正文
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
/admin user role [open_id] [pm|member|super_admin]
/admin user project [open_id] [项目名|-]
/admin user approve [open_id]  /admin user reject [open_id]  /admin user remove [open_id]

# 项目管理
/admin project list  /admin project add [名称] | [描述]
/admin project close [ID]  /admin project open [ID]
/admin project bind [项目名]  /admin project unbind  /admin project bindings

# AI 洗盘模式配置（管理员专用）
/admin review status
/admin review mode report    设置为仅报告（默认）
/admin review mode direct    设置为直接执行

# 预设假设管理
/admin assumption list [dept|project|client]
/admin assumption show [ID]
/admin assumption add [scope] [confidence] [标题] | [正文]
  scope: dept|project/项目名|client|global  confidence: universal|common|assumed
/admin assumption update [ID] [field] [值]
/admin assumption archive [ID]  /admin assumption delete [ID]

# 组织结构管理
/admin org list [type?]
/admin org add [type] [名称] [父节点ID?]
  type: company|dept|team|role|client_org
```

**命令解析约定**：`fact add`、`fact update`、`assumption add`、`risk add` 等长文本参数由各子命令 handler 自行拼接，不受顶层 `split(None, 4)` 截断影响；带 `|` 时左侧为标题/名称，右侧为正文/描述。

## 权限与推送管理
```
ADMIN_OPEN_IDS=ou_d1ccad1071d7daf767337953ffeb317a,ou_佟海鹏的open_id
NOTIFY_OPEN_IDS=ou_其他需要收日报的人（非管理员也可收）
```
- `ADMIN_OPEN_IDS`：有权使用 `/admin` 命令；审批卡片发给所有管理员
- `NOTIFY_OPEN_IDS`：只收日报，无管理权限
- APScheduler 早报发送给 `ADMIN_OPEN_IDS | NOTIFY_OPEN_IDS` 全量
- 手动 `/review run` 发送给 `.env ADMIN_OPEN_IDS` + 数据库中 active 的 `super_admin` 和 `pm`
- 获取 open_id：让对方发一条消息，从 `logs/app.log` 找 `sender=ou_xxx`

## 飞书应用配置要点
- 事件订阅：`im.message.receive_v1` + `card.action.trigger` + `application.bot.menu_v6`（三个都必须订阅）
- 快捷菜单：在飞书开放平台 → 应用能力 → 机器人 → 快捷菜单中配置，event_key 须与下表完全一致
- 回调地址：`https://pm.tmhcorps.cn/webhook/feishu`
- 卡片回调响应格式：`{"toast":..., "card":{"type":"raw","data":{...}}}`（缺少此格式会报错200672）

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

> 快捷菜单事件无 chat_id，`view_*` 使用发起人 open_id 作为 chat_id，项目按用户绑定解析（super_admin 无绑定时查全量）。

## 飞书卡片模板清单

所有 builder 在 `feishu.py`，callback 分发在 `main.py` 的 `_handle_card_trigger` / `_handle_card_callback`（两类路由处理相同 action，飞书新旧协议均兼容）。

**通用规范**：
- 卡片发送：`send_reply(chat_id, card_dict)` / `send_reply_to_user(open_id, card_dict)` 统一出口
- 卡片原地更新：`update_message_card(message_id, card)` → `PATCH /im/v1/messages/{id}`（须含 `update_multi:true`，勿用 `/body` 子路径）
- pending 存储：AI建议→`pending_commands`；洗盘合并→`pending_merges`；洗盘清洗→`pending_actions`；TTL=30分钟

**卡片一览**：

| # | 用途 | Builder | 触发方式 |
|---|------|---------|---------|
| 1 | 通用 Markdown 文本 / 占位 | `build_md_card(text, title, color)` `build_thinking_card()` | AI回复/命令响应/思考中占位 |
| 2 | AI 建议确认（列表） | `build_ai_suggestions_card(items, chat_id)` | 解析到 `===SUGGESTIONS===` 块 / decompose |
| 3 | AI 建议详情 | `build_suggestion_detail_card(item, chat_id, index)` | 卡片2点击"详情" |
| 4 | 注册审批 | `build_approval_card(open_id, name, role, project)` | 用户 /join 申请 |
| 5 | 洗盘合并建议 | `build_merge_confirm_card(merges, chat_id)` | 解析到 `===MERGE_CANDIDATES_JSON===` |
| 6 | 洗盘动作建议 | `build_action_confirm_card(actions, chat_id)` | 解析到 `===ACTION_CANDIDATES_JSON===` |
| 7 | Fact 详情（通用只读） | `build_fact_show_card(fact)` | `view_fact_detail` action |
| 8 | 风险列表 | `build_risk_list_card(rows)` | `/risk list` |
| 9 | 风险详情 | `build_risk_show_card(fact, open_todos)` | 卡片8点击"详情" / `/risk show`；底部含「🔗 在后台编辑」链接 |
| 10 | 待办列表 | `build_todo_list_card(rows)` | `/todo list` |
| 11 | 待办详情 | `build_todo_show_card(todo, source_fact, plan_fact)` | 卡片10点击"详情" / `/todo show`；底部含「🔗 在后台编辑」链接 |
| 12 | 里程碑列表 | `build_milestone_list_card(rows)` | `/schedule list`；每条附带「详情」按钮 |
| 13 | 里程碑详情 | `build_milestone_show_card(fact, open_todos)` | `/schedule show`；底部含「🔗 在后台编辑」链接 |
| 14 | AI 澄清问题 | `build_clarify_card(question, opts, chat_id, sender_open_id)` | 解析到 `===CLARIFY===` 块 |
| 15 | 早报 | `build_morning_report_card(project_name, status_text, review_text, today)` | 定时09:00 / `/review run` / `/status run` |
| 16 | 人员信息 | `build_user_info_card(user, members=None, all_users=None)` | `admin_users` 快捷菜单；按角色分级：管理员总览（all_users）/ PM视图（members）/ 成员视图（仅自己） |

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
| `review_action_one` / `review_action_all` | `_apply_review_action`：risk.close / fact.archive / todo.done/cancel |
| `skip_review_actions` | `clear_pending_actions` |
| `view_risk_detail` | 原地更新为卡片9 |
| `view_todo_detail` | 原地更新为卡片11 |
| `view_fact_detail` | 原地更新为卡片7 |
| `clarify_option` | 原地占位 + 异步 `_clarify_and_respond` |

**卡片2分组**（kind/type 决定所在分组，无内容的组不显示）：
- ⚠️ 风险/问题：`kind=new_fact`，type∈{risk,issue,blocker,dependency}
- 📅 里程碑：`kind=new_fact`，type=milestone
- 📋 知识/决策/信息：`kind=new_fact`，其余 type
- ☐ 待办事项：`kind=new_todo`
- ⏰ 定时任务：`kind=new_schedule`（确认后写入 `agent_schedules`）
- ✏️ 更新建议：`kind∈{update_fact,update_todo}`

## 已知坑
- SSH 登录用 `duyingfang` 而非 `root`
- 飞书卡片回调响应 body 必须包含 `card.type="raw"` 和 `data` 包装层
- APScheduler 的定时任务在服务重启后重新注册，若服务在 09:00 后重启，当天洗盘+早报会跳过（次日才补跑）
- 飞书更新卡片消息：必须用 `PATCH /im/v1/messages/{id}`（不带 `/body`），`/body` 子路径只支持 text/post，不支持 interactive；schema 2.0 卡片更新时 config 中须加 `"update_multi": true`
- **scp 注意**：本地路径必须用正斜杠 `/c/Users/...`，反斜杠在 bash 中会导致 scp 静默失败
- AI 洗盘 `direct` 模式自动执行，请先用 `/review run report` 观察建议质量再切换；`report_only` 为默认推荐模式
- 飞书 `mentions` 字段中**没有 `is_bot` 属性**；判断 Bot 是否被 @需对比 Bot 自身 open_id（启动时由 `/bot/v3/info` 拉取，存于全局 `BOT_OPEN_ID`）
- Web 后台飞书 OAuth：`/authen/v1/access_token` 不支持请求体带 `app_id+app_secret+code`（飞书文档有误）；必须先 POST `/auth/v3/app_access_token/internal` 拿 `app_access_token`，再用 `Authorization: Bearer {app_access_token}` + body `{grant_type, code}` 换用户信息
- Web 后台飞书 OAuth：`SESSION_SECRET` 未配置时每次重启生成新密钥（重启后需重新登录），生产建议在 `.env` 固定配置
- **`db.py` 查询函数须返回 `dict`**：`sqlite3.Row` 对象不支持 `.get()`，凡是 `fetchall()` 的函数若外部代码用 `.get()` 访问字段，必须加 `[dict(r) for r in ...]` 转换；`fetchone()` 用 `dict(row) if row else None`。`list_users()` 已修复（v1.2.1），新增查询函数注意遵守同一规范
- **换模型时同步 `model_context_tokens`**：压缩和停止阈值按这个窗口计算；窗口填大了会在模型侧报超长，填小了会过早压缩。DeepSeek 中文约 0.6 token/字。
- **同步阻塞的工具 handler 会被放进线程执行**（`asyncio.to_thread`），不要在 handler 里调用依赖事件循环的代码；需要异步时把 handler 写成 `async def`。
- **部署要带上 `agent.py`、`agent_tools.py`、`skills/`**：缺少 `skills/` 时只是没有可加载的方法，缺少前两个文件服务无法启动。
- **回退到 v1.7.1**：直接运行旧镜像即可，v1.8.0 的表和列都是新增；只想恢复整份台账注入时设 `agent_context=full`。
- **Windows 本地跑测试**：sqlite 连接要靠 `gc.collect()` 释放才能删临时目录（`tests/support.py` 已处理）；符号链接用例只在 Linux 执行。

## 服务器当前状态
- **代码版本：v1.8.0（2026-11-30 本地完成，待 NAS 真实模型回放后部署）**；线上运行版本以飞书 `/version` 为准（NAS 上为 `1.7.1-ee05617`）
- Web 后台地址：`https://pm.tmhcorps.cn/admin/`（飞书 OAuth 认证，super_admin / pm 可访问）
- Web 后台头部显示当前版本号（`/api/version` 接口读取 VERSION 文件）
- Web 后台支持完整 URL 路由：tab 切换和编辑框均同步地址栏，支持浏览器前进/后退，可直接分享 `?tab=facts&edit=82` 深链
- `init_db()` 自动创建所有表、索引、幂等执行种子数据，**无需手动迁移**（seed.py / seed_yadi.py / migrate_v2.py 均已内化删除）
- 首次启动：自动创建 users/projects 表并种入「雅迪」项目；ADMIN_OPEN_IDS 用户首次发消息时自动注册为 super_admin
- notify.py 已删除（早报卡片构建逻辑内联至 main.py，由 APScheduler 统一调度）
- DB 每日 03:00 自动备份到 `~/pm-assist/backups/`，保留最近 7 份
- 用户态 systemd 服务已启用（`pm-assist.service`），开机自启，崩溃自动恢复

> 历史版本部署记录见 `CHANGELOG.md`；面向 PM 用户的操作手册见 `PM手册.md`（新增命令或交互变更时同步更新）

### Hub 后台用户 Token API

- `hub_main.py` / `pm-hub` 独立于业务进程；本功能部署只重启 `pm-hub`。
- 接口、鉴权、授权条件和兼容性见 `HUB_API.md`；`HUB_ADMIN_API_KEY` 在 `.env`，仅允许 `ADMIN_OPEN_IDS` 的授权用户。
- 用户凭证保存在 `data/hub_tokens.sqlite3`（可配置路径，权限 `0600`），需使用 SQLite backup API 随服务备份，不进入 Git。
- 保持单个 uvicorn 进程，同一用户的授权交付、后台取 token 和原客户端刷新共用续期锁。
- 测试：`python -m unittest discover -s tests -p 'test_*.py'`。
- Windows 取 token 脚本：`tools/Get-UserAccessToken.ps1`。配置文件含 API Key，单独提供，不放入 Git。
- Aliyun 取 token 脚本：`tools/get_user_access_token.sh`，安装副本在 `~/get_user_access_token.sh`，含中文用法；读取现有 `.env`，输出 `~/user_access_token.json`（`0600`），支持立即更新和飞书身份验证。同步脚本不需要重启服务。

## 待开发
- [x] systemd 自动重启（用户态 systemd 服务，已实现）
- [x] Web 后台登录认证（飞书 OAuth，super_admin / pm 角色可访问，已实现）
- [ ] fact 正文重写：低质量描述生成结构化改写建议，建议走确认卡片，不直接自动覆盖
- [ ] 多人协作卡片同步：同一批清洗建议任意一人处理后同步刷新其他人卡片状态（当前使用率不高，暂缓）
