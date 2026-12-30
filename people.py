"""Company directory, registered users and project contacts.

The directory is one tree in `org_units`: 单位 (company) → 部门 (dept, any depth, optional) → 人员 (person).
A person's 单位 and 部门 are read off the tree, never stored twice. Each person may also have one 上级
(`manager_id`, another person, any branch) for the reporting line. 职务 stays in `attributes.role`.
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable

import access
import db
import settings

# Stored type -> what people call it. team / role are earlier kinds of group node and still work.
ORG_TYPES = {"company": "单位", "dept": "部门", "team": "团队", "role": "岗位", "person": "人员"}
_TYPE_WORDS = {**{key: key for key in ORG_TYPES}, **{label: key for key, label in ORG_TYPES.items()},
               "公司": "company", "client_org": "company", "小组": "team", "人": "person"}
_CLEAR = "-"


def _aliases(person: dict) -> set[str]:
    values = db.org_attributes(person).get("aliases")
    return {value.strip() for value in values if isinstance(value, str) and value.strip()} if isinstance(values, list) else set()


def _name_key(name: str) -> str:
    """Node names in the org tree (duplicate checks, finding a node by name). Person names use normalize_name."""
    return name.strip().casefold()


def _person_names(person: dict, registered: dict | None) -> set[str]:
    names = _aliases(person)
    if person["name"]:
        names.add(person["name"])
    if registered and registered["name"]:
        names.add(registered["name"])
    return names


_NUMBER = re.compile(r"(?<![0-9A-Za-z])#?P(\d+)(?![0-9A-Za-z])")


def without_numbers(text: str) -> str:
    """去掉写给人看的话里人员的内部编号：「张工（P12）」「P12 张工」只留名字。编号和旁边的名字对得上才去掉，「P1 级问题」照旧。"""
    for number in set(_NUMBER.findall(text)):
        person = db.get_org_unit(int(number))
        if not person or person["type"] != "person":
            continue
        name = rf"(?:{'|'.join(map(re.escape, sorted(_person_names(person, None), key=len, reverse=True)))})\**"
        number = rf"#?P{number}(?![0-9A-Za-z])"

        def bracket(found: re.Match) -> str:
            rest = [part for part in re.split(r"[，,、；;]", found[3]) if not re.fullmatch(rf"\s*{number}\s*", part)]
            return found[1] + (f"{found[2]}{'，'.join(rest).strip()}{found[4]}" if rest else "")
        text = re.sub(rf"({name})\s*([（(])([^（()）\n]*{number}[^（()）\n]*)([）)])", bracket, text)
        text = re.sub(rf"{number}\s*[:：]?\s*(\**{name})", r"\1", text)
        text = re.sub(rf"({name})\s*{number}", r"\1", text)
    return text


# ── 姓名：规范化与索引。资料分拣、检索、负责人归属共用，不认识任何资料类型 ──

HONORIFICS = settings.define(
    "people_honorifics", group="资料与收件", label="称谓", kind="lines",
    default=("老师", "教授", "总", "经理", "工", "博士", "主任", "部长", "先生", "女士", "さん"),
    description="姓名以这些词结尾时按「姓 + 称谓」理解，如「吕总」是某位姓吕的人，只作弱线索。"
                "常用的固定叫法登记成人员别名后按别名精确识别，比称谓推断更准。")
# Speaker labels from transcription (S1, 说话人1, Speaker 1) name nobody.
PLACEHOLDER = re.compile(r"^(?:S\d+|说话人\s*\d+|Speaker\s*\d+)$", re.IGNORECASE)
_QUALIFIER = re.compile(r"\s*[(（][^()（）]*[)）]\s*$")
_SEPARATORS = re.compile(r"[\s·・•‧.]+")


@dataclass(frozen=True)
class PersonMention:
    """A person named in some material, as written there. Handlers fill these; nothing here knows the material type."""
    name: str
    presence: str = "attendee"  # one of PRESENCE：怎么出现在资料里（和参会人的职务 participants[].role 无关）
    side: str = ""          # 我方 / 客户 / 供应商 / 其他
    org: str = ""


PRESENCE = ("attendee", "speaker", "owner")  # 参会、发言、负责人；strongest first


def _presence_rank(presence: str) -> int:
    return PRESENCE.index(presence) if presence in PRESENCE else len(PRESENCE)


def merge_mentions(mentions: Iterable[PersonMention]) -> list[PersonMention]:
    """One mention per person, in order of first appearance, keeping the strongest presence; labels and blanks dropped."""
    merged: dict[str, PersonMention] = {}
    for mention in mentions:
        key = normalize_name(mention.name, ()).text
        if not key:
            continue
        seen = merged.get(key)
        if seen is None:
            merged[key] = mention
            continue
        stronger = mention if _presence_rank(mention.presence) < _presence_rank(seen.presence) else seen
        merged[key] = PersonMention(stronger.name, stronger.presence, seen.side or mention.side,
                                    seen.org or mention.org)
    return list(merged.values())


@dataclass(frozen=True)
class NameKey:
    """A name as the index compares it. Empty text means no usable name (blank, or a label such as S1)."""
    text: str
    keys: tuple[str, ...] = ()  # lookup keys: text, plus a word-order-free key for multi-word Latin names
    stem: str = ""              # title form: 「吕总」 -> stem 吕, title 总
    title: str = ""


def _fold(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def normalize_name(raw, titles: Iterable[str] | None = None) -> NameKey:
    """The one normalization for person names (titles default to the HONORIFICS setting).

    Full-width to half-width (NFKC), case-folded, spaces and · . removed, trailing qualifiers in brackets
    dropped (「张三（东软）」, 「Li Si (client)」). Latin names in any word order share a key.
    """
    return _normalize(str(raw or ""), tuple(HONORIFICS.get() if titles is None else titles))


@lru_cache(maxsize=8192)  # names repeat across many items; the result depends only on the arguments
def _normalize(raw: str, titles: tuple[str, ...]) -> NameKey:
    value = unicodedata.normalize("NFKC", raw).strip()
    while (trimmed := _QUALIFIER.sub("", value)) != value:
        value = trimmed
    if not value or PLACEHOLDER.match(value):
        return NameKey("")
    words = [word.casefold() for word in _SEPARATORS.split(value) if word]
    text = "".join(words)
    keys = [text]
    if len(words) > 1 and all(word.isascii() and word.isalpha() for word in words):
        keys.append("".join(sorted(words)))
    stem = title = ""
    for word in sorted({_fold(t).replace(" ", "") for t in titles}, key=len, reverse=True):
        if word and len(text) > len(word) and text.endswith(word):
            stem, title = text[:-len(word)], word
            break
    return NameKey(text, tuple(dict.fromkeys(keys)), stem, title)


@dataclass(frozen=True)
class ResolvedPerson:
    """Who a written name is. Identities: p:<人员编号>, u:<open_id> (an account with no directory entry),
    n:<规范化姓名> (nobody on record)."""
    name: str
    status: str                  # exact | ambiguous | title | unknown | none (no usable name)
    identities: tuple[str, ...] = ()


class NameIndex:
    """One read of the directory (org_units people) and accounts (users), keyed by normalized names and aliases.

    A directory entry linked to an account (feishu_id) is one identity. So is an unlinked entry whose name is
    shared by exactly one account that has no entry of its own, and the other way round.
    """

    def __init__(self, persons: list[dict], users: list[dict], *, titles: Iterable[str] = ()):
        self.titles = tuple(titles)
        self.names: dict[str, set[str]] = {}   # identity -> its names and aliases as written
        self.display: dict[str, str] = {}      # identity -> system name (the account's name when linked)
        self._by_name: dict[str, set[str]] = defaultdict(set)
        self._by_alias: dict[str, set[str]] = defaultdict(set)
        self._of_user: dict[str, str] = {}
        self._resolved: dict[str, ResolvedPerson] = {}
        accounts = {row["open_id"]: row for row in users}
        linked = {row["feishu_id"] for row in persons if row["feishu_id"] in accounts}
        loose_users, loose_people = defaultdict(list), defaultdict(list)
        for row in users:
            if row["open_id"] not in linked and (key := self.key(row["name"]).text):
                loose_users[key].append(row)
        for row in persons:
            if row["feishu_id"] not in accounts and (key := self.key(row["name"]).text):
                loose_people[key].append(row)
        for row in persons:
            account = accounts.get(row["feishu_id"])
            key = self.key(row["name"]).text
            if not account and len(loose_people[key]) == 1 and len(loose_users[key]) == 1:
                account = loose_users[key][0]
            self._add(f"p:{row['id']}", {row["name"], (account or {}).get("name") or ""}, _aliases(row),
                      (account or {}).get("name") or row["name"])
            if account:
                self._of_user[account["open_id"]] = f"p:{row['id']}"
        for row in users:
            if row["open_id"] not in self._of_user:
                identity = f"u:{row['open_id']}"
                self._add(identity, {row["name"]}, set(), row["name"])
                self._of_user[row["open_id"]] = identity

    @classmethod
    def build(cls, *, conn=None, titles: Iterable[str] | None = None) -> "NameIndex":
        return cls(db.list_org_units("person", conn=conn), db.list_users(conn=conn),
                   titles=HONORIFICS.get() if titles is None else titles)

    def key(self, raw) -> NameKey:
        return normalize_name(raw, self.titles)

    def _add(self, identity: str, names: set[str], aliases: set[str], display: str) -> None:
        names = {value.strip() for value in names if value and value.strip()}
        self.names[identity] = names | aliases
        self.display[identity] = display
        for table, values in ((self._by_name, names), (self._by_alias, aliases)):
            for value in values:
                for key in self.key(value).keys:
                    table[key].add(identity)

    def _hits(self, name: NameKey) -> tuple[set[str], bool]:
        """Identities a name points to, and whether it is someone's own name (an alias only counts when it is not)."""
        for table, own in ((self._by_name, True), (self._by_alias, False)):
            found = set().union(*(table.get(key, set()) for key in name.keys))
            if found:
                return found, own
        return set(), False

    def user_identity(self, open_id: str) -> str:
        return self._of_user.get(open_id, f"u:{open_id}")

    def resolve(self, raw) -> ResolvedPerson:
        """exact: one person; ambiguous: several share the name or alias; title: 「吕总」, any person of that surname
        (2–4 characters); unknown: nobody on record, identity n:<name> so the same stranger can be recognised again."""
        written = str(raw or "").strip()
        if written not in self._resolved:
            self._resolved[written] = self._resolve(written)
        return self._resolved[written]

    def _resolve(self, written: str) -> ResolvedPerson:
        name = self.key(written)
        if not name.text:
            return ResolvedPerson(written, "none")
        found, _ = self._hits(name)
        if not found and len(name.stem) >= 2:  # 「张三老师」 is 张三
            found, _ = self._hits(self.key(name.stem))
        if found:
            return ResolvedPerson(written, "exact" if len(found) == 1 else "ambiguous", tuple(sorted(found)))
        if name.stem:
            same_surname = {identity for key, identities in self._by_name.items()
                            if key.startswith(name.stem) and len(name.stem) < len(key) <= 4
                            for identity in identities}
            if same_surname:
                return ResolvedPerson(written, "title", tuple(sorted(same_surname)))
        return ResolvedPerson(written, "unknown", (f"n:{name.text}",))

    def names_for(self, raw: str | None) -> set[str]:
        """Every name and alias of the person a search term names. An alias shared by two people is not guessed."""
        if not raw or not str(raw).strip():
            return set()
        found, own = self._hits(self.key(raw))
        if found and (own or len(found) == 1):
            return set().union(*(self.names[identity] for identity in found))
        return {str(raw).strip()}

    def canonical(self, raw: str | None) -> str | None:
        """The system name behind a name or alias, when it points to exactly one name."""
        if not raw or not str(raw).strip():
            return None
        found, _ = self._hits(self.key(raw))
        shown = {self.display[identity] for identity in found}
        return shown.pop() if len(shown) == 1 else None


