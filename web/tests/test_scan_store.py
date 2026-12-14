import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["YATTERRA_SCAN_DISABLED"] = "1"

import scan_svc


def finding(fp="abc", severity="high", **kw):
    f = scan_svc._mk("danger/eval", severity, "eval", "/tmp/a.py", 1,
                     "eval(x)", "detail", scope="pod-a")
    f["fingerprint"] = fp
    f.update(kw)
    return f


class SQLiteStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = scan_svc.DB_PATH
        scan_svc.DB_PATH = os.path.join(self.tmp.name, "scan.db")
        self.env = patch.dict(os.environ, {"YATTERRA_SCAN_BACKEND": "sqlite",
                                          "YATTERRA_DB_BACKEND": "sqlite"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        scan_svc.DB_PATH = self.old_path
        self.tmp.cleanup()

    def test_default_backend_and_roundtrip(self):
        scan_svc.init_db()
        self.assertEqual(scan_svc._table("run"), "scan_run")
        n_new, hi = scan_svc._persist([finding(), finding()], 100.0)
        self.assertEqual((n_new, len(hi)), (1, 1))
        n_new, hi = scan_svc._persist([finding(severity="low")], 200.0)
        self.assertEqual((n_new, hi), (0, []))
        row = scan_svc.list_findings(scope="pod-a", confidence="rule")["items"][0]
        self.assertEqual((row["first_seen"], row["last_seen"], row["severity"]),
                         (100.0, 200.0, "low"))
        self.assertEqual(scan_svc.category_summary()[0]["category"], "danger")
        self.assertEqual(scan_svc.scope_summary()[0]["total"], 1)
        scan_svc.set_status("abc", "ignored")
        scan_svc._persist([finding(severity="critical")], 300.0)
        row = scan_svc.list_findings()["items"][0]
        self.assertEqual((row["status"], row["severity"], row["last_seen"]),
                         ("ignored", "low", 300.0))

    def test_auto_resolve_and_llm_verdict(self):
        scan_svc.init_db()
        scan_svc._persist([finding("static"), finding("llm", check="llm/issue",
                           source="llm", category="llm")], 1.0)
        scan_svc._auto_resolve([])
        statuses = {r["fingerprint"]: r["status"] for r in scan_svc.list_findings()["items"]}
        self.assertEqual(statuses, {"static": "resolved", "llm": "open"})
        self.assertTrue(scan_svc.apply_llm_verdict("static", "false_positive", reason="ok"))
        self.assertEqual(scan_svc.list_findings(status="ignored")["total"], 1)
        self.assertFalse(scan_svc.apply_llm_verdict("missing", "uncertain"))

    def test_run_ids_filters_and_history(self):
        scan_svc.init_db()
        scan_svc._persist([finding("a", source="static+llm"),
                           finding("b", confidence="secret-file", source="static")], 1.0)
        self.assertEqual(scan_svc.list_findings(source="llm")["total"], 1)
        self.assertEqual(scan_svc.list_findings(confidence="memo")["total"], 1)
        with patch.object(scan_svc, "SCANS", {"code": lambda: [finding("a")]}), \
             patch.object(scan_svc, "_alert_new"), patch.object(scan_svc, "_audit"):
            r1 = scan_svc.run_scan(trigger="test")
            r2 = scan_svc.run_scan(trigger="test")
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertGreater(r2["run_id"], r1["run_id"])
        self.assertEqual(scan_svc.latest_run()["id"], r2["run_id"])
        self.assertEqual(scan_svc.history()[0]["trigger"], "test")
        self.assertEqual(scan_svc.summary()["total"], 1)

    def test_backend_selection(self):
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "mysql"}), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YATTERRA_SCAN_BACKEND", None)
            self.assertEqual(scan_svc._table("run"), "rt_scan_run")
            with patch.dict(os.environ, {"YATTERRA_SCAN_BACKEND": "sqlite"}):
                self.assertFalse(scan_svc._mysql())
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "bad", "YATTERRA_SCAN_BACKEND": ""}):
            with self.assertRaises(ValueError):
                scan_svc._mysql()


class MySQLContractTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"YATTERRA_SCAN_BACKEND": "mysql"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_migration_exports_and_mysql_sql(self):
        self.assertEqual(scan_svc.MYSQL_TABLES, ("scan_run", "scan_finding", "credential_exposure"))
        ddl = " ".join(scan_svc.MYSQL_DDL)
        self.assertIn("rt_scan_run", ddl)
        self.assertIn("BIGINT", ddl)
        self.assertIn("AUTO_INCREMENT", ddl)
        self.assertIn("rt_scan_finding", ddl)
        self.assertIn("PRIMARY KEY", ddl)
        with patch.object(scan_svc, "init_db"), patch.object(scan_svc, "_read",
                return_value=[{"category": "danger", "c": 2}]) as read:
            self.assertEqual(scan_svc.category_summary()[0]["n"], 2)
            self.assertIn("SUBSTRING_INDEX", read.call_args.args[0])
            self.assertIn("rt_scan_finding", read.call_args.args[0])
        with patch.object(scan_svc, "init_db"), patch.object(scan_svc, "_read",
                return_value=[{"fingerprint": "stale"}]), patch.object(scan_svc, "_write") as write:
            scan_svc._auto_resolve([finding("current")])
            self.assertIn("rt_scan_finding", write.call_args.args[0])
            self.assertIn("status='resolved'", write.call_args.args[0])

    def test_upsert_insert_update_and_ignored(self):
        class Cursor:
            def __init__(self):
                self.rowcount = 1
                self.status = "open"
                self.calls = []
                self.duplicate = False

            def fetchone(self):
                return {"status": self.status}

            def execute(self, sql, args):
                self.calls.append((sql, args))
                if sql.startswith("SELECT status"):
                    return
                if "INSERT IGNORE" in sql:
                    self.rowcount = 0 if self.duplicate else 1
                    self.duplicate = True
                    return
                self.rowcount = 1

        cur = Cursor()
        cm = patch("scan_svc.runtime_db.tx")
        with cm as tx:
            tx.return_value.__enter__.return_value = (None, cur)
            n_new, hi = scan_svc._persist([finding()], 1.0)
            self.assertEqual((n_new, len(hi)), (1, 1))
            self.assertIn("INSERT IGNORE", cur.calls[0][0])
            cur.status = "open"
            cur.rowcount = 2
            n_new, hi = scan_svc._persist([finding(severity="low")], 2.0)
            self.assertEqual((n_new, hi), (0, []))
            self.assertIn("last_seen=%s", cur.calls[-1][0])
            cur.status = "ignored"
            scan_svc._persist([finding(severity="critical")], 3.0)
            self.assertEqual(cur.calls[-1][0], "UPDATE rt_scan_finding SET last_seen=%s WHERE fingerprint=%s")

    def test_query_and_write_placeholder_adaptation(self):
        class Cursor:
            def __init__(self):
                self.executed = None
                self.lastrowid = 1
                self.status = "open"
                self.rowcount = 1

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, sql, args):
                self.executed = (sql, args)

            def fetchone(self):
                return {"status": self.status}

            def fetchall(self):
                return [{"ok": 1}]

        cur = Cursor()
        cn = type("CN", (), {"cursor": lambda self: cur})()
        with patch("scan_svc.runtime_db.connect") as connect:
            connect.return_value.__enter__.return_value = cn
            self.assertEqual(scan_svc._read("SELECT * FROM x WHERE a=?", (1,)), [{"ok": 1}])
        self.assertEqual(cur.executed, ("SELECT * FROM x WHERE a=%s", (1,)))
        with patch("scan_svc.runtime_db.tx") as tx:
            tx.return_value.__enter__.return_value = (None, cur)
            self.assertEqual(scan_svc._write("UPDATE x SET a=? WHERE b=?", (1, 2)), 1)
        self.assertEqual(cur.executed, ("UPDATE x SET a=%s WHERE b=%s", (1, 2)))


if __name__ == "__main__":
    unittest.main()
