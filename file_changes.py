"""项目文件的改动：每一次新建、修改、删除、恢复都是 file_changes 表里的一条记录（编号 W12）。

一条改动从提出到落盘只有一条路：submit（核对权限、版本，算差异，记下来）→ 写入（_apply）。
项目的 write_mode（workspace.WRITE_MODES）只决定中间要不要等人：

* ``confirm``：先发确认卡给提出改动的人（飞书或网页），点「同意写入」才写；
* ``direct``：记下后马上写。

PM 助理自己在对话里提出的改动（via="agent"）不看方式，一律等人确认。

写入时按当时的权限、绑定、排除规则和文件版本重新核对；文件被改过就不写，记为失败。
改前内容留作备份（KEEP_DAYS），撤回也是一条新的改动，同样核对版本。真正动文件的只有 workspace_write.py。
"""
from __future__ import annotations

import difflib
import logging
import threading
import zlib

import access
import background
import db
import notify
import settings
import views
import workspace
import workspace_write
from workspace import WorkspaceError

log = logging.getLogger(__name__)

KEEP_DAYS = settings.define(
    "file_change_keep_days", group="资料与收件", label="项目文件改动的备份保留", kind="int", default=90,
    minimum=7, maximum=3650, unit="天",
    description="AI 改动项目文件前的内容保留多久，期内可以撤回。改动记录本身一直保留；移到回收目录的文件不自动清理。")
PENDING_DAYS = 7
MAX_BYTES = 2 * 1024 * 1024
DIFF_CHARS, DIFF_SHOWN = 200_000, 20_000     # 存多少、给 AI 看多少
CARD_BYTES = 27000                           # 飞书单卡约 30 KB 上限（同 bootstrap_cards.py）
TOAST_CHARS = 200

ACTIONS = {"create": "新建", "write": "修改", "delete": "移到回收目录", "restore": "从回收目录恢复"}
STATUSES = {"pending": "等确认", "applying": "写入中", "applied": "已写入", "rejected": "已拒绝",
            "expired": "已过期", "failed": "没有写入"}
_TONES = {"pending": "blue", "applying": "wathet", "applied": "green", "failed": "red"}
_lock = threading.Lock()        # 业务只有一个进程；同一时刻只写一个文件


def ref(change_id) -> str:
    return f"W{change_id}"


# ── 权限和范围 ──────────────────────────────────────────────────

def write_scope(user: dict, project: str) -> workspace.Scope:
    """能写才返回：人能用这个项目、模型可读、write_mode 打开、目录有可写挂载。"""
    scope = workspace.scope_for(user, project, for_model=True)
    if scope.write_mode == "off":
        raise WorkspaceError(f"{scope.project['name']} 没有开放改动项目文件。", code="write_off",
                             hint="管理员可在后台「配置 → 项目工作区」打开，或私聊发送 /workspace write 项目 confirm。")
    workspace_write.writable_root(scope.directory)
    return scope


def writable_projects(names) -> list[str]:
    """这些项目里哪些模型可读、又打开了写入，按给的顺序。挂载等到提交时由 write_scope 核对。"""
    saved = workspace.bindings()
    opened = {project_id for project_id, binding in saved.items() if binding["write_mode"] != "off"}
    return [name for name in workspace.file_projects(names, saved) if db.get_project_by_name(name)["id"] in opened]


def can_write_anywhere(user: dict) -> bool:
    """有没有一个项目打开了写入（没有就不给 AI 列出写工具）。"""
    return access.is_active_staff(user) and bool(writable_projects(
        project["name"] for project in db.list_projects() if access.can_use_project(user, project["name"])))


# ── 内容 ────────────────────────────────────────────────────────

def _current(scope, path) -> bytes | None:
    try:
        return workspace.read_bytes(scope, path)
    except WorkspaceError as exc:
        if exc.code == "not_found":
            return None
        raise


def _file_info(scope, path):
    with workspace.open_checked(scope.root, path) as (_, info):
        return info


def _encode(text: str, original: bytes | None) -> bytes:
    """新文件用 UTF-8；改已有文件时沿用原来的编码（含 BOM）。"""
    if original is None:
        return text.encode("utf-8")
    _, encoding = workspace.decode_with_encoding(original)
    bom = b""
    if encoding in ("utf-16", "utf-32"):
        width = 2 if encoding == "utf-16" else 4
        bom = original[:width]
        encoding += "-le" if bom[:1] == b"\xff" else "-be"
    try:
        return bom + text.encode(encoding)
    except UnicodeEncodeError as exc:
        raise WorkspaceError(f"原文件是 {encoding} 编码，写不进字符「{text[exc.start]}」。", code="invalid_argument",
                             hint="换掉这个字符，或请用户先把文件另存为 UTF-8。") from exc