def names_for(name: str | None) -> set[str]:
    """Resolve a system name or alias without guessing between people sharing an alias."""
    if not name or not name.strip():
        return set()
    return NameIndex.build(titles=()).names_for(name)


class Org:
    """One read of the active directory, with placement (单位 / 部门) and reporting lines (上级 / 下属)."""

    def __init__(self, rows: list[dict] | None = None):
        rows = db.list_org_units() if rows is None else rows
        self.nodes = {row["id"]: row for row in rows}
        self.children: dict[int | None, list[int]] = {}
        self._reports: dict[int, list[int]] = {}
        for row in rows:
            parent = row["parent_id"] if row["parent_id"] in self.nodes else None
            self.children.setdefault(parent, []).append(row["id"])
            if self.manager(row["id"]):
                self._reports.setdefault(row["manager_id"], []).append(row["id"])

    def ancestors(self, node_id: int) -> list[dict]:
        """Nearest first. Stops at a missing or retired parent, or a loop in old data."""
        row, chain, seen = self.nodes[node_id], [], {node_id}
        while (parent := row["parent_id"]) in self.nodes and parent not in seen:
            row = self.nodes[parent]
            chain.append(row)
            seen.add(parent)
        return chain

    def placement(self, node_id: int) -> tuple[dict | None, list[dict]]:
        """(单位, 部门 from the top down): the nearest 单位 above the node and the 部门 between them."""
        depts = []
        for row in self.ancestors(node_id):
            if row["type"] == "company":
                return row, depts[::-1]
            if row["type"] == "dept":
                depts.append(row)
        return None, depts[::-1]

    def path(self, node_id: int, *, inclusive: bool = False) -> str:
        """Names from the top down to the node's parent (or to the node itself when inclusive)."""
        chain = self.ancestors(node_id)[::-1] + ([self.nodes[node_id]] if inclusive else [])
        return " / ".join(row["name"] for row in chain)

    def manager(self, node_id: int) -> dict | None:
        row = self.nodes.get(node_id) or {}
        boss = self.nodes.get(row.get("manager_id"))
        return boss if row.get("type") == "person" and boss and boss["type"] == "person" else None

    def reports(self, node_id: int) -> list[dict]:
        return [self.nodes[child] for child in self._reports.get(node_id, [])]

    def subtree(self, node_id: int) -> set[int]:
        found, stack = set(), [node_id]
        while stack:
            current = stack.pop()
            if current not in found:
                found.add(current)
                stack.extend(self.children.get(current, []))
        return found

    def describe(self, node_id: int) -> str:
        row = self.nodes[node_id]
        if row["type"] != "person":
            return f"**{row['name']}**（{ORG_TYPES.get(row['type'], row['type'])}）#{row['id']}"
        extras = [title] if (title := _title(row)) else []
        if boss := self.manager(node_id):
            extras.append(f"上级 {boss['name']}")
        return f"{row['name']} #{row['id']}" + ("　" + " · ".join(extras) if extras else "")

    def render(self, node_id: int, depth: int = 0) -> list[str]:
        """The node and everything under it, one full-width space of indent per level."""
        lines, stack, seen = [], [(node_id, depth)], set()
        while stack:
            current, level = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            lines.append("　" * level + self.describe(current))
            stack.extend((child, level + 1) for child in reversed(self.children.get(current, [])))
        return lines


