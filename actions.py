"""卡片按钮动作：登记表和统一的答复流程。

按钮 value 里的 action 按前缀找到登记的处理函数。处理函数签名：
(按钮 value, 点击人账号编号, 消息编号, 表单内容) -> {"toast": {...}, "card": {"type": "raw", "data": 视图或飞书卡片}}，
同步执行（会读写库），不要在里面 await；要接着跑的异步工作用 background.spawn。

飞书卡片回调（main）和网页端动作接口（web_app）都走 respond：

* 计时从收到回调算起，去重（事件编号）、认人、读写库都在线程池里，全部算在时限里；
* 同一张卡片上同样的点击（同一按钮、同样参数和表单）处理中或刚处理完又来，只处理一次（db.card_clicks）；
* 过了时限还没处理完：先回「正在处理」，处理完后经发件箱（notify.replace）改那张卡片，失败会重试；
* 登记为 slow 的动作（要调模型等）不等，马上把卡片换成去掉按钮的「正在处理」，结果同样随后改上去。
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import db
import notify
import views

log = logging.getLogger(__name__)

Handler = Callable[[dict, str, str, "dict | None"], dict]

ANSWER_SECONDS = 2.5      # 飞书卡片回调 3 秒内没有答复就报错
REPEAT_SECONDS = 15       # 刚处理完的同样点击在这段时间内不再处理（双击、网络重发）
STALE_SECONDS = 300       # 「处理中」超过这么久视为卡住，允许重点
PROCESSING = "⏳ 正在处理，完成后这张卡片会自动更新"

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="card")
_late: set[asyncio.Future] = set()


@dataclass(frozen=True)
class Action:
    prefix: str
    run: Handler
    slow: bool = False      # 要很久（调模型等）：先把卡片换成「正在处理」，不等结果
    web: bool = False       # 卡片是视图（views.py），网页端也能画、能点


_ACTIONS: list[Action] = []


def register(prefix: str, run: Handler, *, slow: bool = False, web: bool = False) -> None:
    """登记一类按钮。前缀可以是完整的 action 名；同一前缀再登记就替换。"""
    _ACTIONS[:] = [a for a in _ACTIONS if a.prefix != prefix]
    _ACTIONS.append(Action(prefix, run, slow, web))


def find(action) -> Action | None:
    """最长前缀优先。"""
    name = str(action or "")
    matches = [a for a in _ACTIONS if name.startswith(a.prefix)]
    return max(matches, key=lambda a: len(a.prefix)) if matches else None


def handler(action) -> Handler | None:
    found = find(action)
    return found.run if found else None


def on_web(action) -> bool:
    found = find(action)
    return bool(found and found.web)


@dataclass
class Click:
    value: dict
    actor: str | Callable[[], str]          # 账号编号，或在线程里才算的函数（飞书 open_id 换账号要读库）
    message_id: str = ""
    form: dict | None = None
    event_id: str = ""                      # 渠道的事件编号：重发的同一事件只处理一次
    channel: str = notify.DEFAULT_CHANNEL

    @property
    def action(self) -> str:
        return str((self.value or {}).get("action", ""))


def click_key(click: Click) -> str:
    """同一张卡片上「同样的点击」：消息编号 + 按钮参数和表单。没有消息编号（网页按钮）时不去重。"""
    if not click.message_id:
        return ""
    body = json.dumps({"value": click.value, "form": click.form}, sort_keys=True, ensure_ascii=False, default=str)
    return f"{click.message_id}:{hashlib.sha1(body.encode()).hexdigest()}"


def _toast(kind: str, content: str) -> dict:
    return {"toast": {"type": kind, "content": content}}


def processing_answer(remove_buttons: bool) -> dict:
    answer = _toast("info", "正在处理，完成后卡片会自动更新")
    if remove_buttons:
        answer["card"] = {"type": "raw", "data": views.card("正在处理", [views.text(PROCESSING)], tone="grey")}
    return answer


def _process(click: Click, action: Action) -> tuple[dict, str]:
    """线程里跑：去重、认人、处理。返回 (结果, 点击人)。"""
    actor = click.actor() if callable(click.actor) else click.actor
    if click.event_id and not db.claim_event(click.event_id):
        return {}, actor                                   # 渠道重发的同一事件
    key = click_key(click)
    if key:
        seen = db.begin_card_click(key, click.message_id, time.time(),
                                   repeat_seconds=REPEAT_SECONDS, stale_seconds=STALE_SECONDS)
        if seen is not None:
            if seen["status"] == "running":
                return _toast("info", "上一次点击还在处理，稍候卡片会自动更新"), actor
            return seen["result"] or {}, actor
    try:
        result = action.run(click.value, actor, click.message_id, click.form) or {}
    except Exception:
        if key:
            db.drop_card_click(key)
        raise
    if key:
        db.finish_card_click(key, result, time.time())
    return result, actor


async def _finish_later(work: asyncio.Future, click: Click) -> None:
    try:
        result, actor = await work
    except Exception:
        log.exception("card action %s failed message=%s", click.action, click.message_id)
        result, actor = _toast("error", "操作没有完成，请稍后重试"), (click.actor if isinstance(click.actor, str) else "")
    card = result.get("card")
    data = card.get("data") if isinstance(card, dict) else None
    if data and click.message_id:
        await notify.replace(actor, click.message_id, data, channel=click.channel)
    elif (result.get("toast") or {}).get("content") and actor:
        # 结果只有提示，卡片上看不到：另发一条告诉点按钮的人
        await notify.push(actor, f"卡片操作：{result['toast']['content']}", kind="service", channel=click.channel)


def _keep(task: asyncio.Future) -> None:
    _late.add(task)
    task.add_done_callback(_late.discard)


async def respond(click: Click, *, started: float | None = None,
                  deadline: float | None = None) -> dict | None:
    """处理一次点击并按时限答复。没有登记的动作返回 None。

    started：收到回调的时刻（time.monotonic()），时限从这时算；deadline 默认 ANSWER_SECONDS，
    传 0 以下表示一直等到处理完（网页端）。处理出错时回一个错误提示。"""
    action = find(click.action)
    if action is None:
        return None
    limit = ANSWER_SECONDS if deadline is None else deadline
    work = asyncio.get_running_loop().run_in_executor(_pool, _process, click, action)
    if limit > 0 and action.slow:
        _keep(asyncio.ensure_future(_finish_later(work, click)))
        return processing_answer(remove_buttons=True)
    if limit > 0:
        left = limit - (time.monotonic() - started if started is not None else 0.0)
        done, _ = await asyncio.wait({work}, timeout=max(0.0, left))
        if not done:
            log.warning("card action %s over %.1fs, answering first message=%s", click.action, limit, click.message_id)
            _keep(asyncio.ensure_future(_finish_later(work, click)))
            return processing_answer(remove_buttons=False)
    try:
        result, _ = await work
    except Exception:
        log.exception("card action %s failed message=%s", click.action, click.message_id)
        return _toast("error", "操作没有完成，请稍后重试")
    return result


async def drain() -> None:
    """等过了时限还在处理的点击（测试用）。"""
    while _late:
        await asyncio.gather(*list(_late), return_exceptions=True)


def _register_modules() -> None:
    """各业务模块的按钮。账号审批、详情和已失效的老按钮在 account_cards / ledger_cards 里自己登记。"""
    import absorb
    import adoption
    import bootstrap
    import briefing
    import candidates
    import due_reminder
    import file_changes
    import handover
    import onboarding
    import routing
    import trust

    register("intake_assign", lambda value, actor, message_id, form: routing.handle_assign(value, actor), web=True)
    register("intake_move", lambda value, actor, message_id, form: routing.handle_move(value, actor), web=True)
    register("candidate_", lambda value, actor, message_id, form: candidates.handle_card(value, actor), web=True)
    register("absorb_", lambda value, actor, message_id, form: absorb.handle_card(value, actor, message_id), web=True)
    register("due_", lambda value, actor, message_id, form: due_reminder.handle_card(value, actor), web=True)
    register("brief_", lambda value, actor, message_id, form: briefing.handle_card(value, actor), web=True)
    register("file_change_", lambda value, actor, message_id, form: file_changes.handle_card(value, actor), web=True)
    register("onboarding_", lambda value, actor, message_id, form: onboarding.handle_card(value, form, actor))
    register("bootstrap_", lambda value, actor, message_id, form: bootstrap.handle_card(value, form, actor))
    register("adopt_", lambda value, actor, message_id, form: adoption.handle_card(value, form, actor))
    register("handover_", lambda value, actor, message_id, form: handover.handle_card(value, actor))
    register("trial_", lambda value, actor, message_id, form: trust.handle_trial_card(value, actor))
    register("trust_", lambda value, actor, message_id, form: trust.handle_card(value, actor))

    for module in ("account_cards", "ledger_cards"):   # 账号与项目审批；台账详情和已失效的老按钮
        importlib.import_module(module)


_register_modules()
