"""个人记忆和「我的档案」：关于用户本人的、跨会话保留的东西。

三层记忆各管各的（docs/项目自动化/记忆与会话存档.md 第 4 节）：
- 组织：组织结构和人员（people.py）、部门预设。
- 项目：台账、项目档案（project_profile.py）、会议和资料。只在该项目的上下文里出现。
- 个人：本表 memories（偏好、纠正、背景）和「我的档案」。跟着人走；带项目的记忆只在那个项目里注入。

写入只有本人：对话里本人明说「记住……」「以后……」「忘掉……」时模型调 remember / forget（只在本人这一轮的主对话里
提供，定时任务、后台任务、续跑都没有），或 /memory、Web 后台。个人记忆只影响本人，所以即时写入、不走确认卡，
答复末尾由服务端写明记了什么（agent.Reply.memory_notes）。

注入：跨项目的和当前项目的在用记忆，按类型分组，最多 20 条、2,000 字；群聊只注入偏好和纠正（背景不带进群）。
「我的档案」：姓名、别名、职务、部门、上级、各项目里的角色和偏好；群聊只说姓名和本群项目里的角色。
"""
from __future__ import annotations

import access
import db
import ops

TYPES = {"preference": "偏好", "correction": "纠正", "context": "背景"}
GROUP_TYPES = ("preference", "correction")
CONTENT_LIMIT = 200
ACTIVE_LIMIT = 100           # 每人在用的记忆上限；超出时请本人整理
INJECT_ITEMS, INJECT_CHARS = 20, 2000
_ROLE = {"super_admin": "系统管理员", "pm": "项目经理PM", "member": "项目成员"}


def _person(principal: ops.Principal) -> str:
    if not principal.open_id or not access.is_active_user(principal.user):
        raise ops.OpError("no_permission", "只有已启用的账号有个人记忆。")
    return principal.open_id


def _brief(row: dict) -> dict:
    out = {"ref": f"R{row['id']}", "id": row["id"], "type": TYPES.get(row["type"], row["type"]),
           "content": row["content"], "project": row["project"] or "全部项目", "since": row["created_at"][:10]}
    if row["reason"]:
        out["reason"] = row["reason"]
    if row["source"]:
        out["source"] = row["source"]
    return out


def _memory_id(value) -> int:
    text = str(value).strip().lstrip("#").lstrip("Rr")
    if not text.isdigit():
        raise ops.OpError("invalid_argument", "记忆编号写成 R3 或 3。")
    return int(text)


@ops.op("memory.list", "本人的个人记忆（偏好、纠正、背景）。", {
    "project": {"type": "string", "description": "只看这个项目的和跨项目的；留空看全部"}})
def list_memories(args, principal):
    rows = db.list_memories(_person(principal), projects=[args["project"]] if args.get("project") else None)
    return {"items": [_brief(r) for r in rows], "total": len(rows)}


@ops.op("memory.remember", "记住一条关于本人的偏好、纠正或背景（只影响本人）。", {
    "content": {"type": "string", "description": f"要记住的内容，一句话，不超过 {CONTENT_LIMIT} 字"},
    "type": {"type": "string", "enum": list(TYPES), "description": "preference=做法偏好，correction=纠正过的错误，"
             "context=本人背景"},
    "reason": {"type": "string", "description": "为什么、以后怎么用（可选）"},
    "project": {"type": "string", "description": "只在这个项目里用时写项目名；留空表示所有项目"},
    "replaces": {"type": "integer", "description": "替代的旧记忆编号（R3 写 3），旧的标为已替代"},
    "source": {"type": "string", "description": "来源（服务端填写）"}},
    required=("content", "type"), mode="write")
def remember(args, principal, conn):
    open_id = _person(principal)
    content = " ".join(args["content"].split())
    if not content:
        raise ops.OpError("invalid_argument", "要记住的内容不能为空。")
    if len(content) > CONTENT_LIMIT:
        raise ops.OpError("invalid_argument", f"内容超过 {CONTENT_LIMIT} 字，请缩成一句话。")
    if args["type"] not in TYPES:
        raise ops.OpError("invalid_argument", f"type 只能是 {'、'.join(TYPES)}。")
    project = (args.get("project") or "").strip()
    if project and project not in access.projects_of(principal.user):
        raise ops.OpError("no_permission", f"「{project}」不是你的项目，不能记成这个项目的记忆。")
    replaces = args.get("replaces")
    if replaces is not None:
        old = db.get_memory(replaces, open_id, conn=conn)
        if not old or old["status"] != "active":
            raise ops.OpError("not_found", f"你没有在用的记忆 R{replaces}。")
    elif conn.execute("SELECT COUNT(*) FROM memories WHERE open_id=? AND status='active'",
                                         (open_id,)).fetchone()[0] >= ACTIVE_LIMIT:
        raise ops.OpError("conflict", f"在用的个人记忆已有 {ACTIVE_LIMIT} 条，请先用 /memory 删掉不需要的。")
    new_id = db.add_memory(open_id, project=project, type_=args["type"], content=content,
                           reason=(args.get("reason") or "").strip()[:CONTENT_LIMIT],
                           source=args.get("source", "")[:60], conn=conn)
    if replaces is not None:
        db.retire_memories(open_id, [replaces], "superseded", superseded_by=new_id, conn=conn)
    return {"id": new_id, "ref": f"R{new_id}", "content": content, "project": project,
            **({"replaced": f"R{replaces}"} if replaces is not None else {})}


