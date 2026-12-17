"""卡片按钮动作的分发表：按钮 value 里的 action 按前缀交给各业务模块。

飞书卡片回调（main）和网页端动作接口（web_app）共用。处理函数签名：
(按钮 value, 点击人账号编号, 消息编号, 表单内容) -> {"toast": {...}, "card": {"type": "raw", "data": 视图或飞书卡片}}，
同步执行（会写库），由调用方放到线程里跑。
"""
from __future__ import annotations

from collections.abc import Callable

import absorb
import adoption
import bootstrap
import candidates
import handover
import onboarding
import routing
import trust

Handler = Callable[[dict, str, str, "dict | None"], dict]

MODULES: dict[str, Handler] = {
    "intake_assign": lambda value, actor, message_id, form: routing.handle_assign(value, actor),
    "intake_move": lambda value, actor, message_id, form: routing.handle_move(value, actor),
    "candidate_": lambda value, actor, message_id, form: candidates.handle_card(value, actor),
    "absorb_": lambda value, actor, message_id, form: absorb.handle_card(value, actor, message_id),
    "onboarding_": lambda value, actor, message_id, form: onboarding.handle_card(value, form, actor),
    "bootstrap_": lambda value, actor, message_id, form: bootstrap.handle_card(value, form, actor),
    "adopt_": lambda value, actor, message_id, form: adoption.handle_card(value, form, actor),
    "handover_": lambda value, actor, message_id, form: handover.handle_card(value, actor),
    "trial_": lambda value, actor, message_id, form: trust.handle_trial_card(value, actor),
    "trust_": lambda value, actor, message_id, form: trust.handle_card(value, actor),
}

# 卡片已经是视图（views.py）的模块：网页端能画、能点。其余模块的卡片仍是飞书卡片，只在飞书里操作。
VIEW_PREFIXES = ("candidate_", "absorb_", "intake_")


def handler(action) -> Handler | None:
    return next((run for prefix, run in MODULES.items() if str(action).startswith(prefix)), None)


def on_web(action) -> bool:
    return str(action).startswith(VIEW_PREFIXES)
