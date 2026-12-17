"""Tools offered to the PM agent. Each tool is one handler registered on the harness (s02).

Handlers do business work only. Who may use a tool is decided by `offer` (role, chat type,
workspace configuration); project, path and exclusion checks happen in `resolve_project`
and the workspace layer when the call executes (s03). Results carry meaningful fields:
paths, dates, sizes, IDs, totals and hints for narrowing the query.
"""
from __future__ import annotations

import re
import time

import access
import agent
from agent import Ctx, ToolError, tool
import db
import ledger
import meetings
import onboarding
import people
import workspace

FACT_TYPES = ledger.FACT_TYPES
DIMENSIONS = ["risk", "schedule", "decision", "resource", "stakeholder", "scope"]
READ_ONLY_TOOLS = ("list_directory", "find_files", "read_document", "search_text", "query_todos",
                   "query_facts", "find_meetings", "read_meeting", "query_people", "update_plan")
_PROJECT = {"type": "string", "description": "项目名。留空表示当前会话的默认项目。"}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}


def ensure_registered():
    """Importing this module registers the tools; kept as an explicit call site."""


# ── 谁能用（offer）和项目解析 ─────────────────────────────────────

def _staff(ctx: Ctx):
    return ctx.role == "pm"


def _ledger_pm(ctx: Ctx):
    """全部台账（待办、风险、决策）只在 PM 视角下给：群聊里谁问都按成员视角（access.ledger_viewer）。"""
    return access.ledger_viewer(ctx.user, ctx.chat_type) == "pm"


def file_projects(ctx: Ctx) -> list[str]:
    """Projects whose bound directory the model may read for this user, in a private chat."""
    if "file_projects" not in ctx.cache:
        names = []
        if _staff(ctx) and ctx.chat_type == "p2p" and ctx.scope_project:
            saved = workspace.bindings()
            for name in access.projects_of(ctx.user):  # the current project first
                project = db.get_project_by_name(name)
                if project and project["active"]:
                    binding = saved.get(project["id"])
                    if binding and binding["path"] and binding["model_read"]:
                        names.append(project["name"])
        ctx.cache["file_projects"] = names
    return ctx.cache["file_projects"]


def _files(ctx: Ctx):
    return bool(file_projects(ctx))


def _main_files(ctx: Ctx):
    return ctx.depth == 0 and _files(ctx)


def _main_staff(ctx: Ctx):
    return ctx.depth == 0 and _staff(ctx)


def visible_projects(ctx: Ctx) -> list[str]:
    files = set(file_projects(ctx))
    if ctx.chat_type == "group":
        names = [ctx.project] if ctx.project else [p["name"] for p in db.list_projects()]
    else:
        names = access.projects_of(ctx.user) or [ctx.project or ""]
    return [f"{n}（{'目录可读' if n in files else '无可读项目目录'}）" for n in names if n and not access.is_unbound(n)]


def _current_user(ctx: Ctx) -> dict:
    user = db.get_user(ctx.user.get("open_id", "")) or {}
    if not access.is_active_user(user):
        raise ToolError("no_permission", "当前用户已停用或未注册，不能查询项目数据。")
    user = access.agent_identity(user, ctx.scope_project)
    if (user["role"], user.get("project") or "") != (ctx.role, ctx.scope_project):
        raise ToolError("no_permission", "当前用户的权限或项目已变更，请重新提问。")
    return user


def _meeting_offer(ctx: Ctx) -> bool:
    return access.offers_meeting_tools(ctx.user, ctx.chat_type)


def _has_open_questions(ctx: Ctx) -> bool:
    """本轮开始时本人有没有待答的启动问题（offer 每次请求模型前都会查，结果留在 ctx.cache）。"""
    if "open_questions" not in ctx.cache:
        ctx.cache["open_questions"] = bool(onboarding.open_questions(ctx.user))
    return ctx.cache["open_questions"]


def _bound_people_project(ctx: Ctx) -> str | None:
    return db.get_chat_binding(ctx.chat_id) if ctx.chat_type == "group" and ctx.chat_id else None


def _people_offer(ctx: Ctx) -> bool:
    return access.is_active_user(ctx.user) and (
        ctx.chat_type == "p2p" or bool(ctx.project and _bound_people_project(ctx) == ctx.project))


def resolve_project(ctx: Ctx, name: str | None, *, files: bool = False, user: dict | None = None) -> str | None:
    user = _current_user(ctx) if user is None else user
    name = (name or "").strip()
    if files:
        options = file_projects(ctx)
        if name:
            if name not in options:
                record = db.get_project_by_name(name)
                if not record:
                    raise ToolError("not_found", f"项目「{name}」不存在。", "可选项目：" + "、".join(options))
                # Let the workspace layer give the precise reason (permission, unbound, model access).
                workspace.scope_for(user, name, for_model=True)
            return name
        default = ctx.project if ctx.project in options else None
        if default:
            return default
        if len(options) == 1:
            return options[0]
        raise ToolError("invalid_argument", "请在 project 参数中指定项目。", "可查文件的项目：" + "、".join(options))
    own = ctx.project if ctx.chat_type == "group" else user.get("project") or ctx.project
    if not own or access.is_unbound(own):
        raise ToolError("not_bound", access.unbound_hint(ctx.chat_type) + "。不能查询项目台账、会议或提出入库建议。",
                        "照此告诉用户；公司组织结构可用 query_people（不传 project）查询。")
    if ctx.chat_type == "group":
        if name and name != own:
            raise ToolError("no_permission", f"群聊只能查询本群对应的项目「{own}」。")
        return own
    if name and name != own:
        mine = access.projects_of(user)
        if name in mine and access.can_use_project(user, name):
            return name
        raise ToolError("no_permission", f"无权访问项目「{name}」，当前用户的项目是「{'、'.join(mine) or own}」。")
    return own


