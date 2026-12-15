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
INTAKE_STORE_DIR = os.getenv(
    "INTAKE_STORE_DIR", os.path.join(os.path.dirname(__file__), "data", "intake")
)

# Web 管理后台 session 签名密钥。未配置时每次重启生成新密钥（重启后需重新登录）。
SESSION_SECRET = os.getenv("SESSION_SECRET") or secrets.token_hex(32)
# 飞书 OAuth 回调地址，需与飞书开放平台配置一致
ADMIN_REDIRECT_URI = os.getenv("ADMIN_REDIRECT_URI", "https://pm.tmhcorps.cn/admin/oauth/callback")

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
