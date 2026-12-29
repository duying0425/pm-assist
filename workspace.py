"""Project-scoped NAS reads shared by the Feishu commands, the agent tools and the administration UI.

One project has one effective configuration in `project_workspaces`: the bound NAS directory,
whether the model may receive file names and text (`model_read`) and the sensitive exclusion
patterns (`excludes`). `roots.json` only lists the NAS roots an administrator may bind.
Every read goes through `check_relative` (path safety, hidden/system names, exclusions) and
`open_checked` (no links, regular file, descriptor still points at the checked path).

Reads only ever use the read-only mount. Changing files is a separate path (workspace_write.py, file_changes.py):
it needs `write_mode` of the binding (off by default) and a second, writable mount of that project's directory.
"""
import codecs
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from fnmatch import fnmatchcase
import hashlib
import heapq
import io
import json
import marks
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import time

import access
import db
import office
import settings


MODEL_READ_DEFAULT = settings.define(
    "workspace_model_read_default", group="资料与收件", label="新绑定的工作区允许模型读取", kind="bool",
    default=True, description="只影响之后新绑定的项目（2026-11-30 起默认允许）；已绑定的项目在工作区表格或用 "
                              "/workspace model 项目 on|off 单独修改。")
CATALOG = Path("/etc/pm-assist-workspaces/roots.json")
NAS_FILESYSTEM = Path("/")
NODE = "nas"
SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
LOCAL_EXCERPT = "【项目文件本地摘录】"
LOCAL_NAMES = "【项目目录检索】"
FILE_SOURCE = marks.FILE_SOURCE
PAGE_CHARS = 3000
MODEL_CHARS = 48000
TEXT_BYTES = 20 * 1024 * 1024
SEARCH_ENTRIES = 50000
SEARCH_SECONDS = 8
GREP_SECONDS = 10
GREP_BYTES = 64 * 1024 * 1024
GREP_FILE_BYTES = 5 * 1024 * 1024
DISPLAY_LIMIT = 40
# Sensitive folders are excluded for users and the model alike, before any file system access.
DEFAULT_EXCLUDES = ("personal", "私人", "个人", "私人录音", "个人聊天")
_WORKSPACE_HELP = (
    "**项目工作区（私聊）**\n\n"
    "- `/workspace` 查看可访问的项目工作区，`/workspace help` 查看用法\n"
    "- `/workspace status 项目` 查看工作区配置和目录状态\n"
    "- `/workspace ls 项目 [相对目录]` 列出目录内容，默认从项目根目录开始\n"
    "- `/workspace find 项目 关键词` 按文件名或目录名查找\n"
    "- `/workspace read 项目 [--page 页码] 相对路径` 分页读取文本文件\n"
    "- `/workspace fields 项目` 查看台账字段及含义\n"
    "- `/workspace todo 项目 待办ID` 查看指定待办\n"
    "- `/workspace changes 项目 [W编号]` 查看 AI 改过的文件；带编号可确认、拒绝或撤回\n\n"
    "**后台文件任务（私聊）**\n\n"
    "- `/workspace task 项目 文件相对路径 | 问题` 后台处理一份文件\n"
    "- `/workspace compare 项目 文件一 | 文件二 | 问题` 后台对照两份文件，可在问题前加 `| 文件三`\n"
    "- `/workspace jobs 项目` 查看本会话的任务\n"
    "- `/workspace result 项目 任务ID` 查看任务状态或结果\n"
    "- `/workspace cancel 项目 任务ID` 取消排队中或执行中的任务"
)
_WORKSPACE_ADMIN_HELP = (
    "**工作区配置（管理员，私聊）**\n\n"
    "- `/workspace bind 项目 NAS绝对路径` 绑定项目工作区\n"
    "- `/workspace unbind 项目` 解除工作区绑定并清除该项目的后台文件任务\n"
    "- `/workspace model 项目 on|off` 开关模型读取项目文件的权限\n"
    "- `/workspace write 项目 off|confirm|direct` AI 能不能改项目文件：关闭、逐次确认、直接写入（直接写入只对外部 AI 有效，对话里总要确认）\n"
    "- `/workspace exclude 项目` 查看敏感排除规则\n"
    "- `/workspace exclude 项目 add|remove 模式` 添加或移除排除规则"
)
FIELD_LABELS = {
    "id": "记录编号", "name": "项目名称", "description": "项目说明", "active": "启用状态",
    "title": "标题", "body": "正文", "status": "业务状态", "owner": "负责人",
    "priority": "优先级", "due_date": "截止日期", "type": "类别", "dimension": "维度",
    "project": "所属项目", "updated_at": "更新时间",
}
_KINDS = {
    ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".log": "text", ".json": "text",
    ".yaml": "text", ".yml": "text", ".xml": "text", ".html": "text", ".htm": "text", ".srt": "text",
    ".csv": "table", ".tsv": "table", ".pdf": "pdf", ".doc": "word", ".docx": "word",
    ".xls": "sheet", ".xlsx": "sheet", ".ppt": "slides", ".pptx": "slides",
    ".wav": "audio", ".mp3": "audio", ".m4a": "audio", ".aac": "audio", ".amr": "audio",
    ".mp4": "video", ".mov": "video", ".png": "image", ".jpg": "image", ".jpeg": "image",
    ".gif": "image", ".zip": "archive", ".7z": "archive", ".rar": "archive",
}
TEXT_KINDS = {"markdown", "text", "table"}
# AI（对话和 MCP）改项目文件的方式，按项目由管理员设（/workspace write）；默认关闭
WRITE_MODES = {"off": "不能改", "confirm": "逐次确认后写入", "direct": "直接写入"}
ADMIN_WRITE_MODES = ("off", "confirm")     # 后台只提供这两种（2026-12-25 定：改文件要审批，direct 不启用）
MAX_EXCLUDES = 50
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1f]")
_DATE8 = re.compile(r"(?<!\d)(20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)")
_DATE4 = re.compile(r"(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])")


class WorkspaceError(ValueError):
    """A refusal or failure with a readable reason; `hint` tells the caller how to proceed."""

    def __init__(self, message, *, code="workspace", hint=""):
        super().__init__(message)
        self.code = code
        self.hint = hint


@dataclass(frozen=True)
class DocumentPage:
    text: str
    next_offset: int | None
    identity: tuple
    total: int = 0
    offset: int = 0
    version: str = ""        # content_version of the whole file; an edit must name the version it is based on


