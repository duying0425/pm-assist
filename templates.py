"""项目模板（冷启动 P5c）：一类项目的默认值和提示，放在 ``templates/projects/*.yaml``，不是代码分支。

模板只给默认值和提示，从不直接写台账，也不能声明权限：

- 建档问题：某个档案栏目换个问法、说明，选择题只留常用选项（必须是栏目已声明的选项）；
- 起草档案：资料线索（挑资料时附给模型参考）、典型例会（问例会时当例子）；
- 里程碑骨架：PM 给出开工日期后，按周数推算日期，作为待审建议提出（``milestones_from``）；
- 项目级设置：必须登记的干系人角色、吸收提取范围补充。选定模板时写进该项目的设置，项目页看得见、改得了；
  人改过的不再覆盖，换模板时只替换上一个模板写的那份。

文件在导入时读取并校验：键、档案栏目、选项、角色写错就报错，不会带着坏模板启动。新增模板只加一个文件。
「照已有项目」（``copy_from``）把另一个项目的客户、模板、例会模式作为待审建议带过来，不带人员和台账。

项目所处的阶段也决定问什么（``templates/phases.yaml``，``phase_of``）：开工以后不再问哪天开工，量产维护不问交付物，
收尾什么都不问。写法和校验同上，阶段一一对应档案「当前阶段」的选项。
设计见 Claude 文档《pm-assist 冷启动改善方案》「项目模板与先验」。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import yaml

import db
import project_profile
import settings
import stakeholders

DIRECTORY = Path(__file__).resolve().parent / "templates" / "projects"
PHASES_FILE = DIRECTORY.parent / "phases.yaml"
FIELD = "template"
_KEYS = {"name", "order", "description", "profile", "clues", "meetings", "roles", "milestones", "extract_include",
         "extract_exclude"}
# 模板里的键 -> (写进哪个项目级设置, 接在全局值后面还是整个替换)
_SETTINGS = {"extract_include": ("absorb_extract_include", "append"),
             "extract_exclude": ("absorb_extract_exclude", "append"),
             "roles": ("onboarding_core_roles", "replace")}


@dataclass(frozen=True)
class Override:
    """某个档案栏目在这类项目里的问法；空 = 用栏目自己的。"""
    ask: str = ""
    reason: str = ""
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Template:
    name: str
    order: int
    description: str                                  # 适用说明
    profile: dict[str, Override]
    clues: tuple[str, ...]                            # 这类项目里哪些资料通常写着目标、范围、人和计划
    meetings: tuple[dict, ...]                        # 典型例会：name / frequency / attendees（写角色，不写人）
    milestones: tuple[tuple[str, int], ...]           # (名称, 开工后第几周)
    lines: dict[str, tuple[str, ...]]                 # roles / extract_include / extract_exclude


class TemplateError(ValueError):
    """模板文件有误，或不能照某个项目建；消息给人看。"""


def _texts(raw, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise TemplateError(f"{where} 应为文本清单")
    return tuple(" ".join(item.split()) for item in raw)


def parse(text: str, where: str = "模板") -> Template:
    """读一个模板文件的内容并校验；有误时抛 TemplateError。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise TemplateError(f"{where} 不是合法的 YAML：{exc}") from None
    if not isinstance(data, dict) or not str(data.get("name") or "").strip():
        raise TemplateError(f"{where} 缺少 name")
    if unknown := set(data) - _KEYS:
        raise TemplateError(f"{where} 有不认识的键：{'、'.join(sorted(map(str, unknown)))}")
    profile = {}
    for key, raw in (data.get("profile") or {}).items():
        try:
            item = project_profile.lookup(key)
        except project_profile.ProfileError as exc:
            raise TemplateError(f"{where} profile：{exc}") from None
        if not isinstance(raw, dict) or set(raw) - {"ask", "reason", "options"}:
            raise TemplateError(f"{where} profile.{key} 只能写 ask、reason、options")
        options = _texts(raw.get("options"), f"{where} profile.{key}.options")
        if options and (item.kind != "choice" or set(options) - set(item.options())):
            raise TemplateError(f"{where} profile.{key}.options 只能从「{item.label}」已有的选项里选")
        profile[item.key] = Override(str(raw.get("ask") or ""), str(raw.get("reason") or ""), options)
    lines = {key: _texts(data.get(key), f"{where} {key}") for key in _SETTINGS}
    if unknown := set(lines["roles"]) - set(stakeholders.ROLES.default):
        raise TemplateError(f"{where} roles 里有不认识的项目角色：{'、'.join(sorted(unknown))}")
    try:
        meetings = tuple(project_profile.lookup("regular_meetings").parse(data["meetings"])
                         if data.get("meetings") else ())
    except project_profile.ProfileError as exc:
        raise TemplateError(f"{where} meetings：{exc}") from None
    milestones = []
    for row in data.get("milestones") or ():
        if not isinstance(row, dict) or not row.get("title") or type(row.get("week")) is not int or row["week"] < 0:
            raise TemplateError(f"{where} milestones 每项写 title 和 week（开工后第几周）")
        milestones.append((str(row["title"]), row["week"]))
    return Template(str(data["name"]).strip(), int(data.get("order") or 100), str(data.get("description") or "").strip(),
                    profile, _texts(data.get("clues"), f"{where} clues"), meetings, tuple(milestones), lines)