def _title(row: dict) -> str:
    value = db.org_attributes(row).get("role")
    return value.strip() if isinstance(value, str) else ""


class RoleBook:
    """资料里的人是什么角色：资料自己没写时，按名字从项目干系人表（该项目的角色）和人员库（职务）补。

    只补名字唯一对上人员库某人的；同一次查询里多场资料共用一本，不重复读库。"""

    def __init__(self, index: NameIndex | None = None, *, conn=None):
        self.index = index or NameIndex.build(conn=conn)
        self._conn = conn
        self._titles = {row["id"]: _title(row) for row in db.list_org_units("person", conn=conn)}
        self._projects: dict[str, dict[int, str]] = {}

    def _person(self, name: str) -> int | None:
        found = self.index.resolve(name)
        if found.status != "exact" or len(found.identities) != 1 or not found.identities[0].startswith("p:"):
            return None
        return int(found.identities[0][2:])

    def role(self, name: str, project: str = "") -> str:
        person = self._person(name)
        if person is None:
            return ""
        if project:
            if project not in self._projects:
                self._projects[project] = {row["person_id"]: row["role"] for row in db.list_project_people(
                    project, conn=self._conn) if row["person_active"] and row["role"]}
            if person in self._projects[project]:
                return self._projects[project][person]
        return self._titles.get(person, "")


