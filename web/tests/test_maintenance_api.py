import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

import api.maintenance as maintenance_api
from maintenance_store import MaintenanceStore


class MaintenanceApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(self.tmp.name + "/maintenance.db")
        self.iid = self.store.ingest(source="test", source_key="1", fingerprint="f", category="pod", resource="g", summary="failed")
        self.patch_store = patch.object(maintenance_api, "_STORE", self.store)
        self.patch_store.start()
        self.app = Flask(__name__)
        self.app.secret_key = "test"
        self.app.register_blueprint(maintenance_api.maintenance_bp)
        self.client = self.app.test_client()

    def tearDown(self):
        self.patch_store.stop()
        self.tmp.cleanup()

    def test_anonymous_denied(self):
        self.assertEqual(self.client.get("/api/maintenance/overview").status_code, 401)
        self.assertEqual(self.client.get("/api/maintenance/events/stream").status_code, 401)

    @patch("users.has_perm", return_value=False)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_missing_permission_denied(self, _user, _perm):
        with self.client.session_transaction() as session:
            session["logged_in"] = True; session["user"] = "tester"
        self.assertEqual(self.client.get("/api/maintenance/overview").status_code, 403)

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_queue_and_stream(self, _user, _perm):
        with self.client.session_transaction() as session:
            session["logged_in"] = True; session["user"] = "tester"
        response = self.client.post(f"/api/maintenance/incidents/{self.iid}/investigate")
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json["run_id"])
        stream = self.client.get("/api/maintenance/events/stream")
        self.assertEqual(stream.mimetype, "text/event-stream")
        chunks = stream.response
        first = b""
        for chunk in chunks:
            first += chunk
            if b"run_queued" in first:
                break
        self.assertIn(b"run_queued", first)
        stream.close()

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_auto_mode_requires_environment(self, _user, _perm):
        with self.client.session_transaction() as session:
            session["logged_in"] = True; session["user"] = "tester"
        with patch.dict("os.environ", {"YATTERRA_MAINTENANCE_ENABLED": "0"}), patch("api.maintenance.maintenance_enabled", return_value=False):
            self.assertEqual(self.client.post("/api/maintenance/control", json={"mode": "auto"}).status_code, 409)

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_auto_mode_accepts_fresh_daemon_heartbeat(self, _user, _perm):
        with self.client.session_transaction() as session:
            session["logged_in"] = True; session["user"] = "tester"
        with patch.dict("os.environ", {"YATTERRA_MAINTENANCE_ENABLED": "0"}), patch("api.maintenance.maintenance_enabled", return_value=True):
            self.assertEqual(self.client.post("/api/maintenance/control", json={"mode": "auto"}).status_code, 200)

    @patch("api.maintenance.request_investigation", side_effect=RuntimeError("queue failed"))
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_failed_queue_releases_incident_lease(self, _user, _perm, _queue):
        with self.client.session_transaction() as session:
            session["logged_in"] = True; session["user"] = "tester"
        self.store.set_control("mode", "observe")
        response = self.client.post(f"/api/maintenance/incidents/{self.iid}/investigate")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.store.get_incident(self.iid)["lease_until"], 0)
    def login(self, role="admin"):
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["user"] = "tester"
        return role

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "user"})
    def test_patch_prepare_disabled_and_no_permission(self, _user, _perm):
        self.login("user")
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("YATTERRA_MAINTENANCE_PATCH_PREPARE", None)
            self.assertEqual(self.client.post("/api/maintenance/patches/prepare", json={}).status_code, 403)
            os.environ["YATTERRA_MAINTENANCE_PATCH_PREPARE"] = "1"
            self.assertEqual(self.client.post("/api/maintenance/patches/prepare", json={}).status_code, 403)

    @patch("audit.record")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_patch_prepare_never_writes_production(self, _user, _perm, _audit):
        self.login()
        root = self.tmp.name
        target = os.path.join(root, "sample.py")
        original = b"x = 1\n"
        with open(target, "wb") as f:
            f.write(original)
        data = {"artifact_id": "a1", "path": "sample.py",
                "base_hash": hashlib.sha256(original).hexdigest(), "content": "x = 2\n"}
        with patch.dict("os.environ", {"YATTERRA_MAINTENANCE_PATCH_PREPARE": "1",
                                       "YATTERRA_MAINTENANCE_PATCH_ROOT": root}):
            response = self.client.post("/api/maintenance/patches/prepare", json=data)
            self.assertEqual(response.status_code, 201)
            with open(target, "rb") as f:
                self.assertEqual(f.read(), original)
            self.assertTrue(os.path.exists(os.path.join(root, ".maintenance-patches", "a1.json")))
            self.assertTrue(any(call.args[0] == "maintenance_patch_prepare" for call in _audit.call_args_list))
            bad = dict(data, content="not valid python !!!")
            response = self.client.post("/api/maintenance/patches/prepare", json=bad)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("not valid", response.get_data(as_text=True))
            self.assertTrue(any(call.args[0] == "maintenance_patch_prepare_failed" for call in _audit.call_args_list))

    @patch("maintenance_actions.trusted_uids_from_env", return_value=())
    @patch("maintenance_actions.PatchService")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_patch_prepare_uses_shared_default_root(self, _user, _perm, service_cls, _uids):
        self.login()
        service_cls.return_value.prepare.return_value = type("Prepared", (), {"artifact_id": "a1", "new_hash": "new", "path": "sample.py"})()
        with patch.dict("os.environ", {"YATTERRA_MAINTENANCE_PATCH_PREPARE": "1"}, clear=True):
            response = self.client.post("/api/maintenance/patches/prepare", json={
                "artifact_id": "a1", "path": "sample.py", "base_hash": "old", "content": "x = 1\n"})
        self.assertEqual(response.status_code, 201)
        service_cls.assert_called_once_with("/opt/yatterra/web", allowed_roots=["/opt/yatterra/web"], trusted_uids=())

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_invalid_numeric_parameters_are_400(self, _user, _perm):
        self.login()
        for url in ("/api/maintenance/incidents?limit=no", "/api/maintenance/incidents?offset=-1",
                    "/api/maintenance/runs?limit=501", "/api/maintenance/events/stream?after=no"):
            self.assertEqual(self.client.get(url).status_code, 400, url)
        for seconds in ("bad", 1, True, 604801):
            self.assertEqual(self.client.post(f"/api/maintenance/incidents/{self.iid}/suppress", json={"seconds": seconds}).status_code, 400)

    @patch("api.maintenance.request_investigation")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_resolved_resolve_conflict(self, _user, _perm, _request):
        self.login()
        self.store.update_incident(self.iid, 1, status="resolved")
        response = self.client.post(f"/api/maintenance/incidents/{self.iid}/resolve", json={"reason": "done"})
        self.assertEqual(response.status_code, 409)
        _request.assert_not_called()

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_busy_and_resolved_suppress_conflict(self, _user, _perm):
        self.login()
        for status in ("executing", "verifying", "resolved"):
            self.store.update_incident(self.iid, self.store.get_incident(self.iid)["version"], status=status)
            response = self.client.post(f"/api/maintenance/incidents/{self.iid}/suppress", json={"seconds": 60})
            self.assertEqual(response.status_code, 409, status)

    @patch("audit.record")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_activate_projection_failure_rolls_back(self, _user, _perm, audit_mock):
        self.login()
        good = {"runner": "pod", "tools": [], "system_prompt": "safe", "mcp": {}}
        rev, _ = self.store.save_harness_revision("h", good)
        with patch("api.maintenance.agent_conf.save_harness", side_effect=OSError("secret content")):
            response = self.client.post("/api/maintenance/harnesses/h/activate", json={"revision": rev})
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret content", response.get_data(as_text=True))
        self.assertIsNone(maintenance_api._active("h"))
        self.assertTrue(any(call.args[0] == "maintenance_harness_activate_failed" for call in audit_mock.call_args_list))

    @patch("audit.record")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_activate_double_failure_restores_old_active(self, _user, _perm, audit_mock):
        self.login()
        good = {"runner": "pod", "tools": [], "system_prompt": "safe", "mcp": {}}
        old_rev, _ = self.store.save_harness_revision("h", good)
        new_rev, _ = self.store.save_harness_revision("h", dict(good, system_prompt="new"))
        self.store.activate_harness("h", old_rev)
        original_activate = self.store.activate_harness
        calls = []

        def fail_first_restore(name, revision):
            calls.append(revision)
            if len(calls) == 1:
                raise OSError("projection rollback failed")
            return original_activate(name, revision)

        with patch("api.maintenance.agent_conf.save_harness", side_effect=OSError("activation failed")), \
                patch.object(self.store, "activate_harness", side_effect=fail_first_restore):
            response = self.client.post("/api/maintenance/harnesses/h/activate", json={"revision": new_rev})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("projection rollback failed", response.get_data(as_text=True))
        self.assertEqual(maintenance_api._active("h")["revision"], old_rev)
        self.assertEqual(calls, [old_rev, old_rev])
        self.assertTrue(any(call.args[0] == "harness_projection_diverged" for call in audit_mock.call_args_list))

    @patch("audit.record")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_activate_double_failure_without_previous_clears_active(self, _user, _perm, audit_mock):
        self.login()
        good = {"runner": "pod", "tools": [], "system_prompt": "safe", "mcp": {}}
        rev, _ = self.store.save_harness_revision("h", good)
        original_restore = maintenance_api._restore_active_record
        def fail_store_once(name, previous):
            if restore.call_count == 1:
                raise OSError("store rollback failed")
            return original_restore(name, previous)

        with patch("api.maintenance.agent_conf.save_harness", side_effect=OSError("activation failed")), \
                patch("api.maintenance._restore_active_record", side_effect=fail_store_once) as restore:
            response = self.client.post("/api/maintenance/harnesses/h/activate", json={"revision": rev})
        self.assertEqual(response.status_code, 409)
        self.assertIsNone(maintenance_api._active("h"))
        self.assertEqual(restore.call_count, 2)
        self.assertTrue(any(call.args[0] == "harness_projection_diverged" for call in audit_mock.call_args_list))

    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_activate_schema_and_retire_requires_active(self, _user, _perm):
        self.login()
        rev, _ = self.store.save_harness_revision("h", {"runner": "bad"})
        self.assertEqual(self.client.post("/api/maintenance/harnesses/h/activate", json={"revision": rev}).status_code, 400)
        self.assertIsNone(maintenance_api._active("h"))
        self.assertEqual(self.client.post("/api/maintenance/harnesses/h/retire", json={}).status_code, 409)
        rev2, _ = self.store.save_harness_revision("h", {"runner": "pod", "tools": [], "system_prompt": "ok"})
        with patch("api.maintenance.agent_conf.save_harness"), patch("api.maintenance.agent_conf.load_harness", return_value=None):
            self.assertEqual(self.client.post("/api/maintenance/harnesses/h/activate", json={"revision": rev2}).status_code, 200)
            self.assertEqual(self.client.post("/api/maintenance/harnesses/h/retire", json={"revision": rev}).status_code, 409)
            self.assertEqual(self.client.post("/api/maintenance/harnesses/h/retire", json={"revision": rev2}).status_code, 200)
            self.assertIsNone(maintenance_api._active("h"))
    @patch("api.maintenance.agent_conf.delete_harness", side_effect=OSError("projection failed"))
    @patch("api.maintenance.agent_conf.save_harness")
    @patch("users.has_perm", return_value=True)
    @patch("users.get_user", return_value={"username": "tester", "role": "admin"})
    def test_retire_projection_failure_restores_active(self, _user, _perm, save_mock, _delete):
        self.login()
        doc = {"runner": "pod", "tools": [], "system_prompt": "ok"}
        rev, _ = self.store.save_harness_revision("h", doc)
        self.store.activate_harness("h", rev)
        with patch("api.maintenance.agent_conf.load_harness", return_value=doc):
            response = self.client.post("/api/maintenance/harnesses/h/retire", json={})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(maintenance_api._active("h")["revision"], rev)
        save_mock.assert_called_once_with("h", doc)


if __name__ == "__main__":
    unittest.main()
