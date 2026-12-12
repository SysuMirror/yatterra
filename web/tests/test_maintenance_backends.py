"""Maintenance backend selection, MySQL SQL contract and safety invariants.

The in-memory MySQL double executes the translated statements on SQLite. It
checks the actual dialect/transaction path without requiring a MySQL server;
production MySQL still needs the deployment smoke test.
"""
import concurrent.futures
from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import maintenance_store as ms


class MemoryMySQL:
    def __init__(self):
        self.lock = threading.RLock()
        self.cn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self.cn.row_factory = sqlite3.Row
        self.calls = []
        self.fail_next_write = False
        # Use the reference schema for the in-memory dialect double; the
        # production DDL contract is checked separately below.
        with tempfile.TemporaryDirectory() as tmp:
            reference = ms.MaintenanceStore(os.path.join(tmp, "reference.db"), backend="sqlite")
            for (sql,) in reference._conn().execute("SELECT sql FROM sqlite_master WHERE type='table' AND name LIKE 'maintenance_%'").fetchall():
                self.cn.execute(sql)
            reference._local.conn.close()

    @contextmanager
    def connect(self, name):
        assert name == "maintenance"
        with self.lock:
            cn = Connection(self)
            cur = cn.cursor()
            try:
                yield cn
            finally:
                cur.close()

    @contextmanager
    def tx(self, name):
        with self.lock:
            cn = Connection(self)
            cn.execute("BEGIN IMMEDIATE")
            try:
                yield cn, cn.cur
            except BaseException:
                cn.execute("ROLLBACK")
                raise
            else:
                cn.execute("COMMIT")
            finally:
                cn.cur.close()

    def execute_ddl(self, name, statements):
        assert statements is ms.MYSQL_DDL


class Cursor:
    def __init__(self, db):
        self.db = db
        self.cur = db.cn.cursor()
        self.failed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.cur.close()

    def execute(self, sql, args=()):
        assert "?" not in sql
        self.db.calls.append((sql, args))
        if re.match(r"\s*(?:INSERT|UPDATE|DELETE)", sql, re.I):
            if self.db.fail_next_write:
                self.db.fail_next_write = False
                self.failed = True
                raise RuntimeError("injected write failure")
        # Rebuild equivalent SQLite upserts so the same business code runs.
        sql = sql.replace("INSERT IGNORE", "INSERT OR IGNORE")
        if "ON DUPLICATE KEY UPDATE " in sql:
            prefix, update = sql.split("ON DUPLICATE KEY UPDATE ", 1)
            update = re.sub(r"VALUES\(([^()]*)\)", r"excluded.\1", update)
            sql = prefix + "ON CONFLICT DO UPDATE SET " + update
        sql = sql.replace("DATE(FROM_UNIXTIME(resolved_at))", "date(resolved_at,'unixepoch','localtime')")
        sql = sql.replace(" FOR UPDATE", "")
        sql = sql.replace("rt_maintenance_", "maintenance_").replace("%s", "?")
        if "information_schema.statistics" in sql:
            # Simulate an already-indexed production schema for the dialect double.
            self.cur.execute("SELECT 1 WHERE 0", ())
        elif re.match(r"\s*ALTER TABLE .* ADD INDEX ", sql, re.I):
            self.cur.execute("SELECT 1 WHERE 0", ())
        else:
            self.cur.execute(sql, args)
        return self

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()

    def __iter__(self):
        return iter(self.cur.fetchall())

    @property
    def rowcount(self):
        return self.cur.rowcount


