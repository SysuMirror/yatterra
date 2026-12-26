"""OAuth auto-provision policy tests (ARTEX finding #394).

Unknown/self-registered UniSSO and SSEMarket accounts auto-provisioned as
role=user could create pods; new accounts must default to guest, and
provisioning can be disabled entirely via YATTERRA_OAUTH_AUTO_PROVISION.

Loads api/auth.py standalone with `oauth2_login`, `users`, and `audit` stubbed
— no DB, no network, no app.py.
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENV_KEYS = ("YATTERRA_OAUTH_NEW_USER_ROLE", "YATTERRA_OAUTH_AUTO_PROVISION")


def load_auth_module():
    spec = importlib.util.spec_from_file_location(
        "auth_oauth_policy_under_test", ROOT / "api" / "auth.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_oauth2_stub():
    m = MagicMock()
    m._consume_state.return_value = {"provider": "ssemarket", "intent": "login"}
    m.request_base_url.return_value = "http://test"
    m.ssemarket_exchange_code.return_value = {"access_token": "tok"}
    m.unisso_exchange_code.return_value = {"access_token": "tok"}
    m.ssemarket_fetch_userinfo.return_value = {
        "user_id": "42", "name": "Alice", "email": "a@example.com", "avatar_url": "",
    }
    m.unisso_fetch_userinfo.return_value = {
        "sub": "77", "name": "Bob", "email": "b@example.com", "picture": "",
    }
    return m


class FakeUsers:
    """In-memory user store double (no DB)."""

    def __init__(self, records=None, identity=None):
        self.records = dict(records or {})
        self.identity = dict(identity or {})
        self.created = []
        self.bound = []

    def get_user(self, username):
        u = self.records.get(username)
        return dict(u) if u else None

    def create_user(self, username, password, role="user"):
        self.created.append((username, role))
        self.records[username] = {
            "user_id": "uid-" + username, "username": username,
            "role": role, "display_name": username,
        }
        return True, None

    def find_user_by_identity(self, provider, uid):
        return self.identity.get((provider, uid))

    def bind_identity(self, username, provider, uid, name, email, avatar):
        self.identity[(provider, uid)] = username
        self.bound.append((username, provider, uid))
        return True, None

    def sync_oauth_profile(self, username, provider, uid, name, email, avatar):
        return True

    def expanded_perms(self, user):
        role = (user or {}).get("role")
        if role == "guest":
            return ["group.view"]
        return ["group.create", "group.view"]

    @staticmethod
    def format_user_label(username, display_name=None):
        return display_name or username


class _AuthPolicyBase(unittest.TestCase):
    def setUp(self):
        # Snapshot os.environ and clear policy vars for isolated tests.
        self._env_patch = patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in ENV_KEYS:
            os.environ.pop(key, None)

        # Block real oauth2_login/users/audit imports.
        self._sys_patch = patch.dict(sys.modules)
        self._sys_patch.start()
        self.addCleanup(self._sys_patch.stop)
        self.users = FakeUsers()
        self.oauth2 = make_oauth2_stub()
        sys.modules["oauth2_login"] = self.oauth2
        sys.modules["users"] = self.users
        sys.modules["audit"] = MagicMock()
        self.auth = load_auth_module()


class OAuthProvisionHelperTests(_AuthPolicyBase):
    def test_role_defaults_to_guest(self):
        self.assertEqual(self.auth._oauth_new_user_role(), "guest")

    def test_role_env_user(self):
        os.environ["YATTERRA_OAUTH_NEW_USER_ROLE"] = "user"
        self.assertEqual(self.auth._oauth_new_user_role(), "user")

    def test_role_env_guest(self):
        os.environ["YATTERRA_OAUTH_NEW_USER_ROLE"] = "guest"
        self.assertEqual(self.auth._oauth_new_user_role(), "guest")

    def test_role_env_strips_and_lowercases(self):
        os.environ["YATTERRA_OAUTH_NEW_USER_ROLE"] = "  UsEr "
        self.assertEqual(self.auth._oauth_new_user_role(), "user")

    def test_role_invalid_values_fall_back_to_guest(self):
        for bad in ("admin", "super", "root", "User2", "garbage", "", "  "):
            with self.subTest(value=bad):
                os.environ["YATTERRA_OAUTH_NEW_USER_ROLE"] = bad
                self.assertEqual(self.auth._oauth_new_user_role(), "guest")

    def test_auto_provision_default_enabled(self):
        self.assertTrue(self.auth._oauth_auto_provision_enabled())

    def test_auto_provision_disabled_values(self):
        for val in ("0", "false", "FALSE", "off", "OFF", "no", " No "):
            with self.subTest(value=val):
                os.environ["YATTERRA_OAUTH_AUTO_PROVISION"] = val
                self.assertFalse(self.auth._oauth_auto_provision_enabled())

    def test_auto_provision_enabled_values(self):
        for val in ("1", "true", "on", "yes", "", "anything"):
            with self.subTest(value=val):
                os.environ["YATTERRA_OAUTH_AUTO_PROVISION"] = val
                self.assertTrue(self.auth._oauth_auto_provision_enabled())


class OAuthCallbackPolicyTests(_AuthPolicyBase):
    def _client(self):
        from flask import Flask
        app = Flask(__name__)
        app.secret_key = "test-secret"
        app.register_blueprint(self.auth.auth_bp)
        return app.test_client()

    def _reload_with(self, *, users=None, oauth2=None):
        if users is not None:
            self.users = users
            sys.modules["users"] = users
        if oauth2 is not None:
            self.oauth2 = oauth2
            sys.modules["oauth2_login"] = oauth2
        self.auth = load_auth_module()
        return self._client()

    def _session(self, client):
        with client.session_transaction() as sess:
            return dict(sess)

    def test_ssemarket_new_user_defaults_to_guest(self):
        client = self._client()
        resp = client.get("/api/auth/callback/ssemarket?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/console")
        self.assertEqual(self.users.created, [("sse_42", "guest")])
        sess = self._session(client)
        self.assertTrue(sess.get("logged_in"))
        self.assertEqual(sess.get("user"), "sse_42")
        self.assertEqual(sess.get("role"), "guest")

    def test_unisso_new_user_defaults_to_guest(self):
        self.oauth2._consume_state.return_value = {
            "provider": "unisso", "intent": "login"}
        client = self._client()
        resp = client.get("/api/auth/callback/unisso?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/console")
        self.assertEqual(self.users.created, [("uni_77", "guest")])
        sess = self._session(client)
        self.assertEqual(sess.get("role"), "guest")

    def test_new_user_role_env_applied(self):
        os.environ["YATTERRA_OAUTH_NEW_USER_ROLE"] = "user"
        client = self._client()
        resp = client.get("/api/auth/callback/ssemarket?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.users.created, [("sse_42", "user")])
        self.assertEqual(self._session(client).get("role"), "user")

    def test_invalid_role_env_creates_guest(self):
        os.environ["YATTERRA_OAUTH_NEW_USER_ROLE"] = "admin"
        client = self._client()
        client.get("/api/auth/callback/ssemarket?code=c&state=s")
        self.assertEqual(self.users.created, [("sse_42", "guest")])
        self.assertEqual(self._session(client).get("role"), "guest")

    def test_ssemarket_auto_provision_disabled(self):
        os.environ["YATTERRA_OAUTH_AUTO_PROVISION"] = "0"
        client = self._client()
        resp = client.get("/api/auth/callback/ssemarket?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"],
                         "/login?oauth_error=signup_disabled")
        self.assertEqual(self.users.created, [])
        self.assertEqual(self.users.bound, [])
        self.assertFalse(self._session(client).get("logged_in"))

    def test_unisso_auto_provision_disabled(self):
        os.environ["YATTERRA_OAUTH_AUTO_PROVISION"] = "false"
        self.oauth2._consume_state.return_value = {
            "provider": "unisso", "intent": "login"}
        client = self._client()
        resp = client.get("/api/auth/callback/unisso?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"],
                         "/login?oauth_error=signup_disabled")
        self.assertEqual(self.users.created, [])
        self.assertFalse(self._session(client).get("logged_in"))

    def test_existing_bound_user_keeps_role_even_when_provision_disabled(self):
        users = FakeUsers(
            records={"uni_admin": {"user_id": "u1", "username": "uni_admin",
                                   "role": "admin", "display_name": "Admin"}},
            identity={("unisso", "77"): "uni_admin"},
        )
        self.oauth2._consume_state.return_value = {
            "provider": "unisso", "intent": "login"}
        os.environ["YATTERRA_OAUTH_AUTO_PROVISION"] = "false"
        client = self._reload_with(users=users)
        resp = client.get("/api/auth/callback/unisso?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/console")
        self.assertEqual(users.created, [])
        sess = self._session(client)
        self.assertEqual(sess.get("user"), "uni_admin")
        self.assertEqual(sess.get("role"), "admin")

    def test_existing_username_keeps_role_without_provisioning(self):
        users = FakeUsers(records={
            "sse_42": {"user_id": "u2", "username": "sse_42",
                       "role": "user", "display_name": "Existing"},
        })
        os.environ["YATTERRA_OAUTH_AUTO_PROVISION"] = "off"
        client = self._reload_with(users=users)
        resp = client.get("/api/auth/callback/ssemarket?code=c&state=s")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/console")
        self.assertEqual(users.created, [])
        sess = self._session(client)
        self.assertEqual(sess.get("user"), "sse_42")
        self.assertEqual(sess.get("role"), "user")


if __name__ == "__main__":
    unittest.main()
