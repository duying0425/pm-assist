"""给别的服务核对个人密钥（docs/架构/个人密钥.md）。

- chatlog-mcp 这类旁路服务自己不发、不存密钥：用户在网页上生成 ``pk_`` 密钥、勾「聊天记录只读」，
  填进客户端；服务收到后 POST 到 ``/api/keys/check``，由这里核对并回答这个人是谁。
- 核对一律走 ``user_keys.authenticate``（记使用时间、次数和来源），本模块不另写比对。
- 服务自己用 ``KEY_CHECK_CLIENTS``（服务名:服务密钥）里的密钥认领请求，常量时间比较；哪个服务能核对
  哪些用途见 ``SERVICES``，以后接新服务加一行，不在接口里写死。
- ``chatlog.read`` 的 ``allow``：账号启用、绑定了飞书（返回的 open_id 才有得填），并且至少有一个服务
  被允许核对这个用途；不满足时网页上不出现这个用途（user_keys.scopes_for 按 allow 过滤）。
"""
from __future__ import annotations

import functools
import hmac
import logging

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import access
import accounts
import config
import user_keys

log = logging.getLogger(__name__)

# 哪个服务能核对哪些用途；接新服务在这里加一行
SERVICES: dict[str, tuple[str, ...]] = {"chatlog-mcp": ("chatlog.read",)}


def _any_service_allows(scope_name: str) -> bool:
    return any(scope_name in SERVICES.get(entry["service"], ()) for entry in config.KEY_CHECK_CLIENTS)


def _checkable(scope_name: str):
    """给别的服务核对的用途共用的 allow：账号启用、绑定了飞书（返回的 open_id 才有得填），
    并且线上至少登记了一个能核对它的服务。"""
    def allow(user: dict) -> bool:
        return (access.is_active_user(user)
                and accounts.feishu_id(user["open_id"]) is not None
                and _any_service_allows(scope_name))
    return allow


_howto = ("客户端里填 chatlog 的 MCP 地址" + (f"（{config.CHATLOG_MCP_URL}）" if config.CHATLOG_MCP_URL else "")
          + "，请求头 Authorization: Bearer <密钥>。")
CHATLOG_READ = user_keys.scope(
    "chatlog.read", label="聊天记录只读", allow=_checkable("chatlog.read"),
    deny_message="没有绑定飞书，或服务端未配置密钥核对",
    description="给 Codex、Claude Code 等能填请求头的客户端用：查你在 chatlogger 里能看、且已对 AI 开放的"
                "群聊记录，只读。" + _howto)

router = APIRouter()


def _service_of(header: str) -> str | None:
    """请求头里的服务密钥是哪个服务；认不出返回 None。"""
    token = header[7:].strip() if header.startswith("Bearer ") else ""
    for entry in config.KEY_CHECK_CLIENTS:
        if token and hmac.compare_digest(entry["secret"].encode(), token.encode()):
            return entry["service"]
    return None


@router.post("/api/keys/check")
async def check(request: Request):
    service = _service_of(request.headers.get("authorization", ""))
    if service is None:
        return JSONResponse(status_code=401, content={"detail": "服务密钥无效"})
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "请求体必须是 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"detail": "请求体必须是 JSON 对象"})
    scope = str(body.get("scope") or "").strip()
    if scope not in SERVICES.get(service, ()):
        return JSONResponse(status_code=403, content={"detail": f"服务 {service} 不能核对用途 {scope}"})
    key = str(body.get("key") or "").strip()
    source = str(body.get("source") or "").strip()
    try:
        found = await anyio.to_thread.run_sync(
            functools.partial(user_keys.authenticate, key, scope, source=source))
    except user_keys.KeyRefused as exc:
        return {"ok": False, "reason": str(exc)}
    except Exception:
        log.exception("key check failed service=%s scope=%s", service, scope)
        return JSONResponse(status_code=500, content={"detail": "核对失败，请联系管理员查看服务日志"})
    open_id = accounts.feishu_id(found.user["open_id"])
    if not open_id:
        log.info("key check refused: account without feishu identity service=%s scope=%s", service, scope)
        return {"ok": False, "reason": "密钥登记的账号没有绑定飞书"}
    return {"ok": True, "open_id": open_id, "account": found.user["open_id"],
            "name": found.user.get("name", ""), "key": user_keys.mask(key),
            "scopes": list(found.granted)}