def _newlines_like(text: str, original: str) -> str:
    """换行写法跟原文件走（Windows 上存的文件是 \\r\\n）。"""
    text = text.replace("\r\n", "\n")
    return text.replace("\n", "\r\n") if "\r\n" in original else text


def replace_once(text: str, before: str, after: str) -> str:
    """把 before 换成 after；before 必须在正文里恰好出现一次。换行写法不同不算不同。"""
    if not isinstance(before, str) or not before or not isinstance(after, str) or before == after:
        raise WorkspaceError("请指定不同的原文和拟改文字。", code="invalid_argument")
    if before not in text:
        before = _newlines_like(before, text)
    after = _newlines_like(after, text)
    count = text.count(before)
    if count != 1:
        raise WorkspaceError(f"原文须在文件中唯一命中，现在命中 {count} 处：「{before.strip()[:40]}」。",
                             code="invalid_argument",
                             hint="先读取文件找到原句，before 取足够长的唯一片段，一字不差。")
    return text.replace(before, after, 1)


def diff(path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                 fromfile=path, tofile=path, n=2)
    return "".join(line if line.endswith("\n") else line + "\n" for line in lines)


def _pack(data: bytes | None) -> bytes | None:
    return None if data is None else zlib.compress(data)


def _unpack(data: bytes | None) -> bytes | None:
    return None if data is None else zlib.decompress(data)


# ── 提出 ────────────────────────────────────────────────────────

def _checked_text(path: str, text: str) -> None:
    workspace.check_text_kind(path)
    if workspace.has_control(text):
        raise WorkspaceError("内容里有不可见的控制字符，不能写入文本文件。", code="invalid_argument")


def write(user: dict, project: str, path: str, content: str, *, version: str = "", reason: str = "",
          via: str = "") -> dict:
    """写入整份内容：不带 version 是新建，带 version 是覆盖那个版本。"""
    scope = write_scope(user, project)
    path = workspace.check_relative(scope, path)
    _checked_text(path, content)
    current = _current(scope, path)
    if current is None and version:
        raise WorkspaceError(f"{path} 不存在，不能按版本覆盖。", code="not_found", hint="要新建就不要传 version。")
    if current is not None and not version:
        raise WorkspaceError(f"{path} 已经存在，没有写入。", code="conflict",
                             hint="要覆盖就先读取它，把返回的 version 一起传；只改几处用局部修改。")
    if current is not None:
        content = _newlines_like(content, workspace.decode_text(current))
    return _submit_text(user, scope, path, current, content, version, reason, via)


def edit(user: dict, project: str, path: str, edits: list, *, version: str, reason: str = "", via: str = "") -> dict:
    """局部修改：按顺序把每处 before 换成 after。"""
    scope = write_scope(user, project)
    path = workspace.check_relative(scope, path)
    current = _current(scope, path)
    if current is None:
        raise WorkspaceError(f"{path} 不存在。", code="not_found", hint="先按文件名查找实际路径。")
    _same_version(current, version)
    text = workspace.decode_text(current)
    for item in edits:
        if not isinstance(item, dict):
            raise WorkspaceError("edits 的每一项应为 {before, after}。", code="invalid_argument")
        text = replace_once(text, item.get("before"), item.get("after"))
    _checked_text(path, text)
    return _submit_text(user, scope, path, current, text, version, reason, via)


def _same_version(current: bytes, version: str) -> None:
    if workspace.content_version(current) != version.strip():
        raise workspace_write.conflict("文件在你读取之后被改过")


def _submit_text(user, scope, path, current, text, version, reason, via) -> dict:
    if current is not None:
        _same_version(current, version)
    data = _encode(text, current)
    if len(data) > MAX_BYTES:
        raise WorkspaceError("内容超过 2MB，不能写入。", code="too_large")
    if data == current:
        raise WorkspaceError("内容和原文件一样，没有要改的。", code="invalid_argument")
    old = "" if current is None else workspace.decode_text(current)
    return _submit(user, scope, path, "create" if current is None else "write", reason=reason, via=via,
                   before_version="" if current is None else workspace.content_version(current),
                   after_version=workspace.content_version(data), before_data=_pack(current), after_data=_pack(data),
                   diff=diff(path, old, workspace.decode_text(data))[:DIFF_CHARS])


