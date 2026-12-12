#!/usr/bin/env python3
"""Durable state for the autonomous maintenance control plane.

SQLite/WAL is the source of truth. Every state transition and its event commit
in the same transaction. No action is ever replayed just because a process
restarted: execution effects must be reconciled explicitly by the caller.
"""
import json
import os
import sqlite3
import threading
import time
import uuid

import siteconf

DB_PATH = os.environ.get("YATTERRA_MAINTENANCE_DB", siteconf.path("maintenance.db"))
SCHEMA_VERSION = 1
DEFAULT_BUDGETS = {
    "daily_cost": 20.0, "daily_runs": 200, "daily_changes": 100,
    "daily_restarts": 30, "max_actions_per_incident": 4,
    "max_concurrent": 2, "max_incident_cost": 2.0,
}


def now():
    return time.time()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class MaintenanceStore:
    def __init__(self, path=None):
        self.path = path or DB_PATH
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self._local = threading.local()
        self._init_lock = threading.Lock()
        c = self._conn()
        if self.path != ":memory:":
            c.execute("PRAGMA journal_mode=WAL")
        self._init()

    def _conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path if self.path != ":memory:" else "file:maintenance_test?mode=memory&cache=shared", uri=self.path == ":memory:", timeout=15, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=15000")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
        return c

    class _Tx:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            self.conn.execute("BEGIN IMMEDIATE")
            return self.conn

        def __exit__(self, typ, value, tb):
            if typ:
                self.conn.execute("ROLLBACK")
            else:
                self.conn.execute("COMMIT")
            return False

    def tx(self):
        return self._Tx(self._conn())

    def _init(self):
        with self._init_lock:
            c = self._conn()
            c.executescript("""
CREATE TABLE IF NOT EXISTS maintenance_incidents (
 id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, correlation_key TEXT NOT NULL,
 source TEXT NOT NULL, source_key TEXT NOT NULL, category TEXT NOT NULL,
 resource TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'warning',
 status TEXT NOT NULL DEFAULT 'open', summary TEXT NOT NULL,
 evidence TEXT NOT NULL DEFAULT '{}', diagnosis TEXT, plan TEXT,
 lease_until REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, resolved_at REAL,
 version INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS idx_mi_status ON maintenance_incidents(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_mi_resource ON maintenance_incidents(resource);
CREATE TABLE IF NOT EXISTS maintenance_observations (
 id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL,
 source TEXT NOT NULL, source_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
 kind TEXT NOT NULL, severity TEXT NOT NULL, resource TEXT NOT NULL,
 data TEXT NOT NULL, created_at REAL NOT NULL,
 UNIQUE(source, source_key, fingerprint));
CREATE TABLE IF NOT EXISTS maintenance_events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT, run_id TEXT,
 kind TEXT NOT NULL, data TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'system',
 created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_me_incident ON maintenance_events(incident_id, seq);
CREATE TABLE IF NOT EXISTS maintenance_runs (
 id TEXT PRIMARY KEY, incident_id TEXT NOT NULL, kind TEXT NOT NULL,
 status TEXT NOT NULL, stage TEXT, model TEXT, cost REAL NOT NULL DEFAULT 0,
 request TEXT NOT NULL DEFAULT '{}', result TEXT, error TEXT,
 lease_until REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL,
 updated_at REAL NOT NULL, finished_at REAL);
CREATE TABLE IF NOT EXISTS maintenance_artifacts (
 id TEXT PRIMARY KEY, incident_id TEXT, run_id TEXT, kind TEXT NOT NULL,
 path TEXT, content TEXT, content_hash TEXT, data TEXT NOT NULL,
 created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance_harnesses (
 name TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
 content TEXT NOT NULL, content_hash TEXT NOT NULL, base_revision INTEGER,
 base_hash TEXT, success_count INTEGER NOT NULL DEFAULT 0,
 failure_count INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
 updated_at REAL NOT NULL, PRIMARY KEY(name, revision));
CREATE TABLE IF NOT EXISTS maintenance_active_harnesses (
 name TEXT PRIMARY KEY, revision INTEGER NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance_budgets (
 scope TEXT NOT NULL, period TEXT NOT NULL, metric TEXT NOT NULL,
 used REAL NOT NULL DEFAULT 0, PRIMARY KEY(scope, period, metric));
CREATE TABLE IF NOT EXISTS maintenance_cooldowns (
 scope TEXT PRIMARY KEY, until_ts REAL NOT NULL, reason TEXT);
CREATE TABLE IF NOT EXISTS maintenance_breakers (
 scope TEXT PRIMARY KEY, until_ts REAL NOT NULL, reason TEXT NOT NULL,
 created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance_learning (
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, category TEXT NOT NULL,
 outcome TEXT NOT NULL, action TEXT NOT NULL, score REAL NOT NULL,
 created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance_control (
 key TEXT PRIMARY KEY, value TEXT NOT NULL);
""")
            row = c.execute("SELECT value FROM maintenance_control WHERE key='schema_version'").fetchone()
            if not row:
                self._insert_control(c, "schema_version", SCHEMA_VERSION)
                self._insert_control(c, "mode", os.environ.get("YATTERRA_MAINTENANCE_MODE", "observe"))
                self._insert_control(c, "budgets", DEFAULT_BUDGETS)

    @staticmethod
    def _insert_control(c, key, value):
        c.execute("INSERT OR IGNORE INTO maintenance_control(key,value) VALUES(?,?)", (key, _json(value)))

    @staticmethod
    def _event(c, kind, data, incident_id=None, run_id=None, actor="system"):
        c.execute("INSERT INTO maintenance_events(incident_id,run_id,kind,data,actor,created_at) VALUES(?,?,?,?,?,?)",
                  (incident_id, run_id, kind, _json(data), actor, now()))

    @staticmethod
    def _recover(c):
        """Mark unfinished work interrupted; never replay its effects."""
        c.execute("""UPDATE maintenance_runs SET status='interrupted',
 error='process interrupted; effects require reconciliation',
 updated_at=?, finished_at=? WHERE status='running'""", (now(), now()))
        c.execute("UPDATE maintenance_incidents SET lease_until=0,updated_at=? WHERE status='executing'", (now(),))

    def recover(self):
        with self.tx() as c:
            self._recover(c)

    # -- observations / incidents -------------------------------------------------
    def ingest(self, *, source, source_key, fingerprint, category, resource,
               summary, kind="finding", severity="warning", evidence=None,
               correlation_key=None, resolved=False):
        """Idempotently record an observation and correlate cross-source findings.

        A recovery observation resolves its source's incident only when no other
        source still has an open observation for that correlation key.
        """
        fingerprint = str(fingerprint)
        correlation_key = correlation_key or f"{category}|{resource}"
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO maintenance_observations(incident_id,source,source_key,fingerprint,kind,severity,resource,data,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      ("", source, str(source_key), fingerprint, kind, severity, resource, _json(evidence or {}), now()))
            incident = c.execute("SELECT * FROM maintenance_incidents WHERE fingerprint=?", (fingerprint,)).fetchone()
            if incident is None:
                incident = c.execute("SELECT * FROM maintenance_incidents WHERE correlation_key=? AND status!='resolved' ORDER BY created_at LIMIT 1", (correlation_key,)).fetchone()
            if incident is None:
                if resolved:
                    return None
                iid = uuid.uuid4().hex
                c.execute("""INSERT INTO maintenance_incidents(id,fingerprint,correlation_key,source,source_key,category,resource,severity,summary,evidence,created_at,updated_at)
 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (iid, fingerprint, correlation_key, source, str(source_key), category, resource, severity, summary, _json(evidence or {}), now(), now()))
                self._event(c, "incident_opened", {"summary": summary, "resource": resource, "source": source}, incident_id=iid)
                incident_id = iid
            else:
                incident_id = incident["id"]
                if incident["status"] == "resolved" and not resolved:
                    c.execute("UPDATE maintenance_incidents SET status='open',updated_at=?,version=version+1,resolved_at=NULL WHERE id=?", (now(), incident_id))
                    self._event(c, "incident_reopened", {"fingerprint": fingerprint}, incident_id=incident_id)
            c.execute("INSERT INTO maintenance_observations(incident_id,source,source_key,fingerprint,kind,severity,resource,data,created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source,source_key,fingerprint) DO UPDATE SET incident_id=excluded.incident_id,kind=excluded.kind", (incident_id, source, str(source_key), fingerprint, kind, severity, resource, _json(evidence or {}), now()))
            self._event(c, "observation", {"kind": kind, "source": source, "severity": severity, "recovered": resolved}, incident_id=incident_id)
            if resolved:
                c.execute("""UPDATE maintenance_incidents SET status='resolved',resolved_at=?,updated_at=?,version=version+1,lease_until=0
 WHERE id=? AND NOT EXISTS (SELECT 1 FROM maintenance_observations o WHERE o.incident_id=? AND o.kind!='recovery')""", (now(), now(), incident_id, incident_id))
            return incident_id

    def get_incident(self, iid):
        return dict(self._conn().execute("SELECT * FROM maintenance_incidents WHERE id=?", (iid,)).fetchone() or {})

    def list_incidents(self, status=None, limit=100, offset=0):
        q = "SELECT * FROM maintenance_incidents"
        args = []
        if status:
            q += " WHERE status=?"
            args.append(status)
        q += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        rows = self._conn().execute(q, (*args, limit, offset)).fetchall()
        return [self._decorate_incident(r) for r in rows]

    def _decorate_incident(self, row):
        d = dict(row)
        d["evidence"] = json.loads(d["evidence"])
        d["diagnosis"] = json.loads(d["diagnosis"]) if d.get("diagnosis") else None
        d["plan"] = json.loads(d["plan"]) if d.get("plan") else None
        d["observation_count"] = self._conn().execute("SELECT count(*) FROM maintenance_observations WHERE incident_id=?", (d["id"],)).fetchone()[0]
        return d

    def detail(self, iid):
        inc = self.get_incident(iid)
        if not inc:
            return None
        c = self._conn()
        observations = [dict(r) for r in c.execute("SELECT * FROM maintenance_observations WHERE incident_id=? ORDER BY id", (iid,))]
        for row in observations:
            row["data"] = json.loads(row["data"])
        return {"incident": self._decorate_incident(inc), "observations": observations,
                "events": self.events(incident_id=iid, limit=500),
                "runs": [dict(r) for r in c.execute("SELECT * FROM maintenance_runs WHERE incident_id=? ORDER BY created_at DESC", (iid,))]}

    def events(self, incident_id=None, run_id=None, after=0, limit=500):
        q, args = "SELECT * FROM maintenance_events WHERE seq>?", [after]
        if incident_id:
            q += " AND incident_id=?"; args.append(incident_id)
        if run_id:
            q += " AND run_id=?"; args.append(run_id)
        q += " ORDER BY seq LIMIT ?"; args.append(limit)
        rows = []
        for r in self._conn().execute(q, args):
            d = dict(r); d["data"] = json.loads(d["data"]); rows.append(d)
        return rows

    def claim(self, iid, lease_s=300, expected_status=None):
        with self.tx() as c:
            row = c.execute("SELECT status,lease_until FROM maintenance_incidents WHERE id=?", (iid,)).fetchone()
            if not row:
                return False
            if row["lease_until"] > now() or (expected_status and row["status"] != expected_status):
                return False
            c.execute("UPDATE maintenance_incidents SET lease_until=?,updated_at=?,version=version+1 WHERE id=?", (now()+lease_s, now(), iid))
            return True

    def update_incident(self, iid, expected_version, **fields):
        allowed = {"status", "diagnosis", "plan", "summary", "severity", "attempts"}
        if not set(fields) <= allowed:
            raise ValueError("unsupported incident field")
        values = [_json(fields[k]) if k in ("diagnosis", "plan") else fields[k] for k in fields]
        with self.tx() as c:
            cur = c.execute("""UPDATE maintenance_incidents SET %s,updated_at=?,version=version+1,lease_until=0
 WHERE id=? AND version=?""" % ",".join(f"{k}=?" for k in fields), (*values, now(), iid, expected_version))
            if cur.rowcount != 1:
                return False
            self._event(c, "incident_updated", fields, incident_id=iid)
            return True

    def set_control(self, key, value, actor="system"):
        with self.tx() as c:
            c.execute("INSERT INTO maintenance_control(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, _json(value)))
            self._event(c, "control_changed", {"key": key, "value": value}, actor=actor)

    def control(self, key, default=None):
        row = self._conn().execute("SELECT value FROM maintenance_control WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    # -- runs ---------------------------------------------------------------------
    def create_run(self, incident_id, kind, stage, request=None, model=None):
        rid = uuid.uuid4().hex
        with self.tx() as c:
            c.execute("INSERT INTO maintenance_runs(id,incident_id,kind,status,stage,request,model,created_at,updated_at) VALUES(?,?,?,'queued',?,?,?,?,?)",
                      (rid, incident_id, kind, stage, _json(request or {}), model, now(), now()))
            self._event(c, "run_queued", {"kind": kind, "stage": stage}, incident_id=incident_id, run_id=rid)
        return rid

    def start_run(self, rid, lease_s=600):
        with self.tx() as c:
            cur = c.execute("UPDATE maintenance_runs SET status='running',lease_until=?,updated_at=? WHERE id=? AND status='queued'", (now()+lease_s, now(), rid))
            if cur.rowcount != 1:
                return False
            self._event(c, "run_started", {}, run_id=rid)
            return True

    def finish_run(self, rid, status, result=None, error=None, cost=0):
        with self.tx() as c:
            cur = c.execute("UPDATE maintenance_runs SET status=?,result=?,error=?,cost=?,finished_at=?,updated_at=?,lease_until=0 WHERE id=? AND status='running'", (status, _json(result), error, cost, now(), now(), rid))
            if cur.rowcount != 1:
                return False
            self._event(c, "run_finished", {"status": status, "error": error, "cost": cost}, run_id=rid)
            return True

    # -- budgets ------------------------------------------------------------------
    def budgets(self):
        cfg = dict(DEFAULT_BUDGETS); cfg.update(self.control("budgets", {}))
        used = {}
        day = time.strftime("%Y-%m-%d", time.localtime())
        for r in self._conn().execute("SELECT scope,metric,used FROM maintenance_budgets WHERE period=?", (day,)):
            used[f"{r['scope']}:{r['metric']}"] = r["used"]
        global_used = {k: used.get("global:"+k, 0) for k in ("cost", "runs", "changes", "restarts")}
        return {"limits": cfg, "used": global_used, "period": day, "scopes": used}

    @staticmethod
    def _metric_limit(cfg, metric):
        key = {"cost": "daily_cost", "runs": "daily_runs", "changes": "daily_changes", "restarts": "daily_restarts"}[metric]
        return float(cfg[key])

    def reserve(self, incident_id, cost=0, runs=0, changes=0, restarts=0):
        """Atomically reserve incident and global budgets. Rolls back on exhaustion."""
        requested = {"cost": cost, "runs": runs, "changes": changes, "restarts": restarts}
        day = time.strftime("%Y-%m-%d", time.localtime())
        cfg = dict(DEFAULT_BUDGETS)
        cfg.update(self.control("budgets", {}))
        with self.tx() as c:
            if c.execute("SELECT 1 FROM maintenance_breakers WHERE scope='global' AND until_ts>?", (now(),)).fetchone():
                return False, "global circuit breaker open"
            inc_cost = c.execute("SELECT coalesce(sum(cost),0) FROM maintenance_runs WHERE incident_id=?", (incident_id,)).fetchone()[0]
            if inc_cost + cost > float(cfg["max_incident_cost"]):
                return False, "incident cost budget exhausted"
            for scope in ("global", "incident:"+incident_id):
                for metric, amount in requested.items():
                    if not amount:
                        continue
                    limit = self._metric_limit(cfg, metric) if scope == "global" else (float(cfg["max_incident_cost"]) if metric == "cost" else float(cfg["max_actions_per_incident"]))
                    row = c.execute("SELECT used FROM maintenance_budgets WHERE scope=? AND period=? AND metric=?", (scope, day, metric)).fetchone()
                    current = row[0] if row else 0
                    if current + amount > limit + 1e-9:
                        return False, f"{scope} {metric} budget exhausted"
            for metric, amount in requested.items():
                if amount:
                    for scope in ("global", "incident:"+incident_id):
                        c.execute("""INSERT INTO maintenance_budgets(scope,period,metric,used) VALUES(?,?,?,?)
 ON CONFLICT(scope,period,metric) DO UPDATE SET used=used+excluded.used""", (scope, day, metric, amount))
            return True, "reserved"

    # -- cooldowns / breakers -----------------------------------------------------
    def set_cooldown(self, scope, seconds, reason):
        with self.tx() as c:
            c.execute("INSERT INTO maintenance_cooldowns(scope,until_ts,reason) VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET until_ts=excluded.until_ts,reason=excluded.reason", (scope, now()+seconds, reason))
            self._event(c, "cooldown_set", {"scope": scope, "seconds": seconds, "reason": reason})

    def open_breaker(self, scope, seconds, reason):
        with self.tx() as c:
            c.execute("INSERT INTO maintenance_breakers(scope,until_ts,reason,created_at) VALUES(?,?,?,?) ON CONFLICT(scope) DO UPDATE SET until_ts=excluded.until_ts,reason=excluded.reason", (scope, now()+seconds, reason, now()))
            self._event(c, "breaker_opened", {"scope": scope, "seconds": seconds, "reason": reason})

    def reset_breaker(self, scope, actor="system"):
        with self.tx() as c:
            c.execute("DELETE FROM maintenance_breakers WHERE scope=?", (scope,))
            self._event(c, "breaker_reset", {"scope": scope}, actor=actor)

    def guard(self, resource, incident_id):
        for row in self._conn().execute("SELECT * FROM maintenance_breakers WHERE until_ts>?", (now(),)):
            if row["scope"] in ("global", resource):
                return False, row["reason"]
        row = self._conn().execute("SELECT until_ts,reason FROM maintenance_cooldowns WHERE scope=?", (resource,)).fetchone()
        if row and row["until_ts"] > now():
            return False, row["reason"]
        active = self._conn().execute("SELECT count(*) FROM maintenance_runs WHERE status='running'").fetchone()[0]
        if active >= int(self.control("budgets", DEFAULT_BUDGETS)["max_concurrent"]):
            return False, "concurrency budget exhausted"
        return True, ""

    # -- harness revisions --------------------------------------------------------
    def save_harness_revision(self, name, content, *, base_revision=None, base_hash=None, status="draft", activate=False):
        content = _json(content)
        import hashlib
        digest = hashlib.sha256(content.encode()).hexdigest()
        with self.tx() as c:
            row = c.execute("SELECT max(revision) FROM maintenance_harnesses WHERE name=?", (name,)).fetchone()
            rev = (row[0] or 0) + 1
            c.execute("INSERT INTO maintenance_harnesses(name,revision,status,content,content_hash,base_revision,base_hash,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (name, rev, status, content, digest, base_revision, base_hash, now(), now()))
            if activate:
                self.activate_harness_tx(c, name, rev)
            self._event(c, "harness_revised", {"name": name, "revision": rev, "status": status, "hash": digest})
            return rev, digest

    @staticmethod
    def activate_harness_tx(c, name, revision):
        row = c.execute("SELECT status FROM maintenance_harnesses WHERE name=? AND revision=?", (name, revision)).fetchone()
        if not row:
            raise ValueError("harness revision unavailable")
        c.execute("UPDATE maintenance_harnesses SET status='retired',updated_at=? WHERE name=? AND revision<>? AND status='active'", (now(), name, revision))
        c.execute("UPDATE maintenance_harnesses SET status='active',updated_at=? WHERE name=? AND revision=?", (now(), name, revision))
        c.execute("INSERT INTO maintenance_active_harnesses(name,revision,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET revision=excluded.revision,updated_at=excluded.updated_at", (name, revision, now()))

    def activate_harness(self, name, revision):
        with self.tx() as c:
            self.activate_harness_tx(c, name, revision)
            self._event(c, "harness_activated", {"name": name, "revision": revision})

    def retire_harness(self, name, revision=None):
        with self.tx() as c:
            if revision is None:
                c.execute("UPDATE maintenance_harnesses SET status='retired',updated_at=? WHERE name=?", (now(), name))
                c.execute("DELETE FROM maintenance_active_harnesses WHERE name=?", (name,))
            else:
                c.execute("UPDATE maintenance_harnesses SET status='retired',updated_at=? WHERE name=? AND revision=?", (now(), name, revision))
                c.execute("DELETE FROM maintenance_active_harnesses WHERE name=? AND revision=?", (name, revision))
            self._event(c, "harness_retired", {"name": name, "revision": revision})

    def list_harnesses(self):
        rows = [dict(r) for r in self._conn().execute("SELECT * FROM maintenance_harnesses ORDER BY name,revision DESC")]
        for row in rows:
            row["content"] = json.loads(row["content"])
        return rows

    def overview(self):
        c = self._conn()
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status,count(*) n FROM maintenance_incidents GROUP BY status")}
        day = time.strftime("%Y-%m-%d", time.localtime())
        enabled = os.environ.get("YATTERRA_MAINTENANCE_ENABLED", "0") == "1"
        try:
            with open(siteconf.path("maintenance.status")) as f:
                status = json.load(f)
            enabled = enabled or (status.get("enabled") is True and now() - float(status.get("ts", 0)) < 180)
        except (OSError, ValueError, TypeError):
            pass
        return {"enabled": enabled,
                "mode": self.control("mode", "observe"), "incidents": counts,
                "resolved_today": c.execute("SELECT count(*) FROM maintenance_incidents WHERE status='resolved' AND date(resolved_at,'unixepoch','localtime')=?", (day,)).fetchone()[0],
                "budgets": self.budgets(),
                "breakers": [dict(r) for r in c.execute("SELECT * FROM maintenance_breakers WHERE until_ts>?", (now(),))],
                "recent": self.list_incidents(limit=20)}
