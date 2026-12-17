"""Shared Markdown and service fixtures for the intake tests."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from support import db, main, setup_world
import config
import feishu
import intake
import views


def meeting_doc(*, channel="doubao", token="tok-1", title="719 项目周会",
                start="2026-11-28T14:00:00+08:00", project_hint="719",
                visibility="project", artifact="full", summary="确认按计划推进。",
                decisions="- 保持 12 月交付", actions="- [ ] 张三 | 2026-12-05 | 提交报告",
                transcript="[00:00:12] 张三(S1)：今天确认交付。", participants=True,
                include_summary=True, include_decisions=True, include_actions=True,
                include_transcript=True, end="null"):
    participant_yaml = (
        "participants:\n"
        "  - name: 张三\n"
        "    side: 我方\n"
        "    org: 东软睿驰\n"
        "    role: PM\n"
        "    speaker: S1\n"
    ) if participants else "participants: null\n"
    source_token = "null" if token is None else token
    chunks = [
        "---\n"
        "schema: pm-meeting/1\n"
        "source:\n"
        f"  channel: {channel}\n"
        "  producer: test/v1\n"
        f"  minute_url: https://example.feishu.cn/minutes/{token or 'from-url'}\n"
        f"  minute_token: {source_token}\n"
        "  audio_sha256: null\n"
        f"artifact: {artifact}\n"
        f"title: {title}\n"
        f"start: {start}\n"
        f"end: {end}\n"
        f"project_hint: {json.dumps(project_hint, ensure_ascii=False) if project_hint is not None else 'null'}\n"
        "category: 周会\n"
        f"visibility: {visibility}\n"
        f"{participant_yaml}"
        "---\n"
    ]
    if include_summary:
        chunks.append(f"\n## 摘要\n{summary}\n")
    if include_decisions:
        chunks.append(f"\n## 决议\n{decisions}\n")
    if include_actions:
        chunks.append(f"\n## 行动项\n{actions}\n")
    if include_transcript:
        chunks.append(f"\n## 逐字稿\n{transcript}\n")
    chunks.append("\n## 附件\n原始材料路径不变。\n")
    return "".join(chunks)


class IntakeTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.store = self.tmp / "intake"
        self.enterContext(patch.object(config, "INTAKE_STORE_DIR", str(self.store)))
        self.enterContext(patch.object(config, "INGEST_KEYS", [
            {"channel": "doubao", "uploader_open_id": "pm", "key": "secret"},
            {"channel": "feishu_minutes", "uploader_open_id": "pm", "key": "minutes-secret"},
            {"channel": "bad-role", "uploader_open_id": "member", "key": "member-key"},
        ]))
        # Receipts and sorting cards go through the outbox as Feishu DMs; a receipt is later updated in place.
        self.dm_send = self.enterContext(
            patch.object(main.feishu, "send_reply_to_user", AsyncMock(return_value="om_receipt"))
        )
        self.receipt_update = self.enterContext(
            patch.object(main.feishu, "update_message_card", AsyncMock(return_value=True))
        )
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    @staticmethod
    def shown(content):
        """What Feishu shows for an outbox content: a view is rendered, a card or text passes through."""
        return feishu.render(content) if views.is_view(content) else content

    @staticmethod
    def title(card):
        return card["header"]["title"]["content"] if isinstance(card, dict) and "header" in card else ""

    def sent(self, marker=""):
        """(recipient, shown card) for every DM whose title contains marker."""
        out = [(call.args[0], self.shown(call.args[1])) for call in self.dm_send.await_args_list]
        return [(who, card) for who, card in out if marker in self.title(card)]

    def receipts(self):
        return [card for _, card in self.sent("登记回执")]

    def sorting_cards(self):
        return [card for _, card in self.sent("待分拣")]

    def updated(self):
        """(message id, shown card) of the last in-place update."""
        message_id, content = self.receipt_update.await_args.args[:2]
        return message_id, self.shown(content)

    def receive(self, text=None, **kwargs):
        return intake.receive(
            text or meeting_doc(), channel=kwargs.pop("channel", "doubao"),
            uploader=db.get_user(kwargs.pop("uploader_open_id", "pm")), **kwargs,
        )

    def ingest(self, text=None, **kwargs):
        return self.receive(text, **kwargs).to_dict()