def delete(user: dict, project: str, path: str, *, version: str = "", reason: str = "", via: str = "",
           restores: int | None = None) -> dict:
    """移到回收目录（workspace_write.RECYCLE）。任何格式的文件都行，目录不行。"""
    scope = write_scope(user, project)
    path = workspace.check_relative(scope, path)
    info = _file_info(scope, path)
    if version:
        _same_version(workspace.read_bytes(scope, path), version)
    return _submit(user, scope, path, "delete", reason=reason, via=via, restores=restores,
                   before_version=workspace_write.stat_version(info))


def undo(user: dict, change: dict, *, reason: str = "", via: str = "") -> dict:
    """撤回一条已写入的改动：改回原内容、删掉新建的文件、或从回收目录拿回来。文件后来又被改过就不撤。"""
    label = ref(change["id"])
    if change["status"] != "applied":
        raise WorkspaceError(f"{label} {STATUSES[change['status']]}，没有可撤回的内容。", code="conflict")
    scope = write_scope(user, change["project"])
    if scope.directory != change["directory"]:
        raise WorkspaceError("项目绑定的目录换过了，不能撤回以前目录里的改动。", code="conflict")
    path, reason = change["path"], reason or f"撤回 {label}"
    if change["action"] == "delete":
        workspace.check_relative(scope, path)
        if _exists(scope, path):
            raise WorkspaceError(f"{path} 现在又有同名文件，没有恢复。", code="conflict")
        if not _exists(scope, _recycled(change["id"], path)):
            raise WorkspaceError(f"{label} 在回收目录里的原件已经不在了，不能恢复。", code="not_found")
        return _submit(user, scope, path, "restore", reason=reason, via=via, restores=change["id"])
    if change["action"] == "restore":
        path = workspace.check_relative(scope, path)
        info = _file_info(scope, path)
        if not change["after_version"] or workspace_write.stat_version(info) != change["after_version"]:
            raise workspace_write.conflict("文件在恢复之后被改过")
        return delete(user, change["project"], path, reason=reason, via=via, restores=change["id"])
    if change["action"] == "create":
        return delete(user, change["project"], path, version=change["after_version"], reason=reason, via=via,
                      restores=change["id"])
    original = _unpack(db.get_file_change(change["id"], data=True)["before_data"])
    if original is None:
        raise WorkspaceError(f"{label} 的备份已过保留期，不能撤回。", code="not_found")
    path = workspace.check_relative(scope, path)
    current = _current(scope, path)
    if current is None:
        raise WorkspaceError(f"{path} 已经不在了，没有恢复。", code="not_found")
    _same_version(current, change["after_version"])
    return _submit(user, scope, path, "write", reason=reason, via=via, restores=change["id"],
                   before_version=workspace.content_version(current),
                   after_version=workspace.content_version(original),
                   before_data=_pack(current), after_data=_pack(original),
                   diff=diff(path, workspace.decode_text(current), workspace.decode_text(original))[:DIFF_CHARS])


def _exists(scope, path) -> bool:
    try:
        _file_info(scope, path)
    except WorkspaceError as exc:
        if exc.code == "not_found":
            return False
        raise
    return True


def _submit(user, scope, path, action, *, via, **fields) -> dict:
    """记下改动；按项目的方式等确认或马上写。人在卡片、命令、后台里自己做的，这一下就是确认；
    PM 助理在对话里提出的（agent）总要确认。"""
    confirm = via == "agent" or (scope.write_mode == "confirm" and via not in ("card", "command", "web"))
    fields["reason"] = " ".join((fields.get("reason") or "").split())[:200]
    change_id = db.add_file_change(project=scope.project["name"], directory=scope.directory, path=path, action=action,
                                   status="pending", requested_by=user["open_id"], via=via, mode=scope.write_mode,
                                   **fields)
    if not confirm:
        return _apply(change_id, user)
    change = db.get_file_change(change_id)
    background.spawn(notify.push(user["open_id"], card(change), kind="files", project=change["project"]),
                     name=f"file change {change_id}")
    return change


# ── 决定和写入 ──────────────────────────────────────────────────

def decide(user: dict, change: dict, approve: bool) -> dict:
    """同意或拒绝一条等确认的改动。已处理过的原样返回现在的状态（重复点击、两人先后点）。"""
    if not approve:
        db.move_file_change(change["id"], "pending", "rejected", decided_by=user["open_id"])
        return db.get_file_change(change["id"])
    return _apply(change["id"], user)


