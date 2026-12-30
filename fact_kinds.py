"""事项归成五类（v1.40.0）：风险问题、依赖、里程碑、决策、项目知识。待办另算一类，单独存（todos 表）。

``facts.type`` 里的 11 种照旧，已经记下的不改；后台「项目记忆」页按这五类显示，五类的名字和说明只在这里写一份。
项目打开 ``memory_five_kinds`` 以后，新记的事项也只归这五类，新待办说到了哪条事项就挂到哪条下面；没打开的一切照旧。

流程仍记成 process：它和决策一样，项目成员和群聊里查不到，改记成知识会让原来看不到的人看到。
"""
from __future__ import annotations

import re
from typing import NamedTuple

import db
import settings


class Kind(NamedTuple):
    name: str                  # 也是新增时记成的 facts.type
    label: str
    hint: str
    types: tuple[str, ...]     # 归在这一类里的 facts.type


KINDS = (
    Kind("risk", "风险问题", "可能出事的、已经出事的、卡住的", ("risk", "issue", "blocker")),
    Kind("dependency", "依赖", "等别人给资料、接口或答复", ("dependency",)),
    Kind("milestone", "里程碑", "关键节点", ("milestone",)),
    Kind("decision", "决策", "几个做法里选定的，以后可能会改", ("decision",)),
    Kind("knowledge", "项目知识", "谁负责什么、范围、流程这类固定情况", ("knowledge", "process", "team", "client", "org")),
)
TODO = Kind("todo", "待办", "要有人去做的事，做完就关", ())
_OF = {name: kind for kind in KINDS for name in kind.types}
_KEEP = ("process",)

FIVE = settings.define(
    "memory_five_kinds", group="待审建议", label="新记的事项只归五类", kind="bool", default=False, per_project=True,
    description="打开后，这个项目新记的事项只归风险问题、依赖、里程碑、决策、项目知识五类，不再细分问题、阻塞、人员、客户、组织；"
                "新待办说到了哪条事项（F 编号），就挂到那条下面。已经记下的不变。后台「项目记忆」页开不开都按五类显示。")

# 给模型的说明：打开了的项目用它代替原来那 11 种
TYPES_FOR_MODEL = ("type 只取 risk（风险问题：可能出事的、已经出事的、卡住的）、dependency（依赖：等别人给资料、接口或答复）、"
                   "milestone（里程碑，due_date 写计划日期）、decision（决策：几个做法里选定的，以后可能会改）、"
                   "knowledge（项目知识：谁负责什么、范围、对客户的承诺、验收标准这类固定情况，不是技术细节）、"
                   "process（项目知识里的流程：做事的固定步骤和规矩）。只说谁负责什么、什么不归我方的是 knowledge，不是 decision")
CHAT_RULE = ("## 事项归哪一类\n- 记事项时" + TYPES_FOR_MODEL + "。\n"
             "- 人员、客户和组织的信息不记成事项，用 link_person、update_profile。\n"
             "- 新待办是为已有的某条事项做的，带上 source_fact_id（事项编号）；是为里程碑做的带 plan_id。")


def on(project: str | None) -> bool:
    return bool(project) and bool(FIVE.get(project=project))


def of(type_: str) -> Kind:
    return _OF.get(type_, KINDS[-1])


def entry_type(type_: str, project: str | None) -> str:
    """新记一条时存成哪个 type。"""
    return type_ if type_ in _KEEP or not on(project) else of(type_).name


def alike(type_: str, project: str | None) -> tuple[str, ...]:
    """查重时要一起比的 type。"""
    return of(type_).types if on(project) else (type_,)


# ── 待办是为哪条事项做的 ─────────────────────────────────────────

# 前后是字母、数字的不算（PDF12、F12A）；中文也算「单词字符」，不能用 \b
_MENTION = re.compile(r"(?<![0-9A-Za-z])F(\d{1,9})(?![0-9A-Za-z])")


def mentioned(*texts) -> list[int]:
    """文字里写到的事项编号（F12），按出现的先后，不重复。"""
    return list(dict.fromkeys(int(number) for text in texts for number in _MENTION.findall(str(text or ""))))


def link(fact: dict) -> dict:
    """挂到这条事项下面，待办里要填哪一栏。"""
    return {"plan_id" if fact["type"] == "milestone" else "source_fact_id": fact["id"]}


def link_from_text(project: str, *texts) -> dict:
    """新待办里只写到一条本项目的事项时挂上去；写到几条的不替人选，后台按编号都认得出来。"""
    facts = [fact for number in mentioned(*texts) if (fact := db.get_fact(number)) and fact["project"] == project]
    return link(facts[0]) if len(facts) == 1 else {}


def described() -> list[dict]:
    return [{"name": kind.name, "label": kind.label, "hint": kind.hint} for kind in (TODO, *KINDS)]


def board(facts: list[dict], todos: list[dict]) -> list[dict]:
    """后台「项目记忆」的一份清单：每条带编号（F12、T31）、类别，以及待办和事项的对应关系。

    待办填了来源或里程碑的按填的算；没填的，看标题和备注里写到的编号（只认同一个项目的）。"""
    entries = {fact["id"]: {**fact, "ref": f"F{fact['id']}", "kind": of(fact["type"]).name, "todos": []} for fact in facts}
    rows = []
    for todo in todos:
        chosen = [todo[key] for key in ("source_fact_id", "plan_id") if todo.get(key)]
        numbers = [number for number in chosen or mentioned(todo["title"], todo["body"])
                   if number in entries and entries[number]["project"] == todo["project"]]
        ref = f"T{todo['id']}"
        rows.append({**todo, "ref": ref, "kind": TODO.name, "facts": [f"F{number}" for number in numbers],
                     "by_text": bool(numbers) and not chosen})
        for number in numbers:
            entries[number]["todos"].append(ref)
    return [*entries.values(), *rows]
