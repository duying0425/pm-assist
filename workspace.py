"""Project-scoped NAS reads shared by the Feishu bot and administration UI."""
import codecs
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import heapq
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import time
from uuid import uuid4

import db


CATALOG = Path("/etc/pm-assist-workspaces/roots.json")
NAS_FILESYSTEM = Path("/")
NODE = "nas"
LOCAL_EXCERPT = "【项目文件本地摘录】"
LOCAL_NAMES = "【项目目录检索】"
DOCUMENT_ANSWER = "【项目文件解读】"  # Older replies can still be quoted.
FILE_SOURCE = "项目文件来源："
PAGE_CHARS = 3000
MODEL_CHARS = 48000
SEARCH_ENTRIES = 50000
SEARCH_SECONDS = 8
DISPLAY_LIMIT = 40
USAGE = (
    "/workspace bind 项目 NAS绝对路径\n/workspace unbind 项目\n/workspace ls 项目 .\n"
    "/workspace find 项目 文件名或目录名关键词\n/workspace read 项目 [--page 页码] 相对路径\n"
    "/workspace status 项目\n/workspace fields 项目\n/workspace todo 项目 ID\n"
    "/workspace task 项目 文件相对路径 | 问题\n/workspace jobs 项目\n"
    "/workspace compare 项目 文件一 | 文件二 | 问题\n"
    "/workspace result 项目 任务ID\n/workspace cancel 项目 任务ID"
)
FIELD_LABELS = {
    "id": "记录编号", "name": "项目名称", "description": "项目说明", "active": "启用状态",
    "title": "标题", "body": "正文", "status": "业务状态", "owner": "负责人",
    "priority": "优先级", "due_date": "截止日期", "type": "类别", "dimension": "维度",
    "project": "所属项目", "updated_at": "更新时间",
}


class WorkspaceError(ValueError):
    pass


@dataclass(frozen=True)
class DocumentPage:
    text: str
    next_offset: int | None
    identity: tuple


@dataclass(frozen=True)
class FileSelection:
    project: str
    directory: str
    files: list[str]
    incomplete: bool
    context: dict


def safe_relative(value, *, directory=False):
    if directory and value == ".":
        return value
    if not isinstance(value, str) or not value or len(value) > 768:
        raise WorkspaceError("请输入有效的项目相对路径。")
    if any(ord(ch) < 32 for ch in value) or "\\" in value or ":" in value:
        raise WorkspaceError("路径超出允许范围。")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise WorkspaceError("路径超出允许范围。")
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
    if not CATALOG.exists():
        return {}
    try:
        roots = json.loads(CATALOG.read_text(encoding="utf-8"))
        if not isinstance(roots, dict):
            raise ValueError
        for path, files in roots.items():
            if nas_path(path) != path or not isinstance(files, list):
                raise ValueError
            if len(files) > 200 or not all(safe_relative(p).lower().endswith(".md") for p in files):
                raise ValueError
        return roots
    except (ValueError, OSError) as exc:
        raise WorkspaceError("工作区目录配置无法读取或格式无效。") from exc


def mount_state(directory):
    root = NAS_FILESYSTEM / directory.lstrip("/")
    try:
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
            if mount == str(root):
                if "ro" not in fields[5].split(","):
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


@contextmanager
def directory_entries(path):
    fd = None
    try:
        if path.resolve(strict=True) != path:
            raise WorkspaceError("目录位置已变化或含有链接。")
        if os.scandir in os.supports_fd:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if os.readlink(f"/proc/self/fd/{fd}") != str(path):
                raise WorkspaceError("目录位置已变化，请刷新。")
        with os.scandir(fd if fd is not None else path) as entries:
            yield entries
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError("无法列出所选目录。") from exc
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
                          if e.is_dir(follow_symlinks=False) and e.name not in ("@eaDir", "#recycle")
                          and not e.name.startswith("."))
    return {"path": directory, "parent": str(PurePosixPath(directory).parent) if relative else "",
            "directories": children}


def actor(open_id):
    user = db.get_user(open_id) or {}
    if user.get("status") != "active" or user.get("role") not in ("pm", "super_admin"):
        raise WorkspaceError("仅已启用的项目经理和管理员可访问工作区。")
    return user


def project_for(user, name):
    name = name or user.get("project", "")
    if not name:
        raise WorkspaceError("请指定项目名称。")
    if user["role"] != "super_admin" and name != user.get("project"):
        raise WorkspaceError("无权访问该项目。")
    project = db.get_project_by_name(name)
    if not project or not project["active"]:
        raise WorkspaceError("项目不存在或已停用。")
    return project


