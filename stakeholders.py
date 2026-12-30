"""项目干系人：人员树里的人（org_units type=person）在某个项目里的角色、所属方、职责和影响力。

人只在人员树里有一份，这里只记「这个人在这个项目里是什么角色」（表 ``project_people``，同一人同一角色
一行，停用不删）。写入两条路：

- 后台项目页直接登记和修改（项目的 PM 和管理员，``access.can_manage_project``）；
- 其余来源（对话中模型提议，以后的起草档案、会议认人）作为 ledger 目标 ``project_person``
  （kind ``link_person``）进待审队列。建议里可带 ``new_person`` 在同一事务里先建人再挂项目，建人部分
  复用 ledger 的 ``new_person`` 校验和写入；带 ``new_person`` 的建议和人员树改动一样只发管理员确认
  （``access.needs_admin``），只挂已有人员的发给项目 PM。

项目和单位、部门之间不另外登记：关联到项目的人（干系人和项目成员）在人员树里属于哪里，项目就有哪些参与单位
（``units``）。人员归属一改，各项目跟着变。

影响力只给本项目 PM 和管理员看：谁按什么眼光看由 ``access.profile_viewer`` 判断，这里只按 viewer 过滤。
"""
from __future__ import annotations

import json

import db
import settings

SIDES = ("内部", "客户", "合作方", "供应商")
INFLUENCE = ("高", "中", "低")
DUTY_CHARS = 60

ROLES = settings.define(
    "project_person_roles", group="项目启动", label="项目角色选项", kind="lines",
    default=("发起人", "客户决策人", "客户接口人", "项目经理", "技术负责人", "核心成员", "供应商接口", "顾问"),
    description="登记项目干系人时可选的项目角色，每行一个。删掉某个角色不影响已登记的人，只是新登记时不能再选。")


class StakeholderError(ValueError):
    """消息原样给人看（模型拿到也能据此改正）。"""


def clean(raw: dict, *, partial: bool = False) -> dict:
    """校验角色、所属方、职责、影响力；partial=True 时只校验给出的字段（后台修改）。"""
    result = {}
    if "role" in raw or not partial:
        role = " ".join(str(raw.get("role") or "").split())
        if role not in ROLES.get():
            raise StakeholderError((f"没有「{role}」这个角色，" if role else "") + "role 可选：" + "、".join(ROLES.get())
                                   + "。都不完全对得上时选最接近的，原来的说法写进 duty。")
        result["role"] = role
    if "side" in raw or not partial:
        side = str(raw.get("side") or "").strip()
        if side and side not in SIDES:
            raise StakeholderError(f"没有「{side}」这个所属方，side 可选：" + "、".join(SIDES)
                                   + "。都不完全对得上时选最接近的，原来的说法写进 duty。")
        result["side"] = side
    if "duty" in raw or not partial:
        duty = " ".join(str(raw.get("duty") or "").split())
        if len(duty) > DUTY_CHARS:
            raise StakeholderError(f"duty（职责一句话）不超过 {DUTY_CHARS} 字。")
        result["duty"] = duty
    if "influence" in raw or not partial:
        influence = str(raw.get("influence") or "").strip()
        if influence and influence not in INFLUENCE:
            raise StakeholderError("influence（影响力）可选：高、中、低，或不填。")
        result["influence"] = influence
    return result


def _person(person_id: int, *, conn=None) -> dict:
    node = db.get_org_unit(person_id, conn=conn) if conn is not None else db.get_org_unit(person_id)
    if not node or node["type"] != "person" or not node["active"]:
        raise StakeholderError(f"P{person_id} 不是组织结构里启用的人员。")
    return node


def _entry(row: dict, viewer: str) -> dict:
    entry = {"id": row["id"], "project": row["project"], "person_id": row["person_id"],
             "name": row.get("person_name") or f"P{row['person_id']}", "role": row["role"], "side": row["side"],
             "duty": row["duty"], "source": row["source"], "active": bool(row["active"])}
    if viewer == "pm":
        entry["influence"] = row["influence"]
    return entry


