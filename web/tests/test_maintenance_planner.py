import copy
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from maintenance_planner import investigate
from maintenance_policy import PolicyError, authorize, validate_plan
from maintenance_store import MaintenanceStore


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.patch_scope = patch("maintenance_policy._platform_resource", return_value=True)
        self.patch_scope.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "test.db"))
        self.iid = self.store.ingest(source="test", source_key="1", fingerprint="f", category="pod", resource="group-a", summary="failed")

    def tearDown(self):
        self.patch_scope.stop()
        self.tmp.cleanup()

    def plan(self):
        return {"diagnosis": "failed", "actions": [{"op": "pod.restart", "target": "group-a", "verify": {"kind": "ready", "target": "group-a"}}]}

    def run_with(self, replies):
        with patch("maintenance_planner.llm.chat", side_effect=replies) as chat:
            result = investigate(self.store, self.iid)
        return result, chat

    def test_schema_error_retried_once_with_error_feedback(self):
        valid = json.dumps(self.plan())
        snapshots = []

        def reply(messages, **kwargs):
            snapshots.append(copy.deepcopy(messages))
            return ['{"diagnosis":"x"}', valid][len(snapshots) - 1]

        (_, plan), chat = self.run_with(reply)
        self.assertEqual(chat.call_count, 2)
        self.assertNotIn("strict validation", snapshots[0][-1]["content"])
        self.assertIn("strict validation", snapshots[1][-1]["content"])
        self.assertIn("actions", snapshots[1][-1]["content"])
        run = self.store._conn().execute("SELECT result,cost FROM maintenance_runs").fetchone()
        self.assertAlmostEqual(run["cost"], 0.04)
        budgets = self.store.budgets()["used"]
        self.assertEqual(budgets["runs"], 2)
        self.assertAlmostEqual(budgets["cost"], 0.04)
        self.assertEqual(json.loads(run["result"])["usage"]["estimated"], True)
        self.assertEqual(plan["actions"][0]["op"], "pod.restart")

    def test_second_schema_failure_escalates_without_execution(self):
        with patch("maintenance_planner.llm.chat", return_value='{"diagnosis":"x"}') as chat, patch("maintenance_executor.execute_plan") as execute:
            with self.assertRaises(PolicyError):
                investigate(self.store, self.iid)
        self.assertEqual(chat.call_count, 2)
        execute.assert_not_called()
        self.assertEqual(self.store.get_incident(self.iid)["status"], "failed")
        self.assertTrue(self.store._conn().execute("SELECT 1 FROM maintenance_breakers WHERE scope='group-a'").fetchone())

    def test_execution_counters_are_not_action_controls(self):
        plan = {"diagnosis": "check", "read_only": True, "actions": [{
            "op": "health.verify", "target": "group-a", "changes": 0, "restarts": 0,
            "verify": {"kind": "ready", "target": "group-a"},
        }]}
        (_, result), chat = self.run_with([json.dumps(plan)])
        self.assertEqual(result["actions"][0]["changes"], 0)
        self.assertEqual(result["actions"][0]["restarts"], 0)
        plan["actions"][0]["command"] = "rm -rf /"
        with self.assertRaises(PolicyError):
            self.run_with(lambda *args, **kwargs: json.dumps(plan))

    def test_customer_resource_rejected_by_authoritative_policy(self):
        with patch("maintenance_policy._platform_resource", return_value=False), \
                patch("maintenance_planner.llm.chat") as chat:
            with self.assertRaisesRegex(PolicyError, "outside platform maintenance scope"):
                investigate(self.store, self.iid)
        chat.assert_not_called()

    def test_budget_insufficient_means_zero_llm_calls(self):
        self.store.set_control("budgets", {"daily_runs": 0})
        with patch("maintenance_planner.llm.chat") as chat:
            with self.assertRaises(PolicyError):
                investigate(self.store, self.iid)
        chat.assert_not_called()

    def test_retry_budget_requires_two_runs(self):
        self.store.set_control("budgets", {"daily_runs": 1})
        with patch("maintenance_planner.llm.chat") as chat:
            with self.assertRaises(PolicyError):
                investigate(self.store, self.iid)
        chat.assert_not_called()
        self.assertEqual(self.store.budgets()["used"]["runs"], 0)

    def test_cross_resource_action_rejected(self):
        plan = self.plan()
        plan["actions"][0]["target"] = "group-b"
        plan["actions"][0]["verify"]["target"] = "group-b"
        with self.assertRaises(PolicyError):
            validate_plan(plan, incident=self.store.get_incident(self.iid))
        bad = validate_plan(self.plan())
        bad["actions"][0]["target"] = "group-b"
        self.assertFalse(authorize(bad, self.store, self.store.get_incident(self.iid), "auto")[0])

    def test_supervisor_requires_scope_and_service_whitelist(self):
        plan = self.plan()
        action = plan["actions"][0]
        action.update(op="supervisor.restart", service="postgresql", rollback="manual")
        incident = self.store.get_incident(self.iid)
        self.assertEqual(validate_plan(plan, incident=incident)["actions"][0]["service"], "postgresql")
        action["service"] = "sshd"
        with self.assertRaises(PolicyError):
            validate_plan(plan, incident=incident)
        incident["resource"] = "other"
        action["service"] = "postgresql"
        with self.assertRaises(PolicyError):
            validate_plan(plan, incident=incident)

    def test_public_and_nonliteral_verification_urls_rejected(self):
        for url in ("http://8.8.8.8/", "http://169.254.169.254/latest", "http://example.com/", "file:///etc/passwd", "http://127.0.0.1@8.8.8.8/"):
            plan = self.plan()
            plan["actions"][0]["verify"] = {"kind": "http", "url": url, "expect": 200}
            with self.subTest(url=url), self.assertRaises(PolicyError):
                validate_plan(plan, incident=self.store.get_incident(self.iid))
        plan["actions"][0]["verify"]["url"] = "https://10.0.0.2:8443/health"
        self.assertEqual(validate_plan(plan, incident=self.store.get_incident(self.iid))["actions"][0]["op"], "pod.restart")

    def test_unknown_fields_rejected(self):
        plan = self.plan()
        plan["actions"][0]["command"] = "reboot"
        with self.assertRaises(PolicyError):
            validate_plan(plan)

    def test_evidence_is_bounded(self):
        for n in range(30):
            self.store.ingest(source="s", source_key=str(n), fingerprint="f"+str(n), category="pod", resource="group-a", summary="x"*2000, correlation_key="pod|group-a", evidence={"log": "z"*2000})
        with patch("maintenance_planner.llm.chat", return_value=json.dumps(self.plan())) as chat:
            investigate(self.store, self.iid)
        payload = chat.call_args.args[0][0]["content"]
        self.assertLessEqual(len(payload.encode()), 16 * 1024)
        self.assertLessEqual(len(json.loads(payload)["observations"]), 8)

    def test_large_incident_evidence_without_observations_is_bounded(self):
        detail = self.store.detail(self.iid)
        detail["incident"]["evidence"] = {"blob": "x" * (80 * 1024)}
        detail["observations"] = []
        with patch.object(self.store, "detail", return_value=detail), patch(
            "maintenance_planner.llm.chat", return_value=json.dumps(self.plan())
        ) as chat:
            investigate(self.store, self.iid)
        payload = chat.call_args.args[0][0]["content"]
        self.assertLessEqual(len(payload.encode()), 16 * 1024)
        self.assertEqual(json.loads(payload)["observations"], [])
        self.assertIn("incident", json.loads(payload))


if __name__ == "__main__":
    unittest.main()
