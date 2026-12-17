"""成员网页端（/app）：不依赖飞书的入口。

登录和会话在 web_auth.py；这里只放页面和 JSON 接口，业务一律经 ops.call(via="web")。
"""
from __future__ import annotations

import html

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

import accounts
import web_auth

router = APIRouter()


@router.get("/app/", include_in_schema=False)
def home(request: Request):
    user = web_auth.current_user(request)
    if not user:
        return RedirectResponse("/app/login", status_code=302)
    key = user["open_id"]
    bound = accounts.feishu_id(key)
    login = accounts.logins(key)["login"]
    feishu_line = ("<p>飞书：已绑定</p>" if bound else
                   "<p>飞书：未绑定。<a href='/app/bind-feishu'>绑定飞书</a>后，飞书里的消息也会认出是你。</p>")
    login_line = f"<p>登录名：{html.escape(login)}</p>" if login else ""
    return web_auth._page(f"你好，{user.get('name', '')}",
                          f"{login_line}{feishu_line}<a class='btn' href='/app/logout'>退出登录</a>")


@router.get("/app/api/me")
def me(user: dict = Depends(web_auth.require_user)):
    key = user["open_id"]
    return {"name": user.get("name", ""), "role": user.get("role", ""),
            "feishu_bound": bool(accounts.feishu_id(key)), **accounts.logins(key)}
