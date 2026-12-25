"""操作层：业务动作的唯一入口。

一个操作（Op）有名字、参数（JSON Schema）、权限和审计。斜杠命令、对话里的模型工具、后台接口和卡片回调
都只调 `call(name, args, principal)`，同一件事只实现一次：参数按 schema 宽松转换（`coerce`），
谁能做由操作自己的 `allow` 和取条目时的项目范围判断，写操作在同一个事务里记一行 op_log。

查询操作都带显式的检索范围（`resolve_scope`）：当前项目、指定项目或我的全部项目；
结果写明查了哪些项目（projects）、本人还有哪些项目没查（not_searched）。

操作按模块登记：ops_ledger.py（待办、事项）、handover.py（交接）、sessions.py（会话存档）、memory.py（个人记忆、我的档案）、ops_meetings.py（会议资料投递、状态、改项目）、user_keys.py（个人密钥）、chatlog_links.py（飞书群归入项目，model=False 只给后台）、ops_files.py（项目文件的查、读、写、改、移到回收目录）。
外部 AI 经 mcp_server.py 按同一份登记调用（入口 via="mcp"）。见 docs/架构/操作层.md。
"""
from __future__ import annotations

import importlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

import access
import db

_MODULES = ("ops_ledger", "handover", "sessions", "memory", "notify", "accounts", "ops_meetings", "user_keys", "feeds", "chatlog_links",
            "ops_files")


