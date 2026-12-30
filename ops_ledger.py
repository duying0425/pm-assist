"""台账操作：待办（todo.*）和事项（fact.*，含风险、里程碑）。

命令（/todo、/risk、/schedule、/admin fact）、对话工具（query_todos、query_facts）、后台（/api/todos、
/api/facts）和卡片上的查看按钮都调这里。人手改台账的字段检查在 ledger.clean_edit；模型的入库建议仍走
ledger.from_proposal 和审核队列，不经这里直接写。
"""
from __future__ import annotations

import access
import db
import fact_kinds
import ledger
import people
import workspace
from ops import SCOPE_PARAMS, OpError, Principal, op, resolve_scope, staff, write_project

_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_FILTERS = {
    "owner": {"type": "string", "description": "负责人姓名或别名，模糊匹配"},
    "keyword": {"type": "string", "description": "标题或正文关键词，空格分隔为同时满足"},
    "due_from": _DATE, "due_to": _DATE, "updated_from": _DATE, "updated_to": _DATE,
    "limit": {"type": "integer", "description": "默认 30，最多 5000"},
}
_SORT = {"type": "string", "enum": ["priority", "due", "updated", "created", "kind"]}
_TODO_STATUSES = [*ledger.STATUSES["todo"], "all"]
_FACT_STATUSES = [*ledger.STATUSES["fact"], "all"]
_GETTERS = {"todo": db.get_todo, "fact": db.get_fact}
_LABELS = {"todo": "待办", "fact": "事项", "risk": "风险", "milestone": "里程碑"}


def _day(value, field):
    found = workspace.parse_day(value, field) if value else None
    return found.isoformat() if found else ""


def _ref(kind: str, item_id: int) -> str:
    return f"#T{item_id}" if kind == "todo" else f"#{item_id}"


def _filters(args: dict) -> dict:
    try:
        return {"owner": people.names_for(args.get("owner")), "keyword": args.get("keyword", ""),
                **{key: _day(args.get(key), key) for key in ("due_from", "due_to", "updated_from", "updated_to")},
                "sort": args.get("sort", "priority"), "limit": max(1, min(5000, args.get("limit", 30)))}
    except workspace.WorkspaceError as exc:
        raise OpError("invalid_argument", str(exc)) from exc


def _pm_view(principal: Principal):
    if principal.viewer() != "pm":
        raise OpError("no_permission", "待办、风险和决策只给项目经理在私聊里查。" if principal.is_group
                      else "待办、风险和决策请联系项目经理。")


def item(kind: str, item_id: int, principal: Principal, *, label: str = "") -> dict:
    """按编号取一条待办或事项，并核对调用者能不能碰它。

    对话和命令只认当前项目（不说别的项目里有没有这个号）；后台和卡片按本人能看的项目，看不到的明说无权。"""
    record = _GETTERS[kind](item_id)
    missing = OpError("not_found", f"找不到{label or _LABELS[kind]} {_ref(kind, item_id)}")
    if not record or kind == "fact" and record.get("type") not in db.TYPE_TO_DIMENSION:
        raise missing
    if principal.via in ("command", "agent") or principal.is_group:
        if not access.in_project(record, principal.project):
            raise missing
    elif not principal.sees(record.get("project")):
        raise OpError("no_permission", "只能查看和修改你负责的项目。")
    return record


_SAME_PROJECT = {"type": "string", "description": "条目所属项目；只用来核对，条目不能换项目"}


def _same_project(record: dict, args: dict):
    if "project" in args and args["project"] != (record.get("project") or ""):
        raise OpError("invalid_argument", "条目所属的项目不能改。")


def _check_member_dimension(principal: Principal, record: dict, label: str):
    allowed = access.fact_dimensions(principal.user, principal.chat_type) if principal.via != "card" else None
    if allowed and record.get("dimension") not in allowed:
        raise OpError("not_found", f"找不到{label} #{record['id']}")


def _scoped(args: dict, principal: Principal):
    return resolve_scope(principal, args.get("project", ""), args.get("scope", "current"))