def listing(project: str, viewer: str | None, *, active_only: bool = True) -> list[dict]:
    """本项目登记的干系人（人员已停用的不列）。viewer 为空时什么都不给。"""
    if viewer not in ("pm", "member"):
        return []
    rows = db.list_project_people(project, active_only=active_only)
    return [_entry(row, viewer) for row in rows if row["person_active"]]


def roles_by_person(person_ids, viewers: dict[str, str]) -> dict[int, list[dict]]:
    """{人员编号: [本人在各项目的角色]}，只含 viewers 里有的项目（项目 → 'pm' 或 'member'）。"""
    found: dict[int, list[dict]] = {}
    for row in db.list_project_people(person_ids=list(person_ids)):
        viewer = viewers.get(row["project"])
        if viewer:
            entry = _entry(row, viewer)
            found.setdefault(row["person_id"], []).append(
                {key: entry[key] for key in ("project", "role", "side", "duty", "influence") if key in entry})
    return found


def line(entry: dict) -> str:
    """一行文字：张三（客户·客户接口人）：负责需求确认；影响力高。"""
    tags = "·".join(filter(None, [entry.get("side"), entry["role"]]))
    text = f"- {entry['name']}（{tags}）"
    if entry.get("duty"):
        text += f"：{entry['duty']}"
    if entry.get("influence"):
        text += f"{'；' if entry.get('duty') else '：'}影响力{entry['influence']}"
    return text


def render(project: str, viewer: str | None) -> list[str]:
    """提示词和 /profile 用：一人多个角色合成一行。"""
    merged: dict[int, dict] = {}
    for entry in listing(project, viewer):
        current = merged.setdefault(entry["person_id"], {**entry, "roles": [], "duties": []})
        current["roles"].append(entry["role"])
        if entry.get("duty") and entry["duty"] not in current["duties"]:
            current["duties"].append(entry["duty"])
    return [line({**entry, "role": "、".join(entry["roles"]), "duty": "；".join(entry["duties"])})
            for entry in merged.values()]


# ── 参与单位：从人推出来 ───────────────────────────────────

def units(project: str, viewer: str | None) -> list[dict]:
    """参与这个项目的单位，每项 {"unit", "depts", "people"}，人多的在前。

    还没归属到单位的人合成最后一项，unit 为空串。单位、部门和归属本来就人人可查（query_people），不按 viewer 区分。"""
    if viewer not in ("pm", "member"):
        return []
    import people

    org = people.Org()
    linked = {entry["person_id"]: entry["name"] for entry in listing(project, viewer)}
    nodes = {row["feishu_id"]: row for row in org.nodes.values() if row["type"] == "person" and row["feishu_id"]}
    unplaced = []
    for member in db.list_users(status="active", project=project):
        if node := nodes.get(member["open_id"]):
            linked.setdefault(node["id"], node["name"])
        elif member["name"]:
            unplaced.append(member["name"])       # 账号还没进人员树
    found: dict[int, dict] = {}
    for person_id, name in linked.items():
        unit, depts = org.placement(person_id) if person_id in org.nodes else (None, [])
        if not unit:
            unplaced.append(name)
            continue
        entry = found.setdefault(unit["id"], {"unit": unit["name"], "depts": [], "people": []})
        entry["people"].append(name)
        if depts and (dept := " / ".join(row["name"] for row in depts)) not in entry["depts"]:
            entry["depts"].append(dept)
    result = sorted(found.values(), key=lambda entry: -len(entry["people"]))
    if unplaced:
        result.append({"unit": "", "depts": [], "people": list(dict.fromkeys(unplaced))})
    return result


def unit_lines(project: str, viewer: str | None, *, unplaced: bool = True) -> list[str]:
    """一个单位一行：东软睿驰（软件部、测试部）：张三、李四。"""
    return [f"- {entry['unit'] or '还没登记单位'}" + (f"（{'、'.join(entry['depts'])}）" if entry["depts"] else "")
            + f"：{'、'.join(entry['people'])}" for entry in units(project, viewer) if entry["unit"] or unplaced]


