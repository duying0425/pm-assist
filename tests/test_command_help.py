"""Feishu command help follows the permissions at both help entry points."""

import json
import re
import unittest
from unittest.mock import AsyncMock, patch

from support import db, main, setup_world, workspace


class CommandHelpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.chat_reply = self.enterContext(patch.object(main.feishu, "send_reply", AsyncMock()))
        self.menu_reply = self.enterContext(patch.object(main.feishu, "send_reply_to_user", AsyncMock()))

    async def help_for(self, open_id):
        self.chat_reply.reset_mock()
        self.menu_reply.reset_mock()
        await main.handle_message({
            "sender": {"sender_id": {"open_id": open_id}},
            "message": {"chat_id": "chat", "chat_type": "p2p", "message_type": "text",
                        "content": json.dumps({"text": "/help"})},
        })
        await main._handle_bot_menu({
            "operator": {"operator_id": {"open_id": open_id}}, "event_key": "show_help",
        })
        self.chat_reply.assert_awaited_once()
        self.menu_reply.assert_awaited_once()
        help_text = self.chat_reply.await_args.args[1]
        self.assertEqual(help_text, self.menu_reply.await_args.args[1])
        return help_text

    async def test_help_lists_missing_commands_at_their_access_level(self):
        member = await self.help_for("member")
        self.assertIn("`/schedule list all`", member)
        self.assertIn("`/schedule show [ID]`", member)
        self.assertNotIn("`/workspace", member)
        self.assertNotIn("`/meeting", member)

        pm = await self.help_for("pm")
        self.assertIn(workspace.command("pm", "/workspace help"), pm)
        for command in ("ls", "find", "read", "status", "fields", "todo",
                        "task", "compare", "jobs", "result", "cancel"):
            self.assertIn(f"`/workspace {command} 项目", pm)
        self.assertIn("`/remind cancel [ID]`", pm)
        for command in ("list", "show", "move"):
            self.assertIn(f"`/meeting {command}", pm)
        self.assertNotIn("`/admin", pm)
        self.assertNotIn("`/workspace bind", pm)

        admin = await self.help_for("admin")
        self.assertIn(workspace.command("admin", "/workspace help"), admin)
        for command in ("bind", "unbind", "model", "exclude"):
            self.assertIn(f"`/workspace {command} 项目", admin)
        for command in ("trace", "list", "add", "update", "enable", "disable", "delete", "review run"):
            self.assertIn(f"`/admin {command}", admin)
        self.assertIn("`/admin meeting reindex`", admin)
        self.assertIn("`/admin project alias", admin)

    async def test_inactive_accounts_see_only_public_commands(self):
        db.update_user("pm", status="pending")
        db.update_user("admin", status="rejected")
        for open_id in ("unknown", "pm", "admin"):
            with self.subTest(open_id=open_id):
                help_text = await self.help_for(open_id)
                self.assertEqual(set(re.findall(r"`(/\w+)", help_text)),
                                 {"/start", "/join", "/version", "/help"})
