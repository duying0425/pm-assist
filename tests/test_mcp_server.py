"""MCP 入口：Hub 的访问令牌 → 调用者，操作登记 → 工具，权限和审计与其他入口一致。

令牌用 Hub 自己的 KeyRing（hub_oauth_keys）签发，公钥经 JwksCache 读 KeyRing 的 JWKS，
所以签发和验证两侧的写法是一起测的。MCP 服务跑在真的 uvicorn 上，用 MCP SDK 的客户端调。
"""
import json
import socket
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import anyio
import httpx2
from fastapi import FastAPI
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

import support

import db  # noqa: E402
import hub_oauth_keys  # noqa: E402
import hub_resource  # noqa: E402
import mcp_server  # noqa: E402
import config  # noqa: E402
import file_changes  # noqa: E402
import notify  # noqa: E402
import ops  # noqa: E402
import user_keys  # noqa: E402
import workspace  # noqa: E402
import workspace_write  # noqa: E402

ISSUER = "https://hub.test/hub"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def serving(app, port):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


class Hub:
    """Hub 的签名钥匙（真的 KeyRing），给测试发令牌、给资源服务器公钥。"""

    def __init__(self, directory: Path):
        self.ring = hub_oauth_keys.KeyRing(directory)
        self.keys = hub_resource.JwksCache("unused", fetch=lambda url, timeout: json.dumps(self.ring.jwks()).encode())

    def token(self, aud, sub="pm", scope="pm.read pm.write", **extra):
        now = int(time.time())
        claims = {"iss": ISSUER, "sub": sub, "aud": aud, "scope": scope, "client_id": "test-client",
                  "iat": now, "exp": now + 600, "jti": "j", **extra}
        return self.ring.sign_access_token(claims)