def load(directory: Path = DIRECTORY) -> dict[str, Template]:
    found: dict[str, Template] = {}
    for path in sorted(directory.glob("*.yaml")):
        item = parse(path.read_text(encoding="utf-8"), path.name)
        if item.name in found:
            raise TemplateError(f"{path.name} 和别的模板重名：{item.name}")
        found[item.name] = item
    if not found:
        raise TemplateError(f"{directory} 里没有模板")
    return dict(sorted(found.items(), key=lambda pair: (pair[1].order, pair[0])))


_TEMPLATES = load()

project_profile.define(
    FIELD, label="项目类型", kind="choice", choices=tuple(_TEMPLATES), inject=("agent", "absorb"),
    ask="这个项目属于哪一类？",
    description="选定后按这类项目调整建档问题、必须登记的角色和资料提取范围。"
                + "；".join(f"{item.name}：{item.description}" for item in _TEMPLATES.values()))


# ── 阶段 ────────────────────────────────────────────────

@dataclass(frozen=True)
class Phase:
    name: str = ""                          # 空 = 还没填阶段
    clues: tuple[str, ...] = ()             # 这个阶段先看哪些资料
    skip: frozenset[str] = frozenset()      # 这个阶段不问的题（问题键）
    asks: tuple[tuple[str, str], ...] = ()  # (问题键, 换的问法)
    closed: bool = False                    # 不再推进：不提问、不提醒、不自动读资料

    def wording(self, key: str, default: str) -> str:
        return dict(self.asks).get(key, default)


_PHASE_QUESTIONS = {"milestones", "milestones:start"}     # 档案栏目以外、可以按阶段调的题


