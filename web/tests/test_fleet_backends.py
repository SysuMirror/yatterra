"""Fleet runtime backend selection and explicit MySQL SQL contract."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fleet_monitor as fleet


class Cursor:
    def __init__(self):
        self.calls = []
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, args=()):
        self.calls.append((sql, args))

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self):
        self.cur = Cursor()

    def cursor(self):
        return self.cur


class FleetBackendTests(unittest.TestCase):
    def setUp(self):
        self.cn = Connection()
        self.ddl = []
        self.connections = []

        @contextmanager
        def connect(name):
            self.connections.append(('connect', name))
            yield self.cn

        @contextmanager
        def tx(name):
            self.connections.append(('tx', name))
            yield self.cn, self.cn.cur

        self.helpers = patch.multiple(
            fleet.runtime_db, connect=connect, tx=tx,
            execute_ddl=lambda name, statements: self.ddl.append((name, statements)),
            params=lambda sql: sql.replace('?', '%s'),
            table=lambda name: 'rt_' + name)
        self.helpers.start()
        self.addCleanup(self.helpers.stop)

    def test_backend_selection(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(fleet.Store().backend, 'sqlite')
            self.assertEqual(fleet.Store('explicit.db').backend, 'sqlite')
            self.assertEqual(fleet.Store(backend='mysql').backend, 'mysql')
        with patch.dict(os.environ, {'YATTERRA_DB_BACKEND': 'mysql'}, clear=True):
            self.assertEqual(fleet.Store().backend, 'mysql')
            with patch.dict(os.environ, {'YATTERRA_FLEET_BACKEND': 'sqlite'}):
                self.assertEqual(fleet.Store().backend, 'sqlite')
        with patch.dict(os.environ, {'YATTERRA_FLEET_BACKEND': 'bad'}, clear=True):
            with self.assertRaises(ValueError):
                fleet.Store()

    def test_mysql_initialize_schema(self):
        store = fleet.Store(backend='mysql')
        store.initialize()
        self.assertEqual(self.ddl, [('fleet', fleet.MYSQL_DDL)])
        self.assertEqual(fleet.MYSQL_TABLES, ('fleet_samples',))
        self.assertIn('ENGINE=InnoDB', fleet.MYSQL_DDL[0])
        self.assertIn('rt_fleet_samples', fleet.MYSQL_DDL[0])

    def test_mysql_append_upsert_and_prune(self):
        store = fleet.Store(backend='mysql')
        sample = dict(id='local', timestamp=12.5, data=None)
        store.append(sample)
        sql, args = self.cn.cur.calls[-1]
        self.assertIn('INSERT INTO rt_fleet_samples', sql)
        self.assertIn('ON DUPLICATE KEY UPDATE', sql)
        self.assertNotIn('?', sql)
        self.assertEqual(args, ('local', 12.5, json.dumps(sample)))
        store.prune(1000)
        self.assertEqual(self.cn.cur.calls[-1],
                         ('DELETE FROM rt_fleet_samples WHERE ts < %s', (1000 - fleet.RETENTION,)))
        self.assertEqual(self.connections, [('tx', 'fleet'), ('tx', 'fleet')])

    def test_mysql_read_and_history_sql(self):
        store = fleet.Store(backend='mysql')
        self.cn.cur.rows = [{'payload': json.dumps({'id': 'local'})}]
        self.assertEqual(store.latest('local'), {'id': 'local'})
        sql, args = self.cn.cur.calls[-1]
        self.assertEqual(sql, 'SELECT payload FROM rt_fleet_samples WHERE host=%s ORDER BY ts DESC LIMIT 1')
        self.assertEqual(args, ('local',))
        self.cn.cur.rows = []
        self.assertEqual(store.history('local', 0, 100, 10), [])
        sql, args = self.cn.cur.calls[-1]
        self.assertIn('ROW_NUMBER() OVER', sql)
        self.assertIn('COUNT(*) OVER', sql)
        self.assertIn('FLOOR((rn-1)*(%s-1)*1.0/(n-1))', sql)
        self.assertNotIn('?', sql)
        self.assertEqual(args, ('local', 0, 100, 10, 10, 10))
        self.assertEqual(self.connections, [('connect', 'fleet'), ('connect', 'fleet')])

    def test_mysql_does_not_touch_sqlite_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'absent.db'
            store = fleet.Store(path, backend='mysql')
            self.assertEqual(store.latest('local'), None)
            self.assertFalse(path.exists())
            self.assertFalse(path.parent.joinpath('absent.db-wal').exists())

    def test_history_validation_precedes_backend_access(self):
        store = fleet.Store(backend='mysql')
        for args in [('local', 0, 1, 1), ('local', 2, 1, 10), ('local', 0, float('nan'), 10)]:
            with self.assertRaises(ValueError):
                store.history(*args)
        self.assertEqual(self.connections, [])


if __name__ == '__main__':
    unittest.main()
