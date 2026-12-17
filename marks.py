"""服务端写进对话的标记，一处登记。

答复末尾的来源、修改预览、个人记忆备注，回放时加在消息前后的发送时间、工具记录，都是服务端写的，不是模型的话。
它们要是混进模型自己的答复或历史正文，模型就会照着学、照着抄。这里登记每一种标记，同一个 `strip` 用在三处：
答复出口（模型原话先剥一遍再拼服务端的页脚）、历史回放（存的是用户看到的全文，回放前剥成模型原话）、
较早对话的摘要输入。
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Mark:
    name: str
    pattern: re.Pattern
    tail: bool  # True：这一行起到结尾都是服务端写的页脚；False：只去掉这一行


_MARKS: dict[str, Mark] = {}


def register(name: str, pattern: str, *, tail: bool = False, literal: bool = False) -> str:
    """登记一种标记。`literal` 时按整行原文匹配（页脚标题用这种，误伤最少）。返回原文，方便常量直接引用。"""
    regex = re.compile("^" + re.escape(pattern) + "$" if literal else pattern)
    _MARKS[name] = Mark(name, regex, tail)
    return pattern


def strip(text: str) -> tuple[str, list[str]]:
    """去掉所有已登记的标记，返回（模型原话，碰到的标记名）。"""
    if not text:
        return text or "", []
    kept, found = [], []
    for line in text.split("\n"):
        mark = next((m for m in _MARKS.values() if m.pattern.search(line.strip())), None)
        if mark is None:
            kept.append(line)
            continue
        found.append(mark.name)
        if mark.tail:
            break
    return "\n".join(kept).rstrip(), sorted(set(found))


def footer(text: str) -> str:
    """服务端页脚部分（strip 去掉的结尾），给工具记录用。"""
    lines = text.split("\n") if text else []
    for i, line in enumerate(lines):
        mark = next((m for m in _MARKS.values() if m.pattern.search(line.strip())), None)
        if mark and mark.tail:
            return "\n".join(lines[i:]).strip()
    return ""


# ── 登记 ──
# 页脚标题：整行匹配。
FILE_SOURCE = register("file_source", "项目文件来源：", tail=True, literal=True)
MEETING_SOURCE = register("meeting_source", "会议来源：", tail=True, literal=True)
PREVIEW = register("preview", "修改预览（待审，原文件未改动）", tail=True, literal=True)
MEMORY = register("memory", "个人记忆：", tail=True, literal=True)
COVERAGE = register("coverage", "检索范围：", tail=True, literal=True)
TOOL_NOTE = register("tool_note", "〔系统附注：本轮实际调用的工具，用户不可见〕", tail=True, literal=True)
# 行内标记。
register("sent_at", r"^〔发送时间 \d{4}-\d\d-\d\d \d\d:\d\d〕")
register("system_reminder", r"^〔系统(提醒|附注)[〕：]")
# v1.21 及以前存下的页脚没有标题，回放旧历史时逐行去掉。
register("legacy_meeting_line", r"^会议 M\d+ · \d{4}-\d\d-\d\d")
register("legacy_memory_line", r"（/memory 可查看和删除）$|^已删除个人记忆 ")