def _scope(ctx: Ctx, args: dict):
    user = _current_user(ctx)
    project = resolve_project(ctx, args.get("project"), files=True, user=user)
    scope = workspace.scope_for(user, project, for_model=True)
    ctx.projects_used.add(project)
    return project, scope


def _trace(ctx: Ctx, line: str):
    if sum(len(x) for x in ctx.trace) < 1500:
        ctx.trace.append(line[:400])


def _listed(paths, limit=12):
    # Not numbered: "第二份" refers to the order shown to the user in the reply, not the tool order.
    shown = "、".join(paths[:limit])
    return shown + (f"…（共 {len(paths)} 项）" if len(paths) > limit else "")


def _day(value, field):
    found = workspace.parse_day(value, field)
    return found.isoformat() if found else ""


# ── 文件工具（私聊、模型可读的项目）───────────────────────────────

@tool("list_directory",
      "列出项目目录下的直接子目录和文件，返回项目相对路径、类型、大小、修改时间和路径中的日期（path_date）。"
      "不知道资料放在哪里时先从根目录（.）开始浏览。",
      {"path": {"type": "string", "description": "项目相对目录，根目录用 ."}, "project": _PROJECT},
      offer=_files, limit=16000)
def list_directory(args, ctx):
    project, scope = _scope(ctx, args)
    result = workspace.list_entries(scope, args.get("path") or ".")
    ctx.hits.extend((project, i["path"].rstrip("/")) for i in result["items"])
    _trace(ctx, f"list_directory({result['path']}) → {result['total']} 项：" +
           _listed([i["path"] for i in result["items"]]))
    return result


@tool("find_files",
      "在项目目录中按路径关键词、日期范围或类型查找文件和目录，返回 [{path, type, kind, size, modified, path_date, title}]、"
      "total、complete 和 hint。query 按空格分词，所有词都出现在项目相对路径（含上级目录名，如 1126）中才算命中，"
      "不要带“的材料”“文件”等虚词。date_from/date_to 同时匹配文件修改时间和路径中的日期。"
      "kind 可选 markdown、text、table、pdf、word、sheet、slides、audio、image、dir。默认按修改时间倒序。",
      {"query": {"type": "string", "description": "路径关键词，空格分隔，可留空只按日期或类型查"},
       "date_from": _DATE, "date_to": _DATE,
       "kind": {"type": "string", "enum": ["markdown", "text", "table", "pdf", "word", "sheet", "slides",
                                            "audio", "video", "image", "archive", "other", "dir"]},
       "path": {"type": "string", "description": "只在这个子目录下查找，默认整个项目"},
       "sort": {"type": "string", "enum": ["modified", "path_date", "path", "size"]},
       "limit": {"type": "integer", "description": "返回条数，默认 30，最多 100"},
       "project": _PROJECT},
      offer=_files, limit=20000)
def find_files(args, ctx):
    project, scope = _scope(ctx, args)
    result = workspace.find_entries(scope, args.get("query", ""), date_from=args.get("date_from"),
                                    date_to=args.get("date_to"), kind=args.get("kind"), path=args.get("path") or ".",
                                    sort=args.get("sort", "modified"), limit=max(1, min(100, args.get("limit", 30))))
    ctx.hits.extend((project, i["path"].rstrip("/")) for i in result["items"])
    label = " ".join(filter(None, [args.get("query", ""), args.get("date_from", ""), args.get("date_to", "")]))
    _trace(ctx, f"find_files({label}) → {result['total']} 项{'' if result['complete'] else '（扫描未完成）'}：" +
           _listed([i["path"] for i in result["items"]]))
    return result


@tool("read_document",
      "读取项目内一份文本文件（md、txt、csv 等）的正文。每次最多返回约 48,000 字；next_offset 不为空时，"
      "用同一 path 和 offset=next_offset 读后续部分。路径用 find_files 或 list_directory 返回的项目相对路径。",
      {"path": {"type": "string"}, "offset": {"type": "integer", "description": "从第几个字符开始，默认 0"},
       "project": _PROJECT},
      required=("path",), offer=_files, limit=60000)
def read_document(args, ctx):
    project, scope = _scope(ctx, args)
    path = workspace.check_relative(scope, args["path"].strip().rstrip("/"))
    page = workspace.read_text(scope, path, max(0, args.get("offset", 0)))
    seen = ctx.reads.get((project, path), {"chars": 0, "complete": False})
    whole = page.offset == 0 and page.next_offset is None
    ctx.reads[(project, path)] = {"chars": seen["chars"] + len(page.text), "identity": page.identity,
                                  "complete": whole or seen["complete"]}
    _trace(ctx, f"read_document({path}{f', offset={page.offset}' if page.offset else ''}) → "
                f"{len(page.text)}/{page.total} 字" + ("" if page.next_offset is None else f"，next_offset={page.next_offset}"))
    return {"project": project, "path": path, "offset": page.offset, "next_offset": page.next_offset,
            "total_chars": page.total, "text": page.text}


