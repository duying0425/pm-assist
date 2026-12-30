"""项目档案：按栏目存的项目框架（定位、客户、阶段、目标、范围、关注点、术语、例会、权威资料……）。

栏目在本模块顶部用 ``define(...)`` 声明一次（照 ``settings.define`` 的写法）；校验、后台档案页、``/profile``、
注入格式都从声明来，新增栏目只加一处声明，不改 main.py、web_admin.py、admin.html。

档案只放框架信息：里程碑、风险、决策、待办仍进台账，人仍进人员树，人和项目的关系进项目干系人
（stakeholders.py）。值只由人写或确认：

- 后台项目页、``/profile set`` 直接写（``save`` / ``update``，记入 ``project_profile_changes``）；
- 其余来源（对话中模型提议，以后的起草档案、吸收）作为 ledger 目标 ``profile``（kind ``update_profile``）
  进待审队列，点「入库」才写。

注入：``for_consumer(project, consumer, viewer)`` 按栏目声明的 ``inject``（消费方）和 ``visible``（谁能看）
过滤，总长受 ``profile_prompt_chars`` 限制；对话、吸收、分拣、汇报都用它，不各写一份。谁按什么眼光看
（``viewer``）只由 ``access.profile_viewer`` 判断。档案完全为空的项目不注入任何内容，所以已有项目在有人
填写档案之前对话行为不变。设计见 Claude 文档《pm-assist 冷启动改善方案》「项目档案」。
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import access
import db
import settings

GROUP = "项目启动"
KINDS = ("text", "choice", "lines", "records")
CONSUMERS = ("agent", "absorb", "routing", "report")
VIEWERS = ("member", "pm")
_SPLIT = re.compile(r"[\n；;]+")
_COLUMN_SPLIT = re.compile(r"\s*[|｜]\s*")

PROMPT_CHARS = settings.define(
    "profile_prompt_chars", group=GROUP, label="档案注入字数", kind="int", default=1500, minimum=300,
    maximum=8000, unit="字",
    description="对话（以及以后的吸收、分拣、汇报）里附带的项目档案和关键干系人最多多少字；超出的部分截掉，"
                "完整档案在后台项目页和 /profile 查看。")
INJECT = settings.define(
    "profile_inject", group=GROUP, label="对话附带项目档案", kind="bool", default=True, per_project=True,
    description="对话时把本项目已填的档案和干系人附给助手。档案为空的项目本来就不附带；"
                "关掉后档案只在后台和 /profile 里看，助手对话不使用。可在项目页按项目设置。")


class ProfileError(ValueError):
    """栏目拒绝的值或找不到的栏目；消息原样给人看（模型拿到也能据此改正）。"""


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str
    description: str = ""
    limit: int = 0                        # text：最多几个字；lines / records：最多几行
    line_chars: int = 120                 # lines / records：每行（每格）最多几个字
    choices: tuple[str, ...] | Callable[[], tuple[str, ...]] = ()
    columns: tuple[tuple[str, str], ...] = ()   # records：((键, 名称), …)，第一列必填
    check: Callable[[str], str | None] | None = None   # lines：每行的格式检查，返回错误说明
    ask: str = ""                         # 问答建档的问法（P5b 起用）
    required: bool = False                # 算进就绪度（P5b 起用）
    inject: tuple[str, ...] = CONSUMERS
    visible: tuple[str, ...] = VIEWERS
    placeholder: str = ""
    draft: bool = False                   # 能从资料里起草（bootstrap.py）；PM 自己的偏好、要人指定的不起草
    latest: bool = False                  # 会随时间变：几份资料合并时新的在前；其余按资料的重要程度

    def options(self) -> tuple[str, ...]:
        return tuple(self.choices()) if callable(self.choices) else tuple(self.choices)

    # ── 校验 ──
    def parse(self, raw: Any) -> Any:
        """把提交的值（文本、清单或已存的值）转换成存储值；不合格时抛 ProfileError。空值抛错（清空走 clear）。"""
        if self.kind in ("text", "choice"):
            text = str(raw if raw is not None else "").strip()
            if not text:
                raise ProfileError(f"「{self.label}」不能为空。")
            if self.kind == "choice":
                if text not in self.options():
                    raise ProfileError(f"「{self.label}」可选：" + "、".join(self.options()))
                return text
            text = re.sub(r"[ \t　]+", " ", text)
            if len(text) > self.limit:
                raise ProfileError(f"「{self.label}」不超过 {self.limit} 字（现在 {len(text)} 字）。")
            return text
        rows = _rows(raw)
        if not rows:
            raise ProfileError(f"「{self.label}」至少写一行。")
        if len(rows) > self.limit:
            raise ProfileError(f"「{self.label}」最多 {self.limit} 行（现在 {len(rows)} 行）。")
        if self.kind == "lines":
            lines = list(dict.fromkeys(" ".join(str(row).split()) for row in rows))
            for line in lines:
                if len(line) > self.line_chars:
                    raise ProfileError(f"「{self.label}」每行不超过 {self.line_chars} 字：{line[:20]}…")
                problem = self.check(line) if self.check else None
                if problem:
                    raise ProfileError(f"「{self.label}」{problem}：{line[:30]}")
            return lines
        records = []
        for row in rows:
            cells = _cells(row, self.columns)
            if not cells[self.columns[0][0]]:
                raise ProfileError(f"「{self.label}」每行先写{self.columns[0][1]}。")
            if any(len(value) > self.line_chars for value in cells.values()):
                raise ProfileError(f"「{self.label}」每格不超过 {self.line_chars} 字。")
            records.append(cells)
        return records

    # ── 显示 ──
    def inline(self, value: Any) -> str:
        """一行显示（提示词、待审建议卡）。"""
        if self.kind == "lines":
            return "；".join(value)
        if self.kind == "records":
            return "；".join(self._record(row) for row in value)
        return str(value)

    def editable(self, value: Any) -> str:
        """编辑框里的文本：每行一条；records 每格用 | 分开。"""
        if value is None:
            return ""
        if self.kind == "lines":
            return "\n".join(value)
        if self.kind == "records":
            return "\n".join(" | ".join(row.get(key, "") for key, _ in self.columns) for row in value)
        return str(value)

    def _record(self, row: dict) -> str:
        (first, _), rest = self.columns[0], self.columns[1:]
        extras = "；".join(f"{label}：{row[key]}" for key, label in rest if row.get(key))
        return row.get(first, "") + (f"（{extras}）" if extras else "")

    def describe(self) -> dict:
        return {"key": self.key, "label": self.label, "kind": self.kind, "description": self.description,
                "limit": self.limit, "line_chars": self.line_chars, "choices": list(self.options()),
                "columns": [list(column) for column in self.columns], "ask": self.ask, "required": self.required,
                "inject": list(self.inject), "visible": list(self.visible), "placeholder": self.placeholder}


def _rows(raw: Any) -> list:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in _SPLIT.split(raw) if part.strip()]
    if isinstance(raw, (list, tuple)):
        return [item for item in raw if (item.strip() if isinstance(item, str) else item)]
    raise ProfileError("值应为文本或清单。")


def _cells(row: Any, columns: tuple[tuple[str, str], ...]) -> dict:
    if isinstance(row, dict):
        values = [str(row.get(key) or "") for key, _ in columns]
    elif isinstance(row, (list, tuple)):
        values = [str(item or "") for item in row]
    else:
        values = _COLUMN_SPLIT.split(str(row))
    if len(values) > len(columns):  # 多出的格并进最后一格
        values = values[:len(columns) - 1] + [" ".join(values[len(columns) - 1:])]
    values += [""] * (len(columns) - len(values))
    return {key: " ".join(value.split()) for (key, _), value in zip(columns, values)}


_FIELDS: dict[str, Field] = {}
_HOOKS: dict[str, list[Callable]] = {}


def on_change(key: str):
    """登记某一栏改动后的处理：fn(项目, 旧值, 新值（清空为 None）, 操作人, conn)，和这次改动在同一事务里。"""
    def register(fn):
        _HOOKS.setdefault(key, []).append(fn)
        return fn
    return register


def define(key: str, *, label: str, kind: str, description: str = "", limit: int = 0, line_chars: int = 120,
           choices=(), columns=(), check=None, ask: str = "", required: bool = False,
           inject=CONSUMERS, visible=VIEWERS, placeholder: str = "", draft: bool = False,
           latest: bool = False) -> Field:
    """登记一个档案栏目。声明有误（类型、消费方、可见性、上限）在导入时就报错。"""
    if kind not in KINDS:
        raise ValueError(f"profile field {key}: unknown kind {kind!r}")
    if kind == "choice" and not choices:
        raise ValueError(f"profile field {key}: choice needs choices")
    if kind == "records" and not columns:
        raise ValueError(f"profile field {key}: records needs columns")
    if kind != "choice" and limit <= 0:
        raise ValueError(f"profile field {key}: limit must be positive")
    if set(inject) - set(CONSUMERS) or set(visible) - set(VIEWERS) or "pm" not in visible:
        raise ValueError(f"profile field {key}: bad inject/visible")
    item = Field(key=key, label=label, kind=kind, description=description, limit=limit, line_chars=line_chars,
                 choices=choices if callable(choices) else tuple(choices),
                 columns=tuple((str(k), str(l)) for k, l in columns), check=check, ask=ask, required=required,
                 inject=tuple(inject), visible=tuple(visible), placeholder=placeholder, draft=draft,
                 latest=latest)
    existing = _FIELDS.get(key)
    if existing is not None and (existing.kind, existing.label) != (item.kind, item.label):
        raise ValueError(f"profile field {key} is already declared differently")
    _FIELDS[key] = item
    return item


def fields() -> list[Field]:
    return list(_FIELDS.values())


def lookup(ref: str) -> Field:
    """按键、名称或名称里唯一的一段找栏目（「阶段」→ 当前阶段）。"""
    ref = str(ref or "").strip()
    if ref in _FIELDS:
        return _FIELDS[ref]
    exact = [item for item in _FIELDS.values() if item.label == ref]
    if exact:
        return exact[0]
    partial = [item for item in _FIELDS.values() if ref and ref in item.label]
    if len(partial) == 1:
        return partial[0]
    names = "、".join(f"{item.label}（{item.key}）" for item in _FIELDS.values())
    raise ProfileError(f"没有栏目「{ref}」。可用栏目：{names}")


def _relative_path(line: str) -> str | None:
    parts = line.replace("\\", "/").split("/")
    if line.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", line) or ".." in parts:
        return "写工作区里的相对路径"
    return None


def _glossary(line: str) -> str | None:
    return None if re.search(r"\S\s*[=＝]\s*\S", line) else "写成「简称=全称」"


# ── 首版栏目（《冷启动改善方案》「项目档案」）。顺序即显示和注入顺序。 ──
define("summary", label="一句话定位与交付", kind="text", limit=120, required=True, draft=True,
       ask="这个项目一句话是做什么、交付什么的？", placeholder="例：为某车企开发 L2+ 行泊一体域控软件，交付量产版本")
define("client", label="客户或甲方", kind="text", limit=60, required=True, draft=True,
       ask="客户是哪家？没有就写「内部项目」。", placeholder="单位名称；内部项目写「内部项目」")
define("phase", label="当前阶段", kind="choice", required=True, draft=True, latest=True, ask="现在处于哪个阶段？",
       choices=("立项", "需求", "设计", "开发", "联调测试", "验收", "量产维护", "收尾"),
       description="下一阶段门的日期作为里程碑记在台账里。")
define("goals", label="目标与验收标准", kind="lines", limit=5, required=True, draft=True, ask="做到什么算成功？",
       description="只写做成什么样算成功；计划里的中间节点是里程碑，不写在这里。")
define("deliverables", label="关键交付物", kind="lines", limit=8, draft=True, ask="交付给客户的主要东西有哪些？",
       description="约定要交付的成果；会上临时答应提供的材料不算。")
define("scope_out", label="明确不做的", kind="lines", limit=8, draft=True, ask="有没有合同或对外承诺之外、明确不做的？")
define("focus", label="PM 关注点", kind="lines", limit=5, ask="你最想让我盯住哪几类事？",
       description="写 3～5 条；资料吸收和早报排序以它为主要依据。", visible=("pm",))
define("ignore", label="不用管的内容和目录", kind="lines", limit=8, ask="哪些资料或内容不用管？",
       visible=("pm",), inject=("agent", "absorb", "routing"))
define("glossary", label="术语与简称", kind="lines", limit=20, line_chars=80, check=_glossary, draft=True,
       ask="这个项目常用哪些代号、简称？", placeholder="每行一条：简称=全称")
define("regular_meetings", label="例会", kind="records", limit=8, line_chars=60, draft=True, latest=True,
       ask="有哪些固定例会？",
       columns=(("name", "名称或关键词"), ("frequency", "频率"), ("attendees", "常规参会人")),
       placeholder="每行一个：周例会 | 每周一 | 张三、李四")
define("authoritative_docs", label="权威资料", kind="lines", limit=10, line_chars=200, check=_relative_path,
       ask="哪几份是以它为准的正式资料？", placeholder="每行一个工作区相对路径",
       description="起草档案时优先读，说法冲突时以它为准。", inject=("agent", "absorb"))
BACKGROUND_MOVED = "项目范围的预设已并入项目档案的「项目背景」栏：到 Web 后台项目页编辑，或用 /profile set 项目名 项目背景 内容。"
define("background", label="项目背景", kind="lines", limit=30, line_chars=500, inject=("agent",),
       placeholder="每行一条：每次对话都要知道的背景，例：客户要求所有对外文档用日文",
       description="每次对话都会附上的背景知识。原「预设」页里的项目预设已并入这里。")
define("layout", label="资料布局说明", kind="text", limit=300, inject=("agent", "absorb"),
       description="选填：工作区里哪个目录放什么。")


# ── 读写 ──────────────────────────────────────────────

def get(project: str, *, conn=None) -> dict[str, Any]:
    """{栏目键: 值}，只含已声明且已填的栏目。"""
    rows = db.get_profile(project, conn=conn)
    return {key: rows[key]["value"] for key in _FIELDS if key in rows}


def missing(project: str, *, required_only: bool = True) -> list[Field]:
    values = get(project)
    return [item for item in _FIELDS.values() if item.key not in values and (item.required or not required_only)]


def save(project: str, key: str, raw: Any, *, actor: str = "", source: str = "manual", source_ref: str = "",
         conn=None) -> bool:
    """校验后写一栏；值没变返回 False。权限由调用方检查（access.can_manage_project）。"""
    item = lookup(key)
    return _write(project, item, item.parse(raw), actor=actor, source=source, source_ref=source_ref, conn=conn)


def clear(project: str, key: str, *, actor: str = "", source: str = "manual", conn=None) -> bool:
    return _write(project, lookup(key), None, actor=actor, source=source, conn=conn)


def _write(project: str, item: Field, value: Any, *, actor: str, source: str, source_ref: str = "", conn=None) -> bool:
    """写（或 None 时清空）一栏并调登记的处理，同一事务；没有变化时什么都不做。"""
    with nullcontext(conn) if conn is not None else db.transaction(write=True) as conn:
        old = get(project, conn=conn).get(item.key)
        options = {"actor": actor, "source": source, "source_ref": source_ref, "conn": conn}
        done = (db.delete_profile_value(project, item.key, **options) if value is None else
                db.set_profile_value(project, item.key, value, **options))
        if done:
            for hook in _HOOKS.get(item.key, ()):
                hook(project, old, value, actor, conn)
    return done


def update(project: str, values: dict, *, actor: str = "", source: str = "manual") -> list[str]:
    """一次改多栏（后台表单）：先全部校验，再在一个事务里写；空值表示清空。返回实际改动的栏目名称。"""
    checked = []
    for key, raw in values.items():
        item = lookup(key)
        empty = raw is None or (isinstance(raw, str) and not raw.strip()) or (isinstance(raw, (list, tuple))
                                                                               and not _rows(raw))
        checked.append((item, None if empty else item.parse(raw)))
    changed = []
    with db.transaction(write=True) as conn:
        for item, value in checked:
            if _write(project, item, value, actor=actor, source=source, conn=conn):
                changed.append(item.label)
    return changed


def describe(project: str, viewer: str = "pm") -> list[dict]:
    """后台和 /profile 用：每个栏目的声明、当前值（编辑用文本和显示用文本）、来源和修改时间。"""
    rows = db.get_profile(project)
    result = []
    for item in _FIELDS.values():
        if viewer not in item.visible:
            continue
        row = rows.get(item.key)
        result.append({**item.describe(), "filled": row is not None,
                       "value": item.editable(row["value"]) if row else "",
                       "shown": item.inline(row["value"]) if row else "",
                       "source": row["source"] if row else "", "updated_at": row["updated_at"] if row else ""})
    return result


def history(project: str, limit: int = 50) -> list[dict]:
    rows = db.list_profile_changes(project, limit=limit)
    names = {}
    for row in rows:
        if row["actor"] and row["actor"] not in names:
            names[row["actor"]] = (db.get_user(row["actor"]) or {}).get("name") or row["actor"]
    result = []
    for row in rows:
        item = _FIELDS.get(row["key"])
        shown = (lambda value: "—" if value is None else (item.inline(value) if item else json.dumps(value,
                                                                                                    ensure_ascii=False)))
        result.append({"id": row["id"], "key": row["key"], "label": item.label if item else row["key"],
                       "old": shown(row["old_value"]), "new": shown(row["new_value"]), "source": row["source"],
                       "actor": names.get(row["actor"], "") or "系统", "at": settings._local(row["created_at"])})
    return result


# ── 注入 ──────────────────────────────────────────────

def for_consumer(project: str | None, consumer: str, viewer: str | None) -> str:
    """给某个消费方（agent / absorb / routing / report）的档案文本；viewer 来自 access.profile_viewer。

    档案和干系人都为空、viewer 为空或本项目关掉了档案注入时返回空串。PM 视角另附未填的必填栏目，
    提醒助手不知道就说不知道、不编造。"""
    if consumer not in CONSUMERS:
        raise ValueError(consumer)
    if not project or viewer not in VIEWERS or access.is_unbound(project) or not INJECT.get(project=project):
        return ""
    import stakeholders

    values = get(project)
    people = stakeholders.render(project, viewer)
    if not values and not people:
        return ""
    lines = [f"- {item.label}：{item.inline(values[item.key])}" for item in _FIELDS.values()
             if item.key in values and consumer in item.inject and viewer in item.visible]
    if people:
        lines += ["关键干系人：", *people]
        if viewer == "pm" and consumer == "agent":
            lines.append("以上只有角色和职责。问某人是谁、负责什么，或某件事该找谁时，再用 query_people 查一次，"
                         "名下有没完成的待办就一起说，快到期或已逾期的说清日期；没查过不要说没有待办。"
                         "问某件事该找谁、归谁管时，另外用 query_todos 按这件事的关键词查一次（keyword 只写最短的词，不带 owner），"
                         "有关的待办在别人名下也要说；已经有同样的待办，就不要再提议新建。")
    if placed := stakeholders.unit_lines(project, viewer, unplaced=False):
        lines += ["参与单位（按项目成员和干系人的归属）：", *placed]
    if viewer == "pm" and consumer == "agent":
        gaps = [item.label for item in _FIELDS.values() if item.required and item.key not in values]
        if gaps:
            lines.append(f"未填：{'、'.join(gaps)}。问到这些时如实说档案里没有，不要编造；需要时只问一个相关问题，"
                         "用户回答后可用 propose_ledger_changes 的 update_profile 提成待审建议。")
    return _clip("\n".join(lines), PROMPT_CHARS.get())


def _clip(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    cut = text[:budget].rsplit("\n", 1)[0] if "\n" in text[:budget] else text[:budget]
    return cut + "\n（档案较长，以上为节选；完整内容在后台项目页）"


# ── ledger 目标 profile（kind update_profile）。注册在 ledger.py，这里只放业务。 ──

def validate_change(op: str, raw: dict, project: str) -> dict:
    """{"field": 键或名称, "value": 值} → 待审建议的 payload；值与档案相同时退回（不入队）。"""
    try:
        item = lookup(raw.get("field") or raw.get("key"))
        value = item.parse(raw.get("value"))
    except ProfileError as exc:
        raise ValueError(str(exc)) from None
    current = get(project).get(item.key)
    if current == value:
        raise ValueError(f"档案里「{item.label}」已是这个值，不用再提。")
    return {"field": item.key, "value": value, "entity_title": item.label,
            "old_value": item.inline(current) if current is not None else "—", "section": "profile",
            "headline": f"项目档案 · {item.label}",
            "detail": f"{item.inline(current) if current is not None else '（未填）'} → {item.inline(value)}",
            "done_label": f"项目档案「{item.label}」"}


def apply_change(op: str, payload: dict, *, project: str, actor: str, conn) -> None:
    save(project, payload["field"], payload["value"], actor=actor, source="candidate", conn=conn)
    return None


def undo_change(op: str, payload: dict, *, project: str, target_id: int | None, actor: str, conn) -> None:
    """改回写入之前的值（原来没填就清空）；这一栏后来又改过的不动。"""
    import ledger

    item = lookup(payload["field"])
    last = next(iter(db.list_profile_changes(project, item.key, 1, conn=conn)), None)
    if not last or last["new_value"] != payload["value"]:
        raise ValueError(ledger.CHANGED_SINCE)
    _write(project, item, last["old_value"], actor=actor, source="undo", conn=conn)


def change_fingerprint(op: str, payload: dict) -> str:
    import ledger
    return f"profile:{payload['field']}:{ledger.digest(json.dumps(payload['value'], ensure_ascii=False))}"


# ── /profile ─────────────────────────────────────────

HELP = (
    "**项目档案**\n\n"
    "- `/profile [项目]` 查看项目档案和干系人（默认当前项目）\n"
    "- `/profile set 项目 栏目 值` 填写或修改一栏，多行用「；」分开（项目的 PM 和管理员）\n"
    "- `/profile clear 项目 栏目` 清空一栏\n\n"
    "栏目写名称或其中一段即可，如「阶段」。也可以在后台「项目」页编辑，干系人在那里登记。"
)


def command(user: dict, text: str, chat_type: str = "p2p") -> str:
    if not access.is_active_user(user):
        return "请先发 /start 加入项目。"
    parts = text.split(maxsplit=4)
    sub = parts[1].lower() if len(parts) > 1 else ""
    if sub in ("set", "clear"):
        if len(parts) < 4 or (sub == "set" and len(parts) < 5):
            return HELP
        project, ref = parts[2], parts[3]
        if chat_type != "p2p":
            return "请在私聊中修改项目档案。"
        if not access.can_manage_project(user, project) or not access.can_use_project(user, project):
            return f"只有「{project}」的 PM 和管理员可以修改它的档案。"
        try:
            item = lookup(ref)
            if sub == "clear":
                done = clear(project, item.key, actor=user["open_id"])
                return f"已清空「{project}」档案的「{item.label}」。" if done else f"「{item.label}」本来就是空的。"
            done = save(project, item.key, parts[4], actor=user["open_id"])
        except ProfileError as exc:
            return str(exc)
        return (f"已更新「{project}」档案的「{item.label}」：{item.inline(get(project)[item.key])}"
                if done else f"「{item.label}」已是这个值。")
    project = parts[1] if len(parts) > 1 else (user.get("project") or "")
    return show(user, project, chat_type)


def show(user: dict, project: str, chat_type: str = "p2p") -> str:
    viewer = access.profile_viewer(user, project, chat_type)
    record = db.get_project_by_name(project) if project else None
    if viewer is None or not record or not record["active"]:
        return "你还没有绑定项目，或没有这个项目的权限。发 /project 查看自己加入的项目。"
    import stakeholders

    rows = describe(project, viewer)
    filled = [row for row in rows if row["filled"]]
    lines = [f"**{project} · 项目档案**"]
    gaps = [row["label"] for row in rows if row["required"] and not row["filled"]]
    if gaps:
        lines[0] += f"（必填未填：{'、'.join(gaps)}）"
    for row in filled:
        lines.append(f"- **{row['label']}**：{row['shown']}")
    empty = [row["label"] for row in rows if not row["filled"] and not row["required"]]
    if not filled:
        lines.append("还没有填写。")
    if empty:
        lines.append(f"选填未填：{'、'.join(empty)}")
    people = stakeholders.render(project, viewer)
    lines += ["", "**干系人**", *(people or ["还没有登记。"])]
    if placed := stakeholders.unit_lines(project, viewer):
        lines += ["", "**参与单位**（按成员和干系人在组织结构里的归属）", *placed]
    if viewer == "pm":
        lines += ["", f"修改：`/profile set {project} 栏目 值`，或在后台「项目」页编辑（干系人在那里登记）。"]
    return "\n".join(lines)
