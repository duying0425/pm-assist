"""Parse, merge, rebuild and display meeting records from pm-meeting/1 originals."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
from collections import defaultdict, deque
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import access
import candidates
import db
import intake
import people
import roster
import routing
import settings
from intake import validation_error as _error


TZ_SHANGHAI = timezone(timedelta(hours=8))
log = logging.getLogger(__name__)
SECTIONS = ("摘要", "决议", "行动项", "逐字稿")
SOURCE_FIELDS = ("channel", "producer", "minute_url", "minute_token", "audio_sha256")
# 缺失项只报必填的：其余字段（end、category、参会人的 side/org/role/speaker、source 的链接和指纹）有了更好，
# 没有也不算缺，免得回执里一长串「缺失」让人分不清哪些真要补。
REQUIRED_HEADER = ("artifact", "title", "start", "participants")
REQUIRED_SOURCE = ("channel",)
REQUIRED_PARTICIPANT = ("name",)
SECTIONS_BY_ARTIFACT = {"summary": ("摘要", "决议", "行动项"), "transcript": ("逐字稿",), "full": SECTIONS}
ARTIFACTS = {"summary", "transcript", "full"}
VISIBILITIES = {"project", "personal"}
CATEGORIES = {"周会", "评审", "客户沟通", "内部讨论", "其他"}
MAPPINGS = {"source", "inferred", "confirmed"}
SIDES = {"我方", "客户", "供应商", "其他"}
_ACTION_RE = re.compile(r"^\s*-\s*\[([ xX])\]\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*$")
_TRANSCRIPT_RE = re.compile(
    r"^\s*\[(\d{2}):(\d{2}):(\d{2})\]\s*(.*?)\s*[：:]\s*(.*)$"
)
_NAMED_SPEAKER_RE = re.compile(r"^(.*?)[(（]([^()（）]+)[)）]$")


kind = "meeting"
schema_prefix = "pm-meeting"
label = "会议"
id_alias = "meeting_id"
MOVE_COMMAND = "/meeting move"
ORIGIN = "meeting"      # 会议产生的待审建议（行动项、AI 建议）在待审队列里的来源
SUGGEST = settings.define(
    "meeting_suggest", group="资料与收件", label="会议 AI 建议", kind="bool", default=True,
    description="会议登记进项目后，让模型对照台账读摘要、决议和行动项，提出决议、风险、问题、里程碑等台账变更，"
                "进待审建议（行动项本身另由收集器提为待办）。用资料吸收的每日额度。")
CONFIRMED_ROUTES = frozenset({"explicit", "name", "manual", MOVE_COMMAND})   # 归属靠得住的分拣方式，用来对照别的规则


class MeetingSourceUnavailable(intake.IntakeError):
    def __init__(self, meeting_id: int, errors: list[dict]):
        super().__init__("已有原件缺失，请管理员检查 INTAKE_STORE_DIR")
        self.meeting_id = f"M{meeting_id}"
        self.errors = errors


@dataclass
class ParsedMeeting:
    document: intake.Document
    header: dict
    sections: dict
    summary: str
    decisions: list[dict]
    actions: list[dict]
    transcript: list[dict]
    missing: list[str]
    inferred: list[str]
    warnings: list[str]
    errors: list[dict]
    received_at: datetime
    unsupported_type: bool

    @property
    def counts(self) -> dict:
        return _counts(self.decisions, self.actions, self.transcript)

    def to_report(self) -> intake.IntakeReport:
        return intake.IntakeReport(
            title=self.header.get("title", ""), start=self.header.get("start", ""),
            counts=self.counts, missing=self.missing, inferred=self.inferred,
            warnings=self.warnings, errors=self.errors,
            detail="暂不支持的资料类型" if self.unsupported_type else "",
        )


def _counts(decisions: list, actions: list, transcript: list) -> dict:
    return {"decisions": len(decisions), "actions": len(actions), "transcript_lines": len(transcript)}


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _normalize_text_field(values: dict, key: str, field: str, errors: list[dict]) -> None:
    value = values.get(key)
    if type(value) in (int, float):
        values[key] = str(value)
    elif value is not None and not isinstance(value, str):
        errors.append(_error(
            field, f"应为字符串或 null，实际是 {type(value).__name__}",
            f"按模板填写 {field}，不知道时写 null",
        ))


def _listed(value: Any, allowed: set[str], field: str, warnings: list[str],
            *, unknown: str | None = None) -> str:
    """Values outside a recommended list are kept (or replaced by `unknown`) with a warning, never rejected."""
    if _is_blank(value):
        return ""
    text = str(value).strip()
    if text in allowed:
        return text
    kept = text if unknown is None else unknown
    warnings.append(
        f"文件头 {field} 的值「{text}」不在 {'、'.join(sorted(allowed))} 中，"
        + (f"已按「{kept}」登记" if kept else "已按未填写登记")
    )
    return kept


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_value(v) for v in value]
    return value


def _normalize_datetime(value: Any, field: str, warnings: list[str], errors: list[dict]) -> str:
    if _is_blank(value):
        return ""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        return value.isoformat()
    elif isinstance(value, str):
        raw = value.strip()
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                return date.fromisoformat(raw).isoformat()
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            errors.append(_error(
                field,
                f"无法识别「{raw}」",
                "写成 2026-12-03、2026-12-03T14:00:00+08:00 或 null",
            ))
            return ""
    else:
        errors.append(_error(
            field,
            f"应为 ISO 8601 日期或日期时间，实际是 {type(value).__name__}",
            "写成 2026-12-03、2026-12-03T14:00:00+08:00 或 null",
        ))
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ_SHANGHAI)
        warnings.append(f"文件头 {field} 未写时区，已按 +08:00 登记")
    return parsed.isoformat()


def _minute_token(minute_url: Any) -> str:
    if not isinstance(minute_url, str) or not minute_url.strip():
        return ""
    try:
        parts = [part for part in urlparse(minute_url.strip()).path.split("/") if part]
        if "minutes" in parts:
            index = parts.index("minutes")
            return parts[index + 1] if index + 1 < len(parts) else ""
    except ValueError:
        pass
    return ""


def _parse_sections(lines: list[str], body_line_offset: int) -> tuple[dict[str, dict], list[str]]:
    sections: dict[str, dict] = {}
    warnings: list[str] = []
    current: str | None = None
    for index, line in enumerate(lines, start=1):
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            current = match.group(1).strip()
            if current in sections:
                warnings.append(
                    f"章节「{current}」在文件第 {body_line_offset + index} 行重复，内容已合并登记"
                )
            sections.setdefault(current, {"lines": [], "raw": "", "heading_line": body_line_offset + index})
            continue
        if current is not None:
            sections[current]["lines"].append({
                "text": line,
                "section_line": len(sections[current]["lines"]) + 1,
                "file_line": body_line_offset + index,
            })
    for section in sections.values():
        section["raw"] = "\n".join(row["text"] for row in section["lines"]).strip("\n")
    return sections, warnings


def _warning(section: str, row: dict, message: str) -> str:
    return (
        f"{section}第 {row['section_line']} 行（文件第 {row['file_line']} 行）{message}，"
        "已按原文保守登记"
    )


def _parse_decisions(section: dict | None, warnings: list[str]) -> list[dict]:
    decisions = []
    if not section:
        return decisions
    for row in section["lines"]:
        raw = row["text"].strip()
        if not raw:
            continue
        if raw.startswith("- ") and raw[2:].strip():
            text = raw[2:].strip()
        else:
            warnings.append(_warning("决议", row, "应以「- 」开头"))
            text = row["text"]
        decisions.append({"text": text, "raw": row["text"], "line": row["file_line"]})
    return decisions


def _parse_actions(section: dict | None, warnings: list[str]) -> list[dict]:
    actions = []
    if not section:
        return actions
    for row in section["lines"]:
        raw = row["text"].strip()
        if not raw:
            continue
        match = _ACTION_RE.match(raw)
        valid = bool(match)
        if match:
            mark, owner, due, content = match.groups()
            owner, due, content = owner.strip(), due.strip(), content.strip()
            if not content:
                valid = False
            if due:
                try:
                    date.fromisoformat(due)
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
                        valid = False
                except ValueError:
                    valid = False
        if not valid:
            warnings.append(_warning(
                "行动项", row, "格式应为「- [ ] 负责人 | YYYY-MM-DD | 内容」且负责人、日期可留空"
            ))
            actions.append({
                "owner": "", "due": "", "done": False, "text": row["text"],
                "raw": row["text"], "line": row["file_line"], "valid": False,
            })
            continue
        actions.append({
            "owner": owner,
            "due": due,
            "done": mark.lower() == "x",
            "text": content,
            "raw": row["text"],
            "line": row["file_line"],
            "valid": True,
        })
    return actions


def _parse_transcript(section: dict | None, warnings: list[str]) -> list[dict]:
    transcript = []
    if not section:
        return transcript
    for row in section["lines"]:
        raw = row["text"].strip()
        if not raw:
            continue
        match = _TRANSCRIPT_RE.match(raw)
        if not match:
            warnings.append(_warning(
                "逐字稿", row, "格式应为「[HH:MM:SS] 姓名(标签)：内容」或「[HH:MM:SS] S1：内容」"
            ))
            transcript.append({
                "seq": len(transcript) + 1, "ts": None, "speaker": "", "name": "",
                "text": row["text"], "raw": row["text"], "line": row["file_line"], "valid": False,
            })
            continue
        hours, minutes, seconds, identity, content = match.groups()
        if int(minutes) > 59 or int(seconds) > 59 or not identity.strip():
            warnings.append(_warning("逐字稿", row, "时间或说话人标签格式无效"))
            transcript.append({
                "seq": len(transcript) + 1, "ts": None, "speaker": "", "name": "",
                "text": row["text"], "raw": row["text"], "line": row["file_line"], "valid": False,
            })
            continue
        identity = identity.strip()
        named = _NAMED_SPEAKER_RE.match(identity)
        if named:
            name, speaker = named.group(1).strip(), named.group(2).strip()
        elif people.PLACEHOLDER.match(identity):
            name, speaker = "", identity
        else:
            name, speaker = identity, ""
        transcript.append({
            "seq": len(transcript) + 1,
            "ts": int(hours) * 3600 + int(minutes) * 60 + int(seconds),
            "speaker": speaker,
            "name": name,
            "text": content,
            "raw": row["text"],
            "line": row["file_line"],
            "valid": True,
        })
    return transcript


def parse(document: intake.Document | str, *, received_at: datetime | None = None) -> ParsedMeeting:
    """Parse and validate pm-meeting/1 Markdown."""
    if isinstance(document, str):
        document = intake.read_document(document)
    received_at = received_at or datetime.now(TZ_SHANGHAI)
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=TZ_SHANGHAI)
    errors = list(document.errors)
    missing: list[str] = []
    inferred: list[str] = []
    header = dict(document.header)
    unsupported_type = document.unsupported_type
    sections, warnings = _parse_sections(document.body, document.body_offset)
    if not document.errors:
        schema = header.get("schema")
        if schema != "pm-meeting/1":
            unsupported_type = True
            errors.append(_error(
                "schema", f"暂不支持的 schema「{schema}」", "写成 schema: pm-meeting/1"
            ))

        source = header.get("source")
        if source is None:
            source = {}
        elif not isinstance(source, dict):
            errors.append(_error("source", "source 必须是键值对象", "按模板填写 source.channel 等子字段"))
            source = {}
        source = dict(source)

        for field in SOURCE_FIELDS:
            _normalize_text_field(source, field, f"source.{field}", errors)
        for field in ("title", "project_hint"):
            _normalize_text_field(header, field, field, errors)

        # Only visibility decides who may see the meeting, so only it rejects unknown values.
        visibility = header.get("visibility")
        if _is_blank(visibility):
            visibility = "project"
        elif not isinstance(visibility, str) or visibility not in VISIBILITIES:
            errors.append(_error(
                "visibility", f"不支持的值「{visibility}」", "使用 project、personal 或 null"
            ))
        _normalize_text_field(header, "artifact", "artifact", errors)
        _normalize_text_field(header, "category", "category", errors)
        artifact = _listed(header.get("artifact"), ARTIFACTS, "artifact", warnings, unknown="")
        category = _listed(header.get("category"), CATEGORIES, "category", warnings)

        start = _normalize_datetime(header.get("start"), "start", warnings, errors)
        end = _normalize_datetime(header.get("end"), "end", warnings, errors)
        if not start:
            start = received_at.astimezone(TZ_SHANGHAI).isoformat()
            inferred.append("start")

        participants = header.get("participants")
        if participants is None:
            participants = []
        elif not isinstance(participants, list):
            errors.append(_error(
                "participants", "participants 必须是列表", "按模板使用「- name: ...」逐人填写或写 []"
            ))
            participants = []
        normalized_participants = []
        for index, participant in enumerate(participants):
            if not isinstance(participant, dict):
                errors.append(_error(
                    f"participants[{index}]", "参与人必须是键值对象", "按模板填写 name、side、org、role、speaker"
                ))
                continue
            item = dict(participant)
            for field in ("name", "side", "org", "role", "speaker"):
                _normalize_text_field(item, field, f"participants[{index}].{field}", errors)
            _normalize_text_field(item, "mapping", f"participants[{index}].mapping", errors)
            item["side"] = _listed(item.get("side"), SIDES, f"participants[{index}].side", warnings)
            # An unrecognised mapping must not read as confirmed, so it falls back to inferred.
            item["mapping"] = _listed(item.get("mapping"), MAPPINGS, f"participants[{index}].mapping",
                                      warnings, unknown="inferred") or "source"
            normalized_participants.append(_json_value(item))

        token = source.get("minute_token")
        if _is_blank(token):
            extracted = _minute_token(source.get("minute_url"))
            if extracted:
                source["minute_token"] = extracted
                inferred.append("source.minute_token")

        missing.extend(f"source.{field}" for field in REQUIRED_SOURCE if _is_blank(source.get(field)))
        missing.extend(_missing_fields({**header, "participants": normalized_participants},
                                       normalized_participants, set(sections), [artifact]))

        header = {str(k): _json_value(v) for k, v in header.items()}
        header.update({
            "source": {str(k): _json_value(v) for k, v in source.items()},
            "artifact": "" if _is_blank(artifact) else str(artifact),
            "title": "" if _is_blank(header.get("title")) else str(header.get("title")),
            "start": start,
            "end": end,
            "project_hint": "" if _is_blank(header.get("project_hint")) else str(header.get("project_hint")),
            "category": "" if _is_blank(category) else str(category),
            "visibility": visibility,
            "participants": normalized_participants,
        })

    decisions = _parse_decisions(sections.get("决议"), warnings)
    actions = _parse_actions(sections.get("行动项"), warnings)
    transcript = _parse_transcript(sections.get("逐字稿"), warnings)
    summary = sections.get("摘要", {}).get("raw", "").strip()
    if not any((summary, decisions, actions, transcript)):
        errors.append(_error(
            "content", "摘要、决议、行动项、逐字稿四节全部为空", "至少填写其中一节的实际内容"
        ))

    return ParsedMeeting(
        document, header, sections, summary, decisions, actions, transcript,
        list(dict.fromkeys(missing)), list(dict.fromkeys(inferred)), list(dict.fromkeys(warnings)),
        errors, received_at, unsupported_type,
    )


def _source_rank(channel: str) -> int:
    return {
        "confirmed": 0,
        "manual": 10,
        "feishu_minutes": 20,
        "minute_export": 21,
        "wechat_asr": 30,
        "doubao": 40,
    }.get(channel, 50)


def _transcript_rank(channel: str) -> int:
    return {
        "feishu_minutes": 0,
        "minute_export": 10,
        "manual": 20,
        "wechat_asr": 30,
        "doubao": 40,
    }.get(channel, 50)


def _set_channel(parsed: ParsedMeeting, channel: str | None) -> str:
    """登记用的产出渠道：接入密钥定了渠道就用它（和文件头不一致时提示），否则用文件头的，都没有记 manual。"""
    source = parsed.header.setdefault("source", {})
    declared = source.get("channel")
    if not channel:
        channel = declared if isinstance(declared, str) and declared else "manual"
    elif declared and declared != channel:
        parsed.warnings.append(f"文件头 source.channel 为「{declared}」，已按接入密钥登记为「{channel}」")
    source["channel"] = channel
    return channel


def _source_report(parsed: ParsedMeeting, evidence: dict | None, routing_warnings: list[str]) -> dict:
    report = {
        "missing": parsed.missing, "inferred": parsed.inferred,
        "warnings": parsed.warnings, "errors": parsed.errors,
    }
    if evidence:
        report["routing"] = evidence
    if routing_warnings:
        report["routing_warnings"] = routing_warnings
    return report


def _read_source(source: dict) -> ParsedMeeting:
    path = intake.resolve_original(source["path"], location=source["location"])
    parsed = parse(path.read_text(encoding="utf-8-sig"), received_at=datetime.fromisoformat(source["received_at"]))
    _set_channel(parsed, source["channel"])
    return parsed


@dataclass
class MeetingSource:
    id: int
    channel: str
    parsed: ParsedMeeting


def _load_sources(conn, meeting_id: int, replaced_source_id: int | None) -> list[MeetingSource]:
    loaded = []
    errors = []
    for source in db.list_meeting_sources(meeting_id, conn=conn):
        try:
            parsed = _read_source(source)
            source_errors = parsed.errors
        except (OSError, ValueError) as exc:
            source_errors = [_error("source.path", f"无法读取原件：{exc}", "恢复原件后重新执行 reindex")]
        if source_errors:
            if source["superseded_by"] is None or source["id"] == replaced_source_id:
                errors.extend({"source_id": source["id"], **error} for error in source_errors)
            continue
        loaded.append((source, parsed))
    if errors:
        raise MeetingSourceUnavailable(meeting_id, errors)

    active = []
    for source, parsed in loaded:
        old_report = source["report"]
        routing_warnings = old_report.get("routing_warnings", [])
        parsed.warnings = list(dict.fromkeys([*parsed.warnings, *routing_warnings]))
        header = parsed.header["source"]
        db.update_meeting_source(
            conn, source["id"], producer=str(header.get("producer") or ""), artifact=parsed.header["artifact"],
            minute_url=str(header.get("minute_url") or ""), minute_token=str(header.get("minute_token") or ""),
            audio_sha256=str(header.get("audio_sha256") or ""),
            report=_source_report(parsed, old_report.get("routing"), routing_warnings),
        )
        if source["superseded_by"] is None:
            active.append(MeetingSource(source["id"], source["channel"], parsed))
    return active


def _first(records: list[MeetingSource], getter: Callable[[ParsedMeeting], Any], *,
           actual_first: bool = False) -> tuple[Any, MeetingSource | None]:
    candidates = []
    for record in records:
        value = getter(record.parsed)
        if value not in (None, "", [], {}):
            inferred = actual_first and "start" in record.parsed.inferred
            candidates.append((inferred, _source_rank(record.channel), record.id, value, record))
    if not candidates:
        return "", None
    _, _, _, value, record = min(candidates, key=lambda item: item[:3])
    return value, record


def _missing_fields(values: dict, participants: list[dict], sections: set[str], artifacts: list) -> list[str]:
    """必填但没给的字段。要哪些章节看资料类型：纪要要摘要、决议、行动项，逐字稿要逐字稿；类型不明按全部。"""
    missing = [field for field in REQUIRED_HEADER if _is_blank(values.get(field)) or values.get(field) == []]
    for index, participant in enumerate(participants):
        missing.extend(f"participants[{index}].{field}" for field in REQUIRED_PARTICIPANT
                       if _is_blank(participant.get(field)))
    wanted = [name for artifact in artifacts or [""] for name in SECTIONS_BY_ARTIFACT.get(artifact or "", SECTIONS)]
    missing.extend(name for name in dict.fromkeys(wanted) if name not in sections)
    return missing


def _index_fields(records: list[MeetingSource]) -> dict:
    fields = {}
    for field in ("title", "start", "end", "category", "participants"):
        value, record = _first(records, lambda parsed: parsed.header.get(field), actual_first=field == "start")
        fields[field] = value
        if field == "start" and record and "start" in record.parsed.inferred:
            fields["inferred_start"] = True
    inferred = []
    present = {name for record in records for name in record.parsed.sections}
    artifacts = [record.parsed.header.get("artifact") for record in records]
    values = {**fields, "artifact": next((a for a in artifacts if a), "")}
    if fields.pop("inferred_start", False):
        values["start"] = ""
        inferred.append("start")
    missing = _missing_fields(values, fields["participants"] or [], present, artifacts)
    fields.update(
        day=fields["start"][:10], participants=fields["participants"] or [],
        missing=list(dict.fromkeys(missing)),
        inferred=list(dict.fromkeys(inferred + [value for record in records for value in record.parsed.inferred])),
        warnings=list(dict.fromkeys(value for record in records for value in record.parsed.warnings)),
    )
    return fields


def _indexed_items(conn, meeting_id: int, groups: list[tuple]) -> list[tuple]:
    todo_ids = defaultdict(deque)
    for row in db.list_meeting_items(meeting_id, conn=conn):
        todo_ids[(row["kind"], row["owner"], row["due"], row["text"])].append(row["todo_id"])
    rows = []
    for item_kind, items, record in groups:
        for item in items:
            key = (item_kind, item.get("owner", ""), item.get("due", ""), item["text"])
            matching = todo_ids[key]
            rows.append((meeting_id, record.id, *key, int(item.get("done", False)), matching.popleft() if matching else None))
    return rows


def _rebuild_meeting(conn, meeting_id: int, *, replaced_source_id: int | None = None) -> dict:
    records = _load_sources(conn, meeting_id, replaced_source_id)
    fields = _index_fields(records)
    summaries = [record for record in records if record.parsed.header["artifact"] in ("summary", "full", "")]
    fields["summary"], _ = _first(summaries, lambda parsed: parsed.summary)
    decisions, decision_source = _first(summaries, lambda parsed: parsed.decisions)
    actions, action_source = _first(summaries, lambda parsed: parsed.actions)
    decisions, actions = decisions or [], actions or []
    transcript_source = min(
        (record for record in records if record.parsed.transcript),
        key=lambda record: (_transcript_rank(record.channel), record.id), default=None,
    )
    fields["transcript_source_id"] = transcript_source.id if transcript_source else None
    items = _indexed_items(conn, meeting_id, [
        ("decision", decisions, decision_source), ("action", actions, action_source),
    ])
    lines = [
        (record.id, line["seq"], line["ts"], line["speaker"], line["name"], line["text"])
        for record in records for line in record.parsed.transcript
    ]
    db.replace_meeting_index(conn, meeting_id, fields=fields, items=items, lines=lines)
    return _counts(decisions, actions, transcript_source.parsed.transcript if transcript_source else [])


def _participant_orgs(participants: list[dict]) -> list[str]:
    return list(dict.fromkeys(str(item["org"]) for item in participants if isinstance(item, dict) and item.get("org")))


def person_mentions(item: ParsedMeeting | dict) -> list[people.PersonMention]:
    """People named in a meeting: participants, named transcript speakers, action owners.

    The same for a parsed original and for a stored card (whose `speakers` come from the transcript index).
    """
    if isinstance(item, ParsedMeeting):
        return _mentions(item.header["participants"], [line["name"] for line in item.transcript if line["valid"]],
                         [action["owner"] for action in item.actions if action["valid"]])
    return _mentions(item["participants"], item["speakers"],
                     [row["owner"] for row in item["items"] if row["kind"] == "action"])


def _mentions(participants: list, speakers: list[str], owners: list[str]) -> list[people.PersonMention]:
    mentions = [people.PersonMention(str(person.get("name") or ""), "attendee", str(person.get("side") or ""),
                                     str(person.get("org") or ""))
                for person in participants if isinstance(person, dict)]
    mentions += [people.PersonMention(name, "speaker") for name in speakers]
    mentions += [people.PersonMention(name, "owner") for name in owners]
    return people.merge_mentions(mentions)


def _history(conn, projects: list[str], since: str, until: str, limit: int) -> list[roster.Appearance]:
    """Meetings filed under these projects, as history for the project people profiles (roster)."""
    return [roster.Appearance(row["project"], row["routed_by"],
                              tuple(_mentions(row["participants"], row["speakers"], row["owners"])))
            for row in db.project_meeting_people(conn, projects, since, until, limit)]


roster.register_source(kind, label=label, unit="场", fetch=_history)


def recent_people(project: str, since: str, until: str, limit: int = 200) -> list[dict]:
    """The project's meetings held on days since..until, newest first: title, day and the people in each."""
    return [{"id": row["id"], "title": row["title"], "day": row["day"],
             "people": _mentions(row["participants"], row["speakers"], row["owners"])}
            for row in db.project_meeting_people(None, [project], since, until, limit)]


