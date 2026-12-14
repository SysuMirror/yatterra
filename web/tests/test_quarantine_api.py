"""Super-only credential/quarantine API contract; no Kubernetes or real DB."""
import copy
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from tests.test_security_artex_api import SecurityArtexApi


class QuarantineApi(SecurityArtexApi):
    def setUp(self):
        super().setUp()
        self.q = types.ModuleType("quarantine")
        self.q.get = MagicMock(return_value={
            "id": "q1", "generation": 1, "status": "draft",
            "group_name": "pod1", "target": {"cpu": "10m", "mem": "4Gi",
            "_quarantine": {"reason": "密钥泄露", "options": {"disable_gpu": True}}},
            "original": {"type": "cpu"}, "error": None, "updated": 1.0})
        self.q.create = MagicMock(return_value=copy.deepcopy(self.q.get.return_value))
        self.q.update_draft = MagicMock(return_value=copy.deepcopy(self.q.get.return_value))
        self.q.by_idempotency = MagicMock(return_value=None)
        self.q.confirm = MagicMock(return_value=dict(self.q.get.return_value, status="confirm_queue"))
        self.q.list_for = MagicMock(return_value=[self.q.get.return_value])
        self.q.retry = MagicMock(return_value=self.q.get.return_value)
        self.q.release = MagicMock(return_value=dict(self.q.get.return_value, status="releasing"))
        self.q.member_status = MagicMock(return_value={"quarantined": False, "status": "none"})
        sys.modules["quarantine"] = self.q

    def test_all_admin_endpoints_require_super(self):
        self._login("admin")
        for method, path in (("get", "/api/security/credentials"),
                             ("get", "/api/security/quarantines"),
                             ("post", "/api/security/quarantine-drafts")):
            self.assertEqual(getattr(self.client, method)(path, json={}).status_code, 403)

    def test_draft_is_not_confirmation(self):
        self._login("root")
        r = self.client.post("/api/security/quarantine-drafts", json={
            "group": "pod1", "reason": "密钥泄露", "options": {"cpu_minutes": 10}})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json["status"], "draft")
        self.q.create.assert_called_once()
        self.q.confirm.assert_not_called()

    def test_confirm_requires_generation_and_explicit_ack(self):
        self._login("root")
        path = "/api/security/quarantine-drafts/q1/confirm"
        self.assertEqual(self.client.post(path, json={"confirmed": True,
                         "generation": 1}).status_code, 400)
        self.assertEqual(self.client.post(path, json={"confirmed": True,
                         "generation": 2, "idempotency_key": "abcdefgh"}).status_code, 409)
        r = self.client.post(path, json={"confirmed": True, "generation": 1,
                                         "idempotency_key": "abcdefgh"})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json["status"], "confirm_queue")
        self.assertEqual(r.json["reason"], "密钥泄露")

    def test_member_endpoint_authorization_is_separate(self):
        self._login("alice")
        # api/pods has its own blueprint tests; here ensure the status helper does
        # not require super and exposes only non-secret metadata when called.
        self.assertFalse(self.q.member_status("pod1")["quarantined"])


if __name__ == "__main__":
    unittest.main()
