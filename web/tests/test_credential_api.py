"""Credential incident API: authorization, pagination, redaction and truthfulness."""
import copy
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from tests.test_security_artex_api import SecurityArtexApi


class CredentialApi(SecurityArtexApi):
    def setUp(self):
        super().setUp()
        self.ce = types.ModuleType("credential_exposure")
        self.row = {
            "location_id": "loc1", "fingerprint": "fp1", "scope": "pod1",
            "file": "/srv/pod1/.ssh/id_rsa", "line": 1,
            "key_type": "RSAPrivateKey", "encrypted": 0, "present": 1,
            "historical": 0, "first_seen": 10, "last_seen": 20,
            "location_disposition": "open", "disposition": "open", "version": 3,
        }
        self.ce.list_locations = MagicMock(return_value=[dict(self.row)])
        self.ce.count_locations = MagicMock(return_value=41)
        self.ce.summary_locations = MagicMock(return_value={
            "total": 41, "present": 40, "missing": 1, "needs_review": 39})
        self.ce.list_coverage = MagicMock(return_value=[{
            "scan_id": "s1", "scope": "pod1", "complete": 0,
            "files_visited": 100, "files_read": 99, "skipped_files": 1,
            "truncated": 0, "detail": "one unreadable file"}])
        self.ce.location_detail = MagicMock(return_value=dict(
            self.row, events=[{"id": 1, "event_type": "observed",
                               "created_at": 20, "detail": "[REDACTED PRIVATE KEY]"}],
            same_fingerprint_locations=[], latest_coverage=[]))
        self.ce.set_disposition = MagicMock(return_value=True)
        sys.modules["credential_exposure"] = self.ce

    def _quarantine(self, status="active", safe=True, evidence=True):
        return {"id": "q1", "generation": 1, "status": status,
                "group_name": "pod1", "evidence": {
                    "exposure_ids": ["fp1"] if evidence else [],
                    "location_ids": ["loc1"] if evidence else []}}

    def test_super_only_list_detail_and_disposition(self):
        self._login("admin")
        for method, path in (("get", "/api/security/credentials"),
                             ("get", "/api/security/credentials/loc1"),
                             ("post", "/api/security/credentials/loc1/disposition")):
            self.assertEqual(getattr(self.client, method)(path, json={}).status_code, 403)

    def test_server_filters_and_pagination(self):
        self._login("root")
        with patch("quarantine.list_for", return_value=[]):
            r = self.client.get("/api/security/credentials?state=present&group=pod1&q=id_rsa&limit=20&offset=40")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["total"], 41)
        self.assertEqual(r.json["summary"]["missing"], 1)
        self.assertEqual(r.json["items"][0]["group"], "pod1")
        self.assertEqual(r.json["items"][0]["severity"], "high")
        self.assertFalse(r.json["coverage"]["latest"]["complete"])
        self.ce.list_locations.assert_called_once()
        kwargs = self.ce.list_locations.call_args.kwargs
        self.assertEqual((kwargs["present"], kwargs["scope"], kwargs["limit"], kwargs["offset"]),
                         (1, "pod1", 20, 40))
        self.assertNotIn("raw", r.json["items"][0])

    def test_historical_inventory_is_unknown_presence_not_missing(self):
        self._login("root")
        self.ce.list_locations.return_value = [dict(self.row, historical=1, present=0)]
        with patch("quarantine.list_for", return_value=[]):
            r = self.client.get("/api/security/credentials?state=needs_review")
        item = r.json["items"][0]
        self.assertEqual(item["state"], "needs_review")
        self.assertIsNone(item["missing_since"])
        self.assertEqual(self.ce.list_locations.call_args.kwargs["state"], "needs_review")

    def test_risk_distinguishes_expected_ssh_from_unexpected_location(self):
        self._login("root")
        self.ce.list_locations.return_value = [dict(self.row, file="/srv/pod1/deploy.key")]
        with patch("quarantine.list_for", return_value=[]):
            r = self.client.get("/api/security/credentials")
        self.assertEqual(r.json["items"][0]["risk"], "review")
        self.ce.list_locations.return_value = [dict(self.row, file="/mnt/sdb/groups/pod1/home/.ssh/id_rsa")]
        with patch("quarantine.list_for", return_value=[]):
            r = self.client.get("/api/security/credentials")
        self.assertEqual(r.json["items"][0]["risk"], "expected")

    def test_draft_does_not_claim_containment(self):
        self._login("root")
        with patch("quarantine.list_for", return_value=[self._quarantine("draft", False)]), \
             patch("quarantine.dto", side_effect=lambda row: {
                 "id": "q1", "status": row["status"], "group": "pod1",
                 "evidence": row["evidence"],
                 "containment": {"safe": False, "pending": False, "partial": False}}):
            r = self.client.get("/api/security/credentials")
        self.assertEqual(r.json["items"][0]["quarantine_id"], "q1")
        self.assertEqual(r.json["items"][0]["quarantine_effect"], "none")

    def test_verified_active_is_the_only_enforced_state(self):
        self._login("root")
        with patch("quarantine.list_for", return_value=[self._quarantine("active", True)]), \
             patch("quarantine.dto", side_effect=lambda row: {
                 "id": "q1", "status": row["status"], "group": "pod1",
                 "evidence": row["evidence"],
                 "containment": {"safe": True, "pending": False, "partial": False}}):
            r = self.client.get("/api/security/credentials")
        self.assertEqual(r.json["items"][0]["quarantine_effect"], "active")

    def test_detail_is_location_scoped_and_redacted(self):
        self._login("root")
        with patch("quarantine.list_for", return_value=[]):
            r = self.client.get("/api/security/credentials/loc1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["item"]["version"], 3)
        self.assertEqual(r.json["events"][0]["kind"], "observed")
        self.assertEqual(r.json["locations"], [])
        self.assertNotIn("fingerprint", r.json["events"][0])
        self.assertNotIn("-----BEGIN", r.get_data(as_text=True))

    def test_disposition_requires_reason_version_and_rotation_time(self):
        self._login("root")
        path = "/api/security/credentials/loc1/disposition"
        with patch("quarantine.list_for", return_value=[]):
            self.assertEqual(self.client.post(path, json={"disposition": "rotated",
                "reason": "revoked", "expected_version": 3}).status_code, 400)
            self.assertEqual(self.client.post(path, json={"disposition": "false_positive",
                "reason": "fixture", "expected_version": "loc1"}).status_code, 400)
            r = self.client.post(path, json={"disposition": "rotated", "reason": "revoked",
                "rotated_at": "2026-12-15T10:00:00Z", "expected_version": 3})
        self.assertEqual(r.status_code, 200)
        self.ce.set_disposition.assert_called_once()
        self.assertEqual(self.ce.set_disposition.call_args.kwargs["expected_version"], 3)
        self.assertIn("rotated_at=2026-12-15", self.ce.set_disposition.call_args.kwargs["detail"])


if __name__ == "__main__":
    unittest.main()