@ops.op("memory.forget", "删除本人的一条个人记忆，或全部（all）。", {
    "id": {"type": "string", "description": "记忆编号（R3 或 3），或 all"}}, required=("id",), mode="write",
         destructive=True)
def forget(args, principal, conn):
    open_id = _person(principal)
    target = str(args["id"]).strip().lower()
    if target == "all":
        return {"deleted": db.retire_memories(open_id, None, "deleted", conn=conn), "ref": "all"}
    memory_id = _memory_id(target)
    old = db.get_memory(memory_id, open_id, conn=conn)
    if not old or old["status"] != "active":
        raise ops.OpError("not_found", f"你没有在用的记忆 R{memory_id}。")
    db.retire_memories(open_id, [memory_id], "deleted", conn=conn)
    return {"deleted": 1, "ref": f"R{memory_id}", "content": old["content"]}


# ── 「我的档案」 ─────────────────────────────────────────────────────

def _directory_entry(user: dict) -> dict:
    """组织结构里的本人（姓名、别名、部门、职务、上级、项目角色）；查不到时为空。"""
    import people
    name = user.get("name") or ""
    if not name or not access.is_active_user(user):
        return {}
    try:
        found = people.lookup(user, name=name, limit=10)
    except Exception:   # the directory is optional context, never a reason to fail a turn
        return {}
    for entry in found["people"]:
        if entry["name"] == name and "users" in entry.get("source", []):
            return entry
    return next((e for e in found["people"] if e["name"] == name), {})


def profile(user: dict, project: str | None = None, chat_type: str = "p2p") -> dict:
    """「我的档案」：群聊里只有姓名和本群项目里的角色。"""
    role = user.get("role", "")
    if chat_type == "group":
        return {"name": user.get("name", ""), "role": _ROLE.get(role, "未注册用户"),
                "projects": [{"name": project, "current": True}] if project and not access.is_unbound(project) else []}
    entry = _directory_entry(user)
    roles = {}
    for item in entry.get("project_roles") or []:
        if isinstance(item, dict):
            roles.setdefault(item.get("project", ""), []).append(item.get("role", ""))
    current = user.get("project") or ""
    out = {"name": user.get("name", ""), "role": _ROLE.get(role, "未注册用户"),
           "projects": [{"name": p, "current": p == current, **({"roles": [r for r in roles[p] if r]} if roles.get(p) else {})}
                        for p in access.projects_of(user)]}
    for key, label in (("aliases", "aliases"), ("depts", "depts"), ("org_roles", "titles"), ("manager", "manager"),
                       ("unit", "unit")):
        if entry.get(key):
            out[label] = entry[key]
    preferences = db.list_memories(user.get("open_id", ""), types=("preference",)) if user.get("open_id") else []
    if preferences:
        out["preferences"] = [p["content"] for p in preferences[:INJECT_ITEMS]]
    return out


@ops.op("me.profile", "我的档案：姓名、别名、职务、部门、上级、各项目里的角色和偏好。")
def my_profile(args, principal):
    _person(principal)
    return profile(principal.user, principal.project, principal.chat_type)


def sender_line(user: dict, project: str | None, chat_type: str) -> str:
    """注入对话的「当前对话用户」：身份一行；私聊再加档案里的别名、职务、部门和上级（几百字以内）。"""
    role = user.get("role", "unknown")
    name = user.get("name", "未知用户")
    current = user.get("project", "")
    joined = access.projects_of(user)
    if chat_type == "group":
        tag = f"（{project}项目）" if project and not access.is_unbound(project) else ""
        joined = []
    elif len(joined) > 1:
        tag = f"（{'、'.join(joined)}项目，默认 {current}）"
    else:
        tag = f"（{current}项目）" if current else ""
    if role == "super_admin":
        label = f"{current}项目" if current else "未绑定项目"
        line = f"项目经理PM-{name}（{label}，也是系统管理员，管理操作用 /admin 命令或 Web 后台）"
    elif role == "pm":
        line = f"项目经理PM-{name}{tag}"
    elif role == "member":
        line = f"项目成员-{name}{tag}"
    else:
        return f"{name}（未注册用户）"
    if chat_type == "group":
        return line
    entry = _directory_entry(user)
    details = []
    if entry.get("aliases"):
        details.append("别名：" + "、".join(entry["aliases"]))
    if entry.get("org_roles"):
        details.append("职务：" + "、".join(entry["org_roles"]))
    if entry.get("depts") or entry.get("unit"):
        details.append("部门：" + " / ".join(filter(None, [entry.get("unit"), *(entry.get("depts") or [])])))
    if entry.get("manager"):
        details.append(f"上级：{entry['manager']}")
    roles = [f"{r.get('project')}：{r.get('role')}" for r in entry.get("project_roles") or []
             if isinstance(r, dict) and r.get("role")]
    if roles:
        details.append("项目角色：" + "；".join(roles))
    return line + ("\n" + "；".join(details) if details else "")[:400]


