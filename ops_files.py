"""项目文件的操作：列目录、查找、搜正文、读，以及新建、修改、移到回收目录、恢复。

读的部分和对话工具（agent_tools 的 list_directory、find_files、read_document、search_text）共用这里；
写的部分给外部 AI（MCP）、对话工具（write_file、edit_file、delete_file）和确认卡，规则在 file_changes.py，默认关闭、按项目由管理员打开。
项目权限、路径边界、敏感排除、「允许模型读取」开关都在 workspace.py。
"""
from __future__ import annotations

import access
import db
import file_changes
import ops
import workspace
from ops import OpError, op

_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_PROJECT = {"type": "string", "description": "项目名。留空表示当前项目。"}
_PATH = {"type": "string", "maxLength": 768, "description": "项目相对路径，用查找或列目录返回的写法，如 02每日/1126/沟通.md"}
_REASON = {"type": "string", "maxLength": 200, "description": "一句话说明为什么改，会显示在确认卡和改动记录里"}
_VERSION = "读取时返回的 version；文件在那之后被改过就不会写入"
_CHANGE = {"type": "integer", "description": "改动编号（W12 写 12）"}

# workspace.py 的提示按对话工具的名字写；给外部 AI 时换成 MCP 工具名
_TOOL_NAMES = {"list_directory": "file_list", "find_files": "file_find", "read_document": "file_read",
               "search_text": "file_search", "list_file_changes": "file_history", "query_todos": "todo_query", "query_facts": "fact_query"}


def _named(text: str) -> str:
    for old, new in _TOOL_NAMES.items():
        text = text.replace(old, new)
    return text


def _files(handler):
    """本模块操作的共同外壳：确定项目，并把提示里的工具名换成调用方认识的。"""
    def run(args, principal):
        args = {**args, "project": _project(args, principal)} if "id" not in args else args
        try:
            result = handler(args, principal)
        except workspace.WorkspaceError as exc:
            hint = exc.hint if principal.via == "agent" else _named(exc.hint)
            if exc.code in ("unbound", "model_read_off"):
                others = "、".join(workspace.file_projects(_projects(principal)))
                hint += f" 能查文件的项目：{others or '（没有）'}。"
            raise OpError(exc.code, str(exc), hint.strip()) from exc
        if "hint" in result and principal.via != "agent":
            result["hint"] = _named(result["hint"])
        return result
    return run


def _projects(principal) -> list[str]:
    allowed = principal.projects()
    return [p["name"] for p in db.list_projects()] if allowed is None else allowed


def _project(args, principal) -> str:
    name = (args.get("project") or principal.project or "").strip()
    if access.is_unbound(name):
        raise OpError("not_bound", access.unbound_hint(principal.chat_type) + "。", "照此告诉用户。")
    if not name:
        raise OpError("invalid_argument", "请在 project 参数里写明项目。",
                      "能查文件的项目：" + ("、".join(workspace.file_projects(_projects(principal))) or "（没有）"))
    return name


def _reader(principal) -> bool:
    """文件只在私聊和按私聊算的入口开放，和对话里的文件工具一致。"""
    return ops.staff(principal) and not principal.is_group


def _writer(principal) -> bool:
    """AI（MCP 和对话）只在有项目打开写入时才能用；人在后台点的一律放行，写不了的原因由 write_scope 说清楚。"""
    return _reader(principal) and (principal.via == "web" or file_changes.can_write_anywhere(principal.user))


def _decider(principal) -> bool:
    return _reader(principal) and principal.via in ("card", "web", "command")


def _scope(args, principal) -> workspace.Scope:
    return workspace.scope_for(principal.user, args["project"], for_model=True)


def _history_scope(project, principal) -> workspace.Scope:
    """改动记录：人在后台看不受「允许模型读取」限制（关掉模型读取以后仍要能查、能核对），给 AI 看的照旧。"""
    return workspace.scope_for(principal.user, project, for_model=principal.via != "web")


def _limit(args, default, most=100) -> int:
    return max(1, min(most, args.get("limit", default)))


# ── 读 ──────────────────────────────────────────────────────────

@op("file.list", "列出项目工作区（NAS 目录）里一个目录下的子目录和文件：相对路径、类型、大小、修改时间。"
                 "不知道资料放在哪里时先从根目录 . 看起。",
    {"path": {**_PATH, "description": "项目相对目录，根目录用 .（默认）"}, "project": _PROJECT}, allow=_reader)