class OpError(Exception):
    """A refusal with a code callers map to their own surface: a tool error, an HTTP status, a chat reply."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


HTTP_STATUS = {"not_found": 404, "no_permission": 403, "not_bound": 400, "invalid_argument": 400,
               "invalid_json": 400, "conflict": 409}


# ── 谁在调用 ─────────────────────────────────────────────────────

VIAS = ("command", "agent", "web", "card", "mcp", "system", "link")   # link：个人密钥链接（只读订阅、看板）


@dataclass
class Principal:
    """调用者：账号、入口、会话类型和当前项目。

    project 是这次调用的当前项目（群绑定的项目、本人的当前项目）；None 表示不限项目，只给未绑定项目的
    管理员命令、后台和卡片用。chat_type 只有 p2p 和 group 两种：群里人人看得到答复，台账按成员视角
    （access.ledger_viewer）；后台和 MCP 按私聊算。"""
    user: dict
    via: str = "command"
    chat_type: str = "p2p"
    project: str | None = None
    chat_id: str = ""

    @property
    def open_id(self) -> str:
        return self.user.get("open_id", "")

    @property
    def actor(self) -> str:
        return f"{self.via}:{self.open_id}" if self.open_id else self.via

    @property
    def is_group(self) -> bool:
        return self.chat_type == "group"

    def viewer(self) -> str:
        """'pm' 或 'member'（access.ledger_viewer）。卡片上的查看按钮给收到卡片的人看，按 'pm' 算。"""
        return "pm" if self.via == "card" else access.ledger_viewer(self.user, self.chat_type)

    def projects(self) -> list[str] | None:
        """本人能查的项目；None 表示全部（启用的管理员在命令、后台和卡片里）。

        对话里的管理员已由 access.agent_identity 换成一个项目的 PM，这里不另外放宽。"""
        if self.via == "card" or access.is_active_admin(self.user):
            return None
        return access.projects_of(self.user)

    def sees(self, project: str | None) -> bool:
        allowed = self.projects()
        return allowed is None or project in allowed

    @classmethod
    def of_ctx(cls, ctx) -> "Principal":
        """对话的运行上下文（agent.Ctx）里的调用者。"""
        return cls(ctx.user, "agent", ctx.chat_type, ctx.project, ctx.chat_id)


# ── 检索范围 ─────────────────────────────────────────────────────

SCOPES = ("current", "all")
SCOPE_PARAMS = {
    "project": {"type": "string", "description": "项目名。留空表示当前项目。"},
    "scope": {"type": "string", "enum": list(SCOPES),
              "description": "current=当前项目（默认），all=我负责的全部项目；群聊里只查本群项目。"},
}


@dataclass(frozen=True)
class Scope:
    projects: tuple[str, ...] | None          # None = every project
    not_searched: tuple[str, ...] = ()

    @property
    def filter(self) -> str | list[str] | None:
        """db 查询的 project 参数。"""
        if self.projects is None:
            return None
        return self.projects[0] if len(self.projects) == 1 else list(self.projects)

    def describe(self) -> dict:
        out = {"projects": list(self.projects) if self.projects is not None else "全部项目"}
        if self.not_searched:
            out["not_searched"] = list(self.not_searched)
        return out


def resolve_scope(principal: Principal, project: str = "", scope: str = "current") -> Scope:
    """查询要查哪些项目。群聊只查本群项目；单聊和后台查当前项目、指定的一个项目，或本人的全部项目。"""
    project = (project or "").strip()
    if principal.is_group:
        bound = principal.project
        if not bound or access.is_unbound(bound):
            raise OpError("not_bound", access.unbound_hint("group") + "。不能查询项目台账。", "照此告诉用户。")
        if project and project != bound:
            raise OpError("no_permission", f"群聊只能查询本群对应的项目「{bound}」。")
        return Scope((bound,))
    allowed = principal.projects()
    if allowed is not None and not allowed or principal.project and access.is_unbound(principal.project):
        raise OpError("not_bound", access.unbound_hint(principal.chat_type) + "。不能查询项目台账。", "照此告诉用户。")
    if project:
        if not principal.sees(project):
            raise OpError("no_permission", f"无权访问项目「{project}」，你的项目是「{'、'.join(allowed or [])}」。")
        if not db.get_project_by_name(project):
            raise OpError("not_found", f"项目「{project}」不存在。")
        return Scope((project,), tuple(p for p in allowed or () if p != project))
    if scope == "all" or not principal.project:
        return Scope(None if allowed is None else tuple(allowed))
    current = principal.project
    return Scope((current,), tuple(p for p in allowed or () if p != current))


def write_project(principal: Principal, project: str) -> str:
    """新建条目写进哪个项目：启用的项目，且本人能管（access.check_project）；命令里默认当前项目。"""
    name = (project or principal.project or "").strip()
    if principal.project and name != principal.project and principal.via in ("command", "agent"):
        raise OpError("no_permission", f"这里只能写当前项目「{principal.project}」。")
    try:
        access.check_project(principal.user, name)
    except access.ProjectAccessError as exc:
        messages = {"invalid_argument": ("invalid_argument", "请选择项目。"),
                    "not_found": ("invalid_argument", f"项目「{name}」不存在或已关闭。"),
                    "no_permission": ("no_permission", f"只能修改你负责的项目，「{name}」不在其中。")}
        raise OpError(*messages[exc.reason]) from exc
    return name


# ── 操作登记 ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Op:
    name: str
    summary: str
    params: dict
    handler: Callable[[dict, Principal], Any]
    required: tuple = ()
    mode: str = "read"     # read | write（在 ops 开的写事务里跑，拿到 conn）| action（模块自己管事务，比如交接）
    allow: Callable[[Principal], bool] = lambda p: True     # 入口级权限；条目和项目在 handler 里再核对
    destructive: bool = False   # 删掉的东西找不回来（MCP 的 destructiveHint；入口可据此多问一句）
    model: bool = True      # False：不给模型用，MCP 不列出、不能调（绑定、解绑、开放范围这类）

    def schema(self) -> dict:
        return {"type": "object", "properties": self.params, "required": list(self.required)}


_REGISTRY: dict[str, Op] = {}


def op(name, summary, params=None, *, required=(), mode="read", allow=None, destructive=False, model=True):
    def register(handler):
        _REGISTRY[name] = Op(name, summary, params or {}, handler, tuple(required), mode,
                             allow or (lambda p: True), destructive, model)
        return handler
    return register


def registry() -> dict[str, Op]:
    for module in _MODULES:
        importlib.import_module(module)
    return _REGISTRY


def get(name: str) -> Op:
    found = registry().get(name)
    if not found:
        raise OpError("unknown_op", f"没有操作 {name}。")
    return found


def staff(principal: Principal) -> bool:
    return access.is_active_staff(principal.user)


def call(name: str, args: dict | None, principal: Principal) -> dict:
    """Run one operation: coerce arguments, check who may call it, run it, audit a write."""
    found = get(name)
    if not found.allow(principal):
        raise OpError("no_permission", "你没有权限做这个操作。")
    clean = coerce_args(args or {}, found)
    try:
        if found.mode == "read":
            return found.handler(clean, principal)
        if found.mode == "action":
            result = found.handler(clean, principal)
            _audit(name, principal, clean, result)
            return result
        with db.transaction(write=True) as conn:
            result = found.handler(clean, principal, conn)
            _audit(name, principal, clean, result, conn)
        return result
    except ValueError as exc:     # field checks (ledger.clean_edit, workspace.parse_day) say what to fix
        # workspace.WorkspaceError 自带原因代码和下一步提示，原样带出去
        raise OpError(getattr(exc, "code", "invalid_argument"), str(exc), getattr(exc, "hint", "")) from exc


def _audit(name: str, principal: Principal, args: dict, result: dict, conn=None) -> None:
    db.add_op_log(op=name, via=principal.via, actor=principal.open_id, project=result.get("project", ""),
                  target=result.get("ref", ""), args=_digest(args), conn=conn)


def _digest(args: dict) -> str:
    return json.dumps({k: (v[:200] if isinstance(v, str) else v) for k, v in args.items()},
                      ensure_ascii=False, default=str)[:1000]


# ── 参数：按 schema 宽松转换，错误写明字段 ─────────────────────────────

def coerce_args(args: dict, found: Op, warnings: list | None = None) -> dict:
    """Unknown fields are dropped (noted in `warnings`), empty optional values are dropped, types are coerced."""
    out = {}
    for key, value in args.items():
        schema = found.params.get(key)
        if schema is None:
            if warnings is not None:
                warnings.append(f"已忽略未知参数 {key}")
            continue
        if value is None or value == "" and schema.get("type") != "string":
            continue
        out[key] = coerce(value, schema, key)
    for key in found.required:
        if key not in out or out[key] in ("", []):
            raise OpError("invalid_argument", f"缺少必填参数 {key}。")
    return out


def coerce(value, schema, name):
    kind = schema.get("type")
    if kind == "integer":
        if isinstance(value, bool):
            raise OpError("invalid_argument", f"参数 {name} 应为整数。")
        if isinstance(value, str) and re.fullmatch(r"\s*#?[TtFfSsRrWw]?\d{1,18}\s*", value):
            value = int(re.sub(r"\D", "", value))
        if not isinstance(value, int):
            raise OpError("invalid_argument", f"参数 {name} 应为整数，收到 {value!r}。")
        return value
    if kind == "boolean":
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        if not isinstance(value, bool):
            raise OpError("invalid_argument", f"参数 {name} 应为 true 或 false。")
        return value
    if kind == "string":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise OpError("invalid_argument", f"参数 {name} 应为字符串。")
        if "enum" in schema and value not in schema["enum"]:
            raise OpError("invalid_argument", f"参数 {name} 的取值 {value!r} 无效。",
                          "可选值：" + "、".join(schema["enum"]))
        if len(value) > schema.get("maxLength", 4000):
            raise OpError("invalid_argument", f"参数 {name} 过长。")
        return value
    if kind == "object":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        if not isinstance(value, dict):
            raise OpError("invalid_argument", f"参数 {name} 应为 JSON 对象。")
        return value
    if kind == "array":
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                value = parsed if isinstance(parsed, list) else [value]
            except ValueError:
                value = [value]
        if not isinstance(value, list):
            raise OpError("invalid_argument", f"参数 {name} 应为数组。")
        if len(value) > schema.get("maxItems", 50):
            raise OpError("invalid_argument", f"参数 {name} 最多 {schema.get('maxItems', 50)} 项。")
        item_schema = schema.get("items", {})
        return [coerce(v, item_schema, f"{name}[{i}]") if item_schema.get("type") else v for i, v in enumerate(value)]
    return value