def routing_input(item: ParsedMeeting | dict, *, project: str | None = None,
                  linked: routing.LinkedItem | None = None, link_warning: str = "") -> routing.RoutingInput:
    if isinstance(item, ParsedMeeting):
        return routing.RoutingInput(
            title=item.header["title"], project_hint=item.header["project_hint"], summary=item.summary,
            participant_orgs=_participant_orgs(item.header["participants"]), people=person_mentions(item),
            visibility=item.header["visibility"], explicit_project=project, linked=linked, link_warning=link_warning,
            move_command=MOVE_COMMAND,
        )
    return routing.RoutingInput(title=item["title"], summary=item["summary"],
                                participant_orgs=item["participant_orgs"],
                                people=[people.PersonMention(**person) for person in item["people"]],
                                visibility=item["visibility"], move_command=MOVE_COMMAND)


def _linked_source(conn, parsed: ParsedMeeting, uploader: str) -> dict | None:
    source = parsed.header["source"]
    return db.find_linked_meeting_source(
        conn, token=source.get("minute_token") or "", audio=source.get("audio_sha256") or "",
        uploader=uploader, visibility=parsed.header["visibility"],
    )


def _route_input(parsed: ParsedMeeting, project: str | None, source: dict | None) -> routing.RoutingInput:
    linked = None
    warning = ""
    if source:
        if source["blocked"]:
            warning = (
                "同标识的会议为他人私人会议，未合并，已按新会议分拣" if source["visibility"] == "personal"
                else "私人来源无法并入该会议，已单独登记为私人会议"
            )
        else:
            linked = routing.LinkedItem(
                f"M{source['meeting_id']}", label, source["project"], source["visibility"],
                source["meeting_status"], MOVE_COMMAND,
            )
    return routing_input(parsed, project=project, linked=linked, link_warning=warning)