@tool("search_text",
      "在项目文本文件（md、txt、csv 等）的正文中检索关键词，返回 [{path, line, text}] 命中行。"
      "适合“谁在哪份材料里提到某事”“哪些会议提到样品延期”。逐字稿每行带时间戳，命中行可直接引用。"
      "可用 path、date_from/date_to、kind 缩小范围；regex=true 时 pattern 按正则表达式匹配。",
      {"pattern": {"type": "string", "description": "关键词或正则"},
       "path": {"type": "string"}, "date_from": _DATE, "date_to": _DATE,
       "kind": {"type": "string", "enum": ["markdown", "text", "table", "other"]},
       "regex": {"type": "boolean"}, "limit": {"type": "integer", "description": "默认 40，最多 100"},
       "project": _PROJECT},
      required=("pattern",), offer=_files, limit=20000)
def search_text(args, ctx):
    project, scope = _scope(ctx, args)
    result = workspace.grep(scope, args["pattern"], path=args.get("path") or ".", regex=args.get("regex", False),
                            date_from=args.get("date_from"), date_to=args.get("date_to"), kind=args.get("kind"),
                            limit=max(1, min(100, args.get("limit", 40))))
    paths = list(dict.fromkeys(h["path"] for h in result["hits"]))
    ctx.hits.extend((project, p) for p in paths)
    _trace(ctx, f"search_text({args['pattern']}) → {len(result['hits'])} 行，{result['files_with_hits']} 份：" +
           _listed(paths))
    return result


@tool("workspace_status",
      "查看项目目录的绑定状态、模型读取开关和敏感排除规则。只在用户询问配置、权限或挂载状态时使用；找文件请用 find_files。",
      {"project": _PROJECT}, offer=lambda ctx: _staff(ctx) and ctx.chat_type == "p2p" and ctx.depth == 0)
def workspace_status(args, ctx):
    user = _current_user(ctx)
    project = resolve_project(ctx, args.get("project"), user=user)
    record = workspace.project_for(user, project)
    binding = workspace.bindings().get(record["id"])
    if not binding:
        return {"project": project, "bound": False, "hint": "该项目没有绑定 NAS 目录，只能查询台账。"}
    try:
        workspace.scope_for(user, project)
        state = "可读"
    except workspace.WorkspaceError as exc:
        state = str(exc)
    return {"project": project, "bound": True, "state": state, "model_read": binding["model_read"],
            "excludes": [*workspace.DEFAULT_EXCLUDES, *binding["excludes"]], "updated_at": binding["updated_at"]}


@tool("preview_edit",
      "为项目文件生成修改差异（只预览，不写入）。before 必须在文件中唯一出现，after 是拟改文字。差异会附在答复末尾供用户审阅。",
      {"path": {"type": "string"}, "before": {"type": "string", "maxLength": 6000},
       "after": {"type": "string", "maxLength": 6000}, "project": _PROJECT},
      required=("path", "before", "after"), offer=_main_files, limit=14000)
def preview_edit(args, ctx):
    import agent_work
    project, scope = _scope(ctx, args)
    path = workspace.check_relative(scope, args["path"])
    page = workspace.read_text(scope, path, 0, workspace.TEXT_BYTES)
    diff = agent_work.edit_preview(path, page.text, args["before"], args["after"])
    ctx.previews.append(diff)
    ctx.reads.setdefault((project, path), {"chars": page.total, "identity": page.identity, "complete": True})
    _trace(ctx, f"preview_edit({path})")
    return {"project": project, "path": path, "diff": diff, "note": "差异已附在答复末尾，原文件未改动。"}


# ── 台账工具 ────────────────────────────────────────────────────

def _brief(row, keys, body_chars):
    item = {k: row[k] for k in keys if row.get(k) not in (None, "")}
    if row.get("body"):
        item["body"] = row["body"][:body_chars] + ("…" if len(row["body"]) > body_chars else "")
    return item


@tool("query_todos",
      "查询项目待办（todos 表），可按 ID、负责人、状态、截止日期、更新时间、关键词、来源事项或里程碑过滤。"
      "返回 items（含 id、title、status、priority、owner、due_date、来源）和 total。"
      "“我的待办”用当前用户姓名作为 owner；“上周完成的”用 status=done 加 updated_from/updated_to。"
      "查某周的会议行动项时，用同一 owner 加调用 find_meetings；行动项 todo 字段已有 #T 编号时与台账去重。",
      {"id": {"type": "integer"}, "status": {"type": "string", "enum": ["open", "done", "cancelled", "all"]},
       "owner": {"type": "string", "description": "负责人姓名或别名，模糊匹配"},
       "keyword": {"type": "string", "description": "标题或正文关键词，空格分隔为同时满足"},
       "due_from": _DATE, "due_to": _DATE, "updated_from": _DATE, "updated_to": _DATE,
       "source_fact_id": {"type": "integer"}, "plan_id": {"type": "integer"},
       "sort": {"type": "string", "enum": ["priority", "due", "updated", "created"]},
       "limit": {"type": "integer", "description": "默认 30，最多 100"}, "project": _PROJECT},
      offer=_ledger_pm, limit=24000)