class Connection:
    def __init__(self, db):
        self.db = db
        self.cur = Cursor(db)

    def cursor(self):
        return self.cur

    def execute(self, sql, args=()):
        return self.cur.execute(sql, args)


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.db = MemoryMySQL()
        self.patches = patch.multiple(ms.runtime_db, connect=self.db.connect, tx=self.db.tx,
                                     execute_ddl=self.db.execute_ddl,
                                     params=lambda sql: sql.replace("?", "%s"),
                                     table=lambda name: "rt_" + name)
        self.patches.start()
        self.addCleanup(self.patches.stop)

    def store(self):
        return ms.MaintenanceStore(backend="mysql")

    def incident(self, store=None, key="1"):
        store = store or self.store()
        return store.ingest(source="test", source_key=key, fingerprint="f" + key,
                            category="pod", resource="g", summary="down")

    def test_backend_selection_and_no_sqlite_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(ms, "DB_PATH", os.path.join(tmp, "default.db")):
                self.assertEqual(ms.MaintenanceStore().backend, "sqlite")
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "mysql"}, clear=True):
            with patch.object(ms, "DB_PATH", os.path.join(tmp, "default.db")):
                self.assertEqual(ms.MaintenanceStore().backend, "mysql")
            with patch.dict(os.environ, {"YATTERRA_MAINTENANCE_BACKEND": "sqlite"}):
                self.assertEqual(ms.MaintenanceStore(os.path.join(tmp, "override.db"), backend="sqlite").backend, "sqlite")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "absent.db"
            self.store().list_incidents()
            self.assertFalse(path.exists())
        self.assertEqual(set(ms.MYSQL_TABLES), set(re.findall(r"CREATE TABLE IF NOT EXISTS rt_(\w+)", " ".join(ms.MYSQL_DDL))))

    def test_ingest_dedup_reopen_recover_and_optimistic_version(self):
        store = self.store()
        iid = self.incident()
        self.assertEqual(iid, self.incident())
        self.assertEqual(store.detail(iid)["incident"]["observation_count"], 1)
        other = store.ingest(source="other", source_key="2", fingerprint="f2", category="pod", resource="g", summary="down")
        self.assertEqual(other, iid)
        store.ingest(source="test", source_key="1", fingerprint="f1", category="pod", resource="g", summary="up", kind="recovery", resolved=True)
        self.assertEqual(store.get_incident(iid)["status"], "open")
        store.ingest(source="other", source_key="2", fingerprint="f2", category="pod", resource="g", summary="up", kind="recovery", resolved=True)
        self.assertEqual(store.get_incident(iid)["status"], "resolved")
        self.incident(store)
        self.assertEqual(store.get_incident(iid)["status"], "open")
        version = store.get_incident(iid)["version"]
        self.assertTrue(store.update_incident(iid, version, plan={"a": 1}))
        self.assertFalse(store.update_incident(iid, version, status="planned"))
        self.assertIn("incident_updated", [e["kind"] for e in store.events(iid)])

    def test_single_winner_lease_and_conditional_update_release(self):
        store = self.store()
        iid = self.incident()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(lambda _: store.claim(iid), range(16))), 1)
        self.assertFalse(store.claim(iid, expected_status="planned"))
        version = store.get_incident(iid)["version"]
        self.assertTrue(store.update_incident(iid, version, status="planned"))
        self.assertTrue(store.claim(iid, expected_status="planned"))
        claim_sql = [sql for sql, _ in self.db.calls if "FOR UPDATE" in sql]
        self.assertTrue(claim_sql)

    def test_state_event_atomic_on_write_failure(self):
        store = self.store()
        iid = self.incident()
        self.db.fail_next_write = True
        # Fail the event insert, after the state update succeeds.
        original = Cursor.execute
        def fail_event(cur, sql, args=()):
            if sql.startswith("INSERT INTO rt_maintenance_events"):
                cur.db.fail_next_write = True
            return original(cur, sql, args)
        with patch.object(Cursor, "execute", fail_event):
            with self.assertRaises(RuntimeError):
                store.update_incident(iid, store.get_incident(iid)["version"], status="planned")
        self.assertEqual(store.get_incident(iid)["status"], "open")
        self.assertNotIn("incident_updated", [e["kind"] for e in store.events(iid)])

    def test_budget_breaker_cooldown_and_concurrency(self):
        store = self.store()
        iid = self.incident()
        store.set_control("budgets", dict(ms.DEFAULT_BUDGETS, daily_restarts=3))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            wins = list(pool.map(lambda _: store.reserve(iid, restarts=1)[0], range(12)))
        self.assertEqual(sum(wins), 3)
        self.assertEqual(store.budgets()["used"]["restarts"], 3)
        self.assertFalse(store.reserve(iid, restarts=1)[0])
        store.set_cooldown("g", 60, "wait")
        self.assertFalse(store.guard("g", iid)[0])
        store.open_breaker("global", 60, "stop")
        self.assertFalse(store.guard("g", iid)[0])
        self.assertFalse(store.reserve(iid, runs=1)[0])
        store.reset_breaker("global")
        store.set_cooldown("g", 0, "clear")
        self.assertTrue(store.guard("g", iid)[0])
        self.assertEqual(store.overview()["resolved_today"], 0)

    def test_run_lifecycle_recovery_and_harness_rollback(self):
        store = self.store()
        iid = self.incident()
        rid = store.create_run(iid, "remediate", "executing")
        self.assertTrue(store.start_run(rid))
        store.recover()
        self.assertEqual(store.detail(iid)["runs"][0]["status"], "interrupted")
        self.assertCountEqual([e["kind"] for e in store.events() if e["kind"].startswith("run_")], ["run_started", "run_queued"])
        self.assertFalse(store.finish_run(rid, "succeeded"))
        rev, _ = store.save_harness_revision("h", {"a": 1}, activate=True)
        self.assertEqual(store.list_harnesses()[0]["status"], "active")
        with self.assertRaises(ValueError):
            store.activate_harness("h", rev + 1)
        self.assertEqual(store.list_harnesses()[0]["status"], "active")

    def test_mysql_list_batches_observation_counts(self):
        store = self.store()
        first = self.incident(store, "1")
        second = self.incident(store, key="2")
        # Force distinct correlation keys so these are separate incidents.
        second = store.ingest(source="test", source_key="3", fingerprint="f3",
                              category="other", resource="h", summary="down")
        store.ingest(source="other", source_key="4", fingerprint="f4", category="other",
                     resource="h", summary="down")
        self.db.calls.clear()
        rows = store.list_incidents(limit=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["id"]: r["observation_count"] for r in rows}, {first: 2, second: 2})
        count_queries = [(sql, args) for sql, args in self.db.calls
                         if "count(*)" in sql and "GROUP BY incident_id" in sql]
        self.assertEqual(len(count_queries), 1)
        self.assertEqual(len(count_queries[0][1]), 2)
        self.assertFalse(any("WHERE incident_id=" in sql and "GROUP BY" not in sql
                             for sql, _ in self.db.calls))
        self.db.calls.clear()
        self.assertEqual(store.list_incidents(limit=0), [])
        self.assertFalse(any("count(*)" in sql for sql, _ in self.db.calls))
        self.assertEqual(store.detail(first)["incident"]["observation_count"], 2)

    def test_sqlite_list_keeps_per_incident_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ms.MaintenanceStore(os.path.join(tmp, "maintenance.db"), backend="sqlite")
            iid = store.ingest(source="test", source_key="1", fingerprint="f1",
                               category="pod", resource="g", summary="down")
            self.assertEqual(store.list_incidents()[0]["observation_count"], 1)
            self.assertEqual(store.list_incidents(limit=0), [])
            self.assertEqual(store.get_incident(iid)["status"], "open")

    def test_mysql_missing_indexes_added_existing_skipped(self):
        added = []
        class Cur:
            def __init__(self, existing=()):
                self.existing = set(existing)
            def execute(self, sql, args=()):
                if "information_schema.statistics" in sql:
                    self.exists = (args[0], args[1]) in self.existing
                else:
                    added.append((sql, args))
            def fetchone(self):
                return (1,) if self.exists else None
        cur = Cur()
        ms._mysql_indexes(cur)
        self.assertEqual(len(added), len(ms.MYSQL_INDEXES))
        self.assertEqual({sql.split(" ADD INDEX ")[1].split(" ")[0] for sql, _ in added},
                         {name for _, name, _ in ms.MYSQL_INDEXES})
        added.clear()
        cur = Cur((ms.runtime_db.table(table), name) for table, name, _ in ms.MYSQL_INDEXES)
        ms._mysql_indexes(cur)
        self.assertEqual(added, [])

    def test_mysql_upsert_contract(self):
        store = self.store()
        store.set_control("mode", "auto")
        self.assertEqual(store.control("mode"), "auto")
        sql, args = next((sql, args) for sql, args in reversed(self.db.calls) if "INSERT INTO rt_maintenance_control" in sql)
        self.assertIn("INSERT INTO rt_maintenance_control", sql)
        self.assertIn("ON DUPLICATE KEY UPDATE value=VALUES(value)", sql)
        self.assertNotIn("?", sql)
        self.assertIsInstance(store._conn().execute("SELECT 1").fetchone()[0], int)


if __name__ == "__main__":
    unittest.main()
