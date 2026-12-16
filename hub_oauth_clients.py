"""OAuth 客户端：地址校验、三种来源的统一解析、动态注册。

三种来源都归一为 OAuthClient，后面的授权和令牌流程不再区分：
1. hub_config.json 的 oauth.clients 预登记；
2. 动态注册（DCR，RFC 7591），存在 HubOAuthStore；
3. 客户端元数据文档（CIMD）：client_id 本身是 https 地址，现取该文档。
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Callable, Collection, Iterable
from urllib.parse import SplitResult, urlsplit

import httpx

from hub_oauth_store import HubOAuthStore


class OAuthError(Exception):
    """协议错误。description 会发给客户端：只用英文 ASCII（RFC 6749 5.2），不带用户输入。"""

    def __init__(self, code: str, description: str, status: int = 400):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.status = status


# ── 地址校验 ─────────────────────────────────────────────────

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_URL = 2048
# RFC 3986 允许的字符。反斜杠、空白、控制字符一律不收：浏览器把 "\" 当 "/"，
# urlsplit 不这么看，"https://evil.com\@claude.ai/" 两边会认成不同的主机。
_URL_CHARS = re.compile(r"[A-Za-z0-9\-._~:/?@!$&'()*+,;=%\[\]]+")


def parse_url(value: object) -> SplitResult | None:
    """严格解析绝对地址；含糊的写法（userinfo、片段、非法字符、坏端口）返回 None。"""
    if not isinstance(value, str) or len(value) > _MAX_URL or not _URL_CHARS.fullmatch(value):
        return None
    try:
        parts = urlsplit(value)
        parts.port  # 端口非法时在这里抛 ValueError
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname or "@" in parts.netloc:
        return None
    return parts


def is_loopback(url: str) -> bool:
    """http 回环地址（本机程序的回调）。"""
    parts = parse_url(url)
    return parts is not None and parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS


def redirect_uri_allowed(uri: object, hosts: Collection[str]) -> bool:
    """可登记的回调地址：http 回环，或 https 且主机在 hosts 里。"""
    parts = parse_url(uri)
    if parts is None:
        return False
    return is_loopback(uri) or (parts.scheme == "https" and parts.hostname in hosts)


def redirect_uri_matches(registered: str, presented: str) -> bool:
    """与登记地址逐字相同；回环地址按 RFC 8252 7.3 忽略端口，其余部分仍须相同。"""
    got = parse_url(presented)
    if got is None:
        return False
    if registered == presented:
        return True
    if not (is_loopback(registered) and is_loopback(presented)):
        return False
    reg = urlsplit(registered)
    return (reg.hostname, reg.path, reg.query) == (got.hostname, got.path, got.query)


# ── 统一的客户端 ─────────────────────────────────────────────

@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    # 机密客户端核对 secret 的函数（可能读数据库，放线程里调用）；None 为公共客户端
    verify_secret: Callable[[str], bool] | None = field(default=None, repr=False, compare=False)

    def accepts_redirect(self, uri: str) -> bool:
        return any(redirect_uri_matches(registered, uri) for registered in self.redirect_uris)


class ClientRegistry:
    """按 client_id 找客户端，不关心它来自哪里。"""

    def __init__(self, configured: Iterable[OAuthClient], trusted_hosts: Collection[str],
                 store: Callable[[], HubOAuthStore]):
        self._configured = {client.client_id: client for client in configured}
        self._trusted_hosts = trusted_hosts
        self._store = store

    async def find(self, client_id: str) -> OAuthClient:
        """找不到抛 invalid_client；元数据文档暂时取不到抛 temporarily_unavailable。"""
        if client := self._configured.get(client_id):
            return client
        if client_id.startswith(DCR_PREFIX):
            client = await asyncio.to_thread(self._registered, client_id)
        elif client_id.startswith("https://"):
            client = await _documented_client(client_id, self._trusted_hosts)
        if client is None:
            raise _unknown_client("unknown client_id")
        return client

    def _registered(self, client_id: str) -> OAuthClient | None:
        record = self._store().get_client(client_id)
        if record is None:
            return None
        return OAuthClient(
            client_id, record.client_name, tuple(record.redirect_uris),
            partial(self._store().client_secret_matches, client_id) if record.has_secret else None)

    async def authenticate(self, client_id: str, secret: str) -> OAuthClient:
        """公共客户端不得带 secret；机密客户端的 secret 必须正确。"""
        client = await self.find(client_id)
        if client.verify_secret is None:
            valid = not secret
        else:
            valid = bool(secret) and await asyncio.to_thread(client.verify_secret, secret)
        if not valid:
            raise _unknown_client("client authentication failed")
        return client


def _unknown_client(description: str) -> OAuthError:
    return OAuthError("invalid_client", description, 401)


# ── 动态注册（RFC 7591）──────────────────────────────────────

DCR_PREFIX = "dcr_"
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
_MAX_REDIRECT_URIS = 5
_MAX_NAME = 100


class RateLimiter:
    """固定窗口计数；过期的来源随手清掉，内存不会一直涨。"""

    def __init__(self, limit: int, window: float = 3600.0,
                 clock: Callable[[], float] = time.monotonic):
        self._limit, self._window, self._clock = limit, window, clock
        self._lock = threading.Lock()
        self._counts: dict[str, tuple[float, int]] = {}

    def allow(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            self._counts = {k: v for k, v in self._counts.items() if now - v[0] < self._window}
            started, count = self._counts.get(key, (now, 0))
            if count >= self._limit:
                return False
            self._counts[key] = (started, count + 1)
            return True


def register_client(store: HubOAuthStore, metadata: dict, redirect_hosts: Collection[str]) -> dict:
    """登记一个客户端，返回 RFC 7591 注册结果；secret 明文只在这里出现一次。"""
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= _MAX_REDIRECT_URIS:
        raise OAuthError("invalid_redirect_uri",
                         f"redirect_uris must list 1 to {_MAX_REDIRECT_URIS} URIs")
    if not all(redirect_uri_allowed(uri, redirect_hosts) for uri in uris):
        raise OAuthError("invalid_redirect_uri",
                         "each redirect URI must be http loopback or https on an allowed host")
    name = metadata.get("client_name") or "未命名客户端"
    if not isinstance(name, str) or len(name) > _MAX_NAME:
        raise OAuthError("invalid_client_metadata",
                         f"client_name must be a string of at most {_MAX_NAME} characters")
    method = metadata.get("token_endpoint_auth_method") or "none"
    if method not in AUTH_METHODS:
        raise OAuthError("invalid_client_metadata",
                         "token_endpoint_auth_method must be one of " + ", ".join(AUTH_METHODS))

    secret = None if method == "none" else "csec_" + secrets.token_urlsafe(32)
    record = store.register_client(name, uris, method, secret)
    result = {
        "client_id": record.client_id,
        "client_id_issued_at": int(record.created_at),
        "client_name": record.client_name,
        "redirect_uris": record.redirect_uris,
        "token_endpoint_auth_method": method,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if secret is not None:
        result |= {"client_secret": secret, "client_secret_expires_at": 0}
    return result


# ── 客户端元数据文档（CIMD）──────────────────────────────────

_DOCUMENT_TTL = 3600.0
_DOCUMENT_BYTES = 10 * 1024
_DOCUMENT_SECONDS = 5.0
_documents: dict[str, tuple[float, OAuthClient]] = {}


async def _documented_client(client_id: str, trusted_hosts: Collection[str]) -> OAuthClient:
    """取客户端元数据文档，成功结果缓存 1 小时；只访问白名单主机，Hub 不会被用来访问别处。"""
    url = parse_url(client_id)
    if (url is None or url.scheme != "https" or url.port not in (None, 443)
            or url.hostname not in trusted_hosts or not url.path.strip("/")):
        raise _unknown_client("client_id host is not trusted")
    now = time.monotonic()
    if (cached := _documents.get(client_id)) and now - cached[0] < _DOCUMENT_TTL:
        return cached[1]
    client = _client_from_document(client_id, url.hostname, await _fetch_document(client_id))
    for key in [k for k, (fetched, _) in _documents.items() if now - fetched >= _DOCUMENT_TTL]:
        del _documents[key]
    _documents[client_id] = (now, client)
    return client


async def _fetch_document(url: str) -> bytes:
    """不跟随重定向；总时长和大小都有上限，边读边计数。"""
    body = bytearray()
    try:
        async with asyncio.timeout(_DOCUMENT_SECONDS), \
                httpx.AsyncClient(follow_redirects=False) as http, \
                http.stream("GET", url, headers={"Accept": "application/json"}) as response:
            if response.status_code >= 500 or response.status_code == 429:
                raise _document_unavailable()
            if response.status_code != 200:
                raise _unknown_client("client metadata document not found")
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _DOCUMENT_BYTES:
                    raise _unknown_client("client metadata document is too large")
    except (httpx.HTTPError, TimeoutError):
        raise _document_unavailable() from None
    return bytes(body)


def _document_unavailable() -> OAuthError:
    return OAuthError("temporarily_unavailable", "client metadata document is unavailable", 503)


def _client_from_document(client_id: str, host: str, body: bytes) -> OAuthClient:
    try:
        document = json.loads(body)
    except ValueError:
        document = None
    if not isinstance(document, dict) or document.get("client_id") != client_id:
        raise _unknown_client("client metadata document does not match client_id")
    if (document.get("token_endpoint_auth_method") or "none") != "none":
        raise _unknown_client("client metadata document must describe a public client")
    uris = document.get("redirect_uris")
    # 不合规的地址不登记，其余照用；请求时用到它会按「回调地址不符」拒绝
    usable = tuple(uri for uri in uris if redirect_uri_allowed(uri, {host})) \
        if isinstance(uris, list) else ()
    if not usable:
        raise _unknown_client("client metadata document has no usable redirect_uris")
    name = document.get("client_name")
    return OAuthClient(client_id, name[:_MAX_NAME] if isinstance(name, str) and name else host, usable)
