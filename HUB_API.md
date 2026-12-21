# Hub 后台获取用户 Access Token

后台接口由 `aliyun-cf` 上的 `pm-hub` 提供，地址为 `https://pm.tmhcorps.cn`。
Hub 保存已授权用户的凭证，后台调用不需要 SSH，不需要新建 client，也不依赖 NAS 在线。

## 一次请求获取 token

```http
POST /hub/api/user-token
Authorization: Bearer <HUB_ADMIN_API_KEY>
Content-Type: application/json

{}
```

有唯一管理员授权时，空 JSON 对象即可取 token。有效期不足 5 分钟时自动续期，其他情况返回当前有效 token。
立即生成新 token：发送 `{"force_refresh":true}`。接口返回 `user_access_token`，供飞书 API 的 `Authorization: Bearer <user_access_token>` 请求头使用。

| 请求参数 | 类型 | 说明 |
|---|---|---|
| `client_id` | string，可选 | 兼容旧脚本保留；只校验注册并回显，不影响取哪份令牌（授权按人一份） |
| `open_id` | string，可选 | 指定 `ADMIN_OPEN_IDS` 中的管理员账号 |
| `force_refresh` | boolean，可选 | 默认为 `false`；字符串不接受 |

响应结构示例（凭证和时间为占位示例）：

```json
{
  "user_access_token": "u-...",
  "token_type": "Bearer",
  "expires_in": 7199,
  "expires_at": "2026-10-09T10:00:00+00:00",
  "client_id": "chatlogger",
  "open_id": "ou_...",
  "name": "用户姓名",
  "refreshed": true
}
```

`expires_at` 为 UTC 的 ISO 8601 时间，`expires_in` 为剩余秒数。后台接口不下发 refresh_token。
所有 `/hub/api/` 响应均带 `Cache-Control: no-store` 和 `Pragma: no-cache`。

PowerShell 示例：

```powershell
$headers = @{ Authorization = "Bearer $env:HUB_ADMIN_API_KEY" }
$result = Invoke-RestMethod -Method Post `
  -Uri 'https://pm.tmhcorps.cn/hub/api/user-token' `
  -Headers $headers -ContentType 'application/json' -Body '{}'
$result.user_access_token
```

Windows 调用脚本为 `tools/Get-UserAccessToken.ps1`，与单独提供的 `hub_api_config.json` 放在同一目录：

```powershell
.\Get-UserAccessToken.ps1                 # 获取可用 token，写入 user_access_token.json
.\Get-UserAccessToken.ps1 -ForceRefresh   # 立即生成新 token 并保存
```

配置文件中的 `url`、`api_key`、`client_id`、`open_id` 分别为接口地址、后台 API Key、授权来源及用户标识；该文件不进入 Git。
脚本默认只打印账号、到期时间和保存路径。`-PassThru` 返回完整对象，供其他脚本使用。
可选 `-Verify` 会从运行脚本的电脑额外调用飞书 user_info 接口，需要该电脑能访问飞书 API。

## Aliyun 服务器一键脚本

`aliyun-cf` 的用户目录已安装 `~/get_user_access_token.sh`，脚本开头有完整中文说明：

```bash
~/get_user_access_token.sh                  # 获取并保存到 ~/user_access_token.json
~/get_user_access_token.sh --force-refresh  # 立即更新 token
~/get_user_access_token.sh --verify         # 获取后用飞书 user_info 核验身份
~/get_user_access_token.sh --print-token    # 仅输出 token，方便复制或脚本读取
~/get_user_access_token.sh --help           # 查看账号选择、输出位置等选项
```

脚本使用现有 `~/pm-assist/venv`，从 `~/pm-assist/.env` 读取 `HUB_ADMIN_API_KEY`，直接访问本机 Hub 的 `127.0.0.1:8002`。
密钥不写入脚本；输出 JSON 的权限为 `0600`，默认只显示账号、到期时间和文件位置。获取或验证失败时保留原文件。
存在多个授权时，用 `--client-id chatlogger --open-id ou_...` 指定账号；迁移项目目录时设置 `PM_ASSIST_DIR`。

