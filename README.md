# PM Assist (飞书智能项目管理助手)

![Version](https://img.shields.io/badge/version-v1.4.0-blue)
![Python](https://img.shields.io/badge/python-3.12%2B-green)
![Platform](https://img.shields.io/badge/platform-Feishu%20%7C%20Lark-cyan)
![Framework](https://img.shields.io/badge/framework-FastAPI-orange)
![Database](https://img.shields.io/badge/database-SQLite-lightgrey)

`pm-assist` 是专为**东软睿驰自动驾驶团队**打造的内部飞书项目管理 Bot。它能够无缝融入飞书群聊与单聊，通过自然语言交互，帮助项目经理（PM）及团队成员自动化地整理项目纪要、追踪风险与问题、管理待办事项及里程碑。

认证 Hub 提供后台一键获取 `user_access_token` 的 API，支持自动续期、独立 API Key 和已有授权持久化。接口与运维说明见 [HUB_API.md](HUB_API.md)。

---

## 🎯 项目定位

项目管理的核心价值在于**将散落在会议、聊天记录、口头沟通中的碎片化信息，转化为结构化、可追踪、能驱动行动的记录**。

传统的管理方式耗时费力，而 `pm-assist` 旨在**自动化信息提取、结构化记录、以及风险追踪**，让 PM 能够把精力集中在决策和沟通本身。其核心目标是“越用越好”，成为项目经理的智能副驾驶。

---

## 🚀 核心特性

1. **自然语言对话与主动信息提取**
   * 在飞书群里 @Bot 或单聊中直接使用自然语言描述会议要点或转发客户反馈。
   * AI 会智能识别出其中的风险、待办、里程碑，并弹出结构化的**确认卡片**，一键确认即可落库。

2. **多项目隔离与智能上下文注入**
   * 针对不同项目进行数据隔离。系统会根据当前会话绑定的项目，自动在 AI 对话中注入四层知识库（预设假设、组织架构、风险列表、计划与待办等），确保 AI 能够基于最新的真实项目上下文进行精准回答。

3. **引用消息支持 (v1.3.3+)**
   * 支持飞书**引用消息**。当 PM 引用他人的消息并 @Bot 时，AI 会自动读取被引用消息的内容、发送人、发送时间，结合 PM 的追问/指令进行深度分析与记录。

4. **无感支持（v1.32.0+，按项目打开）**
   * PM 只在工作日早上收一条消息，私聊里说的直接记下、可以撤回；文件放进工作区后，已经记着的事有变化，按「记忆自动更新」选的低、中、高档直接改或者先问，改了都会告诉人、能撤回；说一声「看一下这周更新的文档」，它带着已经记着的事读完再逐条问。读资料、整理、归会议都在后台做，管理员在「日志」页看运行记录。用法见 [PM手册.md](PM手册.md) 开头。

5. **AI 定时/手动洗盘 (Nightly Review)**
   * **自动执行模式 (`direct`)** 与 **建议报告模式 (`report_only`)** 自由切换。
   * 扫描全量 facts 和待办，生成建议关闭、归档、合并的建议卡片与数据健康报告，并在每日早上 09:00 推送早报卡片。

6. **AI 项目状态汇报 (Status Report)**
   * 一键生成格式规范的结构化项目状态报告，自动汇总当前的核心风险、里程碑进度与本周待办，开会汇报的完美草稿。

7. **Web 可视化管理后台**
   * 挂载于 `/admin`，经认证跳板 Hub 用飞书登录（单点登录，30 天免登录），也可用登录名口令；权限按库里的账号判断。
   * 「项目记忆」页集中查看和修改待办、风险、决策等，另有用户审批与角色配置、运行参数在线热改（AI模型、超时限制、洗盘参数等）。

8. **认证跳板 (Auth Hub)**
   * 内置 OAuth 认证中心，兄弟应用（如 chatlogger）无需在飞书平台自建应用，复用本应用凭证完成授权。
   * **权限审批只做一次**：新应用接入 = `.env` 加一行注册，飞书侧零配置。详见 [认证跳板方案.md](认证跳板方案.md)。

---

## 🛠️ 四层数据架构

`pm-assist` 采用 SQLite 维护了四层递进的数据架构：

* **Layer 0：预设假设 (Assumptions)**
  * 部门/项目公认的背景知识（如“雅迪项目是...”、“客户接口人是...”），对话时自动注入，无需用户反复提及。
* **Layer 1：组织结构 (Org Units)**
  * 缓存团队人员、客户组织与角色关系，@mention 某人时自动缓存姓名与 Feishu open_id。
* **Layer 2：项目事实 (Facts)**
  * 涵盖风险（Risk）、问题（Issue）、阻塞（Blocker）、依赖（Dependency）、决策（Decision）和里程碑（Milestone）。
* **Layer 3：待办事项 (Todos)**
  * 可关联到具体的 Facts（追溯源头风险）或里程碑，实现任务的闭环管理。

---

## 📁 目录结构

```text
pm-assist/
├── main.py             # FastAPI 主入口、Webhook 路由、飞书卡片回调处理
├── auth_hub.py         # 认证跳板路由：/hub/authorize、/hub/callback 及 token 换发 API
├── hub_main.py         # 认证跳板独立入口（同仓库独立进程，默认 8002 端口）
├── agent.py            # Agent harness：统一工具循环、权限钩子、预算与压缩、计划、技能、子代理
├── agent_tools.py      # Agent 工具：项目文件查找/读取/检索、台账查询、建议卡、定时任务等
├── agent_work.py       # 后台任务队列与推送、多文件对照复核、定时任务
├── workspace.py        # NAS 项目工作区配置、路径边界与敏感排除
├── office.py           # 取出 Word、Excel、PowerPoint、PDF 里的文字
├── activity.py         # 后台运行记录：后台替项目做了什么、问得准不准（「日志」页，对话里问最近改了什么）
├── ai_client.py        # 模型入口、智能洗盘(Nightly Review)、状态汇报与风险分解逻辑
├── skills/             # Agent 按需加载的工作方法（Markdown）
├── evals/              # 真实模型回放题集与运行器（python -m evals.run）
├── feishu.py           # 飞书 API 封装与所有交互式卡片 Builder (Schema 2.0)
├── db.py               # SQLite 数据库 CRUD 封装与四层上下文组装
├── web_admin.py        # Web 后台 REST API 路由与权限校验
├── config.py           # 环境变量与配置参数加载
├── VERSION             # 当前软件版本号 (语义化：major.feature.patch)
├── CHANGELOG.md        # 详细的开发与发版历史记录
├── PM手册.md           # 面向 PM 用户的飞书命令速查与典型场景使用手册
├── CLAUDE.md           # 面向开发者的系统架构、接口规范与运维手册
├── 认证跳板方案.md      # 认证跳板（Auth Hub）的设计方案与接入指南
├── docs/
│   └── 项目自动化/      # 多源采集、NAS 编排与分阶段验收
├── static/
│   └── admin.html      # 单页管理后台 UI (纯 HTML/CSS/JS)
├── deploy/
│   ├── nginx.conf      # Nginx 反向代理配置模板
│   ├── apps.conf       # 线上 Nginx 实际配置归档（含 /hub/ → 8002 转发）
│   ├── pm-assist.service # Systemd 用户态服务配置文件（业务进程）
│   ├── pm-hub.service  # Systemd 用户态服务配置文件（认证跳板进程）
│   ├── setup.sh        # 服务器环境一键初始化脚本
│   └── start.sh        # 服务快捷启动/重启脚本
└── backups/            # 每日自动数据库备份目录 (保留最近 7 份)
```

---

## 🏁 快速上手

### 1. 本地开发环境配置

**前置依赖**：Python 3.12+

```bash
# 1. 克隆/进入项目目录
cd pm-assist

# 2. 创建并激活虚拟环境
python -m venv venv
# Windows 激活方式：
.\venv\Scripts\activate
# Linux/macOS 激活方式：
source venv/bin/activate

# 3. 安装依赖
pip install -r requirements.txt

# 4. 配置环境变量
cp .env.example .env
# 编辑 .env 文件，填入飞书 AppID/Secret、OpenRouter Key、管理员 OpenID 等
```

**运行服务**：
```bash
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

---

### 2. 生产环境部署 (Ubuntu 24.04 示例)

项目提供了基于**用户态 systemd** 的一键部署流程，无需 root 权限即可平滑运行。

1. **配置 SSH 主机**：在本地 `~/.ssh/config` 中预设目标服务器别名为 `aliyun`。
2. **首次部署初始化**：
   ```bash
   # SSH 登录服务器
   ssh aliyun

   # 执行部署脚本进行环境初始化（需要临时 sudo 安装 python3-venv 和 nginx）
   bash ~/pm-assist/deploy/setup.sh

   # 启用认证跳板独立进程（8002 端口，与业务进程互不影响）
   cp ~/pm-assist/deploy/pm-hub.service ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now pm-hub
   ```
3. **日常代码更新与重启**（服务器目录为 git 仓库）：
   ```bash
   ssh aliyun "cd ~/pm-assist && git pull && systemctl --user restart pm-assist"
   # 认证跳板有变更时（通常没有）：
   ssh aliyun "systemctl --user restart pm-hub"
   ```
4. **日志查看**：
   ```bash
   journalctl --user -u pm-assist -f
   journalctl --user -u pm-hub -f     # 认证跳板
   # 或者是查看追加日志文件
   tail -f ~/pm-assist/logs/app.log
   ```

### 3. 飞书启停通知

在生产业务实例的 `.env` 中设置 `NOTIFY_SERVICE_STATUS=true`。正常启动和正常停机时，机器人给状态为 `active` 的管理员（`super_admin`）各发一条飞书私聊，其他 `active` 用户只在网页通知列表里看到。正常重启会先发下线，再发上线。上线通知在后台发送，下线通知最多等待 15 秒，发送失败会记入服务日志。

开关默认关闭，适用于单生产实例部署。Auth Hub 独立进程、强制杀进程和主机宕机不经过该通知流程。

---

## 📖 相关文档链接

为了更深入地了解此项目，请参考以下专用文档：

* 📘 **[PM操作手册](file:///C:/Users/duyin/Desktop/pm-assist/PM%E6%89%8B%E5%86%8C.md)**：面向 PM 及团队成员，包含申请加入、日常场景（如何记笔记/风险/待办）、所有快捷菜单及群聊交互命令的速查。
* 🛠️ **[开发者指南 (CLAUDE.md)](file:///C:/Users/duyin/Desktop/pm-assist/CLAUDE.md)**：面向维护与开发者，包含飞书事件订阅（`im.message.receive_v1`等）、卡片回调响应协议、数据库详细 Schema 设计、AI 提示词注入顺序等底层逻辑。
* 📜 **[版本变更履历](file:///C:/Users/duyin/Desktop/pm-assist/CHANGELOG.md)**：追踪自项目启动以来的所有特性升级、Bug 修复和部署履历。
* **项目自动化** · [总体方案](docs/项目自动化/总体方案.md) · [实施与验收计划](docs/项目自动化/实施与验收计划.md)

### NAS 项目工作区

业务容器从 `/etc/pm-assist-workspaces/roots.json` 读取管理员可以绑定的 NAS 根目录（格式见[配置样例](deploy/workspace-roots.example.json)，旧版每个根目录下的 Markdown 清单会被忽略），并把这些目录按 NAS 上的原路径只读挂载到容器中。要让外部 AI 经 MCP 改某个项目的文件，另把该项目目录可写挂载到 `/workspace-write/<NAS 原路径>`，再由管理员在 Web 后台「配置 → 项目工作区」或用 `/workspace write <项目名> confirm` 打开（默认关闭），规则见[操作层](docs/架构/操作层.md)第 9 节。

每个项目只有一条生效配置，保存在数据库 `project_workspaces`：绑定目录、是否允许模型读取项目文件名和正文、敏感排除规则。管理员在飞书私聊用 `/workspace bind <项目名> <NAS绝对路径>` 绑定（Web 后台「配置 → 项目工作区」也可浏览选择），用 `/workspace model <项目名> on|off` 开关模型读取，用 `/workspace exclude <项目名> add|remove <模式>` 维护排除规则；`personal`、`私人`、`个人`、`私人录音`、`个人聊天` 目录默认排除。v1.7 的 `name-search.json` 在首次启动时迁移一次（`selected_summary` → 允许模型读取）。

在私聊里直接用自然语言提问即可，例如「找一下1126的材料」「第二份说了什么」「谁在哪份材料里提到样品延期」。助手按需调用查找、读取、正文检索和台账查询工具，答复末尾附实际读过的文件。显式命令 `/workspace ls|find|read|status|fields|todo` 仍可直接使用。文本读取支持 UTF-8、带 BOM 的 UTF-16/32 和 GB18030；PDF、Word 和音视频需要对应的内容解析器。设计说明见[Agent 开发原则与简化指导](docs/项目自动化/Agent开发原则与简化指导.md)。

---

*如有任何问题或需要新增特性支持，请联系管理员：杜莹芳。*