# ── 注入 ─────────────────────────────────────────────────────────

def prompt_section(user: dict, project: str | None, chat_type: str) -> str:
    """系统提示里的个人记忆：跨项目的和当前项目的在用记忆；群聊只带偏好和纠正。"""
    open_id = user.get("open_id", "")
    if not open_id or not access.is_active_user(user):
        return ""
    projects = [project] if project and not access.is_unbound(project) else []
    rows = db.list_memories(open_id, projects=projects, types=GROUP_TYPES if chat_type == "group" else None)
    picked, used, size = {}, [], 0
    for row in rows:
        line = f"- R{row['id']} {row['content']}" + (f"（{row['reason']}）" if row["reason"] else "")
        if len(used) >= INJECT_ITEMS or size + len(line) > INJECT_CHARS:
            break
        picked.setdefault(row["type"], []).append(line)
        used.append(row["id"])
        size += len(line)
    if not used:
        return ""
    db.touch_memories(used)
    blocks = [f"### {TYPES[kind]}\n" + "\n".join(picked[kind]) for kind in TYPES if kind in picked]
    more = f"\n（另有 {len(rows) - len(used)} 条未带入；条目较多，可提醒用户用 /memory 整理。）" if len(rows) > len(used) else ""
    return ("## 用户本人的记忆（本人要求记住的；与台账或资料冲突时以台账和资料为准，并提醒用户）\n"
            + "\n".join(blocks) + more)


# ── 命令 ─────────────────────────────────────────────────────────

MEMORY_HELP = ("**个人记忆**\n\n"
               "对话里说「记住……」「以后……」「忘掉……」，AI 会记下或删掉，只影响你自己。\n\n"
               "- `/memory` 查看你的个人记忆\n"
               "- `/memory delete R3` 删除一条；`/memory delete all 确认` 全部删除\n"
               "- `/me` 查看「我的档案」：姓名、别名、职务、部门、上级、项目角色和偏好")


def command(args: list[str], principal: ops.Principal) -> str:
    sub = args[0].lower() if args else ""
    try:
        if sub == "delete":
            if len(args) < 2:
                return "用法：/memory delete R3，或 /memory delete all 确认"
            if args[1].lower() == "all" and (len(args) < 3 or args[2] != "确认"):
                return "这会删除你的全部个人记忆。确定的话发：/memory delete all 确认"
            result = ops.call("memory.forget", {"id": args[1]}, principal)
            if result["ref"] == "all":
                return f"已删除 {result['deleted']} 条个人记忆。"
            return f"已删除 {result['ref']}：{result['content']}"
        if args:
            return MEMORY_HELP
        result = ops.call("memory.list", {}, principal)
    except ops.OpError as exc:
        return exc.message
    if not result["items"]:
        return "你还没有个人记忆。对话里说「记住……」即可。\n\n" + MEMORY_HELP
    lines = [f"**你的个人记忆**（{result['total']} 条）"]
    for item in result["items"]:
        scope = "" if item["project"] == "全部项目" else f"［{item['project']}］"
        lines.append(f"- {item['ref']}｜{item['type']}{scope}｜{item['content']}")
    lines.append("删除：/memory delete R编号")
    return "\n".join(lines)


def me_command(principal: ops.Principal) -> str:
    try:
        data = ops.call("me.profile", {}, principal)
    except ops.OpError as exc:
        return exc.message
    lines = [f"**我的档案**：{data['name']}（{data['role']}）"]
    for key, label in (("aliases", "别名"), ("titles", "职务"), ("depts", "部门")):
        if data.get(key):
            lines.append(f"- {label}：{'、'.join(data[key])}")
    if data.get("manager"):
        lines.append(f"- 上级：{data['manager']}")
    for item in data["projects"]:
        roles = f"，{'、'.join(item['roles'])}" if item.get("roles") else ""
        lines.append(f"- 项目：{item['name']}{'（当前）' if item.get('current') else ''}{roles}")
    if data.get("preferences"):
        lines.append("- 偏好：" + "；".join(data["preferences"]))
    lines.append("\n别名、职务和上级由管理员在组织结构里维护；偏好在对话里说「记住……」，/memory 查看和删除。")
    return "\n".join(lines)
