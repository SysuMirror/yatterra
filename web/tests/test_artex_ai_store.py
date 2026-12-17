"""ARTEX AI 工作台本地状态库测试（SQLite，临时目录）。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import artex_ai_store as store  # noqa: E402


def _item(fid, **kw):
    d = {
        "finding_id": str(fid), "task_id": "1", "task_description": "task-1",
        "name": f"finding {fid}", "vulnclass": "credential_exposure",
        "severity": "high", "status": "pending", "summary": "summary",
        "assets": [{"type": "ip", "label": "1.2.3.4"}], "ts": "2026-12-17T00:00:00Z",
    }
    d.update(kw)
    return d


class ArtexAiStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old = os.environ.get("YATTERRA_ARTEX_AI_DB")
        os.environ["YATTERRA_ARTEX_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("YATTERRA_ARTEX_AI_DB", None)
        else:
            os.environ["YATTERRA_ARTEX_AI_DB"] = self._old
        store._INIT_PATHS.discard(self.db)

    def test_upsert_tasks_and_findings_hash(self):
        store.upsert_task({"id": "1", "name": "yatterra", "description": "d",
                           "goal": "g", "status": "done", "paused": False})
        t = store.get_task("1")
        self.assertEqual(t["name"], "yatterra")
        s = store.upsert_findings([_item(10), _item(11)])
        self.assertEqual(s["inserted"], 2)
        row = store.get_finding("10")
        self.assertEqual(row["ai_state"], "new")
        self.assertEqual(row["task_name"], "task-1")
        # 同内容 → unchanged
        s = store.upsert_findings([_item(10), _item(11)])
        self.assertEqual(s["unchanged"], 2)
        self.assertEqual(s["changed"], 0)
        # 改 summary → changed 且重置 ai_state
        s = store.upsert_findings([_item(10, summary="changed")])
        self.assertEqual(s["changed"], 1)
        self.assertEqual(store.get_finding("10")["ai_state"], "new")

    def test_mark_gone_only_missing(self):
        store.upsert_findings([_item(1), _item(2)])
        self.assertEqual(store.mark_gone(["1"]), 1)
        self.assertIsNotNone(store.get_finding("2")["gone_at"])
        alive = store.list_findings_view({}, 1, 50)
        self.assertEqual(alive["total"], 1)
        self.assertEqual(alive["items"][0]["finding_id"], "1")
        # 重新出现则恢复
        store.upsert_findings([_item(2)])
        self.assertIsNone(store.get_finding("2")["gone_at"])

    def test_override_precedence_and_filters(self):
        store.upsert_findings([_item(1), _item(2)])
        store.set_ai_result("1", {
            "category": "core_code", "sub_tags": ["sqli"], "confidence": 0.9,
            "reason": "r", "is_code_issue": True, "worth_issue": True,
            "issue_title": "t", "issue_summary": "s", "stage": "list",
        }, "key1", "m", "1")
        store.set_override("1", "credential", ["secret_exposure"], "manual", "admin")
        v = store.finding_view("1")
        self.assertEqual(v["effective_category"], "credential")
        self.assertEqual(v["effective_sub_tags"], ["secret_exposure"])
        self.assertEqual(v["label_source"], "manual")
        # 按分类过滤
        res = store.list_findings_view({"category": "credential"}, 1, 50)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["finding_id"], "1")
        res = store.list_findings_view({"category": "unlabeled"}, 1, 50)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["finding_id"], "2")
        # 清除 override 回到 AI
        store.clear_override("1")
        self.assertEqual(store.finding_view("1")["effective_category"], "core_code")

    def test_reconcile_ai_keys_marks_stale(self):
        store.upsert_findings([_item(1)])
        row = store.get_finding("1")
        key = f"{row['list_hash'][:24]}:-:1:1"
        store.set_ai_result("1", {
            "category": "exposure", "sub_tags": ["info_disclosure"],
            "confidence": 0.8, "reason": "r", "is_code_issue": False,
            "worth_issue": False, "issue_title": "", "issue_summary": "",
            "stage": "list",
        }, key, "m", "1")
        self.assertEqual(store.get_finding("1")["ai_state"], "done")
        self.assertEqual(store.reconcile_ai_keys("1", "1"), 0)
        self.assertEqual(store.reconcile_ai_keys("2", "1"), 1)
        r = store.get_finding("1")
        self.assertEqual(r["ai_state"], "new")
        # 旧结果仍可用于展示
        self.assertEqual(r["ai_category"], "exposure")

    def test_issue_queue_lifecycle(self):
        store.upsert_findings([_item(1)])
        row, created = store.queue_issue("1", "a/b", "<!-- m -->", "title", "body")
        self.assertTrue(created)
        self.assertEqual(row["state"], "queued")
        self.assertTrue(store.claim_issue("1"))
        self.assertFalse(store.claim_issue("1"))  # 已 submitting
        store.update_issue("1", "created", number=7, url="https://x/7")
        r = store.get_issue("1")
        self.assertEqual(r["state"], "created")
        self.assertEqual(r["issue_number"], 7)
        # created 不允许被 queue_issue 覆盖
        _, created2 = store.queue_issue("1", "a/b", "<!-- m -->", "t2", "b2")
        self.assertFalse(created2)
        self.assertEqual(store.get_issue("1")["state"], "created")

    def test_runs_and_settings(self):
        run = store.create_run("triage", {"ids": ["1"]}, "admin")
        self.assertEqual(run["status"], "queued")
        claimed = store.claim_next_run()
        self.assertEqual(claimed["id"], run["id"])
        self.assertEqual(claimed["params"]["ids"], ["1"])
        store.update_run(run["id"], status="finished", ok=1)
        self.assertEqual(store.get_run(run["id"])["status"], "finished")
        self.assertIsNone(store.claim_next_run())
        store.put_settings({"auto_issue": "0"})
        self.assertEqual(store.get_settings()["auto_issue"], "0")

    def test_lease(self):
        self.assertTrue(store.acquire_lease("worker", "a", ttl=60))
        self.assertFalse(store.acquire_lease("worker", "b", ttl=60))
        self.assertTrue(store.acquire_lease("worker", "a", ttl=60))
        store.release_lease("worker", "a")
        self.assertTrue(store.acquire_lease("worker", "b", ttl=60))


if __name__ == "__main__":
    unittest.main()
