"""Persistent terminal metadata and REST API.

tmux is the source of liveness; the registry stores ownership and attachment
leases. SQLite remains the default; MySQL enables cross-process lease claims.
"""
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

import audit
import groups
import siteconf
import users
from flask import Blueprint, g, jsonify, request
from api._auth import current_user_obj

try:
    _DEFAULT_DB = siteconf.path("terminal_sessions.db")
except Exception:
    _DEFAULT_DB = "/srv/yatterra/terminal_sessions.db"

ID_RE = re.compile(r"^t_[0-9a-f]{32}$")
_SCOPES = {"personal", "shared"}

# Migration tooling consumes these exports; runtime_db owns connection config.
MYSQL_TABLES = ("terminals", "terminal_snapshots", "terminal_restore_locks", "terminal_claude_states")
MYSQL_DDL = ("""CREATE TABLE IF NOT EXISTS rt_terminals (
    id VARCHAR(34) PRIMARY KEY, pod VARCHAR(255) NOT NULL,
    pod_uid TEXT NOT NULL, scope VARCHAR(16) NOT NULL,
    owner VARCHAR(255) NOT NULL, tmux_name VARCHAR(64) NOT NULL UNIQUE,
    socket_key VARCHAR(255) NOT NULL, display_name VARCHAR(255) NOT NULL,
    created_at DOUBLE NOT NULL, last_attached_at DOUBLE NULL,
    archived_at DOUBLE NULL, lost INT NOT NULL DEFAULT 0,
    pinned INT NOT NULL DEFAULT 0, locked INT NOT NULL DEFAULT 0,
    writer TEXT NULL, connection_id VARCHAR(255) NULL,
    lease_until DOUBLE NULL, attachment_epoch INT NOT NULL DEFAULT 0,
    revision INT NOT NULL DEFAULT 1,
    restore_state VARCHAR(32) NOT NULL DEFAULT 'unknown',
    restore_reason VARCHAR(64) NULL, restore_error TEXT NULL,
    restore_started_at DOUBLE NULL, restore_completed_at DOUBLE NULL,
    INDEX idx_terminals_pod (pod, archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
"""CREATE TABLE IF NOT EXISTS rt_terminal_snapshots (
    terminal_id VARCHAR(34) NOT NULL, source_pod_uid TEXT NOT NULL,
    captured_at DOUBLE NOT NULL, schema_version INT NOT NULL,
    payload_ref VARCHAR(255) NOT NULL, payload_size INT NOT NULL,
    payload_sha256 CHAR(64) NOT NULL, ready INT NOT NULL DEFAULT 0,
    expires_at DOUBLE NULL,
    PRIMARY KEY (terminal_id, captured_at),
    INDEX idx_snapshots_ready (terminal_id, ready, captured_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
"""CREATE TABLE IF NOT EXISTS rt_terminal_restore_locks (
    lock_key VARCHAR(255) PRIMARY KEY, owner VARCHAR(64) NOT NULL,
    lease_until DOUBLE NOT NULL, acquired_at DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
"""CREATE TABLE IF NOT EXISTS rt_terminal_claude_states (
    terminal_id VARCHAR(34) PRIMARY KEY, source_pod_uid TEXT NOT NULL,
    session_id VARCHAR(36) NOT NULL, state VARCHAR(32) NOT NULL,
    last_event VARCHAR(64) NULL, event_at DOUBLE NOT NULL,
    event_generation VARCHAR(32) NULL,
    restore_generation VARCHAR(64) NULL, continue_result VARCHAR(16) NULL,
    captured_at DOUBLE NOT NULL, last_error TEXT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")



class _CursorDB:
    """Expose the small cursor surface used by the registry."""
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        self._cursor.execute(sql, params)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def rowcount(self):
        return self._cursor.rowcount


class TerminalError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def db_path():
    return os.environ.get("YATTERRA_TERMINAL_SESSIONS_DB") or _DEFAULT_DB


def socket_key(scope, owner):
    # Personal/shared isolation is enforced by the registry ACL. A single tmux
    # socket lets scope changes preserve the live session and all its processes.
    return "shared.sock"


def valid_name(value):
    if not isinstance(value, str):
        return False
    return 1 <= len(value.strip()) <= 64 and not any(ord(c) < 32 or ord(c) == 127 for c in value)


class Registry:
    def __init__(self, path=None, now=time.time, backend=None, init_schema=True):
        self.path = path or db_path()
        self.now = now
        self.backend = backend or os.environ.get("YATTERRA_TERMINAL_BACKEND") or os.environ.get("YATTERRA_DB_BACKEND") or "sqlite"
        if self.backend not in ("sqlite", "mysql"):
            raise ValueError("unsupported terminal backend")
        self.lock = threading.RLock()
        if self.backend == "sqlite":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        if init_schema:
            self._schema()

    def _schema(self):
        if self.backend == "mysql":
            import runtime_db
            runtime_db.execute_ddl("terminal", MYSQL_DDL)
            return
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS terminals (
                id TEXT PRIMARY KEY, pod TEXT NOT NULL, pod_uid TEXT NOT NULL,
                scope TEXT NOT NULL, owner TEXT NOT NULL, tmux_name TEXT NOT NULL UNIQUE,
                socket_key TEXT NOT NULL, display_name TEXT NOT NULL,
                created_at REAL NOT NULL, last_attached_at REAL,
                archived_at REAL, lost INTEGER NOT NULL DEFAULT 0,
                pinned INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0,
                writer TEXT, connection_id TEXT, lease_until REAL,
                attachment_epoch INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 1,
                restore_state TEXT NOT NULL DEFAULT 'unknown',
                restore_reason TEXT, restore_error TEXT,
                restore_started_at REAL, restore_completed_at REAL)""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(terminals)")}
            additions = {
                "pinned": "INTEGER NOT NULL DEFAULT 0",
                "locked": "INTEGER NOT NULL DEFAULT 0",
                "revision": "INTEGER NOT NULL DEFAULT 1",
                "restore_state": "TEXT NOT NULL DEFAULT 'unknown'",
                "restore_reason": "TEXT", "restore_error": "TEXT",
                "restore_started_at": "REAL", "restore_completed_at": "REAL",
                "attachment_epoch": "INTEGER NOT NULL DEFAULT 0",
            }
            for name, ddl in additions.items():
                if name not in columns:
                    db.execute("ALTER TABLE terminals ADD COLUMN " + name + " " + ddl)
            db.execute("""CREATE TABLE IF NOT EXISTS terminal_snapshots (
                terminal_id TEXT NOT NULL, source_pod_uid TEXT NOT NULL,
                captured_at REAL NOT NULL, schema_version INTEGER NOT NULL,
                payload_ref TEXT NOT NULL, payload_size INTEGER NOT NULL,
                payload_sha256 TEXT NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
                expires_at REAL, PRIMARY KEY (terminal_id, captured_at))""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_ready ON terminal_snapshots(terminal_id,ready,captured_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS terminal_restore_locks (
                lock_key TEXT PRIMARY KEY, owner TEXT NOT NULL,
                lease_until REAL NOT NULL, acquired_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS terminal_claude_states (
                terminal_id TEXT PRIMARY KEY, source_pod_uid TEXT NOT NULL,
                session_id TEXT NOT NULL, state TEXT NOT NULL,
                last_event TEXT, event_at REAL NOT NULL,
                event_generation TEXT,
                restore_generation TEXT, continue_result TEXT,
                captured_at REAL NOT NULL, last_error TEXT)""")

    def _mysql_migrate(self):
        """CREATE TABLE IF NOT EXISTS does not upgrade existing installations."""
        import runtime_db
        columns = {
            "revision": "INT NOT NULL DEFAULT 1",
            "restore_state": "VARCHAR(32) NOT NULL DEFAULT 'unknown'",
            "restore_reason": "VARCHAR(64) NULL", "restore_error": "TEXT NULL",
            "restore_started_at": "DOUBLE NULL", "restore_completed_at": "DOUBLE NULL",
            "attachment_epoch": "INT NOT NULL DEFAULT 0",
        }
        with runtime_db.tx("terminal") as (cn, cur):
            cur.execute("SHOW COLUMNS FROM " + runtime_db.table("terminals"))
            existing = {row["Field"] if isinstance(row, dict) else row[0] for row in cur.fetchall()}
            for name, ddl in columns.items():
                if name not in existing:
                    cur.execute("ALTER TABLE " + runtime_db.table("terminals") +
                                " ADD COLUMN " + name + " " + ddl)

    @contextmanager
    def connect(self):
        if self.backend == "mysql":
            import runtime_db
            with runtime_db.connect("terminal") as cn:
                cn.autocommit(True)
                with cn.cursor() as db:
                    yield _CursorDB(db)
            return
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _sql(self, sql):
        if self.backend == "mysql":
            import runtime_db
            for logical in MYSQL_TABLES:
                sql = re.sub(r"\b" + logical + r"\b", runtime_db.table(logical), sql)
            return runtime_db.params(sql)
        return sql

    def create(self, pod, uid, scope, owner, name):
        if scope not in _SCOPES or not valid_name(name):
            raise TerminalError("BAD_NAME", "scope 或显示名无效")
        tid = "t_" + secrets.token_hex(16)
        row = dict(id=tid, pod=pod, pod_uid=uid, scope=scope, owner=owner,
                   tmux_name="yt_" + tid, socket_key=socket_key(scope, owner),
                   display_name=name.strip(), created_at=self.now())
        with self.lock, self.connect() as db:
            db.execute(self._sql("""INSERT INTO terminals
                (id,pod,pod_uid,scope,owner,tmux_name,socket_key,display_name,created_at)
                VALUES (?,?,?,?,?,?,?,?,?)"""),
                tuple(row[k] for k in ("id", "pod", "pod_uid", "scope", "owner", "tmux_name",
                                       "socket_key", "display_name", "created_at")))
        return self.get(tid)

    def get(self, tid):
        if not isinstance(tid, str) or not ID_RE.fullmatch(tid):
            raise TerminalError("BAD_TERMINAL", "终端 ID 无效", 404)
        with self.connect() as db:
            row = db.execute(self._sql("SELECT * FROM terminals WHERE id=?"), (tid,)).fetchone()
        if not row:
            raise TerminalError("NOT_FOUND", "终端不存在", 404)
        return dict(row)

    def visible(self, pod, actor, scope=None):
        with self.connect() as db:
            rows = db.execute(self._sql("SELECT * FROM terminals WHERE pod=? AND archived_at IS NULL"), (pod,)).fetchall()
        return sorted([dict(r) for r in rows if (r["scope"] == "shared" or r["owner"] == actor)
                and (scope is None or r["scope"] == scope)],
                key=lambda r: (-bool(r.get("pinned")), -(r.get("created_at") or 0)))

    def active(self):
        with self.connect() as db:
            rows = db.execute(self._sql("SELECT * FROM terminals WHERE archived_at IS NULL")).fetchall()
        return [dict(r) for r in rows]

    def update(self, tid, **fields):
        allowed = {"display_name", "scope", "last_attached_at", "archived_at", "lost",
                   "writer", "connection_id", "lease_until", "pinned", "locked"}
        if not fields or not set(fields) <= allowed:
            raise ValueError("invalid fields")
        with self.lock, self.connect() as db:
            db.execute(self._sql("UPDATE terminals SET " + ",".join(k + "=?" for k in fields)
                       + " WHERE id=?"), (*fields.values(), tid))

    def rebind_pod_uid_if(self, tid, expected_uid, new_uid, expected_revision,
                          state="restored", reason="pod_uid_changed", error=None):
        """Atomically bind a restored terminal; stale workers cannot overwrite it."""
        allowed = {"restoring", "restored", "restore_failed", "waiting_pod"}
        if state not in allowed:
            raise ValueError("invalid restore state")
        with self.lock, self._transaction() as db:
            cur = db.execute(self._sql("""UPDATE terminals SET pod_uid=?,revision=revision+1,
                restore_state=?,restore_reason=?,restore_error=?,
                restore_completed_at=?,lost=0 WHERE id=? AND pod_uid=?
                AND revision=? AND archived_at IS NULL"""),
                (new_uid, state, reason, error, self.now(), tid, expected_uid, expected_revision))
            return cur.rowcount == 1

    def set_restore_state_if(self, tid, expected_revision, state, reason=None, error=None):
        allowed = {"waiting_pod", "restoring", "restored", "restore_failed", "unknown"}
        if state not in allowed:
            raise ValueError("invalid restore state")
        with self.lock, self._transaction() as db:
            cur = db.execute(self._sql("""UPDATE terminals SET revision=revision+1,
                restore_state=?,restore_reason=?,restore_error=?,
                restore_started_at=?,restore_completed_at=? WHERE id=?
                AND revision=? AND archived_at IS NULL"""),
                (state, reason, error, self.now() if state == "restoring" else None,
                 self.now() if state in {"restored", "restore_failed"} else None,
                 tid, expected_revision))
            return cur.rowcount == 1

    def acquire_restore_lock(self, key, owner, lease=60):
        now = self.now()
        with self.lock, self._transaction() as db:
            # Expired locks are reclaimable. The conditional insert/update makes
            # this safe across gunicorn workers and both database backends.
            db.execute(self._sql("DELETE FROM terminal_restore_locks WHERE lock_key=? AND lease_until<?"),
                       (key, now))
            try:
                db.execute(self._sql("INSERT INTO terminal_restore_locks(lock_key,owner,lease_until,acquired_at) VALUES (?,?,?,?)"),
                           (key, owner, now + lease, now))
                return True
            except Exception as exc:
                if self.backend == "sqlite" or getattr(exc, "args", [None])[0] == 1062:
                    return False
                raise

    def release_restore_lock(self, key, owner):
        with self.lock, self._transaction() as db:
            db.execute(self._sql("DELETE FROM terminal_restore_locks WHERE lock_key=? AND owner=?"), (key, owner))

    def put_snapshot(self, tid, source_uid, captured_at, payload_ref, size, sha256,
                     schema_version=1, ttl=None):
        with self.lock, self._transaction() as db:
            db.execute(self._sql("""INSERT INTO terminal_snapshots
                (terminal_id,source_pod_uid,captured_at,schema_version,payload_ref,
                 payload_size,payload_sha256,ready,expires_at) VALUES (?,?,?,?,?,?,?,1,?)"""),
                (tid, source_uid, captured_at, schema_version, payload_ref, size, sha256,
                 self.now() + ttl if ttl else None))
            db.execute(self._sql("""DELETE FROM terminal_snapshots WHERE terminal_id=?
                AND captured_at NOT IN (SELECT captured_at FROM
                (SELECT captured_at FROM terminal_snapshots WHERE terminal_id=?
                 ORDER BY captured_at DESC LIMIT 2) keep)"""), (tid, tid))

    def latest_snapshot(self, tid):
        with self.connect() as db:
            row = db.execute(self._sql("""SELECT * FROM terminal_snapshots
                WHERE terminal_id=? AND ready=1 AND (expires_at IS NULL OR expires_at>?)
                ORDER BY captured_at DESC LIMIT 1"""), (tid, self.now())).fetchone()
        return dict(row) if row else None

    def put_claude_state(self, tid, meta):
        with self.lock, self._transaction() as db:
            db.execute(self._sql("""INSERT INTO terminal_claude_states
                (terminal_id,source_pod_uid,session_id,state,last_event,event_at,event_generation,captured_at)
                VALUES (?,?,?,?,?,?,?,?) ON DUPLICATE KEY UPDATE
                source_pod_uid=VALUES(source_pod_uid),session_id=VALUES(session_id),
                state=VALUES(state),last_event=VALUES(last_event),event_at=VALUES(event_at),event_generation=VALUES(event_generation),
                captured_at=VALUES(captured_at),continue_result=IF(VALUES(source_pod_uid)<>source_pod_uid,NULL,continue_result),restore_generation=IF(VALUES(source_pod_uid)<>source_pod_uid,NULL,restore_generation)
                WHERE VALUES(event_at)>=event_at""") if self.backend == "mysql" else self._sql("""
                INSERT INTO terminal_claude_states
                (terminal_id,source_pod_uid,session_id,state,last_event,event_at,event_generation,captured_at)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(terminal_id) DO UPDATE SET
                source_pod_uid=excluded.source_pod_uid,session_id=excluded.session_id,
                state=excluded.state,last_event=excluded.last_event,event_at=excluded.event_at,event_generation=excluded.event_generation,
                captured_at=excluded.captured_at,continue_result=CASE WHEN excluded.source_pod_uid<>source_pod_uid THEN NULL ELSE continue_result END,restore_generation=CASE WHEN excluded.source_pod_uid<>source_pod_uid THEN NULL ELSE restore_generation END
                WHERE excluded.event_at>=terminal_claude_states.event_at"""),
                (tid, meta["pod_uid"], meta["session_id"], meta["state"],
                 meta.get("last_event"), meta["event_at"], meta.get("generation"), self.now()))

    def get_claude_state(self, tid):
        with self.connect() as db:
            row = db.execute(self._sql("SELECT * FROM terminal_claude_states WHERE terminal_id=?"),
                             (tid,)).fetchone()
        return dict(row) if row else None

    def claude_states(self):
        """Every recorded Claude state in one query; the sweeps need a cheap
        "is this a Claude terminal?" test without a probe per row."""
        with self.connect() as db:
            rows = db.execute(self._sql("SELECT * FROM terminal_claude_states")).fetchall()
        return {dict(r)["terminal_id"]: dict(r) for r in rows}

    def delete_claude_state(self, tid):
        with self.lock, self._transaction() as db:
            db.execute(self._sql("DELETE FROM terminal_claude_states WHERE terminal_id=?"), (tid,))

    def claim_claude_continue(self, tid, uid, session_id, generation):
        """Claim once for this session; the caller validates the source UID."""
        with self.lock, self._transaction() as db:
            cur = db.execute(self._sql("""UPDATE terminal_claude_states
                SET continue_result='sending',restore_generation=?
                WHERE terminal_id=? AND session_id=?
                AND state IN ('working','starting')
                AND (continue_result IS NULL OR continue_result='failed')"""),
                (generation, tid, session_id))
            return cur.rowcount == 1

    def finish_claude_continue(self, tid, generation, result):
        with self.lock, self._transaction() as db:
            db.execute(self._sql("""UPDATE terminal_claude_states SET continue_result=?
                WHERE terminal_id=? AND restore_generation=?"""), (result, tid, generation))

    def claim(self, tid, connection_id, take_over=False, lease=30):
        if not isinstance(connection_id, str) or not ID_RE.fullmatch(tid):
            raise TerminalError("BAD_TERMINAL", "终端 ID 无效", 404)
        now = self.now()
        # A dedicated connection holds the row lock through the decision and
        # update, so concurrent processes cannot both become the writer.
        with self.lock, self._transaction() as db:
            query = "SELECT * FROM terminals WHERE id=?"
            if self.backend == "mysql":
                query += " FOR UPDATE"
            row = db.execute(self._sql(query), (tid,)).fetchone()
            if not row:
                raise TerminalError("NOT_FOUND", "终端不存在", 404)
            row = dict(row)
            old = row["connection_id"]
            if old and old != connection_id and (row["lease_until"] or 0) > now and not take_over:
                raise TerminalError("BUSY", "终端正被其他连接使用", 409)
            epoch = int(row.get("attachment_epoch") or 0) + 1
            db.execute(self._sql(
                "UPDATE terminals SET writer=?,connection_id=?,lease_until=?,attachment_epoch=? WHERE id=?"),
                       (connection_id, connection_id, now + lease, epoch, tid))
            row = db.execute(self._sql("SELECT * FROM terminals WHERE id=?"), (tid,)).fetchone()
        return dict(row)

    @contextmanager
    def _transaction(self):
        if self.backend == "mysql":
            import runtime_db
            with runtime_db.tx("terminal") as (cn, cur):
                yield _CursorDB(cur)
            return
        with self.connect() as db:
            yield db

    def renew(self, tid, connection_id, lease=30, attachment_epoch=None):
        """Extend only the current writer's lease; stale readers cannot renew it."""
        with self.lock, self._transaction() as db:
            if attachment_epoch is None:
                sql = "UPDATE terminals SET lease_until=? WHERE id=? AND connection_id=?"
                params = (self.now() + lease, tid, connection_id)
            else:
                sql = ("UPDATE terminals SET lease_until=? WHERE id=? AND connection_id=? "
                       "AND attachment_epoch=?")
                params = (self.now() + lease, tid, connection_id, int(attachment_epoch))
            cur = db.execute(self._sql(sql), params)
            return getattr(cur, "rowcount", 0) == 1

    def release(self, tid, connection_id, attachment_epoch=None):
        with self.lock, self._transaction() as db:
            if attachment_epoch is None:
                sql = ("UPDATE terminals SET writer=NULL,connection_id=NULL,lease_until=NULL "
                       "WHERE id=? AND connection_id=?")
                params = (tid, connection_id)
            else:
                sql = ("UPDATE terminals SET writer=NULL,connection_id=NULL,lease_until=NULL "
                       "WHERE id=? AND connection_id=? AND attachment_epoch=?")
                params = (tid, connection_id, int(attachment_epoch))
            db.execute(self._sql(sql), params)

    def is_writer(self, tid, connection_id):
        row = self.get(tid)
        return (row["connection_id"] == connection_id
                and (row["lease_until"] or 0) > self.now())

    def writer_lease_active(self, row):
        """True when some connection currently holds an unexpired writer lease."""
        return bool(row.get("writer") and row.get("connection_id")
                      and (row.get("lease_until") or 0) > self.now())


def authorize_actor(actor, pod, level="member"):
    """Recheck pod membership for an already-resolved actor.

    Background threads (transport replacement) have no Flask request context,
    so they must re-verify with the actor captured at attach time instead of
    resolving the current user from ``g``.
    """
    pod_info = groups.load_state().get("groups", {}).get(pod)
    if not actor:
        raise TerminalError("FORBIDDEN", "未登录", 401)
    if not pod_info:
        raise TerminalError("POD_NOT_FOUND", "Pod 不存在", 404)
    if not users.can_pod(actor, pod_info, level):
        raise TerminalError("FORBIDDEN", "无权访问该 Pod 终端", 403)
    return actor, pod_info


def authorize(pod, level="member"):
    """Resolve actor and pod, rechecking membership on every call."""
    return authorize_actor(current_user_obj(), pod, level)


def can_manage(row, actor, pod_info):
    return row["owner"] == actor["username"] or actor["username"] in pod_info.get("owners", [])


def public_row(row, installed=False):
    """API projection: never leak socket paths, Pod UID or lease internals."""
    out = {k: row.get(k) for k in ("id", "scope", "owner", "created_at", "state", "lost")}
    out.update(name=row.get("display_name"), tmuxInstalled=installed,
               restoreState=row.get("restore_state", "unknown"),
               restoreReason=row.get("restore_reason"),
               restoreError=row.get("restore_error"),
               snapshotAt=row.get("snapshot_at"),
               historyMayBeIncomplete=row.get("restore_state") == "restored",
               processesPreserved=False,
               pinned=bool(row.get("pinned")), locked=bool(row.get("locked")),
               attached=bool(row.get("writer") and (row.get("lease_until") or 0) > time.time()),
               canWrite=True, canManage=False)
    return out


def terminal_bp(registry, backend):
    bp = Blueprint("persistent_terminals", __name__, url_prefix="/api/pods")

    @bp.before_request
    def authenticate():
        g.api_user = current_user_obj()
        if not g.api_user:
            return jsonify(error="未认证", code="FORBIDDEN"), 401

    def actor():
        return g.api_user["username"]

    def access(pod):
        return authorize(pod)[1]

    def owned(pod, tid):
        row = registry.get(tid)
        if row["pod"] != pod or not (row["scope"] == "shared" or row["owner"] == actor()):
            raise TerminalError("FORBIDDEN", "无权访问该终端", 403)
        return row

    @bp.get("/<pod>/terminals")
    def list_terminals(pod):
        access(pod)
        scope = request.args.get("scope", "personal")
        if scope not in (*_SCOPES, "all"):
            raise TerminalError("BAD_SCOPE", "scope 无效")
        try:
            cap = backend.capabilities(pod)
        except TerminalError as exc:
            if exc.code != "POD_NOT_RUNNING":
                raise
            cap = {"installed": False}
        lease = actor()
        rows = registry.visible(pod, lease, None if scope == "all" else scope)
        descriptions = backend.list_terminals(pod, rows)
        info = access(pod)
        out = []
        for row in rows:
            row.update(descriptions.get(row["id"], {}))
            if row.get("state") == "lost":
                registry.update(row["id"], lost=1)
            item = public_row(row, cap["installed"])
            item["canManage"] = can_manage(row, g.api_user, info)
            out.append(item)
        return jsonify(out)

    @bp.post("/<pod>/terminals")
    def create_terminal(pod):
        access(pod)
        body = request.get_json(silent=True) or {}
        scope = body.get("scope", "personal")
        name = body.get("name", "Terminal")
        if scope not in _SCOPES or not valid_name(name):
            raise TerminalError("BAD_NAME", "显示名须为 1–64 字符且不含控制字符")
        uid = backend.pod_uid(pod)
        row = registry.create(pod, uid, scope, actor(), name)
        try:
            backend.create(pod, row)
            if body.get("claudeRecovery"):
                import claude_session_state
                import uuid as _uuid
                if not claude_session_state.enabled():
                    raise TerminalError("DISABLED", "Claude 恢复模式未启用", 409)
                backend.launch_claude(pod, row, "", _uuid.uuid4().hex, uid)
        except Exception:
            # Keep failed creations visible only as an error; no live tmux exists.
            registry.update(row["id"], archived_at=time.time())
            raise
        audit.record("terminal_create", detail=f"pod={pod} terminal_id={row['id']} scope={scope} owner={actor()}", actor=actor())
        item = public_row(registry.get(row["id"]), True)
        item["canManage"] = True
        return jsonify(item), 201

    @bp.post("/<pod>/terminals/<tid>/rename")
    def rename_terminal(pod, tid):
        info = access(pod)
        row = owned(pod, tid)
        if not can_manage(row, g.api_user, info):
            raise TerminalError("FORBIDDEN", "只有创建者或 Pod owner 可重命名", 403)
        name = (request.get_json(silent=True) or {}).get("name")
        if not valid_name(name):
            raise TerminalError("BAD_NAME", "显示名无效")
        backend.rename(pod, row, name.strip())
        registry.update(tid, display_name=name.strip())
        audit.record("terminal_rename", detail=f"pod={pod} terminal_id={tid}", actor=actor())
        item = public_row(registry.get(tid), True)
        item["canManage"] = True
        return jsonify(item)

    @bp.post("/<pod>/terminals/<tid>/transfer")
    def transfer_terminal(pod, tid):
        info = access(pod)
        row = owned(pod, tid)
        if not can_manage(row, g.api_user, info):
            raise TerminalError("FORBIDDEN", "只有创建者或 Pod owner 可转移会话", 403)
        scope = (request.get_json(silent=True) or {}).get("scope")
        if scope not in _SCOPES or scope == row["scope"]:
            raise TerminalError("BAD_SCOPE", "目标 scope 无效")
        # tmux cannot move a live session between servers/sockets. Keep its
        # existing socket (legacy personal sockets remain valid) and change only
        # the registry ACL; the process tree is never interrupted.
        registry.update(tid, scope=scope)
        audit.record("terminal_transfer", detail=f"pod={pod} terminal_id={tid} from={row['scope']} to={scope}", actor=actor())
        item = public_row(registry.get(tid), True)
        item["canManage"] = True
        return jsonify(item)

    @bp.post("/<pod>/terminals/<tid>/flags")
    def set_terminal_flags(pod, tid):
        info = access(pod)
        row = owned(pod, tid)
        if not can_manage(row, g.api_user, info):
            raise TerminalError("FORBIDDEN", "只有创建者或 Pod owner 可修改会话设置", 403)
        body = request.get_json(silent=True) or {}
        fields = {}
        for key in ("pinned", "locked"):
            if key in body:
                if not isinstance(body[key], bool):
                    raise TerminalError("BAD_FLAGS", f"{key} 必须为布尔值")
                fields[key] = int(body[key])
        if not fields:
            raise TerminalError("BAD_FLAGS", "没有需要更新的设置")
        registry.update(tid, **fields)
        audit.record("terminal_flags", detail=f"pod={pod} terminal_id={tid} fields={','.join(fields)}", actor=actor())
        item = public_row(registry.get(tid), True)
        item["canManage"] = True
        return jsonify(item)

    @bp.post("/<pod>/terminals/<tid>/kill")
    def kill_terminal(pod, tid):
        info = access(pod)
        row = owned(pod, tid)
        if not can_manage(row, g.api_user, info):
            raise TerminalError("FORBIDDEN", "只有创建者或 Pod owner 可结束会话", 403)
        if row.get("locked"):
            raise TerminalError("LOCKED", "会话已锁定，请先解锁再结束", 409)
        backend.kill(pod, row)  # kill-session terminates the tmux session and its processes.
        registry.update(tid, archived_at=time.time(), writer=None, connection_id=None, lease_until=None)
        store = getattr(registry, "snapshot_store", None)
        if store:
            store.cleanup_terminal(tid)
        registry.delete_claude_state(tid)
        audit.record("terminal_kill", detail=f"pod={pod} terminal_id={tid}", actor=actor())
        return jsonify(ok=True)

    @bp.get("/<pod>/terminal-capabilities")
    def get_capabilities(pod):
        access(pod)
        cap = backend.capabilities(pod)
        return jsonify({"tmuxInstalled": cap["installed"], "version": cap.get("version", ""),
                        "installHint": cap.get("installHint", "")})

    @bp.errorhandler(TerminalError)
    def terminal_error(exc):
        audit.record("terminal_error", detail=f"code={exc.code} pod={request.path} actor={actor()}", actor=actor())
        return jsonify(error=exc.message, code=exc.code), exc.status

    return bp
