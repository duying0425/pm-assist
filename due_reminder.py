"""到期提醒：工作日早上给每个 PM 私聊发一张卡，列出已逾期、今天到期和下一个工作日到期的待办。

- 只按截止日期查台账，不调模型：该提的不会漏，也不会把已经改期的说成逾期。
- 每人每天最多一张，负责几个项目也合在一张上；没有要提的不发。发没发过记在 ``due_reminders``，不靠整点定时：
  ``push`` 每 5 分钟跑一次，服务在 9 点以后才起来的，当天照样补发。周末和免打扰时段不发（不认节假日）。
- 收件人是打开了 ``due_reminder`` 的项目的 PM 和加入了项目的管理员。本人名下的（按姓名和别名对，没写负责人的也算）
  排在前面，别人负责的单独一节。逾期超过 ``due_reminder_late_days`` 天的只报条数，不天天列。
- 卡片是视图（views.py），飞书和网页都能点：完成、改期、作废、撤回。按钮只带编号，状态每次从库里读出后重画；
  改台账走 ``todo.update`` 操作，记审计。撤回只在这条待办还是卡上改成的样子时有效。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import access
import candidates
import db
import notify
import ops
import people
import quiet
import settings
import views
import wording

log = logging.getLogger(__name__)

GROUP = "待办提醒"
MODE = settings.define(
    "due_reminder", group=GROUP, label="到期提醒", kind="bool", default=False, per_project=True,
    description="打开后，工作日早上给项目的 PM 私聊发一张卡，列出已逾期、今天到期和下一个工作日到期的待办，"
                "可以在卡上直接完成、改期或作废。没有要提的不发；负责几个项目的合成一张。可在「项目」页按项目打开。")
HOUR = settings.define(
    "due_reminder_hour", group=GROUP, label="每天几点起发", kind="int", default=9, minimum=0, maximum=20, unit="点",
    description="到期提醒在工作日（周一至周五）的这个时间以后发，每人每天一张；待审建议的免打扰时段内不发。")
LATE_DAYS = settings.define(
    "due_reminder_late_days", group=GROUP, label="逾期多久以内逐条列", kind="int", default=30, minimum=1, maximum=365,
    unit="天", description="逾期超过这么多天的待办多半已经过时，到期提醒里只写有几条，不每天逐条列出。")

PAGE = 10             # 一页几条
MAX_ITEMS = 500       # 一张卡最多记多少条
_WEEKDAYS = "一二三四五六日"
LATE, TODAY, AHEAD, OTHERS = "late", "today", "ahead", "others"


# ── 该提哪些 ──────────────────────────────────────────────────

def next_workday(day: date) -> date:
    """下一个周一至周五，不认节假日。"""
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def parse_day(text) -> date | None:
    try:
        return date.fromisoformat(str(text or ""))
    except ValueError:
        return None


def _section(item: dict, day: date) -> str:
    if not item["mine"]:
        return OTHERS
    due = parse_day(item["due"])
    return LATE if due < day else TODAY if due == day else AHEAD


_ORDER = {LATE: 0, TODAY: 1, AHEAD: 2, OTHERS: 3}
_PRIORITY = {"high": 0, "medium": 1}


def due_items(user: dict, projects: list[str], day: date) -> tuple[list[dict], int]:
    """这个人 day 那天要看的待办，和逾期太久、只报条数的有几条。每条 {"id", "due", "mine"}，按卡上的顺序。"""
    names = people.names_for(user.get("name"))
    since, items, older = day - timedelta(days=LATE_DAYS.get()), [], 0
    for todo in db.query_todos(projects, due_to=next_workday(day).isoformat(), sort="due", limit=5000)["items"]:
        due = parse_day(todo["due_date"])
        if due is None:          # 旧数据里写成「月底」之类的，没法判断到没到期
            continue
        if due < since:
            older += 1
            continue
        owner = todo["owner"] or ""
        item = {"id": todo["id"], "due": todo["due_date"], "mine": not owner or any(name in owner for name in names)}
        items.append((_ORDER[_section(item, day)], due, _PRIORITY.get(todo["priority"], 2), todo["id"], item))
    return [row[-1] for row in sorted(items, key=lambda row: row[:-1])][:MAX_ITEMS], older


def plan(day: date) -> list[tuple[str, list[dict], int]]:
    """今天还没处理过的收件人各要看什么：(open_id, 待办, 只报条数的)。没有要提的人也在里面，待办为空。

    用无感支持的人不在里面：他的到期待办并进定时消息（briefing.py）。"""
    done, found = db.due_reminded(day.isoformat()), {}
    for project in db.list_projects(active_only=True):
        if MODE.get(project=project["name"]):
            for user in access.project_staff(project["name"]):
                if user["open_id"] and user["open_id"] not in done and not quiet.person(user["open_id"]):
                    found.setdefault(user["open_id"], (user, []))[1].append(project["name"])
    return [(open_id, *due_items(user, projects, day)) for open_id, (user, projects) in found.items()]


async def push(now: datetime | None = None) -> int:
    """定时任务，每 5 分钟一次：到点以后给今天还没提醒过的人各发一张。返回发出的张数。"""
    now = (now or datetime.now(timezone.utc)).astimezone(db.SHANGHAI)
    if now.weekday() >= 5 or await asyncio.to_thread(_too_early, now):
        return 0
    day, sent = now.date(), 0
    for open_id, items, older in await asyncio.to_thread(plan, day):
        reminder_id = await asyncio.to_thread(db.add_due_reminder, open_id, day.isoformat(), items, older)
        if not reminder_id or not items:      # 没有要提的也记一笔，今天不再查
            continue
        try:
            row = await asyncio.to_thread(db.get_due_reminder, reminder_id)
            await notify.push(open_id, await asyncio.to_thread(card, row, today=day), kind="due")
            sent += 1
        except Exception:
            log.exception("due reminder failed recipient=%s", open_id)
            await asyncio.to_thread(db.delete_due_reminder, reminder_id)   # 没记进发件箱：下一轮重来
    if sent:
        log.info("due reminders pushed: %d", sent)
    return sent


def _too_early(now: datetime) -> bool:
    return now.hour < HOUR.get() or candidates.quiet_now(now)


# ── 卡片 ────────────────────────────────────────────────────

def _weekday(day: date) -> str:
    return "周" + _WEEKDAYS[day.weekday()]


def when(due: date, day: date) -> str:
    """相对发卡那天怎么说。"""
    if due < day:
        return f"逾期 {(day - due).days} 天（{due:%m-%d} 到期）"
    if due == day:
        return "今天到期"
    return "明天到期" if due == day + timedelta(days=1) else f"{_weekday(due)}（{due:%m-%d}）到期"


def _heading(section: str, day: date) -> str:
    ahead = next_workday(day)
    return {LATE: "⚠️ 已逾期", TODAY: "📌 今天到期",
            AHEAD: "📅 明天到期" if ahead == day + timedelta(days=1) else f"📅 周末和{_weekday(ahead)}到期",
            OTHERS: "👥 别人负责的"}[section]


def settled(item: dict, todo: dict | None) -> str:
    """这条在发卡以后已经处理了的，说明结果；还要处理的为空。"""
    if not todo:
        return "已经不在你的项目里"
    if todo["status"] != "open":
        return "✅ 已完成" if todo["status"] == "done" else "⏭ 已作废"
    if todo["due_date"] != item["due"]:
        return f"📅 已改到 {todo['due_date']}" if todo["due_date"] else "📅 已去掉截止日期"
    return ""


def untouched(change: dict | None, todo: dict | None) -> bool:
    """卡上改的这一处（{"field", "old", "new"}）之后没人再动过，还能撤回。"""
    return bool(change and todo and todo[change["field"]] == change["new"])


def title_of(todo: dict) -> str:
    title = " ".join(todo["title"].split()).replace("<", "＜")      # 会议和资料里来的文字，不能被当成 @ 或标签
    return title if len(title) <= 80 else title[:79] + "…"


def _line(item: dict, todo: dict, day: date, mixed: bool) -> str:
    owner = (todo["owner"] or "").replace("<", "＜")
    meta = [settled(item, todo) or when(parse_day(item["due"]), day), f"项目：{todo['project']}" if mixed else "",
            f"负责人：{owner}" if owner and not item["mine"] else "" if owner else "没有负责人"]
    return f"{wording.PRIO_ICON.get(todo['priority'], '')} **#T{todo['id']} {title_of(todo)}**\n".lstrip() + \
        " · ".join(filter(None, meta))


def move_days(today: date) -> list[date]:
    """改期给的几个日子：下一个工作日、本周五、下周一、下周五，去掉重复和已经过去的。"""
    monday = today - timedelta(days=today.weekday())
    first = next_workday(today)
    return sorted({day for day in (first, *(monday + timedelta(days=n) for n in (4, 7, 11))) if day >= first})


def day_label(to: date, today: date) -> str:
    """改期按钮上的日子。"""
    return "明天" if to == today + timedelta(days=1) else f"{_weekday(to)} {to:%m-%d}"


def card(row: dict, *, page: int = 0, opened: int = 0, today: date | None = None) -> dict:
    """一张到期提醒，按库里现在的状态画。opened：点了「改期」、要展开日期的那条。"""
    day, items = parse_day(row["day"]), row["items"]
    today = today or datetime.now(db.SHANGHAI).date()
    mine = access.projects_of(db.get_user(row["open_id"]))      # 退出项目以后，旧卡上也不再显示它的待办
    todos = {todo["id"]: todo for todo in db.query_todos(
        mine, ids=[item["id"] for item in items], status="all", limit=len(items))["items"]} if items else {}
    left = [item for item in items if not settled(item, todos.get(item["id"]))]
    projects = {todo["project"] for todo in todos.values()}
    pages = max(1, -(-len(items) // PAGE))
    page = min(max(page, 0), pages - 1)
    base = {"r": row["id"], "page": page}

    def button(label: str, action: str, item: dict | None = None, style: str = "default", **extra) -> dict:
        return views.button(label, {"action": action, **base, **({"id": item["id"]} if item else {}), **extra}, style)

    blocks: list = [views.text(_summary(left, day, row["older"])), views.divider()]
    section = ""
    for item in items[page * PAGE:(page + 1) * PAGE]:
        todo = todos.get(item["id"])
        if _section(item, day) != section:
            section = _section(item, day)
            blocks.append(views.heading(_heading(section, day)))
        if not todo:
            blocks.append(views.item(f"**#T{item['id']}**\n{settled(item, todo)}"))
            continue
        pending = not settled(item, todo)
        blocks.append(views.item(_line(item, todo, day, len(projects) > 1), [
            button("完成", "due_done", item, "primary"), button("改期", "due_open", item)] if pending
            else [button("撤回", "due_undo", item)] if untouched(row["changes"].get(str(todo["id"])), todo) else []))
        if pending and opened == item["id"]:
            blocks += [views.actions(button(day_label(to, today), "due_move", item, day=to.isoformat())
                                     for to in move_days(today)),
                views.actions([button("作废", "due_drop", item, "danger"), button("收起", "due_page")])]
    blocks += [views.divider(), views.text(
        "点了就直接改台账，点错可以撤回；作废在「改期」里。要改到别的日期，直接跟我说，如「T12 改到 1 月 8 日」。" if left else "")]
    if pages > 1:
        blocks.append(views.actions([
            button("上一页", "due_page", page=page - 1) if page else None,
            button(f"下一页（{page + 2}/{pages}）", "due_page", page=page + 1) if page + 1 < pages else None]))
    name = f"{projects.pop()} · " if len(projects) == 1 else ""
    date_text = f"{day:%m-%d} {_weekday(day)}"
    if not left:
        return views.card(f"✅ 到期提醒 · {name}{date_text}（都处理了）", blocks, tone="green")
    late = any(_section(item, day) == LATE for item in left)
    return views.card(f"⏰ 到期提醒 · {name}{date_text}", blocks, tone="orange" if late else "blue")


def _summary(left: list[dict], day: date, older: int) -> str:
    counts = {key: sum(_section(item, day) == key for item in left) for key in _ORDER}
    ahead = _heading(AHEAD, day).partition(" ")[2]
    mine = "，".join(f"{label} {counts[key]} 条" for key, label in ((LATE, "逾期"), (TODAY, "今天到期"), (AHEAD, ahead))
                    if counts[key])
    lines = [f"你名下：{mine}。" if mine else "",
             f"别人负责的 {counts[OTHERS]} 条，看看要不要催。" if counts[OTHERS] else "",
             f"另有 {older} 条逾期超过 {LATE_DAYS.get()} 天，没有逐条列，发 /todo list 查看。" if older else ""]
    return "\n".join(filter(None, lines))


# ── 按钮 ────────────────────────────────────────────────────

def _number(value) -> int:
    return int(value) if str(value).isdecimal() else 0


def handle_card(value: dict, actor: str) -> dict:
    """卡片按钮（actions.py，前缀 due_）。卡是发给本人的，只有本人能点；改台账前再核对项目权限。"""
    row, user = db.get_due_reminder(_number(value.get("r"))), db.get_user(actor) if actor else None
    if not row:
        return {"toast": {"type": "info", "content": "这张卡片已失效"}}
    if row["open_id"] != actor or not access.is_active_staff(user):
        return {"toast": {"type": "error", "content": "这张卡只有收到的人能处理"}}
    action, todo_id, toast = value.get("action"), _number(value.get("id")), None
    if action in ("due_done", "due_drop", "due_move", "due_undo"):
        try:
            toast = {"type": "success", "content": _change(row, user, action, todo_id, str(value.get("day") or ""))}
        except ops.OpError as exc:
            toast = {"type": "error", "content": exc.message[:60]}
        row = db.get_due_reminder(row["id"])
    shown = card(row, page=_number(value.get("page")), opened=todo_id if action == "due_open" else 0)
    return {**({"toast": toast} if toast else {}), "card": {"type": "raw", "data": shown}}


def _change(row: dict, user: dict, action: str, todo_id: int, day: str) -> str:
    """改这张卡上的一条待办，返回提示；不能改时抛 OpError，台账不动。"""
    item = next((i for i in row["items"] if i["id"] == todo_id), None)
    done, note = change_todo(item, row["changes"].get(str(todo_id)), user, action.removeprefix("due_"), day)
    db.note_due_change(row["id"], todo_id, note)
    return done


def change_todo(item: dict | None, change: dict | None, user: dict, verb: str, day: str = "") -> tuple[str, dict | None]:
    """在卡上改一条待办（到期提醒、定时消息共用）。verb：done 完成、drop 作废、move 改到 day、undo 撤回；
    item 是发卡时的样子 {"id", "due"}，change 是这张卡以前对它的改动。返回 (提示, 要记下的改动，撤回后为 None)。"""
    todo = db.get_todo(item["id"]) if item else None
    if not todo or not access.can_use_project(user, todo["project"]):
        raise ops.OpError("no_permission", "你现在不能处理这条待办")
    label = f"「{title_of(todo)[:20]}」"
    if verb == "undo":
        if not untouched(change, todo):
            raise ops.OpError("conflict", f"{label}之后又改过，不能撤回")
        field, new, note, done = change["field"], change["old"], None, f"已撤回{label}"
    else:
        if state := settled(item, todo):
            raise ops.OpError("conflict", f"{label}{state.partition(' ')[2] or state}")
        if verb == "move":
            to = parse_day(day)
            if not to or to < datetime.now(db.SHANGHAI).date():
                raise ops.OpError("invalid_argument", "这个日期已经过去了，请重新选一个")
            field, new, done = "due_date", to.isoformat(), f"{label}已改到 {to:%m-%d}"
        else:
            field, new = "status", "done" if verb == "done" else "cancelled"
            done = f"{label}{'已完成' if verb == 'done' else '已作废'}"
        note = {"field": field, "old": todo[field], "new": new}
    ops.call("todo.update", {"id": todo["id"], field: new}, ops.Principal(user, "card"))
    return done, note
