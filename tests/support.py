"""Shared fixtures: an isolated DB and NAS tree, and a scripted fake model for harness tests."""
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import types
from unittest.mock import patch

from openai.types.chat import ChatCompletion

# main.py imports APScheduler at module level; harness tests do not need a real scheduler.
if "apscheduler" not in sys.modules:
    try:
        import apscheduler.schedulers.asyncio  # noqa: F401
    except ImportError:
        package, schedulers, asyncio_module = (types.ModuleType(n) for n in (
            "apscheduler", "apscheduler.schedulers", "apscheduler.schedulers.asyncio"))

        class AsyncIOScheduler:
            def __init__(self, *args, **kwargs):
                pass

            def add_job(self, *args, **kwargs):
                pass

        asyncio_module.AsyncIOScheduler = AsyncIOScheduler
        sys.modules.update({"apscheduler": package, "apscheduler.schedulers": schedulers,
                            "apscheduler.schedulers.asyncio": asyncio_module})

with patch.dict(os.environ, {key: "test" for key in (
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN", "OPENROUTER_API_KEY")}):
    import ai_client  # noqa: E402
    import web_admin  # noqa: E402
    import main  # noqa: E402

import agent  # noqa: E402
import db  # noqa: E402
import workspace  # noqa: E402

NAS = "/volume2/工作资料/719"


def reply(text=None, calls=None, finish=None, usage=None):
    """One fake chat completion. `calls` is a list of (tool name, arguments dict)."""
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [{"id": f"call-{i}-{name}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(args, ensure_ascii=False)}} for i, (name, args) in enumerate(calls)]
    data = {"id": "t", "object": "chat.completion", "created": 0, "model": "test", "choices": [
        {"index": 0, "finish_reason": finish or ("tool_calls" if calls else "stop"), "message": message}]}
    if usage:
        data["usage"] = {"prompt_tokens": usage, "completion_tokens": 10, "total_tokens": usage + 10}
    return ChatCompletion.model_validate(data)


def setup_world(case):
    """Called from setUp: temp DB, a bound 719 directory, users admin / pm / other-pm / member."""
    case.tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
    case.addCleanup(gc.collect)  # close sqlite connections before Windows removes the directory
    case.enterContext(patch.object(db, "DB_PATH", str(case.tmp / "test.sqlite")))
    case.enterContext(patch.object(workspace, "NAS_FILESYSTEM", case.tmp))
    case.enterContext(patch.object(workspace, "CATALOG", case.tmp / "config.json"))
    case.enterContext(patch.object(workspace, "mount_state", return_value="可读"))
    workspace.CATALOG.write_text(json.dumps({NAS: []}), encoding="utf-8")
    case.nas = NAS
    case.root = case.tmp / NAS[1:]
    case.root.mkdir(parents=True)
    db.init_db()
    case.pid = db.add_project("719")
    case.other_pid = db.add_project("other")
    db.upsert_user("admin", name="管理员", role="super_admin", status="active")
    db.upsert_user("pm", name="杜莹芳", role="pm", project="719", status="active")
    db.upsert_user("other-pm", name="王五", role="pm", project="other", status="active")
    db.upsert_user("member", name="李四", role="member", project="719", status="active")


def write(case, relative, text, encoding="utf-8"):
    path = case.root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode(encoding))  # keep \n on Windows
    return path


def bind(case):
    workspace.command("admin", "/workspace bind 719 " + case.nas)


def tool_messages(messages):
    return {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m.get("role") == "tool"}
