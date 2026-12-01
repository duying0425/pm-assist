# pm-assist 变更历史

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