Git 中的维护源文件为 `tools/get_user_access_token.sh`，更新后可同步到用户目录：

```bash
install -m 700 ~/pm-assist/tools/get_user_access_token.sh ~/get_user_access_token.sh
```

脚本为单独的调用工具，安装或更新脚本无需重启 Hub 或业务服务。

## 授权与账号选择

- 首次仍需要用户在接入应用中登录飞书，完成 OAuth 授权；后台 API 不能跳过用户授权。
- **授权按人一份**：同一个人不管从几个应用登录，Hub 在 `feishu_grants` 只存一行飞书授权（刷新令牌 7 天有效且一次性，集中一份才能持续续期）。`client_users` 表记录「这个人登录过哪个应用」，是应用能代这个人取令牌的前提。
- `/hub/callback` 收到飞书授权即写入这个人的授权并登记应用，再发只含身份（client_id、open_id、name）的一次性 `auth_code`。
- `hub_config.json` 的 clients 每项可选 `"tokens"` 字段：
  - `"legacy"`（默认，wikilogger、minute-archivist 等旧应用）：`POST /hub/api/token` 照旧返回 `access_token、refresh_token、expires_in、refresh_token_expires_in、open_id、name`，令牌取自这个人那一份授权，应用自己保管和轮换（经 `/hub/api/refresh`）。
  - `"hub"`（新方式，chatlogger）：`POST /hub/api/token` 只返回 `open_id、name、access_token、expires_in`，**不含刷新令牌**；应用要用飞书接口时经 `POST /hub/api/feishu-token` 现取访问令牌。写别的值会让 Hub 对所有请求报 500（看 Hub 日志）。
  - `"none"`（只要身份，pm-web 等 PM 助理网页）：`POST /hub/api/token` 只返回 `{open_id, name}`；去飞书登录时只确认身份、不申请 scopes，回调不写 `feishu_grants`。
- 旧版按 (client_id, open_id) 存的 `user_tokens`、`refresh_aliases` 表在建库时做一次幂等迁移（每人取刷新令牌最晚过期的一行；别名全部带上 open_id 迁到 `refresh_aliases_v2`；旧应用还拿着的刷新令牌也登记为别名），迁移后旧表保留只读、不再写入，回退旧版 Hub 仍可读。
- 存量 `chatlogger` 凭证可经迁移继承，无需用户重新登录。
- 后台只允许获取 `ADMIN_OPEN_IDS` 中的用户。
- 多份授权时返回 `409 account_required`，用 `open_id` 指定账号（`client_id` 参数保留兼容旧脚本，只校验注册并回显，不影响取哪份令牌）。
- 账号元数据接口：`POST /hub/api/user-token/accounts`，使用相同后台 API Key，不返回任何 token。
- 刷新凭证到期或已使用时返回 `409 authorization_required` 和授权入口；用户应在对应接入应用中重新登录。其他飞书拒绝刷新错误保留为 HTTP 400，见 `detail.code`。

## 网页统一经 Hub 登录（单点登录）

各网页应用登录时统一到 `/hub/authorize` 走一圈，Hub 认得这个浏览器就直接带码跳回，不再每次去飞书。

