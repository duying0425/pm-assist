"""查漏：台账可能缺什么（冷启动）。只查库，不调模型、不写任何东西。

台账新不代表全：最近在更新，只说明记下的那些有人管，不说明该记的都记了。``gaps`` 从几个侧面给出线索，每条一句话，
是不是真缺由人判断。已有项目的接入卡、接入评估和查漏时给模型的提示都用这一份。
新增一个侧面只加一个 ``@check`` 函数。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta

import absorb
import db

RECENT_DAYS = 30           # 「最近的资料」看多少天

Check = Callable[[str, date, dict], str]
_CHECKS: list[Check] = []


def check(fn: Check) -> Check:
    """登记一个侧面：fn(项目名, 今天, 计数) 返回一句给人看的话，不缺时返回空串。"""
    _CHECKS.append(fn)
    return fn


def counts(project: str, today: date) -> dict:
    """台账和资料的几个计数，见 db.ledger_coverage。"""
    return db.ledger_coverage(project, today=today.isoformat(),
                              recent_since=(today - timedelta(days=RECENT_DAYS)).isoformat())


def gaps(project: str, today: date) -> list[str]:
    found = counts(project, today)
    return [line for fn in _CHECKS if (line := fn(project, today, found))]


@check
def _absent_kinds(project: str, today: date, found: dict) -> str:
    absent = [label for key, label in (("upcoming", "今天以后的里程碑"), ("risks", "在跟的风险问题或依赖"),
                                       ("decisions", "做过的决定")) if not found[key]]
    return "台账里没有" + "、".join(absent) if absent else ""


@check
def _unread(project: str, today: date, found: dict) -> str:
    if not found["unread"]:
        return ""
    recent = f"，其中最近 {RECENT_DAYS} 天的 {found['recent_unread']} 份" if found["recent_unread"] else ""
    return f"登记的 {found['docs']} 份资料里，{found['unread']} 份没读过{recent}"


@check
def _pending(project: str, today: date, found: dict) -> str:
    return f"收件箱里还有 {found['pending']} 条待审建议没处理" if found["pending"] else ""


@check
def _incomplete(project: str, today: date, found: dict) -> str:
    text = absorb.gap_summary(project, today).removeprefix("台账缺口：")
    return f"已有条目信息不全：{text}" if text else ""