def query_todos(args, ctx):
    project = resolve_project(ctx, args.get("project"))
    single = "id" in args
    result = db.query_todos(project, ids=[args["id"]] if single else None,
                            status="all" if single else args.get("status", "open"),
                            owner=people.names_for(args.get("owner")), keyword=args.get("keyword", ""),
                            due_from=_day(args.get("due_from"), "due_from"), due_to=_day(args.get("due_to"), "due_to"),
                            updated_from=_day(args.get("updated_from"), "updated_from"),
                            updated_to=_day(args.get("updated_to"), "updated_to"),
                            source_fact_id=args.get("source_fact_id"), plan_id=args.get("plan_id"),
                            sort=args.get("sort", "priority"), limit=max(1, min(100, args.get("limit", 30))))
    keys = ("id", "title", "status", "priority", "owner", "due_date", "project", "source_fact_id",
            "source_fact_title", "plan_id", "plan_title", "source", "created_at", "updated_at")
    items = [_brief(r, keys, 3000 if single else 300) for r in result["items"]]
    for item in items:
        item["ref"] = f"#T{item['id']}"
        ctx.ids.add(item["ref"])
    if project:
        ctx.projects_used.add(project)
    _trace(ctx, "query_todos(" + ",".join(f"{k}={v}" for k, v in args.items() if k != "project") +
           f") → {result['total']} 条：" + " ".join(i["ref"] for i in items[:20]))
    out = {"project": project or "全部项目", "total": result["total"], "returned": len(items), "items": items}
    if result["total"] > len(items):
        out["hint"] = "还有更多记录，可加过滤条件或增大 limit。"
    if not items:
        out["hint"] = "没有符合条件的待办。可放宽状态（status=all）、负责人或日期条件。"
    if single and not items:
        raise ToolError("not_found", f"当前项目没有待办 #{args['id']}。")
    return out


@tool("query_facts",
      "查询项目事项台账（facts 表：风险、问题、阻塞、依赖、里程碑、决策、流程、人员、客户、组织、知识），"
      "可按 ID、类型、维度、状态、负责人、关键词、截止或更新时间过滤。返回 items（含 id、type、title、status、priority、"
      "owner、due_date、body 摘要）和 total。查一条的完整正文时传 id。",
      {"id": {"type": "integer"}, "type": {"type": "string", "enum": FACT_TYPES},
       "dimension": {"type": "string", "enum": DIMENSIONS},
       "status": {"type": "string", "enum": ["active", "resolved", "archived", "all"]},
       "owner": {"type": "string"}, "keyword": {"type": "string"},
       "due_from": _DATE, "due_to": _DATE, "updated_from": _DATE, "updated_to": _DATE,
       "sort": {"type": "string", "enum": ["priority", "due", "updated", "created"]},
       "limit": {"type": "integer", "description": "默认 30，最多 100"}, "project": _PROJECT},
      limit=24000)
def query_facts(args, ctx):
    user = _current_user(ctx)
    project = resolve_project(ctx, args.get("project"), user=user)
    dimensions = [args["dimension"]] if args.get("dimension") else None
    types = [args["type"]] if args.get("type") else None
    allowed = access.fact_dimensions(user, ctx.chat_type)
    if allowed:
        asked = set(dimensions or []) | {db.TYPE_TO_DIMENSION.get(t, "scope") for t in types or []}
        if asked - set(allowed):
            who = "群聊里" if ctx.chat_type == "group" else "项目成员"
            raise ToolError("no_permission", f"{who}只能查询里程碑、人员、相关方和知识类信息。",
                            "风险、决策和待办请项目经理私聊查询。" if ctx.chat_type == "group"
                            else "风险、决策和待办请联系项目经理。")
        dimensions = dimensions or list(allowed)
    single = "id" in args
    result = db.query_facts(project, ids=[args["id"]] if single else None, types=types, dimensions=dimensions,
                            status="all" if single else args.get("status", "active"), owner=people.names_for(args.get("owner")),
                            keyword=args.get("keyword", ""), due_from=_day(args.get("due_from"), "due_from"),
                            due_to=_day(args.get("due_to"), "due_to"),
                            updated_from=_day(args.get("updated_from"), "updated_from"),
                            updated_to=_day(args.get("updated_to"), "updated_to"),
                            sort=args.get("sort", "priority"), limit=max(1, min(100, args.get("limit", 30))))
    keys = ("id", "type", "dimension", "title", "status", "priority", "owner", "due_date", "project",
            "source", "created_at", "updated_at")
    items = [_brief(r, keys, 4000 if single else 500) for r in result["items"]]
    for item in items:
        item["ref"] = f"#{item['id']}"
        ctx.ids.add(item["ref"])
    if project:
        ctx.projects_used.add(project)
    _trace(ctx, "query_facts(" + ",".join(f"{k}={v}" for k, v in args.items() if k != "project") +
           f") → {result['total']} 条：" + " ".join(i["ref"] for i in items[:20]))
    if single and not items:
        raise ToolError("not_found", f"当前项目没有事项 #{args['id']}。")
    out = {"project": project or "全部项目", "total": result["total"], "returned": len(items), "items": items}
    if result["total"] > len(items):
        out["hint"] = "还有更多记录，可加过滤条件或增大 limit。"
    elif not items:
        out["hint"] = "没有符合条件的事项。可放宽状态（status=all）或换关键词。"
    return out


