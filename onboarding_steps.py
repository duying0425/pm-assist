"""启动清单的首版清单项（冷启动 P5b）：每项怎么算完成、缺什么问什么、答案写到哪里。

新增一项只在这里加一处 ``onboarding.step(...)``，命令、卡片、后台、早报和对话提示自动带上。
项目清单项的参数是项目名，用户清单项的参数是 open_id；答案用不了时抛 ValueError，问题保持未答。

写入：档案栏目走 ``project_profile``，干系人走 ``stakeholders``，本人别名走 ``people``，都可撤销；
里程碑、不认识的人、组织归属用 ``candidates.queue`` 进待审建议。
"""
from __future__ import annotations

import re
from datetime import date, timedelta

import access
import candidates
import db
import onboarding
import people
import project_profile
import stakeholders
import workspace
from onboarding import Answer, Ask, Status, step, undo_handler

_KIND = {"choice": "choice", "text": "short", "lines": "open", "records": "open"}


def _names(value: str) -> list[str]:
    return list(dict.fromkeys(name.strip() for name in re.split(r"[、，,；;\n]+", value) if name.strip()))


def _queue(project: str, proposals: list[dict], source: str) -> tuple[int, int, list[str]]:
    """送审；返回 (新进待审的条数, 之前提过而没有重复送审的条数, 没收下的原因)。"""
    ids, dropped = candidates.queue(project, "question", [
        {**item, "reason": f"启动问答 {source} 的回答"} for item in proposals])
    return len(ids), len(proposals) - len(ids) - len(dropped), dropped


# ── 项目档案 ────────────────────────────────────────────────

def _field_ask(item: project_profile.Field, na_option: str = "") -> Ask:
    return Ask(f"profile:{item.key}", item.ask, _KIND[item.kind], options=item.options(), na_option=na_option,
               reason=item.placeholder or item.description)


