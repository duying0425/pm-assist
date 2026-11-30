"""Parse, merge, rebuild and display meeting records from pm-meeting/1 originals."""
from __future__ import annotations

import hashlib
import logging
import re
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import access
import db
import intake
import routing
from intake import validation_error as _error


TZ_SHANGHAI = timezone(timedelta(hours=8))
log = logging.getLogger(__name__)
SECTIONS = ("摘要", "决议", "行动项", "逐字稿")
HEADER_FIELDS = (
    "artifact", "title", "start", "end", "project_hint", "category", "visibility", "participants"
)
SOURCE_FIELDS = ("channel", "producer", "minute_url", "minute_token", "audio_sha256")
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
_SPEAKER_ONLY_RE = re.compile(r"^(?:S\d+|说话人\s*\d+|Speaker\s*\d+)$", re.IGNORECASE)


kind = "meeting"
schema_prefix = "pm-meeting"
label = "会议"
id_alias = "meeting_id"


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
        elif _SPEAKER_ONLY_RE.match(identity):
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

        for field in SOURCE_FIELDS:
            if _is_blank(source.get(field)):
                missing.append(f"source.{field}")
        for field in HEADER_FIELDS:
            original = header.get(field)
            if field == "participants":
                original = normalized_participants
            if _is_blank(original) or original == []:
                missing.append(field)
        for index, participant in enumerate(normalized_participants):
            for field in ("name", "side", "org", "role", "speaker"):
                if _is_blank(participant.get(field)):
                    missing.append(f"participants[{index}].{field}")
        for name in SECTIONS:
            if name not in sections:
                missing.append(name)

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


def _set_channel(parsed: ParsedMeeting, channel: str) -> None:
    source = parsed.header.setdefault("source", {})
    declared = source.get("channel")
    if declared and declared != channel:
        parsed.warnings.append(f"文件头 source.channel 为「{declared}」，已按接入密钥登记为「{channel}」")
    source["channel"] = channel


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


def _index_fields(records: list[MeetingSource]) -> dict:
    fields = {}
    for field in ("title", "start", "end", "category", "participants"):
        value, record = _first(records, lambda parsed: parsed.header.get(field), actual_first=field == "start")
        fields[field] = value
        if field == "start" and record and "start" in record.parsed.inferred:
            fields["inferred_start"] = True
    missing = [field for field, value in fields.items() if not value]
    inferred = []
    if fields.pop("inferred_start", False):
        missing.append("start")
        inferred.append("start")
    for index, participant in enumerate(fields["participants"]):
        for field in ("name", "side", "org", "role", "speaker"):
            if _is_blank(participant.get(field)):
                missing.append(f"participants[{index}].{field}")
    missing.extend(name for name in SECTIONS if not any(name in record.parsed.sections for record in records))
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


def routing_input(item: ParsedMeeting | dict, *, project: str | None = None,
                  linked: routing.LinkedItem | None = None, link_warning: str = "") -> routing.RoutingInput:
    if isinstance(item, ParsedMeeting):
        return routing.RoutingInput(
            title=item.header["title"], project_hint=item.header["project_hint"], summary=item.summary,
            participant_orgs=_participant_orgs(item.header["participants"]), visibility=item.header["visibility"],
            explicit_project=project, linked=linked, link_warning=link_warning,
        )
    return routing.RoutingInput(title=item["title"], summary=item["summary"],
                                participant_orgs=item["participant_orgs"], visibility=item["visibility"])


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
                source["meeting_status"], "/meeting move",
            )
    return routing_input(parsed, project=project, linked=linked, link_warning=warning)


def parse_card_id(value) -> int:
    return int(str(value).removeprefix("M"))


def card(meeting_id: int, *, visible_to: dict | None = None, conn=None) -> dict | None:
    detail = db.get_meeting_details(meeting_id, visible_to=visible_to, conn=conn)
    if not detail:
        return None
    counts = detail["counts"]
    detail.update(
        item_id=f"M{meeting_id}", label=label, project_label=routing.project_label(detail),
        participant_orgs=_participant_orgs(detail["participants"]),
        routing={"routed_by": detail["routed_by"], "reason": detail["routing_reason"]},
        count_text=f"决议 {counts['decisions']} / 行动项 {counts['actions']} / 逐字稿 {counts['transcript_lines']} 行",
        warning_hint="，请用 /meeting show 查看",
    )
    return detail


