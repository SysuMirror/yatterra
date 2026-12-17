"""Registry backend selection and cross-process lease semantics."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terminal_registry import MYSQL_DDL, MYSQL_TABLES, Registry, TerminalError


class RegistryBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.reg = Registry(os.path.join(self.tmp.name, "db.sqlite"))
        self.tid = self.reg.create("g", "uid", "shared", "alice", "build")["id"]

    def test_default_is_sqlite_and_env_selects_mysql(self):
        self.assertEqual(self.reg.backend, "sqlite")
        with patch.dict(os.environ, {"YATTERRA_TERMINAL_BACKEND": "mysql"}), \
             patch("terminal_registry.MYSQL_DDL", ("CREATE TABLE IF NOT EXISTS rt_terminals (id INT)",)), \
             patch("runtime_db.execute_ddl"):
            self.assertEqual(Registry().backend, "mysql")
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "mysql"}), \
             patch("runtime_db.execute_ddl"):
            self.assertEqual(Registry().backend, "mysql")
        with patch.dict(os.environ, {"YATTERRA_TERMINAL_BACKEND": "sqlite",
                                    "YATTERRA_DB_BACKEND": "mysql"}):
            self.assertEqual(Registry(os.path.join(self.tmp.name, "other.db")).backend, "sqlite")

    def test_schema_exports_use_innodb_and_logical_names(self):
        self.assertEqual(MYSQL_TABLES, ("terminals", "terminal_snapshots", "terminal_restore_locks", "terminal_claude_states"))
        self.assertIn("rt_terminals", MYSQL_DDL[0])
        self.assertIn("ENGINE=InnoDB", MYSQL_DDL[0])
        for column in ("pinned", "locked"):
            self.assertIn(column, MYSQL_DDL[0])

    def test_claude_continue_is_claimed_once_and_cleaned_up(self):
        import time
        sid = "12345678-1234-1234-1234-123456789abc"
        meta = {"pod_uid": self.reg.get(self.tid)["pod_uid"], "session_id": sid,
                "state": "working", "last_event": "PreToolUse", "event_at": time.time()}
        self.reg.put_claude_state(self.tid, meta)
        self.assertTrue(self.reg.claim_claude_continue(self.tid, meta["pod_uid"], sid, "a" * 32))
        self.assertFalse(self.reg.claim_claude_continue(self.tid, meta["pod_uid"], sid, "b" * 32))
        self.reg.finish_claude_continue(self.tid, "a" * 32, "sent")
        self.reg.delete_claude_state(self.tid)
        self.assertIsNone(self.reg.get_claude_state(self.tid))

    def test_same_writer_refreshes_and_takeover_expiry_release(self):
        clock = [100.0]
        reg = Registry(self.reg.path, now=lambda: clock[0])
        reg.claim(self.tid, "old", lease=10)
        clock[0] = 105
        reg.claim(self.tid, "old", lease=10)
        self.assertEqual(reg.get(self.tid)["lease_until"], 115)
        with self.assertRaises(TerminalError) as ctx:
            reg.claim(self.tid, "new")
        self.assertEqual(ctx.exception.code, "BUSY")
        reg.claim(self.tid, "new", take_over=True)
        reg.release(self.tid, "old")
        self.assertTrue(reg.is_writer(self.tid, "new"))
        clock[0] = 136
        self.assertFalse(Registry(self.reg.path, now=lambda: clock[0]).is_writer(self.tid, "new"))
        reg.claim(self.tid, "third")
        self.assertTrue(reg.is_writer(self.tid, "third"))

    def test_missing_claim_and_release_are_safe(self):
        missing = "t_" + "f" * 32
        with self.assertRaises(TerminalError) as ctx:
            self.reg.claim(missing, "conn")
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.reg.release(missing, "conn")
        self.reg.release(self.tid, "wrong")
        self.assertIsNone(self.reg.get(self.tid)["connection_id"])

    def test_sqlite_cross_connection_claim_is_serialized(self):
        first = Registry(self.reg.path)
        second = Registry(self.reg.path)
        first.claim(self.tid, "one")
        with self.assertRaises(TerminalError):
            second.claim(self.tid, "two")
        second.claim(self.tid, "two", take_over=True)
        self.assertFalse(first.is_writer(self.tid, "one"))


@unittest.skipUnless(os.environ.get("YATTERRA_TEST_MYSQL") == "1", "opt-in real MySQL tests")
class MySQLRegistryTests(unittest.TestCase):
    def setUp(self):
        import uuid
        self.reg = Registry(backend="mysql")
        self.tid = self.reg.create("test-" + uuid.uuid4().hex, "uid", "shared", "alice", "build")["id"]

    def tearDown(self):
        import runtime_db
        with runtime_db.connect("terminal") as cn, cn.cursor() as cur:
            cur.execute("DELETE FROM rt_terminals WHERE id=%s", (self.tid,))

    def test_claims_reopen_refresh_takeover_and_release(self):
        self.reg.claim(self.tid, "old")
        reopened = Registry(backend="mysql")
        with self.assertRaises(TerminalError) as ctx:
            reopened.claim(self.tid, "new")
        self.assertEqual(ctx.exception.code, "BUSY")
        reopened.claim(self.tid, "new", take_over=True)
        self.assertFalse(self.reg.is_writer(self.tid, "old"))
        self.reg.release(self.tid, "old")
        self.assertTrue(reopened.is_writer(self.tid, "new"))
        self.assertEqual(Registry(backend="mysql").get(self.tid)["connection_id"], "new")

    def test_flags_and_injection_safe(self):
        self.reg.update(self.tid, pinned=1, locked=1)
        row = Registry(backend="mysql").get(self.tid)
        self.assertEqual((row["pinned"], row["locked"]), (1, 1))
        with self.assertRaises(TerminalError):
            self.reg.get("t_'; DROP TABLE rt_terminals;--")

    def test_cross_process_claim_has_one_winner(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(2)
        results = ctx.Queue()

        def contender(cid):
            try:
                reg = Registry(backend="mysql")
                barrier.wait(timeout=10)
                try:
                    reg.claim(self.tid, cid)
                    results.put(True)
                except TerminalError as exc:
                    results.put(exc.code)
            except Exception as exc:
                results.put(repr(exc))

        workers = [ctx.Process(target=contender, args=(cid,)) for cid in ("one", "two")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=20)
            self.assertEqual(worker.exitcode, 0)
        outcomes = [results.get(timeout=2), results.get(timeout=2)]
        self.assertEqual(outcomes.count(True), 1, outcomes)
        self.assertEqual(outcomes.count("BUSY"), 1, outcomes)


if __name__ == "__main__":
    unittest.main()
