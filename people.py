"""Company directory, registered users and project contacts."""
from __future__ import annotations

import re

import access
import db


def _aliases(person: dict) -> set[str]:
    values = db.org_attributes(person).get("aliases")
    return {value.strip() for value in values if isinstance(value, str) and value.strip()} if isinstance(values, list) else set()


def _name_key(name: str) -> str:
    return name.strip().casefold()


def _person_names(person: dict, registered: dict | None) -> set[str]:
    names = _aliases(person)
    if person["name"]:
        names.add(person["name"])
    if registered and registered["name"]:
        names.add(registered["name"])
    return names


def names_for(name: str | None) -> set[str]:
    """Resolve a system name or alias without guessing between people sharing an alias."""
    if not name or not name.strip():
        return set()
    key = _name_key(name)
    users = {row["open_id"]: row for row in db.list_users()}
    exact, aliases = [], []
    for person in db.list_org_units("person"):
        user = users.get(person["feishu_id"])
        names = _person_names(person, user)
        if key in {_name_key(person["name"]), _name_key(user["name"]) if user else ""}:
            exact.append(names)
        elif key in {_name_key(value) for value in names}:
            aliases.append(names)
    if exact:
        return set.union(*exact)
    if any(_name_key(user["name"]) == key for user in users.values()):
        return {name.strip()}
    if len(aliases) == 1:
        return aliases[0]
    return {name.strip()}


def owner_names() -> dict[str, str]:
    """Map every known name and alias (case-folded) to the person's system name.

    Aliases shared by two people are left out, so nobody is attributed by a guess.
    """
    users = {row["open_id"]: row for row in db.list_users()}
    index: dict[str, str] = {}
    clashes: set[str] = set()
    for person in db.list_org_units("person"):
        user = users.get(person["feishu_id"])
        canonical = (user or {}).get("name") or person["name"]
        for value in _person_names(person, user):
            key = _name_key(value)
            if index.get(key, canonical) != canonical:
                clashes.add(key)
            index[key] = canonical
    for key in clashes:
        index.pop(key, None)
    return index


def _hierarchy(row: dict, units: dict) -> list[dict]:
    ancestors, seen = [], {row["id"]}
    while (parent := row["parent_id"]) in units and parent not in seen:
        row = units[parent]
        ancestors.append(row)
        seen.add(parent)
    return ancestors


def lookup(user: dict, name: str | None = None, team: str | None = None, project: str | None = None,
           *, limit: int = 30) -> dict:
    project = access.people_project(user, project)
    units = {row["id"]: row for row in db.list_org_units()}
    registered = db.list_users(project=project)
    by_id = {row["open_id"]: row for row in registered}
    by_name = {}
    for row in registered:
        by_name.setdefault(_name_key(row["name"]), []).append(row)
    name_key = _name_key(name or "")
    team_key = _name_key(team or "")

    def matches_name(values):
        return not name_key or any(name_key in _name_key(value) for value in values)

    def matches_team(values):
        return not team_key or any(team_key in _name_key(value) for value in values)

    people, teams, organizations = [], [], []
    matched = set()
    contact_names = {name_key} if name_key else set()
    for row in units.values():
        kind, title = row["type"], row["name"]
        if kind == "person":
            candidates = by_name.get(_name_key(title), [])
            account = by_id.get(row["feishu_id"])
            if not row["feishu_id"] and len(candidates) == 1:
                account = candidates[0]
            if account:
                matched.add(account["open_id"])
            names = _person_names(row, account)
            if not matches_name(names):
                continue
            contact_names.update(_name_key(value) for value in names)
            ancestors = _hierarchy(row, units)
            attributes = db.org_attributes(row)
            groups = [parent["name"] for parent in ancestors if parent["type"] == "team"]
            if isinstance(attributes.get("team"), str) and attributes["team"]:
                groups.append(attributes["team"])
            if not matches_team(groups):
                continue
            roles = [parent["name"] for parent in ancestors if parent["type"] == "role"]
            if isinstance(attributes.get("role"), str) and attributes["role"]:
                roles.append(attributes["role"])
            canonical = (account or {}).get("name") or title
            people.append({"name": canonical, "aliases": sorted(names - {canonical}),
                           "teams": list(dict.fromkeys(groups)),
                           "role": (account or {}).get("role") or (roles[0] if roles else None),
                           "org_roles": list(dict.fromkeys(roles)),
                           "project": (account or {}).get("project") or None,
                           "source": ["org_units", "users"] if account else ["org_units"]})
        elif kind in ("team", "company", "dept", "client_org") and matches_name([title]) and matches_team([title]):
            target = teams if kind == "team" else organizations
            target.append({"name": title, "type": kind, "source": "org_units"})
    for account in registered:
        title = account["name"]
        if account["open_id"] not in matched and title and matches_name([title]) and not team_key:
            people.append({"name": title, "aliases": [], "teams": [], "role": account["role"],
                           "project": account["project"] or None, "source": ["users"]})

    if project != "":
        facts = db.query_facts(project, types=["team", "client", "org"],
                               dimensions=access.fact_dimensions(user), limit=-1)
        for row in facts["items"]:
            fields = [row["title"], row["owner"] or "", row["body"] or ""]
            if name_key and not any(term in _name_key(value) for term in contact_names for value in fields):
                continue
            if matches_team(fields):
                target = teams if row["type"] == "team" else organizations
                target.append({"name": row["title"], "type": row["type"], "body": (row["body"] or "")[:500],
                               "project": row["project"], "ref": f"#{row['id']}", "source": "facts"})

    limit = max(1, min(100, limit))
    total = len(people) + len(teams) + len(organizations)
    people = people[:limit]
    teams = teams[:limit - len(people)]
    organizations = organizations[:limit - len(people) - len(teams)]
    hint = ""
    if total > limit:
        hint = "还有更多结果，可按姓名、团队或项目缩小范围。"
    elif not total:
        hint = "没有符合条件的人员或组织，可换姓名、别名或团队名称。"
    return {"people": people, "teams": teams, "organizations": organizations, "total": total, "hint": hint}


