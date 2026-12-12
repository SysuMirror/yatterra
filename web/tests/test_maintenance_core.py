import concurrent.futures
import os
import tempfile
import unittest
from unittest.mock import patch

from maintenance_executor import execute_plan
from maintenance_planner import parse_json, sanitize, validate_harness
from maintenance_policy import PolicyError, validate_plan
from maintenance_store import MaintenanceStore


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "test.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def incident(self):
        return self.store.ingest(source="pwa", source_key="p1", fingerprint="f1", category="pod", resource="group-a", summary="down")

    def test_cross_source_dedup_and_recovery(self):
        iid = self.incident()
        other = self.store.ingest(source="podwatch", source_key="w1", fingerprint="f2", category="pod", resource="group-a", summary="down", correlation_key="pod|group-a")
        self.assertEqual(iid, other)
        self.assertEqual(self.store.list_incidents()[0]["observation_count"], 2)
        self.store.ingest(source="pwa", source_key="p1", fingerprint="f1", category="pod", resource="group-a", summary="up", kind="recovery", resolved=True)
        self.assertEqual(self.store.get_incident(iid)["status"], "open")
        self.store.ingest(source="podwatch", source_key="w1", fingerprint="f2", category="pod", resource="group-a", summary="up", kind="recovery", resolved=True)
        self.assertEqual(self.store.get_incident(iid)["status"], "resolved")

    def test_lease_single_winner(self):
        iid = self.incident()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            wins = list(pool.map(lambda _: self.store.claim(iid), range(12)))
        self.assertEqual(sum(wins), 1)

    def test_restart_budget_atomic_under_concurrency(self):
        iid = self.incident()
        self.store.set_control("budgets", {"daily_restarts": 3})
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.store.reserve(iid, restarts=1)[0], range(12)))
        self.assertEqual(sum(results), 3)
        self.assertEqual(self.store.budgets()["used"]["restarts"], 3)

    def test_recover_does_not_replay(self):
        iid = self.incident()
        rid = self.store.create_run(iid, "remediate", "executing")
        self.store.start_run(rid)
        self.store.recover()
        self.assertEqual(self.store._conn().execute("SELECT status FROM maintenance_runs WHERE id=?", (rid,)).fetchone()[0], "interrupted")
        self.assertEqual(self.store.events(after=0)[-1]["kind"], "run_started")

    def test_harness_revision_rollback(self):
        self.store.save_harness_revision("h", {"nodes": [], "edges": []}, status="active", activate=True)
        rev, digest = self.store.save_harness_revision("h", {"nodes": [{"id": "a"}], "edges": []}, status="active", activate=True)
        self.assertEqual(rev, 2)
        self.store.activate_harness("h", 1)
        self.assertEqual([r["status"] for r in self.store.list_harnesses()], ["retired", "active"])
        self.store.retire_harness("h", 1)
        self.assertEqual(self.store.list_harnesses()[1]["status"], "retired")

    def test_breaker_blocks_reservation(self):
        iid = self.incident()
        self.store.open_breaker("global", 60, "test")
        self.assertFalse(self.store.reserve(iid, runs=1)[0])


class PolicyTests(unittest.TestCase):
    def plan(self):
        return {"diagnosis": "pod failed", "actions": [{"op": "pod.recreate", "target": "group-a", "rollback": "restore", "verify": {"kind": "ready", "target": "group-a"}}]}

    def test_unknown_command_rejected(self):
        plan = self.plan(); plan["actions"][0]["op"] = "shell"
        with self.assertRaises(PolicyError):
            validate_plan(plan)

    def test_model_risk_overwritten_and_verification_required(self):
        plan = self.plan(); plan["actions"][0]["risk"] = "low"; plan["actions"][0].pop("verify")
        with self.assertRaises(PolicyError):
            validate_plan(plan)
        plan = self.plan(); plan["actions"][0]["risk"] = "low"
        self.assertEqual(validate_plan(plan)["actions"][0]["risk"], "medium")

    def test_harness_cycle_rejected(self):
        doc = {"nodes": [{"id": "a", "agent": "x", "goal": "g"}, {"id": "b", "agent": "x", "goal": "g"}], "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}]}
        with self.assertRaises(PolicyError):
            validate_harness(doc)

    def test_sanitize_and_json(self):
        self.assertNotIn("hunter2", sanitize({"password": "hunter2", "log": "token=abc"}))
        self.assertEqual(parse_json('```json\n{"a":1}\n```'), {"a": 1})


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "test.db"))
        self.iid = self.store.ingest(source="test", source_key="1", fingerprint="f", category="pod", resource="group-a", summary="failed")
        self.store.set_control("mode", "auto")
        self.plan = {"diagnosis": "failed", "actions": [{"op": "pod.recreate", "target": "group-a", "rollback": "manual", "verify": {"kind": "ready", "target": "group-a"}}]}

    def tearDown(self):
        self.tmp.cleanup()

    @patch("maintenance_executor._group")
    @patch("maintenance_executor._execute", return_value={"changed": True})
    @patch("maintenance_executor.verify", return_value=(True, "ready"))
    def test_success(self, _v, _e, _g):
        result = execute_plan(self.store, self.iid, self.plan)
        self.assertEqual(result["status"], "resolved")

    @patch("maintenance_executor._group")
    @patch("maintenance_executor._execute", return_value={"changed": True})
    @patch("maintenance_executor.verify", return_value=(False, "not ready"))
    def test_failed_verification_opens_breaker(self, _v, _e, _g):
        result = execute_plan(self.store, self.iid, self.plan)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.store.get_incident(self.iid)["status"], "failed")
        self.assertTrue(self.store._conn().execute("SELECT 1 FROM maintenance_breakers WHERE scope='group-a'").fetchone())

    def test_observe_blocks_execution(self):
        self.store.set_control("mode", "observe")
        self.assertEqual(execute_plan(self.store, self.iid, self.plan)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
