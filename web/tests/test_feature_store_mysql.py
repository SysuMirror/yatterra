"""MySQL feature-store contract tests using an in-memory dialect adapter.

The adapter executes emitted MySQL against SQLite, so these tests exercise the
real store's backend selection, SQL generation, transactions and read path
without requiring a running MySQL server.
"""
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import feature_store as fs
try:
    from .test_feature_store import _group, _platform
except ImportError:
    from test_feature_store import _group, _platform


class SQLiteCursor:
    def __init__(self, cn):
        self.cn = cn
        self.row_factory = sqlite3.Row

    def execute(self, sql, args=()):
        sql = sql.replace("rt_", "")
        sql = sql.replace("ON DUPLICATE KEY UPDATE", "ON CONFLICT DO UPDATE SET")
        sql = re.sub(r"%\((\w+)\)s", r":\1", sql).replace("%s", "?")
        sql = sql.replace("ENGINE=InnoDB", "")
        # SQLite JSON affinity is enough for this contract test.
        return self.cn.execute(sql, args)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ResultCursor(SQLiteCursor):
    def execute(self, sql, args=()):
        self.cur = super().execute(sql, args)
        return self

    def fetchall(self):
        return [dict(r) for r in self.cur.fetchall()]


class Connection:
    def __init__(self, path):
        self.cn = sqlite3.connect(path)
        self.cn.row_factory = sqlite3.Row

    def cursor(self):
        return ResultCursor(self.cn)


class MySQLContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "features.db")
        self.store = fs.FeatureStore(self.path)
        self.now = 1_700_000_000.0

    @contextmanager
    def tx(self, name):
        cn = Connection(self.path)
        try:
            yield cn, cn.cursor()
            cn.cn.commit()
        except BaseException:
            cn.cn.rollback()
            raise
        finally:
            cn.cn.close()

    @contextmanager
    def connect(self, name):
        cn = Connection(self.path)
        try:
            yield cn
        finally:
            cn.cn.close()

    def ddl(self, name, statements):
        with self.connect(name) as cn, cn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)

    def rows(self, table):
        with self.connect("feature") as cn, cn.cursor() as cur:
            cur.execute("SELECT * FROM " + table)
            return cur.fetchall()

    def test_executemany_uses_native_cursor_call(self):
        cur = Mock()
        db = fs._MySQLDB(cur)
        rows = [("g1", 1.0), ("g2", 2.0)]
        result = db.executemany(
            "INSERT INTO feat_samples(group_name, ts) VALUES (?, ?) "
            "ON CONFLICT(group_name, ts) DO UPDATE SET ts=excluded.ts", rows)
        self.assertIs(result, db)
        cur.executemany.assert_called_once_with(
            "INSERT INTO rt_feat_samples(group_name, ts) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE ts=ts", rows)
        cur.execute.assert_not_called()
        db.executemany("INSERT INTO feat_samples(group_name, ts) VALUES (?, ?)", [])
        self.assertEqual(cur.executemany.call_count, 2)

    def test_mysql_indexes_only_add_missing(self):
        cur = Mock()
        cur.fetchone.side_effect = [None, (1,)]
        fs._mysql_indexes(cur)
        cur.execute.assert_any_call(
            "ALTER TABLE rt_feat_daily ADD INDEX feat_daily_day_group (day_start,group_name)")
        alters = [call for call in cur.execute.call_args_list
                  if call.args[0].startswith("ALTER TABLE")]
        self.assertEqual(len(alters), 1)

    def test_selection_and_ddl(self):
        self.assertEqual(fs.runtime_db.backend("feature"), "sqlite")
        self.assertEqual(len(fs.MYSQL_DDL), 6)
        self.assertEqual(set(fs.MYSQL_TABLES), {
            "feat_samples", "feat_hourly", "feat_daily",
            "feat_pressure_samples", "feat_pressure_hourly", "feat_pressure_daily"})
        with patch.dict(os.environ, {"YATTERRA_FEATURE_BACKEND": "mysql"}):
            self.assertEqual(fs.FeatureStore().backend, "mysql")
            with patch.object(fs.runtime_db, "execute_ddl", self.ddl), \
                patch.object(fs.runtime_db, "connect", self.connect), \
                patch.object(fs, "_mysql_indexes", lambda cur: None):
                self.store.initialize()
        for table in fs.MYSQL_TABLES:
            self.assertTrue(self.rows(table) == [])

    def test_rollups_replay_json_null_and_reads(self):
        with patch.dict(os.environ, {"YATTERRA_FEATURE_BACKEND": "mysql"}), \
                patch.object(fs.runtime_db, "tx", self.tx), \
                patch.object(fs.runtime_db, "connect", self.connect), \
                patch.object(fs.runtime_db, "execute_ddl", self.ddl), \
                patch.object(fs, "_mysql_indexes", lambda cur: None):
            self.store.initialize()
            p = _platform(self.now)
            p["gpu_avg"] = None
            p["meta"] = "{}"
            tick = ([_group(self.now)], p)
            self.store.write_tick(*tick, self.now, self.now - 30)
            self.store.write_tick(*tick, self.now, self.now - 30)
            h = self.rows("feat_hourly")[0]
            self.assertAlmostEqual(h["cpu_core_seconds"], 60.0)
            self.assertEqual(h["n_samples"], 1)
            ph = self.rows("feat_pressure_hourly")[0]
            self.assertIsNone(ph["gpu_avg"])
            self.assertAlmostEqual(json.loads(ph["level_seconds"])["cpu"]["high"], 30.0)
            ser = self.store.series("g1", self.now, self.now + 3600)
            self.assertAlmostEqual(ser[0]["core_hours"], 60 / 3600, places=4)
            total, per = self.store.summary(self.now, self.now + 3600)
            self.assertEqual(total[0]["n_samples"], 1)
            self.assertEqual(per[0]["group_name"], "g1")
            pressure = self.store.pressure_series(self.now, self.now + 3600)
            self.assertIsNone(pressure[0]["gpu_avg"])

    def test_retention(self):
        with patch.dict(os.environ, {"YATTERRA_FEATURE_BACKEND": "mysql"}), \
                patch.object(fs.runtime_db, "tx", self.tx), \
                patch.object(fs.runtime_db, "execute_ddl", self.ddl), \
                patch.object(fs, "_mysql_indexes", lambda cur: None):
            self.store.initialize()
            self.store.write_tick([_group(self.now)], _platform(self.now), self.now, None)
            future = self.now + fs.RETENTION_RAW + 100
            self.store.write_tick([], None, future, None)
            self.assertEqual(self.rows("feat_samples"), [])
            self.assertEqual(self.rows("feat_pressure_samples"), [])
            self.assertTrue(self.rows("feat_hourly"))


if __name__ == "__main__":
    unittest.main()