@tool("find_meetings",
      '先查会议卡片，摘要、决议或行动项够用就停；查原话再用 read_meeting。'
      '例如 find_meetings(date_from="2026-11-28", date_to="2026-11-28", project="719") 查当天行动项；'
      'find_meetings(keyword="样品 延期", in_transcript=true) 搜逐字稿并给出带时间戳的命中行。'
      '查某人发言时用关键词查内容，用参与人过滤会议，再以命中行的说话人字段核对。'
      '“我的行动项”用当前用户姓名作 owner；owner 已包含此人的别名，卡片行动项的 owner_is 给出别名对应的系统姓名，不必再查 query_people。'
      '按 owner 查时，transcript_only 列出同期只有逐字稿、尚未提取行动项的会议，用 read_meeting(id, speaker=姓名) 只读此人的发言；不要为找这类会议再不带 owner 查一遍。'
      '卡片的 sources 就是该会议在索引中的全部来源，项目目录里同名的无文件头文件不是索引来源。'
      '卡片有 todo 编号的行动项已入库，避免与 query_todos 重复。'
      '没有文件头的旧会议记录用 find_files、search_text 查，索引没有结果只说明未找到已索引会议。',
      {"date_from": _DATE, "date_to": _DATE, "keyword": {"type": "string", "description": "关键词，空格分词"},
       "in_transcript": {"type": "boolean", "description": "也查逐字稿，每场最多 5 条命中行"},
       "participant": {"type": "string", "description": "参与人姓名或别名"},
       "owner": {"type": "string", "description": "行动项负责人姓名或别名"}, "category": {"type": "string"},
       "project": {"type": "string", "description": "项目名，留空查全部可见会议"},
       "limit": {"type": "integer", "description": "默认 10，最多 30"}},
      offer=_meeting_offer, limit=meetings.FIND_CHARS)
def find_meetings(args, ctx):
    user = _current_user(ctx)
    if args.get("project", "").strip():
        resolve_project(ctx, args["project"], user=user)
    try:
        result = meetings.find(user, **args)
    except ValueError as exc:
        raise ToolError("invalid_argument", str(exc)) from None
    for item in result["items"]:
        ctx.ids.add(item["id"])
        ctx.ids.update(action["todo"] for action in item["actions"] if action["todo"])
        if item["project"]:
            ctx.projects_used.add(item["project"])
    ctx.ids.update(item["id"] for item in result.get("transcript_only", []))
    _trace(ctx, f"find_meetings → {result['total']} 场：" + " ".join(item["id"] for item in result["items"]))
    return result


@tool("read_meeting",
      '先用 find_meetings 查卡片，卡片够用就停。需要正文时按会议编号读取，默认只读摘要、决议和行动项。'
      '例如 read_meeting(id="M12", section="决议")；read_meeting(id="M12", query="延期") 读逐字稿命中行及前后各 2 行。'
      '也可按说话人或逐字稿内的时间段读取，用 next_offset 续读。没有文件头的旧会议记录用 find_files、search_text 查。',
      {"id": {"type": "string", "description": "会议编号，例如 M12"},
       "section": {"type": "string", "description": "摘要、决议、行动项、逐字稿或其他原件章节名"},
       "query": {"type": "string", "description": "逐字稿关键词，空格分词"},
       "speaker": {"type": "string", "description": "说话人姓名、别名或标签"},
       "from_time": {"type": "string", "description": "HH:MM:SS"},
       "to_time": {"type": "string", "description": "HH:MM:SS"},
       "source_id": {"type": "integer", "description": "可选的来源编号"},
       "offset": {"type": "integer", "description": "续读的 next_offset，默认 0"}},
      required=("id",), offer=_meeting_offer, limit=meetings.READ_CHARS)
def read_meeting(args, ctx):
    options = dict(args)
    meeting_id = options.pop("id")
    try:
        result = meetings.read(_current_user(ctx), meeting_id, **options)
    except ValueError as exc:
        raise ToolError("invalid_argument", str(exc)) from None
    except LookupError as exc:
        raise ToolError("not_found", str(exc)) from None
    ctx.ids.add(result["id"])
    ctx.ids.update(source["path"] for source in result["sources"])
    ctx.meetings_read[result["id"]] = (result["day"], result["title"])
    if result["project"]:
        ctx.projects_used.add(result["project"])
    _trace(ctx, f"read_meeting({result['id']}, {result['section']})")
    return result


