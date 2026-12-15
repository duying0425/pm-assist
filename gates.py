"""送审前的门槛：一条从资料提取的建议，要过哪几道检查才进待审队列。

每道门槛用 ``register(name, order)`` 登记一次，``run`` 按顺序检查，第一道不过就停，返回原因。门槛只看这条建议
和送给模型的资料，不读台账（和台账的重复、冲突归 ``reconcile.py`` 和 ``absorb.judge`` 管）。

冷启动 P5c 的基线建档先用，``absorb.execute`` 只在项目设了重要性下限时用；吸收方案 P1 的其他门槛以后加在这里。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

_NOISE = re.compile(r"[\W_]+")
MIN_QUOTE = 6      # 摘录至少几个有效字，太短的对不上号


@dataclass(frozen=True)
class Context:
    """一批建议共用的检查依据。"""
    texts: dict[str, str] = field(default_factory=dict)   # 资料路径 -> 送给模型的原文
    min_importance: int = 0                               # 0 = 不看重要性


Gate = Callable[[dict, Context], str]                     # (建议, 依据) -> 不过的原因，过了返回空串
_GATES: dict[str, tuple[int, Gate]] = {}


def register(name: str, order: int):
    def wrap(fn: Gate) -> Gate:
        _GATES[name] = (order, fn)
        return fn
    return wrap


def run(proposal: dict, ctx: Context, *, names: Iterable[str] | None = None) -> str:
    """第一道不过的原因；都过了返回空串。names 只跑指定的几道。"""
    wanted = set(names) if names is not None else set(_GATES)
    for name, (_, gate) in sorted(_GATES.items(), key=lambda pair: pair[1][0]):
        if name in wanted and (reason := gate(proposal, ctx)):
            return reason
    return ""


def importance_of(value) -> int:
    """模型给的重要性，取不到时按 0（有下限时不过）。"""
    try:
        return min(max(int(value), 0), 5)
    except (TypeError, ValueError):
        return 0


def plain(text: str) -> str:
    """只留文字和数字，比对摘录时忽略标点、空白、全角半角和大小写。"""
    return _NOISE.sub("", unicodedata.normalize("NFKC", str(text or "")).casefold())


def quoted(quote: str, text: str) -> bool:
    """摘录是不是真的出自原文；中间用省略号跳过的，每段都要能找到。"""
    parts = [part for part in (plain(raw) for raw in re.split(r"…+|\.{3,}", str(quote or ""))) if part]
    return sum(map(len, parts)) >= MIN_QUOTE and all(part in plain(text) for part in parts)


@register("importance", 10)
def _importance(proposal: dict, ctx: Context) -> str:
    if ctx.min_importance and importance_of(proposal.get("importance")) < ctx.min_importance:
        return f"重要性低于 {ctx.min_importance}"
    return ""


@register("evidence", 20)
def _evidence(proposal: dict, ctx: Context) -> str:
    evidence = proposal.get("evidence") or {}
    if not evidence.get("ref"):
        return "没有注明出处"
    text = ctx.texts.get(evidence["ref"])
    if text is not None and not quoted(evidence.get("quote", ""), text):
        return "摘录在原文里找不到"
    return ""