def bindings():
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM project_workspaces WHERE node=?", (NODE,)).fetchall()
    legacy = {}
    if any(not row["root_alias"].startswith("/") for row in rows):
        try:
            legacy = json.loads(CATALOG.with_name("legacy-paths.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
    return {row["project_id"]: {"path": row["root_alias"] if row["root_alias"].startswith("/")
                                else legacy.get(row["root_alias"]), "updated_at": row["updated_at"]}
            for row in rows}


def overview(user):
    roots = catalog()
    saved = bindings()
    projects = []
    for project in db.list_projects():
        if user["role"] != "super_admin" and project["name"] != user.get("project"):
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
                         "updated_at": binding.get("updated_at", "")})
    return {"node": NODE, "projects": projects, "roots": [
        {"path": path, "status": mount_state(path)} for path in roots if user["role"] == "super_admin"
    ]}


def set_binding(user, project_name, directory):
    if user["role"] != "super_admin":
        raise WorkspaceError("仅管理员可以修改项目工作区绑定。")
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
            conn.execute("DELETE FROM workspace_selections WHERE project_id=?", (project["id"],))
            conn.execute("DELETE FROM workspace_jobs WHERE project_id=?", (project["id"],))
            return f"{project_name} 的 NAS 工作区绑定已解除。"
        changed = conn.execute("""
            INSERT INTO project_workspaces(project_id,node,root_alias) VALUES (?,?,?)
            ON CONFLICT(project_id,node) DO UPDATE SET root_alias=excluded.root_alias,
            updated_at=CURRENT_TIMESTAMP WHERE root_alias<>excluded.root_alias
        """, (project["id"], NODE, directory))
        if changed.rowcount:
            conn.execute("DELETE FROM workspace_selections WHERE project_id=?", (project["id"],))
            conn.execute("DELETE FROM workspace_jobs WHERE project_id=?", (project["id"],))
    return f"已绑定 {project_name} → {directory}（NAS，只读）。"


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
    raise WorkspaceError("文件可访问，当前无法提取这种格式的文本正文。")


def file_access(root, relative, *, excerpt=False, page=1, size=PAGE_CHARS, previous=None):
    """Check the actual open descriptor before reading any bytes on the NAS."""
    path = root / relative
    try:
        if path.resolve(strict=True) != path:
            raise WorkspaceError("资料路径含链接，超出允许范围。")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_BINARY", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (
                    os.name == "posix" and os.readlink(f"/proc/self/fd/{fd}") != str(path)):
                raise WorkspaceError("资料路径已变化或不是普通文件。")
            if excerpt:
                identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
                if previous and identity != previous.identity:
                    raise WorkspaceError("文件在阅读过程中已更新，请重新打开。")
                encoding = _text_encoding(os.read(fd, 8192))
                os.lseek(fd, 0, os.SEEK_SET)
                with open(fd, encoding=encoding, closefd=False) as stream:
                    if previous is not None:
                        stream.seek(previous.next_offset)
                    for _ in range(page - 1):
                        if len(stream.read(size)) < size:
                            raise WorkspaceError("该页超出文件正文范围。")
                    chunk = stream.read(size)
                    end = stream.tell()
                    next_offset = end if stream.read(1) else None
                if not chunk and page > 1:
                    raise WorkspaceError("该页超出文件正文范围。")
                if any(ord(c) < 32 and c not in "\t\r\n\f" for c in chunk):
                    raise WorkspaceError("文件可访问，当前无法提取这种格式的文本正文。")
                return DocumentPage(chunk, next_offset, identity)
        finally:
            os.close(fd)
    except FileNotFoundError as exc:
        raise WorkspaceError("文件未同步或不存在。") from exc
    except PermissionError as exc:
        raise WorkspaceError("服务账号没有读取权限。") from exc
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise WorkspaceError("无法读取该文件的文本正文，请检查文件格式和字符编码。") from exc


def visible_name(name):
    return (not name.startswith(".") and name not in ("@eaDir", "@tmp", "#recycle", "#snapshot")
            and all(ch.isprintable() for ch in name))