# ── 待办 ───────────────────────────────────────────────────────

@op("todo.query", "查询待办：按编号、状态、负责人、截止或更新日期、关键词、来源事项或里程碑过滤。",
    {"id": {"type": "integer"}, "status": {"type": "string", "enum": _TODO_STATUSES},
     **_FILTERS, "source_fact_id": {"type": "integer"}, "plan_id": {"type": "integer"}, "sort": _SORT,
     **SCOPE_PARAMS})
def todo_query(args, principal):
    _pm_view(principal)
    scope = _scoped(args, principal)
    single = "id" in args
    found = db.query_todos(scope.filter, ids=[args["id"]] if single else None,
                           status="all" if single else args.get("status", "open"),
                           source_fact_id=args.get("source_fact_id"), plan_id=args.get("plan_id"), **_filters(args))
    if single and not found["items"]:
        raise OpError("not_found", f"找不到待办 #T{args['id']}")
    return {**scope.describe(), **found}


@op("todo.show", "一条待办的详情，带来源事项和所属里程碑。", {"id": {"type": "integer"}}, required=("id",))
def todo_show(args, principal):
    _pm_view(principal)
    record = item("todo", args["id"], principal)

    def linked(fact_id):
        fact = db.get_fact(fact_id) if fact_id else None
        return fact if fact and fact.get("project") == record.get("project") else None
    return {"item": record, "source_fact": linked(record.get("source_fact_id")), "plan": linked(record.get("plan_id"))}


_TODO_FIELDS = {"title": {"type": "string", "maxLength": 200}, "body": {"type": "string"},
                "priority": {"type": "string", "enum": ["", *ledger.PRIORITIES]},
                "owner": {"type": "string", "maxLength": 80}, "due_date": _DATE}


def _links(args: dict, project: str, conn) -> dict:
    """待办为哪条事项做的（source_fact_id）、属于哪个里程碑（plan_id）；0 表示去掉。只认同一个项目的。"""
    fields = {}
    for key, label in (("source_fact_id", "风险"), ("plan_id", "里程碑")):
        if args.get(key):
            fact = db.get_fact(args[key], conn=conn)
            if not fact or fact.get("project") != project:
                raise OpError("not_found", f"找不到{label} #{args[key]}")
        if key in args:
            fields[key] = args[key] or None
    return fields


@op("todo.add", "新建待办，可挂到一条来源事项（source_fact_id）或里程碑（plan_id）。",
    {**_TODO_FIELDS, "source_fact_id": {"type": "integer"}, "plan_id": {"type": "integer"},
     "project": {"type": "string", "description": "项目名。命令里默认当前项目。"}},
    required=("title",), mode="write", allow=staff)
def todo_add(args, principal, conn):
    project = write_project(principal, args.get("project", ""))
    fields = {**ledger.clean_edit("todo", args, creating=True), **_links(args, project, conn)}
    similar = ledger.near("todo", fields["title"], project)
    todo_id = db.add_todo(project=project, source="manual", conn=conn, **fields)
    return _with_similar({"id": todo_id, "ref": f"#T{todo_id}", "project": project,
                          "item": db.get_todo(todo_id, conn=conn)}, similar)


def _with_similar(result: dict, similar: dict | None) -> dict:
    """新建前在用的里已有像的：照建，但在结果里带上那条，命令回复和外部 AI 都能提醒人是否要合并（todo.merge）。"""
    return {**result, "similar": similar} if similar else result


def _merge(kind: str, args: dict, principal: Principal, conn) -> dict:
    """合并重复条目：和待审建议里的 merge_todo / merge_fact 是同一套校验和写法（ledger），这里由人直接执行并记审计。"""
    keep = item(kind, args["keep_id"], principal)
    _same_project(keep, args)
    project = keep["project"]
    try:
        change = ledger.from_proposal({"kind": f"merge_{kind}", "keep_id": keep["id"], "merge_ids": args["merge_ids"],
                                       "append_text": args.get("append_text", "")}, project)
    except ValueError as exc:
        raise OpError("invalid_argument", str(exc)) from None
    ledger.apply(change, project=project, actor=principal.user.get("open_id", ""), conn=conn)
    merged = change.payload["merge_ids"]
    return {"id": keep["id"], "ref": _ref(kind, keep["id"]), "project": project, "before": keep,
            "merged": [_ref(kind, number) for number in merged], "item": _GETTERS[kind](keep["id"], conn=conn)}