TODO_PEOPLE, TODO_ROWS = 5, 5      # 查到的人不多时，才带出各人名下的待办


def lookup(user: dict, name: str | None = None, team: str | None = None, project: str | None = None,
           *, limit: int = 30, chat_type: str = "p2p") -> dict:
    project = access.people_project(user, project)
    org = Org()
    units = org.nodes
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

    people, teams, organizations, notes = [], [], [], []
    roles_in = _project_roles(user, [row["id"] for row in units.values() if row["type"] == "person"], project, chat_type)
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
            names, attributes = _person_names(row, account), db.org_attributes(row)
            project_roles = roles_in.get(row["id"], [])
            duties = [entry.get("duty") or "" for entry in project_roles]
            if matches_name(names):
                contact_names.update(_name_key(value) for value in names)
            elif not matches_name([_title(row), *duties, *(entry["role"] for entry in project_roles)]):   # 问的是「架构师」这类职责
                continue
            ancestors = org.ancestors(row["id"])
            groups = [parent["name"] for parent in ancestors if parent["type"] == "team"]
            if isinstance(attributes.get("team"), str) and attributes["team"]:
                groups.append(attributes["team"])
            if not matches_team(groups + [parent["name"] for parent in ancestors] + duties):      # 「某某团队负责人」也算这个团队的
                continue
            unit, depts = org.placement(row["id"])
            boss = org.manager(row["id"])
            roles = [parent["name"] for parent in ancestors if parent["type"] == "role"]
            if isinstance(attributes.get("role"), str) and attributes["role"]:
                roles.append(attributes["role"])
            canonical = (account or {}).get("name") or title
            people.append({"id": f"P{row['id']}", "name": canonical, "aliases": sorted(names - {canonical}),
                           "unit": unit["name"] if unit else None,
                           "depts": [dept["name"] for dept in depts],
                           "teams": list(dict.fromkeys(groups)),
                           "role": (account or {}).get("role") or (roles[0] if roles else None),
                           "org_roles": list(dict.fromkeys(roles)),
                           "manager": boss["name"] if boss else None,
                           "reports": [report["name"] for report in org.reports(row["id"])],
                           "project": (account or {}).get("project") or None,
                           "source": ["org_units", "users"] if account else ["org_units"],
                           **({"project_roles": project_roles} if project_roles else {})})
        elif kind in ("company", "dept", "team") and matches_name([title]) and matches_team(
                [title] + [parent["name"] for parent in org.ancestors(row["id"])]):
            target = teams if kind == "team" else organizations
            entry = {"name": title, "type": ORG_TYPES[kind], "source": "org_units"}
            if path := org.path(row["id"]):
                entry["path"] = path
            target.append(entry)
    for account in registered:
        title = account["name"]
        if account["open_id"] not in matched and title and matches_name([title]) and not team_key:
            people.append({"name": title, "aliases": [], "teams": [], "role": account["role"],
                           "project": account["project"] or None, "source": ["users"]})

    if project != "" and (name_key or team_key):      # 项目知识里写到这个人、这个团队的（分工、职责），成员也能看
        for row in db.query_facts(project, types=["knowledge"], limit=-1)["items"]:
            fields = [row["title"], row["owner"] or "", row["body"] or ""]
            if name_key and not any(term in _name_key(value) for term in contact_names for value in fields):
                continue
            if matches_team(fields):
                notes.append({"title": row["title"], "body": (row["body"] or "")[:500], "project": row["project"],
                              "ref": f"#{row['id']}"})

    limit = max(1, min(100, limit))
    total = len(people) + len(teams) + len(organizations) + len(notes)
    people = people[:limit]
    teams = teams[:limit - len(people)]
    organizations = organizations[:limit - len(people) - len(teams)]
    notes = notes[:limit - len(people) - len(teams) - len(organizations)]
    if project and 0 < len(people) <= TODO_PEOPLE and access.ledger_viewer(user, chat_type) == "pm":
        for entry in people:
            entry["open_todos"] = _open_todos({entry["name"], *entry["aliases"]}, project)
    hint = ""
    if total > limit:
        hint = "还有更多结果，可按姓名、团队或项目缩小范围。"
    elif not total:
        hint = "没有符合条件的人员或组织，可换姓名、别名或团队名称。"
    return {"people": people, "teams": teams, "organizations": organizations, "notes": notes, "total": total, "hint": hint}


