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
import json
import logging
import os
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import yaml

import access
import background
import notify
import quiet
import settings
import user_keys

log = logging.getLogger(__name__)
RECEIPT = settings.define(
    "intake_receipt", group="资料与收件", label="登记回执", kind="bool", default=True,
    description="资料正式登记（且不是重复件）后给上传人发回执卡；待分拣的回执在分拣结束后原地更新。")
MAX_BYTES = 2 * 1024 * 1024
OFFLINE_REASON = "未连接台账，项目分拣未执行"
_handlers: dict[str, object] = {}


class IntakeError(RuntimeError):
    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code


INGEST = user_keys.scope(
    "ingest", label="会议投递", allow=access.is_active_staff, deny_message="不是启用的 PM 或管理员，不能投递",
    description="豆包等工作流调用 POST /api/ingest 投递会议资料；回执发给密钥所属的人。只能放在 Authorization 请求头里。")


@dataclass
class Credential:
    channel: str | None
    uploader: dict
    key_id: int = 0


def authenticate(authorization: str, *, source: str = "") -> Credential:
    """核对投递密钥（个人密钥的「会议投递」用途，旧的 INGEST_KEYS 已导入其中）。

    密钥没设生成工具时 channel 为 None，按资料文件头登记。"""
    supplied = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    try:
        found = user_keys.authenticate(supplied, INGEST.name, source=source)
    except user_keys.KeyRefused as exc:
        message = {"缺少密钥": "接入密钥无效", "密钥无效": "接入密钥无效"}.get(str(exc), str(exc))
        raise IntakeError(message.replace("密钥登记的账号", "密钥登记的上传人"), exc.status_code) from None
    return Credential(found.channel or None, found.user, found.key_id)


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


def receive(text: str, *, channel: str | None, uploader: dict, project: str | None = None,
            dry_run: bool = False, origin: str | dict = "managed", transport: str = "") -> IntakeReport:
    """登记一份资料。channel 是产出工具（接入密钥定的，或 None 表示按文件头）；transport 是送达方式
    （api / feishu_dm / mcp / web），只做记录。"""
    handler, parsed, report = _dispatch(text)
    if handler is None:
        return report
    if not report.errors:
        report = handler.receive(parsed, channel=channel, uploader=uploader, project=project,
                                 dry_run=dry_run, origin=origin, transport=transport)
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
RESUME_WITHIN_DAYS = 7          # 重启后补跑最近几天里没发出待分拣卡的资料


def _correction_hint(item: dict) -> str:
    import routing

    if (item.get("routing") or {}).get("routed_by") in routing.CORRECTABLE and item.get("move_hint"):
        return f"如需调整请点「改到其他项目」或用 {item['move_hint']}"
    return ""


def _sorted_next_step(item: dict, *, pending: bool, recipients: set[str], delivered: int) -> str:
    if pending:
        if not delivered:
            return "待分拣卡未能发送，请联系管理员"
        if item.get("uploader") not in recipients:
            return "上传人已无法分拣，已发待分拣卡给管理员"
        return f"请在「{item.get('label') or ''}待分拣」卡片上选择项目"
    return _correction_hint(item)


async def finish_sorting(kind: str, item_id: int, *, receipt: int | None = None) -> dict:
    """模型分拣；还定不下来就给能分拣的人发待分拣卡。receipt 是登记回执的发件箱编号，结果改写到回执上。"""
    import routing

    handler = handler_for(kind)
    result = await routing.sort_with_model(kind, item_id)
    item = handler.card(item_id)
    pending, recipients, delivered = routing.is_pending(item), set(), 0
    if pending:
        projects, recipients = routing.sorting_scope(item)
        # Clues only among the uploader's own projects; admins deciding for a departed uploader get names only.
        scope = [p["name"] for p in projects] if item.get("uploader") in recipients else []
        if scope and quiet.person(item["uploader"]):       # 不单独发卡，在定时消息里问一句（briefing.py）
            delivered = 1
        else:
            view = await asyncio.to_thread(routing.people_view, handler.routing_input(item), scope, item.get("uploader", ""))
            card = routing.sorting_view(item, kind, projects, item["routing"].get("reason", ""),
                                        people=view.people, total=view.total, clues=view.clues())
            delivered = len(await notify.push_many(recipients, card, kind="intake"))
    if item and hasattr(handler, "sorting_notified"):
        await asyncio.to_thread(handler.sorting_notified, item_id)
    if receipt and item:
        next_step = _sorted_next_step(item, pending=pending, recipients=recipients, delivered=delivered)
        await notify.update(receipt, routing.receipt_view(item, kind, item["routing"], next_step))
    return result


async def after_receive(report: IntakeReport) -> None:
    """登记以后：给上传人发回执（经发件箱），需要时接着分拣。"""
    import routing

    if report.errors or report.status in ("duplicate", "checked") or not report.card:
        return
    sorting = needs_sorting(report)
    receipt = None
    if receipt_enabled() and not quiet.person(report.uploader):
        view = routing.receipt_view(report.card, report.kind, report.routing,
                                    SORTING_IN_PROGRESS if sorting else _correction_hint(report.card))
        receipt = await notify.push(report.uploader, view, kind="intake", project=report.card.get("project") or "")
    if sorting:
        await finish_sorting(report.kind, report.card["id"], receipt=receipt)


