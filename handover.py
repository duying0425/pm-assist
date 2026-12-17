"""冷启动 P5d「交接」：把项目交给另一位 PM，以及接手的人看的交接简报。

- ``/handover 项目 新PM``：管理员或原 PM 发起，先出一张确认卡列清楚要改什么，点了才改。改动在一个事务里完成：
  新 PM 加入项目、资料作者改为新 PM（以前登记的资料仍算原 PM 写的）、原 PM 在本项目的定时任务转过去、按选择
  把原 PM 移出项目。待审建议、吸收确认卡、早报按项目成员发，自动跟过去；台账负责人不改，在简报里列出来。
- 开通权限仍只有管理员能做：新 PM 还没加入项目、或还不是 PM 时，原 PM 不能直接交接，要走 ``/join`` 审批，
  或请管理员发起。
- 简报只在新 PM 已经加入项目之后生成，按 TA 的权限取数。新激活的 PM 加入已经有内容的项目时也发一份；已有 PM
  再加入别的项目不发，需要时发 ``/handover 项目`` 自己看。

每次交接是新 PM 的一条用户标记 ``~handover:<项目>``：state 为 new（待发简报）| sent（等 TA 看）| read（看过了），
actor 是发起人（新 PM 激活时系统生成的为空），note 是 JSON（原 PM、是否保留、转来的定时任务、交接时间）。
设计见 Claude 文档《pm-assist 冷启动改善方案》「新 PM 的头 30 天」。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import threading

import access
import candidates
import db
import onboarding
import ops
import people
import project_profile
import projects
import sources
import stakeholders
import workspace

log = logging.getLogger(__name__)

STEP = "~handover:"
ROWS = 5              # 简报每节最多列几条，其余只给总数
RECENT_DAYS = 14      # 会议和决定看最近几天
AHEAD_DAYS = 30       # 里程碑看未来几天（过期没完成的也列）
VALID = timedelta(days=1)     # 确认卡多久内有效
RISKS = ("risk", "issue", "blocker", "dependency")
_LOCK = threading.Lock()      # 交接逐个处理：重复点击只生效一次（单进程部署）


class HandoverError(ValueError):
    """不能交接；消息原样给人看。"""


# ── 标记 ──────────────────────────────────────────────────

def _records(open_id: str | None = None) -> list[dict]:
    """交接标记，note 已解析，另带 project。"""
    return [{**row, "project": row["step"].removeprefix(STEP), "note": json.loads(row["note"] or "{}")}
            for row in db.list_onboarding_marks("user", open_id) if row["step"].startswith(STEP)]


def _record(open_id: str, project: str) -> dict | None:
    return next((row for row in _records(open_id) if row["project"] == project), None)


def _save(open_id: str, project: str, state: str, *, actor: str, note: dict, now: datetime, conn=None) -> None:
    db.set_onboarding_mark("user", open_id, STEP + project, state, actor=actor, conn=conn,
                           note=json.dumps(note, ensure_ascii=False), at=onboarding._stamp(now))


def _name(user: dict | None) -> str:
    return (user or {}).get("name") or (user or {}).get("open_id") or "（未知）"


# ── 交接 ──────────────────────────────────────────────────

@dataclass(frozen=True)
class Plan:
    """一次交接要改什么；发起时和点确认时各算一遍，都按当时的数据和权限。"""
    project: dict
    to: dict
    previous: dict | None       # 原 PM；项目还没有 PM 时为空
    schedules: list[dict]       # 原 PM 在本项目的定时任务
    bound: bool                 # 绑定了工作区（有资料作者要改）

    @property
    def name(self) -> str:
        return self.project["name"]

    @property
    def joins(self) -> bool:
        return self.name not in access.projects_of(self.to)

    @property
    def promotes(self) -> bool:
        return not access.is_active_staff(self.to)


def _outgoing(project: str, to: dict, actor: dict, named: str) -> dict | None:
    """原 PM：非管理员只能交自己的；管理员没点名时，取唯一的另一位 PM，有几位时取资料作者。"""
    staff = [user for user in access.project_staff(project) if user["open_id"] != to["open_id"]]
    if not access.is_active_admin(actor):
        named = named or actor["open_id"]
        if named != actor["open_id"]:
            raise HandoverError("你只能交接自己负责的项目；替别人交接请找管理员。")
    if named:
        found = next((user for user in staff if user["open_id"] == named), None)
        if not found:
            raise HandoverError(f"{_name(db.get_user(named))} 不是「{project}」的 PM，或者就是接手的人。")
        return found
    if len(staff) > 1:
        owner = sources.project_owner(project)
        staff = [user for user in staff if user["open_id"] == owner] or staff
    if len(staff) > 1:
        raise HandoverError(f"「{project}」现在有 {len(staff)} 位 PM：{'、'.join(map(_name, staff))}。"
                            f"请写明从谁那里交接：`/handover {project} {_name(to)} 原PM`")
    return staff[0] if staff else None


def plan(project: str, to_id: str, actor: dict, previous_id: str = "") -> Plan:
    """检查能不能交接并列出要改的；不能时抛 HandoverError。"""
    try:
        record = access.check_project(actor, project)
    except access.ProjectAccessError as exc:
        raise HandoverError(f"没有在用的项目「{project}」。" if exc.reason == "not_found"
                            else f"只有「{project}」的 PM 和管理员可以交接它。") from None
    to = db.get_user(to_id)
    if not access.is_active_user(to):
        raise HandoverError(f"{_name(to)} 还没有激活的账号。请 TA 先发 /start，再用 `/join {project} pm` 申请，"
                            "批准后再交接。")
    previous = _outgoing(project, to, actor, previous_id)
    result = Plan(record, to, previous, db.list_schedules(previous["open_id"], project) if previous else [],
                  record["id"] in workspace.bindings())
    if (result.joins or result.promotes) and not access.is_active_admin(actor):
        raise HandoverError(f"{_name(to)} 还不是「{project}」的 PM。请 TA 先发 `/join {project} pm`，管理员批准后再交接；"
                            "或者请管理员直接发起交接。")
    if not previous and not result.joins and not result.promotes:
        raise HandoverError(f"「{project}」现在就只有 {_name(to)} 一位 PM，不用交接。")
    return result


def execute(project: str, to_id: str, previous_id: str, keep: bool, actor_id: str, issued: str,
            now: datetime | None = None) -> list[str]:
    """按确认卡执行，返回做了什么。issued 是确认卡生成的时间：同一张卡只能用一次，过了有效期要重新发起。"""
    now = onboarding._now(now)
    with _LOCK:
        actor = db.get_user(actor_id) if actor_id else None
        done = _record(to_id, project)
        if done and "from" in done["note"] and done["note"]["at"] >= issued:   # 先查这个：移出后原 PM 已不在项目里
            raise HandoverError("这次交接已经完成了。")
        todo = plan(project, to_id, actor or {}, previous_id)
        previous = todo.previous
        if (previous or {}).get("open_id", "") != previous_id:     # 出卡之后项目的 PM 变了
            raise HandoverError("出这张卡之后，项目的 PM 有变化，请重新发 /handover。")
        if now - onboarding._parse(issued) > VALID:
            raise HandoverError("这张确认卡已经过期，请重新发 /handover。")
        author = sources.project_owner(project) or previous_id
        lines = _changes(todo, show_tasks=False, keep=keep)
        with db.transaction(write=True) as conn:
            if todo.promotes:
                db.update_user(to_id, role="pm", conn=conn)
            projects.join(to_id, project, conn=conn)
            if todo.bound:
                db.set_source_author(project, "", author, conn=conn)      # 没记作者的旧资料，补记为原来的作者
                db.set_workspace_owner(todo.project["id"], workspace.NODE, to_id, conn=conn)
            db.move_schedules([row["id"] for row in todo.schedules], to_id, db.private_chat(to_id, conn=conn), conn=conn)
            if previous and not keep:
                projects.leave(previous_id, project, conn=conn)
            _save(to_id, project, "new", actor=actor_id, now=now, conn=conn, note={
                "from": previous_id, "kept": keep, "schedules": [row["id"] for row in todo.schedules],
                "at": onboarding._stamp(now)})
    log.info("handover project=%s from=%s to=%s kept=%s schedules=%d by=%s",
             project, previous_id or "-", to_id, keep, len(todo.schedules), actor_id)
    return lines


def _changes(todo: Plan, *, show_tasks: bool, keep: bool | None = None) -> list[str]:
    """要改什么，逐条写。定时任务的内容是原 PM 私聊里定的，只给本人看。keep 为空表示还没选原 PM 的去留。"""
    to, name = _name(todo.to), todo.name
    lines = [f"{to} 加入「{name}」，负责这个项目" if todo.joins else f"{to} 已经在「{name}」里",
             *([f"{to} 的角色从成员改为 PM"] if todo.promotes else []),
             "待审建议、资料吸收确认卡和早报会发给 TA",
             f"资料作者改为 {to}：以后新写的资料里「我」指 TA，已登记的资料仍按原来的作者理解" if todo.bound
             else "项目还没有绑定工作区，没有资料作者要改"]
    if todo.previous:
        old = _name(todo.previous)
        if todo.schedules:
            lines.append(f"{old} 在本项目的 {len(todo.schedules)} 个定时任务转给 TA，之后发到 TA 的私聊")
            if show_tasks:
                lines += [f"　· {row['prompt'][:60]}" for row in todo.schedules]
        if keep is not None:
            lines.append(f"{old} 仍在项目里" if keep else f"{old} 移出项目，账号和其他项目不受影响")
    lines.append("待办、风险的负责人不变，交接简报里会列出来")
    return [line if line.startswith("　") else f"- {line}" for line in lines]


# ── 交接简报 ─────────────────────────────────────────────────

def _cut(text, limit: int = 60) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


_PRIORITY = {"high": "高", "medium": "中", "low": "低"}


def _entry(row: dict, prefix: str, today: date, *, owner: bool = True) -> str:
    due = row.get("due_date") or ""
    facts = [_PRIORITY.get(row.get("priority")), (row.get("owner") or "没有负责人") if owner else None,
             due and f"{due}{' 已过期' if due[:10] < today.isoformat() else ''}"]
    return f"- {prefix}{row['id']} {_cut(row['title'])}（{'，'.join(filter(None, facts)) or '没有截止日期'}）"


def _section(title: str, found: dict, line, empty: str = "没有。") -> list[str]:
    """一节：标题带总数，最多列 ROWS 条。found 是 {"total", "items"}。"""
    shown = [line(row) for row in found["items"][:ROWS]]
    more = f"，列前 {ROWS} 条" if found["total"] > ROWS else ""
    return ["", f"**{title}**（{found['total']} 条{more}）" if found["total"] else f"**{title}**：{empty}", *shown]


def _owned_by(project: str, user: dict | None) -> dict:
    """某人名下没完成的待办，按姓名和别名对。"""
    name = (user or {}).get("name")
    return db.query_todos(project, owner=people.names_for(name), sort="due", limit=ROWS) if name \
        else {"total": 0, "items": []}


def brief_lines(project: str, user: dict, previous: dict | None = None, moved: list[int] = (),
                today: date | None = None) -> list[str]:
    """简报正文，全部取自台账、会议和档案现在的内容，按 user 的权限。"""
    today = today or onboarding._day(onboarding._now())
    since, yesterday = (today - timedelta(days=RECENT_DAYS - 1)).isoformat(), (today - timedelta(days=1)).isoformat()
    viewer = access.profile_viewer(user, project)
    profile = project_profile.describe(project, viewer) if viewer else []
    lines = ["**项目档案**", *(f"- {row['label']}：{_cut(row['shown'], 120)}" for row in profile if row["filled"])]
    if missing := [row["label"] for row in profile if row["required"] and not row["filled"]]:
        lines.append(f"- 还没填：{'、'.join(missing)}（问问原 PM，告诉我就行）")
    who = stakeholders.render(project, viewer)
    lines += ["", "**关键干系人**", *(who[:ROWS * 2] or ["还没有登记。"])]
    if placed := stakeholders.unit_lines(project, viewer, unplaced=False):
        lines += ["", "**参与单位**", *placed[:ROWS]]
    lines += _section("在用的风险和问题", db.query_facts(project, types=list(RISKS), limit=ROWS),
                      lambda row: _entry(row, "事项 #", today))
    lines += _section(f"近 {AHEAD_DAYS} 天的里程碑（含过期的）", db.query_facts(
        project, types=["milestone"], due_to=(today + timedelta(days=AHEAD_DAYS)).isoformat(), sort="due", limit=ROWS),
        lambda row: _entry(row, "事项 #", today, owner=False))
    lines += _section(f"近 {RECENT_DAYS} 天的决定", db.query_facts(
        project, types=["decision"], updated_from=since, sort="updated", limit=ROWS),
        lambda row: f"- 事项 #{row['id']} {_cut(row['title'])}（{row['updated_at'][5:10]}）")
    lines += _section("你名下的待办", _owned_by(project, user), lambda row: _entry(row, "待办 #T", today, owner=False))
    if previous:
        lines += _section(f"{_name(previous)} 名下的待办", _owned_by(project, previous),
                          lambda row: _entry(row, "待办 #T", today, owner=False))
    lines += _section("已过期的待办", db.query_todos(project, due_to=yesterday, sort="due", limit=ROWS),
                      lambda row: _entry(row, "待办 #T", today))
    with db.transaction() as conn:
        held = db.search_meetings(conn, user, date_from=since, date_to=today.isoformat(), project=project,
                                  terms=[], in_transcript=False, owners=set(), participants=set())
    lines += _section(f"近 {RECENT_DAYS} 天的会议", {"total": len(held), "items": held},
                      lambda row: f"- M{row['id']} {row['day'][5:]} {_cut(row['title'])}")
    if tasks := [row for row in db.list_schedules(user["open_id"], project) if row["id"] in set(moved)]:
        lines += ["", f"**转给你的定时任务**（{len(tasks)} 个，`/remind list` 管理）",
                  *(f"- {_cut(row['prompt'])}（下次 {row['next_run']}）" for row in tasks)]
    waiting = len(candidates.reviewable(user, project))
    return [*lines, "", f"**收件箱**：{waiting} 条待审建议在等，发 /inbox 处理。" if waiting
            else "**收件箱**：没有积压的待审建议。"]


def brief_card(project: str, user: dict, *, now: datetime | None = None) -> dict:
    """交接简报；有没看过的交接时带「看过了」。"""
    record = _record(user["open_id"], project)
    note = record["note"] if record else {}
    previous = db.get_user(note["from"]) if note.get("from") else None
    unread = bool(record and record["state"] != "read")
    head = [f"{_name(previous)} 把「{project}」交接给你了。"
            + ("TA 仍在项目里，不清楚的可以直接问。" if note.get("kept") else "")] if unread and previous else []
    return onboarding._build(f"🔄 交接简报 · {project}", [
        *head, *([""] if head else []),
        *brief_lines(project, user, previous, note.get("schedules") or [], onboarding._day(onboarding._now(now))), "",
        "哪条不对或过时了，直接告诉我，我改成待审建议。想细看就接着问，如「最大的风险现在怎么样？」。"],
        buttons=[onboarding._button("看过了", {"action": "handover_read", "project": project}, "primary")]
        if unread else [])


# ── 推送：简报和给原 PM 的通知，跟启动清单的卡一起发，不在免打扰时段 ───────────

def _receivers() -> list[str]:
    return list(dict.fromkeys(row["subject"] for row in _records() if row["state"] == "new"))


def _plan_receiver(open_id: str, now: datetime) -> list[onboarding.Delivery]:
    user, plans = db.get_user(open_id), []
    for record in _records(open_id):
        project, note = record["project"], record["note"]
        if record["state"] != "new":
            continue
        if not access.can_manage_project(user, project):   # 还没发就又离开了项目，或账号停用
            db.delete_onboarding_mark("user", open_id, record["step"])
            continue
        plans.append(onboarding.Delivery("handover", [open_id], brief_card(project, user, now=now),
                                         lambda project=project, record=record, note=note: _save(
                                             open_id, project, "sent", actor=record["actor"], note=note, now=now)))
        if note.get("from") and note["from"] != record["actor"]:
            plans.append(onboarding.Delivery("handover_notice", [note["from"]], _notice(project, user, record),
                                             lambda: None))
    return plans


def _notice(project: str, to: dict, record: dict) -> dict:
    note = record["note"]
    tasks = [row for row in db.list_schedules(to["open_id"], project) if row["id"] in set(note.get("schedules") or [])]
    return onboarding._build(f"🔄 项目已交接 · {project}", [
        f"{_name(db.get_user(record['actor']))} 把「{project}」从你这里交接给了 {_name(to)}。",
        "你仍在项目里。" if note.get("kept") else "你已移出这个项目，账号和其他项目不受影响。",
        *(["", "你在这个项目的定时任务已转给 TA：", *(f"- {_cut(row['prompt'])}" for row in tasks)] if tasks else [])])


onboarding.register_planner(_receivers, _plan_receiver)


# ── 新 PM 接手已有项目：激活当天也给一份简报 ─────────────────────────────

@onboarding.on_activated
def _newcomer(open_id: str) -> None:
    """成员不发：简报里的风险和待办只给 PM 看。"""
    user = db.get_user(open_id) or {}
    project = user.get("project") or ""
    record = db.get_project_by_name(project) if access.can_manage_project(user, project) else None
    if record and record["active"] and record["created_by"] != open_id and _has_content(project):
        now = onboarding._now()
        _save(open_id, project, "new", actor="", note={"at": onboarding._stamp(now)}, now=now)


def _has_content(project: str) -> bool:
    """台账或会议里已经有东西；刚建的空项目有启动卡，不用简报。"""
    return bool(db.query_facts(project, status="all", limit=1)["total"]
                or db.query_todos(project, status="all", limit=1)["total"] or db.count_project_meetings(project))


def _mine(open_id: str) -> list[dict]:
    """还在负责的项目的交接。"""
    own = access.projects_of(db.get_user(open_id))
    return [row for row in _records(open_id) if row["project"] in own]


def _check_read(open_id: str) -> onboarding.Status:
    left = [row["project"] for row in _mine(open_id) if row["state"] != "read"]
    return onboarding.Status(not left, f"「{'、'.join(left)}」的还没看" if left else "看过了")


onboarding.step("handover_read", subject="user", label="交接简报", weight=1, roles=("pm", "super_admin"),
                when=lambda open_id: bool(_mine(open_id)), check=_check_read,
                hint=lambda open_id: "看完交接简报点「看过了」；找不到卡片时发 "
                + "、".join(f"`/handover {row['project']}`" for row in _mine(open_id) if row["state"] != "read"))


# ── 命令和卡片 ──────────────────────────────────────────────

HELP = (
    "**项目交接**\n\n"
    "- `/handover 项目` 看这个项目的交接简报：档案、干系人、风险、里程碑、待办、会议和收件箱积压\n"
    "- `/handover 项目 新PM [原PM]` 把项目交接给另一位 PM；先出确认卡，点了才改。PM 只能交自己负责的项目，"
    "管理员可以替别人交接"
)


def command(user: dict, text: str) -> dict | str:
    """/handover：私聊，PM 和管理员（权限级别由命令表检查，其余都在操作里）。"""
    args = text.split()[1:]
    if not 1 <= len(args) <= 3:
        return HELP
    principal = ops.Principal(user, "command")
    try:
        if len(args) == 1:
            ops.call("handover.brief", {"project": args[0]}, principal)
            return brief_card(args[0], user)
        return _confirm_card(ops.call("handover.plan", {"project": args[0], "to": args[1], "from": "".join(args[2:])},
                                      principal))
    except ops.OpError as exc:
        return exc.message


def _confirm_card(todo: dict) -> dict:
    value = {"project": todo["project"], "to": todo["to"], "from": todo["from"], "at": todo["issued"]}

    def button(text: str, action: str, style: str = "default", **extra) -> dict:
        return onboarding._button(text, {"action": f"handover_{action}", **value, **extra}, style)

    choices = [button("交接，原 PM 留在项目里", "go", "primary", keep=True),
               button("交接，原 PM 移出项目", "go", keep=False)] if todo["from"] else \
        [button("交接", "go", "primary", keep=True)]
    who = f"{todo['from_name']} → {todo['to_name']}" if todo["from"] else f"交给 {todo['to_name']}（现在没有 PM）"
    return onboarding._build(f"🔄 交接确认 · {todo['project']}", [
        f"**{who}**", "", "点确认后：", *todo["changes"],
        f"- 交接简报私聊发给 {todo['to_name']}", "", "确认前什么都不会改。一天内有效。"],
        buttons=[*choices, button("取消", "cancel")])


def handle_card(value: dict, actor: str) -> dict:
    """handover_* 按钮（main 经 _answer_in_time 在线程里调）。"""
    action = str(value.get("action") or "").removeprefix("handover_")
    project = str(value.get("project") or "")
    if action == "read":
        return _mark_read(project, actor)
    title = f"🔄 交接 · {project}"
    if action == "cancel":
        if not _may_decide(db.get_user(actor) if actor else None, str(value.get("from") or "")):
            return onboarding._toast(_DECIDERS, False)
        return onboarding._toast("已取消", True, onboarding._build(title, ["已取消，什么都没改。"]))
    if action != "go":
        return onboarding._toast("未知操作。", False)
    try:
        done = ops.call("handover.execute", {
            "project": project, "to": str(value.get("to") or ""), "from": str(value.get("from") or ""),
            "keep": value.get("keep") is not False, "issued": str(value.get("at") or "")},
            ops.Principal(db.get_user(actor) or {} if actor else {}, "card"))
    except ops.OpError as exc:
        if exc.code == "no_permission":
            return onboarding._toast(exc.message, False)
        return onboarding._toast(exc.message, False, onboarding._build(title, [exc.message], color="orange"))
    return onboarding._toast("已交接", True, onboarding._build(f"✅ 已交接 · {project}", [
        f"「{project}」已交接给 {done['to_name']}。", "", *done["lines"], "",
        "交接简报很快私聊发给 TA（免打扰时段会等到早上）。"]))


# ── 操作：命令、卡片和以后的 MCP、Web 共用 ──────────────────────────────

_DECIDERS = "只有原 PM 和管理员可以处理这次交接。"
_PROJECT = {"type": "string", "description": "项目名"}
_PERSON = {"type": "string", "description": "姓名或 open_id"}


def _may_decide(user: dict | None, previous_id: str) -> bool:
    return access.is_active_admin(user) or bool(previous_id and user and user.get("open_id") == previous_id)


def _person(key: str) -> dict:
    person, problem = people.find_user(key)
    if not person:
        raise ops.OpError("not_found", problem)
    return person


@ops.op("handover.brief", "项目的交接简报：档案、干系人、风险、里程碑、待办、会议和收件箱积压。",
        {"project": _PROJECT}, required=("project",), allow=ops.staff)
def _op_brief(args, principal):
    if not access.can_use_project(principal.user, args["project"]):
        raise ops.OpError("no_permission", f"没有在用的项目「{args['project']}」，或者你不是它的 PM。")
    return {"project": args["project"], "lines": brief_lines(args["project"], principal.user)}


@ops.op("handover.plan", "检查能不能把项目交给另一位 PM，列出确认后要改的；什么都不改。"
        "结果里的 issued 交给 handover.execute，一天内有效。",
        {"project": _PROJECT, "to": _PERSON, "from": {**_PERSON, "description": "原 PM，姓名或 open_id；不写时自动认定"}},
        required=("project", "to"), allow=ops.staff)
def _op_plan(args, principal):
    actor = principal.user
    todo = plan(args["project"], _person(args["to"])["open_id"], actor,
                _person(args["from"])["open_id"] if args.get("from") else "")
    previous = todo.previous or {}
    return {"project": todo.name, "to": todo.to["open_id"], "to_name": _name(todo.to),
            "from": previous.get("open_id", ""), "from_name": _name(todo.previous) if todo.previous else "",
            "issued": onboarding._stamp(onboarding._now()),
            "changes": _changes(todo, show_tasks=bool(previous) and previous.get("open_id") == actor.get("open_id"))}


@ops.op("handover.execute", "按 handover.plan 的结果交接：改成员、资料作者和定时任务，一个事务。只有原 PM 和管理员可以执行。",
        {"project": _PROJECT, "to": {"type": "string", "description": "接手人的 open_id（plan 结果里的 to）"},
         "from": {"type": "string", "description": "原 PM 的 open_id（plan 结果里的 from，没有就留空）"},
         "keep": {"type": "boolean", "description": "原 PM 是否留在项目里，默认留"},
         "issued": {"type": "string", "description": "plan 结果里的 issued"}},
        required=("project", "to", "issued"), mode="action")
def _op_execute(args, principal):
    previous_id = args.get("from", "")
    if not _may_decide(principal.user, previous_id):
        raise ops.OpError("no_permission", _DECIDERS)
    lines = execute(args["project"], args["to"], previous_id, args.get("keep") is not False, principal.open_id,
                    args["issued"])
    return {"project": args["project"], "ref": args["to"], "to_name": _name(db.get_user(args["to"])), "lines": lines}


def _mark_read(project: str, actor: str) -> dict:
    record, user = _record(actor, project), db.get_user(actor) if actor else None
    if not record or not access.can_use_project(user, project):
        return onboarding._toast("这份简报不是发给你的。", False)
    _save(actor, project, "read", actor=record["actor"], note=record["note"], now=onboarding._now())
    return onboarding._toast("记下了。有问题随时问我。", True, brief_card(project, user))
