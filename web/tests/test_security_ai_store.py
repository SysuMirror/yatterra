"""安全巡检 AI 工作台状态库测试（SQLite，临时目录）。"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import security_ai_store as store  # noqa: E402


class SecurityAiStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old = os.environ.get("YATTERRA_SECURITY_AI_DB")
        os.environ["YATTERRA_SECURITY_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("YATTERRA_SECURITY_AI_DB", None)
        else:
            os.environ["YATTERRA_SECURITY_AI_DB"] = self._old
        store._INIT_PATHS.discard(self.db)

    def test_save_get_map_counts_and_override(self):
        store.save_analysis("static", "fp1", sig="s1", verdict="true_positive",
                            severity="high", confidence=0.8, reason="r1",
                            advice="fix1", data={"verify_steps": ["a"]},
                            model="m", prompt_version="1")
        got = store.get_analysis("static", "fp1")
        self.assertEqual(got["state"], "done")
        self.assertEqual(got["verdict"], "true_positive")
        self.assertEqual(got["data"]["verify_steps"], ["a"])
        self.assertEqual(got["confidence"], 0.8)
        m = store.map_for("static", ["fp1"])
        self.assertEqual(m["fp1"]["verdict"], "true_positive")
        self.assertNotIn("data", m["fp1"])
        # 覆盖优先，重跑分析不丢覆盖
        store.set_override("static", "fp1", "false_positive", "样例", by="root")
        store.save_analysis("static", "fp1", sig="s2", verdict="true_positive",
                            severity="high", confidence=0.9, reason="r2",
                            advice="fix2", data={}, model="m", prompt_version="1")
        got = store.get_analysis("static", "fp1")
        self.assertEqual(got["verdict"], "false_positive")
        self.assertTrue(got["override"])
        self.assertEqual(got["ai_verdict"], "true_positive")
        c = store.counts("static")
        self.assertEqual(c["states"].get("done"), 1)
        self.assertEqual(c["verdicts"].get("false_positive"), 1)
        self.assertEqual(c["overrides"], 1)
        store.clear_override("static", "fp1")
        self.assertEqual(store.get_analysis("static", "fp1")["verdict"], "true_positive")

    def test_failure_keeps_row_state(self):
        store.save_failure("credential", "lid", sig="s1", error="boom", model="m")
        got = store.get_analysis("credential", "lid")
        self.assertEqual(got["state"], "failed")
        self.assertEqual(got["error"], "boom")
        self.assertIsNone(got["verdict"])
        self.assertEqual(store.counts("credential")["states"].get("failed"), 1)

    def test_chat_and_proposals(self):
        u = store.add_chat("static", "fp1", "user", "你好", by="root")
        a = store.add_chat("static", "fp1", "assistant", "建议忽略",
                           proposal={"kind": "static_status", "status": "ignored",
                                     "reason": "误报"},
                           base_ref="open", proposal_state="open", model="m")
        self.assertEqual(u["role"], "user")
        self.assertEqual(a["proposal"]["status"], "ignored")
        store.update_chat_proposal_state(a["id"], "applied")
        self.assertEqual(store.get_chat(a["id"])["proposal_state"], "applied")
        rows = store.list_chat("static", "fp1")
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        # 隔离在不同 module/item 下
        self.assertEqual(store.list_chat("pod", "fp1"), [])

    def test_runs_single_active_and_stale(self):
        r = store.create_run("static", {"limit": 5}, "root")
        self.assertEqual(r["status"], "queued")
        with self.assertRaises(store.ActiveRunError) as cm:
            store.create_run("static", {}, "root")
        self.assertEqual(cm.exception.run["id"], r["id"])
        # 其他模块可并行
        r2 = store.create_run("pod", {}, "root")
        self.assertNotEqual(r2["id"], r["id"])
        store.update_run(r["id"], status="running", total=3, done=1, ok=1)
        self.assertEqual(store.active_run("static")["done"], 1)
        store.update_run(r["id"], status="finished", finished_at=time.time(),
                         summary={"ok": 3})
        self.assertIsNone(store.active_run("static"))
        got = store.get_run(r["id"])
        self.assertEqual(got["summary"]["ok"], 3)
        self.assertIsNotNone(store.list_runs(limit=5, module="static"))
        # 陈旧 running 会被标记失败
        r3 = store.create_run("credential", {}, "root")
        store.update_run(r3["id"], status="running",
                         started_at=time.time() - 999, updated_at=time.time() - 999)
        import sqlite3
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute("UPDATE sec_ai_runs SET updated_at=? WHERE id=?",
                         (time.time() - 9999, r3["id"]))
        conn.close()
        store.fail_stale_runs()
        self.assertEqual(store.get_run(r3["id"])["status"], "failed")


if __name__ == "__main__":
    unittest.main()