@dataclass(frozen=True)
class Scope:
    project: dict
    directory: str
    root: Path
    model_read: bool
    excludes: tuple
    updated_at: str
    owner: str = ""          # open_id of the materials' author (温故知新 2), "" = not set
    absorb_skips: tuple = ()  # patterns kept out of absorption; still readable in conversations
    write_mode: str = "off"   # WRITE_MODES


def safe_relative(value, *, directory=False):
    if directory and value == ".":
        return value
    if not isinstance(value, str) or not value or len(value) > 768:
        raise WorkspaceError("请输入有效的项目相对路径。", code="invalid_path")
    if any(ord(ch) < 32 for ch in value) or "\\" in value or ":" in value:
        raise WorkspaceError("路径超出允许范围。", code="outside_project",
                             hint="使用 find_files 或 list_directory 返回的项目相对路径。")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise WorkspaceError("路径超出允许范围。", code="outside_project",
                             hint="使用 find_files 或 list_directory 返回的项目相对路径，不要用 .. 或绝对路径。")
    return value


def nas_path(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        raise WorkspaceError("请输入 NAS 上的绝对目录路径。")
    parts = value.rstrip("/")[1:]
    if not parts:
        raise WorkspaceError("请选择已开放的项目目录。")
    safe_relative(parts)
    return "/" + parts


def catalog():
    """The NAS roots an administrator may bind. Older files list Markdown samples per root; those lists are ignored."""
    if not CATALOG.exists():
        return {}
    try:
        data = json.loads(CATALOG.read_text(encoding="utf-8"))
        roots = data.get("roots", data) if isinstance(data, dict) else data
        if isinstance(roots, list):
            roots = {root: [] for root in roots}
        if not isinstance(roots, dict):
            raise ValueError
        for path in roots:
            if nas_path(path) != path:
                raise ValueError
        return roots
    except (ValueError, OSError, AttributeError) as exc:
        raise WorkspaceError("工作区目录配置无法读取或格式无效。") from exc


def mounts():
    """(mount point, mount options) of this process, in mount order."""
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        yield re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4]), fields[5].split(",")


def mount_state(directory):
    root = NAS_FILESYSTEM / directory.lstrip("/")
    try:
        for mount, options in mounts():
            if mount == str(root):
                if "ro" not in options:
                    return "挂载并非只读"
                return "可读" if os.access(root, os.R_OK | os.X_OK) else "权限不足"
    except OSError:
        return "无法验证挂载"
    return "未挂载"


def locate(directory, roots):
    directory = nas_path(directory)
    parents = (root for root in roots if directory == root or directory.startswith(root + "/"))
    root = max(parents, key=len, default=None)
    if not root:
        raise WorkspaceError("所选路径超出 NAS 已开放的只读目录。发送 /workspace 可查看范围。")
    return root, directory[len(root):].lstrip("/")


def directory_state(directory, root):
    state = mount_state(root)
    if state != "可读":
        return state
    path = NAS_FILESYSTEM / directory.lstrip("/")
    try:
        if path.resolve(strict=True) != path or not path.is_dir():
            return "目录不存在或含有链接"
        if not os.access(path, os.R_OK | os.X_OK):
            return "权限不足"
    except (OSError, RuntimeError):
        return "目录不可访问"
    return "可读"


