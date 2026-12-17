"""Tests for the distributed control-plane persistence layer.

Pure / fake-driver tests always run (no psycopg2 or PostgreSQL required):
schema shape, DSN construction, migration discovery/flow, parameter
construction, SQL invariants, LeaseLost fencing and idempotent steps/outbox.

Real PostgreSQL tests run only when ``YATTERRA_TEST_PG_URL`` points at a
disposable test database.  Production databases are never contacted: no
``DATABASE_URL`` fallback exists, DSNs matching ``DATABASE_URL`` or
platform-infra hosts are refused, and each run uses a fresh temporary schema.
"""
import ast
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import control_db
import job_queue
import outbox
from job_queue import JobNotFound, JobQueue, LeaseLost

WEB_DIR = Path(__file__).resolve().parents[1]
SCHEMA_SQL_PATH = WEB_DIR / "migrations" / "control" / "0001_init.sql"


# ---------------------------------------------------------------------------
# Fake DB-API objects (enough for psycopg2-style cursor contexts)
# ---------------------------------------------------------------------------
class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._response = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def close(self):
        return None

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if self.conn.script:
            self._response = self.conn.script.pop(0)
        else:
            self._response = None
        return None

    def fetchone(self):
        resp = self._response
        if resp is None:
            return None
        if isinstance(resp, dict):
            if "one" in resp:
                return resp["one"]
            if "rows" in resp:
                return resp["rows"][0] if resp["rows"] else None
            return resp
        if isinstance(resp, list):
            return resp[0] if resp else None
        return resp

    def fetchall(self):
        resp = self._response
        if resp is None:
            return []
        if isinstance(resp, dict):
            if "rows" in resp:
                return list(resp["rows"])
            if "one" in resp:
                return [] if resp["one"] is None else [resp["one"]]
            return [resp]
        if isinstance(resp, list):
            return list(resp)
        return [resp]


class FakeConnection:
    def __init__(self, script=None):
        self.script = list(script or [])
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
        self.autocommit = False

    def cursor(self, *args, **kwargs):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed += 1


def make_queue(script=None):
    conn = FakeConnection(script)
    return JobQueue(factory=lambda: conn), conn


def job_row(**overrides):
    row = {
        "id": str(uuid.uuid4()),
        "kind": "demo",
        "idempotency_key": None,
        "payload": {"x": 1},
        "status": "running",
        "priority": 0,
        "run_after": "sentinel-run-after",
        "attempts": 1,
        "max_attempts": 3,
        "lease_owner": "worker-1",
        "lease_token": str(uuid.uuid4()),
        "lease_until": "sentinel-lease-until",
        "error": None,
        "result": None,
        "cancel_requested": False,
        "cancel_reason": None,
        "created_at": "sentinel-created",
        "updated_at": "sentinel-updated",
        "finished_at": None,
    }
    row.update(overrides)
    return row


def step_row(**overrides):
    row = {
        "id": 1,
        "job_id": str(uuid.uuid4()),
        "step_key": "step-1",
        "status": "succeeded",
        "result": {"value": 1},
        "error": None,
        "created_at": "sentinel-created",
        "updated_at": "sentinel-updated",
    }
    row.update(overrides)
    return row


def outbox_enq_row(**overrides):
    row = {
        "id": 1,
        "event_key": "evt-1",
        "topic": "topic-1",
        "state": "pending",
        "attempts": 0,
        "max_attempts": 5,
        "available_at": "sentinel-available",
        "created_at": "sentinel-created",
    }
    row.update(overrides)
    return row