def _open_todos(names: set[str], project: str) -> dict:
    """名下没完成的待办：总数和最早到期的几条。查到零条也照给，助手才能放心说「没有」。"""
    found = db.query_todos(project, owner=names, sort="due", limit=TODO_ROWS)
    return {"total": found["total"], "items": [{"id": f"#T{row['id']}", "title": row["title"], "due_date": row["due_date"]}
                                               for row in found["items"]]}


def _project_roles(user: dict, ids: list[int], project: str | None, chat_type: str) -> dict[int, list[dict]]:
    """{人员编号: 在项目里的角色}（stakeholders）：只含查询范围内、本人可见的项目；影响力只给本项目 PM 看。"""
    import stakeholders

    names = [project] if project else ([row["name"] for row in db.list_projects()] if project is None else [])
    viewers = {name: viewer for name in names if (viewer := access.profile_viewer(user, name, chat_type))}
    return stakeholders.roles_by_person(ids, viewers) if viewers and ids else {}


ORG_HELP = (
    "**组织结构**\n\n"
    "单位 → 部门（可多层，也可不设）→ 人员，另记每人的上级（可跨部门）。"
    "节点写编号（如 `#12`）或名称；同名时按提示改用编号。\n\n"
    "- `/admin org` 查看用法\n"
    "- `/admin org list [类型|节点]` 不带参数看整棵树；带类型列出该类全部节点及所属；带节点只看这一支\n"
    "- `/admin org show 节点` 查看所属、职务、上级和下属\n"
    "- `/admin org add 类型 名称 [所属节点]` 新增节点，类型可用 `单位|部门|人员`"
    "（也认 `company|dept|team|role|person`）；人员已在「未归属」里时直接挂过去，不重复建\n"
    "- `/admin org move 节点 所属节点|-` 改挂到别处，`-` 表示移到顶层\n"
    "- `/admin org rename 节点 新名称` 改名\n"
    "- `/admin org remove 节点` 停用；下面还有节点时要先移走\n"
    "- `/admin org manager 人员 上级|-` 设置汇报上级，`-` 清空\n"
    "- `/admin org title 人员 职务|-` 设置职务，`-` 清空\n"
    "- `/admin org alias 姓名 [别名1,别名2]` 设置人员别名，省略别名即清空"
)


def org_kind(word: str) -> str:
    kind = _TYPE_WORDS.get(word.strip().lower())
    if not kind:
        raise ValueError(f"没有「{word}」这种类型，可用：{'、'.join(ORG_TYPES.values())}")
    return kind


def _where(org: Org, node_id: int) -> str:
    return org.path(node_id) or "未归属"


def _under(org: Org, parent: dict | None) -> str:
    return org.path(parent["id"], inclusive=True) if parent else "顶层"


def find_node(org: Org, ref: str, kind: str | None = None) -> dict:
    """One active node by #编号 or name (人员 also by alias). ValueError says how to pick when unclear."""
    ref = ref.strip()
    number = ref[1:] if ref.startswith("#") else ref
    if number.isdigit() and int(number) in org.nodes and (not kind or org.nodes[int(number)]["type"] == kind):
        return org.nodes[int(number)]
    if ref.startswith("#"):
        raise ValueError(f"没有编号 {ref} 的{ORG_TYPES.get(kind, '节点')}，用 /admin org list 查看编号。")
    rows = [row for row in org.nodes.values() if not kind or row["type"] == kind]
    found = [row for row in rows if _name_key(row["name"]) == _name_key(ref)]
    if not found:
        found = [row for row in rows if row["type"] == "person"
                 and _name_key(ref) in {_name_key(alias) for alias in _aliases(row)}]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ValueError(f"组织结构中没有{ORG_TYPES.get(kind, '')}「{ref}」，用 /admin org list 查看。")
    listing = "\n".join(f"- #{row['id']} {row['name']}（{_where(org, row['id'])}）" for row in found[:10])
    raise ValueError(f"有 {len(found)} 个「{ref}」，请改用编号：\n{listing}")


