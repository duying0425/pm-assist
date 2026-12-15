"""Receive, dispatch, and hold originals for registered document types.

Import a handler module at application startup. It registers its schema family
with register(schema_prefix, handler) and provides kind, label, and optionally
id_alias for an existing JSON ID field. parse(document) returns a dataclass
with to_report(); receive(parsed, *, channel, uploader, project, dry_run,
origin) returns an IntakeReport. card(id) returns the display and routing data
(id, item_id, label, title, start, summary, participant_orgs, people, uploader, visibility,
status, project, routing; optionally move_hint, the command that corrects a routing a person
should double-check (routing.CORRECTABLE), shown on the receipt). `people` lists the people named in the item as
people.PersonMention fields (name, role, side, org); routing matches them against the people
around each project. routing_input(card) produces a RoutingInput (with people), and
apply_route(id, *, decision, actor, only_unassigned) returns the updated card
or None if its write guard failed. An optional parse_card_id(value) can decode
a handler's callback IDs. The default callback ID is an integer.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

import access
import settings

log = logging.getLogger(__name__)
RECEIPT = settings.define(
    "intake_receipt", group="资料与收件", label="登记回执", kind="bool", default=True,
    description="资料正式登记（且不是重复件）后给上传人发回执卡；待分拣的回执在分拣结束后原地更新。")
MAX_BYTES = 2 * 1024 * 1024
OFFLINE_REASON = "未连接台账，项目分拣未执行"
_handlers: dict[str, object] = {}
_tasks: set[asyncio.Task] = set()


class IntakeError(RuntimeError):
    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class Credential:
    channel: str
    uploader: dict


def authenticate(authorization: str) -> Credential:
    import config
    import db

    supplied = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    matched = None
    for entry in config.INGEST_KEYS:
        # Compare every configured key, independent of its position.
        if hmac.compare_digest(supplied.encode("utf-8"), entry["key"].encode("utf-8")):
            matched = entry
    if not matched:
        raise IntakeError("接入密钥无效", 401)
    uploader = db.get_user(matched["uploader_open_id"])
    if not uploader:
        raise IntakeError("密钥登记的上传人尚未注册", 403)
    if not access.is_active_staff(uploader):
        if uploader.get("status") != "active":
            raise IntakeError(f"密钥登记的上传人账号状态为 {uploader.get('status') or '未知'}，必须为 active", 403)
        raise IntakeError(f"密钥登记的上传人角色为 {uploader.get('role') or '未知'}，只允许 pm 或 super_admin", 403)
    return Credential(matched["channel"], uploader)


@dataclass
class Document:
    text: str
    header: dict = field(default_factory=dict)
    body: list[str] = field(default_factory=list)
    body_offset: int = 0
    errors: list[dict] = field(default_factory=list)
    unsupported_type: bool = False


@dataclass
class IntakeReport:
    status: str = "checked"
    item_id: str | None = None
    source_id: int | None = None
    project: str | None = None
    routing: dict = field(default_factory=lambda: {"routed_by": "", "reason": ""})
    title: str = ""
    start: str = ""
    counts: dict = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    inferred: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    detail: str = ""
    kind: str = ""
    id_alias: str = ""
    uploader: str = ""
    card: dict | None = None

    @classmethod
    def from_card(cls, item: dict, *, status: str, evidence: dict, source_id: int | None = None) -> IntakeReport:
        return cls(
            status=status, item_id=item["item_id"], source_id=source_id,
            project="私人" if item["visibility"] == "personal" else (item["project"] or None),
            routing=evidence, title=item["title"], start=item["start"], counts=item.get("counts", {}),
            missing=item.get("missing", []), inferred=item.get("inferred", []),
            warnings=item.get("warnings", []), card=item,
        )

    def to_dict(self) -> dict:
        data = {
            "status": self.status, "item_id": self.item_id, "source_id": self.source_id,
            "project": self.project, "routing": self.routing, "title": self.title, "start": self.start,
            "counts": self.counts, "missing": self.missing, "inferred": self.inferred,
            "warnings": self.warnings, "errors": self.errors,
        }
        if self.id_alias:
            data[self.id_alias] = self.item_id
        if self.detail:
            data["detail"] = self.detail
        return data

    def error_response(self) -> dict:
        data = {"errors": self.errors, "warnings": self.warnings}
        if self.detail:
            data["detail"] = self.detail
        return data


def register(schema_prefix: str, handler) -> None:
    _handlers[schema_prefix.rstrip("/")] = handler


def handler_for(kind: str):
    return next((handler for handler in _handlers.values() if handler.kind == kind), None)


def sanitize_text(text: str) -> str:
    text = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc")


def validation_error(field: str, message: str, fix: str) -> dict[str, str]:
    return {"field": field, "message": message, "fix": fix}


def read_document(text: str) -> Document:
    document = Document(sanitize_text(text))
    lines = document.text.split("\n")
    if lines[0].strip() != "---":
        document.unsupported_type = True
        document.errors.append(validation_error(
            "front_matter", "文件开头没有 YAML front matter", "在文件首行和文件头末行各写一个 ---",
        ))
        return document
    closing = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if closing is None:
        document.errors.append(validation_error(
            "front_matter", "找不到文件头结束标记", "在正文前单独写一行 ---",
        ))
        return document
    document.body = lines[closing + 1:]
    document.body_offset = closing + 1
    try:
        header = yaml.safe_load("\n".join(lines[1:closing]))
        if header is not None and not isinstance(header, dict):
            raise TypeError("文件头顶层必须是键值对象")
        document.header = header or {}
    except (yaml.YAMLError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        document.errors.append(validation_error(
            "front_matter", f"YAML 无法解析：{exc}", "检查缩进、冒号和引号后重试",
        ))
    return document


def _dispatch(text: str):
    document = read_document(text)
    if document.errors:
        return None, None, IntakeReport(
            errors=document.errors, detail="暂不支持的资料类型" if document.unsupported_type else "",
        )
    schema = document.header.get("schema")
    handler = (_handlers.get(schema) or _handlers.get(schema.rsplit("/", 1)[0])
               if isinstance(schema, str) else None)
    if handler is None:
        return None, None, IntakeReport(
            detail="暂不支持的资料类型",
            errors=[validation_error("schema", f"暂不支持的 schema「{schema}」", "使用支持的资料格式模板")],
        )
    parsed = handler.parse(document)
    return handler, parsed, parsed.to_report()


def receive(text: str, *, channel: str, uploader: dict, project: str | None = None,
            dry_run: bool = False, origin: str | dict = "managed") -> IntakeReport:
    handler, parsed, report = _dispatch(text)
    if handler is None:
        return report
    if not report.errors:
        report = handler.receive(parsed, channel=channel, uploader=uploader, project=project,
                                 dry_run=dry_run, origin=origin)
    report.kind = handler.kind
    report.id_alias = getattr(handler, "id_alias", "")
    report.uploader = uploader["open_id"]
    return report


def resolve_original(path: str | Path, *, location: str = "managed") -> Path:
    import config

    return Path(config.INTAKE_STORE_DIR) / path if location == "managed" else Path(path)


def store_original(text: str, *, kind: str, month: str, source_id: int, sha256: str,
                   is_referenced: Callable[[Path], bool], ext: str = "md") -> Path:
    relative = Path(kind) / month / f"{source_id}-{sha256[:8]}.{ext}"
    path = resolve_original(relative)
    if path.exists() and is_referenced(path.resolve()):
        raise FileExistsError(f"原件目标已被登记：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return relative


def backup_originals(dest: str | Path) -> int:
    """Mirror stored originals into `dest`; returns how many files were copied.

    Originals are only ever added (a new version is a new file), so copying new or changed
    files and never deleting keeps a complete copy for restoring the store and reindexing.
    """
    import shutil

    import config

    root, dest = Path(config.INTAKE_STORE_DIR), Path(dest)
    copied = 0
    if not root.is_dir():
        return copied
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        target = dest / path.relative_to(root)
        if target.is_file() and target.stat().st_size == path.stat().st_size:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied += 1
    return copied


def receipt_enabled() -> bool:
    return RECEIPT.get()


def needs_sorting(report: IntakeReport) -> bool:
    return bool(report.status in ("sorting", "merged") and report.card
                and report.card["status"] == "unassigned")


SORTING_IN_PROGRESS = "模型分拣中，结果会更新到本卡片"


@dataclass
class Receipt:
    """Where a receipt went, so the sorting outcome can update it in place."""
    receive_id: str
    id_type: str  # "open_id" | "chat_id"
    message_id: str = ""


async def _send_receipt(receipt: Receipt, card: dict) -> str:
    import config
    import feishu

    try:
        return await feishu.send_card_return_id(
            receipt.receive_id, card, config.FEISHU_APP_ID, config.FEISHU_APP_SECRET,
            receive_id_type=receipt.id_type,
        )
    except Exception:
        log.exception("intake receipt failed receiver=%s", receipt.receive_id)
        return ""


def _correction_hint(item: dict) -> str:
    import routing

    if (item.get("routing") or {}).get("routed_by") in routing.CORRECTABLE and item.get("move_hint"):
        return f"如需调整请用 {item['move_hint']}"
    return ""


def _sorted_next_step(item: dict, *, pending: bool, recipients: set[str], delivered: int) -> str:
    if pending:
        if not delivered:
            return "待分拣卡未能发送，请联系管理员"
        if item.get("uploader") not in recipients:
            return "上传人已无法分拣，已发待分拣卡给管理员"
        return f"请在「{item.get('label') or ''}待分拣」卡片上选择项目"
    return _correction_hint(item)


async def finish_sorting(kind: str, item_id: int, *, receipt: Receipt | None = None) -> dict:
    import config
    import feishu
    import routing

    handler = handler_for(kind)
    result = await routing.sort_with_model(kind, item_id)
    item = handler.card(item_id)
    pending, recipients, delivered = routing.is_pending(item), set(), 0
    if pending:
        projects, recipients = routing.sorting_scope(item)
        # Clues only among the uploader's own projects; admins deciding for a departed uploader get names only.
        scope = [p["name"] for p in projects] if item.get("uploader") in recipients else []
        view = await asyncio.to_thread(routing.people_view, handler.routing_input(item), scope, item.get("uploader", ""))
        card = feishu.build_intake_sorting_card(item, kind, projects, item["routing"].get("reason", ""),
                                                people=view.people, total=view.total,
                                                clues=view.clues())
        for open_id in filter(None, recipients):
            try:
                await feishu.send_reply_to_user(open_id, card, config.FEISHU_APP_ID, config.FEISHU_APP_SECRET)
                delivered += 1
            except Exception:
                log.exception("intake sorting card failed recipient=%s kind=%s item=%s", open_id, kind, item_id)
    if receipt and item:
        next_step = _sorted_next_step(item, pending=pending, recipients=recipients, delivered=delivered)
        card = feishu.build_intake_receipt_card(item, kind, item["routing"], next_step)
        updated = False
        if receipt.message_id:
            try:
                updated = await feishu.update_message_card(
                    receipt.message_id, card, config.FEISHU_APP_ID, config.FEISHU_APP_SECRET,
                )
            except Exception:
                log.exception("intake receipt update failed message=%s", receipt.message_id)
        if not updated:
            # The first receipt is missing or cannot be edited; send the outcome as a new receipt.
            log.warning("intake receipt not updated in place message=%s kind=%s item=%s",
                        receipt.message_id or "-", kind, item_id)
            await _send_receipt(receipt, card)
    return result


async def after_receive(report: IntakeReport, *, chat_id: str | None = None) -> None:
    import feishu

    if report.errors or report.status in ("duplicate", "checked") or not report.card:
        return
    sorting = needs_sorting(report)
    receipt = None
    if receipt_enabled():
        receipt = (Receipt(chat_id, "chat_id") if chat_id is not None
                   else Receipt(report.uploader, "open_id"))
        card = feishu.build_intake_receipt_card(
            report.card, report.kind, report.routing,
            SORTING_IN_PROGRESS if sorting else _correction_hint(report.card),
        )
        receipt.message_id = await _send_receipt(receipt, card)
    if sorting:
        work = finish_sorting(report.kind, report.card["id"], receipt=receipt)
        if chat_id is None:
            await work
        else:
            task = asyncio.create_task(work)
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)


def _validation_message(report: IntakeReport, label: str) -> str:
    lines = [f"{label}资料未登记，请按以下提示修改：" if label else "资料未登记，请按以下提示修改："]
    if report.detail:
        lines.append(report.detail)
    for error in report.errors:
        lines.append(
            f"- **{error.get('field', '格式')}**：{error.get('message', '')}；"
            f"修改方法：{error.get('fix', '')}"
        )
    return "\n".join(lines)


async def receive_file(message: dict, payload: dict, uploader: dict) -> None:
    import config
    import feishu

    if message.get("chat_type") != "p2p" or not access.is_active_staff(uploader):
        return
    file_name = str(payload.get("file_name") or payload.get("name") or "")
    if not file_name.lower().endswith(".md"):
        return
    chat_id = message.get("chat_id", "")
    app = (config.FEISHU_APP_ID, config.FEISHU_APP_SECRET)
    try:
        content = await feishu.download_message_resource(
            message.get("message_id", ""), str(payload.get("file_key") or ""), *app,
        )
        if len(content) > MAX_BYTES:
            await feishu.send_reply(chat_id, "Markdown 资料超过 2 MB，无法登记。请缩小文件后重试。", *app)
            return
        try:
            markdown = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            await feishu.send_reply(
                chat_id, "文件不是有效的 UTF-8 Markdown（支持 UTF-8 BOM），请转换编码后重试。", *app,
            )
            return
        report = await asyncio.to_thread(receive, markdown, channel="manual", uploader=uploader)
        log_received(report, "manual", len(content))
        handler = handler_for(report.kind)
        if report.errors:
            await feishu.send_reply(chat_id, _validation_message(report, handler.label if handler else ""), *app)
        elif report.status == "duplicate":
            await feishu.send_reply(chat_id, f"该文件已登记过，{handler.label}编号 {report.item_id}。", *app)
        else:
            await after_receive(report, chat_id=chat_id)
    except Exception as exc:
        message_text = str(exc)
        if "im:resource" not in message_text:
            message_text += "。如下载阶段失败，请确认飞书应用已开通 im:resource 权限"
        await feishu.send_reply(chat_id, f"无法接收资料文件：{message_text}", *app)


def log_received(report: IntakeReport, channel: str, size: int) -> None:
    if not report.errors:
        log.info("intake channel=%s status=%s kind=%s item=%s bytes=%d",
                 channel, report.status, report.kind, report.item_id or "-", size)


def _main(argv: list[str] | None = None) -> int:
    import intake_handlers  # registers the built-in handlers

    parser = argparse.ArgumentParser(prog="python -m intake")
    check = parser.add_subparsers(dest="command", required=True).add_parser("check", help="校验一份 Markdown 资料")
    check.add_argument("file")
    check.add_argument("--json", action="store_true", help="输出单行 JSON")
    args = parser.parse_args(argv)
    try:
        handler, _, report = _dispatch(Path(args.file).read_text(encoding="utf-8-sig"))
        if handler:
            report.id_alias = getattr(handler, "id_alias", "")
    except (OSError, UnicodeError) as exc:
        report = IntakeReport(errors=[
            validation_error("file", f"无法读取文件：{exc}", "确认路径和 UTF-8 编码后重试"),
        ])
    report.routing["reason"] = OFFLINE_REASON
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=None if args.json else 2))
    return 1 if report.errors else 0


if __name__ == "__main__":
    # Handlers import intake by name and must register in this same instance.
    import sys

    sys.modules["intake"] = sys.modules[__name__]
    raise SystemExit(_main())