def outbox_claim_row(**overrides):
    row = {
        "id": 1,
        "event_key": "evt-1",
        "topic": "topic-1",
        "payload": {"n": 1},
        "headers": {},
        "state": "inflight",
        "attempts": 1,
        "max_attempts": 5,
        "lease_owner": "worker-1",
        "lease_token": str(uuid.uuid4()),
        "lease_until": "sentinel-lease-until",
        "created_at": "sentinel-created",
        "updated_at": "sentinel-updated",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# SQL schema / invariants (pure)
# ---------------------------------------------------------------------------
class SchemaSqlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")

    def _match(self, pattern):
        return re.search(pattern, self.sql, re.IGNORECASE | re.DOTALL)

    def test_all_required_tables_exist(self):
        for table in ("schema_migrations", "jobs", "job_steps", "job_events",
                      "outbox", "consumer_inbox", "api_idempotency",
                      "singleton_lease"):
            self.assertRegex(
                self.sql,
                r"CREATE TABLE (IF NOT EXISTS )?%s\s*\(" % re.escape(table),
            )

    def test_jobs_columns_and_types(self):
        for col, typ in (
            ("id", "uuid"),
            ("kind", "text"),
            ("idempotency_key", "text"),
            ("payload", "jsonb"),
            ("status", "text"),
            ("priority", "integer"),
            ("run_after", "timestamptz"),
            ("attempts", "integer"),
            ("max_attempts", "integer"),
            ("lease_owner", "text"),
            ("lease_token", "uuid"),
            ("lease_until", "timestamptz"),
            ("error", "text"),
            ("created_at", "timestamptz"),
            ("updated_at", "timestamptz"),
            ("finished_at", "timestamptz"),
        ):
            self.assertRegex(
                self.sql,
                r"\b%s\s+%s\b" % (re.escape(col), re.escape(typ)),
                "missing jobs.%s %s" % (col, typ),
            )
        self.assertRegex(self.sql, r"status IN \([^)]*'queued'[^)]*'running'"
                                   r"[^)]*'retry_wait'[^)]*'dead'")

    def test_partial_unique_index_prevents_active_duplicate(self):
        m = self._match(
            r"CREATE UNIQUE INDEX jobs_active_idempotency_key_uniq\s+"
            r"ON jobs \(idempotency_key\)\s+WHERE idempotency_key IS NOT NULL"
            r"\s+AND status IN \('queued', 'running', 'retry_wait'\)"
        )
        self.assertIsNotNone(m, "active idempotency partial unique index missing")

    def test_claim_and_reap_indexes(self):
        self.assertIsNotNone(self._match(
            r"CREATE INDEX jobs_claim_idx\s+ON jobs \([^)]*priority DESC"
            r"[^)]*run_after ASC[^)]*\)\s+WHERE status IN \('queued', 'retry_wait'\)"
        ))
        self.assertIsNotNone(self._match(
            r"CREATE INDEX jobs_reap_idx\s+ON jobs \(lease_until\)\s+"
            r"WHERE status = 'running'"
        ))

    def test_steps_unique_and_events_bigserial(self):
        self.assertRegex(self.sql, r"UNIQUE\s*\(job_id,\s*step_key\)")
        events = re.search(
            r"CREATE TABLE job_events\s*\((.*?)\);", self.sql,
            re.IGNORECASE | re.DOTALL)
        self.assertIsNotNone(events)
        self.assertRegex(events.group(1), r"\bid\s+bigserial\s+PRIMARY KEY")
        self.assertRegex(events.group(1), r"job_id\s+uuid")
        self.assertRegex(events.group(1), r"event_type\s+text")
        self.assertRegex(events.group(1), r"created_at\s+timestamptz")
        steps = re.search(
            r"CREATE TABLE job_steps\s*\((.*?)\);", self.sql,
            re.IGNORECASE | re.DOTALL)
        self.assertRegex(steps.group(1), r"\bresult\s+jsonb\b")
        self.assertRegex(steps.group(1), r"\bstatus\s+text\b")

    def test_outbox_consumer_api_singleton_shapes(self):
        outbox_body = re.search(
            r"CREATE TABLE outbox\s*\((.*?)\);", self.sql,
            re.IGNORECASE | re.DOTALL).group(1)
        self.assertRegex(outbox_body, r"event_key\s+text\s+NOT NULL UNIQUE")

        inbox_body = re.search(
            r"CREATE TABLE consumer_inbox\s*\((.*?)\);", self.sql,
            re.IGNORECASE | re.DOTALL).group(1)
        self.assertRegex(inbox_body, r"PRIMARY KEY\s*\(consumer,\s*message_key\)")

        idem_body = re.search(
            r"CREATE TABLE api_idempotency\s*\((.*?)\);", self.sql,
            re.IGNORECASE | re.DOTALL).group(1)
        for col in ("idem_key", "method", "endpoint", "response_status",
                    "response_body", "response_headers"):
            self.assertRegex(idem_body, r"\b%s\b" % col)
        self.assertRegex(idem_body, r"PRIMARY KEY\s*\(idem_key,\s*method,\s*endpoint\)")

        lease_body = re.search(
            r"CREATE TABLE singleton_lease\s*\((.*?)\);", self.sql,
            re.IGNORECASE | re.DOTALL).group(1)
        self.assertRegex(lease_body, r"name\s+text\s+PRIMARY KEY")
        for col in ("owner", "token", "lease_until"):
            self.assertRegex(lease_body, r"\b%s\b" % col)
        self.assertRegex(lease_body, r"token\s+uuid")

        mig_body = re.search(
            r"CREATE TABLE (?:IF NOT EXISTS )?schema_migrations\s*\((.*?)\);",
            self.sql, re.IGNORECASE | re.DOTALL).group(1)
        self.assertRegex(mig_body, r"version\s+text\s+PRIMARY KEY")
        self.assertRegex(mig_body, r"checksum\s+text")
        self.assertRegex(mig_body, r"applied_at\s+timestamptz\s+NOT NULL DEFAULT now\(\)")

    def test_all_timestamp_defaults_use_db_now(self):
        defaults = re.findall(r"DEFAULT\s+([A-Za-z_][A-Za-z0-9_]*(?:\(\))?)",
                              self.sql, re.IGNORECASE)
        self.assertGreaterEqual(defaults.count("now()"), 10)
        for forbidden in ("CURRENT_TIMESTAMP", "clock_timestamp()",
                          "statement_timestamp()", "transaction_timestamp()"):
            self.assertNotIn(forbidden.lower(), self.sql.lower())

    def test_queue_sql_is_db_clock_leased_and_skip_locked(self):
        claim_sql = job_queue.SQL_CLAIM
        self.assertIn("FOR UPDATE SKIP LOCKED", claim_sql)
        self.assertIn("run_after <= now()", claim_sql)
        self.assertIn("now() + make_interval", claim_sql)
        self.assertIn("gen_random_uuid()", claim_sql)
        self.assertIn("attempts = j.attempts + 1", claim_sql)

        for sql in (job_queue.SQL_HEARTBEAT, job_queue.SQL_COMPLETE,
                    job_queue.SQL_FAIL):
            self.assertIn("j.lease_owner = %s", sql)
            self.assertIn("j.lease_token = %s::uuid", sql)
            self.assertIn("j.lease_until > now()", sql)
            self.assertNotIn("clock_timestamp", sql.lower())
        self.assertIn("now() + make_interval", job_queue.SQL_HEARTBEAT)
        self.assertIn("finished_at = now()", job_queue.SQL_COMPLETE)
        self.assertIn("j.attempts >= j.max_attempts", job_queue.SQL_FAIL)
        self.assertIn("'dead'", job_queue.SQL_FAIL)
        self.assertIn("j.cancel_requested", job_queue.SQL_FAIL)

        reap_sql = job_queue.SQL_REAP_EXPIRED
        self.assertIn("j.lease_until <= now()", reap_sql)
        self.assertIn("j.attempts >= j.max_attempts", reap_sql)
        self.assertIn("'retry_wait'", reap_sql)
        self.assertIn("'dead'", reap_sql)
        self.assertIn("'lease expired'", reap_sql)

        self.assertIn("cancel_requested = true", job_queue.SQL_CANCEL)
        self.assertIn("'cancelled'", job_queue.SQL_CANCEL)

        self.assertIn("ON CONFLICT (job_id, step_key) DO NOTHING",
                      job_queue.SQL_STEP_INSERT)
        self.assertNotIn("DO UPDATE", job_queue.SQL_STEP_INSERT)

        self.assertIn("FOR UPDATE SKIP LOCKED", job_queue.SQL_OUTBOX_CLAIM)
        self.assertIn("available_at <= now()", job_queue.SQL_OUTBOX_CLAIM)
        for sql in (job_queue.SQL_OUTBOX_ACK, job_queue.SQL_OUTBOX_FAIL):
            self.assertIn("o.lease_token = %s::uuid", sql)
            self.assertIn("o.lease_until > now()", sql)
            self.assertIn("o.state = 'inflight'", sql)
        self.assertIn("o.lease_until <= now()", job_queue.SQL_OUTBOX_REAP)
        self.assertIn("ON CONFLICT (event_key) DO NOTHING",
                      job_queue.SQL_OUTBOX_ENQUEUE)

    def test_no_local_clock_usage_in_queue_or_outbox(self):
        forbidden_modules = {"time", "datetime"}
        forbidden_calls = {"time", "now", "utcnow", "monotonic",
                           "perf_counter", "localtime", "gmtime"}
        for path in (WEB_DIR / "job_queue.py", WEB_DIR / "outbox.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0],
                                         forbidden_modules,
                                         "%s imports %s" % (path.name, alias.name))
                elif isinstance(node, ast.ImportFrom):
                    root = (node.module or "").split(".")[0]
                    self.assertNotIn(root, forbidden_modules,
                                     "%s imports from %s" % (path.name, node.module))
                elif isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Attribute):
                        self.assertNotIn(
                            func.attr, forbidden_calls,
                            "%s calls .%s() (local clock forbidden)" %
                            (path.name, func.attr))
                    elif isinstance(func, ast.Name):
                        self.assertNotIn(func.id, forbidden_calls)

    def test_no_business_handlers_or_auto_migration_side_effects(self):
        src = (WEB_DIR / "job_queue.py").read_text(encoding="utf-8")
        self.assertNotIn("migrate(", src)
        ctrl = (WEB_DIR / "control_db.py").read_text(encoding="utf-8")
        tree = ast.parse(ctrl)
        # No module-level call to migrate()/status(); only main() invokes them.
        for node in tree.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                self.fail("unexpected import-time call in control_db.py")


