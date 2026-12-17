"""受保护资源一侧：核对 Hub 签发的访问令牌（RFC 9068 JWT），得出调用者。

Hub（hub_oauth.py）是授权服务器，用 ES256 签访问令牌，公钥在 ``{issuer}/oauth/jwks``。
资源服务器（本仓库的 MCP，以后的 Web 聊天、App 接口）只做三件事：取公钥、验签和声明、
按 ``sub``（飞书 open_id）找到本系统的账号。验证不访问 Hub 的数据库，Hub 和业务进程可以分开部署。

写法与 chatlog-mcp（chatlogger 仓库 chatlog_mcp/auth.py）一致：钥匙按 kid 缓存、未知 kid 限频重取、
``typ`` 必须是 at+jwt、算法由钥匙决定、iss/aud/exp 都核对，失败只记原因类别，不记令牌。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import jwt

log = logging.getLogger("hub_resource")

JWKS_MAX_BYTES = 64 * 1024
LEEWAY_SECONDS = 30


class SigningKeySource(Protocol):
    def get_signing_key_from_jwt(self, token: str) -> Any: ...


class JwksCache:
    """Hub 的公钥，从 JWKS 地址取来放在内存里。

    超过 ``lifespan`` 秒，或令牌里出现不认识的 kid 时重取；但两次重取至少隔 ``min_refresh`` 秒，
    免得乱写的 kid 让每个请求都去打 Hub。重取失败时继续用已有的钥匙。"""

    def __init__(self, url: str, *, lifespan: float = 300, min_refresh: float = 60, timeout: float = 5,
                 fetch: Callable[[str, float], bytes] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.url, self.lifespan, self.min_refresh, self.timeout = url, lifespan, min_refresh, timeout
        self._fetch = fetch or _http_get
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        kid = jwt.get_unverified_header(token).get("kid")
        if not isinstance(kid, str) or not kid:
            raise jwt.PyJWKClientError("token has no kid")
        with self._lock:
            now = self._clock()
            age = None if self._fetched_at is None else now - self._fetched_at
            if age is None or age >= self.lifespan or (kid not in self._keys and age >= self.min_refresh):
                self._refresh(now)
            key = self._keys.get(kid)
        if key is None:
            raise jwt.PyJWKClientError(f"unknown kid {kid!r}")
        return key

    def _refresh(self, now: float) -> None:
        try:
            keys = {}
            for jwk in json.loads(self._fetch(self.url, self.timeout)).get("keys", []):
                if jwk.get("kid") and jwk.get("use", "sig") == "sig":
                    try:
                        keys[jwk["kid"]] = jwt.PyJWK.from_dict(jwk)
                    except jwt.PyJWTError:
                        log.warning("JWKS: skipped key %s that cannot be used", jwk.get("kid"))
            self._keys = keys
        except Exception as exc:     # 网络或格式问题：保留已有的钥匙
            log.warning("JWKS fetch from %s failed (%s); keeping %d known keys",
                        self.url, type(exc).__name__, len(self._keys))
        self._fetched_at = now


def _http_get(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - 配置的 https 地址
        data = response.read(JWKS_MAX_BYTES + 1)
    if len(data) > JWKS_MAX_BYTES:
        raise ValueError("JWKS document too large")
    return data


@dataclass(frozen=True)
class VerifiedToken:
    """验过的访问令牌：谁（飞书 open_id）、哪个客户端、哪些 scope、何时过期。"""
    open_id: str
    client_id: str
    scopes: frozenset[str]
    expires_at: int


class Rejected(Exception):
    """令牌不被接受；reason 是给日志的原因类别。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_REASONS: tuple[tuple[type[BaseException], str], ...] = (
    (jwt.InvalidSignatureError, "bad signature"),
    (jwt.InvalidAlgorithmError, "disallowed algorithm"),
    (jwt.ExpiredSignatureError, "expired"),
    (jwt.InvalidIssuerError, "wrong issuer"),
    (jwt.InvalidAudienceError, "wrong audience"),
    (jwt.MissingRequiredClaimError, "missing required claim"),
    (jwt.DecodeError, "malformed token"),
    (jwt.InvalidTokenError, "invalid token"),
    (jwt.PyJWKClientError, "signing key unavailable"),
)


class HubTokenVerifier:
    """核对 Hub 签发、给某个资源（audience）的访问令牌。同步方法，异步入口放到线程里调。"""

    def __init__(self, *, issuer: str, audience: str, jwks_url: str = "",
                 keys: SigningKeySource | None = None) -> None:
        if keys is None and not jwks_url:
            raise ValueError("HubTokenVerifier needs jwks_url or keys")
        self.issuer, self.audience = issuer, audience
        self.keys = keys or JwksCache(jwks_url)

    def verify(self, token: str) -> VerifiedToken:
        """验签和声明；不合格抛 Rejected。"""
        try:
            header = jwt.get_unverified_header(token)
            if str(header.get("typ", "")).lower() != "at+jwt":
                raise Rejected("not an access token (typ)")
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key.key, algorithms=[key.algorithm_name],   # 钥匙定算法，防算法混淆
                                audience=self.audience, issuer=self.issuer, leeway=LEEWAY_SECONDS,
                                options={"require": ["exp", "iat", "sub"]})
        except Rejected:
            raise
        except (jwt.PyJWTError, ValueError) as exc:
            raise Rejected(next((r for kind, r in _REASONS if isinstance(exc, kind)), "invalid token")) from exc
        if not isinstance(claims.get("scope"), str):
            raise Rejected("scope claim is not a string")
        if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
            raise Rejected("sub claim is empty")
        return VerifiedToken(claims["sub"], str(claims.get("client_id") or ""),
                             frozenset(claims["scope"].split()), int(claims["exp"]))
