"""飞书群归入项目（迁移 chatlog_links）：登记一处，chatlog-mcp 每分钟来同步一次。

* chatlogger 用每个人的飞书授权归档飞书群聊天；chatlog-mcp 把归档开放给 Claude、Codex 等 AI 客户端
  只读查询。群属于哪个项目只在 PM 助理里登记（chatlog_links 表），chatlog-mcp 每次同步拿到
  「登记到启用项目的群 → 项目清单 → 是否随项目开放」；一个人能读的群（对 AI 开放 ∩ 他本人在
  chatlogger 里配置过）由 chatlog-mcp 自己判断，PM 助理不管，只缩小范围、不放宽权限。
* 「随项目开放」= 群登记在至少一个**启用的**项目下、该项目的「对 AI 开放聊天记录」是开、且这个群没被
  单独关闭。本地开关（服务器上 expose on/off）由 chatlog-mcp 叠加：本地关永远优先、本地开永远开；
  PM 助理只显示它（``local`` 列），不参与计算 ``open``。规则只写 ``open_by_project`` 一处，同步应答、
  后台展示都经过它。
* 登记、移除、单独关闭/恢复：本项目的 PM 和管理员（access.can_manage_project）；只能登记自己在
  chatlogger 里有的群（上报的 owners 含本人飞书 open_id，accounts.feishu_id），启用的管理员可以登记
  任何群。这些操作 ``model=False``：不给模型用，MCP 不列出、不能调（绑定、解绑、开放范围这类）。
* 同步接口 ``POST /api/chatlog/sync`` 只认 ``KEY_CHECK_CLIENTS`` 里的 chatlog-mcp 服务密钥
  （key_check.require_service，服务认证只写那一处）。写库是同步阻塞调用，用 anyio.to_thread 放进线程。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import access
import accounts
import db
import key_check
import ops
from ops import OpError, Principal, op
import settings

_SHANGHAI = timezone(timedelta(hours=8))
FEISHU = "feishu"
STATUSES = ("normal", "dissolved", "exited")
LOCAL_STATES = ("on", "off", "")
SYNC_TTL = 600          # 秒。chatlog-mcp 超过这个时间没同步成功，就把随项目开放的群全部关掉
MAX_THREADS = 5000      # 单次上报的群数上限

AI_OPEN = settings.define("chatlog_ai_open", group="聊天记录", label="对 AI 开放聊天记录", kind="bool",
                          default=False, per_project=True,
                          description="打开后，登记在本项目下的飞书群（chatlogger 归档）对 AI 客户端开放"
                                      "只读查询；单独关闭的群除外。只有在 chatlogger 里配置了这个群的人能查到。")

router = APIRouter()


# ── 规则：随项目开放、能登记哪些群（各只写这一处）──────────────────────

def _links() -> dict[tuple[str, str], list[str]]:
    """群 → 登记到的项目（全部，含停用的），一次读出。"""
    found: dict[tuple[str, str], list[str]] = {}
    for row in db.list_chatlog_links():
        found.setdefault((row["channel"], row["chat_id"]), []).append(row["project"])
    return found


def opened_projects() -> set[str]:
    """随项目开放的项目：启用、不是「默认」、「对 AI 开放聊天记录」是开。项目这一侧的判断只写这一处。"""
    return {p["name"] for p in db.list_projects()
            if not access.is_unbound(p["name"]) and AI_OPEN.get(project=p["name"])}


def open_by_project(group: dict, projects, opened: set[str] | None = None) -> bool:
    """规则：群没有被单独关闭，且登记到的项目里至少有一个随项目开放（opened_projects）。同步应答和
    后台展示共用这里；本地开关不在这里算。``opened`` 给了就不再查库（整批计算时先算一次）。"""
    if group.get("ai_off"):
        return False
    opened = opened_projects() if opened is None else opened
    return any(name in opened for name in projects)


def effective(group: dict, projects, opened: set[str] | None = None) -> tuple[bool, str]:
    """后台显示用的最终状态和原因：chatlog-mcp 服务器上的本地开关优先，其余按 open_by_project。"""
    local = group.get("local") or ""
    if local == "on":
        return True, "服务器上单独开放"
    if local == "off":
        return False, "服务器上单独关闭"
    opened = opened_projects() if opened is None else opened
    if open_by_project(group, projects, opened):
        return True, f"随项目「{next(name for name in projects if name in opened)}」开放"
    if group.get("ai_off"):
        return False, "已单独关闭"
    if not projects:
        return False, "没有归入项目"
    return False, "所在项目没有打开「对 AI 开放聊天记录」或已关闭"


def can_register(user: dict, group: dict) -> bool:
    """这个人能登记这个群吗：启用的管理员什么群都能登记；否则要在 chatlogger 里配置过这个群
    （上报的 owners 含本人飞书 open_id）。"""
    if access.is_active_admin(user):
        return True
    open_id = accounts.feishu_id(user.get("open_id", ""))
    if not open_id:
        return False
    try:
        owners = json.loads(group.get("owners") or "[]")
    except ValueError:
        return False
    return isinstance(owners, list) and open_id in owners


def _managed(principal: Principal, project: str) -> str:
    """能管这个项目才继续；项目不存在或是「默认」按 not_found。"""
    name = (project or "").strip()
    record = db.get_project_by_name(name)
    if not record or access.is_unbound(name):
        raise OpError("not_found", f"项目「{name}」不存在，不能登记群聊。")
    if not access.can_manage_project(principal.user, name):
        raise OpError("no_permission", f"只有本项目的 PM 和管理员能管理群聊，「{name}」不在其中。")
    return name


def _beijing(ts) -> str:
    """last_ts（Unix 毫秒）→ 北京时间文本；没有消息或群不在目录里为空。"""
    if not ts:
        return ""
    return datetime.fromtimestamp(ts / 1000, _SHANGHAI).strftime("%Y-%m-%d %H:%M")


def _beijing_utc(text: str) -> str:
    """库里的 UTC 时间文本（YYYY-MM-DD HH:MM:SS）→ 北京时间 YYYY-MM-DD HH:MM；空串照旧。"""
    if not text:
        return ""
    stamp = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return stamp.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")


def _shown(group: dict, projects: list[str] | None = None, opened: set[str] | None = None) -> dict:
    """后台列表的一行；给了 projects（登记到的项目）才算对 AI 的状态和原因。"""
    out = {"channel": group["channel"], "chat_id": group["chat_id"], "name": group["name"],
           "status": group["status"], "present": bool(group["present"]),
           "last_time": _beijing(group["last_ts"]), "message_count": group["message_count"],
           "local": group["local"], "ai_off": bool(group["ai_off"])}
    if projects is not None:
        out["projects"] = projects
        out["open"], out["reason"] = effective(group, projects, opened)
    return out


# ── 操作（给后台用；model=False，MCP 不列出、不能调）──────────────────────

_PROJECT_PARAM = {"type": "string", "description": "项目名"}
_CHAT_ID = {"type": "string", "maxLength": 128, "description": "飞书群编号（oc_…）"}
_CHANNEL = {"type": "string", "enum": [FEISHU], "description": "群渠道，默认 feishu"}


@op("chatlog.groups", "本项目登记的飞书群（chatlogger 归档）和可登记的候选群；对 AI 开放状态与原因。", {
        "project": _PROJECT_PARAM},
    required=("project",), allow=ops.staff, model=False)
def groups(args, principal):
    project = _managed(principal, args["project"])
    links, opened = _links(), opened_projects()
    catalog = db.list_chatlog_groups()
    rows, spare = [], []
    for group in catalog:
        projects = links.get((group["channel"], group["chat_id"]), [])
        if project in projects:
            rows.append(_shown(group, projects, opened))
        elif can_register(principal.user, group):
            spare.append(group)
    spare.sort(key=lambda g: (g["status"] != "normal", -(g["last_ts"] or 0)))   # 新的在前，已解散的排后面
    candidates = [_shown(group) for group in spare]
    synced_at = db.chatlog_reported_at()
    out = {"project": project, "open": AI_OPEN.get(project=project), "synced_at": _beijing_utc(synced_at) or None,
           "groups": rows, "candidates": candidates}
    if not synced_at:
        out["note"] = "chatlog-mcp 还没有同步过，下面的目录是空的。"
    return out


@op("chatlog.link", "把一个飞书群登记到本项目；只有本人在 chatlogger 里配置过的群能登记（管理员不限）。", {
        "project": _PROJECT_PARAM, "chat_id": _CHAT_ID, "channel": _CHANNEL},
    required=("project", "chat_id"), mode="write", allow=ops.staff, model=False)
def link(args, principal, conn):
    project = _managed(principal, args["project"])
    channel = args.get("channel") or FEISHU
    group = db.get_chatlog_group(channel, args["chat_id"], conn=conn)
    if not group:
        raise OpError("not_found", "这个群不在 chatlog-mcp 上报的目录里；先确认 chatlogger 里配置了它、"
                                   "且 chatlog-mcp 已经同步过。")
    if not can_register(principal.user, group):
        raise OpError("no_permission", "只有本人在 chatlogger 里配置过的群才能登记（启用的管理员不限）。")
    already = db.chatlog_link_exists(channel, args["chat_id"], project, conn=conn)
    if not already:
        db.add_chatlog_link(channel, args["chat_id"], project, principal.open_id, conn=conn)
    return {"project": project, "ref": f"{channel}:{args['chat_id']}", "name": group["name"],
            "already": already}


@op("chatlog.unlink", "把一个飞书群移出本项目；只影响本项目的登记，群在其他项目下的登记和归档不受影响。", {
        "project": _PROJECT_PARAM, "chat_id": _CHAT_ID, "channel": _CHANNEL},
    required=("project", "chat_id"), mode="write", allow=ops.staff, model=False)
def unlink(args, principal, conn):
    project = _managed(principal, args["project"])
    channel = args.get("channel") or FEISHU
    if not db.remove_chatlog_link(channel, args["chat_id"], project, conn=conn):
        raise OpError("not_found", "这个群没有登记在本项目下。")
    return {"project": project, "ref": f"{channel}:{args['chat_id']}"}


@op("chatlog.close", "单独关闭（或恢复）一个群对 AI 的开放，对所有项目生效；群要登记在用来判断权限的项目下。", {
        "project": _PROJECT_PARAM, "chat_id": _CHAT_ID, "channel": _CHANNEL,
        "closed": {"type": "boolean", "description": "true 单独关闭，false 恢复随项目"}},
    required=("project", "chat_id", "closed"), mode="write", allow=ops.staff, model=False)
def close(args, principal, conn):
    project = _managed(principal, args["project"])
    channel = args.get("channel") or FEISHU
    if not db.chatlog_link_exists(channel, args["chat_id"], project, conn=conn):
        raise OpError("not_found", "这个群没有登记在本项目下。")
    if not db.set_chatlog_ai_off(channel, args["chat_id"], args["closed"], principal.open_id, conn=conn):
        raise OpError("not_found", "这个群不在 chatlog-mcp 上报的目录里。")
    return {"project": project, "ref": f"{channel}:{args['chat_id']}", "closed": args["closed"]}


# ── 同步接口（给 chatlog-mcp；格式两边逐字一致，见任务说明）──────────────

def _bad(detail: str) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": detail})


def _clean_threads(threads) -> list[dict]:
    """宽进：能推断的照收（name 截断、owners 去掉非字符串项、不认识的渠道跳过）；影响数据正确性的
    拒收并写明第几条。"""
    if not isinstance(threads, list):
        raise ValueError("threads 必须是数组")
    if len(threads) > MAX_THREADS:
        raise ValueError(f"threads 一次最多 {MAX_THREADS} 条")
    cleaned = []
    for index, item in enumerate(threads):
        where = f"第 {index + 1} 条"
        if not isinstance(item, dict):
            raise ValueError(f"{where}必须是 JSON 对象")
        if item.get("channel") != FEISHU:
            continue        # 目前只登记飞书群；别的渠道（以后的微信等）先跳过，不让整批失败、群全部关掉
        chat_id = item.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id.strip() or len(chat_id) > 128:
            raise ValueError(f"{where} chat_id 须为非空字符串，最长 128 字")
        name = item.get("name")
        if name is None:
            name = ""
        if not isinstance(name, str):
            raise ValueError(f"{where} name 应为字符串")
        status = item.get("status") or "normal"
        if status not in STATUSES:
            raise ValueError(f"{where} status 只收 {'/'.join(STATUSES)}")
        owners = item.get("owners")
        if owners is None:
            owners = []
        if not isinstance(owners, list):
            raise ValueError(f"{where} owners 应为字符串数组")
        owners = [str(o) for o in owners if isinstance(o, str) and o]
        if len(owners) > 100:
            raise ValueError(f"{where} owners 最多 100 个")
        last_ts = item.get("last_ts")
        if last_ts is not None and (isinstance(last_ts, bool) or not isinstance(last_ts, int)):
            raise ValueError(f"{where} last_ts 应为整数（Unix 毫秒）或 null")
        count = item.get("message_count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"{where} message_count 应为非负整数")
        local = item.get("local")
        if local is None:
            local = ""
        if local not in LOCAL_STATES:
            raise ValueError(f"{where} local 只收 on/off/空串")
        cleaned.append({"channel": FEISHU, "chat_id": chat_id.strip(), "name": name[:200], "status": status,
                        "owners": owners, "last_ts": last_ts, "message_count": count, "local": local})
    return cleaned


def _sync_answer() -> dict:
    """给 chatlog-mcp 的应答：登记到启用项目的群（含不在目录里的链接，chatlog-mcp 自己忽略）、
    全部启用项目名（区分「项目不存在」和「项目下没有群」）、同步周期。open 按规则 3，不含本地开关。"""
    active = {p["name"] for p in db.list_projects() if not access.is_unbound(p["name"])}
    opened = opened_projects()
    groups = {(g["channel"], g["chat_id"]): g for g in db.list_chatlog_groups()}
    threads = []
    for (channel, chat_id), names in _links().items():
        names = sorted(set(names) & active)
        if not names:
            continue
        group = groups.get((channel, chat_id), {"ai_off": 0})
        threads.append({"channel": channel, "chat_id": chat_id, "projects": names,
                        "open": open_by_project(group, names, opened)})
    return {"threads": threads, "projects": sorted(active), "ttl": SYNC_TTL}


def report(threads) -> dict:
    """校验 chatlog-mcp 的整批上报、写库、返回应答（第四节格式）。不合格抛 ``ValueError``（哪一项、
    第几条）。同步阻塞：async 接口经 ``anyio.to_thread`` 调它。"""
    cleaned = _clean_threads(threads)
    db.report_chatlog_groups(cleaned)
    return _sync_answer()


@router.post("/api/chatlog/sync")
async def sync(request: Request):
    try:
        key_check.require_service(request, "chatlog.sync")
    except key_check.ServiceDenied as exc:
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})
    try:
        body = await request.json()
    except ValueError:
        return _bad("请求体必须是 JSON")
    if not isinstance(body, dict):
        return _bad("请求体必须是 JSON 对象")
    try:
        answer = await anyio.to_thread.run_sync(report, body.get("threads"))
    except ValueError as exc:
        return _bad(str(exc))
    return JSONResponse(content=answer)
