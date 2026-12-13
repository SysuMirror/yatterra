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
MYSQL_TABLES = ("terminals",)
MYSQL_DDL = ("""CREATE TABLE IF NOT EXISTS rt_terminals (
    id VARCHAR(34) PRIMARY KEY, pod VARCHAR(255) NOT NULL,
    pod_uid TEXT NOT NULL, scope VARCHAR(16) NOT NULL,
    owner VARCHAR(255) NOT NULL, tmux_name VARCHAR(64) NOT NULL UNIQUE,
    socket_key VARCHAR(255) NOT NULL, display_name VARCHAR(255) NOT NULL,
    created_at DOUBLE NOT NULL, last_attached_at DOUBLE NULL,
    archived_at DOUBLE NULL, lost INT NOT NULL DEFAULT 0,
    pinned INT NOT NULL DEFAULT 0, locked INT NOT NULL DEFAULT 0,
    writer TEXT NULL, connection_id VARCHAR(255) NULL,
    lease_until DOUBLE NULL,
    INDEX idx_terminals_pod (pod, archived_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",)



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
    def __init__(self, path=None, now=time.time, backend=None):
        self.path = path or db_path()
        self.now = now
        self.backend = backend or os.environ.get("YATTERRA_TERMINAL_BACKEND") or os.environ.get("YATTERRA_DB_BACKEND") or "sqlite"
        if self.backend not in ("sqlite", "mysql"):
            raise ValueError("unsupported terminal backend")
        self.lock = threading.RLock()
        if self.backend == "sqlite":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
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
                writer TEXT, connection_id TEXT, lease_until REAL)""")
            # Existing installations gain the same columns without rebuilding metadata.
            columns = {r[1] for r in db.execute("PRAGMA table_info(terminals)")}
            if "pinned" not in columns:
                db.execute("ALTER TABLE terminals ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            if "locked" not in columns:
                db.execute("ALTER TABLE terminals ADD COLUMN locked INTEGER NOT NULL DEFAULT 0")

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
            sql = sql.replace("terminals", runtime_db.table("terminals"))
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

    def update(self, tid, **fields):
        allowed = {"display_name", "scope", "last_attached_at", "archived_at", "lost",
                   "writer", "connection_id", "lease_until", "pinned", "locked"}
        if not fields or not set(fields) <= allowed:
            raise ValueError("invalid fields")
        with self.lock, self.connect() as db:
            db.execute(self._sql("UPDATE terminals SET " + ",".join(k + "=?" for k in fields)
                       + " WHERE id=?"), (*fields.values(), tid))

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
            old = row["connection_id"]
            if old and old != connection_id and (row["lease_until"] or 0) > now and not take_over:
                raise TerminalError("BUSY", "终端正被其他连接使用", 409)
            db.execute(self._sql("UPDATE terminals SET writer=?,connection_id=?,lease_until=? WHERE id=?"),
                       (connection_id, connection_id, now + lease, tid))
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

    def renew(self, tid, connection_id, lease=30):
        """Extend only the current writer's lease; stale readers cannot renew it."""
        with self.lock, self._transaction() as db:
            db.execute(self._sql("UPDATE terminals SET lease_until=? WHERE id=? AND connection_id=?"),
                       (self.now() + lease, tid, connection_id))

    def release(self, tid, connection_id):
        with self.lock, self._transaction() as db:
            db.execute(self._sql("""UPDATE terminals SET writer=NULL,connection_id=NULL,lease_until=NULL
                          WHERE id=? AND connection_id=?"""), (tid, connection_id))

    def is_writer(self, tid, connection_id):
        row = self.get(tid)
        return (row["connection_id"] == connection_id
                and (row["lease_until"] or 0) > self.now())


def authorize(pod, level="member"):
    """Resolve actor and pod, rechecking membership on every call."""
    actor = current_user_obj()
    pod_info = groups.load_state().get("groups", {}).get(pod)
    if not actor:
        raise TerminalError("FORBIDDEN", "未登录", 401)
    if not pod_info:
        raise TerminalError("POD_NOT_FOUND", "Pod 不存在", 404)
    if not users.can_pod(actor, pod_info, level):
        raise TerminalError("FORBIDDEN", "无权访问该 Pod 终端", 403)
    return actor, pod_info


def can_manage(row, actor, pod_info):
    return row["owner"] == actor["username"] or actor["username"] in pod_info.get("owners", [])


def public_row(row, installed=False):
    """API projection: never leak socket paths, Pod UID or lease internals."""
    out = {k: row.get(k) for k in ("id", "scope", "owner", "created_at", "state", "lost")}
    out.update(name=row.get("display_name"), tmuxInstalled=installed,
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
        if scope not in _SCOPES:
            raise TerminalError("BAD_SCOPE", "scope 无效")
        cap = backend.capabilities(pod)
        lease = actor()
        rows = registry.visible(pod, lease, scope)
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
        backend.ensure_capability(pod)
        row = registry.create(pod, uid, scope, actor(), name)
        try:
            backend.create(pod, row)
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
