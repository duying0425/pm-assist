"""Project-scoped NAS reads shared by the Feishu bot and administration UI."""
import codecs
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat

import db


CATALOG = Path("/etc/pm-assist-workspaces/roots.json")
MOUNTS = Path("/workspaces")
NODE = "nas"
LOCAL_EXCERPT = "【项目文件本地摘录】"
USAGE = (
    "/workspace bind 项目 目录代号\n/workspace ls 项目 .\n"
    "/workspace find 项目 文件名\n/workspace read 项目 相对路径\n"
    "/workspace status 项目\n/workspace fields 项目\n/workspace todo 项目 ID"
)
FIELD_LABELS = {
    "id": "记录编号", "name": "项目名称", "description": "项目说明", "active": "启用状态",
    "title": "标题", "body": "正文", "status": "业务状态", "owner": "负责人",
    "priority": "优先级", "due_date": "截止日期", "type": "类别", "dimension": "维度",
    "project": "所属项目", "updated_at": "更新时间",
}


class WorkspaceError(ValueError):
    pass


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


def catalog():
    if not CATALOG.exists():
        return {}
    try:
        roots = json.loads(CATALOG.read_text(encoding="utf-8"))
        if not isinstance(roots, dict):
            raise ValueError
        for alias, files in roots.items():
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", alias) or not isinstance(files, list):
                raise ValueError
            if len(files) > 200 or not all(safe_relative(p).lower().endswith(".md") for p in files):
                raise ValueError
        return roots
    except (ValueError, OSError) as exc:
        raise WorkspaceError("工作区目录配置无法读取或格式无效。") from exc


def mount_state(alias):
    root = MOUNTS / alias
    try:
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            if fields[4] == str(root):
                if "ro" not in fields[5].split(","):
                    return "挂载并非只读"
                return "可读" if os.access(root, os.R_OK | os.X_OK) else "权限不足"
    except OSError:
        return "无法验证挂载"
    return "未挂载"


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
    return {row["project_id"]: dict(row) for row in rows}


def overview(user):
    roots = catalog()
    saved = bindings()
    projects = []
    visible = set()
    for project in db.list_projects():
        if user["role"] != "super_admin" and project["name"] != user.get("project"):
            continue
        binding = saved.get(project["id"], {})
        alias = binding.get("root_alias", "")
        if alias:
            visible.add(alias)
        projects.append({"id": project["id"], "name": project["name"], "alias": alias,
                         "updated_at": binding.get("updated_at", "")})
    return {"node": NODE, "projects": projects, "roots": [
        {"alias": alias, "status": mount_state(alias), "files": files}
        for alias, files in roots.items() if user["role"] == "super_admin" or alias in visible
    ]}


def set_binding(user, project_name, alias):
    if user["role"] != "super_admin":
        raise WorkspaceError("仅管理员可以修改项目工作区绑定。")
    project = project_for(user, project_name)
    if alias is not None:
        if not isinstance(alias, str) or alias not in catalog():
            raise WorkspaceError("请选择已发布的目录代号。")
        state = mount_state(alias)
        if state != "可读":
            raise WorkspaceError(f"目录 {alias} 当前{state}。")
    with db.get_conn() as conn:
        if alias is None:
            conn.execute("DELETE FROM project_workspaces WHERE project_id=? AND node=?", (project["id"], NODE))
            return f"{project_name} 的 NAS 工作区绑定已解除。"
        conn.execute("""
            INSERT INTO project_workspaces(project_id,node,root_alias) VALUES (?,?,?)
            ON CONFLICT(project_id,node) DO UPDATE SET root_alias=excluded.root_alias,
            updated_at=CURRENT_TIMESTAMP WHERE root_alias<>excluded.root_alias
        """, (project["id"], NODE, alias))
    return f"已绑定 {project_name} → {alias}（NAS，只读）。"


def file_access(root, relative, *, excerpt=False):
    """Check the actual open descriptor before reading any bytes on the NAS."""
    path = root / relative
    try:
        if path.resolve(strict=True) != path:
            raise WorkspaceError("资料路径含链接，超出允许范围。")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.readlink(f"/proc/self/fd/{fd}") != str(path):
                raise WorkspaceError("资料路径已变化或不是普通文件。")
            if excerpt:
                data = os.read(fd, 16385)
                # Drop an incomplete final UTF-8 character at the byte boundary.
                decoder = codecs.getincrementaldecoder("utf-8-sig")()
                content = decoder.decode(data[:16384], final=len(data) <= 16384)
                lines = content.splitlines()[:32]
                if not lines:
                    return f"{relative}（空文档）"
                snippet = "\n".join(lines)[:2400]
                return f"{LOCAL_EXCERPT}{relative} · 第 1–{len(snippet.splitlines())} 行\n{snippet}"
        finally:
            os.close(fd)
    except FileNotFoundError as exc:
        raise WorkspaceError("文件未同步或不存在。") from exc
    except PermissionError as exc:
        raise WorkspaceError("服务账号没有读取权限。") from exc
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise WorkspaceError("文件无法作为普通 UTF-8 文档读取。") from exc


def query(user, operation, project_name, argument=""):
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
    alias = binding["root_alias"]
    files = catalog().get(alias)
    if files is None:
        raise WorkspaceError("绑定的目录代号已从部署配置移除。")
    state = mount_state(alias)
    if operation == "status":
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        lines = [f"{project['name']} · NAS · {alias}（{state}）",
                 f"绑定更新时间 {binding['updated_at']} UTC · 本次检查 {now}"]
        if state == "可读":
            for path in files[:40]:
                try:
                    file_access(MOUNTS / alias, path)
                    lines.append(f"{path} · 可读")
                except WorkspaceError as exc:
                    lines.append(f"{path} · {exc}")
        return "\n".join(lines)
    if state != "可读":
        raise WorkspaceError(f"NAS 目录 {alias} 当前{state}。")
    root = MOUNTS / alias
    if operation == "read":
        relative = safe_relative(argument)
        if relative not in files:
            raise WorkspaceError("该文件超出允许读取的资料范围。")
        return file_access(root, relative, excerpt=True)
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


def command(open_id, text):
    user = actor(open_id)
    try:
        parts = shlex.split(text)
    except ValueError:
        raise WorkspaceError("参数引号未闭合。")
    if len(parts) == 1:
        info = overview(user)
        lines = ["项目工作区 · NAS"]
        lines.extend(f"{p['name']} → {p['alias'] or '未绑定'}" for p in info["projects"])
        for item in info["roots"]:
            lines.append(f"{item['alias']}（{item['status']}，{len(item['files'])} 份资料）")
        if user["role"] == "super_admin":
            for p in info["projects"]:
                for item in info["roots"]:
                    if p["name"] in item["alias"] and not p["alias"]:
                        lines.append(f"/workspace bind {shlex.quote(p['name'])} {item['alias']}")
        return "\n".join(lines) + "\n\n" + USAGE
    op = parts[1]
    if len(parts) < 3:
        return USAGE
    project = parts[2]
    argument = " ".join(parts[3:])
    if op == "bind" and argument:
        return set_binding(user, project, argument)
    if op == "unbind" and not argument:
        return set_binding(user, project, None)
    if op in ("status", "ls", "find", "read", "fields", "todo"):
        return query(user, op, project, argument)
    return USAGE