def _save_field(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    item = project_profile.lookup(key.split(":", 1)[1])
    old = project_profile.get(project).get(item.key)
    project_profile.save(project, item.key, value, actor=actor, source="question", source_ref=source)
    new = project_profile.get(project)[item.key]
    return Answer(f"项目档案：{item.label} = {item.inline(new)}",
                  {"type": "profile", "field": item.key, "old": old, "new": new})


@undo_handler("profile")
def _undo_field(project: str, info: dict, actor: str) -> None:
    if project_profile.get(project).get(info["field"]) != info["new"]:
        raise ValueError("这一栏之后又改过，请在后台「项目」页修改。")
    if info["old"] is None:
        project_profile.clear(project, info["field"], actor=actor, source="undo")
    else:
        project_profile.save(project, info["field"], info["old"], actor=actor, source="undo")


def _field_step(key: str, *, na_option: str, after=()) -> None:
    """一个档案栏目单独算一项，可以答「没有」。"""
    item = project_profile.lookup(key)
    step(key, subject="project", label=item.label, weight=1, after=after,
         check=lambda project: Status(key in project_profile.get(project), "已填"
                                      if key in project_profile.get(project) else "还没填"),
         hint=lambda project: f"回答「{item.ask}」，没有就点「{na_option}」",
         questions=lambda project: [_field_ask(item, na_option)], answer=_save_field)


def _missing_core(project: str) -> list[project_profile.Field]:
    return [item for item in project_profile.missing(project) if item.ask]


def _check_core(project: str) -> Status:
    missing = _missing_core(project)
    return Status(not missing, "还缺" + "、".join(item.label for item in missing) if missing else "已填")


step("profile_core", subject="project", label="项目档案", weight=3, check=_check_core,
     hint=lambda project: "回答建档问题，或在后台「项目」页填写",
     questions=lambda project: [_field_ask(item) for item in _missing_core(project)], answer=_save_field)
onboarding.stage_def("建档", lambda project, rows: rows["profile_core"]["settled"])


# ── 干系人 ──────────────────────────────────────────────────

def _core_people(project: str) -> tuple[list[str], list[str]]:
    """(还没登记的必需角色, 已登记但没有别名的人)。"""
    entries = stakeholders.listing(project, "pm")
    known, filled = stakeholders.ROLES.get(), {entry["role"] for entry in entries}
    missing = [role for role in onboarding.CORE_ROLES.get() if role in known and role not in filled]
    nodes = people.Org().nodes
    plain = [entry["name"] for entry in entries
             if not db.org_attributes(nodes.get(entry["person_id"]) or {"attributes": ""}).get("aliases")]
    return missing, list(dict.fromkeys(plain))


def _check_people(project: str) -> Status:
    missing, plain = _core_people(project)
    if missing:
        return Status(False, "还缺" + "、".join(missing))
    return Status(True, "已登记" + (f"；{'、'.join(plain[:3])}还没有别名" if plain else ""))


_LINK = ("active", "role", "side", "duty", "influence")


def _link_people(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    """人员树里的和已注册的直接登记；不认识的连同新建人员一起送管理员审；同名的要求写编号。"""
    role, links, linked, unknown, problems = key.split(":", 1)[1], [], [], [], []
    for name in _names(value):
        try:
            who = stakeholders.resolve_person(name)
            if "unknown" in who:
                unknown.append(name)
                continue
            person_id = who.get("person_id") or db.person_for_account(who["open_id"], who["name"])
            link_id = stakeholders.link(project, person_id, {"role": role}, source="question", source_ref=source)
            row = db.get_project_person(link_id)
            links.append({"id": link_id, **{key: row[key] for key in _LINK}})
            linked.append(name)
        except ValueError as exc:
            problems.append(str(exc))
    sent = repeated = 0
    if unknown:
        sent, repeated, dropped = _queue(project, [{"kind": "link_person", "person": name, "role": role,
                                                    "new_person": {"name": name}} for name in unknown], source)
        problems += dropped
    if not linked and not sent and not repeated:
        raise ValueError("；".join(problems) or "请写姓名，几个人用顿号分开。")
    parts = [f"{role} = {'、'.join(linked)}"] if linked else []
    if sent or repeated:
        parts.append(f"{'、'.join(unknown)}还不在组织结构里，" + ("已交管理员确认" if sent else "之前已经报给管理员"))
    return Answer("；".join(parts + problems), {"type": "people", "links": links} if links else None,
                  pending=not linked)


@undo_handler("people")
def _undo_people(project: str, info: dict, actor: str) -> None:
    for link in info["links"]:   # 有一条之后改过，就一条都不撤
        row = db.get_project_person(link["id"])
        if not row or any(row[key] != link[key] for key in _LINK):
            raise ValueError("这条登记之后又改过，请在后台「项目」页修改。")
    for link in info["links"]:
        stakeholders.change(link["id"], {"active": False})


step("people_core", subject="project", label="关键干系人", weight=3, check=_check_people,
     hint=lambda project: f"告诉我{'、'.join(_core_people(project)[0])}是谁，或在后台「项目」页登记",
     questions=lambda project: [Ask(f"people:{role}", f"{role}是谁？可以写几个人，用顿号分开。", "short",
                                    reason="登记后，会议和资料里提到的人才能对上号")
                                for role in _core_people(project)[0]],
     answer=_link_people)


# ── 工作区 ──────────────────────────────────────────────────

def _binding(project: str) -> dict:
    record = db.get_project_by_name(project)
    return workspace.bindings().get(record["id"], {}) if record else {}


def _workspace_gap(project: str) -> tuple[str, str]:
    """(缺什么, 怎么做)；都齐了返回空串。"""
    binding = _binding(project)
    if not binding.get("path"):
        return "还没绑定", f"请管理员私聊发 `/workspace bind {project} NAS路径`"
    if not binding["model_read"]:
        return "已绑定，还没允许助手读取", f"请管理员私聊发 `/workspace model {project} on`"
    if not binding["owner"]:
        return "已绑定，还没设资料作者", f"请管理员私聊发 `/absorb owner {project} 姓名`"
    return "", ""


step("workspace", subject="project", label="工作区", weight=2,
     check=lambda project: Status(not _workspace_gap(project)[0], _workspace_gap(project)[0] or "已绑定，助手可读"),
     hint=lambda project: _workspace_gap(project)[1])


# ── 关键日期 ─────────────────────────────────────────────────

_DATED = re.compile(r"^[-•*\s]*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?[\s:：,，|]*(.*)$")


def _queue_milestones(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    proposals, problems = [], []
    for line in filter(None, (part.strip() for part in re.split(r"[\n；;]+", value))):
        found = _DATED.match(line)
        try:
            day = date(*map(int, found.groups()[:3])) if found and found[4] else None
        except ValueError:
            day = None
        if day:
            proposals.append({"kind": "new_fact", "type": "milestone", "title": found[4].strip(),
                              "due_date": day.isoformat()})
        else:
            problems.append(f"「{line[:30]}」没认出日期和事件")
    sent, repeated, dropped = _queue(project, proposals, source) if proposals else (0, 0, [])
    parts = ([f"{sent} 个关键日期已进待审建议，点「入库」才记为里程碑"] if sent else []) + (
        [f"{repeated} 个之前提过，没有重复送审"] if repeated else [])
    if not parts:
        raise ValueError("；".join(problems + dropped) + "。每行写成「2027-03-15 样件交付」这样。")
    return Answer("；".join(parts + problems + dropped), pending=True)


def _check_milestones(project: str) -> Status:
    count = db.count_dated_milestones(project)
    return Status(count > 0, f"{count} 个带日期的里程碑" if count else "还没有带日期的里程碑")


step("milestones", subject="project", label="关键日期", weight=2, check=_check_milestones,
     hint=lambda project: "告诉我接下来 3 个月的关键日期，或在后台加里程碑",
     questions=lambda project: [Ask("milestones", "接下来 3 个月有哪些关键日期？每行一个：日期 事件", "open",
                                    reason="例：2027-03-15 样件交付。会先进待审建议")],
     answer=_queue_milestones)


# ── 其余项目清单项 ─────────────────────────────────────────────

_field_step("regular_meetings", na_option="没有固定例会")


def _check_meeting(project: str) -> Status:
    count = db.count_project_meetings(project)
    return Status(count > 0, f"已有 {count} 场会议" if count else "还没有会议纪要")


step("first_meeting", subject="project", label="第一份会议纪要", weight=1, check=_check_meeting,
     hint=lambda project: "把一份最近的会议纪要转发给我，或用豆包上传")
_field_step("glossary", na_option="没有专门的简称")
_field_step("authoritative_docs", na_option="暂时没有", after=("workspace",))


def _optional(project: str) -> list[project_profile.Field]:
    """没有单独列成清单项的选填栏目。"""
    own = {item.key for item in onboarding.steps("project", project)}
    return [item for item in project_profile.missing(project, required_only=False)
            if item.ask and not item.required and item.key not in own]


step("profile_more", subject="project", label="档案选填栏目", weight=0, ask_weight=1,
     check=lambda project: Status(not _optional(project)), hint=lambda project: "回答建档问题",
     questions=lambda project: [_field_ask(item) for item in _optional(project)], answer=_save_field)


# ── 档案复核（温故）：阶段变了、太久没更新、挂起或停滞后又动起来，问一句「还对吗」 ──────

_SAME, _CHANGED = "还对", "要改，我私聊告诉你"


def _review_asks(project: str) -> list[Ask]:
    rows, asks = db.get_profile(project), []
    if db.get_onboarding_mark("project", project, "~recheck"):
        asks.append(Ask("review:resume", "停下来的这段时间，项目的阶段、目标或关键日期有变化吗？", "choice",
                        ("没变化", "有变化，我私聊告诉你")))
    horizon = onboarding._stamp(onboarding._now() - timedelta(days=onboarding.REVIEW_DAYS.get()))
    phase = next(iter(db.list_profile_changes(project, "phase", limit=1)), None)
    moved = phase["created_at"] if phase and phase["old_value"] and phase["new_value"] else ""   # 首次填写不算变
    for item in project_profile.fields():
        if not item.required or item.key not in rows:
            continue
        updated = rows[item.key]["updated_at"]
        if item.key == "goals" and moved > updated:
            asks.append(Ask("review:goals", f"阶段改成了「{phase['new_value']}」，目标与验收标准还对吗？", "choice",
                            (_SAME, _CHANGED), reason="现在写的是：" + item.inline(rows[item.key]["value"])[:100]))
        elif updated < horizon:
            asks.append(Ask(f"review:{item.key}", f"项目档案里的「{item.label}」还对吗？", "choice", (_SAME, _CHANGED),
                            reason="现在写的是：" + item.inline(rows[item.key]["value"])[:100]))
    return asks


def _answer_review(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    field = key.split(":", 1)[1]
    if field == "resume":
        db.delete_onboarding_mark("project", project, "~recheck")
    elif value == _SAME:
        db.touch_profile_value(project, field)
    if value in (_SAME, "没变化"):
        return Answer("已确认，没有变化")
    return Answer("请直接私聊告诉我新的内容，我整理成待审建议", pending=True)


step("profile_review", subject="project", label="档案复核", weight=0, ask_weight=3, review=True,
     check=lambda project: Status(not _review_asks(project)), hint=lambda project: "确认档案是否还准确",
     questions=_review_asks, answer=_answer_review)


# ── 用户清单 ─────────────────────────────────────────────────

_STAFF = ("pm", "super_admin")


def _my_node(open_id: str, org: people.Org) -> dict | None:
    return next((row for row in org.nodes.values() if row["type"] == "person" and row["feishu_id"] == open_id), None)


def _my_node_id(open_id: str) -> int:
    return db.person_for_account(open_id, (db.get_user(open_id) or {}).get("name") or "")


def _groups(org: people.Org) -> dict[str, int]:
    """{单位或部门的完整路径: 编号}。"""
    return {org.path(row["id"], inclusive=True): row["id"] for row in org.nodes.values()
            if row["type"] in ("company", "dept")}


def _levels(path: str) -> list[str]:
    return ["".join(part.split()).casefold() for part in re.split(r"[/／>]", path) if part.strip()]


def _check_identity(open_id: str) -> Status:
    org = people.Org()
    node = _my_node(open_id, org)
    place = org.path(node["id"]) if node and any(org.placement(node["id"])) else ""
    return Status(bool(place), place or "还没登记单位和部门")


def _identity_asks(open_id: str) -> list[Ask]:
    """单位部门不多时直接给按钮；组织结构里一个都没有时没法答，不问。"""
    paths = list(_groups(people.Org()))
    if not paths:
        return []
    text = "你在公司组织里属于哪个单位和部门？"
    return [Ask("user:identity", text, "choice", tuple(paths)) if len(paths) <= 8 else
            Ask("user:identity", text, "short", reason="例：" + paths[-1])]


def _place_me(open_id: str, key: str, value: str, actor: str, source: str) -> Answer:
    """组织结构由管理员维护：生成「改所属」的建议送管理员审。"""
    org = people.Org()
    groups = _groups(org)
    target = groups.get(value)
    if target is None:
        want = _levels(value)   # 可以只写最后一级，也可以写成「单位/部门」
        found = [path for path in groups if _levels(path)[-len(want):] == want]
        if len(found) != 1:
            raise ValueError((f"有 {len(found)} 个「{value}」，请写完整：" if found else f"没有「{value}」这个单位或部门，可选：")
                             + "、".join((found or list(groups))[:20]))
        target = groups[found[0]]
    place = org.path(target, inclusive=True)
    project = next(iter(access.projects_of(db.get_user(open_id))), "")
    sent, repeated, dropped = _queue(project, [{"kind": "update_person", "id": f"P{_my_node_id(open_id)}",
                                                "field": "parent", "value": f"#{target}"}], source)
    if dropped:
        raise ValueError("；".join(dropped))
    return Answer(f"你属于 {place}，" + ("已交管理员确认" if sent else "之前已经报给管理员"), pending=True)


step("identity", subject="user", label="单位和部门", weight=2, check=_check_identity,
     hint=lambda open_id: "告诉我你属于哪个单位和部门" if _identity_asks(open_id)
     else "请管理员先在后台「组织」页建好单位和部门",
     questions=_identity_asks, answer=_place_me)


def _my_aliases(open_id: str) -> list[str]:
    node = _my_node(open_id, people.Org())
    return list(db.org_attributes(node).get("aliases") or []) if node else []


def _save_aliases(open_id: str, key: str, value: str, actor: str, source: str) -> Answer:
    aliases = _names(value)
    if not aliases:
        raise ValueError("请写平时的称呼，几个用顿号分开。")
    old = _my_aliases(open_id)
    people.change_node(_my_node_id(open_id), aliases=aliases)
    return Answer(f"你的别名：{'、'.join(aliases)}", {"type": "aliases", "old": old, "new": _my_aliases(open_id)})


@undo_handler("aliases")
def _undo_aliases(open_id: str, info: dict, actor: str) -> None:
    if _my_aliases(open_id) != info["new"]:
        raise ValueError("别名之后又改过，请管理员在后台「组织」页修改。")
    people.change_node(_my_node_id(open_id), aliases=info["old"])


step("aliases", subject="user", label="别名", weight=2,
     check=lambda open_id: Status(bool(_my_aliases(open_id)), "、".join(_my_aliases(open_id)) or "还没有"),
     hint=lambda open_id: "告诉我大家平时怎么称呼你",
     questions=lambda open_id: [Ask("user:aliases", "大家平时怎么称呼你？简称、英文名都行，几个用顿号分开。", "short",
                                    na_option="没有别名，就叫全名", reason="会议和资料里提到你时才能对上号")],
     answer=_save_aliases)


def _check_work_root(open_id: str) -> Status:
    ready = [name for name in access.projects_of(db.get_user(open_id)) if _binding(name).get("path")]
    return Status(bool(ready), f"「{'、'.join(ready)}」已绑定工作区" if ready else "负责的项目都还没绑定工作区")


step("work_root", subject="user", label="资料目录", weight=1, roles=_STAFF, check=_check_work_root,
     hint=lambda open_id: "请管理员开放你的 work 目录并绑定到项目")


def _check_first_value(open_id: str) -> Status:
    used = any(db.user_activity(open_id).values())
    return Status(used, "已经用起来了" if used else "还没用过")


step("first_value", subject="user", label="第一次使用", weight=1, check=_check_first_value,
     hint=lambda open_id: "问我一个项目问题" + ("，或转发一份会议纪要"
                                         if access.is_active_staff(db.get_user(open_id)) else ""))
