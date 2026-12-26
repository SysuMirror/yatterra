import os
import tempfile
import unittest
from unittest.mock import patch

import runtime_db
from scripts.migrate_runtime_sqlite import backup, import_rows


class RuntimeDbTests(unittest.TestCase):
    def test_backend_selection(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runtime_db.backend("fleet"), "sqlite")
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "mysql"}, clear=True):
            self.assertEqual(runtime_db.backend("fleet"), "mysql")
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "mysql", "YATTERRA_FLEET_BACKEND": "sqlite"}, clear=True):
            self.assertEqual(runtime_db.backend("fleet"), "sqlite")
        with patch.dict(os.environ, {"YATTERRA_DB_BACKEND": "other"}, clear=True):
            with self.assertRaises(ValueError):
                runtime_db.backend("fleet")

    def test_table_validation(self):
        self.assertEqual(runtime_db.table("fleet_samples"), "rt_fleet_samples")
        with self.assertRaises(ValueError):
            runtime_db.table("x; DROP TABLE users")

    def test_backup_and_dry_run(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            source = os.path.join(d, "fleet.db")
            db = sqlite3.connect(source)
            db.execute("CREATE TABLE fleet_samples(host TEXT, ts INTEGER, payload TEXT)")
            db.execute("INSERT INTO fleet_samples VALUES ('h', 1, '{}')")
            db.commit(); db.close()
            saved, digest = backup(source, __import__('pathlib').Path(d) / "backups")
            self.assertTrue(os.path.exists(saved))
            self.assertEqual(len(digest), 64)
            class Module:
                __name__ = "fleet_store"
                MYSQL_DDL = ()
            summary = import_rows(source, Module(), apply=False)
            self.assertEqual(summary, {"fleet_samples": 1})


if __name__ == "__main__":
    unittest.main()
