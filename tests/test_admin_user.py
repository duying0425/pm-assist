"""/admin user 子命令按姓名或 open_id 指定用户。"""
from unittest.mock import AsyncMock, patch

from intake_support import IntakeTestCase
from support import db, main


class AdminUserByNameTests(IntakeTestCase):
    def test_remove_by_full_name(self):
        reply = main._handle_admin_user(["remove", "李四"])
        self.assertIn("已删除用户 李四", reply)
        self.assertIn("member", reply)
        self.assertIsNone(db.get_user("member"))

    def test_remove_by_open_id_still_works(self):
        self.assertIn("已删除用户 王五", main._handle_admin_user(["remove", "other-pm"]))
        self.assertIsNone(db.get_user("other-pm"))

    def test_name_with_spaces(self):
        db.upsert_user("en", name="Tom Lee", role="member", project="719", status="active")
        self.assertIn("已删除用户 Tom Lee", main._handle_admin_user(["remove", "Tom", "Lee"]))
        self.assertIsNone(db.get_user("en"))

    def test_duplicate_names_refuse_and_list_open_ids(self):
        db.upsert_user("member-2", name="李四", role="member", project="other", status="active")
        reply = main._handle_admin_user(["remove", "李四"])
        self.assertIn("2 个叫「李四」", reply)
        self.assertIn("member-2", reply)
        self.assertIsNotNone(db.get_user("member"))
        self.assertIsNotNone(db.get_user("member-2"))

    def test_partial_name_only_suggests(self):
        reply = main._handle_admin_user(["remove", "李"])
        self.assertIn("你要找的是不是", reply)
        self.assertIn("李四", reply)
        self.assertIsNotNone(db.get_user("member"))
        self.assertIn("找不到用户：赵六", main._handle_admin_user(["remove", "赵六"]))

    def test_other_subcommands_accept_names(self):
        self.assertIn("李四 的角色改为 pm", main._handle_admin_user(["role", "李四", "pm"]))
        self.assertEqual("pm", db.get_user("member")["role"])
        self.assertIn("项目绑定改为「other」", main._handle_admin_user(["project", "李四", "other"]))
        self.assertIn("719", main._handle_admin_user(["addproject", "李四", "719"]))
        self.assertIn("719", db.get_user_projects("member"))

    async def test_approve_by_name(self):
        db.upsert_user("new", name="新人", role="member", project="719", status="pending")
        with patch.object(main.feishu, "send_reply_to_user", AsyncMock()):
            reply = await main._handle_admin_user_approve_reject("/admin user approve 新人")
        self.assertIn("已批准 新人", reply)
        self.assertEqual("active", db.get_user("new")["status"])

    def test_list_shows_full_open_id(self):
        open_id = "ou_0123456789abcdef0123456789abcdef"
        db.upsert_user(open_id, name="长ID", role="member", project="719", status="active")
        reply = main._handle_admin_user(["list"])
        self.assertIn(f"长ID [项目成员/719]  {open_id}  加入:", reply)
        self.assertNotIn("…", reply)