def _effective_parent(org: Org, row: dict) -> int | None:
    return row["parent_id"] if row["parent_id"] in org.nodes else None


def _node(org: Org, node_id: int, kind: str | None = None) -> dict:
    """An active node by number, for callers that already hold the id (the admin page)."""
    node = org.nodes.get(node_id)
    if not node or (kind and node["type"] != kind):
        raise ValueError(f"没有编号 #{node_id} 的{ORG_TYPES.get(kind, '节点')}，可能已停用，刷新后再试。")
    return node


def _check_parent(org: Org, parent: dict | None, node: dict | None = None) -> dict | None:
    """Only group nodes take children, and nothing goes under itself or its own branch."""
    if parent is None:
        return None
    if parent["type"] == "person":
        raise ValueError(f"「{parent['name']}」是人员，不能挂在人员下面；汇报关系请设上级（/admin org manager）。")
    if node and parent["id"] == node["id"]:
        raise ValueError(f"「{node['name']}」不能挂在自己下面。")
    if node and parent["id"] in org.subtree(node["id"]):
        raise ValueError(f"「{parent['name']}」在「{node['name']}」下面，不能把它挂到自己的下级。")
    return parent


def _parent(org: Org, ref: str | None, node: dict | None = None) -> dict | None:
    """The node to hang under, by #编号 or name; None (or `-`) for the top level."""
    if ref is None or ref.strip() == _CLEAR:
        return None
    return _check_parent(org, find_node(org, ref), node)


def _clean_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("名称不能为空。")
    if len(name) > 60:
        raise ValueError("名称最多 60 个字。")
    return name


def _taken(org: Org, kind: str, name: str, parent_id: int | None, skip: int | None = None) -> dict | None:
    """Another node of the same type and name directly under the same place."""
    return next((row for row in org.nodes.values() if row["id"] != skip and row["type"] == kind
                 and _name_key(row["name"]) == _name_key(name) and _effective_parent(org, row) == parent_id), None)


def _place(org: Org, kind: str, parent: dict | None) -> str:
    return "未归属" if kind == "person" and not parent else _under(org, parent)


def _check_manager(org: Org, person: dict, boss: dict) -> None:
    if boss["id"] == person["id"]:
        raise ValueError("不能把自己设为上级。")
    current, seen = boss, set()
    while current and current["id"] not in seen:
        if current["id"] == person["id"]:
            raise ValueError(f"{boss['name']} 已直接或间接向 {person['name']} 汇报，不能再设为其上级。")
        seen.add(current["id"])
        current = org.manager(current["id"])


def _clean_aliases(name: str, aliases) -> list[str]:
    values = re.split("[,，、]", aliases) if isinstance(aliases, str) else list(aliases or [])
    return list(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()
                              and _name_key(value) != _name_key(name)))


# ── 组织结构的改动：/admin org 命令和后台组织结构页共用，树的规则只在这里判断 ──

_UNSET = object()


def add_node(kind_word: str, name: str, parent_id: int | None = None) -> str:
    org = Org()
    kind = org_kind(kind_word)
    return _add(org, kind, name, _check_parent(org, None if parent_id is None else _node(org, parent_id)))


def _add(org: Org, kind: str, name: str, parent: dict | None) -> str:
    name = _clean_name(name)
    parent_id = parent["id"] if parent else None
    where = _place(org, kind, parent)
    if row := _taken(org, kind, name, parent_id):
        raise ValueError(f"「{where}」下已有{ORG_TYPES[kind]}「{name}」#{row['id']}。")
    loose = [row for row in org.nodes.values() if kind == "person" and row["type"] == "person"
             and _name_key(row["name"]) == _name_key(name) and _effective_parent(org, row) is None]
    if parent and len(loose) == 1:
        db.update_org_unit(loose[0]["id"], parent_id=parent_id)
        return f"✓ 已把未归属的「{name}」#{loose[0]['id']} 挂到 {where}（没有新建）"
    oid = db.add_org_unit(kind, name, parent_id=parent_id)
    return f"✓ 已添加{ORG_TYPES[kind]}「{name}」#{oid}，所属：{where}"