# ---------------------------------------------------------------------------
# control_db pure helpers + fake-driven migration flow
# ---------------------------------------------------------------------------
class ControlDbTests(unittest.TestCase):
    def test_database_url_takes_precedence(self):
        env = {
            "DATABASE_URL": "postgresql://u:p@db.example/ctrl",
            "YATTERRA_CONTROL_DB_HOST": "ignored",
            "YATTERRA_CONTROL_DB_DBNAME": "ignored",
            "YATTERRA_CONTROL_DB_USER": "ignored",
        }
        self.assertEqual(control_db.build_dsn_from_env(env),
                         "postgresql://u:p@db.example/ctrl")

    def test_dsn_from_parts_with_quoting(self):
        env = {
            "YATTERRA_CONTROL_DB_HOST": "pg.internal",
            "YATTERRA_CONTROL_DB_PORT": "5432",
            "YATTERRA_CONTROL_DB_DBNAME": "yatterra_control",
            "YATTERRA_CONTROL_DB_USER": "ctrl",
            "YATTERRA_CONTROL_DB_PASSWORD": "p w'x\\y",
            "YATTERRA_CONTROL_DB_SSLMODE": "require",
        }
        dsn = control_db.build_dsn_from_env(env)
        self.assertTrue(dsn.startswith(
            "host='pg.internal' port='5432' dbname='yatterra_control' user='ctrl' "))
        self.assertIn("password='p w\\'x\\\\y'", dsn)
        self.assertIn("sslmode='require'", dsn)

    def test_dsn_aliases_and_optional_fields(self):
        env = {
            "YATTERRA_CONTROL_DB_HOST": "h",
            "YATTERRA_CONTROL_DB_NAME": "alias_db",
            "YATTERRA_CONTROL_DB_USER": "u",
            "YATTERRA_CONTROL_DB_CONNECT_TIMEOUT": "5",
            "YATTERRA_CONTROL_DB_APPLICATION_NAME": "yatterra-test",
        }
        dsn = control_db.build_dsn_from_env(env)
        self.assertIn("dbname='alias_db'", dsn)
        self.assertIn("connect_timeout='5'", dsn)
        self.assertIn("application_name='yatterra-test'", dsn)

    def test_dsn_missing_configuration_raises(self):
        with self.assertRaises(control_db.ControlDbConfigError) as ctx:
            control_db.build_dsn_from_env({})
        self.assertIn("DATABASE_URL", str(ctx.exception))
        self.assertIn("YATTERRA_CONTROL_DB_HOST", str(ctx.exception))

    def test_dsn_partial_configuration_lists_missing(self):
        with self.assertRaises(control_db.ControlDbConfigError) as ctx:
            control_db.build_dsn_from_env({"YATTERRA_CONTROL_DB_HOST": "h"})
        msg = str(ctx.exception)
        self.assertIn("YATTERRA_CONTROL_DB_DBNAME", msg)
        self.assertIn("YATTERRA_CONTROL_DB_USER", msg)

    def test_resolve_dsn_explicit_and_empty(self):
        self.assertEqual(control_db.resolve_dsn("  dbname=x  "), "dbname=x")
        with self.assertRaises(control_db.ControlDbConfigError):
            control_db.resolve_dsn("   ")

    def test_missing_psycopg2_gives_clear_error(self):
        with mock.patch.dict(sys.modules, {"psycopg2": None}):
            with self.assertRaises(control_db.ControlDbUnavailable) as ctx:
                control_db.load_psycopg2()
        self.assertIn("psycopg2", str(ctx.exception))
        self.assertIn("not installed", str(ctx.exception))

    def test_discover_repo_migrations(self):
        migs = control_db.discover_migrations()
        self.assertGreaterEqual(len(migs), 1)
        m = next(x for x in migs if x["version"] == "0001")
        self.assertEqual(m["name"], "init")
        self.assertEqual(m["filename"], "0001_init.sql")
        self.assertEqual(len(m["checksum"]), 64)
        self.assertIn("CREATE TABLE jobs", m["sql"])

    def test_discover_migrations_sorting_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "0002_second.sql").write_text("SELECT 2;", encoding="utf-8")
            (p / "0001_first.sql").write_text("SELECT 1;", encoding="utf-8")
            migs = control_db.discover_migrations(tmp)
            self.assertEqual([m["version"] for m in migs], ["0001", "0002"])
            self.assertEqual([m["name"] for m in migs], ["first", "second"])

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "0001_a.sql").write_text("SELECT 1;", encoding="utf-8")
            (p / "0001_b.sql").write_text("SELECT 2;", encoding="utf-8")
            with self.assertRaises(control_db.MigrationError):
                control_db.discover_migrations(tmp)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "bad_name.sql").write_text("SELECT 1;", encoding="utf-8")
            with self.assertRaises(control_db.MigrationError):
                control_db.discover_migrations(tmp)

    def test_migrate_uses_advisory_lock_and_records_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "0001_init.sql").write_text(
                "CREATE TABLE t1 (id int);", encoding="utf-8")
            conn = FakeConnection(script=[None, None, {"rows": []}, None, None])
            result = control_db.migrate(
                dsn="unused", migrations_dir=tmp, factory=lambda: conn)
            self.assertEqual([a["version"] for a in result["applied"]], ["0001"])
            self.assertEqual(result["skipped"], [])
            sqls = [sql for sql, _ in conn.executed]
            self.assertIn("pg_advisory_lock", sqls[0])
            self.assertEqual(conn.executed[0][1], (control_db.MIGRATION_LOCK_KEY,))
            self.assertTrue(any("CREATE TABLE t1" in s for s in sqls))
            self.assertTrue(any("INSERT INTO schema_migrations" in s for s in sqls))
            self.assertTrue(any("pg_advisory_unlock" in s for s in sqls))
            self.assertEqual(conn.closed, 1)

    def test_migrate_detects_checksum_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "0001_init.sql").write_text(
                "CREATE TABLE t1 (id int);", encoding="utf-8")
            rows = [("0001", "init", "deadbeef", None)]
            conn = FakeConnection(script=[None, None, {"rows": rows}, None])
            with self.assertRaises(control_db.MigrationChecksumError):
                control_db.migrate(
                    dsn="unused", migrations_dir=tmp, factory=lambda: conn)
            sqls = [sql for sql, _ in conn.executed]
            self.assertFalse(any("CREATE TABLE t1" in s for s in sqls))
            self.assertTrue(any("pg_advisory_unlock" in s for s in sqls))

    def test_status_reports_pending_without_writes(self):
        dsn = "postgresql://example/never-connected"
        conn = FakeConnection(script=[
            {"one": ("schema_migrations",)}, {"rows": []}])
        result = control_db.status(dsn=dsn, factory=lambda: conn)
        self.assertEqual(result["applied"], [])
        self.assertEqual([m["version"] for m in result["pending"]], ["0001"])
        self.assertEqual(result["mismatched"], [])
        for sql, _ in conn.executed:
            self.assertTrue(sql.strip().upper().startswith("SELECT"), sql)

    def test_cli_missing_driver_returns_2_with_message(self):
        err = io.StringIO()
        with mock.patch.object(
                control_db, "load_psycopg2",
                side_effect=control_db.ControlDbUnavailable("psycopg2 missing")):
            with redirect_stderr(err):
                code = control_db.main(
                    ["--dsn", "postgresql://example/never", "migrate"])
        self.assertEqual(code, 2)
        self.assertIn("psycopg2 missing", err.getvalue())