# ── 后台直接登记（权限由调用方检查） ──────────────────────────

def link(project: str, person_id: int, raw: dict, *, source: str = "manual", source_ref: str = "") -> int:
    _person(person_id)
    fields = clean(raw)
    return db.link_project_person(project, person_id, fields["role"], side=fields["side"], duty=fields["duty"],
                                  influence=fields["influence"], source=source, source_ref=source_ref)


def change(link_id: int, raw: dict) -> bool:
    fields = clean(raw, partial=True)
    if "active" in raw:
        fields["active"] = 1 if raw["active"] in (True, 1, "1", "true") else 0
    row = db.get_project_person(link_id)
    if not row:
        raise StakeholderError("没有这条干系人登记。")
    if "role" in fields and fields["role"] != row["role"] and db.find_project_person(
            row["project"], row["person_id"], fields["role"]):
        raise StakeholderError(f"{row['person_name']} 在本项目已有「{fields['role']}」这个角色。")
    return db.update_project_person(link_id, **fields)


# ── ledger 目标 project_person（kind link_person）。注册在 ledger.py，这里只放业务。 ──

def _number(text: str) -> int | None:
    digits = text[1:] if text[:1].upper() in ("P", "#") else text
    return int(digits) if digits.isdecimal() and len(digits) <= 18 else None


def _resolve(raw: dict) -> dict:
    """person 写 P 编号、#编号、姓名或别名。返回 {"person_id"}（人员树里的人）、{"open_id", "name"}（注册了账号
    但人员树里还没有，入库时补建，和 @ 某人时系统自动缓存一样）或 {"unknown": 写法}；同名多人时报错要求编号。"""
    import people

    ref = raw.get("person_id") if raw.get("person_id") is not None else raw.get("person")
    if isinstance(ref, int):
        return {"person_id": _person(ref)["id"]}
    text = str(ref or "").strip()
    if not text:
        new = raw.get("new_person") if isinstance(raw.get("new_person"), dict) else {}
        text = str(new.get("name") or "").strip()
        if not text:
            raise StakeholderError("缺少 person（姓名或 P 编号）。")
    number = _number(text)
    if number is not None:
        return {"person_id": _person(number)["id"]}
    index = people.NameIndex.build()
    found = index.resolve(text)
    if found.status == "exact":
        identity = found.identities[0]
        if identity.startswith("p:"):
            return {"person_id": int(identity[2:])}
        if identity.startswith("u:"):
            return {"open_id": identity[2:], "name": index.display[identity]}
    if found.status in ("ambiguous", "title"):
        org = people.Org()
        options = []
        for identity in found.identities[:8]:
            if identity.startswith("p:") and int(identity[2:]) in org.nodes:
                where = org.path(int(identity[2:]))
                options.append(f"P{identity[2:]} {index.display[identity]}" + (f"（{where}）" if where else ""))
            else:
                options.append(f"{index.display.get(identity, identity)}（已注册，人员树里还没有）")
        raise StakeholderError(f"「{text}」可能是：{'；'.join(options)}。person 请改写 P 编号。")
    return {"unknown": text}


def resolve_person(ref: str) -> dict:
    """按姓名、别名或 P 编号找人，返回值同 _resolve；同名多人时抛 StakeholderError 要求写 P 编号。"""
    return _resolve({"person": ref})