def _apply(change_id: int, user: dict) -> dict:
    with _lock:
        if not db.move_file_change(change_id, "pending", "applying", decided_by=user["open_id"]):
            return db.get_file_change(change_id)
        change = db.get_file_change(change_id, data=True)
        try:
            warning, version = _perform(change, user)
        except WorkspaceError as exc:
            db.move_file_change(change_id, "applying", "failed", error=str(exc))
        except Exception as exc:
            log.exception("file change %s failed", change_id)
            _settle(change, f"写入时出错（{type(exc).__name__}）")
        else:
            db.move_file_change(change_id, "applying", "applied", error=warning, after_version=version)
    return db.get_file_change(change_id)


def _recycled(change_id: int, path: str) -> str:
    return f"{workspace_write.RECYCLE}/{ref(change_id)}/{path}"


def _perform(change: dict, user: dict) -> tuple[str, str]:
    """真正写入；返回 (要提醒的话, 写后补充记录的 after_version)。没写成就抛 WorkspaceError。"""
    scope = write_scope(user, change["project"])          # 按现在的权限、绑定和排除规则重新核对
    if scope.directory != change["directory"]:
        raise WorkspaceError("项目绑定的目录换过了，没有写入。", code="conflict")
    path = workspace.check_relative(scope, change["path"])
    root = workspace_write.writable_root(scope.directory)
    if change["action"] == "delete":
        workspace_write.move(root, path, _recycled(change["id"], path), base=change["before_version"])
        return "", ""
    if change["action"] == "restore":
        workspace_write.move(root, _recycled(change["restores"], path), path, base="")
        return "", workspace_write.stat_version(_file_info(scope, path))
    workspace_write.put(root, path, _unpack(change["after_data"]), base=change["before_version"],
                        tag=ref(change["id"]))
    found = _current(scope, path)                     # 写后从只读挂载再读一遍，和批准的内容比对
    if found is None or workspace.content_version(found) != change["after_version"]:
        return "已写入，但随后读回的内容和要写的不一样，可能同时有别的程序在保存，请打开文件核对", ""
    return "", ""


def _landed(change: dict) -> bool:
    """写入中断后，看文件现在的样子判断那一下写成了没有。"""
    root = workspace.NAS_FILESYSTEM / change["directory"].lstrip("/")
    path = root / change["path"]
    if change["action"] in ("create", "write"):
        try:
            return workspace.content_version(path.read_bytes()) == change["after_version"]
        except OSError:
            return False
    if change["action"] == "restore":
        return path.is_file() and not (root / _recycled(change["restores"], change["path"])).exists()
    return (root / _recycled(change["id"], change["path"])).is_file()


def _settle(change: dict, reason: str) -> None:
    if change["action"] in ("create", "write"):
        workspace_write.discard_temp(change["directory"], change["path"], ref(change["id"]))
    done = _landed(change)
    version = ""
    if done and change["action"] == "restore":
        try:
            path = workspace.NAS_FILESYSTEM / change["directory"].lstrip("/") / change["path"]
            version = workspace_write.stat_version(path.lstat())
        except OSError:
            version = ""
    db.move_file_change(change["id"], "applying", "applied" if done else "failed",
                        error="" if done else f"{reason}，文件没有变", after_version=version)


def recover() -> None:
    """服务启动时：上次停在写入中间的改动，按文件实际的样子记为已写入或没有写入。"""
    with _lock:
        for change in db.list_file_changes(status="applying", limit=1000):
            _settle(change, "写入时服务中断")


def prune() -> None:
    db.prune_file_changes(PENDING_DAYS, KEEP_DAYS.get())


# ── 展示 ────────────────────────────────────────────────────────

def describe(change: dict, *, with_diff: bool = False) -> dict:
    """给 AI 和命令看的一条改动。"""
    people = {key: (db.get_user(change[key]) or {}).get("name") or change[key]
              for key in ("requested_by", "decided_by") if change[key]}
    out = {"id": ref(change["id"]), "project": change["project"], "path": change["path"],
           "action": change["action"], "action_name": ACTIONS[change["action"]],
           "status": change["status"], "status_name": STATUSES[change["status"]], **people,
           "created_at": change["created_at"], "finished_at": change["finished_at"]}
    for key in ("reason", "error"):
        if change[key]:
            out[key] = change[key]
    if change["restores"]:
        out["restores"] = ref(change["restores"])
    if change["status"] == "applied" and change["action"] in ("create", "write"):
        out["version"] = change["after_version"]
    out["can_restore"] = change["status"] == "applied" and (change["action"] != "write" or bool(change["has_backup"]))
    if with_diff:
        out["diff"] = change["diff"][:DIFF_SHOWN]
        if len(change["diff"]) > DIFF_SHOWN:
            out["diff_truncated"] = True
    return out