- **Hub 登录会话**：Hub 经飞书确认一个人的身份后（`/hub/callback` 或 Hub 自己的内部登录流程）统一建会话，下发 `hub_session` Cookie（`Path=/hub`、`HttpOnly`、`Secure`、`SameSite=Lax`）。保持天数由 `hub_config.json` 顶层可选段 `sso` 配置：`{"login_days": 30}`，1–365 的整数，缺省 30。会话存 `hub_sessions` 表（只存会话号的 SHA-256，明文只在 Cookie 里）；每用一次，若距上次顺延超过 1 天，`expires_at` 和 Cookie 一起往后推。飞书授权失效（20073）不影响会话；账号在应用侧被停用由各应用自己判断。
- **`GET /hub/authorize` 免登录**：请求带有效 `hub_session` 时，`tokens` 为 `"none"` 的应用直接发一次性 `auth_code` 跳回；`"hub"` 的应用在这个人的飞书授权还能用（访问或刷新令牌未过期）时直接发码并补记 `client_users`；`"legacy"` 照旧每次去飞书。带 `prompt=login` 一律去飞书（换人登录、绑定飞书账号）；带 `prompt=none` 只试免登录，不行就带 `error=login_required`（和原 `state`）跳回应用，由应用显示自己的登录页（PM 助理的登录页用它，这样没有飞书的口令账号也进得去）。免登录发出的 `auth_code` 与经飞书发出的走同一个发码函数，内容一致，应用传的 `state` 原样带回。
- **`GET /hub/logout?client_id=…`**：作废当前 Hub 会话、清 Cookie，跳该应用登记的 `logout_uri`（clients 新可选字段，线上 chatlogger 项要补 `https://chatlogger.tmhcorps.cn/?out=1`）；没登记或 `client_id` 不认识时只显示「已退出」页，不跳转（防开放跳转）。
- **PM 助理网页（pm-web）**：`tokens: "none"`、`redirect_uri: https://pm.tmhcorps.cn/app/hub-callback`。业务 `.env` 新增 `HUB_URL`（线上 `http://hub:8002`）、`HUB_PUBLIC_URL`（默认 `https://pm.tmhcorps.cn`）、`HUB_CLIENT_ID`（默认 `pm-web`）、`HUB_CLIENT_SECRET`；没配 `HUB_CLIENT_SECRET` 时登录页只有口令登录。登录页先带 `prompt=none` 静默问 Hub，Hub 不认得就留在登录页（飞书按钮和口令框都在）。`pm_session` 改为默认 30 天、剩余寿命不足「满期减 1 天」时重发（运行参数 `web_session_days`），旧的 8 小时 Cookie 访问一次即换成新期限。飞书后台登记的旧回调 `/admin/oauth/callback` 保留为跳到登录页的兼容入口，不需要改飞书后台。
- **chatlogger**：登录 state 为随机数并存 Flask 会话，回调比对（防登录伪造）；未登录访问首页直接跳 Hub 授权，`?out=1` 显示登录页不自动跳；退出经 `GET /hub/logout?client_id=chatlogger`。
- Hub 的 MCP OAuth 授权（`/hub/oauth/*`）不用 Hub 会话免登录，保持现状。

## 现取访问令牌（新方式应用）

`tokens: "hub"` 的应用不再保管刷新令牌，要用飞书接口时用应用凭证加 open_id 现取：

```http
POST /hub/api/feishu-token
Content-Type: application/json

{"client_id": "chatlogger", "client_secret": "...", "open_id": "ou_..."}
```

| HTTP 状态 | 含义 |
|---|---|
| 200 | 返回 `{access_token, expires_in, open_id, name}`；访问令牌离过期不到 5 分钟时 Hub 先刷新再返回。应用应在进程内按 open_id 缓存（建议 300 秒余量），不要每次调用都来取 |
| 400 | `open_id` 缺失 |
| 401 | 应用凭证错误 |
| 403 | 该应用未按 `"tokens": "hub"` 注册，或这个人没有登录过该应用 |
| 409 | `authorization_required`，带 `authorize_url`；这个人的飞书刷新令牌已失效，应提示重新登录 |
| 502 | 飞书请求暂时失败；稍后重试 |

成功取走会更新该授权的 `last_used_at` 和该应用的 `last_at`。

## 后台定时续期（keepalive）