ORG_HELP = (
    "**组织结构**\n\n"
    "- `/admin org` 查看用法\n"
    "- `/admin org list [类型]` 列出组织单元\n"
    "- `/admin org add 类型 名称 [父ID]` 新增组织单元，"
    "类型可用 `company|dept|team|role|client_org|person`，父 ID 可省略\n"
    "- `/admin org alias 姓名 [别名1,别名2]` 设置人员别名，省略别名即清空"
)


def command(args: list[str]) -> str:
    sub = args[0].lower() if args else ""
    if sub == "list":
        rows = db.list_org_units(type_=args[1] if len(args) > 1 else None)
        return "\n".join(f"{'  ' if row['parent_id'] else ''}#{row['id']} [{row['type']}] {row['name']}"
                         for row in rows) or "暂无组织单元"
    if sub == "add" and len(args) >= 3:
        kind, name = args[1:3]
        parent_id = int(args[3]) if len(args) >= 4 else None
        oid = db.add_org_unit(kind, name, parent_id=parent_id)
        return f"✓ 已添加组织单元 #{oid} [{kind}] {name}"
    if sub == "alias" and len(args) >= 2:
        name = args[1]
        aliases = list(dict.fromkeys(value.strip() for value in re.split("[,，]", " ".join(args[2:]))
                                     if value.strip() and _name_key(value) != _name_key(name)))
        if not db.set_person_aliases(name, aliases):
            return f"组织结构中没有人员「{name}」，请先用 /admin org add person {name} 创建。"
        return f"✓ {name} 的别名已更新为 {'、'.join(aliases)}" if aliases else f"✓ 已清空 {name} 的别名"
    return ORG_HELP


def find_user(key: str) -> tuple[dict | None, str]:
    """按 open_id 或姓名找一个用户（/admin user 各子命令、/absorb owner 共用）。

    先认 open_id，再认完整姓名；同名多人或只部分匹配时不替管理员猜，返回提示让其改用 open_id。
    """
    key = key.strip()
    if not key:
        return None, "请提供姓名或 open_id"
    user = db.get_user(key)
    if user:
        return user, ""
    rows = db.list_users()
    exact = [r for r in rows if (r["name"] or "").strip() == key]
    if len(exact) == 1:
        return exact[0], ""

    def _listing(found: list) -> str:
        return "\n".join(f"- {r['name'] or '(未知)'}  {r['open_id']}" for r in found[:10])

    if exact:
        return None, f"有 {len(exact)} 个叫「{key}」的用户，请改用 open_id：\n{_listing(exact)}"
    partial = [r for r in rows if key in (r["name"] or "")]
    if partial:
        return None, f"没有叫「{key}」的用户，你要找的是不是：\n{_listing(partial)}"
    return None, f"找不到用户：{key}"