def _build_card(change: dict, shown: str, cut: int) -> dict:
    status, number = change["status"], change["id"]
    asker = (db.get_user(change["requested_by"]) or {}).get("name") or "未知"
    lines = [f"**{ACTIONS[change['action']]}** `{change['path']}`"]
    if change["reason"]:
        lines.append(f"说明：{change['reason']}")
    source = {"mcp": f"由{asker}的 AI 客户端提出", "agent": f"PM 助理按{asker}的对话提出"}.get(change["via"], f"由{asker}提出")
    lines.append(f"{ref(number)} · {source} · {change['created_at'][:16]}")
    if status == "pending":
        lines.append("还没有写入，原文件没动。")
    elif change["error"]:
        lines.append(f"⚠️ {change['error']}")
    note = views.text(f"⚠️ 差异太长，卡上没显示完（还有约 {cut} 字）。同意前建议让 AI 分几次改。") if cut else None
    buttons = None
    if status == "pending":
        buttons = views.actions([views.button("同意写入", {"action": "file_change_approve", "id": number}, "primary"),
                                 views.button("拒绝", {"action": "file_change_reject", "id": number}, "danger")])
    elif describe(change)["can_restore"]:
        buttons = views.actions([views.button("撤回这次改动", {"action": "file_change_undo", "id": number})])
    return views.card(f"📝 项目文件 · {change['project']}（{STATUSES[status]}）",
                      [views.text("\n".join(lines)), views.code(shown), note, views.divider(), buttons],
                      tone=_TONES.get(status, "grey"))


def card(change: dict) -> dict:
    """确认卡，按改动现在的状态画。按钮只带编号；差异按飞书单卡字节上限尽量多显。"""
    import feishu

    full = change["diff"]
    view = _build_card(change, full, 0)
    if not full or feishu.card_bytes(feishu.render(view)) <= CARD_BYTES:
        return view
    lo, hi = 0, min(len(full), CARD_BYTES)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if feishu.card_bytes(feishu.render(_build_card(change, full[:mid], len(full) - mid))) <= CARD_BYTES:
            lo = mid
        else:
            hi = mid - 1
    return _build_card(change, full[:lo], len(full) - lo)


def handle_card(value: dict, actor: str) -> dict:
    """卡片按钮（飞书和网页共用）：同意、拒绝、撤回，都走操作层，权限和审计在那里。"""
    import ops

    operation = {"file_change_approve": "file.approve", "file_change_reject": "file.reject",
                 "file_change_undo": "file.restore"}.get(value.get("action"))
    try:
        if operation is None:
            raise ops.OpError("invalid_argument", "这个按钮已失效")
        result = ops.call(operation, {"id": value.get("id")}, ops.Principal(db.get_user(actor) or {}, "card"))
    except ops.OpError as exc:
        return {"toast": {"type": "error", "content": exc.message[:TOAST_CHARS]}}
    change = db.get_file_change(int(result["id"][1:]))
    good = change["status"] in ("applied", "rejected")
    toast = f"{result['id']} {STATUSES[change['status']]}" + (f"：{change['error']}" if change["error"] else "")
    return {"toast": {"type": "success" if good else "error", "content": toast[:TOAST_CHARS]},
            "card": {"type": "raw", "data": card(change)}}


def command(user: dict, project: str, argument: str) -> str | dict:
    """/workspace changes 项目 [W12]：最近的改动，或一条改动的卡片（可同意、拒绝、撤回）。"""
    name = workspace.project_for(user, project)["name"]
    if argument:
        number = argument.strip().lstrip("Ww#")
        change = db.get_file_change(int(number)) if number.isdigit() else None
        if not change or change["project"] != name:
            raise WorkspaceError(f"{name} 没有改动 {argument.strip()}。", code="not_found")
        return card(change)
    rows = db.list_file_changes(project=name, limit=20)
    if not rows:
        return f"{name} 还没有 AI 改动项目文件的记录。"
    lines = [f"{name} 最近的文件改动（看详情或撤回：/workspace changes {name} W编号）"]
    lines += [f"- {ref(c['id'])} {c['created_at'][5:16]} {ACTIONS[c['action']]} {c['path']}（{STATUSES[c['status']]}）"
              for c in rows]
    return "\n".join(lines)
