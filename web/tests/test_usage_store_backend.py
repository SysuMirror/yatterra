"""MySQL usage-store contract tests using a SQLite SQL-dialect adapter.

Exercises the real MySQL write/read path (including ON DUPLICATE KEY UPDATE,
transaction rollback and retention) without requiring a MySQL server.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import usage_store


class Cursor:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, args=()):
        sql = self._translate(sql)
        self.result = self.db.execute(sql, args)
        return self

    def fetchall(self):
        return [dict(r) for r in self.result.fetchall()]

    def executemany(self, sql, values):
        sql = self._translate(sql)
        self.db.executemany(sql, values)

    @staticmethod
    def _translate(sql):
        import re
        sql = sql.replace("%s", "?")
        sql = re.sub(r",?\s*INDEX \w+ \([a-z_]+\)", "", sql)
        sql = sql.replace(" ENGINE=InnoDB DEFAULT CHARSET=utf8mb4", "")
        sql = sql.replace("ON DUPLICATE KEY UPDATE", "ON CONFLICT DO UPDATE SET")
        sql = re.sub(r"(\w+)=VALUES\(\1\)", r"\1=excluded.\1", sql)
        return sql


class Connection:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row

    def cursor(self):
        return Cursor(self.db)


class FakeRuntime:
    def __init__(self, path):
        self.path = path
        self.commits = 0
        self.rollbacks = 0

    @staticmethod
    def params(sql):
        return sql.replace("?", "%s")

    @contextmanager
    def connect(self, name):
        cn = Connection(self.path)
        try:
            yield cn
        finally:
            cn.db.close()

    @contextmanager
    def tx(self, name):
        cn = Connection(self.path)
        cn.db.execute("BEGIN")
        try:
            yield cn, cn.cursor()
            cn.db.commit()
            self.commits += 1
        except BaseException:
            cn.db.rollback()
            self.rollbacks += 1
            raise
        finally:
            cn.db.close()

    def execute_ddl(self, name, statements):
        with self.connect(self.path) as cn, cn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)


class MySQLUsageStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "mysql.db")
        self.runtime = FakeRuntime(self.path)
        self.patch = patch.dict(sys.modules, {"runtime_db": self.runtime})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.env = patch.dict(os.environ, {"YATTERRA_USAGE_BACKEND": "mysql"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = usage_store.UsageStore(self.path)
        self.store.initialize()
        self.now = 1_700_000_000

    def row(self, ts, value=1.25, group="g"):
        row = {c: 0.0 for c in usage_store._INT_COLS}
        row.update(group_name=group, ts=ts, dt=10.0, mem_gib=2.0,
                   gpu_mem_mib=1024.0, gpu_util_sum=3.0,
                   cpu_core_seconds=value, mem_gib_seconds=2.5,
                   gpu_mem_gib_seconds=0.125, gpu_compute_card_seconds=0.25,
                   storage_home_gib_seconds=1.5,
                   storage_minio_gib_seconds=0.75,
                   storage_quota_gib_seconds=4.0)
        return row

    def test_exports_and_backend_selection(self):
        self.assertEqual(usage_store.MYSQL_TABLES,
                         ("usage_samples", "usage_hourly", "usage_daily"))
        self.assertEqual(len(usage_store.MYSQL_DDL), 3)
        self.assertEqual(self.store.backend, "mysql")
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "mysql"}):
            os.environ.pop("YATTERRA_USAGE_BACKEND", None)
            self.assertEqual(usage_store.UsageStore(self.path).backend, "mysql")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(usage_store.UsageStore(self.path).backend, "sqlite")

    def test_replay_and_summary_match_sqlite(self):
        other = usage_store.UsageStore(str(Path(self.tmp.name) / "sqlite.db"))
        other.initialize()
        rows = [self.row(self.now), self.row(self.now + 10, 2.5)]
        for store in (self.store, other):
            store.write_tick(rows, self.now + 10)
            store.write_tick(rows, self.now + 10)
        h = usage_store.hour_of(self.now)
        d = usage_store.day_of(self.now)
        for bucket, start, end in (("hour", h, h + usage_store.HOUR),
                                   ("day", d, d + usage_store.DAY)):
            self.assertEqual(self.store.series("g", start, end, bucket),
                             other.series("g", start, end, bucket))
            self.assertEqual(self.store.summary(start, end, bucket),
                             other.summary(start, end, bucket))
        got = self.store.series("g", h, h + usage_store.HOUR)[0]
        self.assertEqual(got["n_samples"], 2)
        self.assertAlmostEqual(got["cpu_core_seconds"], 3.75)
        self.assertEqual(self.runtime.commits, 4)  # two ticks per backend

    def test_previous_bucket_recomputed(self):
        prev = self.now - usage_store.HOUR
        self.store.write_tick([self.row(prev)], self.now, prev)
        self.store.write_tick([self.row(prev, 9.0)], self.now, prev)
        h = usage_store.hour_of(prev)
        self.assertEqual(self.store.series("g", h, h + usage_store.HOUR)[0]["cpu_core_seconds"], 9.0)

    def test_transaction_rollback_on_rollup_failure(self):
        with patch.object(self.store, "_rollup_hour_mysql", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.store.write_tick([self.row(self.now)], self.now)
        self.assertEqual(self.store.series("g", 0, self.now + 10000), [])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rt_usage_samples").fetchone()[0], 0)
        self.assertEqual(self.runtime.rollbacks, 1)

    def test_retention(self):
        old_raw = self.now - usage_store.RETENTION_RAW - 1
        old_hour = self.now - usage_store.RETENTION_HOURLY - usage_store.HOUR
        old_day = self.now - usage_store.RETENTION_DAILY - usage_store.DAY
        self.store.write_tick([self.row(old_raw)], self.now, None)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO rt_usage_hourly (group_name,hour_start) VALUES ('g',?)", (old_hour,))
            db.execute("INSERT INTO rt_usage_daily (group_name,day_start) VALUES ('g',?)", (old_day,))
        self.store.write_tick([self.row(self.now)], self.now)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rt_usage_samples WHERE ts<?", (self.now - usage_store.RETENTION_RAW,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rt_usage_hourly WHERE hour_start<?", (self.now - usage_store.RETENTION_HOURLY,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rt_usage_daily WHERE day_start<?", (self.now - usage_store.RETENTION_DAILY,)).fetchone()[0], 0)

    def test_decimal_reads_are_floats(self):
        self.store.write_tick([self.row(self.now)], self.now)
        original = self.runtime.connect
        original_fetch = Cursor.fetchall

        class DecimalCursor(Cursor):
            def fetchall(self):
                return [{k: Decimal(str(v)) if isinstance(v, float) else v
                         for k, v in r.items()}
                        for r in original_fetch(self)]

        @contextmanager
        def connect(name):
            with original(name) as cn:
                cn.cursor = lambda: DecimalCursor(cn.db)
                yield cn

        with patch.object(self.runtime, "connect", connect):
            got = self.store.series("g", 0, self.now + 10000)[0]
        self.assertIsInstance(got["cpu_core_seconds"], float)

    def test_empty_tick_is_noop(self):
        self.store.write_tick([], self.now)
        self.assertEqual(self.runtime.commits, 0)


if __name__ == "__main__":
    unittest.main()