@_files
def list_(args, principal):
    return workspace.list_entries(_scope(args, principal), args.get("path") or ".")


@op("file.find", "按路径关键词、日期或类型在项目工作区里查找文件和目录。query 按空格分词，"
                 "所有词都出现在相对路径（含上级目录名）里才算命中；日期同时匹配修改时间和路径里的日期。",
    {"query": {"type": "string", "description": "路径关键词，空格分隔；可留空只按日期或类型查"},
     "date_from": _DATE, "date_to": _DATE,
     "kind": {"type": "string", "enum": ["markdown", "text", "table", "pdf", "word", "sheet", "slides",
                                         "audio", "video", "image", "archive", "other", "dir"]},
     "path": {**_PATH, "description": "只在这个子目录下查，默认整个项目"},
     "sort": {"type": "string", "enum": ["modified", "path_date", "path", "size"], "description": "默认按修改时间倒序"},
     "limit": {"type": "integer", "description": "默认 30，最多 100"}, "project": _PROJECT}, allow=_reader)
@_files
def find(args, principal):
    return workspace.find_entries(_scope(args, principal), args.get("query", ""), date_from=args.get("date_from"),
                                  date_to=args.get("date_to"), kind=args.get("kind"), path=args.get("path") or ".",
                                  sort=args.get("sort", "modified"), limit=_limit(args, 30))


@op("file.search", "在项目工作区文本文件（md、txt、csv 等）的正文里搜关键词，返回命中行的路径、行号和文字。",
    {"pattern": {"type": "string", "description": "关键词；regex=true 时按正则表达式"},
     "path": {**_PATH, "description": "只在这个子目录下搜，默认整个项目"}, "date_from": _DATE, "date_to": _DATE,
     "kind": {"type": "string", "enum": ["markdown", "text", "table", "other"]}, "regex": {"type": "boolean"},
     "limit": {"type": "integer", "description": "默认 40，最多 100"}, "project": _PROJECT},
    required=("pattern",), allow=_reader)
@_files
def search(args, principal):
    return workspace.grep(_scope(args, principal), args["pattern"], path=args.get("path") or ".",
                          regex=args.get("regex", False), date_from=args.get("date_from"), date_to=args.get("date_to"),
                          kind=args.get("kind"), limit=_limit(args, 40))


@op("file.read", "读项目工作区里一份文件的正文：md、txt、csv 等文本文件，以及 docx、xlsx、pptx、pdf 里的文字（没有图片；旧版 doc、xls、ppt 读不了）。"
                 "一次最多约 48,000 字，next_offset 不为空就用它续读。返回的 version 在修改这份文件时要带上。",
    {"path": _PATH, "offset": {"type": "integer", "description": "从第几个字符开始，默认 0"}, "project": _PROJECT},
    required=("path",), allow=_reader)
@_files
def read(args, principal):
    scope = _scope(args, principal)
    path = workspace.check_relative(scope, args["path"])
    page = workspace.read_text(scope, path, max(0, args.get("offset", 0)))
    return {"project": scope.project["name"], "path": path, "version": page.version, "offset": page.offset,
            "next_offset": page.next_offset, "total_chars": page.total, "text": page.text}


@op("file.history", "查 AI 改过哪些项目文件：谁、什么时候、改了什么、确认了没有、能不能撤回。"
                    "给 id 查一条（带差异），用来看提交的改动用户有没有同意。",
    {"id": _CHANGE, "path": {**_PATH, "description": "只看这份文件"},
     "limit": {"type": "integer", "description": "默认 20，最多 100"}, "project": _PROJECT}, allow=_reader)
@_files
def history(args, principal):
    if "id" in args:
        change = _change(args["id"], principal)
        scope = _history_scope(change["project"], principal)
        workspace.check_relative(scope, change["path"])
        return file_changes.describe(change, with_diff=True)
    scope = _history_scope(args["project"], principal)
    path = workspace.check_relative(scope, args["path"]) if args.get("path") else ""
    limit = _limit(args, 20)
    rows = db.list_file_changes(project=scope.project["name"], path=path, limit=max(limit * 4, 200))
    visible = [row for row in rows if not workspace.is_excluded(row["path"], scope.excludes)][:limit]
    return {"project": scope.project["name"], "items": [file_changes.describe(row) for row in visible]}


# ── 写（项目打开了写入才列出，见 file_changes.write_scope）─────────────────────────

