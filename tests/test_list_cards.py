"""待办、风险、里程碑列表卡：条数多时分页，每张都在飞书的上限以内；翻页按点按钮的人现在的权限重新查。"""
import json
import unittest
from unittest.mock import AsyncMock, patch

from support import db, main, setup_world

import actions
import bootstrap_cards
import commands
import feishu
import ledger_cards
import ops


def buttons(node) -> list[dict]:
    if isinstance(node, dict):
        return ([node] if node.get("tag") == "button" else []) + buttons(list(node.values()))
    return [b for item in node for b in buttons(item)] if isinstance(node, list) else []


def turns(card) -> dict:
    return {b["text"]["content"]: b["value"] for b in buttons(card) if b["value"]["action"] == "list_page"}


def listed(card) -> list[int]:
    return [b["value"]["id"] for b in buttons(card) if b["value"]["action"] != "list_page"]


class ListCardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup_world(self)
        self.sent = self.enterContext(patch.object(main.feishu, "send_reply_to_user", AsyncMock()))
        self.title = "核对示例接口的字段、读取方式和提交时间并形成书面结论" * 4

    def todos(self, count, project="719"):
        return [db.add_todo(self.title, project=project, owner="张三", due_date="2027-01-08", priority="high")
                for _ in range(count)]

    async def menu(self, key, who="pm"):
        self.sent.reset_mock()
        await main._handle_bot_menu({"operator": {"operator_id": {"open_id": who}}, "event_key": key})
        self.sent.assert_awaited_once()
        return self.sent.await_args.args[1]

    def assertFits(self, card):
        self.assertLessEqual(bootstrap_cards._elements(card), 200)
        self.assertLess(feishu.card_bytes(card), 30000)

    def turn(self, value, who="pm"):
        return ledger_cards.turn_page(value, who, "", None)

    async def test_menu_lists_every_todo_over_several_pages(self):
        made = self.todos(45)
        self.todos(1, project="other")
        card = await self.menu("view_todos")
        self.assertIn("进行中 45 / 共 45 条", card["header"]["title"]["content"])
        self.assertIn("第 1/3 页", card["header"]["title"]["content"])
        self.assertEqual(["下一页"], list(turns(card)))
        seen = []
        while True:
            self.assertFits(card)
            seen += listed(card)
            if "下一页" not in turns(card):
                break
            card = self.turn(turns(card)["下一页"])["card"]["data"]
        self.assertEqual(sorted(made), sorted(seen))
        back = self.turn(turns(card)["上一页"])["card"]["data"]
        self.assertIn("第 2/3 页", back["header"]["title"]["content"])
        self.assertEqual(["上一页", "下一页"], list(turns(back)))

    async def test_risks_and_milestones_page_the_same_way(self):
        for kind, key in (("risk", "view_risks"), ("milestone", "view_schedule")):
            with self.subTest(kind=kind):
                made = [db.add_fact(kind, self.title, "", project="719", owner="张三", due_date="2027-01-08")
                        for _ in range(26)]
                card = await self.menu(key)
                self.assertFits(card)
                rest = self.turn(turns(card)["下一页"])["card"]["data"]
                self.assertEqual(sorted(made), sorted(listed(card) + listed(rest)))

    async def test_short_lists_look_as_before(self):
        self.todos(feishu.LIST_PAGE)
        card = await self.menu("view_todos")
        self.assertEqual({}, turns(card))
        self.assertNotIn("页", card["header"]["title"]["content"])

    def test_filters_stay_when_turning(self):
        risk = db.add_fact("risk", "示例风险", "", project="719")
        self.todos(3)
        mine = [db.add_todo("示例", project="719", source_fact_id=risk) for _ in range(21)]
        db.update_todo(mine[0], status="done")
        card = main._handle_todo(f"/todo list risk {risk}", ops.Principal(db.get_user("pm"), "command", "p2p", "719"))
        rest = self.turn(turns(card)["下一页"])["card"]["data"]
        self.assertEqual(sorted(mine), sorted(listed(card) + listed(rest)))
        self.assertIn("进行中 20 / 共 21 条", rest["header"]["title"]["content"])

    async def test_a_page_that_no_longer_exists_shows_the_last_one(self):
        made = self.todos(21)
        value = turns(await self.menu("view_todos"))["下一页"]
        db.update_todo(made[0], status="done")
        card = self.turn(value)["card"]["data"]
        self.assertEqual(20, len(listed(card)))
        self.assertEqual({}, turns(card))

    async def test_turning_checks_who_clicks_now(self):
        self.todos(21)
        value = turns(await self.menu("view_todos"))["下一页"]
        for who in ("other-pm", "member", "nobody"):
            with self.subTest(who=who):
                answer = self.turn(value, who)
                self.assertEqual("error", answer["toast"]["type"])
                self.assertNotIn("card", answer)
        db.update_user("pm", status="inactive")
        self.assertNotIn("card", self.turn(value))
        for broken in ({**value, "list": "users"}, {**value, "page": "x"}, {"action": "list_page"}):
            self.assertNotIn("card", self.turn(broken, "admin"))

    async def test_an_admin_without_a_project_turns_through_all_projects(self):
        made = self.todos(15) + self.todos(15, project="other")
        card = await self.menu("view_todos", "admin")
        rest = self.turn(turns(card)["下一页"], "admin")["card"]["data"]
        self.assertEqual(sorted(made), sorted(listed(card) + listed(rest)))

    async def test_the_button_is_registered(self):
        self.todos(21)
        value = turns(await self.menu("view_todos"))["下一页"]
        answer = await actions.respond(actions.Click(value=value, actor="pm", message_id="om_1"))
        self.assertEqual(1, len(listed(answer["card"]["data"])))

    async def test_a_menu_click_that_fails_says_so(self):
        self.todos(1)
        self.sent.side_effect = [RuntimeError("card rejected"), "om_2"]
        with self.assertLogs(main.log, "ERROR"):
            await main._handle_bot_menu({"operator": {"operator_id": {"open_id": "pm"}}, "event_key": "view_todos"})
        self.assertEqual(main._MENU_FAILED, self.sent.await_args.args[1])

    async def command(self, answers):
        posted, answers = [], iter(answers)

        async def post(receive_id, id_type, msg_type, body, *app, check):
            posted.append((msg_type, body))
            return next(answers)

        with patch.object(main.feishu, "_post", post):
            await main._dispatch_command(commands.parse("/todo list"), "oc_1", "p2p", dict(db.get_user("pm")))
        return posted

    async def test_a_command_whose_card_is_rejected_says_so(self):
        self.todos(1)
        posted = await self.command(["", "om_2"])
        self.assertEqual("interactive", posted[0][0])
        self.assertEqual(("text", main._COMMAND_FAILED), (posted[1][0], json.loads(posted[1][1])["text"]))
        self.assertEqual(2, len(await self.command(["", ""])))      # 提示也发不出去时不再重试
        self.assertEqual(1, len(await self.command(["om_1"])))

    async def test_a_menu_the_program_does_not_know_says_so(self):
        for who in ("admin", "pm"):
            with self.subTest(who=who):
                self.assertIn("view_todo）", await self.menu("view_todo", who))


if __name__ == "__main__":
    unittest.main()
