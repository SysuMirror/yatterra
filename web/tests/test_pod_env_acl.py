"""GET /api/pods/<name>/env follows pod access.

super/admin are owners of every pod and must see env. A user who is not on the
pod and is not super/admin stays forbidden.
"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api.pods as pods_api


SECRET_POD = {
    "owners": ["admin"],
    "members": ["sse_806"],
    "env": {"JWT_SECRET": "s3cret-value", "PORT": "8080"},
}


class PodEnvRouteTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(pods_api.pods_bp)
        self.client = app.test_client()
        # api.pods binds ``groups`` at import time; later test modules swap
        # sys.modules['groups'] for doubles (and pop it), so patching by name
        # can hit a different module object than the route actually uses.
        # Patch the bound object and pin it in sys.modules for call-time
        # imports (api._auth.require_pod does ``import groups`` lazily).
        prev_groups = sys.modules.get("groups")
        sys.modules["groups"] = pods_api.groups
        def _restore():
            if prev_groups is None:
                sys.modules.pop("groups", None)
            else:
                sys.modules["groups"] = prev_groups
        self.addCleanup(_restore)
        self.patches = [
            mock.patch.object(pods_api.groups, "load_state",
                              return_value={"groups": {"develop-dev": SECRET_POD}}),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _login(self, user):
        with mock.patch("users.get_user", return_value=user):
            with self.client.session_transaction() as sess:
                sess["logged_in"] = True
                sess["user"] = user["username"]
                sess["_login_at"] = time.time()
            return mock.patch("users.get_user", return_value=user)

    def test_super_not_on_the_pod_still_sees_values(self):
        user = {"username": "mony", "role": "super", "status": "active"}
        with self._login(user):
            resp = self.client.get("/api/pods/develop-dev/env")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["env"]["JWT_SECRET"], "s3cret-value")

    def test_explicit_owner_gets_values(self):
        user = {"username": "admin", "role": "admin", "status": "active"}
        with self._login(user):
            resp = self.client.get("/api/pods/develop-dev/env")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["env"]["JWT_SECRET"], "s3cret-value")

    def test_unrelated_user_is_forbidden_and_body_has_no_secret(self):
        user = {"username": "sse_1", "role": "user", "status": "active"}
        with self._login(user):
            resp = self.client.get("/api/pods/develop-dev/env")
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn(b"s3cret-value", resp.data)


if __name__ == "__main__":
    unittest.main()