def validate_change(op: str, raw: dict, project: str) -> dict:
    """{"person": 姓名或 P 编号, "role", "side", "duty", "influence", 可带 "new_person"} → payload。

    人员树里找不到、也不是注册用户时必须带 new_person（name，可选 aliases、title、parent），入库时先建人
    （这种建议只发管理员）；已经登记过且内容相同时退回（不入队）。入库前再校验一次：同名的人已经建好时
    直接挂这个人。"""
    import ledger

    try:
        fields = clean(raw)
        who = _resolve(raw)
    except StakeholderError as exc:
        raise ValueError(str(exc)) from None
    payload = {"person": str(raw.get("person") or raw.get("person_id") or ""), "role": fields["role"],
               "side": fields["side"], "duty": fields["duty"], "influence": fields["influence"],
               "section": "profile"}
    if "unknown" in who:
        import people

        unit = next((node for node in people.Org().nodes.values() if node["type"] != "person"
                     and ledger.normalize(node["name"]) == ledger.normalize(who["unknown"])), None)
        if unit:
            raise ValueError(f"「{unit['name']}」是组织结构里的{people.ORG_TYPES.get(unit['type'], '单位')}，不是人，不能登记角色。"
                             "它在项目里负责什么，记成项目知识（new_fact，type=knowledge）；它的人各提一条 link_person，写明 side。")
        new = raw.get("new_person") if isinstance(raw.get("new_person"), dict) else None
        if not new:
            raise ValueError(f"组织结构和注册用户里都没有「{who['unknown']}」。确认是新人员时带 new_person"
                             "（name，可选 aliases、title、parent），入库时先建人；是已有的人时 person 写"
                             " query_people 返回的 P 编号。")
        person = ledger.from_proposal({"kind": "new_person", **new, "name": new.get("name") or who["unknown"]},
                                      project).payload
        person.pop("kind", None)
        payload.update(person=person["name"], person_name=person["name"], new_person=person)
    elif "open_id" in who:
        payload.update(person=who["name"], person_name=who["name"], open_id=who["open_id"])
    else:
        node = _person(who["person_id"])
        payload.update(person_id=node["id"], person_name=node["name"])
        existing = db.find_project_person(project, node["id"], fields["role"])
        if existing and existing["active"] and all(existing[key] == fields[key]
                                                   for key in ("side", "duty", "influence")):
            raise ValueError(f"{node['name']} 已登记为本项目的「{fields['role']}」，内容相同，不用再提。")
        if existing:
            payload["updates"] = True
    entry = {"name": payload["person_name"], "role": fields["role"], "side": fields["side"],
             "duty": fields["duty"], "influence": fields["influence"]}
    payload.update(entity_title=f"{payload['person_name']} · {fields['role']}",
                   headline=("新增人员并登记为项目干系人" if payload.get("new_person") else "项目干系人")
                   + f" · {payload['person_name']}",
                   detail=line(entry)[2:] + ("（已登记，更新所属方、职责或影响力）" if payload.get("updates") else ""),
                   done_label=f"项目干系人 {payload['person_name']}（{fields['role']}）")
    return payload


def apply_change(op: str, payload: dict, *, project: str, actor: str, conn) -> int:
    import ledger

    if payload.get("person_id") is not None:
        person_id = _person(payload["person_id"], conn=conn)["id"]
    elif payload.get("open_id"):
        person_id = db.person_for_account(payload["open_id"], payload["person_name"], conn=conn)
    else:
        person_id = ledger.apply(ledger.Change("person", "add", payload["new_person"]), project=project,
                                 actor=actor, conn=conn)
    return db.link_project_person(project, person_id, payload["role"], side=payload["side"], duty=payload["duty"],
                                  influence=payload["influence"], source="candidate", conn=conn)


def undo_change(op: str, payload: dict, *, project: str, target_id: int | None, actor: str, conn) -> None:
    """停用这条登记；后来又改过的不动。随登记新建的人员留在组织结构里。"""
    import ledger

    row = db.get_project_person(target_id, conn=conn) if target_id else None
    if not row or not row["active"] or any(row[key] != payload[key] for key in ("role", "side", "duty", "influence")):
        raise ValueError(ledger.CHANGED_SINCE)
    db.update_project_person(target_id, active=0, conn=conn)


def change_fingerprint(op: str, payload: dict) -> str:
    import ledger

    who = payload.get("person_id") or payload.get("open_id") or "new:" + ledger.digest(payload["person_name"])
    detail = json.dumps([payload["side"], payload["duty"], payload["influence"]], ensure_ascii=False)
    return f"project_person:{who}:{ledger.digest(payload['role'])}:{ledger.digest(detail)}"