async def resume_sorting() -> int:
    """服务启动时：最近登记、待分拣但卡没发出去的资料（上次重启打断了分拣）重新分拣。返回补跑数。"""
    import routing

    since = (datetime.now() - timedelta(days=RESUME_WITHIN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    done = 0
    for kind, handler in list(_handlers.items()):
        if not hasattr(handler, "awaiting_sorting_notice"):
            continue
        for item_id in await asyncio.to_thread(handler.awaiting_sorting_notice, since):
            try:
                await finish_sorting(handler.kind, item_id)
            except Exception:
                log.exception("resume sorting failed kind=%s item=%s", handler.kind, item_id)
                continue
            item = handler.card(item_id)
            if item and receipt_enabled() and not quiet.person(item["uploader"]):
                # 原回执停在「分拣中」（编号没存下来，改不了），结果另发一张。
                await notify.push(item["uploader"], routing.receipt_view(
                    item, handler.kind, item["routing"], _correction_hint(item)), kind="intake",
                    project=item.get("project") or "")
            done += 1
    return done


def _validation_message(report: IntakeReport, label: str) -> str:
    lines = [f"{label}资料未登记，请按以下提示修改：" if label else "资料未登记，请按以下提示修改："]
    if report.detail:
        lines.append(report.detail)
    for error in report.errors:
        lines.append(
            f"- **{error.get('field', '格式')}**：{error.get('message', '')}；"
            f"修改方法：{error.get('fix', '')}"
        )
    if not label:                          # 连资料类型都认不出：说清楚收什么
        lines.append(f"{_ACCEPTED}，模板见 PM 手册。")
    return "\n".join(lines)


TRANSPORTS = ("api", "feishu_dm", "mcp", "web")


@dataclass
class Submitted:
    """一次投递的结果：report 给接口原样返回，message 给人看（私聊、MCP、网页）。"""
    report: IntakeReport
    message: str
    status_code: int = 200


def submit(content: bytes | str, *, uploader: dict, transport: str, channel: str | None = None,
           project: str | None = None, dry_run: bool = False) -> Submitted:
    """所有投递入口（接口、飞书私聊发文件、MCP、网页）共用：校验大小和编码、登记、记日志，
    正式登记成功后在后台发回执和分拣。同步函数，放在线程里调。"""
    if transport not in TRANSPORTS:
        raise ValueError(f"transport {transport!r}")
    raw = content.encode("utf-8") if isinstance(content, str) else content
    if len(raw) > MAX_BYTES:
        return Submitted(IntakeReport(detail="资料超过 2 MB"), "资料超过 2 MB，无法登记。请缩小后重试。", 413)
    try:
        text = raw.decode("utf-8-sig") if isinstance(content, bytes) else content
    except UnicodeDecodeError:
        return Submitted(IntakeReport(detail="不是有效的 UTF-8 文本"),
                         "文件不是有效的 UTF-8 Markdown（支持 UTF-8 BOM），请转换编码后重试。", 422)
    report = receive(text, channel=channel, uploader=uploader, project=project, dry_run=dry_run,
                     transport=transport)
    handler = handler_for(report.kind)
    label = handler.label if handler else ""
    if report.errors:
        return Submitted(report, _validation_message(report, label), 422)
    log_received(report, f"{transport}/{channel or 'header'}", len(raw))
    if report.status == "duplicate":
        return Submitted(report, f"这份资料已登记过，{label}编号 {report.item_id}。")
    if dry_run:
        return Submitted(report, f"试运行通过：{label}可以登记，项目 {report.project or '待分拣'}。")
    background.spawn(after_receive(report), name=f"intake {report.item_id}")
    receipt = "，回执稍后发给你" if receipt_enabled() else ""
    return Submitted(report, f"已登记{label} {report.item_id}，项目 {report.project or '待分拣'}{receipt}。")


_ACCEPTED = "只接收按 pm-meeting/1 格式写的 Markdown（.md）资料文件"


async def receive_file(message: dict, payload: dict, uploader: dict) -> None:
    """飞书私聊里收到文件：每种情况都回一句话，说清楚收了没有、为什么。"""
    import config
    import feishu

    chat_id = message.get("chat_id", "")
    app = (config.FEISHU_APP_ID, config.FEISHU_APP_SECRET)

    async def say(text: str) -> None:
        try:
            await feishu.send_reply(chat_id, text, *app)
        except Exception:
            log.exception("intake reply failed chat=%s", chat_id)

    if message.get("chat_type") != "p2p":
        await say("资料文件请私聊发给我，群里发的文件不登记。")
        return
    if not access.is_active_staff(uploader):
        await say("只有项目经理（PM）和管理员可以登记资料文件，这个文件没有登记。")
        return
    file_name = str(payload.get("file_name") or payload.get("name") or "")
    if not file_name.lower().endswith(".md"):
        await say(f"「{file_name or '这个文件'}」没有登记：{_ACCEPTED}。")
        return
    try:
        content = await feishu.download_message_resource(
            message.get("message_id", ""), str(payload.get("file_key") or ""), *app,
        )
    except Exception as exc:
        log.exception("intake download failed message=%s", message.get("message_id", ""))
        hint = "" if "im:resource" in str(exc) else "（请确认飞书应用已开通 im:resource 权限）"
        await say(f"文件下载失败，没有登记{hint}：{exc}")
        return
    try:
        result = await asyncio.to_thread(submit, content, uploader=uploader, transport="feishu_dm")
    except Exception:
        log.exception("intake failed file=%s uploader=%s", file_name, uploader.get("open_id", ""))
        await say("登记时出错了，文件没有登记。请联系管理员查看服务日志。")
        return
    if result.status_code != 200 or result.report.status == "duplicate" or not receipt_enabled():
        await say(result.message)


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