def _change(change_id: int, principal) -> dict:
    change = db.get_file_change(change_id)
    if not change or not access.can_use_project(principal.user, change["project"]):
        raise OpError("not_found", f"找不到你能看的改动 {file_changes.ref(change_id)}。")
    return change


_MESSAGES = {"pending": "已提交，等用户在飞书或网页端的确认卡上点「同意写入」；现在文件还没变。"
                        "请告诉用户去确认，之后可用 file_history 查结果。",
             "applied": "已写入。需要时可用 file_restore 撤回。"}


def _done(change: dict) -> dict:
    out = file_changes.describe(change, with_diff=True)
    if change["status"] == "failed":
        raise OpError("conflict", f"{out['id']} 没有写入：{change['error']}", "重新读取文件，基于最新内容再改。")
    return {**out, "ref": f"{out['id']} {change['path']}", "message": change["error"] or _MESSAGES.get(change["status"], "")}


@op("file.write", "在项目工作区新建一份文本文件，或整份覆盖已有的文本文件（要带 version）。只改几处时用 file_edit。"
                  "视项目设置，可能要用户确认后才真正写入，看返回的 status。",
    {"path": _PATH, "content": {"type": "string", "maxLength": file_changes.MAX_BYTES, "description": "完整正文，最大 2MB"},
     "version": {"type": "string", "description": "覆盖已有文件时必填：" + _VERSION + "。新建时不填"},
     "reason": _REASON, "project": _PROJECT},
    required=("path", "content"), mode="action", allow=_writer)
@_files
def write(args, principal):
    return _done(file_changes.write(principal.user, args["project"], args["path"], args["content"],
                                    version=args.get("version", ""), reason=args.get("reason", ""), via=principal.via))


@op("file.edit", "修改项目工作区里一份文本文件的几处文字，其余一字不动。每处给出原文 before（在文件里只出现一次）和改后的 after。"
                 "视项目设置，可能要用户确认后才真正写入，看返回的 status。",
    {"path": _PATH, "version": {"type": "string", "description": _VERSION},
     "edits": {"type": "array", "maxItems": 50, "description": "按顺序执行的修改",
               "items": {"type": "object", "properties": {"before": {"type": "string"}, "after": {"type": "string"}},
                         "required": ["before", "after"]}},
     "reason": _REASON, "project": _PROJECT},
    required=("path", "version", "edits"), mode="action", allow=_writer)
@_files
def edit(args, principal):
    return _done(file_changes.edit(principal.user, args["project"], args["path"], args["edits"],
                                   version=args["version"], reason=args.get("reason", ""), via=principal.via))


@op("file.delete", "把项目工作区里的一个文件（任何格式）移到回收目录，不是真删，可用 file_restore 拿回来；目录不能删。"
                   "视项目设置，可能要用户确认后才执行，看返回的 status。",
    {"path": _PATH, "version": {"type": "string", "description": "可选。" + _VERSION}, "reason": _REASON,
     "project": _PROJECT},
    required=("path",), mode="action", allow=_writer)
@_files
def delete(args, principal):
    return _done(file_changes.delete(principal.user, args["project"], args["path"], version=args.get("version", ""),
                                     reason=args.get("reason", ""), via=principal.via))


@op("file.restore", "撤回一次已写入的文件改动：改回原内容、把新建的文件移到回收目录，或从回收目录拿回来。"
                    "文件后来又被改过就不撤。编号用 file_history 查。",
    {"id": _CHANGE, "reason": _REASON}, required=("id",), mode="action", allow=_writer)
@_files
def restore(args, principal):
    return _done(file_changes.undo(principal.user, _change(args["id"], principal), reason=args.get("reason", ""),
                                   via=principal.via))


def _decide(args, principal, approve):
    change = file_changes.decide(principal.user, _change(args["id"], principal), approve)
    return {**file_changes.describe(change), "ref": f"{file_changes.ref(change['id'])} {change['path']}"}


@op("file.approve", "同意一条等确认的文件改动并写入。只能由人在确认卡、网页或命令里点。",
    {"id": _CHANGE}, required=("id",), mode="action", allow=_decider, model=False)
@_files
def approve(args, principal):
    return _decide(args, principal, True)


@op("file.reject", "拒绝一条等确认的文件改动。只能由人在确认卡、网页或命令里点。",
    {"id": _CHANGE}, required=("id",), mode="action", allow=_decider, model=False)
@_files
def reject(args, principal):
    return _decide(args, principal, False)
