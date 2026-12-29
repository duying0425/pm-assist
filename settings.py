"""运行参数注册表：每个设置项只在读它的模块里声明一次，后台配置页、校验、默认值和修改记录都从声明来。

声明（模块顶层，与读取它的代码放在一起）::

    PUSH_GAP = settings.define("candidate_push_gap_hours", group="待审建议", label="推送间隔",
                               kind="float", default=4, minimum=0.5, maximum=168, unit="小时",
                               description="……")

读取：``PUSH_GAP.get()`` 返回按类型转换好的值；库里的值坏了记一次日志并回落到默认值，功能不会因此报错。
后台：``describe()`` 列出全部声明和当前值，``update()`` / ``reset()`` 按声明校验后写入并记录修改，
``history()`` 返回修改记录。新功能只需声明，配置页自动出现，不用改 web_admin.py 和 admin.html。

按项目覆盖：声明时写 ``per_project=True``，读取时传 ``X.get(project=项目名)``，先查该项目的覆盖值
（``project_settings``），没有再落回全局值。后台项目页「本项目设置」只列这些项，``update`` / ``reset`` /
``describe`` / ``history`` 带 ``project=`` 即按项目读写，修改记录同在 ``setting_changes``（``project`` 列）。

值仍存在 ``system_settings`` 键值表（文本），修改记录在 ``setting_changes``（db.set_setting /
db.delete_setting 在同一事务里写）。本模块在导入时不访问数据库：db.py 自己也声明设置项，
数据库只在读写时才导入，避免循环导入。
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)

KINDS = ("int", "float", "bool", "choice", "text", "lines")
LINES_MAX, LINE_CHARS = 20, 200  # lines：多行清单（每行一条），读出来是字符串元组
# 配置页的分组顺序；没列在这里的新分组按首次声明的顺序排在后面
GROUP_ORDER = ("AI 模型", "对话与工具循环", "AI 洗盘", "无感支持", "待审建议", "待办提醒", "资料与收件", "资料吸收", "聊天记录", "项目启动", "系统")
IMMEDIATE = "立即生效"
_TRUE = frozenset({"1", "true", "on", "yes", "开"})
_FALSE = frozenset({"0", "false", "off", "no", "关"})
_SHANGHAI = timezone(timedelta(hours=8))


class SettingError(ValueError):
    """声明拒绝的值；消息原样显示给管理员。"""


@dataclass(frozen=True, eq=False)
class Setting:
    key: str
    label: str
    group: str
    description: str
    kind: str
    default: Any
    minimum: float | None = None
    maximum: float | None = None
    unit: str = ""
    choices: tuple[tuple[str, str], ...] = ()
    check: Callable[[str], str | None] | None = None  # 仅 text：返回错误说明，合格返回 None
    applies: str = IMMEDIATE
    per_project: bool = False  # 可在项目页按项目覆盖

    # ── 转换 ──────────────────────────────────────────────

    def parse(self, raw: Any, *, check_range: bool = True) -> Any:
        """把库里或后台提交的文本转换成值；不合格时抛 SettingError。

        范围只在写入时检查（check_range=True）。读取时库里的数字即使超出范围也照用：那是有人
        直接写进库的（测试、排障），悄悄换成默认值反而难查；类型不对才回落到默认值。"""
        if self.kind == "lines":
            items = raw if isinstance(raw, (list, tuple)) else str(raw if raw is not None else "").splitlines()
            lines = tuple(line for line in (" ".join(str(item).split()) for item in items) if line)
            if not lines:
                raise SettingError("至少写一行。")
            if len(lines) > LINES_MAX:
                raise SettingError(f"最多 {LINES_MAX} 行。")
            if any(len(line) > LINE_CHARS for line in lines):
                raise SettingError(f"每行不超过 {LINE_CHARS} 字。")
            problem = self.check("\n".join(lines)) if self.check else None
            if problem:
                raise SettingError(problem)
            return lines
        text = str(raw).strip() if raw is not None else ""
        if self.kind == "bool":
            word = text.lower()
            if word in _TRUE:
                return True
            if word in _FALSE:
                return False
            raise SettingError("请选择开或关。")
        if self.kind == "choice":
            for value, _label in self.choices:
                if text == value:
                    return value
            raise SettingError("可选：" + "、".join(f"{label}（{value}）" for value, label in self.choices))
        if self.kind == "text":
            if not text:
                raise SettingError("不能为空。")
            problem = self.check(text) if self.check else None
            if problem:
                raise SettingError(problem)
            return text
        try:
            number = int(text) if self.kind == "int" else float(text)
        except ValueError:
            raise SettingError("请填整数。" if self.kind == "int" else "请填数字。") from None
        if isinstance(number, float) and not math.isfinite(number):
            raise SettingError("请填有限的数字。")
        if not check_range:
            return number
        low = self.minimum if self.minimum is not None else -math.inf
        high = self.maximum if self.maximum is not None else math.inf
        if not low <= number <= high:
            raise SettingError(f"范围是 {self.range_text()}。")
        return number

    def text(self, value: Any) -> str:
        """值的存储形式；同一个值总是写成同一段文本。"""
        if self.kind == "bool":
            return "1" if value else "0"
        if self.kind == "float":
            value = float(value)
            return str(int(value)) if value.is_integer() else repr(value)
        if self.kind == "lines":
            return "\n".join(value)
        return str(value)

    def label_of(self, value: Any) -> str:
        """给人看的值：开关写开/关，选项写选项名，数字带单位。"""
        if self.kind == "bool":
            return "开" if value else "关"
        if self.kind == "choice":
            return dict(self.choices).get(value, str(value))
        shown = self.text(value)
        return f"{shown} {self.unit}" if self.unit and self.kind in ("int", "float") else shown

    def range_text(self) -> str:
        if self.minimum is None and self.maximum is None:
            return ""
        low = "" if self.minimum is None else self.text(self.minimum)
        high = "" if self.maximum is None else self.text(self.maximum)
        return f"{low}–{high}" + (f" {self.unit}" if self.unit else "")

    # ── 读取 ──────────────────────────────────────────────

    def get(self, project: str | None = None) -> Any:
        """当前值。per_project 的项传 project 时先用该项目的覆盖值；其余项忽略 project。"""
        if project and self.per_project:
            raw = _db().get_project_setting(project, self.key)
            if raw is not None:
                try:
                    return self.parse(raw, check_range=False)
                except SettingError as exc:
                    _warn_invalid(self, raw, exc, project)
        raw = _db().get_setting(self.key, None)
        if raw is None:
            return self.default
        try:
            return self.parse(raw, check_range=False)
        except SettingError as exc:
            _warn_invalid(self, raw, exc)
            return self.default

    def in_range(self, value: Any) -> bool:
        if self.kind not in ("int", "float"):
            return True
        return ((self.minimum is None or value >= self.minimum)
                and (self.maximum is None or value <= self.maximum))


_REGISTRY: dict[str, Setting] = {}
_WARNED: set[tuple[str, str]] = set()


def _db():
    import db

    return db


def _warn_invalid(setting: Setting, raw: str, exc: SettingError, project: str = ""):
    if (setting.key, raw, project) not in _WARNED:
        _WARNED.add((setting.key, raw, project))
        log.warning("setting %s%s has invalid stored value %r (%s); using %s",
                    setting.key, f" (project {project})" if project else "", raw, exc,
                    "the global value" if project else f"default {setting.default!r}")


# ── 声明 ──────────────────────────────────────────────

def define(key: str, *, label: str, group: str, description: str, kind: str, default: Any,
           minimum: float | None = None, maximum: float | None = None, unit: str = "",
           choices: tuple[tuple[str, str], ...] | list = (), check: Callable[[str], str | None] | None = None,
           applies: str = IMMEDIATE, per_project: bool = False) -> Setting:
    """登记一个设置项并返回它。声明有误（类型、范围、默认值不合格）时在导入时就报错。"""
    if kind not in KINDS:
        raise ValueError(f"setting {key}: unknown kind {kind!r}")
    if kind == "choice" and not choices:
        raise ValueError(f"setting {key}: choice needs choices")
    if check is not None and kind not in ("text", "lines"):
        raise ValueError(f"setting {key}: check only applies to text")
    if (minimum is not None or maximum is not None) and kind not in ("int", "float"):
        raise ValueError(f"setting {key}: minimum/maximum only apply to numbers")
    setting = Setting(key=key, label=label, group=group, description=description, kind=kind, default=default,
                      minimum=minimum, maximum=maximum, unit=unit,
                      choices=tuple((str(v), str(l)) for v, l in choices), check=check, applies=applies,
                      per_project=per_project)
    try:
        normalized = setting.parse(setting.text(default))
    except SettingError as exc:
        raise ValueError(f"setting {key}: default {default!r} is invalid: {exc}") from None
    object.__setattr__(setting, "default", normalized)
    existing = _REGISTRY.get(key)
    if existing is not None and (existing.kind, existing.default, existing.group, existing.label,
                                 existing.per_project) != (
            setting.kind, setting.default, setting.group, setting.label, setting.per_project):
        raise ValueError(f"setting {key} is already declared differently")
    _REGISTRY[key] = setting
    return setting


def lookup(key: str) -> Setting:
    try:
        return _REGISTRY[key]
    except KeyError:
        raise KeyError(f"未知配置项：{key}") from None


def get(key: str, project: str | None = None) -> Any:
    return lookup(key).get(project)


def all_settings() -> list[Setting]:
    """按配置页顺序：先按分组（GROUP_ORDER，其余按首次声明），组内按声明顺序。"""
    groups: list[str] = list(GROUP_ORDER)
    for setting in _REGISTRY.values():
        if setting.group not in groups:
            groups.append(setting.group)
    position = {group: index for index, group in enumerate(groups)}
    order = {key: index for index, key in enumerate(_REGISTRY)}
    return sorted(_REGISTRY.values(), key=lambda s: (position[s.group], order[s.key]))


# ── 后台 ──────────────────────────────────────────────

def _for_project(key: str, project: str | None) -> Setting:
    setting = lookup(key)
    if project and not setting.per_project:
        raise SettingError("这一项不能按项目设置。")
    return setting


def update(key: str, raw: Any, actor: str, *, project: str | None = None) -> dict:
    """按声明校验后写入并记录修改人；带 project 时写该项目的覆盖值。返回该项的最新描述。"""
    setting = _for_project(key, project)
    value = setting.parse(raw)
    if project:
        _db().set_project_setting(project, key, setting.text(value), actor=actor)
    else:
        _db().set_setting(key, setting.text(value), actor=actor)
    return describe(key, project=project)


def reset(key: str, actor: str, *, project: str | None = None) -> dict:
    """恢复默认：删除库里的值并记录。带 project 时删该项目的覆盖值，回到全局值。"""
    _for_project(key, project)
    if project:
        _db().delete_project_setting(project, key, actor=actor)
    else:
        _db().delete_setting(key, actor=actor)
    return describe(key, project=project)


def _stored_value(setting: Setting, raw: str | None, fallback: Any) -> tuple[Any, bool]:
    """(值, 库里的值是否无效)；没有存值或存值无效时用 fallback。"""
    if raw is None:
        return fallback, False
    try:
        return setting.parse(raw, check_range=False), False
    except SettingError:
        return fallback, True


def describe(key: str | None = None, *, project: str | None = None) -> Any:
    """配置页用的数据：声明、当前值、默认值、是否改过、库里的值是否无效、最后修改人和时间。

    带 project 时只列可按项目设置的项，``overridden`` 指本项目有覆盖值，``inherited_label`` 是全局值；
    不带时每项另附 ``project_overrides``（哪些项目覆盖了、覆盖成什么）。"""
    db = _db()
    stored = db.setting_rows()
    last = db.last_setting_changes(project or "")
    overrides: dict[str, list[dict]] = {}
    for row in db.project_setting_rows(project if project else None):
        overrides.setdefault(row["key"], []).append(row)
    names = _names({change["actor"] for change in last.values()})
    if key:
        chosen = [_for_project(key, project)]
    else:
        chosen = [s for s in all_settings() if s.per_project or not project]
    items = []
    for setting in chosen:
        raw = stored.get(setting.key, {}).get("value")
        global_value, global_invalid = _stored_value(setting, raw, setting.default)
        own = overrides.get(setting.key, [])
        if project:
            raw = own[0]["value"] if own else None
            value, invalid = _stored_value(setting, raw, global_value)
            updated = own[0]["updated_at"] if own else ""
        else:
            value, invalid = global_value, global_invalid
            updated = stored.get(setting.key, {}).get("updated_at") or ""
        change = last.get(setting.key)
        item = {
            "key": setting.key,
            "label": setting.label,
            "group": setting.group,
            "description": setting.description,
            "kind": setting.kind,
            "unit": setting.unit,
            "choices": [list(choice) for choice in setting.choices],
            "min": setting.minimum,
            "max": setting.maximum,
            "range": setting.range_text(),
            "applies": setting.applies,
            "per_project": setting.per_project,
            "default": setting.text(setting.default),
            "default_label": setting.label_of(setting.default),
            "value": setting.text(value),
            "value_label": setting.label_of(value),
            "stored": raw,
            "overridden": raw is not None,
            "invalid": invalid,
            "out_of_range": not setting.in_range(value),
            "changed_at": _local(change["created_at"]) if change else updated[:16],
            "changed_by": (names.get(change["actor"], change["actor"]) or "命令或系统") if change else "",
        }
        if project:
            item["project"] = project
            item["inherited"] = setting.text(global_value)
            item["inherited_label"] = setting.label_of(global_value)
        else:
            item["project_overrides"] = [
                {"project": row["project"], "value_label": _shown(setting, row["value"])} for row in own]
        items.append(item)
    return items[0] if key else items


def history(key: str | None = None, limit: int = 50, *, project: str | None = None) -> list[dict]:
    """最近的修改记录，新的在前。旧值/新值为 NULL 的显示为「默认值 …」（项目覆盖为「沿用全局」）。

    project=None 列全部（全局和各项目），否则只列该项目的覆盖值修改。"""
    rows = _db().list_setting_changes(key=key, limit=limit, project=project)
    names = _names({row["actor"] for row in rows})
    result = []
    for row in rows:
        setting = _REGISTRY.get(row["key"])
        scope = row.get("project") or ""
        result.append({
            "id": row["id"],
            "key": row["key"],
            "label": setting.label if setting else row["key"],
            "group": setting.group if setting else "",
            "project": scope,
            "old": _shown(setting, row["old_value"], scope),
            "new": _shown(setting, row["new_value"], scope),
            "actor": names.get(row["actor"], row["actor"]) or "命令或系统",
            "at": _local(row["created_at"]),
        })
    return result


def _shown(setting: Setting | None, raw: str | None, project: str = "") -> str:
    if raw is None:
        if project:
            return "沿用全局"
        return f"默认值 {setting.label_of(setting.default)}" if setting else "默认值"
    if setting is None:
        return raw
    try:
        return setting.label_of(setting.parse(raw, check_range=False))
    except SettingError:
        return f"{raw}（无效）"


def _names(open_ids: set[str]) -> dict[str, str]:
    db = _db()
    names = {}
    for open_id in filter(None, open_ids):
        user = db.get_user(open_id)
        names[open_id] = (user or {}).get("name") or open_id
    return names


def _local(stamp: str) -> str:
    """setting_changes.created_at 是 UTC 的 CURRENT_TIMESTAMP；页面显示北京时间到分钟。"""
    try:
        moment = datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return stamp or ""
    return moment.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")


# ── 常用的格式检查 ──────────────────────────────────────────

def hour_range(text: str) -> str | None:
    """「起-止」两个 0–23 的整点，如 21-8；起止相同表示不设时段。"""
    start, sep, end = text.partition("-")
    if not sep or not start.strip().isdigit() or not end.strip().isdigit():
        return "格式为「起-止」两个整点，如 21-8。"
    if not (0 <= int(start) <= 23 and 0 <= int(end) <= 23):
        return "整点范围是 0–23。"
    return None


def single_token(text: str) -> str | None:
    return "不能包含空格。" if any(ch.isspace() for ch in text) else None
