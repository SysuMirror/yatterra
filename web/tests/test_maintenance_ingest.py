import json
import os
import tempfile
import time
import unittest
from unittest import mock

import maintenance_ingest
from maintenance_store import MaintenanceStore


class PodwatchIngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.mkdir(os.path.join(self.root, "profiles"))
        os.mkdir(os.path.join(self.root, "state"))
        self.store = MaintenanceStore(os.path.join(self.root, "maintenance.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_security_scan_is_not_ops_scope(self):
        self.assertEqual(maintenance_ingest.ingest_scan(self.store), 0)
        self.assertEqual(self.store.list_incidents(), [])

    def test_customer_service_health_is_ops_scope_but_security_is_not(self):
        self.profile({"findings": [self.finding(category="security")]}, "customer.json")
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 0)
        self.profile({"findings": [self.finding()]}, "customer.json")
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 1)
        self.assertEqual(self.store.list_incidents()[0]["resource"], "customer")

    def profile(self, doc, name="pod-a.json"):
        with open(os.path.join(self.root, "profiles", name), "w") as f:
            json.dump(doc, f)

    def finding(self, **kw):
        return {"id": "health-1", "category": "service", "severity": "critical",
                "summary": "API unavailable", **kw}

    def test_normal_stable_fingerprint_and_hash_manifest_ignored(self):
        self.profile({"findings": [self.finding()]})
        with open(os.path.join(self.root, "state", "pod-a.json"), "w") as f:
            json.dump({".env": [99, time.time(), "secret-hash"]}, f)
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 1)
        first = self.store.list_incidents()[0]
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 1)
        self.assertEqual(self.store.list_incidents()[0]["fingerprint"], first["fingerprint"])
        self.assertEqual(len(self.store.list_incidents()), 1)

    def test_corrupt_sensitive_and_oversized_files_are_ignored(self):
        self.profile({"findings": [self.finding(summary="password=hunter2"),
                                  self.finding(id=".env"), self.finding(id="deploy/.env")]})
        with open(os.path.join(self.root, "profiles", "bad.json"), "w") as f:
            f.write("{broken")
        with open(os.path.join(self.root, "profiles", "large.json"), "w") as f:
            f.write(" " * (maintenance_ingest.PODWATCH_MAX_BYTES + 1))
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 1)
        incident = self.store.list_incidents()[0]
        self.assertNotIn("hunter2", json.dumps(self.store.detail(incident["id"])))

    def test_recovery_and_disappearance_close_incident(self):
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        iid = self.store.list_incidents()[0]["id"]
        self.profile({"findings": [self.finding(status="resolved")]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "resolved")
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.profile({"findings": []})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "resolved")

    def test_truncated_remedies_never_turn_missing_finding_into_recovery(self):
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        iid = self.store.list_incidents()[0]["id"]
        self.profile({"findings": [], "remedies": [
            {"finding_id": "health-1", "status": "succeeded"}
            for _ in range(maintenance_ingest.PODWATCH_MAX_ITEMS + 1)]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "open")
        self.assertTrue(any(e["kind"] == "ingest_degraded" for e in self.store.events()))

    def test_successful_remedy_closes_but_auto_timestamp_only_suppresses(self):
        self.profile({"findings": [self.finding()], "remedies": [
            {"finding_id": "health-1", "status": "succeeded", "command": "restart api"}]})
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 1)
        self.assertEqual(self.store.list_incidents(), [])
        self.profile({"findings": [self.finding()], "remedies": [
            {"finding_id": "health-1", "status": "pending", "command": "restart api"}]})
        with open(os.path.join(self.root, "auto_exec.json"), "w") as f:
            json.dump({"pod-a|restart api": time.time()}, f)
        self.assertEqual(maintenance_ingest.ingest_podwatch(self.store, self.root), 0)
        self.assertEqual(self.store.list_incidents(), [])
    def assert_degraded(self, reason):
        events = [e for e in self.store.events(limit=500) if e["kind"] == "ingest_degraded"]
        self.assertTrue(any(e["data"]["reason"] == reason for e in events), events)

    def test_corrupt_profile_preserves_open_incident_and_reports_degraded(self):
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        iid = self.store.list_incidents()[0]["id"]
        with open(os.path.join(self.root, "profiles", "pod-a.json"), "w") as f:
            f.write("{broken")
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "open")
        self.assert_degraded("profile_scan_incomplete")
        self.assertIn("invalid_json", self.store.events(limit=500)[-1]["data"]["details"]["reasons"])

    def test_oversized_profile_preserves_open_incident_and_reports_degraded(self):
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        iid = self.store.list_incidents()[0]["id"]
        with open(os.path.join(self.root, "profiles", "pod-a.json"), "w") as f:
            f.write(" " * (maintenance_ingest.PODWATCH_MAX_BYTES + 1))
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "open")
        self.assert_degraded("profile_scan_incomplete")
        self.assertIn("too_large", self.store.events(limit=500)[-1]["data"]["details"]["reasons"])

    def test_unreadable_profile_preserves_open_incident_and_reports_degraded(self):
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        iid = self.store.list_incidents()[0]["id"]
        real_open = open

        def deny_profile(path, *args, **kwargs):
            if path == os.path.join(self.root, "profiles", "pod-a.json"):
                raise PermissionError("denied")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=deny_profile):
            maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "open")
        self.assert_degraded("profile_scan_incomplete")
        self.assertIn("unreadable", self.store.events(limit=500)[-1]["data"]["details"]["reasons"])

    def test_findings_truncation_preserves_incident(self):
        self.profile({"findings": [self.finding()]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        iid = self.store.list_incidents()[0]["id"]
        self.profile({"findings": [self.finding(id=f"other-{i}")
                                   for i in range(maintenance_ingest.PODWATCH_MAX_ITEMS + 1)]})
        maintenance_ingest.ingest_podwatch(self.store, self.root)
        self.assertEqual(self.store.get_incident(iid)["status"], "open")
        self.assert_degraded("profile_scan_incomplete")
        self.assertIn("findings_truncated", self.store.events(limit=500)[-1]["data"]["details"]["reasons"])


if __name__ == "__main__":
    unittest.main()