def parse_card_id(value) -> int:
    return int(str(value).removeprefix("M"))


FIND_CHARS = 12_000
READ_CHARS = 20_000
ARTIFACT_LABELS = {"summary": "纪要", "transcript": "逐字稿", "full": "纪要和逐字稿"}


def _action(item: dict) -> dict:
    return {"meeting_item_id": item["id"], "owner": item["owner"], "due": item["due"],
            "done": bool(item["done"]), "text": item["text"],
            "todo": f"#T{item['todo_id']}" if item["todo_id"] else None}


def _active_sources(meeting: dict) -> list[dict]:
    return [source for source in meeting["sources"] if not source["superseded_by"]]


def card(meeting_id: int, *, visible_to: dict | None = None, conn=None, indexed: bool = False,
         compact: bool = False, owners: set[str] | None = None, roles: people.RoleBook | None = None) -> dict | None:
    detail = db.get_meeting_details(meeting_id, visible_to=visible_to, indexed=indexed, conn=conn)
    if not detail:
        return None
    counts = detail["counts"]
    detail.update(
        item_id=f"M{meeting_id}", label=label, project_label=routing.project_label(detail),
        participant_orgs=_participant_orgs(detail["participants"]),
        routing={"routed_by": detail["routed_by"], "reason": detail["routing_reason"]},
        count_text=f"决议 {counts['decisions']} / 行动项 {counts['actions']} / 逐字稿 {counts['transcript_lines']} 行",
        warning_hint="，请用 /meeting show 查看",
        move_hint=f"{MOVE_COMMAND} M{meeting_id} 项目名",
    )
    if not compact:
        with nullcontext(conn) if conn is not None else db.meeting_transaction() as current:
            detail["speakers"] = db.meeting_speakers(current, meeting_id)
        detail["people"] = [asdict(mention) for mention in person_mentions(detail)]
        return detail
    decisions = [item["text"] for item in detail["items"] if item["kind"] == "decision"]
    owner_keys = {name.casefold() for name in owners or ()}
    actions = [_action(item) for item in detail["items"] if item["kind"] == "action"
               and (not owner_keys or item["owner"].casefold() in owner_keys)]
    participants = []
    for person in detail["participants"]:
        name = person.get("name") or person.get("speaker") or "未明"
        role = person.get("role") or ""
        if not role and person.get("name") and roles is not None:     # 文件里没写角色：按人员库、干系人表补
            role = roles.role(person["name"], detail["project"] if detail["visibility"] == "project" else "")
        tag = "·".join(filter(None, [person.get("side"), role]))
        qualifiers = "，".join(filter(None, [tag, "对应关系为推断" if person.get("mapping") == "inferred" else ""]))
        participants.append(f"{name}（{qualifiers}）" if qualifiers else name)
    result = {key: detail[key] for key in ("title", "start", "day", "project", "category", "missing", "inferred")}
    summary = detail["summary"]
    result.update(id=detail["item_id"], participants=participants, summary=summary[:300],
                  sources=[f"{source['channel']} {ARTIFACT_LABELS.get(source['artifact'], '记录')}"
                           for source in _active_sources(detail)],
                  decisions=decisions[:5], actions=actions[:10], generated=[],
                  transcript={"lines": counts["transcript_lines"], "chars": detail["transcript_chars"]})
    if len(summary) > 300:
        result["summary_truncated"] = True
    if len(decisions) > 5:
        result["decisions_total"] = len(decisions)
    if len(actions) > 10:
        result["actions_total"] = len(actions)
    return result