def directory_access(project, directory):
    try:
        config = json.loads(CATALOG.with_name("name-search.json").read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError
        if project not in config:
            return None
        entry = config[project]
        if isinstance(entry, str):
            approved, access = nas_path(entry), "names"
        else:
            if not isinstance(entry, dict) or entry.get("access") not in ("directory_read", "selected_summary"):
                raise ValueError
            approved, access = nas_path(entry.get("path")), entry["access"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise WorkspaceError("工作区名称检索配置无效。") from exc
    return access if directory == approved or directory.startswith(approved + "/") else None


def search_names(root, project, operation, argument):
    listing = operation == "ls"
    folder = safe_relative(argument or ".", directory=True) if listing else "."
    if folder != "." and not all(visible_name(part) for part in folder.split("/")):
        raise WorkspaceError("该目录不在名称检索范围内。")
    key = argument.strip().casefold()
    if not listing and (not key or len(key) > 256):
        raise WorkspaceError("请输入 1 至 256 字的文件名或目录名关键词。")
    start = "" if folder == "." else folder
    queue = [(0, 0, start)]
    results = []
    visited = 0
    partial = False
    limited = False
    deadline = time.monotonic() + SEARCH_SECONDS
    while queue and not limited:
        _, depth, parent = heapq.heappop(queue)
        try:
            with directory_entries(root / parent) as entries:
                for entry in entries:
                    visited += 1
                    if visited > SEARCH_ENTRIES or time.monotonic() >= deadline:
                        limited = True
                        break
                    if not visible_name(entry.name):
                        continue
                    directory = entry.is_dir(follow_symlinks=False)
                    if not directory and not entry.is_file(follow_symlinks=False):
                        continue
                    relative = parent + "/" + entry.name if parent else entry.name
                    match = key in relative.casefold()
                    if listing or match:
                        results.append((entry.name if listing else relative) + ("/" if directory else ""))
                        if len(results) > DISPLAY_LIMIT:
                            limited = True
                            break
                    if directory and not listing:
                        # Search matching folders first, then other folders by depth.
                        heapq.heappush(queue, (0 if match else 1, depth + 1, relative))
        except WorkspaceError:
            if parent == start:
                raise
            partial = True
        if queue and time.monotonic() >= deadline:
            limited = True
    title = f"{project} · 目录 {folder}" if listing else f"{project} · 搜索「{argument.strip()}」"
    lines = [LOCAL_NAMES + title]
    length = 0
    files = []
    for item in sorted(results)[:DISPLAY_LIMIT]:
        if length + len(item) > 6500:
            limited = True
            break
        lines.append(item)
        if not item.endswith("/"):
            files.append(start + "/" + item if listing and start else item)
        length += len(item) + 1
    if not results:
        lines.append("已检查的范围内没有匹配项。" if limited or partial else "没有找到可见的匹配项。")
    if limited or partial:
        lines.append("结果不完整。可指定更具体的关键词，或用 /workspace ls 查看具体子目录。")
    return "\n".join(lines), files, limited or partial


def _start_search(chat, user, project_id, directory):
    marker = json.dumps({"turn": uuid4().hex})
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT context FROM workspace_selections WHERE chat_id=? AND open_id=?"
                           " AND project_id=? AND directory=?", (chat, user["open_id"], project_id, directory)).fetchone()
        conn.execute("INSERT OR REPLACE INTO workspace_selections "
                     "(chat_id,open_id,project_id,directory,files,incomplete,context) VALUES (?,?,?,?,'[]',0,?)",
                     (chat, user["open_id"], project_id, directory, marker))
    return marker, json.loads(row["context"]) if row else {}


def _remember(chat_id, user, search, files, incomplete=False):
    if not search:
        return
    marker, prior = search
    state = prior.copy() if files == [prior.get("path")] else {}
    state["turn"] = uuid4().hex
    with db.get_conn() as conn:
        conn.execute("UPDATE workspace_selections SET files=?,incomplete=?,context=?"
                     " WHERE chat_id=? AND open_id=? AND context=?",
                     (json.dumps(files), incomplete, json.dumps(state), chat_id, user["open_id"], marker))


def selection(user, chat_id):
    with db.get_conn() as conn:
        row = conn.execute("SELECT s.*,p.name FROM workspace_selections s JOIN projects p ON p.id=s.project_id "
                           "WHERE s.chat_id=? AND s.open_id=?", (chat_id, user["open_id"])).fetchone()
    if not row:
        return None
    project_for(user, row["name"])
    return FileSelection(row["name"], row["directory"], json.loads(row["files"]),
                         bool(row["incomplete"]), json.loads(row["context"]))


def update_selection(user, chat_id, selected, **state):
    # A slow response must not restore older state after a new search, /clear or rebind.
    context = {"turn": uuid4().hex, **state}
    with db.get_conn() as conn:
        conn.execute("UPDATE workspace_selections SET context=? WHERE chat_id=? AND open_id=? AND context=?",
                     (json.dumps(context), chat_id, user["open_id"], json.dumps(selected.context)))


def query(user, operation, project_name, argument="", *, chat_id="", expected_directory=None, previous=None):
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
    binding = bindings().get(project["id"])
    if not binding:
        raise WorkspaceError(f"{project['name']} 尚未绑定 NAS 工作区。管理员可私聊发送 /workspace 查看候选目录。")
    directory = binding["path"]
    if not directory:
        raise WorkspaceError("原绑定的 NAS 目录已不可用，请管理员重新选择。")
    if expected_directory is not None and expected_directory != directory:
        raise WorkspaceError("项目绑定目录已变更，请重新查找文件。")
    roots = catalog()
    published, subdir = locate(directory, roots)
    prefix = subdir + "/" if subdir else ""
    files = [f[len(prefix):] for f in roots[published] if f.startswith(prefix)]
    root = NAS_FILESYSTEM / directory[1:]
    state = directory_state(directory, published)
    access = directory_access(project["name"], directory)
    whole_directory = access in ("directory_read", "selected_summary")
    search = _start_search(chat_id, user, project["id"], directory) if chat_id and operation in ("find", "ls", "read") else None
    if operation == "status":
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        scope = "可读取绑定目录内的项目文件" if whole_directory else f"允许读取 {len(files)} 份 Markdown"
        lines = [f"{project['name']} · NAS · {directory}（{state}）", scope,
                 f"绑定更新时间 {binding['updated_at']} UTC · 本次检查 {now}"]
        if access:
            lines.insert(1, "可按文件名和目录名搜索整个绑定目录")
        if state == "可读" and not whole_directory:
            for path in files[:40]:
                try:
                    file_access(root, path)
                    lines.append(f"{path} · 可读")
                except WorkspaceError as exc:
                    lines.append(f"{path} · {exc}")
        return "\n".join(lines)
    if state != "可读":
        raise WorkspaceError(f"NAS 目录 {directory} 当前{state}。")
    if operation in ("read", "model_text"):
        page = 1
        if operation == "read" and (m := re.fullmatch(r"--page ([1-9][0-9]{0,8}) (.+)", argument)):
            page, argument = int(m[1]), m[2]
        relative = safe_relative(argument)
        if not whole_directory and relative not in files:
            raise WorkspaceError("该文件超出允许读取的资料范围。")
        if operation == "model_text":
            if access != "selected_summary":
                raise WorkspaceError("该项目仅启用本地读取。可用 /workspace read 查看正文。")
            return file_access(root, relative, excerpt=True, size=MODEL_CHARS, previous=previous)
        part = file_access(root, relative, excerpt=True, page=page)
        _remember(chat_id, user, search, [relative])
        result = f"{LOCAL_EXCERPT}{relative} · 第 {page} 页\n" + (part.text or "（空文档）")
        if part.next_offset is not None:
            result += f"\n\n下一页：/workspace read {shlex.quote(project['name'])} --page {page+1} {relative}"
        return result
    if access and operation in ("ls", "find"):
        message, found, incomplete = search_names(root, project["name"], operation, argument)
        _remember(chat_id, user, search, found, incomplete)
        return message
    if operation == "ls":
        folder = safe_relative(argument or ".", directory=True)
        prefix = "" if folder == "." else folder + "/"
        candidates = [f for f in files if f.startswith(prefix)]
    elif operation == "find" and argument.strip():
        prefix = ""
        candidates = [f for f in files if argument.casefold() in PurePosixPath(f).name.casefold()]
    else:
        raise WorkspaceError("请提供文件名关键词。")
    entries = set()
    errors = set()
    for relative in candidates:
        try:
            file_access(root, relative)
        except WorkspaceError as exc:
            errors.add(str(exc))
            continue
        suffix = relative[len(prefix):]
        entry = suffix.split("/", 1)[0] + "/" if operation == "ls" and "/" in suffix else suffix
        entries.add(entry)
    result = sorted(entries)
    message = "\n".join(result[:40]) or "没有找到可见的匹配项。"
    if len(result) > 40:
        message += f"\n显示前 40 项，共 {len(result)} 项。"
    return "\n".join([message, *sorted(errors)])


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
    if len(parts) == 1:
        info = overview(user)
        lines = ["项目工作区 · NAS"]
        lines.extend(f"{p['name']} → {p['path'] or p['status']}" for p in info["projects"])
        for item in info["roots"]:
            lines.append(f"可选范围 {item['path']}（{item['status']}，可选择其子目录）")
        if user["role"] == "super_admin":
            for p in info["projects"]:
                for item in info["roots"]:
                    if p["name"] == PurePosixPath(item["path"]).name and not p["path"]:
                        lines.append(f"/workspace bind {shlex.quote(p['name'])} {shlex.quote(item['path'])}")
        return "\n".join(lines) + "\n\n" + USAGE
    op = parts[1]
    if len(parts) < 3:
        return USAGE
    project = parts[2]
    argument = " ".join(parts[3:])
    if op in ("task", "compare", "jobs", "result", "cancel"):
        import agent_work
        return agent_work.command(user, chat_id, project, op, argument)
    if op == "bind" and argument:
        return set_binding(user, project, argument)
    if op == "unbind" and not argument:
        return set_binding(user, project, None)
    if op in ("status", "ls", "find", "read", "fields", "todo"):
        return query(user, op, project, argument, chat_id=chat_id)
    return USAGE
