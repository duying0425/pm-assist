"""启动清单的首版清单项（冷启动 P5b）：每项怎么算完成、缺什么问什么、答案写到哪里。

新增一项只在这里加一处 ``onboarding.step(...)``，命令、卡片、后台、早报和对话提示自动带上。
项目清单项的参数是项目名，用户清单项的参数是 open_id；答案用不了时抛 ValueError，问题保持未答。

写入：档案栏目走 ``project_profile``，干系人走 ``stakeholders``，本人别名走 ``people``，都可撤销；
里程碑、不认识的人、组织归属用 ``candidates.queue`` 进待审建议。
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, timedelta

import access
import bootstrap
import candidates
import db
import onboarding
import people
import project_profile
import quiet
import sources
import stakeholders
import templates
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


def _record(project: str, proposals: list[dict], actor: str) -> tuple[list[int], list[str]]:
    """无感支持的项目：本人自己答的直接写进去，记在他名下，能撤销。返回 (写进去的建议编号, 没写成的原因)。"""
    done, problems = [], []
    for item in proposals:
        try:
            result = candidates.decide(project, "question", {**item, "reason": "本人回答建档问题"}, actor)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        done += [result["candidate_id"]] if result["ok"] and result["status"] == "approved" else []
        problems += [] if result["ok"] else [result["message"]]
    return done, problems


@undo_handler("changes")
def _undo_changes(project: str, info: dict, actor: str) -> None:
    failed = [result["message"] for number in reversed(info["ids"]) if not (result := candidates.undo(number, actor))["ok"]]
    if failed:
        raise ValueError(quiet.soften(failed[0]))


# ── 这道题现在问不问 ───────────────────────────────────────────

@onboarding.register_rule
def _by_phase(project: str, now):
    """这个阶段用不着的不问（templates/phases.yaml）；收尾的项目什么都不问。"""
    phase = templates.phase_of(project)
    return lambda item, ask: "never" if phase.closed or ask.key in phase.skip else ""


@onboarding.register_rule
def _after_reading(project: str, now):
    """草稿卡上等着确认的不另外问；马上要从资料里读的先不问，读完了资料里没有的再问。"""
    drafted, coming = bootstrap.drafted(project), bootstrap.awaited(project, now)

    def judge(item: onboarding.Step, ask: Ask) -> str:
        if ask.key in drafted:
            return "never"
        if "profile" in coming and ask.key not in bootstrap.FIRST_QUESTIONS:
            return "later"
        return "later" if "ledger" in coming and item.key == "milestones" else ""
    return judge


# ── 项目档案 ────────────────────────────────────────────────

def _field_ask(project: str, item: project_profile.Field, na_option: str = "") -> Ask:
    """一个档案栏目的问题；项目选了模板时用模板的问法、说明和选项，阶段另有问法的用阶段的。"""
    key, custom = f"profile:{item.key}", templates.override(project, item.key)
    reason = item.placeholder or item.description
    if item.key == "regular_meetings" and (template := templates.of(project)) and template.meetings:
        reason = "这类项目常见：" + item.inline(template.meetings)
    return Ask(key, templates.phase_of(project).wording(key, custom.ask or item.ask), _KIND[item.kind],
               options=custom.options or item.options(), na_option=na_option, reason=custom.reason or reason)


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


def _field_step(key: str, *, na_option: str, after=(), questions=None, answer=None) -> None:
    """一个档案栏目单独算一项，可以答「没有」。"""
    item = project_profile.lookup(key)
    step(key, subject="project", label=item.label, weight=1, after=after,
         check=lambda project: Status(key in project_profile.get(project), "已填"
                                      if key in project_profile.get(project) else "还没填"),
         hint=lambda project: f"回答「{item.ask}」，没有就点「{na_option}」",
         questions=questions or (lambda project: [_field_ask(project, item, na_option)]),
         answer=answer or _save_field)


# ── 项目类型：先选它，后面的问题和设置跟着变 ─────────────────────────────

_LIKE = re.compile(r"^照「(.+)」来$")


def _similar_projects(project: str) -> list[str]:
    """可以照着建的已有项目：档案里填过客户或例会的，最多 3 个。"""
    return [row["name"] for row in db.list_projects(active_only=True) if row["name"] != project
            and {"client", "regular_meetings"} & set(db.get_profile(row["name"]))][:3]


def _template_asks(project: str) -> list[Ask]:
    item = project_profile.lookup(templates.FIELD)
    return [Ask("profile:template", item.ask, "choice",
                (*templates.names(), *(f"照「{name}」来" for name in _similar_projects(project))),
                reason="选定后，建档问题、要登记的角色和资料提取范围按这一类来；「照…来」把那个项目的客户、类型和例会"
                       "带过来，作为待审建议")]


def _pick_template(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    if not (like := _LIKE.match(value)):
        return _save_field(project, key, value, actor, source)
    if not access.can_manage_project(db.get_user(actor), like[1]):
        raise ValueError(f"你不负责「{like[1]}」，不能照它建。请选一个类型。")
    if quiet.enabled(project):
        done, problems = _record(project, templates.copy_from(project, like[1]), actor)
        if not done:
            raise ValueError("；".join(problems) or f"「{like[1]}」没有可以照着填的内容。")
        return Answer(f"照「{like[1]}」填好了客户、类型和例会", undo={"type": "changes", "ids": done})
    sent, _, dropped = _queue(project, templates.copy_from(project, like[1]), source)
    if not sent:
        raise ValueError("；".join(dropped) or f"「{like[1]}」的内容之前已经提过。")
    return Answer(f"已把「{like[1]}」的客户、类型和例会整理成 {sent} 条待审建议，点「入库」才写进档案", pending=True)


step(templates.FIELD, subject="project", label="项目类型", weight=0, ask_weight=4, essential=True,
     check=lambda project: Status(templates.of(project) is not None),
     hint=lambda project: "选一个最接近的项目类型", questions=_template_asks, answer=_pick_template)


def _missing_core(project: str) -> list[project_profile.Field]:
    return [item for item in project_profile.missing(project) if item.ask]


def _check_core(project: str) -> Status:
    missing = _missing_core(project)
    return Status(not missing, "还缺" + "、".join(item.label for item in missing) if missing else "已填")


step("profile_core", subject="project", label="项目档案", weight=3, essential=True, check=_check_core,
     hint=lambda project: "回答建档问题，或在后台「项目」页填写",
     questions=lambda project: [_field_ask(project, item) for item in _missing_core(project)],
     answer=_save_field)
onboarding.stage_def("建档", lambda project, rows: rows["profile_core"]["settled"])


# ── 干系人 ──────────────────────────────────────────────────

def _core_people(project: str) -> tuple[list[str], list[str]]:
    """(还没登记的必需角色, 已登记但没有别名的人)。"""
    entries = stakeholders.listing(project, "pm")
    known, filled = stakeholders.ROLES.get(), {entry["role"] for entry in entries}
    missing = [role for role in onboarding.CORE_ROLES.get(project=project) if role in known and role not in filled]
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


_WHO = {       # 按平常话问，说清楚这个角色管什么
    "客户接口人": "{0} 的客户那边，平时跟你对接的是谁？",
    "客户决策人": "{0} 的客户那边，最后拍板的是谁？",
    "技术负责人": "{0} 的技术方案由谁负责？",
    "项目经理": "{0} 的项目经理是谁？",
    "核心成员": "{0} 主要是哪几个人在做？",
    "供应商接口": "{0} 的供应商那边，平时跟你对接的是谁？",
    "顾问": "{0} 请了哪位顾问或专家？",
    "发起人": "{0} 是谁提出来、拍板要做的？",
}


def _who(project: str, role: str) -> str:
    if not quiet.enabled(project):
        return f"{role}是谁？可以写几个人，用顿号分开。"
    return (_WHO[role].format(project) if role in _WHO else f"{project} 的{role}是谁？") + "有几个人的话，用顿号分开。"


step("people_core", subject="project", label="关键干系人", weight=3, essential=True, check=_check_people,
     hint=lambda project: f"告诉我{'、'.join(_core_people(project)[0])}是谁，或在后台「项目」页登记",
     questions=lambda project: [
         Ask(f"people:{role}", _who(project, role), "short",
             reason="登记后，会议和资料里提到的人才能对上号") for role in _core_people(project)[0]],
     answer=_link_people)


# ── 工作区 ──────────────────────────────────────────────────

def _binding(project: str) -> dict:
    record = db.get_project_by_name(project)
    return workspace.bindings().get(record["id"], {}) if record else {}


def _workspace_gap(project: str) -> tuple[str, list[str]]:
    """(缺什么, 管理员还要依次发的命令)；都齐了是空的。只有一位负责人时，资料作者就算他，不用另设。"""
    binding, missing, todo = _binding(project), [], []
    if not binding.get("path"):
        missing.append("还没绑定")
        todo.append(f"`/workspace bind {project} NAS路径`")
    if not binding.get("model_read", workspace.MODEL_READ_DEFAULT.get()):
        missing.append("还没允许助手读取")
        todo.append(f"`/workspace model {project} on`")
    if not sources.project_owner(project):
        missing.append("还没设资料作者（资料里的「我」是谁）")
        todo.append(f"`/absorb owner {project} 姓名`")
    return "，".join(missing), todo


def _workspace_hint(project: str) -> str:
    todo = _workspace_gap(project)[1]
    return "请管理员私聊发 " + "，再发 ".join(todo) if todo else ""


step("workspace", subject="project", label="工作区", weight=2,
     check=lambda project: Status(not _workspace_gap(project)[1], _workspace_gap(project)[0] or "已绑定，助手可读"),
     hint=_workspace_hint, admin=lambda project: _workspace_gap(project)[1])


# ── 起草档案与基线建档（流程在 bootstrap.py） ───────────────────────────

step("bootstrap", subject="project", label="起草与基线", weight=2, after=("workspace",),
     check=lambda project: bootstrap.progress(project), hint=lambda project: bootstrap.hint(project))
onboarding.stage_def("起草", lambda project, rows: rows["bootstrap"]["settled"] or bootstrap.draft_confirmed(project))
onboarding.stage_def("基线", lambda project, rows: rows["bootstrap"]["settled"])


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
    if proposals and quiet.enabled(project):
        done, failed = _record(project, proposals, actor)
        if not done:
            raise ValueError("；".join(problems + failed) or "这些日期没有记成，换个说法再试一次。")
        return Answer("；".join([f"记下了 {len(done)} 个关键日期", *problems, *failed]), undo={"type": "changes", "ids": done})
    sent, repeated, dropped = _queue(project, proposals, source) if proposals else (0, 0, [])
    parts = ([f"{sent} 个关键日期已进待审建议，点「入库」才记为里程碑"] if sent else []) + (
        [f"{repeated} 个之前提过，没有重复送审"] if repeated else [])
    if not parts:
        raise ValueError("；".join(problems + dropped) + "。每行写成「2027-03-15 样件交付」这样。")
    return Answer("；".join(parts + problems + dropped), pending=True)


def _milestone_asks(project: str) -> list[Ask]:
    """有模板骨架时先问开工日期（答一个日期就能列出常见里程碑），再问具体日期。"""
    template, asks = templates.of(project), []
    if template and template.milestones:
        asks.append(Ask("milestones:start", "项目哪天开工？写成 2027-01-04 这样。", "short",
                        reason=f"我按「{template.name}」推算{template.milestones[0][0]}、{template.milestones[-1][0]}等 "
                               f"{len(template.milestones)} 个常见里程碑，进待审建议，日期由你核对"))
    text = templates.phase_of(project).wording("milestones", "接下来 3 个月有哪些关键日期？每行一个：日期 事件")
    return [*asks, Ask("milestones", text, "open", reason="例：2027-03-15 样件交付。会先进待审建议")]


def _skeleton(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    if key != "milestones:start":
        return _queue_milestones(project, key, value, actor, source)
    found = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", value)
    try:
        start = date(*map(int, found.groups())) if found else None
    except ValueError:
        start = None
    if not start:
        raise ValueError("没认出日期，写成 2027-01-04 这样。")
    today = onboarding._day(onboarding._now()).isoformat()
    proposals = [item for item in templates.milestones_from(project, start) if item["due_date"] >= today]
    if not proposals:
        raise ValueError("按这个开工日期，模板里的里程碑都已经过去了，请跳过这题，直接写接下来的关键日期。")
    ids, dropped = candidates.queue(project, "question", proposals)
    if not ids:
        raise ValueError("；".join(dropped) or "这些里程碑之前已经提过，请在待审建议里处理。")
    return Answer(f"按 {start.isoformat()} 开工列了 {len(ids)} 个常见里程碑，已进待审建议，请核对日期后再入库",
                  pending=True)


def _check_milestones(project: str) -> Status:
    count = db.count_dated_milestones(project)
    return Status(count > 0, f"{count} 个带日期的里程碑" if count else "还没有带日期的里程碑")


step("milestones", subject="project", label="关键日期", weight=2, check=_check_milestones,
     hint=lambda project: "告诉我接下来 3 个月的关键日期，或在后台加里程碑",
     questions=_milestone_asks, answer=_skeleton)


# ── 其余项目清单项 ─────────────────────────────────────────────

_field_step("regular_meetings", na_option="没有固定例会")


def _check_meeting(project: str) -> Status:
    count = db.count_project_meetings(project)
    return Status(count > 0, f"已有 {count} 场会议" if count else "还没有会议纪要")


step("first_meeting", subject="project", label="第一份会议纪要", weight=1, check=_check_meeting,
     hint=lambda project: "私聊发我一份按 pm-meeting/1 格式写的会议纪要（.md 文件），或用豆包上传")
_field_step("glossary", na_option="没有专门的简称")


# ── 权威资料：读过资料后可以直接用那几份 ────────────────────────────────

def _docs_option(project: str) -> tuple[str, list[str]]:
    """(选项文字, 起草时读过的资料)；还没读过时是空的。"""
    refs = bootstrap.docs_read(project)
    return (f"就用起草时读过的 {len(refs)} 份" if refs else ""), refs


def _docs_asks(project: str) -> list[Ask]:
    ask, (option, refs) = _field_ask(project, _DOCS, "暂时没有"), _docs_option(project)
    if not option:
        return [ask]
    names = "、".join(ref.rsplit("/", 1)[-1] for ref in refs[:4]) + ("等" if len(refs) > 4 else "")
    return [replace(ask, options=(option,), reason=f"起草档案时读过：{names}", draft=True)]


def _answer_docs(project: str, key: str, value: str, actor: str, source: str) -> Answer:
    option, refs = _docs_option(project)
    return _save_field(project, key, "\n".join(refs) if option and value == option else value, actor, source)


_DOCS = project_profile.lookup("authoritative_docs")
_field_step("authoritative_docs", na_option="暂时没有", after=("workspace",), questions=_docs_asks,
            answer=_answer_docs)


def _optional(project: str) -> list[project_profile.Field]:
    """没有单独列成清单项的选填栏目；这个阶段用不着的不算缺。"""
    own = {item.key for item in onboarding.steps("project", project)}
    own |= {key.removeprefix("profile:") for key in templates.phase_of(project).skip}
    return [item for item in project_profile.missing(project, required_only=False)
            if item.ask and not item.required and item.key not in own]


step("profile_more", subject="project", label="档案选填栏目", weight=0, ask_weight=1,
     check=lambda project: Status(not _optional(project)), hint=lambda project: "回答建档问题",
     questions=lambda project: [_field_ask(project, item) for item in _optional(project)],
     answer=_save_field)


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
