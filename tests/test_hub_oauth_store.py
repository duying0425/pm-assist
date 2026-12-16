"""hub_oauth_keys / hub_oauth_store 单元测试；不依赖真实环境变量。"""
import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

fake_config = types.ModuleType("config")
fake_config.HUB_OAUTH_KEY_DIR = "unused-key-dir"
with patch.dict(sys.modules, {"config": fake_config}):
    # patch.dict 退出时会还原 sys.modules，块内导入的模块此后不在 sys.modules 里；
    # 块外只能用这两个已绑定的名字，不能再次 import（否则会加载真实 config）。
    import hub_oauth_keys
    import hub_oauth_store

KeyRing = hub_oauth_keys.KeyRing
HubOAuthStore = hub_oauth_store.HubOAuthStore

CHALLENGE = "c" * 43
CLIENT_ID = "client-a"
REDIRECT_URI = "https://r.example/cb"
RESOURCE = "https://chatlog.example.com/mcp"


class KeyRingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)
        self.ring = KeyRing(Path(self.temp.name))

    def test_first_key_generated_automatically(self):
        key = self.ring.signing_key()
        self.assertEqual(len(key.kid), 43)
        files = list(Path(self.temp.name).glob("*.pem"))
        self.assertEqual(len(files), 1)
        self.assertIn(key.kid, files[0].name)

    @unittest.skipIf(os.name == "nt", "权限位仅在 POSIX 生效")
    def test_key_file_permissions_private(self):
        self.ring.signing_key()
        directory = Path(self.temp.name)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in directory.glob("*.pem"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_jwks_after_rotate_has_both_keys_and_no_private_fields(self):
        first = self.ring.signing_key()
        old_token = self.ring.sign_access_token({"iss": "https://hub.example/hub"})
        second_kid = self.ring.rotate()
        new_token = self.ring.sign_access_token({"iss": "https://hub.example/hub"})
        self.assertNotEqual(first.kid, second_kid)
        jwks = self.ring.jwks()
        kids = {key["kid"] for key in jwks["keys"]}
        self.assertEqual(kids, {first.kid, second_kid})
        for key in jwks["keys"]:
            self.assertEqual(key["alg"], "ES256")
            self.assertEqual(key["use"], "sig")
            self.assertNotIn("d", key)
        self.assertEqual(self.ring.signing_key().kid, second_kid)
        # 旧令牌仍能用 JWKS 里的旧公钥校验，新令牌用新 kid
        self._verify(old_token, first.kid, jwks)
        self._verify(new_token, second_kid, jwks)

    def _verify(self, token: str, kid: str, jwks: dict):
        jwk = next(key for key in jwks["keys"] if key["kid"] == kid)
        public_key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk))
        claims = jwt.decode(token, public_key, algorithms=["ES256"])
        self.assertEqual(claims["iss"], "https://hub.example/hub")

    def test_sign_access_token_header_and_claims(self):
        self.ring.signing_key()
        now = int(time.time())
        claims = {"iss": "https://hub.example/hub", "sub": "ou_user",
                  "aud": RESOURCE, "scope": "chatlog:read", "iat": now,
                  "exp": now + 3600, "jti": "id-1"}
        token = self.ring.sign_access_token(claims)
        header = jwt.get_unverified_header(token)
        self.assertEqual(header["alg"], "ES256")
        self.assertEqual(header["typ"], "at+jwt")
        self.assertIn("kid", header)
        jwk = self.ring.jwks()["keys"][0]
        public_key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk))
        decoded = jwt.decode(token, public_key, algorithms=["ES256"],
                             audience=RESOURCE, issuer="https://hub.example/hub")
        self.assertEqual(decoded["sub"], "ou_user")
        self.assertEqual(decoded["scope"], "chatlog:read")

    def test_coordinates_keep_leading_zeros(self):
        while True:  # 平均约 128 次就会遇到前导零字节
            key = ec.generate_private_key(ec.SECP256R1())
            nums = key.public_key().public_numbers()
            if min(nums.x, nums.y) < 1 << 248:
                break
        jwk = hub_oauth_keys._public_jwk(key)
        self.assertEqual([len(jwk["x"]), len(jwk["y"])], [43, 43])
        jwt.PyJWK.from_dict({**jwk, "alg": "ES256"})

    def test_newest_key_signs_even_if_clock_stands_still_or_goes_back(self):
        for now in (2000.0, 2000.0, 2000.0, 1000.0):
            with patch.object(hub_oauth_keys.time, "time", return_value=now):
                self.assertEqual(self.ring.rotate(), self.ring.signing_key().kid)

    def test_rotation_by_another_process_is_picked_up(self):
        self.ring.signing_key()
        kid = KeyRing(self.ring.directory).rotate()  # 相当于命令行轮换
        self.assertEqual(self.ring.signing_key().kid, kid)

    def test_list_keys_sorted_by_age(self):
        first = self.ring.signing_key()
        second_kid = self.ring.rotate()
        keys = self.ring.list_keys()
        self.assertEqual([key.kid for key in keys], [first.kid, second_kid])


