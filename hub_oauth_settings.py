"""hub_config.json 的 oauth 段：一处解析和校验，得到不可变的 OAuthSettings。

写错的地方直接报错并指明是哪一项，包括不认识的字段名：把 allowed_open_ids
拼错却不报，等于悄悄对所有人放开。以 "_" 开头的字段当作注释。
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass

from hub_oauth_clients import OAuthClient, is_loopback, parse_url

# 元数据地址 /.well-known/oauth-authorization-server/hub 由它决定（RFC 8414 3.1）
ISSUER_PATH = "/hub"
_CLAUDE_HOSTS = ["claude.ai", "claude.com"]


@dataclass(frozen=True)
class OAuthResource:
    """一个受保护资源。"""

    resource: str
    name: str
    scopes: dict[str, str]             # scope -> 给用户看的说明
    allowed_open_ids: frozenset[str]   # 空 = 不限制


@dataclass(frozen=True)
class OAuthSettings:
    issuer: str
    resources: tuple[OAuthResource, ...]
    redirect_hosts: frozenset[str]
    trusted_client_hosts: frozenset[str]
    clients: tuple[OAuthClient, ...]
    dcr: bool
    access_token_ttl: int
    refresh_token_ttl: int             # 秒

    def resource(self, url: str) -> OAuthResource | None:
        return next((r for r in self.resources if r.resource == url), None)

    def permits(self, resource_url: str, scope: str, open_id: str) -> bool:
        """此人现在能否以这些 scope 访问该资源；授权、换令牌、刷新时都查，改配置即生效。"""
        resource = self.resource(resource_url)
        return (resource is not None
                and set(scope.split()) <= set(resource.scopes)
                and (not resource.allowed_open_ids or open_id in resource.allowed_open_ids))


def parse(section: object) -> OAuthSettings:
    """解析 oauth 段；有误抛 ValueError，消息指明哪一项。"""
    _fields(section, "oauth", {"issuer", "resources", "redirect_hosts", "trusted_client_hosts",
                               "clients", "dcr", "access_token_ttl", "refresh_token_ttl_days"})
    issuer = section.get("issuer")
    parts = parse_url(issuer)
    if parts is None or parts.scheme != "https" or parts.path != ISSUER_PATH or parts.query:
        raise ValueError(f"oauth.issuer 必须形如 https://主机{ISSUER_PATH}，末尾不带斜杠")
    dcr = section.get("dcr", True)
    if not isinstance(dcr, bool):
        raise ValueError("oauth.dcr 必须是 true 或 false")
    resources = _items(section, "resources", _resource)
    if not resources:
        raise ValueError("oauth.resources 不能为空")
    _unique([r.resource for r in resources], "oauth.resources 的 resource")
    clients = _items(section, "clients", _client)
    _unique([c.client_id for c in clients], "oauth.clients 的 client_id")
    return OAuthSettings(
        issuer=issuer, resources=resources, clients=clients, dcr=dcr,
        redirect_hosts=_hosts(section, "redirect_hosts"),
        trusted_client_hosts=_hosts(section, "trusted_client_hosts"),
        access_token_ttl=_positive(section, "access_token_ttl", 3600),
        refresh_token_ttl=_positive(section, "refresh_token_ttl_days", 30) * 86400)


def _resource(item: object, where: str) -> OAuthResource:
    _fields(item, where, {"resource", "name", "scopes", "allowed_open_ids"})
    url = item.get("resource")
    parts = parse_url(url)
    if parts is None or not (parts.scheme == "https" or is_loopback(url)):
        raise ValueError(f"{where}.resource 必须是 https 地址（本机测试可用 http 回环地址）")
    scopes = item.get("scopes")
    if not isinstance(scopes, dict) or not scopes or not all(
            name and not any(c.isspace() for c in name) and isinstance(text, str)
            for name, text in scopes.items()):
        raise ValueError(f"{where}.scopes 必须是非空对象，格式为 scope: 说明")
    return OAuthResource(url, _text(item, "name", where, default=url), dict(scopes),
                         frozenset(_texts(item.get("allowed_open_ids", []), f"{where}.allowed_open_ids")))


def _client(item: object, where: str) -> OAuthClient:
    _fields(item, where, {"client_id", "client_name", "redirect_uris", "secret"})
    client_id = _text(item, "client_id", where)
    uris = _texts(item.get("redirect_uris"), f"{where}.redirect_uris")
    if not uris or not all((p := parse_url(uri)) and (p.scheme == "https" or is_loopback(uri))
                           for uri in uris):
        raise ValueError(f"{where}.redirect_uris 必须是 https 或 http 回环地址，至少一个")
    verify = None
    if "secret" in item:
        expected = _text(item, "secret", where).encode()

        def verify(secret: str) -> bool:
            return hmac.compare_digest(expected, secret.encode())
    return OAuthClient(client_id, _text(item, "client_name", where, default=client_id),
                       tuple(uris), verify)


# ── 取值与报错 ───────────────────────────────────────────────

def _fields(value: object, where: str, known: set[str]) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{where} 必须是对象")
    unknown = sorted(key for key in value if key not in known and not key.startswith("_"))
    if unknown:
        raise ValueError(f"{where} 有不认识的字段：{'、'.join(unknown)}")


def _items(section: dict, key: str, parse_item) -> tuple:
    value = section.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"oauth.{key} 必须是数组")
    return tuple(parse_item(item, f"oauth.{key}[{i}]") for i, item in enumerate(value))


def _text(item: dict, key: str, where: str, default: str | None = None) -> str:
    value = item.get(key, default)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}.{key} 必须是非空字符串")
    return value


def _texts(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{where} 必须是字符串数组")
    return value


def _hosts(section: dict, key: str) -> frozenset[str]:
    hosts = _texts(section.get(key, _CLAUDE_HOSTS), f"oauth.{key}")
    if any("/" in host or ":" in host for host in hosts):
        raise ValueError(f"oauth.{key} 只写主机名，不带协议、端口和路径")
    return frozenset(host.lower() for host in hosts)


def _positive(section: dict, key: str, default: int) -> int:
    value = section.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"oauth.{key} 必须是正整数")
    return value


def _unique(values: list[str], where: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{where} 有重复")