飞书刷新令牌只有 7 天有效（每次刷新重算），应用不自存令牌后，Hub 负责「人不用也不掉线」：

- `hub_main.py` 启动即起一个后台任务，每 `interval_seconds` 秒调一轮 `auth_hub.keep_alive()`。
- 对 `last_used_at` 在 `days` 天内、且刷新令牌在 `margin_hours` 小时内到期的授权，主动调 `_managed_token(force_refresh=True)` 刷新。
- 三个值放 `hub_config.json` 顶层可选段，缺省即括号里的默认值，必须为正数：

```json
"feishu_keepalive": {"days": 30, "margin_hours": 48, "interval_seconds": 3600}
```

- 单个人续期失败只记日志（不含令牌），不影响别人；飞书返回 20073 时把这份授权标为失效（`refresh_expires_at=0`），用户下次取令牌得到 409，按提示重新登录即可。

## 错误响应

| HTTP 状态 | 含义 |
|---|---|
| 400 | 飞书拒绝刷新；`detail.code` 保留飞书错误码，需排查应用配置或重新授权 |
| 401 | 后台 API Key 缺少或错误 |
| 403 | 指定用户未配置为管理员 |
| 404 | client 已删除或未注册 |
| 409 | 需要重新授权或选择账号；看 `detail.code` |
| 422 | 参数类型错误 |
| 502 | 飞书请求暂时失败；保留现有凭证，可稍后重试 |
| 503 | API Key 或管理员列表未配置，后台功能禁用 |

## 配置与维护

`.env` 新增 `HUB_ADMIN_API_KEY=<随机长密钥>`；可选 `HUB_TOKEN_DB_PATH`，默认 `data/hub_tokens.sqlite3`。
生成 API Key：`python -c "import secrets; print(secrets.token_urlsafe(32))"`。
修改环境变量后执行 `systemctl --user restart pm-hub`；`hub_config.json` 仍热加载。

数据库权限为 `0600`，不进入 Git。凭证数据需随服务备份，使用 SQLite backup API，避免直接复制运行中的 WAL 数据库文件。
保持单个 uvicorn 进程，勿增加 `--workers`：授权码和续期锁在进程内；同一用户的取 token、客户端刷新和新授权交付串行执行。

后台续期后，原客户端拿着旧刷新凭证调用 `/hub/api/refresh` 时，Hub 根据按人的凭证摘要返回当前凭证，避免重复消耗一次性刷新凭证；旧摘要保留至相应到期时间。
原 `/hub/api/token`、`/hub/api/refresh`、`/hub/api/tenant-token` 的参数和响应字段保持兼容（wikilogger、minute-archivist 不用改）。
日志记录 client、open_id 和结果，不记录 access_token、refresh_token 或 API Key。

## 线上部署与回退（本次令牌集中改造）

1. **改线上 `hub_config.json`**（不在仓库里）：给 chatlogger 那项加 `"tokens": "hub"`；按需加 `feishu_keepalive` 段（不加用默认值）。保存后改动即时生效，但建议直接按顺序部署。
2. **部署顺序：Hub 先于 chatlogger**。先更新 Hub（`pm-hub`）并重启——新 Hub 对旧应用完全兼容，wikilogger、minute-archivist 不受影响；chatlogger 旧版此时仍按 legacy 拿到令牌（tokens 字段加了就按 hub，旧版 chatlogger 拿不到刷新令牌会掉线，所以 chatlogger 的更新要紧接着做，两步之间不要隔太久）。再更新 chatlogger 并重启，其 `init_db` 会自动清空数据库里的旧令牌列。
3. **回退**：先回退 chatlogger（旧版要自存令牌，登录后会重新往 users 表写令牌列，能正常工作），再回退 Hub——旧版 Hub 读旧 `user_tokens` 表，迁移后该表不再写入，里面的凭证是迁移时刻的快照，多半已过期，回退后用户需在各应用重新登录一次。`feishu_grants` 等新表旧版 Hub 不读，保留无害。