class McpTests(unittest.TestCase):
    def setUp(self):
        support.setup_world(self)
        self.hub = Hub(self.tmp / "keys")
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        web = ops.Principal(db.get_user("pm"), "web")
        self.todo = ops.call("todo.add", {"title": "联调接口", "project": "719"}, web)["id"]
        ops.call("todo.add", {"title": "别的项目的待办", "project": "other"},
                 ops.Principal(db.get_user("other-pm"), "web"))
        app = mcp_server.create_app(self.url, issuer=ISSUER, keys=self.hub.keys)
        self.base = self.enterContext(serving(app, self.port))

    def session(self, token, work):
        async def go():
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
                async with Client(streamable_http_client(self.url, http_client=http)) as client:
                    return await work(client)
        return anyio.run(go)

    def tools(self, token):
        async def work(client):
            return [t.name for t in (await client.list_tools()).tools]
        return self.session(token, work)

    def call(self, token, name, args):
        async def work(client):
            return await client.call_tool(name, args)
        return self.session(token, work)

    def test_tools_come_from_the_op_registry(self):
        names = self.tools(self.hub.token(self.url))
        self.assertIn("todo_query", names)
        self.assertIn("todo_update", names)
        self.assertIn("fact_query", names)
        self.assertNotIn("fact_delete", names)            # 只给管理员（op.allow）
        self.assertNotIn("conversation_list", names)      # 没和机器人私聊过
        for admin_tool in ("chatlog_groups", "chatlog_link", "chatlog_unlink", "chatlog_close"):
            self.assertNotIn(admin_tool, names)           # model=False：登记群、开放范围这类不给模型

    def test_model_false_ops_are_not_callable_even_with_write_scope(self):
        self.assertIn("chatlog.link", ops.registry())    # 登记了，但 model=False，只给后台
        token = self.hub.token(self.url)                  # pm.read + pm.write
        result = self.call(token, "chatlog_link", {"project": "719", "chat_id": "oc_x"})
        self.assertTrue(result.is_error)
        self.assertIn("没有工具", result.content[0].text)
        with db.get_conn() as conn:
            self.assertEqual(0, conn.execute("SELECT COUNT(*) FROM op_log WHERE op LIKE 'chatlog%'").fetchone()[0])

    def test_read_scope_hides_writes(self):
        read = self.hub.token(self.url, scope="pm.read")
        names = self.tools(read)
        self.assertIn("todo_query", names)
        self.assertNotIn("todo_update", names)
        self.assertIn("todo_update", self.tools(self.hub.token(self.url)))   # 有 pm.write 才看到写工具
        result = self.call(read, "todo_update", {"id": self.todo, "status": "done"})
        self.assertTrue(result.is_error)
        self.assertEqual("open", db.get_todo(self.todo)["status"])

    def test_query_uses_the_callers_projects(self):
        result = self.call(self.hub.token(self.url), "todo_query", {"scope": "all"})
        self.assertFalse(result.is_error)
        titles = [item["title"] for item in result.structured_content["items"]]
        self.assertEqual(["联调接口"], titles)
        denied = self.call(self.hub.token(self.url), "todo_query", {"project": "other"})
        self.assertTrue(denied.is_error)
        self.assertIn("无权访问项目", denied.content[0].text)

    def test_write_goes_through_ops_and_is_audited(self):
        result = self.call(self.hub.token(self.url), "todo_update", {"id": f"T{self.todo}", "status": "done"})
        self.assertFalse(result.is_error, result.content[0].text)
        self.assertEqual("done", db.get_todo(self.todo)["status"])
        with db.get_conn() as conn:
            row = conn.execute("SELECT op, via, actor FROM op_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(("todo.update", "mcp", "pm"), tuple(row))

    @unittest.skipUnless(sys.platform.startswith("linux"), "写入只在 Linux 上可用")
    def test_workspace_files_read_and_write(self):
        support.write(self, "方案.md", "用 NFS 共享\n")
        support.bind(self)
        read, full = self.hub.token(self.url, scope="pm.read"), self.hub.token(self.url)
        writes = {"file_write", "file_edit", "file_delete", "file_restore"}
        self.assertLessEqual({"file_list", "file_find", "file_search", "file_read", "file_history"}, set(self.tools(read)))
        self.assertFalse(writes & set(self.tools(full)))              # 项目没打开写入：不列出
        self.enterContext(patch.object(workspace_write, "WRITE_ROOT", self.tmp))
        self.enterContext(patch.object(workspace, "mounts", lambda: iter([(str(self.root), ["rw"])])))
        workspace.command("admin", "/workspace write 719 direct")
        self.assertFalse(writes & set(self.tools(read)))              # 只读授权看不到写工具
        self.assertLessEqual(writes, set(self.tools(full)))
        self.assertFalse({"file_approve", "file_reject"} & set(self.tools(full)))
        page = self.call(full, "file_read", {"path": "方案.md"}).structured_content
        done = self.call(full, "file_edit", {"path": "方案.md", "version": page["version"],
                                             "edits": [{"before": "NFS", "after": "SMB"}]})
        self.assertFalse(done.is_error, done.content[0].text)
        self.assertEqual("用 SMB 共享\n", (self.root / "方案.md").read_text(encoding="utf-8"))
        long = "一行正文\n" * 60000                                    # 约 0.8 MB，远超其他参数的 4000 字上限
        done = self.call(full, "file_write", {"path": "长文.md", "content": long})
        self.assertFalse(done.is_error, done.content[0].text)
        self.assertEqual(long, (self.root / "长文.md").read_text(encoding="utf-8"))
        self.assertTrue(self.call(read, "file_write", {"path": "x.md", "content": "x"}).is_error)

    @unittest.skipUnless(sys.platform.startswith("linux"), "写入只在 Linux 上可用")
    def test_workspace_confirm_flow_via_mcp(self):
        support.write(self, "方案.md", "用 NFS 共享\n")
        support.bind(self)
        self.enterContext(patch.object(workspace_write, "WRITE_ROOT", self.tmp))
        self.enterContext(patch.object(workspace, "mounts", lambda: iter([(str(self.root), ["rw"])])))
        self.enterContext(patch.dict(notify.CHANNELS, {"feishu": AsyncMock(return_value="om_1")}))
        workspace.command("admin", "/workspace write 719 confirm")
        full = self.hub.token(self.url)
        page = self.call(full, "file_read", {"path": "方案.md"}).structured_content
        pending = self.call(full, "file_edit", {"path": "方案.md", "version": page["version"],
                                                "edits": [{"before": "NFS", "after": "SMB"}]})
        self.assertFalse(pending.is_error, pending.content[0].text)
        self.assertEqual("pending", pending.structured_content["status"])
        self.assertEqual("用 NFS 共享\n", (self.root / "方案.md").read_text(encoding="utf-8"))
        cid = int(pending.structured_content["id"][1:])
        file_changes.handle_card({"action": "file_change_approve", "id": cid}, "pm")
        done = self.call(full, "file_history", {"id": cid}).structured_content
        self.assertEqual("applied", done["status"])
        self.assertEqual("用 SMB 共享\n", (self.root / "方案.md").read_text(encoding="utf-8"))

    def test_admin_acts_as_pm_of_own_projects(self):
        other_nas = "/volume2/工作资料/other"
        (self.tmp / other_nas[1:]).mkdir(parents=True)
        (self.tmp / other_nas[1:] / "机密.md").write_text("秘密", encoding="utf-8")
        workspace.CATALOG.write_text(json.dumps({self.nas: [], other_nas: []}), encoding="utf-8")
        support.write(self, "方案.md", "719 方案\n")
        support.bind(self)
        workspace.command("admin", f"/workspace bind other {other_nas}")
        # 未绑定项目的管理员经 MCP 不能查任何项目
        unbound_token = self.hub.token(self.url, sub="admin")
        self.assertNotIn("fact_delete", self.tools(unbound_token))
        self.assertTrue(self.call(unbound_token, "todo_query", {"scope": "all"}).is_error)
        self.assertTrue(self.call(unbound_token, "file_list", {"project": "other"}).is_error)
        # 绑定到 719 后，仅限本人项目 719，不能越权访问 other 的台账或文件
        db.update_user("admin", project="719")
        admin_token = self.hub.token(self.url, sub="admin")
        self.assertNotIn("fact_delete", self.tools(admin_token))
        todos = self.call(admin_token, "todo_query", {"scope": "all"})
        self.assertFalse(todos.is_error, todos.content[0].text)
        self.assertEqual(["联调接口"], [i["title"] for i in todos.structured_content["items"]])
        self.assertTrue(self.call(admin_token, "todo_query", {"project": "other"}).is_error)
        self.assertFalse(self.call(admin_token, "file_list", {}).is_error)
        self.assertTrue(self.call(admin_token, "file_list", {"project": "other"}).is_error)

    def test_member_sees_member_view(self):
        names = self.tools(self.hub.token(self.url, sub="member"))
        self.assertIn("fact_query", names)
        self.assertNotIn("todo_add", names)               # 成员不能建待办（op.allow=staff）

    def test_unknown_or_inactive_account_gets_a_clear_error(self):
        db.update_user("member", status="pending")
        result = self.call(self.hub.token(self.url, sub="member"), "todo_query", {})
        self.assertTrue(result.is_error)
        self.assertIn("还没有在 PM 助理里启用", result.content[0].text)

    def test_private_chat_opens_the_archive_tools(self):
        db.record_user_chat("pm", "oc_private", "p2p")
        names = self.tools(self.hub.token(self.url))
        self.assertIn("conversation_search", names)

    def test_bad_tokens_get_401_with_resource_metadata(self):
        attacker = hub_oauth_keys.KeyRing(self.tmp / "attacker")
        now = int(time.time())
        bad = {
            "wrong aud": self.hub.token("https://other.example/mcp"),
            "wrong iss": self.hub.token(self.url, iss="https://evil.example"),
            "expired": self.hub.token(self.url, exp=now - 100, iat=now - 700),
            "unknown key": attacker.sign_access_token({"iss": ISSUER, "sub": "pm", "aud": self.url,
                                                       "scope": "pm.read", "iat": now, "exp": now + 600}),
            "no read scope": self.hub.token(self.url, scope="pm.write"),
        }
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        for label, token in bad.items():
            with self.subTest(label):
                response = httpx2.post(self.url, json=init, headers={
                    "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
                self.assertIn(response.status_code, (401, 403))
                self.assertIn("resource_metadata", response.headers.get("www-authenticate", ""))

    def test_protected_resource_metadata_names_the_hub(self):
        response = httpx2.get(f"{self.base}/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(200, response.status_code)
        data = response.json()
        self.assertEqual(self.url, data["resource"])
        self.assertEqual([ISSUER], [u.rstrip("/") for u in data["authorization_servers"]])
        self.assertEqual(["pm.read", "pm.write"], data["scopes_supported"])   # 声明读写，claude.ai 才会申请 pm.write


class PersonalKeyTests(unittest.TestCase):
    """个人密钥调 MCP：用途「MCP 只读」「MCP 读写」换成 pm.read / pm.write，之后与 OAuth 一样。"""

    session, tools, call = McpTests.session, McpTests.tools, McpTests.call

    def setUp(self):
        support.setup_world(self)
        self.hub = Hub(self.tmp / "keys")
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.enterContext(patch.object(config, "MCP_PUBLIC_URL", self.url))
        self.enterContext(patch.object(config, "INGEST_KEYS", []))
        self.enterContext(patch("background.spawn"))
        self.todo = ops.call("todo.add", {"title": "联调接口", "project": "719"},
                             ops.Principal(db.get_user("pm"), "web"))["id"]
        app = mcp_server.create_app(self.url, issuer=ISSUER, keys=self.hub.keys)
        self.base = self.enterContext(serving(app, self.port))

    def key(self, *scopes, who="pm"):
        return ops.call("key.create", {"scopes": list(scopes)}, ops.Principal(db.get_user(who), "web"))

    def status(self, token):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
        return httpx2.post(self.url, json=init, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}).status_code

    def test_read_key_sees_queries_only(self):
        made = self.key("mcp.read")
        names = self.tools(made["key"])
        self.assertIn("todo_query", names)
        self.assertNotIn("todo_update", names)
        result = self.call(made["key"], "todo_update", {"id": self.todo, "status": "done"})
        self.assertTrue(result.is_error)
        self.assertEqual("open", db.get_todo(self.todo)["status"])
        row = db.get_user_key_by_id(made["id"])
        self.assertEqual(("mcp.read", "127.0.0.1"), (row["last_used_scope"], row["last_used_from"]))

    def test_write_key_writes_as_its_owner_and_is_audited(self):
        made = self.key("mcp.write")
        result = self.call(made["key"], "todo_update", {"id": f"T{self.todo}", "status": "done"})
        self.assertFalse(result.is_error, result.content[0].text)
        self.assertEqual("done", db.get_todo(self.todo)["status"])
        with db.get_conn() as conn:
            row = conn.execute("SELECT op, via, actor FROM op_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(("todo.update", "mcp", "pm"), tuple(row))
        self.assertIn("key_list", self.tools(made["key"]))
        self.assertNotIn("key_create", self.tools(made["key"]))      # 密钥管不了密钥

    def test_member_key_gets_member_view(self):
        names = self.tools(self.key("mcp.read", who="member")["key"])
        self.assertIn("fact_query", names)
        self.assertNotIn("todo_add", names)

    def test_refused_keys_get_401(self):
        ingest_only = self.key("ingest")["key"]
        revoked = self.key("mcp.write")
        ops.call("key.revoke", {"id": revoked["ref"]}, ops.Principal(db.get_user("pm"), "web"))
        for label, token in {"ingest only": ingest_only, "revoked": revoked["key"],
                             "unknown": "pk_" + "x" * 43}.items():
            with self.subTest(label):
                self.assertEqual(401, self.status(token))

    def test_owner_deactivated_after_issue_is_refused(self):
        made = self.key("mcp.read", who="member")
        db.update_user("member", status="inactive")
        self.assertEqual(401, self.status(made["key"]))

    def test_key_scopes_hidden_when_mcp_is_off(self):
        with patch.object(config, "MCP_PUBLIC_URL", ""):
            names = [s.name for s in user_keys.scopes_for(db.get_user("pm"))]
        self.assertNotIn("mcp.read", names)
        self.assertIn("mcp.read", [s.name for s in user_keys.scopes_for(db.get_user("pm"))])


class InstallTests(unittest.TestCase):
    """挂到业务进程的 FastAPI 上：只加两条路由，其余路由照旧。"""

    def setUp(self):
        support.setup_world(self)
        self.hub = Hub(self.tmp / "keys")
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def test_not_configured_adds_nothing(self):
        app = FastAPI()
        with patch.object(mcp_server.config, "MCP_PUBLIC_URL", ""):
            self.assertIsNone(mcp_server.install(app))
        self.assertFalse(any(getattr(r, "path", "") == "/mcp" for r in app.router.routes))

    def test_installed_next_to_other_routes(self):
        app = FastAPI(lifespan=lambda a: mcp_server.running(inner))

        @app.get("/ping")
        def ping():
            return {"ok": True}

        real = mcp_server.create_app
        with patch.object(mcp_server.config, "MCP_PUBLIC_URL", self.url), \
                patch.object(mcp_server.config, "MCP_OAUTH_ISSUER", ISSUER), \
                patch.object(mcp_server, "create_app",
                             lambda *a, **k: real(*a, **{**k, "keys": self.hub.keys})):
            inner = mcp_server.install(app)
        with serving(app, self.port) as base:
            self.assertEqual({"ok": True}, httpx2.get(f"{base}/ping").json())
            self.assertEqual(200, httpx2.get(f"{base}/.well-known/oauth-protected-resource/mcp").status_code)

            async def go():
                headers = {"Authorization": f"Bearer {self.hub.token(self.url)}"}
                async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
                    async with Client(streamable_http_client(self.url, http_client=http)) as client:
                        return await client.call_tool("todo_query", {})
            result = anyio.run(go)
        self.assertFalse(result.is_error, result.content[0].text)


class HubResourceTests(unittest.TestCase):
    """hub_resource：只认 Hub 签的 at+jwt，公钥缓存不被乱写的 kid 打穿。"""

    def setUp(self):
        self.tmp = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        self.hub = Hub(self.tmp / "keys")
        self.verifier = hub_resource.HubTokenVerifier(issuer=ISSUER, audience="https://pm.test/mcp", keys=self.hub.keys)

    def test_accepts_hub_token(self):
        found = self.verifier.verify(self.hub.token("https://pm.test/mcp", scope="pm.read"))
        self.assertEqual(("pm", frozenset({"pm.read"}), "test-client"), (found.open_id, found.scopes, found.client_id))

    def test_rejects_other_token_types_and_alg_none(self):
        import base64
        import jwt
        key = self.hub.ring.signing_key()
        now = int(time.time())
        claims = {"iss": ISSUER, "sub": "pm", "aud": "https://pm.test/mcp", "scope": "pm.read", "iat": now, "exp": now + 60}
        id_token = jwt.encode(claims, key.private_key, algorithm="ES256", headers={"kid": key.kid, "typ": "JWT"})

        def part(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
        unsigned = f"{part({'alg': 'none', 'kid': key.kid, 'typ': 'at+jwt'})}.{part(claims)}."
        for token in (id_token, unsigned, "not-a-token"):
            with self.subTest(token=token[:20]), self.assertRaises(hub_resource.Rejected):
                self.verifier.verify(token)

    def test_unknown_kid_refetch_is_rate_limited(self):
        calls = []
        clock = [0.0]

        def fetch(url, timeout):
            calls.append(clock[0])
            return json.dumps(self.hub.ring.jwks()).encode()
        cache = hub_resource.JwksCache("u", fetch=fetch, clock=lambda: clock[0], lifespan=300, min_refresh=60)
        verifier = hub_resource.HubTokenVerifier(issuer=ISSUER, audience="a", keys=cache)
        verifier.verify(self.hub.token("a"))
        self.hub.ring.rotate()                       # 新钥匙签的令牌：kid 不认识
        clock[0] = 10
        with self.assertRaises(hub_resource.Rejected):
            verifier.verify(self.hub.token("a"))     # 60 秒内不重取
        clock[0] = 70
        verifier.verify(self.hub.token("a"))         # 过了 60 秒，重取后认得
        self.assertEqual([0.0, 70], calls)


if __name__ == "__main__":
    unittest.main()