@tool("query_people",
      "查询系统注册用户、人员别名、所属单位和部门、职务、上级和直接下属、在项目里的角色（project_roles），"
      "以及单位、部门、团队、客户和项目相关方。人员带 P 编号（id），提人员或干系人建议时用它。"
      "可用姓名、别名查人，或用单位、部门、团队名查其下所有人。私聊默认查本人项目，群聊按本群绑定项目查询，公司组织结构通用。",
      {"name": {"type": "string", "description": "姓名或别名"},
       "team": {"type": "string", "description": "单位、部门或团队名"},
       "project": {"type": "string", "description": "项目名"},
       "limit": {"type": "integer", "description": "人员、团队和组织合计，默认 30，最多 100"}},
      offer=_people_offer)
def query_people(args, ctx):
    user = _current_user(ctx)
    project = (args.get("project") or "").strip()
    if ctx.chat_type == "group" or project:
        if ctx.chat_type == "group" and (not ctx.project or _bound_people_project(ctx) != ctx.project):
            raise ToolError("no_permission", "群聊只能查询本群绑定项目的人员与相关方。")
        project = resolve_project(ctx, project, user=user)
    try:
        result = people.lookup(user, name=args.get("name"), team=args.get("team"), project=project,
                               limit=args.get("limit", 30), chat_type=ctx.chat_type)
    except access.ProjectAccessError:
        raise ToolError("no_permission", "只能查询本人项目的人员与相关方。") from None
    for row in result["people"] + result["teams"] + result["organizations"]:
        if row.get("project"):
            ctx.projects_used.add(row["project"])
        if row.get("ref"):
            ctx.ids.add(row["ref"])
    _trace(ctx, f"query_people → {result['total']} 项")
    return result


# ── 交互工具 ────────────────────────────────────────────────────

_LEDGER_KINDS = ("new_fact", "new_todo", "update_fact", "update_todo", "update_profile", "link_person")


@tool("propose_ledger_changes",
      "生成台账入库或更新建议（待审建议）。不会直接写入：服务端在你的答复之后发送待审建议卡，用户逐条点「入库」后才写入。"
      "items 每项含 kind（new_fact | new_todo | update_fact | update_todo | update_profile | link_person）。"
      "new_fact 需 type、title，可带 body、"
      "priority、owner、due_date；new_todo 需 title，可带 body、priority、owner、due_date、source_fact_id、plan_id；"
      "会议行动项转待办时带 find_meetings 返回的 meeting_item_id，确认后关联待办；已有 todo 编号的行动项不用再次提议。"
      "update_fact/update_todo 需 id、field（owner|priority|due_date|status）、value。"
      "update_profile 改项目档案的一栏（定位、客户、阶段、目标、范围、关注点、术语、例会等框架信息），需 field（栏目名）、"
      "value（多行的栏目给字符串数组）；link_person 登记某人在本项目的角色，需 person（P 编号或姓名）、role，可带 "
      "side（内部|客户|合作方|供应商）、duty（职责一句话）、influence（高|中|低）；人员树里没有的人另带 new_person"
      "（name，可选 title、parent），会由管理员确认。栏目名、角色不对时按退回原因改正。一次最多 10 项。",
      {"items": {"type": "array", "maxItems": 10, "items": {"type": "object"}}, "project": _PROJECT},
      required=("items",), mode="ask", offer=_main_staff, parallel=False, limit=6000)
def propose_ledger_changes(args, ctx):
    project = resolve_project(ctx, args.get("project"))
    if not project:
        raise ToolError("invalid_argument", "请在 project 参数中指定这些建议属于哪个项目。")
    if ctx.proposal_project and ctx.proposal_project != project:
        raise ToolError("invalid_argument", f"本轮的入库建议只能属于一个项目（已有 {ctx.proposal_project}）。")
    accepted, rejected = [], []
    action_ids = {item["meeting_action"]["item_id"] for item in ctx.proposals if item.get("meeting_action")}
    for index, item in enumerate(args["items"]):
        try:
            if not isinstance(item, dict) or item.get("kind") not in _LEDGER_KINDS:
                raise ValueError("kind 只能是 " + "、".join(_LEDGER_KINDS))
            clean = ledger.from_proposal({k: v for k, v in item.items() if k != "meeting_item_id"}, project).payload
            if clean["kind"] == "new_todo" and item.get("meeting_item_id") is not None:
                if not _meeting_offer(ctx):
                    raise ValueError("会议行动项请在私聊中查询后再提出入库建议。")
                value = str(item["meeting_item_id"])
                if not value.isdecimal() or len(value) > 18:
                    raise ValueError("meeting_item_id 请填写 find_meetings 返回的行动项数字编号。")
                action_id = int(value)
                action = meetings.action_for_todo(_current_user(ctx), action_id, project)
                if action["todo_id"]:
                    todo = f"#T{action['todo_id']}"
                    rejected.append({"index": index, "todo": todo, "reason": f"该行动项已入库（{todo}）。"})
                    ctx.ids.add(todo)
                    continue
                if action_id in action_ids:
                    raise ValueError("该行动项已在待审建议里，请提示用户在卡片上确认或发 /inbox 查看。")
                clean = ledger.from_proposal({**clean, "meeting_item_id": action_id}, project).payload
                action_ids.add(action_id)
            accepted.append(clean)
        except (ValueError, workspace.WorkspaceError) as exc:
            rejected.append({"index": index, "reason": str(exc)})
    room = 10 - len(ctx.proposals)
    ctx.proposals.extend(accepted[:room])
    if ctx.proposals:
        ctx.proposal_project = project
    _trace(ctx, f"propose_ledger_changes → 待确认 {len(accepted[:room])} 项，退回 {len(rejected)} 项")
    result = {"accepted": len(accepted[:room]), "rejected": rejected}
    if accepted[:room]:
        result["note"] = ("待审建议卡会在你的答复之后发送，用户点「入库」前不会写入。答复里称它们为待审建议"
                          "（例如「新增待办的建议」），提示用户在卡片上确认，不要说已新增待办。")
    if any("todo" not in item for item in rejected):
        result["next"] = "按 reason 修正需要修改的条目后，可再次调用。"
    return result


