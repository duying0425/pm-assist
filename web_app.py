"""成员网页端（/app）：不依赖飞书的入口。

登录和会话在 web_auth.py；对话走 chat.py（和飞书同一套），按钮走 actions.py，其余业务一律
ops.call(via="web")。网页端的聊天和本人的飞书私聊是同一个会话（chat.web_chat）。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

import accounts
import actions
import agent
import chat
import commands
import feishu
import ops
import views
import web_auth

router = APIRouter()

_HTML = Path(__file__).parent / "static" / "app.html"
MAX_TEXT = 4000


@router.get("/app/", include_in_schema=False)
def home(request: Request):
    if not web_auth.current_user(request):
        return RedirectResponse("/app/login", status_code=302)
    return HTMLResponse(_HTML.read_text(encoding="utf-8"))


@router.get("/app/api/me")
def me(user: dict = Depends(web_auth.require_user)):
    key = user["open_id"]
    return {"name": user.get("name", ""), "role": user.get("role", ""), "project": user.get("project") or "",
            "feishu_bound": bool(accounts.feishu_id(key)), **accounts.logins(key)}


# ── 对话 ──

def _principal(user: dict) -> ops.Principal:
    return ops.Principal(user, "web", "p2p", user.get("project") or None, chat.web_chat(user))


def _op(name: str, args: dict, user: dict) -> dict:
    try:
        return ops.call(name, args, _principal(user))
    except ops.OpError as exc:
        raise HTTPException(status_code=ops.HTTP_STATUS.get(exc.code, 400), detail=exc.message) from exc


def _shown(content) -> dict:
    """要给网页看的一张卡：视图原样给；还没改成视图的飞书卡片退回文字。"""
    return content if views.is_view(content) else {"text": feishu.card_text(content, 2000)}


def _turn(turn: chat.Turn) -> dict:
    return {"reply": turn.reply, "private": turn.private, "followups": [_shown(c) for c in turn.followups]}


@router.post("/app/api/chat")
async def send(text: str = Body(..., embed=True), user: dict = Depends(web_auth.require_user)):
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="消息是空的")
    if len(text) > MAX_TEXT:
        raise HTTPException(status_code=400, detail=f"消息太长（最多 {MAX_TEXT} 字）")
    if commands.parse(text):
        raise HTTPException(status_code=400, detail="网页端不收命令，直接说想做什么就行；命令请在飞书里发。")
    return _turn(await chat.ask(chat.web_chat(user), user, text))


@router.post("/app/api/new")
def new_conversation(user: dict = Depends(web_auth.require_user)):
    return _op("conversation.end", {}, user)


@router.post("/app/api/action")
async def press(value: dict = Body(..., embed=True), user: dict = Depends(web_auth.require_user)):
    """点了网页上视图里的按钮。value 就是按钮上带的参数，和飞书卡片回调同一套处理。"""
    action, key, chat_id = str(value.get("action", "")), user["open_id"], chat.web_chat(user)
    if action in chat.CONTINUATION_ACTIONS:
        status, saved = await asyncio.to_thread(agent.decide_continuation, str(value.get("continuation_id", "")),
                                                key, chat_id, resume=action == "agent_continue")
        out = {"toast": chat.CONTINUATION_STATUS[status]}
        if saved:
            out["turn"] = _turn(await chat.resume(saved))
        return out
    if action == chat.CLARIFY_ACTION:
        if value.get("chat_id") != chat_id or value.get("sender_open_id") != key or not value.get("text"):
            raise HTTPException(status_code=400, detail="这个选项已失效，请直接回复文字。")
        return {"toast": f"已选择：{str(value['text'])[:20]}",
                "turn": _turn(await chat.ask(chat_id, user, str(value["text"])[:MAX_TEXT]))}
    if not actions.on_web(action):
        raise HTTPException(status_code=400, detail="这个按钮只能在飞书里点。")
    result = await actions.respond(actions.Click(value=value, actor=key, channel="web"), deadline=0) or {}
    out = {"toast": (result.get("toast") or {}).get("content", "")}
    card = (result.get("card") or {}).get("data")
    if card:
        out["card"] = _shown(card)
    return out


# ── 通知 ──

@router.get("/app/api/notices")
def notices(unread: bool = False, before_id: int = 0, user: dict = Depends(web_auth.require_user)):
    return _op("notice.list", {"unread": unread, **({"before_id": before_id} if before_id else {})}, user)


@router.post("/app/api/notices/read")
def read_notices(ids: list[int] | None = Body(None, embed=True), user: dict = Depends(web_auth.require_user)):
    return _op("notice.read", {"ids": ids} if ids else {}, user)


# ── 个人密钥（user_keys.py）：生成和重新生成只在这里和后台做，明文只在这次响应里出现 ──

@router.get("/app/api/keys")
def list_keys(include_revoked: bool = False, user: dict = Depends(web_auth.require_user)):
    return _op("key.list", {"include_revoked": include_revoked}, user)


@router.post("/app/api/keys")
def create_key(response: Response, data: dict = Body(...), user: dict = Depends(web_auth.require_user)):
    response.headers["Cache-Control"] = "no-store"
    return _op("key.create", {k: data.get(k) for k in ("scopes", "label", "channel")}, user)


@router.post("/app/api/keys/{key_id}/rotate")
def rotate_key(key_id: str, response: Response, user: dict = Depends(web_auth.require_user)):
    response.headers["Cache-Control"] = "no-store"
    return _op("key.rotate", {"id": key_id}, user)


@router.post("/app/api/keys/{key_id}/revoke")
def revoke_key(key_id: str, reason: str = Body("", embed=True), user: dict = Depends(web_auth.require_user)):
    return _op("key.revoke", {"id": key_id, "reason": reason}, user)
