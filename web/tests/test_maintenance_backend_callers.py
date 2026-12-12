"""Maintenance ingestion/API/learning callers must use repository methods."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import maintenance_ingest
import maintenance_learning
from maintenance_store import MaintenanceStore


class ReaderStore:
    def ingest(self, **observation):
        self.observation = observation


class CallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "maintenance.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_scan_adapter_reads_sqlite_without_opening_maintenance_connection(self):
        path = os.path.join(self.tmp.name, "scan.db")
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE scan_finding(fingerprint TEXT,title TEXT,severity TEXT,status TEXT,last_seen REAL,scope TEXT,snippet TEXT)")
            conn.execute("INSERT INTO scan_finding VALUES('f','finding','warning','open',1,'pod','secret')")
        reader = ReaderStore()
        self.assertEqual(maintenance_ingest.ingest_scan(reader, path), 1)
        self.assertNotIn("snippet", reader.observation["evidence"])

    def test_pwa_adapter_uses_sqlite_source_rows(self):
        path = os.path.join(self.tmp.name, "pwa.db")
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE pod_alert_state(group_name TEXT,healthy INTEGER,intentional_zero INTEGER,bad_streak INTEGER,updated REAL)")
            conn.execute("INSERT INTO pod_alert_state VALUES('g',0,0,5,1)")
        reader = ReaderStore()
        self.assertEqual(maintenance_ingest.ingest_pwa(reader, path), 1)
        self.assertEqual(reader.observation["severity"], "critical")
        self.assertFalse(reader.observation["resolved"])

    def test_scan_mysql_adapter_uses_runtime_backend(self):
        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, sql, args=()):
                self.sql = sql

            def fetchall(self):
                return [{"fingerprint": "f", "title": "finding", "severity": "warning",
                         "status": "resolved", "scope": "pod"}]

        class Connection:
            def cursor(self):
                return Cursor()

        class Runtime:
            @staticmethod
            def backend(name):
                return "mysql"

            @staticmethod
            def table(name):
                return "rt_" + name

            def connect(self, name):
                return self

            def __enter__(self):
                return Connection()

            def __exit__(self, *args):
                pass

        runtime = Runtime()
        reader = ReaderStore()
        with patch.object(maintenance_ingest.runtime_db, "backend", runtime.backend), \
             patch.object(maintenance_ingest.runtime_db, "table", runtime.table), \
             patch.object(maintenance_ingest.runtime_db, "connect", runtime.connect):
            self.assertEqual(maintenance_ingest.ingest_scan(reader, "/missing/scan.db"), 1)
        self.assertTrue(reader.observation["resolved"])

    def test_learning_queries_do_not_require_new_store_api(self):
        iid = self.store.ingest(source="test", source_key="1", fingerprint="f",
                                category="service", resource="g", summary="down")
        rid = self.store.create_run(iid, "remediate", "executing", request={"actions": [{"op": "restart", "target": "g"}]})
        incident = self.store.get_incident(iid)
        for n in range(3):
            maintenance_learning.record_outcome(self.store, dict(incident, id=f"i{n}"),
                                                "restart:g", outcome="failed")
        self.assertTrue(maintenance_learning.summary(self.store, "f", "service")[0]["quarantine_suggested"])

    def test_open_incidents_query_does_not_use_raw_connection(self):
        self.store.ingest(source="podwatch", source_key="a", fingerprint="f",
                          category="service", resource="g", summary="down")
        rows = maintenance_ingest._open_incidents(self.store, "podwatch", 10)
        self.assertEqual(rows[0]["source_key"], "a")


if __name__ == "__main__":
    unittest.main()