@tool("schedule_task",
      "用户要求定期或在某个时间让助手做事时（例如“每周五 17:00 提醒我检查本周到期的待办”），生成定时任务建议。"
      "不会直接创建：服务端发送确认卡片，用户确认后才生效；到点时在这个私聊里以 prompt 为问题执行一次对话。"
      'when 例：{"type":"weekly","weekday":5,"time":"17:00"}、{"type":"workdays","time":"09:00"}、'
      '{"type":"daily","time":"18:00"}、{"type":"once","at":"2026-12-01 09:00"}（Asia/Shanghai 时间）。',
      {"prompt": {"type": "string", "maxLength": 500, "description": "到点后要执行的问题，写成用户口吻"},
       "when": {"type": "object"}, "title": {"type": "string", "maxLength": 60}, "project": _PROJECT},
      required=("prompt", "when"), mode="ask",
      offer=lambda ctx: _main_staff(ctx) and ctx.chat_type == "p2p", parallel=False, limit=2000)
def schedule_task(args, ctx):
    import agent_work
    project = resolve_project(ctx, args.get("project"))
    if ctx.proposal_project and project and ctx.proposal_project != project:
        raise ToolError("invalid_argument", f"本轮的建议只能属于一个项目（已有 {ctx.proposal_project}）。")
    rule = agent_work.parse_rule(args["when"])
    first = agent_work.next_run(rule, agent_work._now())
    if not first:
        raise ToolError("invalid_argument", "执行时间已经过去。", "按今天的日期重新换算时间。")
    item = {"kind": "new_schedule", "title": (args.get("title") or args["prompt"])[:60], "prompt": args["prompt"],
            "rule": rule, "when_text": agent_work.describe_rule(rule), "first_run": first.strftime("%Y-%m-%d %H:%M"),
            "chat_id": ctx.chat_id, "open_id": ctx.user["open_id"]}
    if len(ctx.proposals) >= 10:
        raise ToolError("budget_exceeded", "本轮建议已满 10 项。")
    ctx.proposals.append(ledger.from_proposal(item, project or "").payload)
    ctx.proposal_project = ctx.proposal_project or project
    _trace(ctx, f"schedule_task({item['when_text']}) → 待确认")
    return {"when": item["when_text"], "first_run": item["first_run"],
            "note": "确认卡片会在你的答复之后发送，用户确认后定时任务才生效。"}


@tool("answer_question",
      "用户的话回答了系统提示「待答问题」里的某一题时，用它交回答案。答案会直接记下（档案、干系人、本人别名，用户可撤销）"
      "或进入待审建议（关键日期、不认识的人、单位和部门），返回里会说明是哪一种。用户没有明确回答时不要调用；"
      "其他要记进台账的内容仍用 propose_ledger_changes。",
      {"question_id": {"type": "string", "description": "待答问题的编号，如 Q12"},
       "answer": {"type": "string", "description": "整理后的答案。选择题照抄选项；多条用换行分开；"
                                                  "关键日期每行写「YYYY-MM-DD 事件」"}},
      required=("question_id", "answer"), mode="ask", parallel=False,
      offer=lambda ctx: ctx.depth == 0 and ctx.chat_type == "p2p" and _has_open_questions(ctx))
def answer_question(args, ctx):
    number = str(args["question_id"]).strip().upper().removeprefix("Q")
    waiting = {row["id"] for row in onboarding.open_questions(_current_user(ctx))}   # 管理员在对话里也只答本人项目的
    if not number.isdecimal() or int(number) not in waiting:
        raise ToolError("invalid_argument", f"待答问题里没有 {args['question_id']}，可能已经答过。",
                        "编号以系统提示「待答问题」为准：" + "、".join(f"Q{i}" for i in sorted(waiting)))
    result = onboarding.answer(int(number), args["answer"], ctx.user["open_id"])
    if not result["ok"]:
        raise ToolError("invalid_argument", result["text"], "改好后再交；用户没说清楚的，直接问用户。")
    ctx.answered.append({"q": int(number)})
    _trace(ctx, f"answer_question(Q{number})")
    return {"recorded": result["text"], "waiting_review": result["pending"],
            "note": "在答复里用一句话说明记下了什么；服务端会另发带撤销按钮的卡片。"}


@tool("ask_user",
      "缺少关键信息、继续下去会严重偏离用户意图时，向用户提一个澄清问题，可附 2 至 4 个选项。调用后本轮不能再用其他工具，"
      "请用一两句话说明需要确认什么。",
      {"question": {"type": "string", "maxLength": 200},
       "options": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 40}}},
      required=("question",), offer=_main_staff, parallel=False, limit=1000)