测试：`python -m unittest discover -s tests -p 'test_*.py'`。覆盖鉴权、管理员范围、续期、并发、旧客户端兼容、授权码交付、重启保留和 Unix 文件权限。

## OAuth 2.1 授权服务器（MCP 客户端登录）

Hub 兼做 OAuth 2.1 授权服务器：claude.ai 自定义连接器、Claude Code、Codex 等 MCP 客户端用飞书账号登录，拿到 ES256 签名的访问令牌（JWT）。chatlog-mcp、PM 助理的 MCP 等受保护资源用 Hub 公布的公钥自行校验，不必回来查询。

| 模块 | 职责 |
|---|---|
| `hub_oauth.py` | 端点、授权流程、页面；`install(app)` 一次挂好 |
| `hub_oauth_settings.py` | `hub_config.json` 的 `oauth` 段：解析、校验、`permits()`（此人现在能否访问） |
| `hub_oauth_clients.py` | 回调地址校验、三种客户端来源、动态注册 |
| `hub_oauth_store.py` | SQLite 存储，所有 SQL 只在这里 |
| `hub_oauth_keys.py` | 签名钥匙的生成、轮换、公布 |

飞书登录与兄弟应用共用 `auth_hub.feishu_identity`。Hub 自带的登录流程用 `auth_hub.register_internal_callback("@名称", 处理函数)` 登记，`/hub/callback` 按 state 里的名称转过去；所以兄弟应用的 id 不能以 `@` 开头。

### 端点

| 端点 | 说明 |
|---|---|
| `GET /.well-known/oauth-authorization-server/hub` | RFC 8414 元数据，`GET /hub/.well-known/oauth-authorization-server` 内容相同。前者不在 `/hub/` 下，网关要单独转发 |
| `GET /hub/oauth/jwks` | 公钥集合 |
| `GET /hub/oauth/authorize` | 授权码 + PKCE（只收 S256）入口，转到飞书登录 |
| `POST /hub/oauth/consent` | 同意页提交 |
| `POST /hub/oauth/token` | `authorization_code`、`refresh_token` |
| `POST /hub/oauth/register` | 动态注册（RFC 7591），`oauth.dcr` 可关；每个来源 IP 每小时 20 次，总共每小时 200 次 |
| `POST /hub/oauth/revoke` | 吊销刷新令牌所在的整族（RFC 7009） |

访问令牌默认 1 小时有效，含 `iss`、`sub`（飞书 open_id）、`aud`（资源地址）、`scope`、`client_id`、`iat`、`exp`、`jti`，没有姓名等其他个人信息。访问令牌不能中途吊销，靠短有效期失效。刷新令牌默认 30 天，每次刷新都换新；旧的再次出现视为泄露，整族吊销，用户要重新登录。

### 客户端三种来源

1. **预登记**：`oauth.clients`。
2. **动态注册**：回调地址须是 http 回环，或 https 且主机在 `oauth.redirect_hosts`。
3. **客户端元数据文档**：`client_id` 本身是 https 地址，Hub 现取该文档。只访问 `oauth.trusted_client_hosts` 里的主机，不跟随重定向，总时长 5 秒、最大 10 KB，成功结果缓存 1 小时。claude.ai 和 Claude Code 用的就是这种 `client_id`，但线上的 NAS 取不到文档：2026-12-15 实测，claude.ai 对它返回 302 到「本地区不可用」。所以线上把这两份公开文档的内容预先登记在 `oauth.clients`，`trusted_client_hosts` 留空，不再现取。Claude 换回调地址或客户端编号时要手工改这里。

回调地址必须与登记的逐字相同；回环地址忽略端口。核实回调地址之前出的错只显示页面，绝不跳转。

### 安全要点