class ModuleKeyFunctionsTests(unittest.TestCase):
    """模块级函数走 config.HUB_OAUTH_KEY_DIR，可被替换。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)

    def test_module_functions_use_configured_dir(self):
        with patch.object(fake_config, "HUB_OAUTH_KEY_DIR", self.temp.name):
            key = hub_oauth_keys.signing_key()
            self.assertEqual(hub_oauth_keys.jwks()["keys"][0]["kid"], key.kid)
            new_kid = hub_oauth_keys.rotate()
            self.assertNotEqual(new_kid, key.kid)
            self.assertEqual(len(hub_oauth_keys.jwks()["keys"]), 2)

    def test_cli_rotate_and_list(self):
        with patch.object(fake_config, "HUB_OAUTH_KEY_DIR", self.temp.name):
            self.assertEqual(hub_oauth_keys.main(["hub_oauth_keys", "rotate"]), 0)
            self.assertEqual(len(list(Path(self.temp.name).glob("*.pem"))), 1)
            self.assertEqual(hub_oauth_keys.main(["hub_oauth_keys", "list"]), 0)
        self.assertEqual(hub_oauth_keys.main(["hub_oauth_keys", "bogus"]), 2)
        self.assertEqual(hub_oauth_keys.main(["hub_oauth_keys"]), 2)
        self.assertEqual(hub_oauth_keys.main(["rotate", "extra"]), 2)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)
        self.store = HubOAuthStore(Path(self.temp.name) / "oauth.sqlite3")

    def full_grant(self) -> tuple[str, str]:
        """签发授权码并换取首枚刷新令牌，返回 (family_id, refresh_token)。"""
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read",
            "ou_user")
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        assert grant is not None
        refresh_token = self.store.issue_refresh_token(grant.family_id, 3600)
        assert refresh_token is not None
        return grant.family_id, refresh_token


class ClientRecordTests(StoreTestCase):
    """动态注册客户端。"""

    def test_register_public_client(self):
        record = self.store.register_client(
            "本地测试", ["http://127.0.0.1:8765/cb"])
        self.assertTrue(record.client_id.startswith("dcr_"))
        self.assertFalse(record.has_secret)
        self.assertEqual(record.token_endpoint_auth_method, "none")
        found = self.store.get_client(record.client_id)
        self.assertEqual(found.client_name, "本地测试")
        self.assertEqual(found.redirect_uris, ["http://127.0.0.1:8765/cb"])
        self.assertIsNone(self.store.get_client("nope"))

    def test_register_confidential_client_secret_hashed(self):
        record = self.store.register_client(
            "机密客户端", ["https://claude.ai/api/oauth/callback"],
            "client_secret_post", "s3cret-value")
        self.assertTrue(record.has_secret)
        self.assertTrue(self.store.client_secret_matches(record.client_id, "s3cret-value"))
        self.assertFalse(self.store.client_secret_matches(record.client_id, "wrong"))
        self.assertFalse(self.store.client_secret_matches(record.client_id, ""))
        # 公共客户端没有 secret，恒不匹配
        public = self.store.register_client("公共", ["https://claude.ai/cb"])
        self.assertFalse(self.store.client_secret_matches(public.client_id, "s3cret-value"))

    def test_register_rejects_empty_fields(self):
        with self.assertRaises(ValueError):
            self.store.register_client("", ["https://claude.ai/cb"])
        with self.assertRaises(ValueError):
            self.store.register_client("名字", [])


class PendingRequestTests(StoreTestCase):
    """待授权请求的创建、绑定身份、CSRF 与一次性消费。"""

    def test_lifecycle(self):
        request = self.store.create_pending_request(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "st-123")
        loaded = self.store.get_pending_request(request.request_id)
        self.assertEqual(loaded.client_id, CLIENT_ID)
        self.assertEqual(loaded.client_state, "st-123")
        self.assertIsNone(loaded.open_id)
        bound = self.store.bind_identity(request.request_id, "ou_user", "张三")
        self.assertEqual(bound.open_id, "ou_user")
        self.assertEqual(bound.name, "张三")
        csrf = self.store.mint_csrf(request.request_id)
        self.assertTrue(csrf)
        # CSRF 错误不消耗请求
        self.assertIsNone(self.store.consume_pending_request(request.request_id, "bad"))
        self.assertIsNotNone(self.store.get_pending_request(request.request_id))
        consumed = self.store.consume_pending_request(request.request_id, csrf)
        self.assertEqual(consumed.open_id, "ou_user")
        self.assertEqual(consumed.client_state, "st-123")
        # 用完即作废
        self.assertIsNone(self.store.get_pending_request(request.request_id))
        self.assertIsNone(self.store.consume_pending_request(request.request_id, csrf))

    def test_unknown_request(self):
        self.assertIsNone(self.store.get_pending_request("nope"))
        self.assertIsNone(self.store.bind_identity("nope", "ou_user", "张三"))
        self.assertIsNone(self.store.mint_csrf("nope"))
        self.assertIsNone(self.store.consume_pending_request("nope", "csrf"))

    def test_expiry(self):
        request = self.store.create_pending_request(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "st",
            ttl_seconds=0.05)
        time.sleep(0.1)
        self.assertIsNone(self.store.get_pending_request(request.request_id))
        self.assertIsNone(self.store.bind_identity(request.request_id, "ou_user", "张三"))
        self.assertIsNone(self.store.mint_csrf(request.request_id))


class AuthorizationCodeTests(StoreTestCase):
    """授权码单次使用、过期、属主不符、重用吊销整族。"""

    def issue(self, ttl_seconds: float = 300.0) -> str:
        return self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read",
            "ou_user", ttl_seconds=ttl_seconds)

    def test_single_use_and_reuse_revokes_family(self):
        code = self.issue()
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        self.assertEqual(grant.client_id, CLIENT_ID)
        self.assertEqual(grant.code_challenge, CHALLENGE)
        self.assertEqual(grant.open_id, "ou_user")
        refresh_token = self.store.issue_refresh_token(grant.family_id, 3600)
        self.assertTrue(refresh_token.startswith("hrt_"))
        # 第二次使用：拒绝，并吊销整族
        self.assertIsNone(self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI))
        self.assertIsNone(
            self.store.rotate_refresh_token(refresh_token, CLIENT_ID, 3600))

    def test_expired_code_rejected(self):
        code = self.issue(ttl_seconds=0.05)
        time.sleep(0.1)
        self.assertIsNone(self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI))

    def test_wrong_client_or_redirect_rejected_without_burning(self):
        code = self.issue()
        self.assertIsNone(self.store.consume_authorization_code(code, "client-b", REDIRECT_URI))
        self.assertIsNone(self.store.consume_authorization_code(
            code, CLIENT_ID, "https://r.example/other"))
        # 属主不符的尝试不消耗授权码
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        self.assertIsNotNone(grant)

    def test_unknown_code_rejected(self):
        self.assertIsNone(self.store.consume_authorization_code("x" * 43, CLIENT_ID, REDIRECT_URI))


class RefreshTokenTests(StoreTestCase):
    """刷新令牌轮换、族吊销、scope 缩小与 resource 校验。"""

    def test_rotation_and_reuse_revokes_family(self):
        _, first = self.full_grant()
        rotation = self.store.rotate_refresh_token(first, CLIENT_ID, 3600)
        self.assertTrue(rotation.refresh_token.startswith("hrt_"))
        self.assertNotEqual(rotation.refresh_token, first)
        self.assertEqual(rotation.scope, "chatlog:read")
        second = rotation.refresh_token
        # 重用已轮换的令牌：吊销整族，新令牌也随之失效
        self.assertIsNone(self.store.rotate_refresh_token(first, CLIENT_ID, 3600))
        self.assertIsNone(self.store.rotate_refresh_token(second, CLIENT_ID, 3600))
        self.assertIsNone(self.store.find_refresh_grant(second))

    def test_reuse_with_bad_parameters_still_revokes_family(self):
        _, first = self.full_grant()
        second = self.store.rotate_refresh_token(first, CLIENT_ID, 3600).refresh_token
        self.assertIsNone(self.store.rotate_refresh_token(
            first, CLIENT_ID, 3600, scope="chatlog:admin", resource="https://other.example"))
        self.assertIsNone(self.store.rotate_refresh_token(second, CLIENT_ID, 3600))

    def test_concurrent_use_succeeds_once(self):
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "ou_user")
        stores = [HubOAuthStore(self.store.path) for _ in range(8)]  # 各有自己的进程内锁
        with ThreadPoolExecutor(8) as pool:
            grants = list(pool.map(
                lambda store: store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI), stores))
        self.assertEqual(sum(g is not None for g in grants), 1)

    def test_wrong_client_rejected(self):
        _, token = self.full_grant()
        self.assertIsNone(self.store.rotate_refresh_token(token, "client-b", 3600))
        # 原客户端仍可正常轮换
        self.assertIsNotNone(self.store.rotate_refresh_token(token, CLIENT_ID, 3600))

    def test_expired_token_rejected(self):
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "ou_user")
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        token = self.store.issue_refresh_token(grant.family_id, 0.05)
        time.sleep(0.1)
        self.assertIsNone(self.store.rotate_refresh_token(token, CLIENT_ID, 3600))

    def test_resource_mismatch_rejected(self):
        _, token = self.full_grant()
        self.assertIsNone(self.store.rotate_refresh_token(
            token, CLIENT_ID, 3600, resource="https://other.example/mcp"))
        # 不一致的尝试不消耗令牌
        self.assertIsNotNone(
            self.store.rotate_refresh_token(token, CLIENT_ID, 3600, resource=RESOURCE))

    def test_scope_can_narrow_not_widen(self):
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read chatlog:search",
            "ou_user")
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        token = self.store.issue_refresh_token(grant.family_id, 3600)
        narrowed = self.store.rotate_refresh_token(
            token, CLIENT_ID, 3600, scope="chatlog:read")
        self.assertEqual(narrowed.scope, "chatlog:read")
        # 扩大被拒，且不消耗当前令牌
        self.assertIsNone(self.store.rotate_refresh_token(
            narrowed.refresh_token, CLIENT_ID, 3600, scope="chatlog:read chatlog:admin"))
        again = self.store.rotate_refresh_token(narrowed.refresh_token, CLIENT_ID, 3600)
        self.assertEqual(again.scope, "chatlog:read")
        # 缩小后再想恢复原 scope 也算扩大
        self.assertIsNone(self.store.rotate_refresh_token(
            again.refresh_token, CLIENT_ID, 3600, scope="chatlog:read chatlog:search"))

    def test_revoke_refresh_token_family(self):
        _, token = self.full_grant()
        grant = self.store.find_refresh_grant(token)
        self.assertEqual(grant.client_id, CLIENT_ID)
        self.assertTrue(self.store.revoke_refresh_token(token))
        self.assertIsNone(self.store.rotate_refresh_token(token, CLIENT_ID, 3600))
        # 已删除的令牌再吊销返回 False
        self.assertFalse(self.store.revoke_refresh_token(token))


class CleanupTests(StoreTestCase):
    """过期行在写入时清理。"""

    def _dump_db(self) -> list[str]:
        """把整库倒出来检查；显式关闭连接，避免 Windows 锁住临时文件。"""
        values: list[str] = []
        conn = sqlite3.connect(self.store.path)
        try:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                for row in conn.execute(f"SELECT * FROM {table}"):
                    values.extend(str(value) for value in row)
        finally:
            conn.close()
        return values

    def _rows(self, table: str) -> list:
        conn = sqlite3.connect(self.store.path)
        try:
            return conn.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            conn.close()

    def test_expired_pending_request_and_code_cleaned(self):
        request = self.store.create_pending_request(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "st",
            ttl_seconds=0.05)
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "ou_user",
            ttl_seconds=0.05)
        time.sleep(0.1)
        # 任意一次写操作顺带清理
        self.store.register_client("触发清理", ["https://claude.ai/cb"])
        self.assertEqual(self._rows("pending_requests"), [])
        self.assertEqual(self._rows("auth_codes"), [])
        # 没有刷新令牌、也没有未过期授权码的族一并删除
        self.assertEqual(self._rows("token_families"), [])

    def test_expired_refresh_token_cleaned(self):
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "ou_user")
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        token = self.store.issue_refresh_token(grant.family_id, 0.05)
        time.sleep(0.1)
        self.store.register_client("触发清理", ["https://claude.ai/cb"])
        self.assertEqual(self._rows("refresh_tokens"), [])
        # 授权码尚未过期（5 分钟），族仍保留
        self.assertEqual(len(self._rows("token_families")), 1)
        self.assertIsNone(self.store.rotate_refresh_token(token, CLIENT_ID, 3600))


class SecretsHashedTests(StoreTestCase):
    """直接查库确认没有明文秘密。"""

    def test_no_plaintext_secrets_in_db(self):
        self.store.register_client(
            "机密", ["https://claude.ai/cb"], "client_secret_post", "top-secret-1234")
        request = self.store.create_pending_request(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "st")
        csrf = self.store.mint_csrf(request.request_id)
        code = self.store.issue_authorization_code(
            CLIENT_ID, REDIRECT_URI, CHALLENGE, RESOURCE, "chatlog:read", "ou_user")
        grant = self.store.consume_authorization_code(code, CLIENT_ID, REDIRECT_URI)
        refresh = self.store.issue_refresh_token(grant.family_id, 3600)
        with sqlite3.connect(self.store.path) as conn:
            joined = "\n".join(conn.iterdump())
        conn.close()
        for secret in ("top-secret-1234", csrf, code, refresh):
            self.assertNotIn(secret, joined)
            self.assertIn(HubOAuthStore._hash(secret), joined)


if __name__ == "__main__":
    unittest.main()