def change_node(node_id: int, *, name=_UNSET, parent_id=_UNSET, manager_id=_UNSET, title=_UNSET,
                aliases=_UNSET) -> list[str]:
    """Check every requested change against one snapshot of the tree, then write them in one update.

    Left-out fields stay as they are; parent_id / manager_id None means the top level / no 上级, title "" or None
    clears the 职务, aliases is a list or a comma-separated string (empty clears). Returns one line per change.
    """
    org = Org()
    node = _node(org, node_id)
    person = node["type"] == "person"
    if not person and any(value is not _UNSET for value in (manager_id, title, aliases)):
        raise ValueError(f"「{node['name']}」是{ORG_TYPES.get(node['type'], '分组')}，只有人员有上级、职务和别名。")
    fields, done = {}, []
    new_name = node["name"]
    if name is not _UNSET and (cleaned := _clean_name(name)) != node["name"]:
        if person and node["feishu_id"]:
            raise ValueError(f"「{node['name']}」关联了飞书账号，名字跟着飞书走，改了也会在其下次被 @ 时改回；"
                             "常用叫法请加别名。")
        fields["name"] = new_name = cleaned
        done.append(f"✓ 「{node['name']}」#{node['id']} 已改名为「{cleaned}」")
    parent = org.nodes.get(_effective_parent(org, node))
    if parent_id is not _UNSET:
        parent = _check_parent(org, None if parent_id is None else _node(org, parent_id), node)
        if (parent["id"] if parent else None) != _effective_parent(org, node):
            fields["parent_id"] = parent["id"] if parent else None
            done.append(f"✓ 「{new_name}」#{node['id']} 已移到 {_place(org, node['type'], parent)}")
    if not person and ("name" in fields or "parent_id" in fields):  # two people may share a name in one place
        place = parent["id"] if parent else None
        if row := _taken(org, node["type"], new_name, place, skip=node["id"]):
            raise ValueError(f"「{_place(org, node['type'], parent)}」下已有{ORG_TYPES.get(node['type'], '')}"
                             f"「{new_name}」#{row['id']}。")
    if manager_id is not _UNSET:
        boss = None if manager_id is None else _node(org, manager_id, "person")
        if boss:
            _check_manager(org, node, boss)
        if (boss["id"] if boss else None) != (org.manager(node["id"]) or {}).get("id"):
            fields["manager_id"] = boss["id"] if boss else None
            done.append(f"✓ {new_name} 的上级设为 {boss['name']}" if boss else f"✓ 已清空 {new_name} 的上级")
    attributes = db.org_attributes(node)
    if title is not _UNSET:
        title = (title or "").strip()
        if title == _CLEAR:
            title = ""
        if len(title) > 60:
            raise ValueError("职务最多 60 个字。")
        if title != _title(node):
            attributes.pop("role", None)
            if title:
                attributes["role"] = title
            fields["attributes"] = attributes
            done.append(f"✓ {new_name} 的职务设为「{title}」" if title else f"✓ 已清空 {new_name} 的职务")
    if aliases is not _UNSET:
        cleaned = _clean_aliases(new_name, aliases)
        if set(cleaned) != _aliases(node):
            attributes["aliases"] = cleaned
            fields["attributes"] = attributes
            done.append(f"✓ {new_name} 的别名已更新为 {'、'.join(cleaned)}" if cleaned else f"✓ 已清空 {new_name} 的别名")
    if fields:
        db.update_org_unit(node["id"], **fields)
    return done


def remove_node(node_id: int) -> str:
    org = Org()
    node = _node(org, node_id)
    if below := org.children.get(node["id"]):
        raise ValueError(f"「{node['name']}」下面还有 {len(below)} 个节点，先移走再停用。")
    cleared = db.deactivate_org_unit(node["id"])
    return f"✓ 已停用「{node['name']}」#{node['id']}" + (f"，{'、'.join(cleared)} 的上级已清空" if cleared else "")


def tree() -> dict:
    """The whole directory for the admin page: every active node, the tree from the top, and the unplaced."""
    org = Org()
    accounts = {row["open_id"]: row for row in db.list_users()}
    roots = org.children.get(None, [])
    loose = [node_id for node_id in roots if org.nodes[node_id]["type"] == "person"]
    tops = [node_id for node_id in roots if node_id not in loose]
    reached = set(loose).union(*(org.subtree(node_id) for node_id in tops))
    loose += [node_id for node_id in org.nodes if node_id not in reached]  # cut off by a loop in old data

    def branch(node_id: int, seen: set[int]) -> dict:
        seen.add(node_id)
        return {"id": node_id, "children": [branch(child, seen) for child in org.children.get(node_id, [])
                                            if child not in seen]}

    seen: set[int] = set()
    nodes = []
    for row in org.nodes.values():
        boss = org.manager(row["id"])
        account = accounts.get(row["feishu_id"]) if row["feishu_id"] else None
        nodes.append({
            "id": row["id"], "type": row["type"], "type_label": ORG_TYPES.get(row["type"], row["type"]),
            "name": row["name"], "parent_id": _effective_parent(org, row), "path": org.path(row["id"]),
            "title": _title(row), "aliases": sorted(_aliases(row)),
            "manager_id": boss["id"] if boss else None, "manager": boss["name"] if boss else "",
            "reports": [report["name"] for report in org.reports(row["id"])],
            "linked": bool(row["feishu_id"]),
            "account": {"name": account["name"], "role": account["role"], "status": account["status"]}
            if account else None,
        })
    return {"types": [{"key": key, "label": label} for key, label in ORG_TYPES.items()],
            "nodes": nodes, "tree": [branch(node_id, seen) for node_id in tops], "loose": loose}


