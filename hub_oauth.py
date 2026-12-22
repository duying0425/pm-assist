"""OAuth 2.1 授权服务器：MCP 客户端用飞书账号登录，换取访问受保护资源的令牌。

流程：/hub/oauth/authorize 校验请求 → 飞书登录（回到 /hub/callback，按 state 转来）
→ 同意页 → 授权码 → /hub/oauth/token 换访问令牌（ES256 JWT）和刷新令牌。

- 配置每次请求现读（hub_oauth_settings），没有 oauth 段时所有端点 404。
- 读写数据库和钥匙文件会阻塞：放在普通 def 路由里，async 函数里用 asyncio.to_thread。
- 授权码、令牌、secret、state 不写日志。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from functools import lru_cache
from typing import Annotated, Callable
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import auth_hub
import config
import hub_oauth_keys
import hub_oauth_settings
from hub_oauth_clients import (
    AUTH_METHODS, CONFIGURED, DOCUMENTED, REGISTERED, ClientRegistry, OAuthClient, OAuthError,
    RateLimiter, is_loopback,
    register_client,
)
from hub_oauth_settings import OAuthResource, OAuthSettings
from hub_oauth_store import HubOAuthStore, PendingRequest

log = logging.getLogger("hub_oauth")
router = APIRouter(prefix="/hub/oauth")
metadata_router = APIRouter()

_INTERNAL_CLIENT = "@oauth"     # state 里的保留名，见 auth_hub.register_internal_callback
_MAX_BODY = 64 * 1024
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}

# 来源 IP 取自代理头，可以伪造，所以另设总量上限
_dcr_per_ip = RateLimiter(20)
_dcr_total = RateLimiter(200)


def install(app: FastAPI) -> None:
    """挂到 Hub 应用上：路由、协议错误的响应格式、飞书回调。"""
    app.include_router(router)
    app.include_router(metadata_router)
    app.add_exception_handler(OAuthError, _error_response)
    auth_hub.register_internal_callback(_INTERNAL_CLIENT, _feishu_callback)


@lru_cache(maxsize=1)
def store() -> HubOAuthStore:
    """首次调用会建库，不要在事件循环里直接调。"""
    return HubOAuthStore(config.HUB_OAUTH_DB_PATH)


# ── 请求的公共部分（FastAPI 依赖）────────────────────────────

def current_settings() -> OAuthSettings:
    section = auth_hub.load_hub_config().get("oauth")
    if section is None:
        raise HTTPException(status_code=404)
    try:
        return hub_oauth_settings.parse(section)
    except ValueError as e:
        log.error("hub_config.json 配置有误: %s", e)
        raise HTTPException(status_code=500, detail="OAuth 配置有误，详见 Hub 日志") from None


Settings = Annotated[OAuthSettings, Depends(current_settings)]


def _registry(settings: OAuthSettings) -> ClientRegistry:
    return ClientRegistry(settings.clients, store)


async def _read_body(request: Request, media_type: str) -> str:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != media_type:
        raise OAuthError("invalid_request", f"content type must be {media_type}")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            raise OAuthError("invalid_request", "request body is too large", 413)
    try:
        return body.decode()
    except UnicodeDecodeError:
        raise OAuthError("invalid_request", "request body must be UTF-8") from None


async def form_params(request: Request) -> dict[str, str]:
    """表单参数；同名参数出现两次即拒绝（RFC 6749 3.2）。"""
    body = await _read_body(request, "application/x-www-form-urlencoded")
    try:
        pairs = parse_qsl(body, keep_blank_values=True, max_num_fields=50)
    except ValueError:
        raise OAuthError("invalid_request", "too many parameters") from None
    params = dict(pairs)
    if len(params) != len(pairs):
        raise OAuthError("invalid_request", "a parameter was sent more than once")
    return params


Form = Annotated[dict[str, str], Depends(form_params)]


async def client_metadata(request: Request) -> dict:
    try:
        metadata = json.loads(await _read_body(request, "application/json"))
        json.dumps(metadata, ensure_ascii=False).encode()   # 孤立的代理字符存不进数据库
    except ValueError:
        metadata = None
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "request body must be a JSON object")
    return metadata


async def authenticated_client(request: Request, settings: Settings, form: Form) -> OAuthClient:
    """客户端认证：none、client_secret_post、client_secret_basic。"""
    client_id, secret = form.get("client_id", ""), form.get("client_secret", "")
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "basic":
        try:
            user, _, password = base64.b64decode(credentials, validate=True).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError):
            raise OAuthError("invalid_client", "malformed Authorization header", 401) from None
        user, password = unquote_plus(user), unquote_plus(password)   # RFC 6749 2.3.1
        if secret or client_id not in ("", user):
            raise OAuthError("invalid_request", "use only one client authentication method")
        client_id, secret = user, password
    return await _registry(settings).authenticate(client_id, secret)


AuthenticatedClient = Annotated[OAuthClient, Depends(authenticated_client)]


async def _error_response(request: Request, error: OAuthError) -> JSONResponse:
    log.warning("rejected path=%s error=%s reason=%s",
                request.url.path, error.code, error.description)
    headers = dict(_NO_STORE)
    if error.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="hub"'
    return JSONResponse({"error": error.code, "error_description": error.description},
                        status_code=error.status, headers=headers)


# ── 授权 ─────────────────────────────────────────────────────

_CODE_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")           # SHA-256 的 base64url
_CODE_VERIFIER = re.compile(r"[A-Za-z0-9\-._~]{43,128}")     # RFC 7636 4.1
_COOKIE = "__Host-hub_oauth"


@router.get("/authorize")
async def authorize(request: Request, settings: Settings):
    query = request.query_params
    redirect_uri, client_state = query.get("redirect_uri", ""), query.get("state", "")
    # 回调地址核实之前出的错只显示页面，绝不跳转
    try:
        client = await _registry(settings).find(query.get("client_id", ""))
        if not client.accepts_redirect(redirect_uri):
            raise OAuthError("invalid_redirect_uri", "redirect_uri is not registered")
    except OAuthError as e:
        return _client_error_page(e)
    try:
        resource, scope = _requested_access(settings, query)
        challenge = _requested_challenge(query)
    except OAuthError as e:
        return _redirect(settings, redirect_uri, client_state,
                         error=e.code, error_description=e.description)

    pending = await asyncio.to_thread(lambda: store().create_pending_request(
        client.client_id, redirect_uri, challenge, resource, scope, client_state))
    response = RedirectResponse(
        auth_hub.feishu_login_url(_INTERNAL_CLIENT, pending.request_id), status_code=303)
    # 登录和同意必须在发起授权的同一个浏览器里完成，否则可以诱导别人替自己登录
    response.set_cookie(_COOKIE, _browser_proof(pending.request_id), max_age=600,
                        path="/", secure=True, httponly=True, samesite="lax")
    return response


def _requested_access(settings: OAuthSettings, query) -> tuple[str, str]:
    """请求的资源和 scope；只有一个资源时可省略 resource，省略 scope 取该资源的全部。"""
    url = query.get("resource", "")
    if not url and len(settings.resources) > 1:
        raise OAuthError("invalid_target", "resource is required")
    resource = settings.resource(url) if url else settings.resources[0]
    if resource is None:
        raise OAuthError("invalid_target", "unknown resource")
    scopes = list(dict.fromkeys(query.get("scope", "").split())) or list(resource.scopes)
    if not set(scopes) <= set(resource.scopes):
        raise OAuthError("invalid_scope", "scope is not available for this resource")
    return resource.resource, " ".join(scopes)


def _requested_challenge(query) -> str:
    if query.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "response_type must be code")
    challenge = query.get("code_challenge", "")
    # 不带 method 按 RFC 7636 等于 plain，同样拒绝
    if query.get("code_challenge_method") != "S256" or not _CODE_CHALLENGE.fullmatch(challenge):
        raise OAuthError("invalid_request", "PKCE with S256 is required")
    return challenge


def _browser_proof(request_id: str) -> str:
    return auth_hub.sign(f"oauth-browser:{request_id}")


def _same_browser(request: Request, request_id: str) -> bool:
    return hmac.compare_digest(_browser_proof(request_id).encode(),
                               request.cookies.get(_COOKIE, "").encode())


def _redirect(settings: OAuthSettings, uri: str, client_state: str, **params: str) -> RedirectResponse:
    """带着结果回到客户端。固定用 303：同意页是 POST，307 会把表单原样转发给客户端。"""
    if client_state:
        params["state"] = client_state
    params["iss"] = settings.issuer
    return RedirectResponse(f"{uri}{'&' if '?' in uri else '?'}{urlencode(params)}",
                            status_code=303, headers=_NO_STORE)


def _denied(settings: OAuthSettings, pending: PendingRequest, reason: str) -> RedirectResponse:
    log.info("authorization denied client=%s resource=%s reason=%s",
             pending.client_id, pending.resource, reason)
    return _redirect(settings, pending.redirect_uri, pending.client_state,
                     error="access_denied", error_description=reason)


async def _feishu_callback(request: Request, request_id: str, code: str, error: str) -> Response:
    """飞书登录回来：记下身份，能访问的显示同意页。"""
    settings = await asyncio.to_thread(current_settings)
    pending = await asyncio.to_thread(lambda: store().get_pending_request(request_id))
    if pending is None or not _same_browser(request, request_id):
        return _expired_page()
    if error or not code:
        await asyncio.to_thread(lambda: store().delete_pending_request(request_id))
        return _denied(settings, pending, "Feishu login was cancelled")
    try:
        identity = await auth_hub.feishu_identity(code, _INTERNAL_CLIENT)
        client = await _registry(settings).find(pending.client_id)
    except auth_hub.FeishuLoginError as e:
        return _error_page("登录失败", e.message, e.status)
    except OAuthError as e:
        return _client_error_page(e)
    if not settings.permits(pending.resource, pending.scope, identity.open_id):
        await asyncio.to_thread(lambda: store().delete_pending_request(request_id))
        return _denied(settings, pending, "this account may not access the resource")

    def bind() -> tuple[PendingRequest | None, str | None]:
        bound = store().bind_identity(request_id, identity.open_id, identity.name)
        return bound, store().mint_csrf(request_id)

    pending, csrf = await asyncio.to_thread(bind)
    if pending is None or csrf is None:
        return _expired_page()
    # 身份经飞书确认了：统一建 Hub 会话（MCP 授权本身不用它免登录，保持现状）
    cfg = await asyncio.to_thread(auth_hub.load_hub_config)
    response = _consent_page(client, settings.resource(pending.resource), pending, csrf)
    return await asyncio.to_thread(
        auth_hub.attach_session, response, identity.open_id, identity.name, cfg)


@router.post("/consent")
def consent(request: Request, settings: Settings, form: Form):
    """同意页的提交；待授权请求用一次即作废，只有明确点「同意」才发授权码。"""
    request_id = form.get("request_id", "")
    if not _same_browser(request, request_id):
        return _expired_page()
    pending = store().consume_pending_request(request_id, form.get("csrf", ""))
    if pending is None:
        return _expired_page()
    if form.get("action") != "approve":
        response = _denied(settings, pending, "the user declined")
    elif not settings.permits(pending.resource, pending.scope, pending.open_id):
        response = _denied(settings, pending, "this account may not access the resource")
    else:
        code = store().issue_authorization_code(
            pending.client_id, pending.redirect_uri, pending.code_challenge,
            pending.resource, pending.scope, pending.open_id)
        log.info("authorization granted client=%s open_id=%s resource=%s scope=%s",
                 pending.client_id, pending.open_id, pending.resource, pending.scope)
        response = _redirect(settings, pending.redirect_uri, pending.client_state, code=code)
    response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response


# ── 令牌 ─────────────────────────────────────────────────────

def _code_grant(settings: OAuthSettings, client: OAuthClient, form: dict[str, str]) -> dict:
    code, redirect_uri, verifier = (
        form.get(name, "") for name in ("code", "redirect_uri", "code_verifier"))
    if not (code and redirect_uri and verifier):
        raise OAuthError("invalid_request", "code, redirect_uri and code_verifier are required")
    granted = store().consume_authorization_code(code, client.client_id, redirect_uri)
    if granted is None:
        raise OAuthError("invalid_grant", "authorization code is invalid, expired or already used")
    # 到这里授权码已经作废，下面任何一项不符都要重新授权
    if not _verifier_matches(verifier, granted.code_challenge):
        raise OAuthError("invalid_grant", "code_verifier does not match")
    if (form.get("resource") or granted.resource) != granted.resource:
        raise OAuthError("invalid_target", "resource differs from the authorization")
    if not settings.permits(granted.resource, granted.scope, granted.open_id):
        raise OAuthError("invalid_grant", "this account may no longer access the resource")
    refresh_token = store().issue_refresh_token(
        granted.family_id, settings.refresh_token_ttl, granted.scope)
    if refresh_token is None:   # 同一授权码被并发重用，整族刚被吊销
        raise OAuthError("invalid_grant", "authorization has been revoked")
    return _token_response(settings, client, granted.open_id, granted.resource,
                           granted.scope, refresh_token)


def _refresh_grant(settings: OAuthSettings, client: OAuthClient, form: dict[str, str]) -> dict:
    token, resource = form.get("refresh_token", ""), form.get("resource") or None
    scope = " ".join(form.get("scope", "").split()) or None
    if not token:
        raise OAuthError("invalid_request", "refresh_token is required")
    rotated = store().rotate_refresh_token(
        token, client.client_id, settings.refresh_token_ttl, scope, resource)
    if rotated is None:
        raise _refresh_refusal(client, token, scope, resource)
    if not settings.permits(rotated.resource, rotated.scope, rotated.open_id):
        store().revoke_family(rotated.family_id)
        raise OAuthError("invalid_grant", "this account may no longer access the resource")
    return _token_response(settings, client, rotated.open_id, rotated.resource,
                           rotated.scope, rotated.refresh_token)


def _refresh_refusal(client: OAuthClient, token: str, scope: str | None,
                     resource: str | None) -> OAuthError:
    """轮换被拒的原因。先轮换后查原因：已用过的令牌再次出现时，族必须先被吊销。"""
    grant = store().find_refresh_grant(token)
    if grant is not None and grant.client_id == client.client_id:
        if resource is not None and resource != grant.resource:
            return OAuthError("invalid_target", "resource differs from the authorization")
        if scope is not None and not set(scope.split()) <= set(grant.scope.split()):
            return OAuthError("invalid_scope", "scope exceeds the original grant")
    return OAuthError("invalid_grant", "refresh token is invalid, expired or revoked")


_GRANTS: dict[str, Callable[[OAuthSettings, OAuthClient, dict[str, str]], dict]] = {
    "authorization_code": _code_grant,
    "refresh_token": _refresh_grant,
}


@router.post("/token")
def token(settings: Settings, client: AuthenticatedClient, form: Form):
    grant = _GRANTS.get(form.get("grant_type", ""))
    if grant is None:
        raise OAuthError("unsupported_grant_type", "grant_type must be one of " + ", ".join(_GRANTS))
    return JSONResponse(grant(settings, client, form), headers=_NO_STORE)


def _verifier_matches(verifier: str, challenge: str) -> bool:
    if not _CODE_VERIFIER.fullmatch(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return hmac.compare_digest(digest, challenge.encode())


def _token_response(settings: OAuthSettings, client: OAuthClient, open_id: str,
                    resource: str, scope: str, refresh_token: str) -> dict:
    now = int(time.time())
    access_token = hub_oauth_keys.sign_access_token({
        "iss": settings.issuer, "sub": open_id, "aud": resource, "scope": scope,
        "client_id": client.client_id, "iat": now, "exp": now + settings.access_token_ttl,
        "jti": secrets.token_urlsafe(16),
    })
    log.info("token issued client=%s open_id=%s resource=%s scope=%s",
             client.client_id, open_id, resource, scope)
    return {"access_token": access_token, "token_type": "Bearer",
            "expires_in": settings.access_token_ttl,
            "refresh_token": refresh_token, "scope": scope}


@router.post("/revoke")
def revoke(settings: Settings, client: AuthenticatedClient, form: Form):
    """RFC 7009：吊销刷新令牌所在的整族。不认识的、别的客户端的令牌也返回 200。"""
    value = form.get("token", "")
    grant = store().find_refresh_grant(value) if value else None
    if grant is not None and grant.client_id == client.client_id:
        store().revoke_family(grant.family_id)
        log.info("grant revoked client=%s open_id=%s", client.client_id, grant.open_id)
    return Response(headers=_NO_STORE)


# ── 动态注册、公钥、元数据 ────────────────────────────────────

@router.post("/register")
def register(request: Request, settings: Settings,
             metadata: Annotated[dict, Depends(client_metadata)]):
    if not settings.dcr:
        raise HTTPException(status_code=404)
    source = request.client.host if request.client else ""
    if not _dcr_per_ip.allow(source) or not _dcr_total.allow(""):
        raise OAuthError("temporarily_unavailable", "too many registrations, try again later", 429)
    result = register_client(store(), metadata)
    log.info("client registered client=%s", result["client_id"])
    return JSONResponse(result, status_code=201, headers=_NO_STORE)


@router.get("/jwks")
def jwks(settings: Settings):
    return JSONResponse(hub_oauth_keys.jwks())


@metadata_router.get(f"/.well-known/oauth-authorization-server{hub_oauth_settings.ISSUER_PATH}")
@metadata_router.get(f"{hub_oauth_settings.ISSUER_PATH}/.well-known/oauth-authorization-server")
def server_metadata(settings: Settings):
    """RFC 8414 元数据。标准地址是前一个；后一个给直接在 issuer 后面拼接的客户端。"""
    base = f"{settings.issuer}/oauth"
    document = {
        "issuer": settings.issuer,
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        "revocation_endpoint": f"{base}/revoke",
        "jwks_uri": f"{base}/jwks",
        "response_types_supported": ["code"],
        "grant_types_supported": list(_GRANTS),
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "scopes_supported": list(dict.fromkeys(s for r in settings.resources for s in r.scopes)),
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }
    if settings.dcr:
        document["registration_endpoint"] = f"{base}/register"
    return document


# ── 页面 ─────────────────────────────────────────────────────

_PAGE_HEADERS = {
    **_NO_STORE,
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # 不写 form-action：浏览器会连表单提交后的跳转一起拦，回不到客户端
    "Content-Security-Policy":
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
}
_STYLE = """
body{font:16px/1.6 system-ui,sans-serif;max-width:30rem;margin:3rem auto;padding:0 1.25rem;color:#1f2329}
h1{font-size:1.3rem}.host{color:#c02a1e;font-weight:600;font-size:1.15rem;word-break:break-all}
.note{color:#646a73;font-size:.9rem;word-break:break-all}.client{font-size:1.25rem;font-weight:600;margin-bottom:0}
.warn{background:#fff4e5;border:1px solid #ffb35c;border-radius:6px;padding:.5rem .75rem}
button{font:inherit;padding:.5rem 1.75rem;margin-right:.75rem;border-radius:6px;border:1px solid #c9cdd4;background:#fff}
button[value=approve]{background:#3370ff;border-color:#3370ff;color:#fff}
"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """body 里的外部文字由调用方转义。"""
    return HTMLResponse(
        f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title><style>{_STYLE}</style></head>"
        f"<body><h1>{title}</h1>{body}</body></html>",
        status_code=status, headers=_PAGE_HEADERS)


def _error_page(title: str, message: str, status: int = 400) -> HTMLResponse:
    return _page(title, f"<p>{html.escape(message)}</p>"
                        '<p class="note">请关闭本页，回到客户端重新发起。</p>', status)


def _expired_page() -> HTMLResponse:
    return _error_page("授权已失效", "这次授权已过期、已处理，或不是在这个浏览器里发起的。")


_CLIENT_PROBLEMS = {
    "invalid_client": "Hub 不认识这个客户端。",
    "invalid_redirect_uri": "回调地址与客户端登记的不一致。",
    "temporarily_unavailable": "暂时取不到这个客户端的登记信息，请稍后再试。",
}


def _client_error_page(error: OAuthError) -> HTMLResponse:
    log.warning("authorization refused error=%s reason=%s", error.code, error.description)
    return _error_page("无法授权", f"{_CLIENT_PROBLEMS[error.code]}（{error.description}）",
                       503 if error.status == 503 else 400)


def _client_origin(client: OAuthClient) -> str:
    """同意页上「这个客户端从哪来」：预先登记的可信；另外两种的名称都由对方自己填写。"""
    if client.origin == REGISTERED:
        return "自己注册的客户端（名称由它自己填写，不能作为依据）"
    if client.origin == DOCUMENTED:
        return f"由 {html.escape(urlsplit(client.client_id).hostname or '')} 发布描述的客户端"
    return "Hub 预先登记的客户端"


def _consent_page(client: OAuthClient, resource: OAuthResource, pending: PendingRequest,
                  csrf: str) -> HTMLResponse:
    host = html.escape(urlsplit(pending.redirect_uri).hostname or "")
    if is_loopback(pending.redirect_uri):
        host = f"本机程序（{host}）"
    scopes = "".join(f"<li>{html.escape(resource.scopes[scope])}</li>"
                     for scope in pending.scope.split())
    caution = "" if client.origin == CONFIGURED else (
        '<p class="warn">这个客户端不是 Hub 预先登记的。只有你刚才自己在某个应用里点了「连接」，'
        "并且上面的发送地址就是那个应用的网站（或你电脑上的程序），才点「同意」。</p>")
    return _page("授权确认", f"""
<p class="client">{html.escape(client.client_name)}</p>
<p class="note">{_client_origin(client)}</p>
<p>请求访问 <b>{html.escape(resource.name)}</b>：</p>
<ul>{scopes}</ul>
<p>授权结果将发送到：<span class="host">{host}</span></p>
<p class="note">完整地址：{html.escape(pending.redirect_uri)}</p>
<p>当前登录：<b>{html.escape(pending.name or pending.open_id or "")}</b></p>
{caution}
<p class="note">名称由客户端自己填写，请以上面的发送地址为准。不是你本人发起的，请点「拒绝」。</p>
<form method="post" action="{router.prefix}/consent">
<input type="hidden" name="request_id" value="{html.escape(pending.request_id)}">
<input type="hidden" name="csrf" value="{html.escape(csrf)}">
<button name="action" value="approve">同意</button><button name="action" value="deny">拒绝</button>
</form>""")
