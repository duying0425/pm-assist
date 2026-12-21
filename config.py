import os
import secrets
import logging
from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)

FEISHU_APP_ID = os.environ["FEISHU_APP_ID"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET"]
FEISHU_VERIFICATION_TOKEN = os.environ["FEISHU_VERIFICATION_TOKEN"]

OPENROUTER_API_KEY = os.environ["OPENROUTER_API_KEY"]
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://router.tmhcorps.cn/v1")
AI_MODEL = os.getenv("AI_MODEL", "anthropic/claude-sonnet-4-5")

ADMIN_OPEN_IDS = set(filter(None, os.getenv("ADMIN_OPEN_IDS", "").split(",")))
NOTIFY_OPEN_IDS = set(filter(None, os.getenv("NOTIFY_OPEN_IDS", "").split(",")))
NOTIFY_SERVICE_STATUS = os.getenv("NOTIFY_SERVICE_STATUS", "false").strip().lower() in (
    "1", "true", "yes", "on"
)
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "20"))


def _parse_ingest_keys(raw: str) -> list[dict[str, str]]:
    """Parse channel:uploader:key entries without ever logging credential material."""
    entries: list[dict[str, str]] = []
    for index, item in enumerate(raw.split(","), start=1):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":", 2)
        if len(parts) != 3 or not all(part.strip() for part in parts):
            log.warning("Skipping malformed INGEST_KEYS entry at position %d", index)
            continue
        channel, uploader_open_id, key = (part.strip() for part in parts)
        entries.append({"channel": channel, "uploader_open_id": uploader_open_id, "key": key})
    return entries


INGEST_KEYS = _parse_ingest_keys(os.getenv("INGEST_KEYS", ""))


def _parse_key_check_clients(raw: str) -> list[dict[str, str]]:
    """Parse service:secret entries without ever logging the secret."""
    entries: list[dict[str, str]] = []
    for index, item in enumerate(raw.split(","), start=1):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":", 1)
        if len(parts) != 2 or not all(part.strip() for part in parts):
            log.warning("Skipping malformed KEY_CHECK_CLIENTS entry at position %d", index)
            continue
        entries.append({"service": parts[0].strip(), "secret": parts[1].strip()})
    return entries


# 允许调 /api/keys/check 核对个人密钥的服务（服务名:服务密钥，逗号分隔）
KEY_CHECK_CLIENTS = _parse_key_check_clients(os.getenv("KEY_CHECK_CLIENTS", ""))
# chatlog 的 MCP 对外地址（个人密钥「聊天记录只读」用途的说明里给用户看），不配置就不写
CHATLOG_MCP_URL = os.getenv("CHATLOG_MCP_URL", "").strip().rstrip("/")
INTAKE_STORE_DIR = os.getenv(
    "INTAKE_STORE_DIR", os.path.join(os.path.dirname(__file__), "data", "intake")
)

# Web 管理后台 session 签名密钥。未配置时每次重启生成新密钥（重启后需重新登录）。
SESSION_SECRET = os.getenv("SESSION_SECRET") or secrets.token_hex(32)

# ── MCP：外部 AI（Claude、Codex 等）调用操作层（mcp_server.py，挂在业务进程上）──
# 对外完整地址，如 https://pm.tmhcorps.cn/mcp；不配置就不开放 MCP。
# 同一地址要登记成 hub_config.json 里 oauth.resources 的一项（scope：pm.read、pm.write）。
WEB_PUBLIC_URL = os.getenv("WEB_PUBLIC_URL", "https://pm.tmhcorps.cn").strip().rstrip("/")  # 网页端链接（设置口令等）

# ── 网页登录经 Hub（web_auth.py；pm-web 应用）──
# 业务进程访问 Hub 的地址（线上用内网 http://hub:8002），换 auth_code 用
HUB_URL = os.getenv("HUB_URL", "").strip().rstrip("/")
# 浏览器跳 Hub 用的地址，默认 https://pm.tmhcorps.cn
HUB_PUBLIC_URL = os.getenv("HUB_PUBLIC_URL", "").strip().rstrip("/") or WEB_PUBLIC_URL
# hub_config.json 里登记的应用（见 hub_config.json.example 的 pm-web 项）
HUB_CLIENT_ID = os.getenv("HUB_CLIENT_ID", "pm-web")
# 没配时网页上不显示飞书登录按钮，只能用登录名口令（开发和测试环境）
HUB_CLIENT_SECRET = os.getenv("HUB_CLIENT_SECRET", "")

MCP_PUBLIC_URL = os.getenv("MCP_PUBLIC_URL", "").strip().rstrip("/")
# 签发访问令牌的 Hub（issuer）与其公钥地址
MCP_OAUTH_ISSUER = os.getenv("MCP_OAUTH_ISSUER", "https://pm.tmhcorps.cn/hub").strip().rstrip("/")
MCP_JWKS_URL = os.getenv("MCP_JWKS_URL", "").strip() or f"{MCP_OAUTH_ISSUER}/oauth/jwks"
# 反向代理转发时的其他 Host 值，逗号分隔（DNS rebinding 防护）
MCP_ALLOWED_HOSTS = [h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

# ── 认证跳板 Hub（hub_main.py 独立进程使用；业务进程忽略）──
# Hub 对外回调地址，需在飞书开放平台「安全设置-重定向URL」中添加
HUB_CALLBACK_URI = os.getenv("HUB_CALLBACK_URI", "https://pm.tmhcorps.cn/hub/callback")
# state 签名密钥，未配置时复用 SESSION_SECRET
HUB_SECRET = os.getenv("HUB_SECRET") or SESSION_SECRET
# 接入应用注册表与全局授权 scope 见 hub_config.json（热加载，改动免重启）

# 后台取用户 token：独立 API Key，仅允许 ADMIN_OPEN_IDS 中已授权的账号。
HUB_ADMIN_API_KEY = os.getenv("HUB_ADMIN_API_KEY", "")
HUB_TOKEN_DB_PATH = os.getenv(
    "HUB_TOKEN_DB_PATH", os.path.join(os.path.dirname(__file__), "data", "hub_tokens.sqlite3")
)
# OAuth 2.1 授权服务器（hub_oauth_store.py / hub_oauth_keys.py 使用）
HUB_OAUTH_DB_PATH = os.getenv(
    "HUB_OAUTH_DB_PATH", os.path.join(os.path.dirname(__file__), "data", "hub_oauth.sqlite3")
)
# ES256 签名钥匙目录，每把钥匙一个 PEM 文件
HUB_OAUTH_KEY_DIR = os.getenv(
    "HUB_OAUTH_KEY_DIR", os.path.join(os.path.dirname(__file__), "data", "oauth_keys")
)
