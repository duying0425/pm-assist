"""对话里直接入库（candidate_chat_direct）：只对 PM 本人在私聊里亲口说的新增待办生效，卡片上可撤回。"""
from intake_support import IntakeTestCase
from support import db
import agent
import candidates
import settings


def buttons(view):
    return [b["value"]["action"] for b in _walk(view) if isinstance(b, dict) and b.get("value")]


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


class DirectStoreTests(IntakeTestCase):
    PROPOSALS = [{"kind": "new_todo", "title": "周五前发测试报告"}, {"kind": "new_fact", "type": "risk", "title": "样品延期"}]

    def turn(self, who="pm", direct=True):
        return candidates.submit_turn("chat", "719", who, self.PROPOSALS, direct=direct)

    def enable(self):
        settings.update(candidates.DIRECT.key, "new_todo", "admin", project="719")

    def test_off_by_default_everything_waits_for_a_click(self):
        result = self.turn()
        self.assertEqual((result.stored, result.pending), (0, 2))
        self.assertEqual(0, db.query_todos("719")["total"])

    def test_new_todo_is_stored_and_can_be_taken_back_from_the_card(self):
        self.enable()
        result = self.turn()
        self.assertEqual((result.stored, result.pending), (1, 1))
        self.assertEqual(1, db.query_todos("719")["total"])
        self.assertIn("已入库：待办 #T", str(result.view))
        self.assertIn("candidate_undo", buttons(result.view))
        stored = next(c for c in candidates.chat_batch("chat") if c["status"] == "approved")
        reply = candidates.handle_card({"action": "candidate_undo", "id": stored["id"],
                                        "ids": [c["id"] for c in candidates.chat_batch("chat")]}, "pm")
        self.assertEqual("success", reply["toast"]["type"])
        self.assertEqual(0, db.query_todos("719")["total"])
        self.assertIn("已撤回", str(reply["card"]["data"]))

    def test_not_direct_when_not_said_in_person_or_not_this_projects_pm(self):
        self.enable()
        self.assertEqual(0, self.turn(direct=False).stored)
        self.assertEqual(0, candidates.submit_turn("chat2", "719", "other-pm", self.PROPOSALS, direct=True).stored)
        self.assertEqual(0, db.query_todos("719")["total"])

    def test_write_rule_follows_the_setting(self):
        def rule():
            ctx = agent.Ctx(user=db.get_user("pm"), role="pm", chat_type="p2p", project="719", question_id=1,
                            user_text="加个待办")
            return agent.write_rule(ctx)
        self.assertEqual(rule(), agent._WRITE_RULE)
        self.enable()
        self.assertIn("直接入库", rule())