_MERGE_PARAMS = {"keep_id": {"type": "integer", "description": "保留的那条（选信息最全的）"},
                 "merge_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 20,
                               "description": "重复的条目编号"},
                 "append_text": {"type": "string", "maxLength": 1000, "description": "并入时补充到保留条目的说明"},
                 "project": _SAME_PROJECT}


@op("todo.merge", "合并重复的待办：保留 keep_id 那条，merge_ids 里的作废并注明合到哪条，来源写进保留条目的正文。",
    _MERGE_PARAMS, required=("keep_id", "merge_ids"), mode="write", allow=staff)
def todo_merge(args, principal, conn):
    return _merge("todo", args, principal, conn)


@op("todo.update", "修改待办的标题、正文、优先级、负责人、截止日期、状态（open、done、cancelled），"
    "或它挂在哪条来源事项（source_fact_id）、里程碑（plan_id）下面，填 0 去掉。",
    {"id": {"type": "integer"}, **_TODO_FIELDS, "source_fact_id": {"type": "integer"}, "plan_id": {"type": "integer"},
     "status": {"type": "string", "enum": list(ledger.STATUSES["todo"])}, "project": _SAME_PROJECT},
    required=("id",), mode="write", allow=staff)
def todo_update(args, principal, conn):
    record = item("todo", args["id"], principal)
    _same_project(record, args)
    fields = {**ledger.clean_edit("todo", args), **_links(args, record["project"], conn)}
    if not fields:
        raise OpError("invalid_argument", "没有要修改的字段。")
    db.update_todo(record["id"], conn=conn, **fields)
    return {"id": record["id"], "ref": f"#T{record['id']}", "project": record["project"], "before": record,
            "item": db.get_todo(record["id"], conn=conn)}


# ── 事项（风险、里程碑、决策……）─────────────────────────────────────

_KIND = {"type": "string", "enum": ["risk", "milestone"], "description": "只认这一类：风险或里程碑"}


def _matches(record: dict, kind: str | None) -> bool:
    return not kind or (record.get("dimension") == "risk" if kind == "risk" else record.get("type") == kind)


@op("fact.query", "查询事项台账（风险、问题、阻塞、依赖、里程碑、决策、流程、人员、客户、组织、知识）。",
    {"id": {"type": "integer"}, "type": {"type": "string", "enum": ledger.FACT_TYPES},
     "dimension": {"type": "string", "enum": list(dict.fromkeys(db.TYPE_TO_DIMENSION.values()))},
     "status": {"type": "string", "enum": _FACT_STATUSES}, **_FILTERS, "sort": _SORT, **SCOPE_PARAMS})
def fact_query(args, principal):
    scope = _scoped(args, principal)
    dimensions = [args["dimension"]] if args.get("dimension") else None
    types = [args["type"]] if args.get("type") else None
    allowed = access.fact_dimensions(principal.user, principal.chat_type)
    if allowed:
        asked = set(dimensions or []) | {db.TYPE_TO_DIMENSION.get(t, "scope") for t in types or []}
        if asked - set(allowed):
            raise OpError("no_permission", ("群聊里" if principal.is_group else "项目成员") +
                          "只能查询里程碑、人员、相关方和知识类信息。",
                          "风险、决策和待办请项目经理私聊查询。" if principal.is_group else "风险、决策和待办请联系项目经理。")
        dimensions = dimensions or list(allowed)
    single = "id" in args
    found = db.query_facts(scope.filter, ids=[args["id"]] if single else None, types=types, dimensions=dimensions,
                           status="all" if single else args.get("status", "active"), **_filters(args))
    if single and not found["items"]:
        raise OpError("not_found", f"找不到事项 #{args['id']}")
    return {**scope.describe(), **found}


