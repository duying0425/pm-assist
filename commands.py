"""斜杠命令注册表：消息分发、权限、私聊限制、/help 和打错命令时的建议共用一张表。

新增命令只需在 main.py 的「命令表」区块用 ``@commands.command(...)`` 登记一次 handler：
登记顺序就是 /help 的顺序；帮助块（**标题** 开头、每行一个用法）同时用于 /help、/help 命令、
/命令 help 和用法提示，帮助块里写到的 ``/命令 子命令`` 就是会被建议的子命令。

像命令的消息（见 ``parse``）一律不进 AI：不认识的命令、打错的子命令、多带的参数都回提示。
本模块只依赖标准库；需要台账和飞书的步骤（项目解析、群聊自动绑定、发送）留在 main.py。
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Union

PUBLIC, ACTIVE, STAFF, ADMIN = "public", "active", "staff", "admin"
_LEVEL_ROLES = {
    ACTIVE: ("member", "pm", "super_admin"),
    STAFF: ("pm", "super_admin"),
    ADMIN: ("super_admin",),
}

HELP_HEADER = "**pm-assist 命令帮助**\n\n群聊请先 @机器人，再输入命令。"
INACTIVE_FOOTER = "注册并通过审批后可使用更多功能。"
AI_HINT = "发 /help 查看全部命令；想和 AI 对话，去掉开头的 / 再发。"
INACTIVE_HINT = "发 /help 查看可用命令。"
STAFF_ONLY = "此命令仅限项目经理PM和管理员使用。"
_INACTIVE_REPLIES = {
    "pending": "你的注册申请正在等待管理员审批，批准后即可使用全部功能。",
    "rejected": "你的注册申请已被拒绝，如有疑问请联系管理员。",
}
NOT_REGISTERED = "你尚未注册，请发送 /start 开始注册。"
LONG_HELP = 1200  # 用法提示超过这个长度时只给「发 /x help」的指引，不刷整屏

Reply = Union[str, dict, None]  # handler 的返回：文本、卡片，或已自行发送时为 None


# ── 数据结构 ──────────────────────────────────────────────

@dataclass(frozen=True)
class Parsed:
    """一条像命令的消息。name 是小写命令名（斜杠后不是字母数字时为空），token 是提示里显示的命令词。"""
    name: str
    token: str
    rest: str
    args: tuple[str, ...]

    @property
    def text(self) -> str:
        """交给 handler 的规范化文本：半角斜杠 + 小写命令名 + 原样参数。"""
        return f"/{self.name}" + (f" {self.rest}" if self.rest else "")


@dataclass(frozen=True)
class Command:
    name: str
    handler: Callable[["Invocation"], Awaitable[Reply]]
    level: str
    summary: str
    help: str | Callable[[str], str]
    subcommands: tuple[str, ...] = ()
    takes_args: bool = True
    free_text: bool = False
    p2p_only: bool = False
    uses_project: bool = False
    needs_bound_project: bool = False
    aliases: tuple[str, ...] = ()

    def help_block(self, role: str) -> str:
        """该角色看到的帮助块；返回空串表示 /help 里不显示。"""
        return self.help(role) if callable(self.help) else self.help

    def usage(self, role: str) -> str:
        return self.help_block(role) or f"/{self.name}：{self.summary}"

    def visible_subcommands(self, role: str) -> list[str]:
        """该角色帮助块里写到的子命令，用来给打错的子命令找建议。"""
        mentioned = mentioned_subcommands(self, role)
        return [sub for sub in self.subcommands if sub in mentioned]


@dataclass
class Invocation:
    command: Command
    text: str
    rest: str
    args: list[str]
    chat_id: str
    chat_type: str
    user: dict
    project: str | None = None

    @property
    def open_id(self) -> str:
        return self.user.get("open_id", "")

    @property
    def role(self) -> str:
        return self.user.get("role", "unknown")

    @property
    def usage(self) -> str:
        return self.command.usage(effective_role(self.user))


# ── 注册 ──────────────────────────────────────────────

_REGISTRY: dict[str, Command] = {}
_ALIASES: dict[str, str] = {}


def command(name: str, *, level: str, summary: str, help: str | Callable[[str], str],
            subcommands: Iterable[str] = (), takes_args: bool = True, free_text: bool = False,
            p2p_only: bool = False, uses_project: bool = False, needs_bound_project: bool = False,
            aliases: Iterable[str] = ()):
    """装饰器：登记一个命令。登记顺序即 /help 顺序。"""
    if level not in (PUBLIC, ACTIVE, STAFF, ADMIN):
        raise ValueError(f"unknown command level: {level}")

    def register(handler):
        cmd = Command(name=name.lower(), handler=handler, level=level, summary=summary, help=help,
                      subcommands=tuple(s.lower() for s in subcommands), takes_args=takes_args,
                      free_text=free_text, p2p_only=p2p_only, uses_project=uses_project or needs_bound_project,
                      needs_bound_project=needs_bound_project, aliases=tuple(a.lower() for a in aliases))
        for key in (cmd.name, *cmd.aliases):
            if key in _REGISTRY or key in _ALIASES:
                raise ValueError(f"command already registered: /{key}")
        _REGISTRY[cmd.name] = cmd
        _ALIASES.update({alias: cmd.name for alias in cmd.aliases})
        return handler

    return register


def lookup(name: str) -> Command | None:
    name = (name or "").lower()
    return _REGISTRY.get(_ALIASES.get(name, name))


def all_commands() -> list[Command]:
    return list(_REGISTRY.values())


# ── 权限 ──────────────────────────────────────────────

def is_active(user: dict) -> bool:
    return user.get("status") == "active" and user.get("role") in _LEVEL_ROLES[ACTIVE]


def effective_role(user: dict) -> str:
    """未激活的账号一律按未注册看帮助。"""
    return user.get("role", "unknown") if is_active(user) else "unknown"


def allowed(cmd: Command, user: dict) -> bool:
    return cmd.level == PUBLIC or (is_active(user) and user.get("role") in _LEVEL_ROLES[cmd.level])


def available(user: dict) -> list[Command]:
    return [cmd for cmd in _REGISTRY.values() if allowed(cmd, user)]


def inactive_reply(user: dict) -> str:
    return _INACTIVE_REPLIES.get(user.get("status", ""), NOT_REGISTERED)


def denied_reply(cmd: Command, user: dict) -> str:
    if not is_active(user):
        return inactive_reply(user)
    if cmd.level == ADMIN:
        return f"无权限：/{cmd.name} 命令仅限管理员使用。"
    return STAFF_ONLY


# ── 解析 ──────────────────────────────────────────────

_SLASHES = "/／"
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_PATH_LIKE = re.compile(r"[/／]|\.\w")   # 第一个词里还有斜杠，或像 a.md、example.com：是路径或网址，不是命令
_PUNCT_ONLY = re.compile(r"[\s。．.,，、!！?？~～…]*")


def parse(text: str) -> Parsed | None:
    """消息像命令就返回 Parsed，否则 None（交给 AI）。"""
    text = (text or "").strip()
    if not text or text[0] not in _SLASHES:
        return None
    body = text[1:]
    if not body:
        return Parsed("", "", "", ())
    if body[0].isspace():
        return None
    first = body.split(maxsplit=1)[0]
    if _PATH_LIKE.search(first):
        return None
    match = _NAME.match(body)
    name = match.group(0).lower() if match else ""
    rest = (body[match.end():] if match else body[len(first):]).strip()
    if _PUNCT_ONLY.fullmatch(rest):
        rest = ""
    return Parsed(name, name or first, rest, tuple(rest.split()))


# ── 建议 ──────────────────────────────────────────────

def distance(a: str, b: str) -> int:
    """Damerau–Levenshtein（OSA）：相邻字母颠倒算一步。"""
    a, b = a.lower(), b.lower()
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[len(b)]


def _tolerance(word: str) -> int:
    return 1 if len(word) <= 4 else 2 if len(word) <= 8 else 3


def suggest(word: str, names: Iterable[str], limit: int = 3) -> list[str]:
    """按编辑距离给出最接近的几个；前缀互含（/sched、/todos）也算接近。"""
    word = (word or "").lower()
    if not word:
        return []
    scored = []
    for order, name in enumerate(dict.fromkeys(names)):
        d = distance(word, name)
        prefix = (len(word) >= 3 and name.startswith(word)) or (len(name) >= 3 and word.startswith(name))
        if d <= _tolerance(word) or prefix:
            scored.append((d, abs(len(name) - len(word)), order, name))
    return [name for *_, name in sorted(scored)[:limit]]


def mentioned_subcommands(cmd: Command, role: str) -> set[str]:
    """帮助块里写到的 `/命令 子命令`（`a|b` 拆开）。"""
    found: set[str] = set()
    pattern = r"`/" + re.escape(cmd.name) + r" ([A-Za-z|]+)"
    for words in re.findall(pattern, cmd.help_block(role)):
        found.update(word.lower() for word in words.split("|") if word)
    return found


# ── 回复文本 ──────────────────────────────────────────────

def _command_names(user: dict) -> list[str]:
    return [key for cmd in available(user) for key in (cmd.name, *cmd.aliases)]


def unknown_reply(token: str, user: dict) -> str:
    """不认识的命令：在该用户能用的命令里给最接近的几个。"""
    hint = AI_HINT if is_active(user) else INACTIVE_HINT
    if not token:
        return f"这不是一个命令。{hint}"
    names = suggest(token, _command_names(user))
    if not names:
        return f"没有 /{token} 这个命令。{hint}"
    lines = [f"没有 /{token} 这个命令。你是不是想用："]
    lines += [f"- `/{name}` {lookup(name).summary}" for name in names]
    lines.append(hint)
    return "\n".join(lines)


def _usage_or_pointer(cmd: Command, role: str) -> str:
    usage = cmd.usage(role)
    return usage if len(usage) <= LONG_HELP else f"发 /{cmd.name} help 查看全部用法。"


def _subcommand_error(cmd: Command, sub: str, role: str) -> str:
    near = suggest(sub, cmd.visible_subcommands(role))
    hint = f"，你是不是想用 {'、'.join(f'/{cmd.name} {s}' for s in near)}？" if near else "。"
    return f"/{cmd.name} 没有 {sub} 这个用法{hint}\n\n{_usage_or_pointer(cmd, role)}"


def _looks_like_typo(cmd: Command, args: tuple[str, ...], role: str) -> str | None:
    """free_text 命令（如 /todo 后面可以直接写正文）：只有「一个英文词像子命令、后面没别的或只有编号」才算打错。"""
    first = args[0]
    if not re.fullmatch(r"[A-Za-z]+", first) or not all(a.isdigit() for a in args[1:]):
        return None
    near = suggest(first, cmd.visible_subcommands(role), limit=1)
    return near[0] if near else None


def check(cmd: Command, parsed: Parsed, user: dict, chat_type: str) -> str | None:
    """权限、私聊、`help`、多余参数和子命令检查。返回拦截回复，或 None 表示交给 handler。"""
    if not allowed(cmd, user):
        return denied_reply(cmd, user)
    if cmd.p2p_only and chat_type != "p2p":
        return f"请在私聊中使用 /{cmd.name}。"
    role = effective_role(user)
    args = parsed.args
    if len(args) == 1 and args[0].lower() == "help":
        return cmd.usage(role)
    if args and not cmd.takes_args:
        return f"/{cmd.name} 后面不用带参数，直接发 /{cmd.name}。\n\n{_usage_or_pointer(cmd, role)}"
    if args and cmd.subcommands and args[0].lower() not in (*cmd.subcommands, "help"):
        if not cmd.free_text:
            return _subcommand_error(cmd, args[0], role)
        near = _looks_like_typo(cmd, args, role)
        if near:
            return (f"没有执行：{args[0]} 像是 /{cmd.name} {near} 打错了。如果不是，请把内容写得更完整一些再发。"
                    f"\n\n{_usage_or_pointer(cmd, role)}")
    return None


def help_for(word: str, user: dict) -> str:
    """/help 命令名：只看一个命令的用法。"""
    token = (word or "").lstrip(_SLASHES)
    cmd = lookup(token)
    if cmd is None:
        # 像打错的命令名就给建议；`/help me` 这类就是要帮助，给完整帮助
        names = suggest(token, _command_names(user))
        return unknown_reply(token, user) if names else help_text(user)
    if not allowed(cmd, user):
        return denied_reply(cmd, user)
    return cmd.usage(effective_role(user))


def _split_block(block: str) -> tuple[str | None, str]:
    match = re.match(r"\*\*(.+?)\*\*\n\n(.*)", block, re.S)
    return (match.group(1), match.group(2)) if match else (None, block)


def help_text(user: dict) -> str:
    """完整 /help：按登记顺序列出当前账号可用命令的帮助块，相邻同标题的合成一节。"""
    role = effective_role(user)
    sections: list[tuple[str | None, list[str]]] = []
    for cmd in available(user):
        block = cmd.help_block(role)
        if not block:
            continue
        title, body = _split_block(block)
        if title is not None and sections and sections[-1][0] == title:
            sections[-1][1].append(body)
        else:
            sections.append((title, [body]))
    parts = [HELP_HEADER] + [(f"**{title}**\n\n" if title else "") + "\n".join(bodies) for title, bodies in sections]
    if not is_active(user):
        parts.append(INACTIVE_FOOTER)
    return "\n\n".join(parts)