# ---------------------------------------------------------------------------
# JobQueue parameter construction / fencing with fake driver
# ---------------------------------------------------------------------------
class JobQueueFakeTests(unittest.TestCase):
    def test_enqueue_returns_id_and_builds_params(self):
        new_id = str(uuid.uuid4())
        q, conn = make_queue([{"one": {"id": new_id}}])
        got = q.enqueue("deploy", {"pod": "p1"}, idempotency_key="key-1",
                        max_attempts=4, priority=7, run_after=2.5)
        self.assertEqual(got, new_id)
        self.assertEqual(len(conn.executed), 1)
        sql, params = conn.executed[0]
        self.assertIn("INSERT INTO jobs", sql)
        self.assertIn("ON CONFLICT (idempotency_key)", sql)
        self.assertIn("now() + make_interval", sql)
        self.assertEqual(params[0], "deploy")
        self.assertEqual(params[1], "key-1")
        self.assertEqual(json.loads(params[2]), {"pod": "p1"})
        self.assertEqual(params[3:], (4, 7, 2.5, 2.5))
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.closed, 1)

    def test_enqueue_default_run_after_is_db_now(self):
        new_id = str(uuid.uuid4())
        q, conn = make_queue([{"one": {"id": new_id}}])
        q.enqueue("k")
        params = conn.executed[0][1]
        self.assertIsNone(params[5])
        self.assertIsNone(params[6])
        self.assertEqual(json.loads(params[2]), {})

    def test_enqueue_idempotent_fallback_returns_existing_id(self):
        existing = str(uuid.uuid4())
        q, conn = make_queue([None, {"one": {"id": existing}}])
        got = q.enqueue("k", {}, idempotency_key="dup-key")
        self.assertEqual(got, existing)
        self.assertEqual(len(conn.executed), 2)
        self.assertIn("SELECT id", conn.executed[1][0])
        self.assertIn("idempotency_key = %s", conn.executed[1][0])
        self.assertEqual(conn.executed[1][1], ("dup-key",))
        self.assertEqual(conn.commits, 1)

    def test_enqueue_validation_does_not_open_connection(self):
        def exploding_factory():
            raise AssertionError("database must not be touched on invalid input")

        q = JobQueue(factory=exploding_factory)
        cases = [
            dict(kind=""),
            dict(kind="   "),
            dict(kind="k", idempotency_key=""),
            dict(kind="k", max_attempts=0),
            dict(kind="k", max_attempts=True),
            dict(kind="k", priority=1.5),
            dict(kind="k", run_after=-1),
            dict(kind="k", run_after=True),
            dict(kind="k", run_after=float("inf")),
            dict(kind="k", payload={"bad": {1, 2}}),
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    q.enqueue(**kwargs)

    def test_claim_returns_job_and_uses_skip_locked(self):
        row = job_row()
        q, conn = make_queue([{"one": row}])
        got = q.claim("worker-1", kinds=["a", "b"], lease_seconds=45)
        self.assertEqual(got["id"], row["id"])
        self.assertEqual(got["lease_token"], row["lease_token"])
        self.assertEqual(got["payload"], {"x": 1})
        sql, params = conn.executed[0]
        self.assertIn("FOR UPDATE SKIP LOCKED", sql)
        self.assertIn("run_after <= now()", sql)
        self.assertIn("lease_token = gen_random_uuid()", sql)
        self.assertEqual(params, (["a", "b"], ["a", "b"], "worker-1", 45.0))
        self.assertEqual(conn.commits, 1)

    def test_claim_without_kinds_and_empty_result(self):
        q, conn = make_queue([{"one": None}])
        self.assertIsNone(q.claim("w"))
        self.assertEqual(conn.executed[0][1], (None, None, "w", 60.0))
        self.assertEqual(conn.commits, 1)

    def test_claim_validation(self):
        def exploding_factory():
            raise AssertionError("database must not be touched")

        q = JobQueue(factory=exploding_factory)
        for kwargs in (dict(worker_id=""), dict(worker_id="w", lease_seconds=0),
                       dict(worker_id="w", lease_seconds=-5),
                       dict(worker_id="w", kinds="not-a-list"),
                       dict(worker_id="w", kinds=[]),
                       dict(worker_id="w", kinds=[""])):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    q.claim(**kwargs)

    def test_heartbeat_success_and_lease_lost(self):
        uid = str(uuid.uuid4())
        token = str(uuid.uuid4())
        hb_row = {
            "id": uid, "lease_owner": "w1", "lease_until": "t",
            "cancel_requested": True, "cancel_reason": "user cancelled",
        }
        q, conn = make_queue([{"one": hb_row}])
        got = q.heartbeat(uid, "w1", token, lease_seconds=30)
        self.assertEqual(got["id"], uid)
        self.assertTrue(got["cancel_requested"])
        self.assertEqual(got["cancel_reason"], "user cancelled")
        sql, params = conn.executed[0]
        self.assertIn("j.lease_owner = %s", sql)
        self.assertIn("j.lease_token = %s::uuid", sql)
        self.assertIn("j.lease_until > now()", sql)
        self.assertEqual(params, (30.0, uid, "w1", token))
        self.assertEqual(conn.commits, 1)

        q2, conn2 = make_queue([{"one": None}])
        with self.assertRaises(LeaseLost) as ctx:
            q2.heartbeat(uid, "w1", token)
        self.assertIn(uid, str(ctx.exception))
        self.assertGreaterEqual(conn2.rollbacks, 1)

    def test_heartbeat_and_complete_validate_lease_inputs(self):
        uid = str(uuid.uuid4())
        token = str(uuid.uuid4())
        q, conn = make_queue([])
        for args in ((uid, "", token), (uid, "w", "not-a-uuid"),
                     (uid, None, token), (uid, "w", None)):
            with self.assertRaises(ValueError):
                q.heartbeat(*args)
        with self.assertRaises(ValueError):
            q.heartbeat("not-a-uuid", "w", token)
        with self.assertRaises(ValueError):
            q.complete(uid, "w", "not-a-uuid")
        self.assertEqual(conn.executed, [])

    def test_complete_success_and_lease_lost(self):
        uid = str(uuid.uuid4())
        token = str(uuid.uuid4())
        row = job_row(id=uid, status="succeeded", result={"ok": True},
                      lease_owner=None, lease_token=None, finished_at="t")
        q, conn = make_queue([{"one": row}])
        got = q.complete(uid, "w1", token, result={"ok": True})
        self.assertEqual(got["status"], "succeeded")
        sql, params = conn.executed[0]
        self.assertIn("status = 'succeeded'", sql)
        self.assertIn("finished_at = now()", sql)
        self.assertIn("j.lease_until > now()", sql)
        self.assertEqual(json.loads(params[0]), {"ok": True})
        self.assertEqual(params[1:], (uid, "w1", token))
        self.assertEqual(conn.commits, 1)

        q2, conn2 = make_queue([{"one": None}])
        with self.assertRaises(LeaseLost):
            q2.complete(uid, "w1", token)
        self.assertGreaterEqual(conn2.rollbacks, 1)

        q3, conn3 = make_queue([{"one": row}])
        q3.complete(uid, "w1", token, result=None)
        self.assertIsNone(conn3.executed[0][1][0])

    def test_fail_success_and_lease_lost(self):
        uid = str(uuid.uuid4())
        token = str(uuid.uuid4())
        row = job_row(id=uid, status="dead", error="boom",
                      lease_owner=None, lease_token=None, finished_at="t")
        q, conn = make_queue([{"one": row}])
        got = q.fail(uid, "w1", token, "boom", retry_after=12.5)
        self.assertEqual(got["status"], "dead")
        sql, params = conn.executed[0]
        self.assertIn("j.attempts >= j.max_attempts", sql)
        self.assertIn("'dead'", sql)
        self.assertIn("j.cancel_requested", sql)
        self.assertIn("j.lease_until > now()", sql)
        self.assertEqual(params, (12.5, "boom", uid, "w1", token))
        self.assertEqual(conn.commits, 1)

        q2, conn2 = make_queue([{"one": None}])
        with self.assertRaises(LeaseLost):
            q2.fail(uid, "w1", token, "boom")
        self.assertGreaterEqual(conn2.rollbacks, 1)

        q3, conn3 = make_queue([{"one": row}])
        q3.fail(uid, "w1", token, "boom")
        self.assertEqual(conn3.executed[0][1][0], 0.0)
        with self.assertRaises(ValueError):
            q3.fail(uid, "w1", token, "boom", retry_after=-1)

    def test_reap_expired_returns_requeued_jobs(self):
        rows = [job_row(status="retry_wait", lease_owner=None,
                        lease_token=None, lease_until=None, error="lease expired")]
        q, conn = make_queue([{"rows": rows}])
        got = q.reap_expired()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["status"], "retry_wait")
        sql, params = conn.executed[0]
        self.assertIn("j.lease_until <= now()", sql)
        self.assertIn("j.attempts >= j.max_attempts", sql)
        self.assertEqual(params, ())
        self.assertEqual(conn.commits, 1)

    def test_cancel_queued_running_terminal_and_missing(self):
        uid = str(uuid.uuid4())
        q, conn = make_queue([{"one": job_row(
            id=uid, status="cancelled", cancel_requested=True,
            cancel_reason="stop", finished_at="t")}])
        got = q.cancel(uid, "stop")
        self.assertEqual(got["status"], "cancelled")
        sql, params = conn.executed[0]
        self.assertIn("cancel_requested = true", sql)
        self.assertIn("'cancelled'", sql)
        self.assertEqual(params, ("stop", uid))

        q2, conn2 = make_queue([{"one": job_row(
            id=uid, status="running", cancel_requested=True)}])
        got2 = q2.cancel(uid)
        self.assertEqual(got2["status"], "running")
        self.assertTrue(got2["cancel_requested"])

        q3, conn3 = make_queue([{"one": None}, {"one": job_row(
            id=uid, status="succeeded", cancel_requested=False)}])
        got3 = q3.cancel(uid)
        self.assertEqual(got3["status"], "succeeded")
        self.assertIn("SELECT", conn3.executed[1][0])
        self.assertIn("FROM jobs AS j", conn3.executed[1][0])

        q4, _ = make_queue([{"one": None}, {"one": None}])
        with self.assertRaises(JobNotFound):
            q4.cancel(uid)

    def test_get_job(self):
        row = job_row()
        q, conn = make_queue([{"one": row}])
        self.assertEqual(q.get_job(row["id"])["id"], row["id"])
        self.assertEqual(conn.executed[0][1], (row["id"],))
        q2, _ = make_queue([{"one": None}])
        self.assertIsNone(q2.get_job(row["id"]))

    def test_append_event_and_list_events_cursor(self):
        uid = str(uuid.uuid4())
        evt = {"id": 9, "job_id": uid, "event_type": "progress",
               "data": {"p": 1}, "created_at": "t"}
        q, conn = make_queue([{"one": evt}])
        got = q.append_event(uid, "progress", {"p": 1})
        self.assertEqual(got["id"], 9)
        self.assertEqual(got["job_id"], uid)
        sql, params = conn.executed[0]
        self.assertIn("INSERT INTO job_events", sql)
        self.assertEqual(params[0], uid)
        self.assertEqual(params[1], "progress")
        self.assertEqual(json.loads(params[2]), {"p": 1})

        rows = [
            {"id": 10, "job_id": uid, "event_type": "a", "data": {},
             "created_at": "t"},
            {"id": 11, "job_id": uid, "event_type": "b", "data": {},
             "created_at": "t"},
        ]
        q2, conn2 = make_queue([{"rows": rows}])
        listed = q2.list_events(job_id=uid, after=9, limit=50)
        self.assertEqual([e["id"] for e in listed], [10, 11])
        sql2, params2 = conn2.executed[0]
        self.assertIn("id > %s", sql2)
        self.assertIn("ORDER BY id ASC", sql2)
        self.assertEqual(params2, (9, uid, uid, 50))

        for kwargs in (dict(after=-1), dict(after="1"), dict(limit=0),
                       dict(limit=1001), dict(job_id="bad-uuid")):
            with self.assertRaises(ValueError):
                q2.list_events(**kwargs)

    def test_complete_step_first_call_created_true(self):
        uid = str(uuid.uuid4())
        row = step_row(job_id=uid, step_key="s1", result={"v": 1})
        q, conn = make_queue([{"one": row}])
        got = q.complete_step(uid, "s1", result={"v": 1})
        self.assertTrue(got["created"])
        self.assertEqual(got["result"], {"v": 1})
        sql, params = conn.executed[0]
        self.assertIn("ON CONFLICT (job_id, step_key) DO NOTHING", sql)
        self.assertIn("RETURNING", sql)
        self.assertNotIn("UPDATE job_steps", sql)
        self.assertEqual(params[0], uid)
        self.assertEqual(params[1], "s1")
        self.assertEqual(json.loads(params[3]), {"v": 1})

    def test_complete_step_duplicate_returns_existing_without_overwrite(self):
        uid = str(uuid.uuid4())
        existing = step_row(job_id=uid, step_key="s1", result={"v": "first"})
        q, conn = make_queue([None, {"one": existing}])
        got = q.complete_step(uid, "s1", result={"v": "second"})
        self.assertFalse(got["created"])
        self.assertEqual(got["result"], {"v": "first"})
        self.assertEqual(len(conn.executed), 2)
        self.assertIn("ON CONFLICT (job_id, step_key) DO NOTHING",
                      conn.executed[0][0])
        self.assertIn("SELECT id, job_id, step_key", conn.executed[1][0])
        for sql, _ in conn.executed:
            self.assertNotIn("UPDATE job_steps", sql)
            self.assertNotIn("DO UPDATE", sql)
        # The second call supplied {"v":"second"} but it must not be written.
        self.assertEqual(json.loads(conn.executed[0][1][3]), {"v": "second"})

    def test_complete_step_lease_fencing_and_validation(self):
        uid = str(uuid.uuid4())
        token = str(uuid.uuid4())
        q, conn = make_queue([{"one": None}])
        with self.assertRaises(LeaseLost):
            q.complete_step(uid, "s1", result={"v": 1},
                            lease_owner="w1", lease_token=token)
        self.assertEqual(len(conn.executed), 1)
        self.assertIn("lease_until > now()", conn.executed[0][0])
        self.assertEqual(conn.executed[0][1], (uid, "w1", token))

        ok_row = step_row(job_id=uid, step_key="s2")
        q2, conn2 = make_queue([{"one": {"ok": 1}}, {"one": ok_row}])
        got = q2.complete_step(uid, "s2", lease_owner="w1",
                               lease_token=token)
        self.assertTrue(got["created"])
        self.assertEqual(len(conn2.executed), 2)

        q3, conn3 = make_queue([])
        with self.assertRaises(ValueError):
            q3.complete_step(uid, "s3", lease_owner="w1")
        with self.assertRaises(ValueError):
            q3.complete_step(uid, "s3", lease_token=token)
        with self.assertRaises(ValueError):
            q3.complete_step(uid, "s3", status="pending")
        with self.assertRaises(ValueError):
            q3.complete_step(uid, "", result={})
        self.assertEqual(conn3.executed, [])

    def test_outbox_enqueue_created_and_duplicate(self):
        uid = str(uuid.uuid4())
        row = outbox_enq_row(event_key=uid)
        q, conn = make_queue([{"one": row}])
        got = q.outbox_enqueue(uid, "topic-1", {"a": 1}, headers={"h": "v"},
                               max_attempts=7)
        self.assertTrue(got["created"])
        self.assertEqual(got["id"], 1)
        sql, params = conn.executed[0]
        self.assertIn("ON CONFLICT (event_key) DO NOTHING", sql)
        self.assertEqual(params[0], uid)
        self.assertEqual(params[1], "topic-1")
        self.assertEqual(json.loads(params[2]), {"a": 1})
        self.assertEqual(json.loads(params[3]), {"h": "v"})
        self.assertEqual(params[4], 7)

        existing = outbox_enq_row(event_key=uid, id=42, state="published")
        q2, conn2 = make_queue([None, {"one": existing}])
        got2 = q2.outbox_enqueue(uid, "topic-1")
        self.assertFalse(got2["created"])
        self.assertEqual(got2["id"], 42)
        self.assertEqual(got2["state"], "published")
        self.assertIn("WHERE event_key = %s", conn2.executed[1][0])
        self.assertEqual(conn2.executed[1][1], (uid,))

    def test_outbox_claim_fencing_and_sorting(self):
        row_a = outbox_claim_row(id=2, event_key="b")
        row_b = outbox_claim_row(id=1, event_key="a")
        q, conn = make_queue([{"rows": [row_a, row_b]}])
        got = q.outbox_claim("relay-1", limit=2, lease_seconds=30)
        self.assertEqual([m["id"] for m in got], [1, 2])
        sql, params = conn.executed[0]
        self.assertIn("FOR UPDATE SKIP LOCKED", sql)
        self.assertIn("available_at <= now()", sql)
        self.assertIn("lease_token = gen_random_uuid()", sql)
        self.assertEqual(params, (2, "relay-1", 30.0))
        self.assertEqual(conn.commits, 1)

        q2, conn2 = make_queue([])
        for kwargs in (dict(worker_id=""), dict(worker_id="w", limit=0),
                       dict(worker_id="w", limit=1001),
                       dict(worker_id="w", lease_seconds=0)):
            with self.assertRaises(ValueError):
                q2.outbox_claim(**kwargs)
        self.assertEqual(conn2.executed, [])

    def test_outbox_ack_and_fail_fencing(self):
        token = str(uuid.uuid4())
        ack_row = {"id": 3, "event_key": "e3", "state": "published",
                   "published_at": "t", "finished_at": "t"}
        q, conn = make_queue([{"one": ack_row}])
        got = q.outbox_ack(3, token, worker_id="w1")
        self.assertEqual(got["state"], "published")
        sql, params = conn.executed[0]
        self.assertIn("o.lease_token = %s::uuid", sql)
        self.assertIn("o.lease_until > now()", sql)
        self.assertEqual(params, (3, token, "w1", "w1"))

        q_lost, conn_lost = make_queue([{"one": None}])
        with self.assertRaises(LeaseLost):
            q_lost.outbox_ack(3, token)
        self.assertGreaterEqual(conn_lost.rollbacks, 1)

        fail_row = {"id": 4, "event_key": "e4", "state": "dead",
                    "attempts": 5, "max_attempts": 5, "available_at": "t",
                    "error": "nope", "finished_at": "t"}
        q2, conn2 = make_queue([{"one": fail_row}])
        got2 = q2.outbox_fail(4, token, "nope", retry_after=5.5,
                              worker_id="w1")
        self.assertEqual(got2["state"], "dead")
        sql2, params2 = conn2.executed[0]
        self.assertIn("o.attempts >= o.max_attempts", sql2)
        self.assertIn("'dead'", sql2)
        self.assertEqual(params2, (5.5, "nope", 4, token, "w1", "w1"))

        q3, _ = make_queue([{"one": None}])
        with self.assertRaises(LeaseLost):
            q3.outbox_fail(4, token, "nope")

        q4, _ = make_queue([])
        with self.assertRaises(ValueError):
            q4.outbox_ack(0, token)
        with self.assertRaises(ValueError):
            q4.outbox_ack(1, "bad-token")
        with self.assertRaises(ValueError):
            q4.outbox_enqueue("", "topic")

    def test_outbox_reap_expired(self):
        row = {"id": 1, "event_key": "e", "state": "retry_wait",
               "attempts": 1, "max_attempts": 5, "available_at": "t",
               "error": "lease expired", "finished_at": None,
               "updated_at": "t"}
        q, conn = make_queue([{"rows": [row]}])
        got = q.outbox_reap_expired()
        self.assertEqual(got[0]["state"], "retry_wait")
        sql, params = conn.executed[0]
        self.assertIn("o.lease_until <= now()", sql)
        self.assertEqual(params, ())

    def test_outbox_aliases(self):
        self.assertIs(JobQueue.enqueue_outbox, JobQueue.outbox_enqueue)
        self.assertIs(JobQueue.claim_outbox, JobQueue.outbox_claim)
        self.assertIs(JobQueue.ack_outbox, JobQueue.outbox_ack)
        self.assertIs(JobQueue.fail_outbox, JobQueue.outbox_fail)
        self.assertIs(JobQueue.reap_outbox, JobQueue.outbox_reap_expired)