@op("fact.show", "一条事项的详情；风险和里程碑带上挂在下面的未完成待办。",
    {"id": {"type": "integer"}, "kind": _KIND}, required=("id",))
def fact_show(args, principal):
    label = _LABELS.get(args.get("kind", ""), "")
    record = item("fact", args["id"], principal, label=label)
    if not _matches(record, args.get("kind")):
        raise OpError("not_found", f"找不到{label} #{args['id']}")
    _check_member_dimension(principal, record, label or "事项")
    link = "plan_id" if record.get("type") == "milestone" else "source_fact_id" if record.get("dimension") == "risk" else ""
    todos = (db.query_todos(record["project"], status="open", limit=500, **{link: record["id"]})["items"]
             if link and principal.viewer() == "pm" else [])
    return {"item": record, "todos": todos}


_FACT_FIELDS = {"type": {"type": "string", "enum": ledger.FACT_TYPES},
                "title": {"type": "string", "maxLength": 200}, "body": {"type": "string"},
                "priority": {"type": "string", "enum": ["", *ledger.PRIORITIES]},
                "owner": {"type": "string", "maxLength": 80}, "due_date": _DATE,
                "status": {"type": "string", "enum": list(ledger.STATUSES["fact"])}}


@op("fact.add", "新建一条事项（风险、里程碑、决策……）。",
    {**_FACT_FIELDS, "project": {"type": "string", "description": "项目名。命令里默认当前项目。"}},
    required=("type", "title"), mode="write", allow=staff)
def fact_add(args, principal, conn):
    project = write_project(principal, args.get("project", ""))
    fields = ledger.clean_edit("fact", args, creating=True)
    fields["type"] = fact_kinds.entry_type(fields["type"], project)
    similar = ledger.near("fact", fields["title"], project, fact_type=fields["type"])
    fact_id = db.add_fact(fields.pop("type"), fields.pop("title"), fields.pop("body", ""), project=project,
                          source="manual", conn=conn, **fields)
    return _with_similar({"id": fact_id, "ref": f"#{fact_id}", "project": project,
                          "item": db.get_fact(fact_id, conn=conn)}, similar)


@op("fact.merge", "合并重复的事项：保留 keep_id 那条，merge_ids 里的归档并注明合到哪条，来源写进保留条目的正文。",
    _MERGE_PARAMS, required=("keep_id", "merge_ids"), mode="write", allow=staff)
def fact_merge(args, principal, conn):
    return _merge("fact", args, principal, conn)


@op("fact.update", "修改事项的类型、标题、正文、优先级、负责人、截止日期或状态（active、resolved、archived）。",
    {"id": {"type": "integer"}, "kind": _KIND, **_FACT_FIELDS, "project": _SAME_PROJECT},
    required=("id",), mode="write", allow=staff)
def fact_update(args, principal, conn):
    label = _LABELS.get(args.get("kind", ""), "")
    record = item("fact", args["id"], principal, label=label)
    if not _matches(record, args.get("kind")):
        raise OpError("not_found", f"找不到{label} #{args['id']}")
    _same_project(record, args)
    fields = ledger.clean_edit("fact", args)
    if not fields:
        raise OpError("invalid_argument", "没有要修改的字段。")
    db.update_fact(record["id"], conn=conn, **fields)
    return {"id": record["id"], "ref": f"#{record['id']}", "project": record["project"], "before": record,
            "item": db.get_fact(record["id"], conn=conn)}


@op("fact.delete", "删除一条事项（不可撤回，只给管理员）。", {"id": {"type": "integer"}}, required=("id",),
    mode="write", allow=lambda p: access.is_active_admin(p.user), destructive=True)
def fact_delete(args, principal, conn):
    record = item("fact", args["id"], principal)
    db.delete_fact(record["id"], conn=conn)
    return {"id": record["id"], "ref": f"#{record['id']}", "project": record["project"], "before": record}