def parse_phases(text: str, where: str = "阶段") -> dict[str, Phase]:
    """读阶段规则并校验：阶段要和档案栏目的选项一一对应，问题键要认识。有误时抛 TemplateError。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise TemplateError(f"{where} 不是合法的 YAML：{exc}") from None
    expected = project_profile.lookup("phase").options()
    if not isinstance(data, dict) or set(data) != set(expected):
        raise TemplateError(f"{where} 的阶段要和档案「当前阶段」的选项一致：{'、'.join(expected)}")

    questions = _PHASE_QUESTIONS | {f"profile:{item.key}" for item in project_profile.fields()}

    def keys(raw, at: str) -> list[str]:
        if unknown := [key for key in raw if key not in questions]:
            raise TemplateError(f"{at} 里有不认识的题：{'、'.join(unknown)}")
        return list(raw)

    found = {}
    for name, raw in data.items():
        raw, at = raw or {}, f"{where} {name}"
        if not isinstance(raw, dict) or set(raw) - {"clues", "skip", "asks", "closed"}:
            raise TemplateError(f"{at} 只能写 clues、skip、asks、closed")
        asks = raw.get("asks") or {}
        if not isinstance(asks, dict) or not isinstance(raw.get("closed", False), bool):
            raise TemplateError(f"{at} 的 asks 应为「题: 问法」，closed 应为 true 或 false")
        found[name] = Phase(name, _texts(raw.get("clues"), f"{at} clues"),
                            frozenset(keys(_texts(raw.get("skip"), f"{at} skip"), at)),
                            tuple((key, " ".join(str(asks[key]).split())) for key in keys(asks, at)),
                            raw.get("closed", False))
    return found


_PHASES = parse_phases(PHASES_FILE.read_text(encoding="utf-8"), PHASES_FILE.name)


def phase_of(project: str) -> Phase:
    """项目现在的阶段和它的规则；没填时是一个空的 Phase。"""
    row = db.get_profile(project).get("phase")
    return _PHASES.get(row["value"], Phase()) if row else Phase()


# ── 类型 ────────────────────────────────────────────────

def names() -> tuple[str, ...]:
    return tuple(_TEMPLATES)


def of(project: str) -> Template | None:
    """项目选定的模板；没选返回 None。"""
    row = db.get_profile(project).get(FIELD)
    return _TEMPLATES.get(row["value"]) if row else None


def override(project: str, key: str) -> Override:
    item = of(project)
    return item.profile.get(key, Override()) if item else Override()


def prompt(project: str) -> str:
    """挑资料、起草档案时附给模型的提示：项目类型和当前阶段；都没填时为空串。"""
    item, phase, lines = of(project), phase_of(project), []
    if item:
        lines.append(f"项目类型：{item.name}（{item.description}）")
        if item.clues:
            lines.append("这类项目里，目标、范围、人和计划通常写在：" + "；".join(item.clues))
    if phase.name:
        lines.append(f"当前阶段：{phase.name}" + (f"。这个阶段先看：{'；'.join(phase.clues)}" if phase.clues else ""))
    return "\n".join(lines)


def milestones_from(project: str, start: date) -> list[dict]:
    """按开工日期推算的里程碑骨架，作为 new_fact 建议；没选模板或模板没写骨架时为空。"""
    item = of(project)
    return [{"kind": "new_fact", "type": "milestone", "title": title,
             "due_date": (start + timedelta(weeks=week)).isoformat(),
             "reason": f"「{item.name}」模板的常见里程碑，按开工日期 {start.isoformat()} 推算，请核对日期"}
            for title, week in (item.milestones if item else ())]


# ── 选定模板时写项目级设置 ─────────────────────────────────────────

def _generated(setting: settings.Setting, mode: str, lines: tuple[str, ...]) -> str | None:
    """这个模板对应的项目级设置文本；模板没写这一项时为 None（用全局值）。"""
    if not lines:
        return None
    merged = tuple(dict.fromkeys((*setting.get(), *lines))) if mode == "append" else lines
    return setting.text(merged[:settings.LINES_MAX])


@project_profile.on_change(FIELD)
def _apply_settings(project: str, old: str | None, new: str | None, actor: str, conn) -> None:
    import absorb      # noqa: F401  声明提取范围设置
    import onboarding  # noqa: F401  声明必须登记的角色

    for key, (setting_key, mode) in _SETTINGS.items():
        setting = settings.lookup(setting_key)
        before, after = (_generated(setting, mode, _TEMPLATES[name].lines[key]) if name in _TEMPLATES else None
                         for name in (old, new))
        current = db.get_project_setting(project, setting_key, conn=conn)
        if current not in (None, before):
            continue   # 人改过，模板不覆盖
        if after is not None:
            db.set_project_setting(project, setting_key, after, actor=actor, conn=conn)
        elif current is not None:
            db.delete_project_setting(project, setting_key, actor=actor, conn=conn)


# ── 照已有项目 ─────────────────────────────────────────────

def copy_from(project: str, source: str) -> list[dict]:
    """把 source 的客户、项目类型和例会模式写成给 project 的待审建议（不含参会人，也不带人员和台账）。

    权限由调用方检查（操作人要能管两个项目）。没有可照的内容时抛 TemplateError。"""
    values = project_profile.get(source)
    rows = [(key, values[key]) for key in ("client", FIELD) if key in values]
    if meetings := values.get("regular_meetings"):
        rows.append(("regular_meetings", [{**row, "attendees": ""} for row in meetings]))
    if project == source or not rows:
        raise TemplateError(f"「{source}」的档案里没有可照的内容（客户、项目类型、例会）。")
    return [{"kind": "update_profile", "field": key, "value": value, "reason": f"照项目「{source}」的档案"}
            for key, value in rows]
