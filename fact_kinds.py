"""事项的五类（v1.41.0）：风险问题、依赖、里程碑、决策、项目知识。待办另算一类，单独存（todos 表）。

``facts.type`` 只有这五种，名字、说明、归哪几组、谁能查到都只在这里写一份。人在项目里的角色记在干系人
（stakeholders.py），单位、部门和人员在组织结构（people.py），都不记成事项。

本模块不在顶部 import db：db、access、wording 都要用这份定义。
"""
from __future__ import annotations

import re
from typing import NamedTuple


class Kind(NamedTuple):
    name: str        # facts.type
    label: str
    hint: str


KINDS = (
    Kind("risk", "风险问题", "可能出事的、已经出事的、卡住的"),
    Kind("dependency", "依赖", "等别人给资料、接口或答复"),
    Kind("milestone", "里程碑", "关键节点"),
    Kind("decision", "决策", "几个做法里选定的，以后可能会改"),
    Kind("knowledge", "项目知识", "谁负责什么、范围、流程这类固定情况"),
)
TODO = Kind("todo", "待办", "要有人去做的事，做完就关")
TYPES = tuple(kind.name for kind in KINDS)
LABELS = {kind.name: kind.label for kind in KINDS}
RISKS = ("risk", "dependency")                 # 要盯着、能关闭、能挂待办的；/risk 列的也是这两种
MEMBER_TYPES = ("milestone", "knowledge")      # 项目成员和群聊里能查到的（access.fact_types）
ORDER = "CASE type " + " ".join(f"WHEN '{name}' THEN {n}" for n, name in enumerate(TYPES)) + f" ELSE {len(TYPES)} END"

# 给模型的说明：资料提取和对话用同一段
TYPES_FOR_MODEL = ("type 只取 risk（风险问题：可能出事的、已经出事的、卡住的）、dependency（依赖：等别人给资料、接口或答复）、"
                   "milestone（里程碑，due_date 写计划日期）、decision（决策：几个做法里选定的，以后可能会改）、"
                   "knowledge（项目知识：谁负责什么、范围、流程、对客户的承诺、验收标准这类固定情况，不是技术细节）。"
                   "只说谁负责什么、什么不归我方的是 knowledge，不是 decision")
CHAT_RULE = ("## 事项归哪一类\n- 记事项时" + TYPES_FOR_MODEL + "。\n"
             "- 人员、客户和组织的信息不记成事项，用 link_person、update_profile。\n"
             "- 新待办是为已有的某条事项做的，带上 source_fact_id（事项编号）；是为里程碑做的带 plan_id。")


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
    import db

    facts = [fact for number in mentioned(*texts) if (fact := db.get_fact(number)) and fact["project"] == project]
    return link(facts[0]) if len(facts) == 1 else {}


def described() -> list[dict]:
    return [kind._asdict() for kind in (TODO, *KINDS)]


def board(facts: list[dict], todos: list[dict]) -> list[dict]:
    """后台「项目记忆」的一份清单：每条带编号（F12、T31）、类别，以及待办和事项的对应关系。

    待办填了来源或里程碑的按填的算；没填的，看标题和备注里写到的编号（只认同一个项目的）。"""
    entries = {fact["id"]: {**fact, "ref": f"F{fact['id']}", "kind": fact["type"], "todos": []} for fact in facts}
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