def _result_size(result: dict) -> int:
    return len(json.dumps({"ok": True, **result}, ensure_ascii=False))


def _date_filter(value: str, field: str) -> str:
    if not value:
        return ""
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise ValueError(f"{field} 请使用 YYYY-MM-DD 日期。") from None


def _timestamp(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def _seconds(value: str, field: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"\d{2}:[0-5]\d:[0-5]\d", value):
        raise ValueError(f"{field} 请使用 HH:MM:SS 格式，表示逐字稿内的时间。")
    hours, minutes, seconds = map(int, value.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def find(user: dict, *, date_from: str = "", date_to: str = "", keyword: str = "",
         in_transcript: bool = False, participant: str = "", owner: str = "", category: str = "",
         project: str = "", limit: int = 10) -> dict:
    date_from = _date_filter(date_from, "date_from")
    date_to = _date_filter(date_to, "date_to")
    if date_from and date_to and date_from > date_to:
        raise ValueError("date_from 应早于或等于 date_to。")
    terms = keyword.split()
    known = people.NameIndex.build(titles=())
    owners, participants = known.names_for(owner), known.names_for(participant)
    limit = max(1, min(30, limit))
    with db.meeting_transaction() as conn:
        rows = db.search_meetings(conn, user, date_from=date_from, date_to=date_to, project=project.strip(),
                                 category=category.strip(), terms=terms, in_transcript=in_transcript,
                                 owners=owners, participants=participants)
        result = {"items": [], "total": len(rows), "hint": ""}
        roles = people.RoleBook(conn=conn) if rows else None
        for row in rows[:limit]:
            current = card(row["id"], conn=conn, compact=True, owners=owners, roles=roles)
            for action in current["actions"]:
                # Name the person behind an alias so the model need not look it up.
                who = known.canonical(action["owner"])
                if who and who != action["owner"]:
                    action["owner_is"] = who
            if in_transcript and terms:
                hits = db.meeting_transcript_hits(conn, row["id"], row["transcript_source_id"], terms)
                current["hits"] = [_hit(line, terms[0]) for line in hits]
            result["items"].append(current)
            if _result_size(result) > FIND_CHARS - 300:
                result["items"].pop()
                if not result["items"]:
                    locator = {key: current[key] for key in ("id", "day", "start", "summary", "transcript")}
                    locator.update(title=current["title"][:300], project=current["project"][:300],
                                   decisions=[], actions=[], content_truncated=True)
                    if current.get("summary_truncated"):
                        locator["summary_truncated"] = True
                    for kind in ("decisions", "actions"):
                        locator[f"{kind}_total"] = current.get(f"{kind}_total", len(current[kind]))
                    result["items"].append(locator)
                    result["hint"] = "首场卡片超过 12,000 字，已返回会议编号，可用 read_meeting 读取所需章节。"
                else:
                    result["hint"] = (f"受单次 12,000 字上限限制，返回 {len(result['items'])}/{len(rows)} 场。"
                                      "可按日期、关键词或负责人缩小范围；已定位的编号可用 read_meeting 读全文。")
                break
        if owners:
            result["transcript_only"] = _unextracted(conn, user, rows, date_from=date_from, date_to=date_to,
                                                     project=project.strip(), category=category.strip())
    if not rows:
        result["hint"] = "会议索引没有匹配项。可放宽筛选；没有文件头的旧记录可用 find_files、search_text 查找。"
    elif not result["hint"] and len(rows) > limit:
        result["hint"] = f"仅显示最近 {limit}/{len(rows)} 场，可缩小日期范围或增大 limit（最多 30）。"
    elif not result["hint"] and any(item["transcript"]["lines"] and not any(
            item[section] for section in ("summary", "decisions", "actions")) for item in result["items"]):
        result["hint"] = "部分会议只有逐字稿，可用 read_meeting(id, query=...) 定位。"
    if result.get("transcript_only"):
        note = ("transcript_only 列出同期只有逐字稿、尚未提取行动项的会议。查此人在会上的承诺时，"
                "用 read_meeting(id, speaker=姓名) 只读此人的发言，不要读整份逐字稿。")
        result["hint"] = f"{result['hint']} {note}".strip()
    return result


def _unextracted(conn, user: dict, listed: list[dict], **scope) -> list[dict]:
    """Meetings in the same date range that have a transcript but no summary, decisions or action items.

    An owner search only returns meetings with that person's action items, so without this list the
    model would search again to discover meetings whose action items were never extracted.
    """
    seen = {row["id"] for row in listed}
    found = []
    for row in db.search_meetings(conn, user, terms=[], in_transcript=False, owners=set(), participants=set(),
                                  **scope):
        if row["id"] in seen or not row["transcript_source_id"]:
            continue
        current = card(row["id"], conn=conn, compact=True)
        if not (current["summary"] or current["decisions"] or current["actions"]):
            found.append({"id": current["id"], "day": current["day"], "title": current["title"][:120],
                          "transcript_lines": current["transcript"]["lines"]})
        if len(found) == 10:
            break
    return found


def _hit(line: dict, term: str) -> dict:
    text = line["text"]
    start = max(0, text.lower().find(term.lower()) - 100)
    end = start + 500
    return {**line, "ts": _timestamp(line["ts"]),
            "text": ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")}


def _line_text(line: dict) -> str:
    if line["ts"] is None:
        return line["text"]
    name = line["name"] or line["speaker"]
    if line["name"] and line["speaker"]:
        name = f"{name}({line['speaker']})"
    return f"[{_timestamp(line['ts'])}] {name}：{line['text']}"


def _action_text(item: dict) -> str:
    action = _action(item)
    done = "x" if action["done"] else " "
    todo = action["todo"] or "未记成待办"
    return f"- [{done}] {action['owner'] or '负责人未明'} | {action['due'] or '期限未明'} | {action['text']}（行动项 {action['meeting_item_id']}，{todo}）"


def _indexed_sections(meeting: dict) -> dict[str, str]:
    return {
        "摘要": meeting["summary"],
        "决议": "\n".join(f"- {item['text']}" for item in meeting["items"] if item["kind"] == "decision"),
        "行动项": "\n".join(_action_text(item) for item in meeting["items"] if item["kind"] == "action"),
    }


def _read_page(result: dict, text: str, offset: int) -> dict:
    if offset > len(text):
        raise ValueError("offset 超出正文范围，请使用同一组筛选条件上次返回的 next_offset。")
    result.update(text=text[offset:offset + READ_CHARS], next_offset=None)
    if offset + len(result["text"]) == len(text) and _result_size(result) <= READ_CHARS - 200:
        return result
    result["hint"] = "还有正文，保持其他参数不变，用 next_offset 作为 offset 继续读取。"
    low, high = 0, len(result["text"])
    while low < high:
        length = (low + high + 1) // 2
        result.update(text=text[offset:offset + length], next_offset=offset + length)
        if _result_size(result) <= READ_CHARS - 200:
            low = length
        else:
            high = length - 1
    if not low:
        raise ValueError("来源信息超出单次返回上限，请指定单个 source_id 或缩小读取范围。")
    result.update(text=text[offset:offset + low], next_offset=offset + low)
    return result


def read(user: dict, meeting_id, *, section: str = "", query: str = "", speaker: str = "",
         from_time: str = "", to_time: str = "", source_id: int | None = None, offset: int = 0) -> dict:
    value = str(meeting_id).strip()
    if not re.fullmatch(r"[Mm]?\d{1,18}", value):
        raise ValueError("id 请使用 find_meetings 返回的会议编号，例如 M12。")
    number = int(value.lstrip("Mm"))
    section = section.strip()
    if offset < 0:
        raise ValueError("offset 不能为负数，请使用上次返回的 next_offset。")
    begin, end = _seconds(from_time, "from_time"), _seconds(to_time, "to_time")
    if begin is not None and end is not None and begin > end:
        raise ValueError("from_time 应早于或等于 to_time。")
    transcript = section == "逐字稿" or bool(query.strip() or speaker.strip() or from_time or to_time)
    with db.meeting_transaction() as conn:
        meeting = card(number, visible_to=user, indexed=True, conn=conn)
        if not meeting:
            raise LookupError(f"找不到可访问的会议 M{number}，请先用 find_meetings 查看可见会议。")
        sources = _active_sources(meeting)
        if source_id is not None:
            sources = [source for source in sources if source["id"] == source_id]
            if not sources:
                raise LookupError(f"M{number} 没有此有效来源，请换 source_id 或省略它。")
        result = {key: meeting[key] for key in ("title", "day", "project", "missing")}
        result.update(id=meeting["item_id"], hint="")
        if transcript:
            selected = source_id if source_id is not None else meeting["transcript_source_id"]
            sources = [source for source in sources if source["id"] == selected]
            rows = db.read_meeting_lines(conn, selected, terms=query.split(), speakers=people.names_for(speaker),
                                         from_time=begin, to_time=end) if sources else []
            text = "\n".join(_line_text(line) for line in rows)
            result["section"] = "逐字稿"
            if not text:
                result["hint"] = ("逐字稿没有符合条件的行，可放宽关键词、说话人或时间范围。" if sources
                                  else "没有选中的逐字稿来源，可省略 source_id 使用会议的优先逐字稿。")
        else:
            if source_id is not None or (section and section not in SECTIONS):
                originals = {}
                for source in sorted(sources, key=lambda row: (_source_rank(row["channel"]), row["id"])):
                    try:
                        parsed = _read_source(source)
                    except (OSError, UnicodeError):
                        raise LookupError(f"M{number} 的原件不可读取，请管理员检查来源 #{source['id']}。") from None
                    originals = {name: data["raw"] for name, data in parsed.sections.items()}
                    if source_id is not None or originals.get(section):
                        sources = [source]
                        break
                sections = originals
            else:
                sections = _indexed_sections(meeting)
                sources = [source for source in sources if source["artifact"] != "transcript"]
            result["section"] = section or "摘要、决议、行动项"
            text = sections.get(section, "") if section else "\n\n".join(
                f"## {name}\n{sections[name]}" for name in SECTIONS[:3] if sections.get(name))
            if not text:
                result["hint"] = ("所选章节无内容，可用 read_meeting(id, query=...) 定位逐字稿。"
                                  if meeting["transcript_source_id"] else "所选章节无内容，可换章节或来源。")
        result["sources"] = [{key: source[key] for key in ("id", "channel", "path", "location")} for source in sources]
        result["path"] = sources[0]["path"] if len(sources) == 1 else None
        return _read_page(result, text, offset)


def overview(user: dict, *, today: date | None = None) -> str:
    today = today or datetime.now(TZ_SHANGHAI).date()
    with db.meeting_transaction() as conn:
        rows = db.search_meetings(conn, user, date_from=(today - timedelta(days=13)).isoformat(),
                                 date_to=today.isoformat(), terms=[], in_transcript=False,
                                 owners=set(), participants=set())
        pending = db.count_my_pending_meetings(conn, user)
    text = f"会议：近 14 天 {len(rows)} 场"
    if rows:
        row = rows[0]
        title = " ".join(row["title"].split())[:120] or "未命名会议"
        text += f"，最近一场为 {row['day'][5:]} {title}（M{row['id']}）"
    if pending:
        text += f"；本人待分拣 {pending} 场"
    return text


def action_for_todo(user: dict, item_id: int, project: str, *, conn=None) -> dict:
    with db.meeting_transaction() if conn is None else nullcontext(conn) as conn:
        item = db.get_visible_meeting_action(conn, user, item_id)
        if not item or (item["project"] and item["project"] != project):
            raise ValueError("找不到本项目可引用的会议行动项，请用 find_meetings 查找当前的 meeting_item_id。")
        return item


def _current_action(conn, user: dict, action: dict, project: str) -> dict:
    """The action item a queued todo refers to. Re-indexing a meeting renumbers its items, so it is found again
    by meeting, owner, due date and text; the item id recorded at proposal time is preferred when it still fits."""
    rows = db.find_meeting_actions(conn, action["meeting_id"], owner=action["owner"], due=action["due"],
                                   text=action["text"])
    rows.sort(key=lambda row: row["id"] != action.get("item_id"))
    if not rows:
        raise ValueError(f"会议 M{action['meeting_id']} 中已找不到这条行动项（会议可能已更新），请重新查询会议。")
    return action_for_todo(user, rows[0]["id"], project, conn=conn)


def _actor_action(conn, open_id: str, action: dict, project: str) -> dict:
    """The action item a reviewer acts on, checked against what that reviewer may see in the project."""
    user = db.get_user(open_id, conn=conn) or {}
    if not access.can_use_project(user, project, conn=conn):
        raise ValueError("当前用户无权保存到该项目，请重新查询会议并生成建议。")
    return _current_action(conn, user, action, project)


def save_action_todo(open_id: str, action: dict, *, project: str, conn=None, **fields) -> int:
    """Create the todo for a meeting action item and link them, unless it is linked already."""
    with nullcontext(conn) if conn is not None else db.meeting_transaction(write=True) as conn:
        item = _actor_action(conn, open_id, action, project)
        if item["todo_id"]:
            return item["todo_id"]
        todo_id = db.add_todo(project=project, conn=conn, **fields)
        db.set_meeting_action_todo(conn, item["id"], todo_id)
        return todo_id


# 行动项是会议原话（输入和出处），待办是台账里那条。同一件事已经有待办时不新建，只把行动项关联过去，
# 会议就成了那条待办的又一个出处；待办本身不改。基本一样的由对账自动关联（auto_link_action），
# 只是相近的提成「关联到 #T…」的待审建议（link_action_todo，确认后执行，能撤回）。

def _link(conn, item: dict, todo_id: int, project: str) -> int:
    todo = db.get_todo(todo_id, conn=conn)
    if not todo or todo["project"] != project:
        raise ValueError(f"#T{todo_id} 不是本项目的待办")
    if item["todo_id"] and item["todo_id"] != todo_id:
        raise ValueError(f"这条行动项已经关联了 #T{item['todo_id']}")
    db.set_meeting_action_todo(conn, item["id"], todo_id)
    return todo_id


def link_action_todo(open_id: str, action: dict, todo_id: int, *, project: str, conn) -> int:
    """确认「关联到 #T…」：把行动项记为这条已有待办的出处。"""
    return _link(conn, _actor_action(conn, open_id, action, project), todo_id, project)


def auto_link_action(action: dict, todo_id: int, *, project: str, conn=None) -> bool:
    """对账认定行动项和已有待办基本一样时自动关联。只认本项目共享会议里还没关联的行动项（和 action_candidates
    的范围一样）；找不到或已关联了别的就不动，返回 False。"""
    with nullcontext(conn) if conn is not None else db.meeting_transaction(write=True) as conn:
        rows = [row for row in db.find_meeting_actions(conn, action["meeting_id"], owner=action["owner"],
                                                        due=action["due"], text=action["text"])
                if not row["todo_id"]]
        rows.sort(key=lambda row: row["id"] != action.get("item_id"))
        meeting = db.get_meeting(action["meeting_id"], conn=conn) if rows else None
        if not meeting or meeting["project"] != project or meeting["visibility"] != "project":
            return False
        try:
            _link(conn, rows[0], todo_id, project)
        except ValueError:
            return False
        log.info("meeting action M%s/%s linked to T%s", action["meeting_id"], rows[0]["id"], todo_id)
        return True


def unlink_action_todo(action: dict, todo_id: int, *, conn) -> None:
    """撤回一次关联：行动项改回未关联。之后又关联了别的待办的，不动。"""
    rows = [row for row in db.find_meeting_actions(conn, action["meeting_id"], owner=action["owner"],
                                                    due=action["due"], text=action["text"])
            if row["todo_id"] == todo_id]
    if not rows:
        raise ValueError("这条行动项之后又改过关联，不能自动撤回，请在后台改。")
    for row in rows:
        db.set_meeting_action_todo(conn, row["id"], None)


def action_candidates(project: str) -> list[dict]:
    """温故知新 collector: open action items of the project's shared meetings that are not in the ledger yet.

    Returns proposals for the review queue; private and unsorted meetings are left out
    (docs/项目自动化/温故知新.md section 4.4). No model call.
    """
    proposals = []
    for row in db.list_unlinked_meeting_actions(project):
        label = f"M{row['meeting_id']}《{row['title'] or '未命名会议'}》（{row['day'] or '日期未明'}）"
        proposals.append({
            "kind": "new_todo", "title": row["text"], "owner": row["owner"], "due_date": row["due"],
            "body": f"来自会议 {label} 的行动项：{row['text']}",
            "meeting_action": {"meeting_id": row["meeting_id"], "owner": row["owner"], "due": row["due"],
                               "text": row["text"], "item_id": row["id"]},
            "origin_ref": f"M{row['meeting_id']}", "reason": f"会议行动项，来自 {label}",
        })
    return proposals


def _save_route(meeting_id: int, decision: routing.Route, actor: str, *, conn,
                only_unassigned: bool = False, visible_to: dict | None = None, at: str | None = None) -> dict | None:
    return db.set_meeting_route(
        meeting_id, project=decision.project, visibility=decision.visibility, status=decision.status,
        routed_by=decision.routed_by, reason=decision.reason, actor=actor, only_unassigned=only_unassigned,
        visible_to=visible_to, conn=conn, at=at, detail=decision.detail,
    )


def _settle_route(conn, updated: dict) -> None:
    """归属变了以后：别处还没人审的会议建议收回；落到项目里的会议（重新）跑 AI 建议。"""
    keep = updated["project"] if updated["status"] == "active" and updated["visibility"] == "project" else ""
    candidates.withdraw_from(ORIGIN, f"M{updated['id']}", keep_project=keep, conn=conn)
    if keep:
        db.mark_meeting(updated["id"], conn=conn, suggested_at="")


def apply_route(meeting_id: int, *, decision: routing.Route, actor: str,
                only_unassigned: bool) -> dict | None:
    with db.meeting_transaction(write=True) as conn:
        updated = _save_route(meeting_id, decision, actor, conn=conn, only_unassigned=only_unassigned)
        if updated:
            _settle_route(conn, updated)
            return card(meeting_id, conn=conn)
    return None


# ── 会议 AI 建议：登记进项目的会议，对照台账提出变更 ─────────────────

def _suggest_text(detail: dict, limit: int) -> str:
    """送给模型的会议内容：摘要、决议、行动项（逐字稿太长不送；只有逐字稿的会议不跑建议）。"""
    names = "、".join(p.get("name") or p.get("speaker") or "" for p in detail["participants"] if isinstance(p, dict))
    lines = [f"会议 M{detail['id']}《{detail['title'] or '未命名会议'}》 {detail['day'] or ''}"
             + (f"\n参会：{names}" if names.strip("、") else "")]
    if detail["summary"]:
        lines.append(f"## 摘要\n{detail['summary']}")
    decisions = [i["text"] for i in detail["items"] if i["kind"] == "decision"]
    if decisions:
        lines.append("## 决议\n" + "\n".join(f"- {text}" for text in decisions))
    actions = [i for i in detail["items"] if i["kind"] == "action"]
    if actions:
        lines.append("## 行动项（已另行提为待办，这里只作背景）\n" + "\n".join(
            f"- {a['text']} | {a.get('owner') or '未定'} | {a.get('due') or '未定'}" for a in actions))
    text = "\n\n".join(lines)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _not_new_todo(proposal: dict) -> bool:
    return proposal.get("kind") != "new_todo"


async def suggest(meeting_id: int, *, model_call=None, now: datetime | None = None) -> dict:
    """对一场项目会议跑一次 AI 建议，建议进待审队列（来源 meeting，编号 M12）。

    用资料吸收的提取、判断和每日额度（记一条资料吸收记录），返回 {"status", "ids", ...}。"""
    import absorb
    import sources

    now = now or datetime.now(timezone.utc)
    detail = await asyncio.to_thread(db.get_meeting_details, meeting_id)
    if not detail or detail["status"] != "active" or detail["visibility"] != "project" or not detail["project"]:
        return {"status": "skipped", "reason": "不是项目会议", "ids": []}
    project = detail["project"]
    has_content = detail["summary"] or any(i["kind"] == "decision" for i in detail["items"])
    if not has_content:
        return {"status": "skipped", "reason": "没有摘要和决议", "ids": []}
    left = await asyncio.to_thread(absorb.usage_left, project, now)
    if left["calls"] <= 0:
        return {"status": "no_quota", "reason": "今日资料吸收额度已用完", "ids": []}
    text = _suggest_text(detail, min(absorb.BATCH_CHARS.get(), max(left["chars"], 0)))
    if not text:
        return {"status": "no_quota", "reason": "今日资料吸收字数已用完", "ids": []}
    ref = f"M{meeting_id}"
    piece = absorb.Piece(ref=ref, date=detail["day"] or "", locator="会议摘要、决议、行动项", text=text,
                         sha=hashlib.sha256(text.encode("utf-8")).hexdigest(), chars=len(text),
                         author=detail["uploader"])
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    run_id = await asyncio.to_thread(
        db.add_absorb_run, project, refs=[ref], planned_files=1, planned_chars=len(text),
        requested_by=f"{ORIGIN}:{ref}", status="running", started_at=stamp,
        day=now.astimezone(TZ_SHANGHAI).date().isoformat())
    used = {"calls": 0, "chars": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def record_call(usage: dict, chars: int) -> None:
        used["calls"] += 1
        used["chars"] += chars
        used["prompt_tokens"] += int(usage.get("prompt") or 0)
        used["completion_tokens"] += int(usage.get("completion") or 0)
        db.update_absorb_run(run_id, **used)

    owner = await asyncio.to_thread(sources.project_owner, project)
    author = ((await asyncio.to_thread(db.get_user, owner)) or {}).get("name", "") if owner else ""
    result = await absorb.read_batch(
        project, [piece], origin=ORIGIN, origin_ref=ref, author=author,
        today=now.astimezone(TZ_SHANGHAI).date(), now=now, model_call=model_call or absorb.call_model,
        record_call=record_call, keep=_not_new_todo, run_label=ref)
    await asyncio.to_thread(
        db.update_absorb_run, run_id, status="done" if not result.error else "failed",
        finished_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), error=result.error[:300],
        files_done=0 if result.error else 1, proposed=len(result.ids), confirmed=result.confirmed,
        dropped=result.dropped)
    log.info("meeting suggestions %s project=%s new=%d dropped=%d conflicts=%d error=%s", ref, project,
             len(result.ids), result.dropped, len(result.conflicts), result.error or "-")
    return {"status": "failed" if result.error else "done", "ids": result.ids, "error": result.error,
            "dropped": result.dropped, "conflicts": len(result.conflicts)}


SUGGEST_SCAN = 50


async def suggest_pending(*, limit: int = 3, model_call=None) -> int:
    """定时任务：登记进项目、还没跑过建议的会议，每次最多跑 limit 场。额度用完的项目留到第二天。"""
    if not SUGGEST.get():
        return 0
    done, waiting = 0, []
    for _ in range(limit + SUGGEST_SCAN):     # 额度用完的项目不占名额，免得排在前面的项目挡住别的项目
        if done >= limit:
            break
        claimed = await asyncio.to_thread(db.claim_meeting_for_suggestions)
        if not claimed:
            break
        try:
            result = await suggest(claimed["id"], model_call=model_call)
        except Exception:
            log.exception("meeting suggestions failed M%s", claimed["id"])
            continue
        if result["status"] == "no_quota":
            waiting.append(claimed["id"])
            continue
        done += 1
    for meeting_id in waiting:           # 额度用完：放回去，明天再跑
        await asyncio.to_thread(db.mark_meeting, meeting_id, suggested_at="")
    return done


def sorting_notified(meeting_id: int) -> None:
    """分拣这一步做完了（模型定了，或者待分拣卡已发）：重启后不再补跑。"""
    db.mark_meeting(meeting_id, sorting_notified_at=None)


def awaiting_sorting_notice(since: str) -> list[int]:
    return db.meetings_awaiting_sorting_notice(since)


def _dry_run(parsed: ParsedMeeting, uploader: dict, project: str | None) -> intake.IntakeReport:
    try:
        with db.meeting_transaction() as conn:
            source = _linked_source(conn, parsed, uploader["open_id"])
            decision = routing.route(_route_input(parsed, project, source), uploader, conn=conn)
    except Exception:
        decision = routing.Route(visibility=parsed.header["visibility"], reason=intake.OFFLINE_REASON)
    if not decision.project and decision.visibility != "personal" and decision.reason != intake.OFFLINE_REASON:
        decision.reason += "（试运行不调用模型；正式登记后需要模型分拣）"
    report = parsed.to_report()
    report.warnings.extend(decision.warnings)
    report.project = "私人" if decision.visibility == "personal" else (decision.project or None)
    report.routing = decision.evidence()
    return report


def _duplicate_report(conn, duplicate: dict, parsed: ParsedMeeting, uploader: dict,
                      project: str | None) -> intake.IntakeReport:
    item = card(duplicate["meeting_id"], conn=conn)
    report = intake.IntakeReport.from_card(item, source_id=duplicate["source_id"], status="duplicate", evidence={
        "routed_by": item["routed_by"], "reason": "相同内容已登记，未重复写入",
    })
    if project:
        decision = routing.route(_route_input(parsed, project, duplicate), uploader, conn=conn)
        report.warnings = list(dict.fromkeys([*report.warnings, *decision.warnings]))
    return report


def _original_referenced(conn, target: Path) -> bool:
    return any(
        intake.resolve_original(source["path"], location=source["location"]).resolve() == target
        for source in db.list_meeting_source_paths(conn)
    )


def _register_source(conn, parsed: ParsedMeeting, channel: str, uploader: str,
                     decision: routing.Route, linked: dict | None, source_id: int, content_hash: str,
                     location: str, relative: Path, transport: str = "") -> intake.IntakeReport:
    meeting_id = linked["meeting_id"] if linked else db.create_meeting(conn, uploader)
    if not linked or (linked["meeting_status"] == "unassigned" and decision.status == "active"):
        _save_route(meeting_id, decision, uploader, conn=conn, only_unassigned=bool(linked),
                    at=datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"))
    stored_path = relative.as_posix() if location == "managed" else str(intake.resolve_original(relative).absolute())
    evidence = decision.evidence()
    previous = db.insert_meeting_source(
        conn, source_id=source_id, meeting_id=meeting_id, channel=channel,
        token=str(parsed.header["source"].get("minute_token") or ""), content_hash=content_hash,
        location=location, path=stored_path, uploader=uploader, received_at=parsed.received_at.isoformat(),
        report=_source_report(parsed, evidence, decision.warnings), transport=transport,
    )
    _rebuild_meeting(conn, meeting_id, replaced_source_id=previous)
    status = "merged" if linked else ("sorting" if decision.status == "unassigned" else "created")
    return intake.IntakeReport.from_card(
        card(meeting_id, conn=conn), source_id=source_id, status=status, evidence=evidence,
    )


def receive(parsed: ParsedMeeting, *, channel: str | None, uploader: dict, project: str | None = None,
            dry_run: bool = False, origin: str | dict = "managed", transport: str = "") -> intake.IntakeReport:
    channel = _set_channel(parsed, channel)
    if dry_run:
        return _dry_run(parsed, uploader, project)

    db.init_db()
    open_id = uploader["open_id"]
    text = parsed.document.text
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    location = origin.get("location", "managed") if isinstance(origin, dict) else str(origin or "managed")
    with db.meeting_transaction(write=True) as conn:
        duplicate = db.find_duplicate_meeting_source(
            conn, content_hash=content_hash, uploader=open_id, visibility=parsed.header["visibility"],
        )
        if duplicate:
            return _duplicate_report(conn, duplicate, parsed, uploader, project)
        source = _linked_source(conn, parsed, open_id)
        route_input = _route_input(parsed, project, source)
        decision = routing.route(route_input, uploader, conn=conn)
        parsed.warnings = list(dict.fromkeys([*parsed.warnings, *decision.warnings]))
        source_id = db.next_meeting_source_id(conn)
        relative = intake.store_original(
            text, kind=kind, month=parsed.header["start"][:7], source_id=source_id, sha256=content_hash,
            is_referenced=lambda path: _original_referenced(conn, path),
        )
        try:
            report = _register_source(
                conn, parsed, channel, open_id, decision, source if route_input.linked else None,
                source_id, content_hash, location, relative, transport,
            )
            conn.commit()
            return report
        except Exception as exc:
            if isinstance(exc, MeetingSourceUnavailable):
                log.error("meeting ingest aborted meeting=%s errors=%s", exc.meeting_id, exc.errors)
            # Keep the SQLite write lock until cleanup so a retry cannot adopt this original.
            try:
                intake.resolve_original(relative).unlink(missing_ok=True)
            except OSError:
                log.exception("meeting ingest could not remove original path=%s", relative)
            raise


def reindex() -> dict:
    """Reparse originals while retaining routing, source versions and matched todo links."""
    db.init_db()
    errors: list[dict] = []
    counts = {"meetings": 0, "skipped": 0, "sources": 0, **_counts([], [], [])}
    with db.meeting_transaction(write=True) as conn:
        meeting_ids, counts["sources"] = db.meeting_ids_and_source_count(conn)
        for meeting_id in meeting_ids:
            try:
                rebuilt = _rebuild_meeting(conn, meeting_id)
            except MeetingSourceUnavailable as exc:
                counts["skipped"] += 1
                errors.extend({"meeting_id": exc.meeting_id, **error} for error in exc.errors)
                log.error("meeting reindex skipped meeting=%s errors=%s", exc.meeting_id, exc.errors)
                continue
            counts["meetings"] += 1
            for field, value in rebuilt.items():
                counts[field] += value
    return {"status": "reindexed", "counts": counts, "errors": errors}




HELP = (
    "**会议索引（仅私聊）**\n\n"
    "- `/meeting list [起始日期 [结束日期]]` 查看可访问的会议\n"
    "- `/meeting show M12` 查看会议字段、来源、计数、缺失项、告警和分拣依据\n"
    "- `/meeting move M12 项目名|私人` 调整归属；PM 需同时有原项目和目标项目权限"
)

def _meeting_id(value: str) -> int | None:
    match = re.fullmatch(r"[Mm](\d+)", (value or "").strip())
    return int(match.group(1)) if match else None


def _meeting_list_text(user: dict, args: list[str]) -> str:
    if len(args) > 2:
        return "用法：/meeting list [起始日期 [结束日期]]，日期格式 YYYY-MM-DD"
    dates = []
    for value in args:
        try:
            dates.append(datetime.strptime(value, "%Y-%m-%d").date().isoformat())
        except ValueError:
            return f"无法识别日期「{value}」，请写成 YYYY-MM-DD"
    date_from = dates[0] if dates else ""
    date_to = dates[1] if len(dates) > 1 else date_from
    rows = db.list_meetings_for_user(user, date_from, date_to)
    if not rows:
        if date_from:
            span = date_from if date_to == date_from else f"{date_from} 至 {date_to}"
            return f"没有可见的会议（{span}）。"
        return "没有可见的会议。"
    lines = ["**会议列表**"]
    for row in rows:
        project = routing.project_label(row)
        lines.append(
            f"- **M{row['id']}** · {row['day'] or '日期未知'} · {project} · "
            f"{row['title'] or '未命名会议'}\n"
            f"  决议 {row.get('decisions_count', 0)} / 行动项 {row.get('actions_count', 0)} / "
            f"逐字稿 {row.get('transcript_lines', 0)} 行"
        )
    return "\n".join(lines)


def people_comparisons(since: datetime) -> list[dict]:
    """按参会人的判断和会议最后的归属对照：[{id, guess, project}]，信任阶梯（trust.py）用。

    只算归属靠得住的会议（CONFIRMED_ROUTES）；判断取最近一次打分，since 之前打的不算，没判断出项目的不算。"""
    rows = []
    for meeting in db.list_people_routings():
        if (meeting["status"] != "active" or meeting["visibility"] != "project"
                or meeting["routed_by"] not in CONFIRMED_ROUTES):
            continue
        scored = next((entry for entry in reversed(meeting["routing_history"])
                       if "choice" in ((entry.get("detail") or {}).get("people") or {})), None)
        if not scored or not scored["detail"]["people"]["choice"] or datetime.fromisoformat(scored["at"]) < since:
            continue
        rows.append({"id": meeting["id"], "guess": scored["detail"]["people"]["choice"], "project": meeting["project"]})
    return rows


def _meeting_show_text(user: dict, value: str) -> str:
    meeting_id = _meeting_id(value)
    if meeting_id is None:
        return "用法：/meeting show M12"
    meeting = card(meeting_id, visible_to=user)
    if not meeting:
        return f"找不到可访问的会议 M{meeting_id}。"
    project = meeting["project_label"]
    routed_by = meeting["routing"]["routed_by"]
    routing_label = "命令调整" if routed_by == MOVE_COMMAND else routing.method_label(routed_by, meeting["label"], "未分拣")
    if reason := meeting["routing"]["reason"]:
        routing_label += f"：{reason}"
    participants = []
    for item in meeting.get("participants", []):
        if isinstance(item, dict):
            label = item.get("name") or item.get("speaker") or "未明"
            if item.get("side"):
                label += f"（{item['side']}）"
            participants.append(label)
    source_lines = []
    for source in meeting["sources"]:
        state = f"，已被来源 #{source['superseded_by']} 替代" if source.get("superseded_by") else ""
        source_lines.append(
            f"- 来源 #{source['id']} · {source['channel']} · {source['artifact'] or '未标类型'}"
            f" · v{source.get('version', 1)} · {source['received_at'][:19]}{state}"
        )
    warnings = meeting.get("warnings") or []
    missing = meeting.get("missing") or []
    time_text = meeting["start"] or "未填写"
    if meeting.get("end"):
        time_text += f" 至 {meeting['end']}"
    lines = [
        f"**{meeting['item_id']} {meeting['title'] or '未命名会议'}**",
        f"- 时间：{time_text}",
        f"- 项目：{project}",
        f"- 类型：{meeting['category'] or '未填写'}",
        f"- 参与人：{'、'.join(participants) if participants else '未填写'}",
        f"- 分拣依据：{routing_label}",
        f"- 计数：{meeting['count_text']}",
        f"- 缺失项：{'、'.join(missing) if missing else '无'}",
        f"- 告警：{len(warnings)} 条",
        "\n**来源**",
        *(source_lines or ["- 无"]),
    ]
    if warnings:
        lines.extend(["\n**告警明细**", *(f"- {item}" for item in warnings)])
    return "\n".join(lines)


PERSONAL_TARGET = "私人"


class MoveError(ValueError):
    pass


def move(user: dict, meeting_id: int, target: str, *, how: str = "命令") -> dict:
    """把会议改到另一个项目（target 为项目名）或「私人」。命令、回执卡按钮、MCP 共用。

    返回 {"item": 移动后的卡片数据, "changed": 是否有变化, "message": 给人看的结果}；不能移时抛 MoveError。"""
    target = (target or "").strip()
    meeting = db.get_meeting(meeting_id)
    if not meeting:
        raise MoveError(f"会议 M{meeting_id} 不存在。")
    open_id = user.get("open_id", "")
    if not db.can_view_meeting(user, meeting_id):
        raise MoveError(f"无权限：找不到可访问的会议 M{meeting_id}。")
    permission_error = "无权限：PM 必须同时有权访问原项目和目标项目；私人会议只有上传人可移动。"
    if target == PERSONAL_TARGET:
        if not access.is_active_admin(user) and meeting["uploader"] != open_id:
            raise MoveError(permission_error)
        project, visibility = "", "personal"
    else:
        try:
            access.check_project(user, target)
        except access.ProjectAccessError as exc:
            if exc.reason == "not_found":
                raise MoveError(f"目标项目「{target}」不存在或未启用。") from None
            raise MoveError(permission_error) from None
        project, visibility = target, "project"
    current = PERSONAL_TARGET if meeting["visibility"] == "personal" else meeting["project"]
    if meeting["status"] == "active" and current == target:
        return {"item": card(meeting_id), "changed": False, "message": f"M{meeting_id} 已位于「{target}」，未产生变更。"}
    with db.meeting_transaction(write=True) as conn:
        updated = db.set_meeting_route(
            meeting_id, project=project, visibility=visibility, status="active",
            routed_by=MOVE_COMMAND, reason=f"{user.get('name') or open_id} 用{how}调整为 {target}",
            actor=open_id, visible_to=user, conn=conn,
        )
        if not updated:
            raise MoveError(f"无权限：找不到可访问的会议 M{meeting_id}。")
        _settle_route(conn, updated)
        item = card(meeting_id, conn=conn)
    return {"item": item, "changed": True, "message": f"✓ M{meeting_id} 已移动到「{target}」。原分拣记录已保留。"}


def _meeting_move_text(user: dict, meeting_value: str, target: str) -> str:
    meeting_id = _meeting_id(meeting_value)
    if meeting_id is None or not target:
        return "用法：/meeting move M12 项目名|私人"
    try:
        return move(user, meeting_id, target)["message"]
    except MoveError as exc:
        return str(exc)


def command(user: dict, text: str) -> str:
    if not access.is_active_staff(user):
        return "此命令仅限项目经理PM和管理员使用。"
    parts = text.split()
    sub = parts[1].lower() if len(parts) > 1 else ""
    if sub == "list":
        return _meeting_list_text(user, parts[2:])
    if sub == "show" and len(parts) == 3:
        return _meeting_show_text(user, parts[2])
    if sub == "move" and len(parts) >= 4:
        return _meeting_move_text(user, parts[2], " ".join(parts[3:]))
    return HELP


def reindex_message(result: dict) -> str:
    counts = result["counts"]
    error_suffix = (
        "\n跳过的会议已保留现有索引，请查看服务日志核对原件。"
        if result["errors"] else ""
    )
    return (
        f"✓ 已重建 {counts['meetings']} 场会议，跳过 {counts['skipped']} 场。"
        f"库中共 {counts['sources']} 份来源，本次重建 {counts['decisions']} 条决议、"
        f"{counts['actions']} 条行动项、{counts['transcript_lines']} 行逐字稿。"
        f"{error_suffix}"
    )


intake.register(schema_prefix, sys.modules[__name__])


candidates.register_collector(ORIGIN, action_candidates)