# ---------------------------------------------------------------------------
# outbox.py thin relay
# ---------------------------------------------------------------------------
class FakeOutboxQueue:
    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self.enqueues = []
        self.claims = []
        self.acks = []
        self.fails = []
        self.ack_error = None
        self.fail_error = None

    def outbox_enqueue(self, event_key, topic, payload=None, headers=None,
                       max_attempts=5):
        self.enqueues.append((event_key, topic, payload, headers, max_attempts))
        return {"id": 1, "event_key": event_key, "created": True}

    def outbox_claim(self, worker_id, limit=10, lease_seconds=60):
        self.claims.append((worker_id, limit, lease_seconds))
        return list(self.messages)

    def outbox_ack(self, event_id, lease_token, worker_id=None):
        self.acks.append((event_id, lease_token, worker_id))
        if self.ack_error is not None:
            raise self.ack_error
        return {"id": event_id, "state": "published"}

    def outbox_fail(self, event_id, lease_token, error, retry_after=None,
                    worker_id=None):
        self.fails.append((event_id, lease_token, error, retry_after, worker_id))
        if self.fail_error is not None:
            raise self.fail_error
        return {"id": event_id, "state": "retry_wait"}


class OutboxRelayTests(unittest.TestCase):
    def test_publish_delegates_to_queue(self):
        fq = FakeOutboxQueue()
        relay = outbox.OutboxRelay(queue=fq, worker_id="relay-1")
        res = relay.publish("evt-1", "topic", {"a": 1}, headers={"h": 1},
                            max_attempts=3)
        self.assertTrue(res["created"])
        self.assertEqual(fq.enqueues,
                         [("evt-1", "topic", {"a": 1}, {"h": 1}, 3)])

    def test_relay_once_ack_success_and_fail_with_retry(self):
        m1 = {"id": 1, "event_key": "ok", "lease_token": str(uuid.uuid4())}
        m2 = {"id": 2, "event_key": "bad", "lease_token": str(uuid.uuid4())}
        fq = FakeOutboxQueue([m1, m2])
        seen = []

        def publisher(msg):
            seen.append(msg["event_key"])
            if msg["event_key"] == "bad":
                raise RuntimeError("downstream exploded")

        relay = outbox.OutboxRelay(queue=fq, publisher=publisher,
                                   worker_id="relay-1", batch_size=5,
                                   lease_seconds=20, retry_delay=7.5)
        summary = relay.relay_once()
        self.assertEqual(seen, ["ok", "bad"])
        self.assertEqual(fq.claims, [("relay-1", 5, 20)])
        self.assertEqual(fq.acks, [(1, m1["lease_token"], "relay-1")])
        self.assertEqual(fq.fails,
                         [(2, m2["lease_token"], "downstream exploded", 7.5,
                           "relay-1")])
        self.assertEqual(summary, {"claimed": 2, "published": 1, "failed": 1,
                                   "errors": []})

    def test_relay_accepts_publisher_object_and_limit(self):
        m1 = {"id": 1, "event_key": "ok", "lease_token": str(uuid.uuid4())}
        fq = FakeOutboxQueue([m1])

        class Publisher:
            def __init__(self):
                self.calls = []

            def publish(self, message):
                self.calls.append(message["event_key"])

        pub = Publisher()
        relay = outbox.OutboxRelay(queue=fq, publisher=pub, worker_id="r")
        summary = relay.relay_once(limit=1)
        self.assertEqual(pub.calls, ["ok"])
        self.assertEqual(fq.claims, [("r", 1, 60)])
        self.assertEqual(summary["published"], 1)

    def test_relay_records_lease_lost_on_ack_and_fail(self):
        m = {"id": 1, "event_key": "k", "lease_token": str(uuid.uuid4())}
        fq = FakeOutboxQueue([m])
        fq.ack_error = LeaseLost("stale ack")
        relay = outbox.OutboxRelay(queue=fq, publisher=lambda msg: None,
                                   worker_id="r")
        summary = relay.relay_once()
        self.assertEqual(summary["published"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["errors"][0]["phase"], "ack")
        self.assertIn("stale ack", summary["errors"][0]["error"])

        fq2 = FakeOutboxQueue([m])
        fq2.fail_error = LeaseLost("stale fail")

        def boom(msg):
            raise ValueError("dispatch failed")

        relay2 = outbox.OutboxRelay(queue=fq2, publisher=boom, worker_id="r")
        summary2 = relay2.relay_once()
        self.assertEqual(summary2["failed"], 1)
        self.assertEqual(summary2["errors"][0]["phase"], "fail")
        self.assertIn("stale fail", summary2["errors"][0]["error"])

    def test_relay_missing_publisher_fails_message(self):
        m = {"id": 1, "event_key": "k", "lease_token": str(uuid.uuid4())}
        fq = FakeOutboxQueue([m])
        relay = outbox.OutboxRelay(queue=fq, worker_id="r", retry_delay=3)
        summary = relay.relay_once()
        self.assertEqual(summary["claimed"], 1)
        self.assertEqual(summary["published"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("no publisher", fq.fails[0][2])

    def test_relay_batch_size_validation(self):
        for bad in (0, -1, True, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    outbox.OutboxRelay(queue=FakeOutboxQueue(), batch_size=bad)

    def test_module_helpers_delegate_to_job_queue(self):
        fake_q = mock.MagicMock()
        fake_q.outbox_enqueue.return_value = {"id": 1}
        fake_q.outbox_claim.return_value = []
        fake_q.outbox_ack.return_value = {"id": 1}
        fake_q.outbox_fail.return_value = {"id": 1}
        with mock.patch.object(outbox, "JobQueue", return_value=fake_q) as cls:
            outbox.publish("dsn-x", "k", "t", {"a": 1})
            outbox.claim("dsn-x", "w", limit=3, lease_seconds=9)
            outbox.ack("dsn-x", 1, "tok", worker_id="w")
            outbox.fail("dsn-x", 1, "tok", "err", retry_after=2, worker_id="w")
        self.assertEqual(cls.call_args_list, [mock.call("dsn-x")] * 4)
        fake_q.outbox_enqueue.assert_called_once_with(
            "k", "t", payload={"a": 1}, headers=None, max_attempts=5)
        fake_q.outbox_claim.assert_called_once_with(
            "w", limit=3, lease_seconds=9)
        fake_q.outbox_ack.assert_called_once_with(
            1, "tok", worker_id="w")
        fake_q.outbox_fail.assert_called_once_with(
            1, "tok", "err", retry_after=2, worker_id="w")


# ---------------------------------------------------------------------------
# Real PostgreSQL tests (opt-in via YATTERRA_TEST_PG_URL only)
# ---------------------------------------------------------------------------
def _real_pg_dsn_or_skip():
    """Return the disposable test DSN or raise SkipTest.

    Deliberately reads ONLY YATTERRA_TEST_PG_URL (never DATABASE_URL or
    control_db env config).  Extra safety refusals protect production hosts.
    """
    dsn = (os.environ.get("YATTERRA_TEST_PG_URL") or "").strip()
    if not dsn:
        raise unittest.SkipTest(
            "YATTERRA_TEST_PG_URL is not set; real PostgreSQL concurrency/"
            "reaper tests skipped. Point it at a disposable test database to "
            "run them (production databases are never used)."
        )
    prod = (os.environ.get("DATABASE_URL") or "").strip()
    if prod and dsn == prod:
        raise unittest.SkipTest(
            "refusing real PG tests: YATTERRA_TEST_PG_URL equals DATABASE_URL"
        )
    low = dsn.lower()
    if "platform-infra" in low or "ssemarket.cn" in low:
        raise unittest.SkipTest(
            "refusing real PG tests: YATTERRA_TEST_PG_URL points at a "
            "platform-infra/production host; use a disposable test database"
        )
    try:
        import psycopg2  # noqa: F401
    except ImportError as exc:
        raise unittest.SkipTest(
            "YATTERRA_TEST_PG_URL is set but psycopg2 is not installed in "
            "this interpreter; real PostgreSQL tests skipped (%s)" % (exc,)
        )
    return dsn


class RealPostgresTests(unittest.TestCase):
    """Isolated-schema integration tests; skipped unless YATTERRA_TEST_PG_URL."""

    @classmethod
    def setUpClass(cls):
        cls.dsn = _real_pg_dsn_or_skip()
        import psycopg2
        from psycopg2 import sql as pgsql
        cls.psycopg2 = psycopg2
        cls.pgsql = pgsql
        cls.schema = "control_test_" + uuid.uuid4().hex[:12]
        cls.migrations_dir = str(SCHEMA_SQL_PATH.parent)

        conn = psycopg2.connect(cls.dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(pgsql.SQL("CREATE SCHEMA {}").format(
                    pgsql.Identifier(cls.schema)))
        finally:
            conn.close()
        try:
            res = control_db.migrate(
                migrations_dir=cls.migrations_dir, factory=cls._factory)
            if [a["version"] for a in res["applied"]] != ["0001"]:
                raise AssertionError("unexpected migrate result: %r" % (res,))
        except Exception:
            cls._drop_schema()
            raise

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "psycopg2", None) is not None:
            cls._drop_schema()

    @classmethod
    def _drop_schema(cls):
        try:
            conn = cls.psycopg2.connect(cls.dsn)
        except Exception:
            return
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(cls.pgsql.SQL(
                    "DROP SCHEMA IF EXISTS {} CASCADE").format(
                        cls.pgsql.Identifier(cls.schema)))
        finally:
            conn.close()

    @classmethod
    def _factory(cls):
        conn = cls.psycopg2.connect(cls.dsn)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('search_path', %s, false)",
                    (cls.schema + ", public",),
                )
            conn.commit()
        except Exception:
            conn.close()
            raise
        return conn

    @classmethod
    def _exec(cls, sql_text, params=None):
        conn = cls._factory()
        try:
            with conn.cursor() as cur:
                cur.execute(sql_text, params or ())
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def _scalar(cls, sql_text, params=None):
        conn = cls._factory()
        try:
            with conn.cursor() as cur:
                cur.execute(sql_text, params or ())
                row = cur.fetchone()
            conn.commit()
            return row[0]
        finally:
            conn.close()

    def setUp(self):
        self._exec(
            "TRUNCATE TABLE jobs, outbox, consumer_inbox, api_idempotency, "
            "singleton_lease CASCADE")
        self.q = JobQueue(factory=self._factory)

    def test_01_migrate_idempotent_and_status(self):
        again = control_db.migrate(
            migrations_dir=self.migrations_dir, factory=self._factory)
        self.assertEqual(again["applied"], [])
        self.assertEqual(again["skipped"], ["0001"])
        st = control_db.status(
            migrations_dir=self.migrations_dir, factory=self._factory)
        self.assertEqual([m["version"] for m in st["applied"]], ["0001"])
        self.assertTrue(st["applied"][0]["checksum_match"])
        self.assertEqual(st["pending"], [])
        self.assertEqual(st["mismatched"], [])
        self.assertEqual(self._scalar("SELECT count(*) FROM schema_migrations"), 1)

    def test_02_enqueue_idempotency_and_partial_unique_index(self):
        id1 = self.q.enqueue("demo", {"a": 1}, idempotency_key="k1",
                             max_attempts=2)
        id2 = self.q.enqueue("demo", {"a": 2}, idempotency_key="k1",
                             max_attempts=2)
        self.assertEqual(id1, id2)
        self.assertEqual(
            self._scalar("SELECT count(*) FROM jobs WHERE idempotency_key = 'k1'"),
            1)
        self.assertEqual(self.q.get_job(id1)["payload"], {"a": 1})

        job = self.q.claim("w1", lease_seconds=60)
        self.assertEqual(job["id"], id1)
        done = self.q.complete(id1, "w1", job["lease_token"], result={"ok": 1})
        self.assertEqual(done["status"], "succeeded")

        id3 = self.q.enqueue("demo", {"a": 3}, idempotency_key="k1")
        self.assertNotEqual(id3, id1)
        self.assertEqual(
            self._scalar("SELECT count(*) FROM jobs WHERE idempotency_key = 'k1'"),
            2)

    def test_03_concurrent_claim_is_exclusive(self):
        total = 12
        expected = {
            self.q.enqueue("conc", {"n": i}, idempotency_key="conc-%d" % i)
            for i in range(total)
        }
        workers = 6
        barrier = threading.Barrier(workers)
        got = [[] for _ in range(workers)]
        errors = []

        def worker(idx):
            q = JobQueue(factory=self._factory)
            try:
                barrier.wait(timeout=10)
                while True:
                    job = q.claim("w%d" % idx, kinds=["conc"],
                                  lease_seconds=30)
                    if job is None:
                        break
                    got[idx].append(job["id"])
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "worker hung")
        self.assertEqual(errors, [])
        claimed = [jid for chunk in got for jid in chunk]
        self.assertEqual(len(claimed), total)
        self.assertEqual(set(claimed), expected)
        self.assertEqual(len(set(claimed)), total)
        self.assertIsNone(self.q.claim("w-extra", kinds=["conc"]))
        self.assertEqual(
            self._scalar(
                "SELECT count(*) FROM jobs WHERE kind = 'conc' "
                "AND status = 'running' AND attempts = 1"),
            total)

    def test_04_lease_expiry_reap_and_fencing(self):
        jid = self.q.enqueue("lease", {}, idempotency_key="lease-1",
                             max_attempts=2)
        job = self.q.claim("wA", lease_seconds=60)
        self.assertEqual(job["id"], jid)
        self.assertEqual(job["attempts"], 1)
        tok_a = job["lease_token"]
        self._exec(
            "UPDATE jobs SET lease_until = now() - interval '1 second' "
            "WHERE id = %s::uuid", (jid,))
        with self.assertRaises(LeaseLost):
            self.q.heartbeat(jid, "wA", tok_a)
        with self.assertRaises(LeaseLost):
            self.q.complete(jid, "wA", tok_a)
        with self.assertRaises(LeaseLost):
            self.q.fail(jid, "wA", tok_a, "late")
        reaped = self.q.reap_expired()
        self.assertEqual([j["id"] for j in reaped], [jid])
        self.assertEqual(reaped[0]["status"], "retry_wait")
        self.assertEqual(reaped[0]["attempts"], 1)
        self.assertIsNone(reaped[0]["lease_token"])

        job2 = self.q.claim("wB", lease_seconds=60)
        self.assertEqual(job2["id"], jid)
        self.assertNotEqual(job2["lease_token"], tok_a)
        self.assertEqual(job2["attempts"], 2)
        with self.assertRaises(LeaseLost):
            self.q.complete(jid, "wA", tok_a, result={"stale": True})
        done = self.q.complete(jid, "wB", job2["lease_token"],
                               result={"ok": True})
        self.assertEqual(done["status"], "succeeded")
        self.assertIsNotNone(done["finished_at"])
        self.assertEqual(done["result"], {"ok": True})
        with self.assertRaises(LeaseLost):
            self.q.heartbeat(jid, "wB", job2["lease_token"])

        jid2 = self.q.enqueue("lease-dead", {}, idempotency_key="lease-2",
                              max_attempts=1)
        job3 = self.q.claim("wC", lease_seconds=60)
        self.assertEqual(job3["id"], jid2)
        self._exec(
            "UPDATE jobs SET lease_until = now() - interval '1 second' "
            "WHERE id = %s::uuid", (jid2,))
        reaped2 = self.q.reap_expired()
        self.assertEqual([j["status"] for j in reaped2], ["dead"])
        self.assertIsNotNone(reaped2[0]["finished_at"])

    def test_05_fail_retry_dead_and_cooperative_cancel(self):
        jid = self.q.enqueue("retry", {}, idempotency_key="r1", max_attempts=2)
        job = self.q.claim("w1", lease_seconds=60)
        self.assertEqual(job["id"], jid)
        r1 = self.q.fail(jid, "w1", job["lease_token"], "first",
                         retry_after=0)
        self.assertEqual(r1["status"], "retry_wait")
        self.assertEqual(r1["attempts"], 1)
        self.assertIsNone(r1["finished_at"])
        job2 = self.q.claim("w2", kinds=["retry"], lease_seconds=60)
        self.assertEqual(job2["id"], jid)
        self.assertEqual(job2["attempts"], 2)
        r2 = self.q.fail(jid, "w2", job2["lease_token"], "second")
        self.assertEqual(r2["status"], "dead")
        self.assertIsNotNone(r2["finished_at"])
        with self.assertRaises(LeaseLost):
            self.q.fail(jid, "w2", job2["lease_token"], "third")

        qid = self.q.enqueue("cancel-me", {}, idempotency_key="c1")
        c = self.q.cancel(qid, "no longer needed")
        self.assertEqual(c["status"], "cancelled")
        self.assertTrue(c["cancel_requested"])
        self.assertIsNotNone(c["finished_at"])
        self.assertIsNone(self.q.claim("w3", kinds=["cancel-me"]))

        rid = self.q.enqueue("run-cancel", {}, idempotency_key="c2")
        rj = self.q.claim("w4", kinds=["run-cancel"], lease_seconds=60)
        self.assertEqual(rj["id"], rid)
        c2 = self.q.cancel(rid, "stop")
        self.assertEqual(c2["status"], "running")
        self.assertTrue(c2["cancel_requested"])
        hb = self.q.heartbeat(rid, "w4", rj["lease_token"], lease_seconds=30)
        self.assertTrue(hb["cancel_requested"])
        f = self.q.fail(rid, "w4", rj["lease_token"], "cancelled by user")
        self.assertEqual(f["status"], "cancelled")
        self.assertIsNotNone(f["finished_at"])
        with self.assertRaises(JobNotFound):
            self.q.cancel(str(uuid.uuid4()))

    def test_06_steps_idempotent(self):
        jid = self.q.enqueue("steps", {})
        job = self.q.claim("w1", lease_seconds=60)
        s1 = self.q.complete_step(jid, "step-a", result={"n": 1},
                                  lease_owner="w1",
                                  lease_token=job["lease_token"])
        self.assertTrue(s1["created"])
        self.assertEqual(s1["result"], {"n": 1})
        s2 = self.q.complete_step(jid, "step-a", result={"n": 2},
                                  lease_owner="w1",
                                  lease_token=job["lease_token"])
        self.assertFalse(s2["created"])
        self.assertEqual(s2["result"], {"n": 1})
        self.assertEqual(s2["id"], s1["id"])
        self.assertEqual(
            self._scalar(
                "SELECT count(*) FROM job_steps WHERE job_id = %s::uuid "
                "AND step_key = 'step-a'", (jid,)),
            1)
        with self.assertRaises(LeaseLost):
            self.q.complete_step(jid, "step-b", result={},
                                 lease_owner="other",
                                 lease_token=str(uuid.uuid4()))
        self.assertEqual(
            self._scalar(
                "SELECT count(*) FROM job_steps WHERE job_id = %s::uuid "
                "AND step_key = 'step-b'", (jid,)),
            0)
        s3 = self.q.complete_step(jid, "step-c", result={"ok": True})
        self.assertTrue(s3["created"])

    def test_07_events_cursor_and_filter(self):
        j1 = self.q.enqueue("ev", {}, idempotency_key="e1")
        j2 = self.q.enqueue("ev", {}, idempotency_key="e2")
        e1 = self.q.append_event(j1, "created", {"i": 1})
        e2 = self.q.append_event(j2, "created", {"i": 2})
        e3 = self.q.append_event(j1, "progress", {"i": 3})
        self.assertLess(e1["id"], e2["id"])
        self.assertLess(e2["id"], e3["id"])
        j1_events = self.q.list_events(job_id=j1, after=0, limit=100)
        self.assertEqual([e["id"] for e in j1_events], [e1["id"], e3["id"]])
        after = self.q.list_events(job_id=j1, after=e1["id"], limit=100)
        self.assertEqual([e["id"] for e in after], [e3["id"]])
        mixed = self.q.list_events(after=e1["id"], limit=1)
        self.assertEqual([e["id"] for e in mixed], [e2["id"]])
        self.assertEqual(self.q.list_events(after=e3["id"], limit=100), [])

    def test_08_outbox_enqueue_claim_ack_reap_and_dead(self):
        key = "outbox-" + uuid.uuid4().hex
        o1 = self.q.outbox_enqueue(key, "topic.a", {"x": 1}, max_attempts=2)
        o2 = self.q.outbox_enqueue(key, "topic.a", {"x": 2}, max_attempts=2)
        self.assertTrue(o1["created"])
        self.assertFalse(o2["created"])
        self.assertEqual(o1["id"], o2["id"])
        self.assertEqual(
            self._scalar("SELECT count(*) FROM outbox WHERE event_key = %s",
                         (key,)),
            1)

        msgs = self.q.outbox_claim("relay", limit=10, lease_seconds=60)
        self.assertEqual([m["id"] for m in msgs], [o1["id"]])
        m = msgs[0]
        self.assertEqual(m["payload"], {"x": 1})
        self.assertEqual(m["attempts"], 1)
        with self.assertRaises(LeaseLost):
            self.q.outbox_ack(m["id"], str(uuid.uuid4()), worker_id="relay")
        self._exec(
            "UPDATE outbox SET lease_until = now() - interval '1 second' "
            "WHERE id = %s", (m["id"],))
        with self.assertRaises(LeaseLost):
            self.q.outbox_ack(m["id"], m["lease_token"], worker_id="relay")
        reaped = self.q.outbox_reap_expired()
        self.assertEqual([r["id"] for r in reaped], [m["id"]])
        self.assertEqual(reaped[0]["state"], "retry_wait")

        msgs2 = self.q.outbox_claim("relay", limit=10, lease_seconds=60)
        self.assertEqual(len(msgs2), 1)
        m2 = msgs2[0]
        self.assertEqual(m2["attempts"], 2)
        self.assertNotEqual(m2["lease_token"], m["lease_token"])
        acked = self.q.outbox_ack(m2["id"], m2["lease_token"],
                                  worker_id="relay")
        self.assertEqual(acked["state"], "published")
        self.assertIsNotNone(acked["finished_at"])
        self.assertEqual(
            self.q.outbox_claim("relay", limit=10, lease_seconds=60), [])

        key2 = "outbox-dead-" + uuid.uuid4().hex
        od = self.q.outbox_enqueue(key2, "topic.b", {"y": 1}, max_attempts=1)
        msgs3 = self.q.outbox_claim("relay", limit=10, lease_seconds=60)
        self.assertEqual([x["id"] for x in msgs3], [od["id"]])
        fd = self.q.outbox_fail(
            msgs3[0]["id"], msgs3[0]["lease_token"], "boom",
            retry_after=10, worker_id="relay")
        self.assertEqual(fd["state"], "dead")
        self.assertIsNotNone(fd["finished_at"])
        self.assertEqual(
            self.q.outbox_claim("relay", limit=10, lease_seconds=60), [])


if __name__ == "__main__":
    unittest.main()
