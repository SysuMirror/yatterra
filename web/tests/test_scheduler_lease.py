"""PostgreSQL-backed scheduler singleton lease tests."""
import os
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import scheduler_lease


def _dsn():
    explicit = (os.environ.get("YATTERRA_TEST_PG_URL") or "").strip()
    if explicit:
        return explicit
    try:
        import control_db
        return control_db.build_dsn_from_env()
    except Exception:
        return None


DSN = _dsn()


@unittest.skipUnless(DSN, "control PostgreSQL not configured")
class SchedulerLeasePostgres(unittest.TestCase):
    def setUp(self):
        self.name = "test.scheduler." + uuid.uuid4().hex

    def tearDown(self):
        try:
            import control_db
            with control_db.connection(DSN) as conn:
                with control_db.transaction(conn):
                    with control_db.cursor(conn) as cur:
                        cur.execute("DELETE FROM singleton_lease WHERE name=%s", (self.name,))
        except Exception:
            pass

    def test_exclusive_acquire_release_and_renew(self):
        a = scheduler_lease.SchedulerLease(self.name, owner="node-a", lease_seconds=30, dsn=DSN)
        b = scheduler_lease.SchedulerLease(self.name, owner="node-b", lease_seconds=30, dsn=DSN)
        a.acquire()
        with self.assertRaises(scheduler_lease.LeaseUnavailable):
            b.acquire()
        self.assertTrue(a.renew())
        self.assertTrue(a.release())
        b.acquire()
        self.assertTrue(b.renew())
        # Old owner's renew must not resurrect a released/reassigned lease.
        self.assertFalse(a.renew())

    def test_wrong_token_cannot_renew_or_release(self):
        a = scheduler_lease.SchedulerLease(self.name, owner="node-a", lease_seconds=30, dsn=DSN)
        a.acquire()
        original = a.token
        a.token = str(uuid.uuid4())
        self.assertFalse(a.renew())
        self.assertFalse(a.release())
        a.token = original
        self.assertTrue(a.renew())


if __name__ == "__main__":
    unittest.main()
