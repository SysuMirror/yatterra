import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("YATTERRA_MAINTENANCE_ENABLED", "1")

import maintenance_loop
from maintenance_learning import learn_terminal, record_outcome, stage_harness_candidates, summary
from maintenance_store import MaintenanceStore


class LearningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "test.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def incident(self, key="1"):
        return self.store.ingest(source="test", source_key=key, fingerprint="f", category="pod", resource="g", summary="token=secret down")

    def test_aggregation_recurrence_and_redaction(self):
        incident = self.store.get_incident(self.incident())
        for n, outcome in enumerate(("succeeded", "failed", "failed")):
            record_outcome(self.store, dict(incident, id=f"i{n}"), "restart:g token=abc", outcome=outcome, score=1 if outcome == "succeeded" else 0)
        item = summary(self.store, "f", "pod")[0]
        self.assertEqual((item["attempts"], item["successes"], item["failures"]), (3, 1, 2))
        self.assertAlmostEqual(item["success_rate"], 1 / 3)
        self.assertEqual(item["last_outcome"], "failed")
        self.assertEqual(item["recurrences"], 2)
        self.assertNotIn("abc", item["action"])
        self.assertNotIn("secret", item["action"])

    def terminal_run(self, iid, plan, status):
        incident = self.store.get_incident(iid)
        self.store.update_incident(iid, incident["version"], plan=plan)
        rid = self.store.create_run(iid, "remediate", "executing", request=plan)
        self.assertTrue(self.store.start_run(rid))
        self.assertTrue(self.store.finish_run(rid, status))
        return rid

    def test_persisted_json_plan_and_terminal_run_are_learned(self):
        iid = self.incident()
        plan = {"actions": [{"op": "restart", "target": "g"}, {"op": "health.verify"}]}
        rid = self.terminal_run(iid, plan, "succeeded")
        raw = self.store._conn().execute("SELECT plan FROM maintenance_incidents WHERE id=?", (iid,)).fetchone()[0]
        self.assertIsInstance(raw, str)
        self.assertEqual(learn_terminal(self.store, iid, outcome="succeeded", run_id=rid)["outcome"], "succeeded")
        item = summary(self.store, "f", "pod")[0]
        self.assertEqual(item["action"], "restart:g")
        self.assertEqual((item["successes"], item["failures"]), (1, 0))

    def test_unlearned_run_beyond_oldest_100_is_learned(self):
        iid = self.incident()
        plan = {"actions": [{"op": "restart", "target": "g"}]}
        for n in range(101):
            self.terminal_run(iid, plan, "failed")
            maintenance_loop._learn_results(self.store)
        self.assertEqual(self.store._conn().execute("SELECT count(*) FROM maintenance_learning WHERE action LIKE 'run:%'").fetchone()[0], 101)
        action = next(h for h in summary(self.store, "f", "pod") if h["action"] == "restart:g")
        self.assertEqual(action["attempts"], 101)

    def test_retry_success_is_distinct_from_first_failure(self):
        iid = self.incident()
        plan = {"actions": [{"op": "restart", "target": "g"}]}
        first = self.terminal_run(iid, plan, "failed")
        second = self.terminal_run(iid, plan, "succeeded")
        maintenance_loop._learn_results(self.store)
        maintenance_loop._learn_results(self.store)
        item = next(h for h in summary(self.store, "f", "pod") if h["action"] == "restart:g")
        self.assertEqual((item["attempts"], item["successes"], item["failures"]), (2, 1, 1))
        self.assertEqual(item["last_outcome"], "succeeded")
        self.assertNotEqual(first, second)

    def test_quarantine_is_only_suggestion(self):
        incident = self.store.get_incident(self.incident())
        for n in range(3):
            record_outcome(self.store, dict(incident, id=f"i{n}"), "restart:g", outcome="failed")
        self.assertTrue(summary(self.store, "f", "pod")[0]["quarantine_suggested"])
        with patch("maintenance_learning.record_incident_outcome"):
            maintenance_loop._learn_results(self.store)
        self.assertEqual(len(self.store.list_incidents()), 1)

    def test_harness_is_draft_never_active(self):
        plan = {"actions": [{"op": "harness.create", "target": "h", "harness": {"name": "h", "nodes": [{"id": "a", "agent": "x", "goal": "g"}], "edges": []}}]}
        result = stage_harness_candidates(self.store, "i", plan)
        self.assertEqual(result[0]["status"], "draft")
        self.assertFalse(result[0]["activated"])
        self.assertEqual(self.store.list_harnesses()[0]["status"], "draft")
        self.assertEqual(self.store._conn().execute("SELECT count(*) FROM maintenance_active_harnesses").fetchone()[0], 0)


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "test.db"))
        self.iid = self.store.ingest(source="test", source_key="1", fingerprint="f", category="pod", resource="g", summary="down")
        self.store.set_control("mode", "auto")
        self.env = patch.dict(os.environ, {"YATTERRA_MAINTENANCE_ENABLED": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    @patch("maintenance_loop.execute_plan")
    @patch("maintenance_loop.investigate", return_value=("r", {"diagnosis": "x", "actions": []}))
    def test_pause_zero_actions(self, _investigate, execute):
        self.store.set_control("mode", "pause")
        with patch("maintenance_loop.collect", return_value={}), patch("maintenance_loop.log"):
            maintenance_loop.tick(self.store)
        execute.assert_not_called()
        _investigate.assert_not_called()

    @patch("maintenance_loop.execute_plan")
    @patch("maintenance_loop.investigate")
    def test_observe_only_investigates(self, investigate, execute):
        self.store.set_control("mode", "observe")
        rid = self.store.create_run(self.iid, "investigate", "investigating")
        with patch("maintenance_loop.collect", return_value={}), patch("maintenance_loop.log"):
            maintenance_loop.tick(self.store)
        investigate.assert_called_once_with(self.store, self.iid, run_id=rid)
        execute.assert_not_called()
        self.assertEqual(self.store._conn().execute("SELECT status FROM maintenance_runs WHERE id=?", (rid,)).fetchone()[0], "running")

    @patch("maintenance_loop.execute_plan")
    @patch("maintenance_loop.investigate")
    def test_observe_auto_investigates_open_service_once(self, investigate, execute):
        self.store.set_control("mode", "observe")
        def plan_and_persist(store, iid, run_id=None):
            if run_id:
                store.start_run(run_id)
            store.update_incident(iid, store.get_incident(iid)["version"], plan={"actions": []}, status="planned")
            return run_id, {"actions": []}
        investigate.side_effect = plan_and_persist
        with patch("maintenance_loop.collect", return_value={}), patch("maintenance_loop.log"):
            maintenance_loop.tick(self.store)
            maintenance_loop.tick(self.store)
        investigate.assert_called_once()
        execute.assert_not_called()
        self.assertEqual(self.store.get_incident(self.iid)["status"], "planned")

    @patch("maintenance_loop.execute_plan")
    @patch("maintenance_loop.investigate")
    def test_observe_skips_security_and_disabled(self, investigate, execute):
        self.store.set_control("mode", "observe")
        self.store.ingest(source="test", source_key="sec", fingerprint="s", category="security", resource="g", summary="finding")
        with patch("maintenance_loop.collect", return_value={}), patch("maintenance_loop.log"), patch.dict(os.environ, {"YATTERRA_MAINTENANCE_ENABLED": "0"}):
            maintenance_loop.tick(self.store)
        investigate.assert_not_called()
        execute.assert_not_called()

    @patch("maintenance_loop.execute_plan", return_value={"status": "resolved", "run_id": None})
    @patch("maintenance_loop.investigate", return_value=("r", {"diagnosis": "x", "actions": []}))
    def test_queued_survives_recovery_and_is_not_replayed(self, _investigate, _execute):
        rid = self.store.create_run(self.iid, "investigate", "investigating")
        self.store.recover()
        self.assertEqual(self.store._conn().execute("SELECT status FROM maintenance_runs WHERE id=?", (rid,)).fetchone()[0], "queued")
        self.assertEqual(self.store.events(run_id=rid)[-1]["kind"], "run_queued")

    @patch("maintenance_loop.execute_plan")
    @patch("maintenance_loop.investigate", return_value=("r", {"diagnosis": "x", "actions": [{"op": "harness.create", "target": "h", "harness": {"name": "h", "nodes": [{"id": "a", "agent": "x", "goal": "g"}], "edges": []}}]}))
    def test_loop_harness_not_sent_to_executor(self, _investigate, execute):
        with patch("maintenance_loop.collect", return_value={}), patch("maintenance_loop.log"):
            maintenance_loop.tick(self.store)
        execute.assert_not_called()
        self.assertEqual(self.store.list_harnesses()[0]["status"], "draft")
        self.assertEqual(self.store._conn().execute("SELECT count(*) FROM maintenance_active_harnesses").fetchone()[0], 0)

    @patch("maintenance_loop.execute_plan")
    @patch("maintenance_loop.investigate")
    def test_harness_only_two_ticks_investigates_once(self, investigate, execute):
        plan = {"diagnosis": "x", "actions": [{"op": "harness.create", "target": "h", "harness": {"name": "h", "nodes": [{"id": "a", "agent": "x", "goal": "g"}], "edges": []}}]}
        def plan_and_persist(store, iid, run_id=None):
            if run_id:
                store.update_incident(iid, store.get_incident(iid)["version"], plan=plan, status="planned")
                return run_id, plan
            store.update_incident(iid, store.get_incident(iid)["version"], plan=plan, status="planned")
            return None, plan
        investigate.side_effect = plan_and_persist
        with patch("maintenance_loop.collect", return_value={}), patch("maintenance_loop.log"):
            maintenance_loop.tick(self.store)
            self.assertEqual(self.store.get_incident(self.iid)["status"], "resolved")
            maintenance_loop.tick(self.store)
        self.assertEqual(investigate.call_count, 1)
        execute.assert_not_called()
        runs = self.store._conn().execute("SELECT status FROM maintenance_runs WHERE kind='remediate'").fetchall()
        self.assertEqual([r[0] for r in runs], ["succeeded"])
        kinds = [e["kind"] for e in self.store.events(incident_id=self.iid)]
        self.assertIn("incident_resolved", kinds)
        self.assertIn("harness_learning_staged", kinds)


if __name__ == "__main__":
    unittest.main()