def _save_route(meeting_id: int, decision: routing.Route, actor: str, *, conn,
                only_unassigned: bool = False, visible_to: dict | None = None, at: str | None = None) -> dict | None:
    return db.set_meeting_route(
        meeting_id, project=decision.project, visibility=decision.visibility, status=decision.status,
        routed_by=decision.routed_by, reason=decision.reason, actor=actor, only_unassigned=only_unassigned,
        visible_to=visible_to, conn=conn, at=at,
    )


def apply_route(meeting_id: int, *, decision: routing.Route, actor: str,
                only_unassigned: bool) -> dict | None:
    with db.meeting_transaction(write=True) as conn:
        if _save_route(meeting_id, decision, actor, conn=conn, only_unassigned=only_unassigned):
            return card(meeting_id, conn=conn)
    return None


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
        "routed_by": item["routed_by"], "reason": "同一渠道的相同内容已登记，未重复写入",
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
                     location: str, relative: Path) -> intake.IntakeReport:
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
        report=_source_report(parsed, evidence, decision.warnings),
    )
    _rebuild_meeting(conn, meeting_id, replaced_source_id=previous)
    status = "merged" if linked else ("sorting" if decision.status == "unassigned" else "created")
    return intake.IntakeReport.from_card(
        card(meeting_id, conn=conn), source_id=source_id, status=status, evidence=evidence,
    )


def receive(parsed: ParsedMeeting, *, channel: str, uploader: dict, project: str | None = None,
            dry_run: bool = False, origin: str | dict = "managed") -> intake.IntakeReport:
    _set_channel(parsed, channel)
    if dry_run:
        return _dry_run(parsed, uploader, project)

    db.init_db()
    open_id = uploader["open_id"]
    text = parsed.document.text
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    location = origin.get("location", "managed") if isinstance(origin, dict) else str(origin or "managed")
    with db.meeting_transaction(write=True) as conn:
        duplicate = db.find_duplicate_meeting_source(
            conn, channel=channel, content_hash=content_hash, uploader=open_id, visibility=parsed.header["visibility"],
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
                source_id, content_hash, location, relative,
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


def _meeting_show_text(user: dict, value: str) -> str:
    meeting_id = _meeting_id(value)
    if meeting_id is None:
        return "用法：/meeting show M12"
    meeting = card(meeting_id, visible_to=user)
    if not meeting:
        return f"找不到可访问的会议 M{meeting_id}。"
    project = meeting["project_label"]
    routed_by = meeting["routing"]["routed_by"]
    routing_label = "命令调整" if routed_by == "/meeting move" else routing.method_label(routed_by, meeting["label"], "未分拣")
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


def _meeting_move_text(user: dict, meeting_value: str, target: str) -> str:
    meeting_id = _meeting_id(meeting_value)
    if meeting_id is None or not target:
        return "用法：/meeting move M12 项目名|私人"
    meeting = db.get_meeting(meeting_id)
    if not meeting:
        return f"会议 M{meeting_id} 不存在。"
    open_id = user.get("open_id", "")
    if not db.can_view_meeting(user, meeting_id):
        return f"无权限：找不到可访问的会议 M{meeting_id}。"
    permission_error = "无权限：PM 必须同时有权访问原项目和目标项目；私人会议只有上传人可移动。"
    if target == "私人":
        if not access.is_active_admin(user) and meeting["uploader"] != open_id:
            return permission_error
        project, visibility = "", "personal"
    else:
        try:
            access.check_project(user, target)
        except access.ProjectAccessError as exc:
            if exc.reason == "not_found":
                return f"目标项目「{target}」不存在或未启用。"
            return permission_error
        project, visibility = target, "project"
    current = "私人" if meeting["visibility"] == "personal" else meeting["project"]
    if meeting["status"] == "active" and current == target:
        return f"M{meeting_id} 已位于「{target}」，未产生变更。"
    updated = db.set_meeting_route(
        meeting_id, project=project, visibility=visibility, status="active",
        routed_by="/meeting move", reason=f"{user.get('name') or open_id} 用命令调整为 {target}",
        actor=open_id, visible_to=user,
    )
    if not updated:
        return f"无权限：找不到可访问的会议 M{meeting_id}。"
    return f"✓ M{meeting_id} 已移动到「{target}」。原分拣记录已保留。"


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