def open_directory(path):
    """Descriptor of a directory whose real location is exactly `path`; the caller closes it."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if os.readlink(f"/proc/self/fd/{fd}") != str(path):
        os.close(fd)
        raise WorkspaceError("目录位置已变化，请刷新。", code="outside_project")
    return fd


@contextmanager
def directory_entries(path):
    fd = None
    try:
        if path.resolve(strict=True) != path:
            raise WorkspaceError("目录位置已变化或含有链接。", code="outside_project")
        if os.scandir in os.supports_fd:
            fd = open_directory(path)
        with os.scandir(fd if fd is not None else path) as entries:
            yield entries
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError("无法列出所选目录。", code="not_found",
                             hint="目录可能不存在。先用 list_directory 查看上级目录。") from exc
    finally:
        if fd is not None:
            os.close(fd)


def browse(directory=None):
    roots = catalog()
    if not directory:
        return {"path": "", "parent": None, "directories": sorted(roots)}
    directory = nas_path(directory)
    root, relative = locate(directory, roots)
    state = directory_state(directory, root)
    if state != "可读":
        raise WorkspaceError(f"所选目录当前{state}。")
    with directory_entries(NAS_FILESYSTEM / directory[1:]) as entries:
        children = sorted(directory + "/" + e.name for e in entries
                          if e.is_dir(follow_symlinks=False) and visible_name(e.name))
    return {"path": directory, "parent": str(PurePosixPath(directory).parent) if relative else "",
            "directories": children}


def actor(open_id):
    user = db.get_user(open_id) or {}
    if not access.is_active_staff(user):
        raise WorkspaceError("仅已启用的项目经理和管理员可访问工作区。", code="no_permission")
    return user


def project_for(user, name):
    try:
        return access.check_project(user, name or user.get("project", ""), scope_first=True)
    except access.ProjectAccessError as exc:
        if exc.reason == "invalid_argument":
            raise WorkspaceError("请指定项目名称。", code=exc.reason, hint="传入 project 参数。") from exc
        message = "无权访问该项目。" if exc.reason == "no_permission" else "项目不存在或已停用。"
        raise WorkspaceError(message, code=exc.reason) from exc


# ── 项目配置 ────────────────────────────────────────────────────

def _legacy_model_paths():
    """v1.7 `name-search.json`: only `selected_summary` allowed the model to read project files."""
    try:
        config = json.loads(CATALOG.with_name("name-search.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(config, dict):
        return {}
    return {name: entry["path"] for name, entry in config.items()
            if isinstance(entry, dict) and entry.get("access") == "selected_summary"
            and isinstance(entry.get("path"), str)}


def _legacy_aliases():
    try:
        return json.loads(CATALOG.with_name("legacy-paths.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _migrate_model_read(conn, rows):
    """Idempotent: rows written before v1.8.0 keep the model access they had."""
    approved = _legacy_model_paths()
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM projects")}
    aliases = _legacy_aliases()
    for row in rows:
        if row["model_read"] is not None:
            continue
        path = row["root_alias"] if row["root_alias"].startswith("/") else aliases.get(row["root_alias"])
        allowed = approved.get(names.get(row["project_id"]))
        enabled = bool(path and allowed and (path == allowed or path.startswith(allowed.rstrip("/") + "/")))
        conn.execute("UPDATE project_workspaces SET model_read=? WHERE project_id=? AND node=? AND model_read IS NULL",
                     (int(enabled), row["project_id"], row["node"]))


def bindings():
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM project_workspaces WHERE node=?", (NODE,)).fetchall()
        if any(row["model_read"] is None for row in rows):
            _migrate_model_read(conn, rows)
            rows = conn.execute("SELECT * FROM project_workspaces WHERE node=?", (NODE,)).fetchall()
    aliases = _legacy_aliases() if any(not row["root_alias"].startswith("/") for row in rows) else {}
    result = {}
    for row in rows:
        try:
            excludes = [p for p in json.loads(row["excludes"] or "[]") if isinstance(p, str)]
        except ValueError:
            excludes = []
        try:
            skips = [p for p in json.loads(row["absorb_skips"] or "[]") if isinstance(p, str)]
        except ValueError:
            skips = []
        result[row["project_id"]] = {
            "path": row["root_alias"] if row["root_alias"].startswith("/") else aliases.get(row["root_alias"]),
            "updated_at": row["updated_at"], "model_read": bool(row["model_read"]), "excludes": excludes,
            "owner": row["owner"] or "", "absorb_skips": skips,
            "write_mode": row["write_mode"] if row["write_mode"] in WRITE_MODES else "off"}
    return result


def file_projects(names, saved=None):
    """Which of these projects have a bound directory the model may read, in the given order."""
    saved = bindings() if saved is None else saved
    found = []
    for name in names:
        project = db.get_project_by_name(name)
        binding = saved.get(project["id"]) if project and project["active"] else None
        if binding and binding["path"] and binding["model_read"]:
            found.append(project["name"])
    return found


def is_excluded(relative, patterns=()):
    """A pattern without "/" matches any path component; one with "/" matches from the project root."""
    folded = [part.casefold() for part in relative.split("/") if part and part != "."]
    path = "/".join(folded)
    for raw in (*DEFAULT_EXCLUDES, *patterns):
        rule = raw.strip().strip("/").casefold()
        if not rule:
            continue
        if "/" not in rule:
            if any(fnmatchcase(part, rule) for part in folded):
                return True
        elif fnmatchcase(path, rule) or fnmatchcase(path, rule + "/*") or path.startswith(rule + "/"):
            return True
    return False


def visible_name(name):
    return (not name.startswith(".") and name not in ("@eaDir", "@tmp", "#recycle", "#snapshot")
            and all(ch.isprintable() for ch in name))


def check_relative(scope, value, *, directory=False):
    """The single path boundary: safe syntax, no hidden/system components, not excluded."""
    if isinstance(value, str):
        # Accept what list/find return ("dir/") and the common "./x" spelling; absolute paths stay rejected.
        value = value.strip()
        while value.startswith("./"):
            value = value[2:]
        if value != "/":
            value = value.rstrip("/") or ("." if directory else value)
    relative = safe_relative(value, directory=directory)
    if relative == ".":
        return relative
    if not all(visible_name(part) for part in relative.split("/")):
        raise WorkspaceError("该路径不在项目资料范围内。", code="outside_project",
                             hint="隐藏目录和 NAS 系统目录不可访问。")
    if is_excluded(relative, scope.excludes):
        raise WorkspaceError(f"{relative} 属于项目的敏感排除范围，不能读取。", code="excluded",
                             hint="这类资料不对机器人开放，请勿重试。")
    return relative


def scope_for(user, project_name, *, for_model=False):
    return _binding_scope(project_for(user, project_name), for_model=for_model)


def service_scope(project_name):
    """The project's workspace for background absorption (温故知新 2): no user, so only projects whose
    binding allows the model to read are scanned. Viewers are checked separately with scope_for."""
    project = db.get_project_by_name(project_name)
    if not project or not project.get("active") or access.is_unbound(project_name):
        raise WorkspaceError(f"项目「{project_name}」不存在或已停用。", code="not_found")
    return _binding_scope(project, for_model=True)


def _binding_scope(project, *, for_model):
    binding = bindings().get(project["id"])
    if not binding:
        raise WorkspaceError(f"{project['name']} 尚未绑定 NAS 工作区。", code="unbound",
                             hint="可以改查台账（query_todos、query_facts）；绑定目录需管理员私聊发送 /workspace。")
    directory = binding["path"]
    if not directory:
        raise WorkspaceError("原绑定的 NAS 目录已不可用，请管理员重新选择。", code="unbound")
    if for_model and not binding["model_read"]:
        raise WorkspaceError(f"{project['name']} 未开启模型读取项目文件。", code="model_read_off",
                             hint="管理员可私聊发送 /workspace model 项目 on 开启；用户也可用 /workspace 命令自行查看。")
    published, _ = locate(directory, catalog())
    state = directory_state(directory, published)
    if state != "可读":
        raise WorkspaceError(f"项目目录当前{state}。", code="unavailable", hint="NAS 挂载异常，稍后再试或联系管理员。")
    return Scope(project, directory, NAS_FILESYSTEM / directory[1:], binding["model_read"],
                 tuple(binding["excludes"]), binding["updated_at"], binding["owner"], tuple(binding["absorb_skips"]),
                 binding["write_mode"])


def overview(user):
    roots = catalog()
    saved = bindings()
    projects = []
    for project in db.list_projects():
        if user["role"] != "super_admin" and project["name"] not in access.projects_of(user):
            continue
        binding = saved.get(project["id"], {})
        directory = binding.get("path")
        state = "旧目录不可用" if binding else "未绑定"
        if directory:
            try:
                root, _ = locate(directory, roots)
                state = directory_state(directory, root)
            except WorkspaceError:
                state = "目录未开放"
        projects.append({"id": project["id"], "name": project["name"], "path": directory, "status": state,
                         "updated_at": binding.get("updated_at", ""),
                         "model_read": binding.get("model_read", False),
                         "write_mode": binding.get("write_mode", "off"),
                         "write_problem": write_problem(directory) if directory else "",
                         "excludes": binding.get("excludes", [])})
    return {"node": NODE, "projects": projects, "default_excludes": list(DEFAULT_EXCLUDES),
            "write_modes": [{"value": mode, "label": label, "offered": mode in ADMIN_WRITE_MODES}
                            for mode, label in WRITE_MODES.items()], "roots": [
        {"path": path, "status": mount_state(path)} for path in roots if user["role"] == "super_admin"
    ]}


def set_binding(user, project_name, directory):
    if user["role"] != "super_admin":
        raise WorkspaceError("仅管理员可以修改项目工作区绑定。", code="no_permission")
    project = project_for(user, project_name)
    if directory is not None:
        directory = nas_path(directory)
        root, _ = locate(directory, catalog())
        state = directory_state(directory, root)
        if state != "可读":
            raise WorkspaceError(f"目录 {directory} 当前{state}。")
    with db.get_conn() as conn:
        if directory is None:
            conn.execute("DELETE FROM project_workspaces WHERE project_id=? AND node=?", (project["id"], NODE))
            conn.execute("DELETE FROM workspace_jobs WHERE project_id=?", (project["id"],))
            return f"{project_name} 的 NAS 工作区绑定已解除。"
        # New bindings follow the 2026-11-30 decision: authorized project files may go to the model.
        default = 1 if MODEL_READ_DEFAULT.get() else 0
        conn.execute("""
            INSERT INTO project_workspaces(project_id,node,root_alias,model_read) VALUES (?,?,?,?)
            ON CONFLICT(project_id,node) DO UPDATE SET root_alias=excluded.root_alias, write_mode='off',
            updated_at=CURRENT_TIMESTAMP WHERE root_alias<>excluded.root_alias
        """, (project["id"], NODE, directory, default))
    return f"已绑定 {project_name} → {directory}（NAS，只读）。"


def _binding_row(user, project_name):
    if user["role"] != "super_admin":
        raise WorkspaceError("仅管理员可以修改项目工作区配置。", code="no_permission")
    project = project_for(user, project_name)
    if project["id"] not in bindings():
        raise WorkspaceError(f"{project_name} 尚未绑定 NAS 工作区。", code="unbound")
    return project


def write_problem(directory):
    """这个目录现在为什么写不了（没有可写挂载等）；写得了返回空串。"""
    import workspace_write
    try:
        workspace_write.writable_root(directory)
    except WorkspaceError as exc:
        return str(exc)
    return ""


def configure(user, project_name, *, model_read=None, write_mode=None, exclude_add=(), exclude_remove=()):
    """改一个项目的工作区设置，/workspace 命令和后台共用：先全部检查，再一次写入。返回说明，每项一行。

    write_mode 是 AI（对话和 MCP）改项目文件的方式；目录要另有可写挂载才真能写（workspace_write.writable_root）。
    排除规则按增减改，不整份覆盖：两个人先后保存时，不会把对方刚加的规则冲掉。"""
    if write_mode is not None and write_mode not in WRITE_MODES:
        raise WorkspaceError("请写 off（关闭）、confirm（逐次确认）或 direct（直接写入）。", code="invalid_argument")
    exclude_add = [_clean_pattern(p) for p in exclude_add]
    exclude_remove = [_clean_pattern(p) for p in exclude_remove]
    project = _binding_row(user, project_name)
    name, lines = project["name"], []
    where = (project["id"], NODE)
    with db.transaction(write=True) as conn:
        if model_read is not None:
            conn.execute("UPDATE project_workspaces SET model_read=? WHERE project_id=? AND node=?",
                         (int(model_read), *where))
            lines.append(f"{name}：{'允许' if model_read else '不允许'}模型读取项目文件名和正文。")
        if write_mode is not None:
            db.set_workspace_write_mode(*where, write_mode, conn=conn)
            lines.append(f"{name}：AI 改项目文件 → {WRITE_MODES[write_mode]}。")
        if exclude_add or exclude_remove:
            current = _excludes(conn, where)
            kept = [p for p in current if p not in exclude_remove or p in exclude_add]
            kept += [p for p in dict.fromkeys(exclude_add) if p not in kept]
            if len(kept) > MAX_EXCLUDES and len(kept) > len(current):
                raise WorkspaceError(f"敏感排除规则最多 {MAX_EXCLUDES} 条，没有保存。", code="invalid_argument",
                                     hint="先删掉不用的规则，或用上级目录名合并几条。")
            conn.execute("UPDATE project_workspaces SET excludes=? WHERE project_id=? AND node=?",
                         (json.dumps(kept, ensure_ascii=False), *where))
            lines.append(f"{name} 敏感排除规则：" + ("、".join(kept) if kept else "（只有默认的）"))
    if write_mode not in (None, "off"):
        problem = write_problem(bindings()[project["id"]]["path"])
        if problem:
            lines.append(f"现在还写不了：{problem}")
    return "\n".join(lines)


def _excludes(conn, where):
    row = conn.execute("SELECT excludes FROM project_workspaces WHERE project_id=? AND node=?", where).fetchone()
    try:
        return [p for p in json.loads(row["excludes"] or "[]") if isinstance(p, str)]
    except ValueError:
        return []


def set_excludes(user, project_name, op, pattern):
    project = _binding_row(user, project_name)
    if op in ("add", "remove"):
        configure(user, project_name, **{f"exclude_{op}": [pattern]})
    current = bindings()[project["id"]]["excludes"]
    lines = [f"{project_name} 敏感排除规则", "默认：" + "、".join(DEFAULT_EXCLUDES)]
    lines.append("项目：" + ("、".join(current) if current else "（无）"))
    lines.append("不含 / 的模式匹配任一级目录或文件名，含 / 的模式从项目根目录匹配，可用 *。")
    return "\n".join(lines)


def _clean_pattern(pattern):
    pattern = (pattern or "").strip().strip("/")
    if not pattern or len(pattern) > 200 or any(ord(c) < 32 for c in pattern) or ".." in pattern.split("/"):
        raise WorkspaceError("请提供有效的模式，例如 财务 或 02每日草稿与沟通/私密/*。")
    return pattern


def set_absorb_skips(user, project_name, op, pattern):
    """温故知新 2：不吸收清单。与敏感排除分开：命中的资料不送去提取，对话里仍可读。"""
    project = project_for(user, project_name)
    if not access.can_manage_absorb(user, project["name"]):
        raise WorkspaceError("仅该项目的 PM 和管理员可以修改不吸收清单。", code="no_permission")
    if project["id"] not in bindings():
        raise WorkspaceError(f"{project['name']} 尚未绑定 NAS 工作区。", code="unbound")
    current = bindings()[project["id"]]["absorb_skips"]
    if op in ("skip", "unskip"):
        pattern = _clean_pattern(pattern)
        if op == "skip" and pattern not in current:
            current = [*current, pattern][:50]
        if op == "unskip":
            current = [p for p in current if p != pattern]
        with db.get_conn() as conn:
            conn.execute("UPDATE project_workspaces SET absorb_skips=? WHERE project_id=? AND node=?",
                         (json.dumps(current, ensure_ascii=False), project["id"], NODE))
    return (f"{project['name']} 不吸收清单：" + ("、".join(current) if current else "（无）") +
            "\n命中的资料不会被吸收，对话里仍可读取；模式写法与敏感排除相同。")


def set_owner(user, project_name, owner):
    """温故知新 2：资料作者。资料里的「我」按此人理解；open_id 为空表示未指定。"""
    project = _binding_row(user, project_name)
    import sources

    before, after = sources.project_owner(project["name"]), owner.get("open_id", "") if owner else ""
    with db.transaction(write=True) as conn:
        db.set_workspace_owner(project["id"], NODE, after, conn=conn)
        db.set_source_author(project["name"], before, after, conn=conn)   # 改正作者：已登记的资料一起改
    return f"{project['name']} 的资料作者：{owner.get('name') or owner['open_id'] if owner else '未指定'}"


# ── 文件读取 ────────────────────────────────────────────────────

def _text_encoding(sample):
    for bom, encoding in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                          (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
                          (codecs.BOM_UTF8, "utf-8-sig")):
        if sample.startswith(bom):
            return encoding
    if not sample.startswith((b"%PDF-", b"PK\x03\x04")) and not any(
            b < 32 and b not in (9, 10, 12, 13) for b in sample):
        for encoding in ("utf-8", "gb18030"):
            try:
                codecs.getincrementaldecoder(encoding)().decode(sample, final=False)
                return encoding
            except UnicodeError:
                continue
    raise WorkspaceError("文件可访问，当前无法提取这种格式的文本正文。", code="unsupported_format",
                         hint="能读 md、txt、csv 等文本文件，以及 docx、xlsx、pptx、pdf；旧版 doc、xls、ppt 和音频读不了。")


@contextmanager
def open_checked(root, relative):
    """Check the actual open descriptor before reading any bytes on the NAS."""
    path = root / relative
    try:
        if path.resolve(strict=True) != path:
            raise WorkspaceError("资料路径含链接，超出允许范围。", code="outside_project")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_BINARY", 0))
    except FileNotFoundError as exc:
        raise WorkspaceError("文件未同步或不存在。", code="not_found",
                             hint="用 find_files 按文件名或目录名查找实际路径。") from exc
    except PermissionError as exc:
        raise WorkspaceError("服务账号没有读取权限，或该路径是目录。", code="no_permission",
                             hint="如果是目录，请改用 list_directory。") from exc
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError("无法打开该文件。", code="unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (
                os.name == "posix" and os.readlink(f"/proc/self/fd/{fd}") != str(path)):
            raise WorkspaceError("资料路径已变化或不是普通文件。", code="not_a_file",
                                 hint="如果是目录，请改用 list_directory。")
        yield fd, info
    finally:
        os.close(fd)


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def read_descriptor(fd):
    return _read_all(fd, TEXT_BYTES)


def _read_all(fd, limit):
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise WorkspaceError("文件超过 20MB，暂不支持读取。", code="too_large")
        chunks.append(chunk)


def content_version(data):
    """Names one exact content of a file; edits quote it so a changed file is never overwritten."""
    return hashlib.sha256(data).hexdigest()[:16]


def _decode(data):
    return decode_with_encoding(data)[0]


def decode_with_encoding(data):
    encoding = _text_encoding(data[:8192])
    try:
        text = data.decode(encoding)
    except UnicodeError:
        if encoding != "utf-8":
            raise WorkspaceError("无法按文本解码该文件。", code="unsupported_format")
        encoding = "gb18030"
        try:
            text = data.decode(encoding)
        except UnicodeError as exc:
            raise WorkspaceError("无法按文本解码该文件，请检查字符编码。", code="unsupported_format") from exc
    if has_control(text):
        raise WorkspaceError("文件可访问，当前无法提取这种格式的文本正文。", code="unsupported_format",
                             hint="目前只能读取文本类文件（md、txt、csv 等）。")
    return text, encoding


def has_control(text):
    return bool(_CONTROL.search(text))


def extract_text(relative, data):
    """一份文件的文字：文本文件解码，Word、Excel、PowerPoint、PDF 取出文字（office.py）。"""
    if not office.supported(relative):
        return _decode(data)
    try:
        return office.extract(relative, data)
    except office.OfficeError as exc:
        raise WorkspaceError(str(exc), code="unsupported_format") from exc


def check_text_kind(relative):
    """能当文本改写的文件；Word 这类只能读（extract_text），不能改。"""
    kind = _kind(relative)
    if kind not in TEXT_KINDS and kind != "other":
        raise WorkspaceError(f"{relative} 是 {kind} 文件，当前无法提取这种格式的文本正文。", code="unsupported_format",
                             hint="能改的只有 md、txt、csv 等文本文件；docx、xlsx、pptx、pdf 只能读，旧版 doc、xls、ppt 和音频读不了。")


def read_text(scope, relative, offset=0, size=MODEL_CHARS):
    relative = check_relative(scope, relative)
    if not office.supported(relative):
        check_text_kind(relative)
    with open_checked(scope.root, relative) as (fd, info):
        try:
            data = _read_all(fd, TEXT_BYTES)
        except OSError as exc:
            raise WorkspaceError("读取文件失败。", code="unavailable") from exc
    text = extract_text(relative, data)
    if not text and office.supported(relative):
        raise WorkspaceError("这份文件里没有能取出的文字，多半是扫描件或只有图片。", code="unsupported_format")
    if offset < 0 or (offset and offset >= len(text)):
        raise WorkspaceError(f"offset 超出正文范围（共 {len(text)} 字）。", code="invalid_argument",
                             hint="offset 使用上次返回的 next_offset。")
    end = offset + size
    return DocumentPage(text[offset:end], end if end < len(text) else None, _identity(info), len(text), offset,
                        content_version(data))


def file_identity(scope, relative):
    relative = check_relative(scope, relative)
    with open_checked(scope.root, relative) as (_, info):
        return _identity(info)


def read_bytes(scope, relative):
    """Whole file through the same boundary as read_text, for fingerprinting (温故知新 2)."""
    relative = check_relative(scope, relative)
    with open_checked(scope.root, relative) as (fd, _):
        try:
            return _read_all(fd, TEXT_BYTES)
        except OSError as exc:
            raise WorkspaceError("读取文件失败。", code="unavailable") from exc


def decode_text(data):
    return _decode(data)


def walk_files(scope, *, seconds, entries):
    """Every visible, non-excluded file of the workspace as (relative path, os.stat_result).

    Returns (files, complete, reason): `complete` is False when the time or entry limit cut the walk,
    so callers must not treat missing files as deleted.
    """
    scan = _Scan(seconds, entries)
    files = []
    for relative, entry, is_dir in _walk(scope, "", scan):
        if is_dir:
            continue
        try:
            files.append((relative, entry.stat(follow_symlinks=False)))
        except OSError:
            continue
    return files, scan.complete, _STOP_LABELS.get(scan.reason, scan.reason)


# ── 目录遍历、查找和内容检索 ─────────────────────────────────────

def _kind(name):
    return _KINDS.get(PurePosixPath(name).suffix.casefold(), "other")


def _today():
    return datetime.now(SHANGHAI).date()


def path_date(relative, today=None):
    """The most specific date written in the path, e.g. `1126/` or `_20261126_`, distinct from mtime."""
    today = today or _today()
    found = None
    for part in relative.split("/"):
        match = None
        for match in _DATE8.finditer(part):
            pass
        if match:
            try:
                found = date(int(match[1]), int(match[2]), int(match[3]))
                continue
            except ValueError:
                pass
        if _DATE4.fullmatch(part):
            for year in (today.year, today.year - 1):
                try:
                    candidate = date(year, int(part[:2]), int(part[2:]))
                except ValueError:
                    continue
                if candidate <= today + timedelta(days=31):
                    found = candidate
                    break
    return found


def parse_day(value, field):
    if value in (None, ""):
        return None
    text = str(value).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise WorkspaceError(f"{field} 应为 YYYY-MM-DD 格式，收到 {value!r}。", code="invalid_argument",
                         hint="相对日期（上周、本月）请先按今天的日期换算。")


class _Scan:
    def __init__(self, seconds=SEARCH_SECONDS, entries=None):
        self.deadline = time.monotonic() + seconds
        self.limit = SEARCH_ENTRIES if entries is None else entries
        self.visited = 0
        self.complete = True
        self.reason = ""

    def stop(self, reason):
        self.complete = False
        self.reason = self.reason or reason


_STOP_LABELS = {"entries": "检查条目数达到上限", "time": "扫描时间达到上限", "unreadable": "部分子目录无法读取",
                "matches": "命中数达到上限", "bytes": "读取总量达到上限"}


def _walk(scope, start, scan, priority=None):
    """Breadth-first visible entries below `start`, skipping hidden, system and excluded names."""
    queue = [(0, 0, start)]
    while queue:
        _, depth, parent = heapq.heappop(queue)
        try:
            with directory_entries(scope.root / parent if parent else scope.root) as entries:
                for entry in entries:
                    scan.visited += 1
                    if scan.visited > scan.limit:
                        scan.stop("entries")
                        return
                    if time.monotonic() >= scan.deadline:
                        scan.stop("time")
                        return
                    if not visible_name(entry.name):
                        continue
                    relative = f"{parent}/{entry.name}" if parent else entry.name
                    if is_excluded(relative, scope.excludes):
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if not is_dir and not entry.is_file(follow_symlinks=False):
                        continue
                    yield relative, entry, is_dir
                    if is_dir:
                        heapq.heappush(queue, (priority(relative) if priority else 0, depth + 1, relative))
        except WorkspaceError:
            if parent == start:
                raise
            scan.stop("unreadable")


def _info(relative, entry, is_dir, today):
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        st = None
    item = {"path": relative + ("/" if is_dir else ""), "type": "dir" if is_dir else "file"}
    if not is_dir:
        item["kind"] = _kind(entry.name)
        item["size"] = st.st_size if st else None
    item["modified"] = datetime.fromtimestamp(st.st_mtime, SHANGHAI).strftime("%Y-%m-%d %H:%M") if st else ""
    found = path_date(relative, today)
    if found:
        item["path_date"] = found.isoformat()
    return item


def _peek(scope, relative):
    """Title and meeting header from the first bytes of a text file."""
    try:
        with open_checked(scope.root, relative) as (fd, _):
            sample = os.read(fd, 4096)
        text = sample.decode(_text_encoding(sample), errors="ignore").lstrip("﻿")
    except (WorkspaceError, OSError, LookupError):
        return {}
    meta = {}
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:60]:
            if line.strip() == "---":
                break
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip().strip("\"'")
            if key == "schema" and value.startswith("pm-meeting/"):
                meta["meeting"] = True
            elif key in ("title", "start", "category", "artifact") and value:
                meta[key] = value[:120]
    if "title" not in meta:
        heading = next((line[2:].strip() for line in lines[:40] if line.startswith("# ")), "")
        if heading:
            meta["title"] = heading[:120]
    return meta


def _in_range(day, start, end):
    return day is not None and (start is None or day >= start) and (end is None or day <= end)


def _modified_day(item):
    return datetime.strptime(item["modified"][:10], "%Y-%m-%d").date() if item.get("modified") else None


def list_entries(scope, path=".", limit=200):
    folder = check_relative(scope, path or ".", directory=True)
    start = "" if folder == "." else folder
    today = _today()
    items = []
    with directory_entries(scope.root / start if start else scope.root) as entries:
        for entry in entries:
            if not visible_name(entry.name):
                continue
            relative = f"{start}/{entry.name}" if start else entry.name
            if is_excluded(relative, scope.excludes):
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if is_dir or entry.is_file(follow_symlinks=False):
                items.append(_info(relative, entry, is_dir, today))
    items.sort(key=lambda i: (i["type"] != "dir", i["path"]))
    result = {"project": scope.project["name"], "path": folder, "total": len(items),
              "items": items[:limit], "truncated": len(items) > limit}
    if len(items) > limit:
        result["hint"] = f"共 {len(items)} 项，只返回前 {limit} 项。可用 find_files 按关键词或日期缩小。"
    return result


_SORTS = {
    "modified": lambda i: i.get("modified", ""),
    "path_date": lambda i: (i.get("path_date", ""), i.get("modified", "")),
    "size": lambda i: i.get("size") or 0,
}


def find_entries(scope, query="", *, date_from=None, date_to=None, kind=None, path=".", sort="modified", limit=30):
    terms = [t.casefold() for t in (query or "").split()]
    start_day, end_day = parse_day(date_from, "date_from"), parse_day(date_to, "date_to")
    if not terms and not (start_day or end_day or kind):
        raise WorkspaceError("请至少提供 query、date_from/date_to 或 kind 之一。", code="invalid_argument")
    folder = check_relative(scope, path or ".", directory=True)
    start = "" if folder == "." else folder
    today = _today()
    scan = _Scan()
    matches = []

    def priority(relative):
        # Folders whose names match (e.g. `1126/`) are scanned first.
        return 0 if terms and any(t in relative.casefold() for t in terms) else 1

    for relative, entry, is_dir in _walk(scope, start, scan, priority):
        folded = relative.casefold()
        if terms and not all(t in folded for t in terms):
            continue
        if kind and (kind != "dir" if is_dir else _kind(entry.name) != kind):
            continue
        item = _info(relative, entry, is_dir, today)
        if start_day or end_day:
            if not (_in_range(_modified_day(item), start_day, end_day) or
                    _in_range(date.fromisoformat(item["path_date"]) if "path_date" in item else None,
                              start_day, end_day)):
                continue
        matches.append(item)
        if len(matches) >= 5000:
            scan.stop("matches")
            break
    if sort == "path":
        matches.sort(key=lambda i: i["path"])
    else:
        matches.sort(key=_SORTS.get(sort, _SORTS["modified"]), reverse=True)
    items = matches[:limit]
    deadline = time.monotonic() + 2
    for item in items[:30]:
        if time.monotonic() > deadline:
            break
        if item.get("kind") in TEXT_KINDS:
            item.update(_peek(scope, item["path"]))
    result = {"project": scope.project["name"], "query": query, "total": len(matches), "returned": len(items),
              "complete": scan.complete, "items": items}
    if not scan.complete:
        result["stopped"] = _STOP_LABELS.get(scan.reason, scan.reason)
        result["hint"] = (f"扫描提前停止（{result['stopped']}，已检查 {scan.visited} 个条目），total 只是已发现的数量。"
                          "可加 path 限定子目录，或用更具体的关键词或日期范围。")
    elif len(matches) > limit:
        result["hint"] = f"共 {len(matches)} 项，只返回排序后的前 {limit} 项。可加 kind、日期范围或 path 缩小。"
    elif not matches:
        result["hint"] = ("没有匹配项。关键词按空格分词，全部出现在路径中才算命中；"
                          "可减少关键词、换同义词，或用 list_directory 浏览。日期同时按修改时间和路径中的日期匹配。")
    return result


def grep(scope, pattern, *, path=".", regex=False, date_from=None, date_to=None, kind=None, limit=40):
    if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 200:
        raise WorkspaceError("pattern 需为 1 至 200 字。", code="invalid_argument")
    if regex:
        try:
            matcher = re.compile(pattern, re.I)
        except re.error as exc:
            raise WorkspaceError(f"正则表达式无效：{exc}", code="invalid_argument",
                                 hint="改用普通关键词，或把 regex 设为 false。") from exc
        find = matcher.search
    else:
        needle = pattern.casefold()

        def find(line):
            index = line.casefold().find(needle)
            return None if index < 0 else index
    start_day, end_day = parse_day(date_from, "date_from"), parse_day(date_to, "date_to")
    folder = check_relative(scope, path or ".", directory=True)
    start = "" if folder == "." else folder
    today = _today()
    scan = _Scan(seconds=GREP_SECONDS)
    hits, files, scanned, read_bytes = [], set(), 0, 0
    for relative, entry, is_dir in _walk(scope, start, scan):
        if is_dir:
            continue
        file_kind = _kind(entry.name)
        if kind and file_kind != kind:
            continue
        try:
            size = entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        if file_kind not in TEXT_KINDS and not (file_kind == "other" and size <= 1024 * 1024):
            continue
        if size > GREP_FILE_BYTES:
            continue
        if start_day or end_day:
            item = _info(relative, entry, False, today)
            if not (_in_range(_modified_day(item), start_day, end_day) or
                    _in_range(date.fromisoformat(item["path_date"]) if "path_date" in item else None,
                              start_day, end_day)):
                continue
        read_bytes += size
        if read_bytes > GREP_BYTES:
            scan.stop("bytes")
            break
        try:
            with open_checked(scope.root, relative) as (fd, _):
                text = _decode(_read_all(fd, GREP_FILE_BYTES))
        except (WorkspaceError, OSError):
            continue
        scanned += 1
        per_file = 0
        for number, line in enumerate(text.splitlines(), 1):
            match = find(line)
            if match is None:
                continue
            index = match if isinstance(match, int) else match.start()
            left = max(0, index - 80)
            hits.append({"path": relative, "line": number, "text": line[left:left + 240].strip()})
            files.add(relative)
            per_file += 1
            if per_file >= 20 or len(hits) > limit:
                break
        if len(hits) > limit:
            scan.stop("matches")
            break
    result = {"project": scope.project["name"], "pattern": pattern, "hits": hits[:limit],
              "files_with_hits": len(files), "scanned_files": scanned, "complete": scan.complete}
    if not scan.complete:
        result["stopped"] = _STOP_LABELS.get(scan.reason, scan.reason)
        result["hint"] = "检索提前停止，结果不完整。可加 path、date_from/date_to 或 kind 缩小范围。"
    elif not hits:
        result["hint"] = "没有命中。可换同义词或更短的关键词；只检索文本类文件（md、txt、csv 等）。"
    return result


# ── 显式 /workspace 命令 ────────────────────────────────────────

def search_names(scope, operation, argument):
    listing = operation == "ls"
    folder = check_relative(scope, argument or ".", directory=True) if listing else "."
    key = argument.strip().casefold()
    if not listing and (not key or len(key) > 256):
        raise WorkspaceError("请输入 1 至 256 字的文件名或目录名关键词。")
    start = "" if folder == "." else folder
    project = scope.project["name"]
    results = []
    scan = _Scan()
    if listing:
        listed = list_entries(scope, folder, DISPLAY_LIMIT + 1)
        results = [item["path"][len(start) + 1:] if start else item["path"] for item in listed["items"]]
        limited = listed["total"] > DISPLAY_LIMIT
    else:
        for relative, _, is_dir in _walk(scope, start, scan,
                                         lambda rel: 0 if key in rel.casefold() else 1):
            if key in relative.casefold():
                results.append(relative + ("/" if is_dir else ""))
                if len(results) > DISPLAY_LIMIT:
                    scan.stop("matches")
                    break
        limited = not scan.complete
    title = f"{project} · 目录 {folder}" if listing else f"{project} · 搜索「{argument.strip()}」"
    lines = [LOCAL_NAMES + title]
    length = 0
    for item in sorted(results)[:DISPLAY_LIMIT]:
        if length + len(item) > 6500:
            limited = True
            break
        lines.append(item)
        length += len(item) + 1
    if not results:
        lines.append("已检查的范围内没有匹配项。" if limited else "没有找到可见的匹配项。")
    if limited:
        lines.append("结果不完整。可指定更具体的关键词，或用 /workspace ls 查看具体子目录。")
    return "\n".join(lines)


def query(user, operation, project_name, argument="", *, chat_id=""):
    project = project_for(user, project_name)
    if operation == "fields":
        with db.get_conn() as conn:
            lines = []
            for table in ("projects", "facts", "todos"):
                columns = conn.execute(f"PRAGMA table_info({table})").fetchall()
                lines.append(table + " · " + "、".join(
                    f"{row['name']}（{FIELD_LABELS[row['name']]}）" for row in columns if row["name"] in FIELD_LABELS))
        return "\n".join(lines)
    if operation == "todo":
        if not re.fullmatch(r"[0-9]{1,18}", argument):
            raise WorkspaceError("请输入有效待办 ID。")
        with db.get_conn() as conn:
            row = conn.execute("SELECT id,title,status,owner,due_date FROM todos WHERE id=? AND project=?",
                               (int(argument), project["name"])).fetchone()
        if not row:
            raise WorkspaceError("当前项目未找到此待办。")
        return f"待办 #{row['id']} · {row['title']}\n状态 {row['status']} · 负责人 {row['owner'] or '未指定'} · 截止 {row['due_date'] or '未指定'}"
    if operation == "status":
        binding = bindings().get(project["id"])
        if not binding:
            raise WorkspaceError(f"{project['name']} 尚未绑定 NAS 工作区。管理员可私聊发送 /workspace 查看候选目录。")
        directory = binding["path"] or "（旧目录不可用）"
        try:
            state = directory_state(binding["path"], locate(binding["path"], catalog())[0]) if binding["path"] else "不可用"
        except WorkspaceError as exc:
            state = str(exc)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        excludes = "、".join([*DEFAULT_EXCLUDES, *binding["excludes"]])
        return "\n".join([
            f"{project['name']} · NAS · {directory}（{state}）",
            "可按文件名、目录名和日期查找整个绑定目录，读取其中的文本文件",
            "模型读取：" + ("已开启（可接收文件名和正文）" if binding["model_read"] else "未开启（仅 /workspace 命令可查看）"),
            "AI 改文件：" + WRITE_MODES[binding["write_mode"]],
            "敏感排除：" + excludes,
            f"绑定更新时间 {binding['updated_at']} UTC · 本次检查 {now}"])
    scope = scope_for(user, project["name"])
    if operation == "read":
        page = 1
        if m := re.fullmatch(r"--page ([1-9][0-9]{0,8}) (.+)", argument):
            page, argument = int(m[1]), m[2]
        relative = check_relative(scope, argument)
        try:
            part = read_text(scope, relative, (page - 1) * PAGE_CHARS, PAGE_CHARS)
        except WorkspaceError as exc:
            if exc.code == "invalid_argument":
                raise WorkspaceError("该页超出文件正文范围。") from exc
            raise
        result = f"{LOCAL_EXCERPT}{relative} · 第 {page} 页\n" + (part.text or "（空文档）")
        if part.next_offset is not None:
            result += f"\n\n下一页：/workspace read {shlex.quote(project['name'])} --page {page+1} {relative}"
        return result
    if operation in ("ls", "find"):
        return search_names(scope, operation, argument)
    raise WorkspaceError("请提供文件名关键词。")


def command_help(role: str) -> str:
    if role == "super_admin":
        return _WORKSPACE_HELP + "\n\n" + _WORKSPACE_ADMIN_HELP
    return _WORKSPACE_HELP


def command(open_id, text, chat_id=""):
    user = actor(open_id)
    try:
        stream = io.StringIO(text)
        lexer = shlex.shlex(stream, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        parts = []
        for token in lexer:
            parts.append(token)
            if len(parts) == 3:
                tail = stream.read().strip()
                if tail:
                    # Pasted NAS paths may contain spaces, quotes or apostrophes.
                    parts += shlex.split(tail) if tail.startswith(("'", '"')) else [tail]
                break
    except ValueError:
        raise WorkspaceError("参数引号未闭合。")
    usage = command_help(user["role"])
    if len(parts) == 1:
        info = overview(user)
        lines = ["项目工作区 · NAS"]
        lines.extend(f"{p['name']} → {p['path'] or p['status']}" + ("（模型可读）" if p["model_read"] else "")
                     for p in info["projects"])
        for item in info["roots"]:
            lines.append(f"可选范围 {item['path']}（{item['status']}，可选择其子目录）")
        if user["role"] == "super_admin":
            for p in info["projects"]:
                for item in info["roots"]:
                    if p["name"] == PurePosixPath(item["path"]).name and not p["path"]:
                        lines.append(f"/workspace bind {shlex.quote(p['name'])} {shlex.quote(item['path'])}")
        return "\n".join(lines) + "\n\n" + usage
    op = parts[1]
    if len(parts) < 3:
        return usage
    project = parts[2]
    argument = " ".join(parts[3:])
    if op in ("task", "compare", "jobs", "result", "cancel"):
        import agent_work
        return agent_work.command(user, chat_id, project, op, argument)
    if op == "bind" and argument:
        return set_binding(user, project, argument)
    if op == "unbind" and not argument:
        return set_binding(user, project, None)
    if op == "model" and argument in ("on", "off"):
        return configure(user, project, model_read=argument == "on")
    if op == "write" and argument:
        return configure(user, project, write_mode=argument)
    if op == "changes":
        import file_changes
        return file_changes.command(user, project, argument)
    if op == "exclude":
        sub, _, pattern = argument.partition(" ")
        if sub and sub not in ("add", "remove"):
            return usage
        return set_excludes(user, project, sub, pattern)
    if op in ("status", "ls", "find", "read", "fields", "todo"):
        return query(user, op, project, argument, chat_id=chat_id)
    return usage