def _org_list(org: Org, arg: str) -> str:
    if arg:
        try:
            kind = org_kind(arg)
        except ValueError:
            return "\n".join(org.render(find_node(org, arg)["id"]))
        rows = sorted((row for row in org.nodes.values() if row["type"] == kind),
                      key=lambda row: (not org.path(row["id"]), org.path(row["id"]), row["id"]))
        lines = [f"- {org.describe(row['id'])}　{_where(org, row['id'])}" for row in rows]
        return f"**{ORG_TYPES[kind]}**（{len(rows)}）\n" + "\n".join(lines) if rows else f"暂无{ORG_TYPES[kind]}"
    # Unplaced people (mostly cached from Feishu) go in one line under the tree, as do nodes cut off by a loop.
    roots = org.children.get(None, [])
    loose = [node_id for node_id in roots if org.nodes[node_id]["type"] == "person"]
    tops = [node_id for node_id in roots if node_id not in loose]
    lines = [line for node_id in tops for line in org.render(node_id)]
    reached = set(loose).union(*(org.subtree(node_id) for node_id in tops))
    loose += [node_id for node_id in org.nodes if node_id not in reached]
    if not lines and not loose:
        return "暂无组织单元，用 /admin org add 单位 名称 开始建。"
    counts = [f"{label} {sum(row['type'] == kind for row in org.nodes.values())}"
              for kind, label in ORG_TYPES.items() if any(row["type"] == kind for row in org.nodes.values())]
    text = "**组织结构**　" + " · ".join(counts) + ("\n" + "\n".join(lines) if lines else "")
    if loose:
        text += (f"\n\n**未归属**（{len(loose)}）：" + "、".join(f"{org.nodes[i]['name']} #{i}" for i in loose)
                 + "\n用 `/admin org move 人员 所属节点` 挂到单位或部门下。")
    return text


def _org_show(org: Org, node: dict) -> str:
    node_id = node["id"]
    lines = [f"**{node['name']}** #{node_id} · {ORG_TYPES.get(node['type'], node['type'])}",
             f"所属：{_where(org, node_id)}"]
    if node["type"] != "person":
        below = org.render(node_id)[1:]
        return "\n".join(lines + (["下面："] + below if below else ["下面还没有节点"]))
    if title := _title(node):
        lines.append(f"职务：{title}")
    if aliases := sorted(_aliases(node)):
        lines.append(f"别名：{'、'.join(aliases)}")
    boss = org.manager(node_id)
    lines.append(f"上级：{boss['name']} #{boss['id']}" if boss else "上级：未设置")
    reports = org.reports(node_id)
    lines.append("下属：" + ("、".join(f"{row['name']} #{row['id']}" for row in reports) if reports else "无"))
    return "\n".join(lines)


def _changed(done: list[str], node: dict) -> str:
    return "\n".join(done) or f"「{node['name']}」#{node['id']} 没有改动。"


def command(args: list[str]) -> str:
    sub = args[0].lower() if args else ""
    org = Org()
    try:
        if sub == "list":
            return _org_list(org, " ".join(args[1:]))
        if sub == "show" and len(args) >= 2:
            return _org_show(org, find_node(org, " ".join(args[1:])))
        if sub == "add" and len(args) >= 3:
            return _add(org, org_kind(args[1]), args[2], _parent(org, args[3] if len(args) >= 4 else None))
        if sub == "move" and len(args) >= 3:
            node = find_node(org, args[1])
            parent = _parent(org, args[2], node)
            return _changed(change_node(node["id"], parent_id=parent["id"] if parent else None), node)
        if sub == "rename" and len(args) >= 3:
            node = find_node(org, args[1])
            return _changed(change_node(node["id"], name=" ".join(args[2:])), node)
        if sub == "remove" and len(args) >= 2:
            return remove_node(find_node(org, " ".join(args[1:]))["id"])
        if sub == "manager" and len(args) >= 3:
            person = find_node(org, args[1], "person")
            boss = None if args[2] == _CLEAR else find_node(org, args[2], "person")
            return _changed(change_node(person["id"], manager_id=boss["id"] if boss else None), person)
        if sub == "title" and len(args) >= 3:
            person = find_node(org, args[1], "person")
            return _changed(change_node(person["id"], title=" ".join(args[2:])), person)
    except ValueError as exc:
        return str(exc)
    if sub == "alias" and len(args) >= 2:
        name = args[1]
        aliases = _clean_aliases(name, " ".join(args[2:]))
        if not db.set_person_aliases(name, aliases):
            return f"组织结构中没有人员「{name}」，请先用 /admin org add 人员 {name} 创建。"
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