def ask_user(args, ctx):
    ctx.clarify = {"q": args["question"].strip(), "opts": [o.strip() for o in args.get("options", []) if o.strip()][:4]}
    ctx.stop_tools = True
    return {"note": "问题卡片会在你的答复之后发送给用户。请简要说明需要确认什么，然后结束本轮。"}


@tool("update_plan",
      "多步骤任务（例如对照多份材料、汇总一周的会议）开始时列出步骤，并随进度更新。简单问题不要用。"
      "每步 status 为 pending、in_progress 或 done，同一时间最多一个 in_progress。计划会显示在用户的进度卡片上。",
      {"steps": {"type": "array", "maxItems": 12, "items": {"type": "object"}}},
      required=("steps",), offer=_staff, parallel=False, limit=3000)
def update_plan(args, ctx):
    steps = []
    for index, item in enumerate(args["steps"]):
        if not isinstance(item, dict) or not str(item.get("step", "")).strip():
            raise ToolError("invalid_argument", f"steps[{index}] 需要 step 文本。")
        status = item.get("status", "pending")
        if status not in ("pending", "in_progress", "done"):
            raise ToolError("invalid_argument", f"steps[{index}].status 只能是 pending、in_progress、done。")
        steps.append({"step": str(item["step"]).strip()[:160], "status": status})
    if sum(s["status"] == "in_progress" for s in steps) > 1:
        raise ToolError("invalid_argument", "同一时间最多一个步骤为 in_progress。")
    ctx.plan, ctx.plan_round = steps, ctx.round
    return {"plan": steps}


@tool("load_skill",
      "加载一项工作方法的完整说明（系统提示的“可用方法”列出了名称和用途）。",
      {"name": {"type": "string"}}, required=("name",), offer=_staff, limit=12000)
def load_skill(args, ctx):
    skills = {k: v for k, v in agent.load_skills().items() if ctx.role in v["roles"]}
    skill = skills.get(args["name"].strip())
    if not skill:
        raise ToolError("not_found", f"没有名为 {args['name']} 的方法。", "可用：" + "、".join(skills))
    return {"name": skill["name"], "content": skill["body"]}


@tool("delegate",
      "把一项只读的阅读或核对任务交给子代理：它在独立的上下文里查找、阅读文件和台账，只把结论和依据交回。"
      "适合需要通读很多或很长材料、而这里只需要结论的情况（例如“逐份总结这周的 8 场会议”，每场一个 delegate 并行）。"
      "两三份短文件直接用 read_document。task 要写清目标、范围和需要交回的内容。",
      {"task": {"type": "string", "maxLength": 2000},
       "paths": {"type": "array", "maxItems": 10, "items": {"type": "string"}, "description": "已知的相关文件路径"},
       "project": _PROJECT},
      required=("task",), offer=_main_files, limit=8000)
async def delegate(args, ctx):
    user = _current_user(ctx)
    project = resolve_project(ctx, args.get("project"), files=True, user=user)
    seconds = min(120.0, ctx.remaining() - 20)
    if seconds < 30 or not ctx.llm:
        raise ToolError("budget_exceeded", "剩余时间不足以启动子任务。", "直接用 read_document 读取，或缩小范围。")
    create, model, max_tokens, timeout = ctx.llm
    task = args["task"] + ("\n相关文件：" + "、".join(args["paths"]) if args.get("paths") else "")
    started = time.monotonic()
    report, sub = await agent.run_task(user=user, project=project, task=task, create=create, model=model,
                                       max_tokens=max_tokens, timeout=timeout, seconds=seconds,
                                       chat_id=ctx.chat_id, turn_id=ctx.turn_id)
    for key, value in sub.reads.items():
        ctx.reads.setdefault(key, value)
    ctx.meetings_read.update(sub.meetings_read)
    ctx.hits.extend(sub.hits)
    ctx.ids |= sub.ids
    ctx.projects_used |= sub.projects_used
    read = [p for _, p in sub.reads]
    _trace(ctx, f"delegate({args['task'][:40]}) → 子代理读了 {len(read)} 份：" + _listed(read, 6))
    return {"report": (report or "子代理没有给出结论。")[:6000], "read": read, "rounds": sub.round,
            "seconds": round(time.monotonic() - started, 1)}


@tool("start_background_task",
      "把需要较长时间的只读核对交给后台排队执行（例如对照 2 至 3 份长文件）。完成后结果自动发到这个私聊。"
      "只在前台预算明显不够、或用户要求放后台时使用。",
      {"paths": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
       "question": {"type": "string", "maxLength": 2000}, "project": _PROJECT},
      required=("paths", "question"), offer=_main_files, parallel=False, limit=2000)
def start_background_task(args, ctx):
    import agent_work
    user = _current_user(ctx)
    project = resolve_project(ctx, args.get("project"), files=True, user=user)
    message, job_id = agent_work.enqueue(user, ctx.chat_id, project, args["paths"], args["question"])
    _trace(ctx, f"start_background_task → #{job_id}")
    return {"job_id": job_id, "message": message,
            "note": "任务完成后结果会自动发到这个私聊，用户也可发送 /workspace result 查看。"}