- 授权码、刷新令牌、客户端 secret、CSRF 只存 sha256，都不写日志。预登记客户端的 secret 例外，它在 `hub_config.json` 里，与兄弟应用一样。
- 登录和同意必须在发起授权的同一个浏览器里完成（`__Host-hub_oauth` cookie），防止诱导别人替自己登录。
- 每次授权都显示同意页，只有明确点「同意」才发授权码。
- `allowed_open_ids`、资源和 scope 在登录、同意、换令牌、刷新时都按当前配置检查。

### 钥匙轮换

`python -m hub_oauth_keys rotate` 生成新钥匙并立即用它签名，旧公钥继续公布，已发的令牌照常有效，不用重启；`python -m hub_oauth_keys list` 查看。超过一个访问令牌有效期后可以删掉旧的 PEM 文件。

### 受保护资源：PM 助理的 MCP（v1.17.0）

业务进程自己的 MCP 入口（`mcp_server.py`，说明见 `docs/架构/操作层.md` 第 8 节）也是 Hub 的受保护资源。资源一侧的验证在 `hub_resource.py`：取 `{issuer}/oauth/jwks` 的公钥（按 kid 缓存，未知 kid 每分钟最多重取一次），核对 `typ=at+jwt`、签名、`iss`、`aud`、`exp`，不碰 Hub 的数据库。以后的 Web 聊天、App 接口用同一个模块。

开放需要两处配置：

1. `hub_config.json` 的 `oauth.resources` 加一项（改完即生效）：

   ```json
   {"resource": "https://pm.tmhcorps.cn/mcp", "name": "PM 助理",
    "scopes": {"pm.read": "查询你负责的项目台账、你的会话存档和个人记忆",
               "pm.write": "以你的名义新建和修改待办、事项，记住或删除个人记忆"},
    "allowed_open_ids": []}
   ```

   只想开放查询，就只写 `pm.read`；客户端申请 `pm.write` 会被拒。

2. 业务的 `.env`：`MCP_PUBLIC_URL=https://pm.tmhcorps.cn/mcp`（必须与上面的 `resource` 逐字相同）。业务和 Hub 在同一个 compose 里时，建议 `MCP_JWKS_URL=http://hub:8002/hub/oauth/jwks`，不经公网取公钥。改完重启 business。

### 线上部署（2026-12-15 起）

- **地址**：issuer `https://pm.tmhcorps.cn/hub`；受保护资源 `https://pm.tmhcorps.cn/chatlog/mcp`（chatlog-mcp）。
- **镜像**：`pm-assist:hub-d354eea`，在原 Hub 镜像 `1.4.1-0a39c8c` 上只加 PyJWT、cryptography 及其依赖。Hub 的代码仍由 `./app` 只读挂载提供，改代码就是更新 `app/` 里的文件再重启 Hub。
- **网关**：`nginx.conf` 把 `/.well-known/oauth-authorization-server/hub` 转给 Hub，把 `/chatlog/mcp` 和 `/.well-known/oauth-protected-resource/chatlog/mcp` 转给 `chatlog-mcp:5001`。它是单文件挂载，要原地改写，换成新文件容器里看不到。
- **配置**：`app/hub_config.json` 的 `oauth` 段，改完即生效，不用重启。
- **存储**：`hub/hub_oauth.sqlite3`（`HUB_OAUTH_DB_PATH`）和 `hub/oauth_keys/`（`HUB_OAUTH_KEY_DIR`）。每日备份没有包含 `hub/`；丢了的后果是所有人重新登录授权。
- **发布与回退**：发布目录 `releases/hub-oauth-d354eea`，`ship.py check` 在隔离容器里测试，`ship.py switch` 备份后切换、失败自动恢复。手工回退：把 `backups/20261215T095538Z-pre-hub-oauth-u34n32qt/` 里的 `compose.yaml`、`nginx.conf`、`app/` 下的文件按原路径写回，重启 `hub`，再 `nginx -s reload`。
- 只重启 Hub，业务进程不受影响。
