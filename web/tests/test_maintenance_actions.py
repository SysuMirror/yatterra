import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

import maintenance_actions
from maintenance_actions import ActionError, load_patch
from maintenance_executor import execute_plan, verify
from maintenance_patches import PatchService
from maintenance_policy import PolicyError, authorize, validate_plan
from maintenance_store import MaintenanceStore


class MaintenanceActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.env = patch.dict(os.environ, {"YATTERRA_MAINTENANCE_PATCH_ROOT": self.root})
        self.env.start()
        self.service = PatchService(self.root)
        self.store = MaintenanceStore(os.path.join(self.root, "maintenance.db"))
        self.iid = self.store.ingest(source="test", source_key="1", fingerprint="f", category="pod", resource="group-a", summary="failed")
        self.store.set_control("mode", "auto")
        self.sleep = patch("maintenance_executor.time.sleep")
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        self.env.stop()
        self.tmp.cleanup()

    def patch_plan(self, verify_override=None):
        path = os.path.join(self.root, "sample.py")
        with open(path, "wb") as f:
            f.write(b"x = 1\n")
        prepared = self.service.prepare("a1", "sample.py", hashlib.sha256(b"x = 1\n").hexdigest(), "x = 2\n")
        verification = {"kind": "file.hash", "path": "sample.py", "base": prepared.base_hash, "new_hash": prepared.new_hash}
        verification.update(verify_override or {})
        return {"diagnosis": "patch", "actions": [{"op": "patch.apply", "target": "group-a", "artifact_id": "a1", "rollback": "artifact", "verify": verification}]}

    @patch("maintenance_executor._group", return_value={"name": "group-a"})
    def test_patch_success_and_file_hash_verification(self, _group):
        result = execute_plan(self.store, self.iid, self.patch_plan())
        self.assertEqual(result["status"], "resolved")
        self.assertTrue(result["verifications"][0]["ok"])

    @patch("maintenance_executor._group", return_value={"name": "group-a"})
    def test_patch_stale_hash_rejected_before_authorization(self, _group):
        plan = self.patch_plan()
        with open(os.path.join(self.root, "sample.py"), "wb") as f:
            f.write(b"x = 9\n")
        result = execute_plan(self.store, self.iid, plan)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["rollback"], "not applied; no rollback needed")
        self.assertEqual(self.store.budgets()["used"]["runs"], 0)

    @patch("maintenance_executor._group", return_value={"name": "group-a"})
    def test_patch_verification_failure_automatically_rolls_back(self, _group):
        with patch("maintenance_executor.verify", return_value=(False, "functional failure")):
            result = execute_plan(self.store, self.iid, self.patch_plan())
        self.assertEqual(result["status"], "failed")
        self.assertIn("rolled back", result["rollback"])
        with open(os.path.join(self.root, "sample.py"), "rb") as f:
            self.assertEqual(f.read(), b"x = 1\n")

    @patch("maintenance_executor._group", return_value={"name": "group-a"})
    def test_patch_rollback_failure_opens_breaker_and_marks_manual(self, _group):
        with patch.object(PatchService, "rollback", side_effect=OSError("disk failure")), patch("maintenance_executor.verify", return_value=(False, "functional failure")):
            result = execute_plan(self.store, self.iid, self.patch_plan())
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["manual"])
        self.assertTrue(self.store._conn().execute("SELECT 1 FROM maintenance_breakers WHERE scope='group-a'").fetchone())
        self.assertTrue(__import__("json").loads(self.store.get_incident(self.iid)["diagnosis"])["manual"])

    def test_patch_model_cannot_supply_content_or_path(self):
        plan = self.patch_plan()
        plan["actions"][0]["content"] = "bad"
        with self.assertRaises(PolicyError):
            validate_plan(plan)
        plan = self.patch_plan()
        plan["actions"][0]["path"] = "/etc/passwd"
        with self.assertRaises(PolicyError):
            validate_plan(plan)

    def test_action_service_shares_default_artifact_configuration(self):
        service = maintenance_actions.patch_service()
        self.assertEqual(service.root, os.path.realpath(self.root))
        self.assertEqual(service.artifact_dir, os.path.join(os.path.realpath(self.root), ".maintenance-patches"))
        self.assertEqual(service.artifact_dir, self.service.artifact_dir)

    def test_sensitive_patch_rejected(self):
        with open(os.path.join(self.root, "credentials.conf"), "wb") as f:
            f.write(b"[credentials]\nkey=1\n")
        self.service.prepare("secret", "credentials.conf", hashlib.sha256(b"[credentials]\nkey=1\n").hexdigest(), "[credentials]\nkey=2\n")
        with self.assertRaises(ActionError):
            load_patch("secret")

    @patch("maintenance_executor._group", return_value={"name": "group-a"})
    def test_deploy_missing_rejected_without_claiming_rollback(self, _group):
        plan = {"diagnosis": "deploy", "actions": [{"op": "deploy.rollback", "target": "group-a", "deploy_id": "missing", "rollback": "deployment ref", "verify": {"kind": "ready", "target": "group-a"}}]}
        with patch("maintenance_actions.deploys.get", return_value=None) as get:
            result = execute_plan(self.store, self.iid, plan)
        self.assertEqual(result["status"], "failed")
        self.assertIn("does not exist", result["error"])
        get.assert_called_once_with("group-a", "missing")

    @patch("maintenance_executor._group", return_value={"name": "group-a"})
    def test_deploy_rollback_failure_opens_breaker(self, _group):
        plan = {"diagnosis": "deploy", "actions": [{"op": "deploy.rollback", "target": "group-a", "deploy_id": "d1", "rollback": "deployment ref", "verify": {"kind": "ready", "target": "group-a"}}]}
        with patch("maintenance_actions.deploys.get", return_value={"id": "d1", "last_good_ref": "abc"}), patch("maintenance_actions.deploys._build_env", return_value={}):
            result = execute_plan(self.store, self.iid, plan)
        self.assertEqual(result["status"], "failed")
        self.assertIn("last_good_ref", result["error"])
        self.assertTrue(self.store._conn().execute("SELECT 1 FROM maintenance_breakers WHERE scope='group-a'").fetchone())

    def test_unsafe_legacy_rollback_fails_closed(self):
        with patch("maintenance_actions.deploys.get", return_value={"id": "d1", "last_good_ref": "abc"}), patch("maintenance_actions.deploys._build_env", return_value={}):
            with self.assertRaisesRegex(ActionError, "last_good_ref"):
                maintenance_actions.rollback_deployment("group-a", "d1")

    def test_authorize_reserves_deterministic_patch_budget(self):
        plan = validate_plan(self.patch_plan())
        with patch("maintenance_actions.load_patch", side_effect=ActionError("unused")):
            self.assertEqual(authorize(plan, self.store, self.store.get_incident(self.iid), "auto"), (True, "reserved"))
        budgets = self.store.budgets()["used"]
        self.assertEqual(budgets["changes"], 1)
        self.assertEqual(budgets["runs"], 1)
        self.assertEqual(plan["actions"][0]["risk"], "medium")

    def test_delegated_ready_verification_success(self):
        action = {"op": "pod.restart", "target": "group-a", "verify": {"kind": "ready", "target": "group-a"}}
        with patch("maintenance_executor._group", return_value={}), patch("maintenance_executor.groups.resolve_pod_name", return_value="p"), patch("maintenance_executor.groups.kubectl") as kubectl:
            kubectl.return_value.returncode = 0
            kubectl.return_value.stdout = "Running"
            self.assertEqual(verify(action), (True, "Running"))


if __name__ == "__main__":
    unittest.main()
