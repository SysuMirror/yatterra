#!/usr/bin/env python3
"""Multi-user store with 4 roles + pod-level ownership access control.

Users live in the platform's built-in MySQL (configured infra namespace,
ClusterIP service `mysql`).  Database `yatterra`, table `users`.
Root credentials read from <platform root>/db.conf.

Each user row: (username, password, role)
  password = "salt$pbkdf2_hex"  (pbkdf2-hmac-sha256, 100k iterations)

role ∈ super/admin/user/guest. Role expands to a set of fine-grained permissions
(ROLE_PERMS) for non-pod modules (infra/dev/ops/admin). Pod access is
ownership-based: each pod in groups.json has owners/members/pending lists.

Pod access levels:
  pod_role(user, pod_dict) → "owner" | "member" | None
  super/admin → "owner" for all pods
  username in pod["owners"] → "owner"
  username in pod["members"] → "member"
  else → None

Displayed role (implicit admin ownership must not be shown):
  pod_role_explicit(user, pod_dict) → real owners/members membership, else None
  pod_display_role(user, pod_dict)  → explicit role, else 管理员(super/admin),
                                       else 负责人 when the pod has no owner
"""
import json, os, subprocess, hashlib, hmac, secrets, threading, time, uuid, re, logging
from queue import Queue, Empty, Full
import pymysql

import siteconf

log = logging.getLogger("users")

DB_CONF = siteconf.path("db.conf")
OLD_USERS_FILE = siteconf.path("users.json")   # pre-migration backup (read-only)

# --- MySQL connection ---
_MYSQL_HOST = None
_MYSQL_PORT = int(os.environ.get("YATTERRA_MYSQL_PORT", "")
                  or getattr(siteconf, "MYSQL_PORT", 3306))
# _discover_mysql_host() 依赖 kubectl 问 kube-apiserver。开机早期 apiserver 还没
# ready 时 kubectl 会瞬时失败(或超时),此时**绝不能把空结果永久缓存** —— 一旦缓存成
# ""，pymysql 就退化成连 localhost，登录/鉴权/Pod 列表等所有走 DB 的接口全 500
# (现象: 控制台"服务全部有问题")。这里失败后仅延后 _MYSQL_RETRY_AFTER 秒再试。
_MYSQL_RETRY_AFTER = 15.0
_MYSQL_RETRY_AT = 0.0
_INIT_LOCK = threading.Lock()
_INITED = False


def _env_seconds(name, default):
    """Positive integer seconds from env, else default."""
    try:
        value = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# Per-statement timeouts. read_timeout is the one that bit us: a 5s cap turned a
# slow (disk-congested) MySQL read into `(2013, 'Lost connection ... The read
# operation timed out')`, which failed OAuth logins. Give reads/writes headroom
# (still far below the 120s gunicorn timeout); all three are env-tunable.
_MYSQL_CONNECT_TIMEOUT = _env_seconds("YATTERRA_MYSQL_CONNECT_TIMEOUT", 8)
_MYSQL_READ_TIMEOUT = _env_seconds("YATTERRA_MYSQL_READ_TIMEOUT", 20)
_MYSQL_WRITE_TIMEOUT = _env_seconds("YATTERRA_MYSQL_WRITE_TIMEOUT", 20)

# Transient connection-level errors that are worth one transparent retry on a
# fresh connection (server gone away / lost during query / can't connect /
# commands out of sync). Never retried: data/syntax errors.
_TRANSIENT_ERRNOS = frozenset({2003, 2006, 2013, 2014, 1927})



def _mysql_service_name():
    svc = getattr(siteconf, "MYSQL_SERVICE", "")
    if isinstance(svc, str) and svc.strip():
        return svc.strip().split(".", 1)[0]
    return "mysql"


def _discover_mysql_host():
    """Return the MySQL ClusterIP from k3s (stable for the service's lifetime)."""
    try:
        r = subprocess.run(
            ["kubectl", "-n", siteconf.INFRA_NS, "get", "svc",
             _mysql_service_name(),
             "-o", "jsonpath={.spec.clusterIP}"],
            capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def _mysql_fallback_host():
    """Configured host/DNS fallback when ClusterIP discovery is unavailable."""
    for value in (os.environ.get("YATTERRA_MYSQL_HOST", ""),
                  getattr(siteconf, "MYSQL_HOST", ""),
                  getattr(siteconf, "MYSQL_SERVICE", "")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "localhost"


def _db_config():
    global _MYSQL_HOST, _MYSQL_RETRY_AT
    if not _MYSQL_HOST and time.monotonic() >= _MYSQL_RETRY_AT:
        host = _discover_mysql_host() or _mysql_fallback_host()
        if host and host != "localhost":
            _MYSQL_HOST = host
        else:
            # 解析失败:不缓存失败结果,冷却 _MYSQL_RETRY_AFTER 秒后重试,
            # 等 kube-apiserver/网络就绪后自动恢复(无需重启服务)。
            _MYSQL_RETRY_AT = time.monotonic() + _MYSQL_RETRY_AFTER
    host = _MYSQL_HOST or _mysql_fallback_host()
    # prefer env var, fallback to db.conf
    pw = os.environ.get("MYSQL_ROOT_PASSWORD")
    if not pw:
        with open(DB_CONF) as f:
            pw = json.load(f)["mysql_root_password"]
    return {
        "host": host,
        "port": _MYSQL_PORT,
        "user": "root",
        "password": pw,
        "database": "yatterra",
        "charset": "utf8mb4",
        "cursorclass": pymysql.cursors.DictCursor,
        "autocommit": True,   # pooled conns must not hold REPEATABLE-READ
        # snapshots from read-only queries, or newly inserted rows (e.g.
        # API tokens) stay invisible on that conn until restart -> 401s.
        "connect_timeout": _MYSQL_CONNECT_TIMEOUT,
        "read_timeout": _MYSQL_READ_TIMEOUT,
        "write_timeout": _MYSQL_WRITE_TIMEOUT,
    }


# --- connection pool ---
_pool = Queue(maxsize=5)


def _is_transient(exc):
    """True for connection-level errors worth one retry on a fresh connection."""
    return (isinstance(exc, (pymysql.err.OperationalError, pymysql.err.InterfaceError))
            and bool(exc.args) and exc.args[0] in _TRANSIENT_ERRNOS)


class _RetryCursor:
    """Cursor proxy that retries a statement once on a transient connection error.

    On such an error it asks the owning connection proxy to reconnect and then
    re-runs *only that statement* on a fresh cursor.  Every other attribute
    (fetchone/fetchall/rowcount/...) is delegated to the live cursor, so callers
    are unaffected.
    """
    def __init__(self, owner):
        self._owner = owner
        self._cur = None

    def __enter__(self):
        self._cur = self._owner._cn.cursor()
        return self

    def __exit__(self, *exc):
        try:
            if self._cur is not None:
                self._cur.close()
        except Exception:
            pass
        return False

    def _retry(self):
        self._owner._reconnect()
        self._cur = self._owner._cn.cursor()

    def execute(self, sql, args=None):
        try:
            return self._cur.execute(sql) if args is None else self._cur.execute(sql, args)
        except Exception as e:
            if not _is_transient(e):
                raise
            code = e.args[0] if e.args else ""
        log.warning("MySQL transient error %s on execute; reconnecting, retrying once", code)
        self._retry()
        return self._cur.execute(sql) if args is None else self._cur.execute(sql, args)

    def executemany(self, sql, seq):
        try:
            return self._cur.executemany(sql, seq)
        except Exception as e:
            if not _is_transient(e):
                raise
        log.warning("MySQL transient error on executemany; reconnecting, retrying once")
        self._retry()
        return self._cur.executemany(sql, seq)

    def __getattr__(self, name):
        cur = self.__dict__.get("_cur")
        if cur is None:
            raise AttributeError(name)
        return getattr(cur, name)


class _PooledConn:
    """Pooled-connection context manager.

    Enter borrows a live connection (reconnecting a dead one).  The bound value
    is this proxy: ``cursor()`` yields a :class:`_RetryCursor`, and every other
    attribute (commit/rollback/open/ping/...) forwards to the live connection,
    so a mid-query reconnect stays transparent to callers.
    """
    def __enter__(self):
        # Borrow only connections that survive ping(reconnect=True): a
        # TLS conn killed by the server still reports open=True, and reusing
        # it raises "MySQL server has gone away" (500 on every request).
        while True:
            try:
                cn = _pool.get_nowait()
            except Empty:
                break
            if not cn.open:
                continue
            try:
                cn.ping(reconnect=True)
                self._cn = cn
                return self
            except Exception:
                try:
                    cn.close()
                except Exception:
                    pass
        self._cn = pymysql.connect(**_db_config())
        return self

    def _reconnect(self):
        try:
            if self._cn is not None:
                self._cn.close()
        except Exception:
            pass
        self._cn = pymysql.connect(**_db_config())

    def cursor(self):
        return _RetryCursor(self)

    def __getattr__(self, name):
        cn = self.__dict__.get("_cn")
        if cn is None:
            raise AttributeError(name)
        return getattr(cn, name)

    def __exit__(self, exc_type, exc, tb):
        cn = self._cn
        if cn is None:
            return False
        try:
            # A connection that just raised may be half-dead — don't pool it.
            if exc_type is None and cn.open:
                _pool.put_nowait(cn)
            else:
                cn.close()
        except Full:
            cn.close()
        return False

def _conn():
    """Return a pooled connection context manager."""
    return _PooledConn()


def _ensure_init():
    """Create database/table if missing; one-time migration from JSON."""
    global _INITED
    if _INITED:
        return
    with _INIT_LOCK:
        if _INITED:
            return
        cfg = _db_config()
        # connect without database to create it
        cfg_no_db = dict(cfg)
        db_name = cfg_no_db.pop("database")
        with pymysql.connect(**cfg_no_db) as cn:
            with cn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        with pymysql.connect(**cfg) as cn:
            with cn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        username  VARCHAR(64)  PRIMARY KEY,
                        password  VARCHAR(255) NOT NULL,
                        role      VARCHAR(16)  NOT NULL DEFAULT 'user',
                        created_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS api_tokens (
                        id           VARCHAR(32)  PRIMARY KEY,
                        token_hash   VARCHAR(128) NOT NULL,
                        username     VARCHAR(64)  NOT NULL,
                        name         VARCHAR(128) NOT NULL DEFAULT '',
                        created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        last_used_at TIMESTAMP    NULL,
                        INDEX idx_username (username)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS oauth_identities (
                        id              INT AUTO_INCREMENT PRIMARY KEY,
                        username        VARCHAR(64)  NOT NULL,
                        provider        VARCHAR(32)  NOT NULL,
                        provider_uid    VARCHAR(255) NOT NULL,
                        provider_name   VARCHAR(128) NOT NULL DEFAULT '',
                        provider_email  VARCHAR(128) NOT NULL DEFAULT '',
                        provider_avatar VARCHAR(255) NOT NULL DEFAULT '',
                        bound_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE KEY uk_provider_uid (provider, provider_uid),
                        INDEX idx_username (username)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
                # Versioned additive identity migration. Keep username during the
                # compatibility window, but resolve principals through user_id.
                for table, columns in {
                    "users": {
                        "user_id": "CHAR(36) NULL UNIQUE",
                        "display_name": "VARCHAR(128) NULL",
                        "avatar_url": "VARCHAR(512) NULL",
                        "display_source": "VARCHAR(32) NULL",
                        "display_updated_at": "TIMESTAMP NULL",
                        "status": "VARCHAR(16) NOT NULL DEFAULT 'active'",
                        "prefs": "TEXT NULL",
                    },
                    "api_tokens": {"user_id": "CHAR(36) NULL"},
                    "oauth_identities": {"user_id": "CHAR(36) NULL", "updated_at": "TIMESTAMP NULL"},
                }.items():
                    for column, definition in columns.items():
                        cur.execute("SELECT COUNT(*) AS n FROM information_schema.columns "
                                    "WHERE table_schema=DATABASE() AND table_name=%s AND column_name=%s",
                                    (table, column))
                        if not cur.fetchone()["n"]:
                            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                # API token hashes moved from bare sha256 (64 chars) to
                # "hmac$v1$" + hex HMAC (72 chars); widen legacy tables.
                cur.execute("SELECT CHARACTER_MAXIMUM_LENGTH AS n FROM information_schema.columns "
                            "WHERE table_schema=DATABASE() AND table_name='api_tokens' "
                            "AND column_name='token_hash'")
                row = cur.fetchone()
                if row and row["n"] is not None and int(row["n"]) < 128:
                    cur.execute("ALTER TABLE api_tokens MODIFY COLUMN token_hash VARCHAR(128) NOT NULL")
                cur.execute("SELECT username FROM users WHERE user_id IS NULL")
                for row in cur.fetchall():
                    cur.execute("UPDATE users SET user_id=%s, display_name=COALESCE(display_name, %s) "
                                "WHERE username=%s AND user_id IS NULL",
                                (str(uuid.uuid4()), row["username"], row["username"]))
                cur.execute("UPDATE api_tokens t JOIN users u ON u.username=t.username "
                            "SET t.user_id=u.user_id WHERE t.user_id IS NULL")
                cur.execute("UPDATE oauth_identities i JOIN users u ON u.username=i.username "
                            "SET i.user_id=u.user_id WHERE i.user_id IS NULL")
                # Backfill display_name from a bound OAuth identity's provider
                # name when the local projection is still the bare username
                # (auto-provisioned sse_* accounts bound before nickname sync).
                cur.execute(
                    "UPDATE users u JOIN oauth_identities i ON i.user_id=u.user_id "
                    "SET u.display_name=i.provider_name, "
                    "    u.display_source=COALESCE(NULLIF(u.display_source,''), i.provider), "
                    "    u.display_updated_at=NOW() "
                    "WHERE i.provider_name <> '' "
                    "  AND (u.display_name IS NULL OR u.display_name = '' OR u.display_name = u.username) "
                    "  AND i.provider_name <> u.username")
                # one-time migration from old JSON file
                cur.execute("SELECT COUNT(*) AS n FROM users")
                if cur.fetchone()["n"] == 0 and os.path.exists(OLD_USERS_FILE):
                    try:
                        with open(OLD_USERS_FILE) as f:
                            old = json.load(f)
                        for u in old:
                            uname = u.get("username", "").strip()
                            if not uname:
                                continue
                            role = u.get("role", "user")
                            if role not in ROLE_PERMS:
                                role = "user"
                            pw = u.get("password", "")
                            if not pw or "$" not in pw:
                                pw = _hash_pw(secrets.token_urlsafe(24))
                            cur.execute(
                                "INSERT IGNORE INTO users (username,password,role,user_id,display_name) "
                                "VALUES (%s,%s,%s,%s,%s)",
                                (uname, pw, role, str(uuid.uuid4()), uname))
                        cn.commit()
                    except Exception:
                        pass
        _INITED = True


# --- 4 roles → permissions (non-pod modules) ---
ROLE_PERMS = {
    "super": ["*"],
    "admin": ["group.create", "group.view", "group.terminal",
              "infra.host", "infra.storage", "infra.db", "infra.scheduler", "infra.proxy",
              "dev.harness", "dev.mcp", "dev.agent", "dev.llm",
              "ops.maintenance", "ops.audit", "ops.threat", "ops.shared.read", "ops.shared.write", "ops.deploy",
              "billing.pay", "billing.price", "billing.account", "billing.allocate",
              "admin.users"],
    # `user` = 外部租户/学院成员。只保留「自己的组 + 终端 + 账单」加**只读**的
    # 主机/GPU 概览(infra.host.view)、对象存储(infra.storage.read)、共享文件
    # (ops.shared.read)。平台内部面(服务器命令 infra.host、DB 内部 infra.db.read、
    # 威胁地图 ops.threat、平台 Agent/LLM 面板 dev.*)一律不给 —— 内部人员用 admin。
    "user":  ["group.create", "group.view", "group.terminal",
              "infra.host.view", "infra.storage.read", "ops.shared.read",
              "billing.pay", "billing.allocate"],
    # guest = 匿名/未登录访客，只能看自己所在(或未登录=看不到)的组。
    "guest": ["group.view"],
}
ROLES = [("super", "超级管理员"), ("admin", "管理员"),
         ("user", "普通用户"), ("guest", "游客")]

# --- permission groups (for UI display) ---
PERM_GROUPS = [
    ("分组管理", [
        ("group.create", "创建 Pod"),
        ("group.view", "查看总览"),
        ("group.terminal", "Pod 终端/编程"),
    ]),
    ("基础设施", [
        ("infra.host", "主机健康/GPU"),
        ("infra.host.view", "主机健康只读"),
        ("infra.storage.read", "MinIO 存储只读"),
        ("infra.storage", "MinIO 存储管理"),
        ("infra.db.read", "数据库只读"),
        ("infra.db", "数据库管理"),
        ("infra.scheduler", "GPU 调度"),
        ("infra.proxy", "子域名反代"),
    ]),
    ("开发编排", [
        ("dev.harness", "编排 DAG"),
        ("dev.mcp", "MCP 服务"),
        ("dev.agent", "助手悬浮窗"),
        ("dev.llm", "LLM 配置/用量"),
    ]),
    ("运维", [
        ("ops.maintenance", "OPS"),
        ("ops.audit", "审计日志"),
        ("ops.threat", "攻防威胁地图"),
        ("ops.shared.read", "共享只读"),
        ("ops.shared.write", "共享读写"),
        ("ops.deploy", "CI/CD 部署"),
    ]),
    ("计费", [
        ("billing.pay", "充值 / 查看账单"),
        ("billing.allocate", "给 Pod 分配额度"),
        ("billing.price", "设置单价"),
        ("billing.account", "账户与台账管理"),
    ]),
    ("管理", [
        ("admin.users", "用户管理"),
    ]),
]
ALL_PERMS = [k for _, items in PERM_GROUPS for k, _ in items]


# --- password hashing ---
# 100k iterations is below current OWASP guidance for pbkdf2-hmac-sha256
# (600k). Deliberate point on the cost curve for a small user population's
# login latency; upgrade condition: raise toward OWASP guidance when login
# volume or threat model changes (TR-003 §4.1 documents this trade-off).
def _hash_pw(pw, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 100000)
    return salt + "$" + dk.hex()


def _verify_pw(pw, stored):
    if not stored or "$" not in stored:
        return False
    salt, h = stored.split("$", 1)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 100000)
    return hmac.compare_digest(dk.hex(), h)


# --- permission checks (non-pod modules) ---
def expanded_perms(user):
    """Return the set of all permissions granted to user."""
    if not user:
        return set()
    role = user.get("role", "user")
    perms = set(ROLE_PERMS.get(role, []))
    if "*" in perms:
        return set(ALL_PERMS) | {"*"}
    # write perms imply their read-only counterparts (admin keeps full access)
    for write_perm, read_perm in _WRITE_IMPLIES_READ.items():
        if write_perm in perms:
            perms.add(read_perm)
    return perms


# holding a write perm grants the matching read-only perm
_WRITE_IMPLIES_READ = {
    "infra.storage": "infra.storage.read",
    "infra.db": "infra.db.read",
    # 持有特权 infra.host(admin/user)自动获得只读查看权限;
    # guest 只拿 infra.host.view,不再持有 infra.host。
    "infra.host": "infra.host.view",
}


def is_active(user):
    """Only explicitly active accounts may authenticate or authorize."""
    return isinstance(user, dict) and (user.get("status") or "active") == "active"


def has_perm(user, perm):
    if not is_active(user):
        return False
    perms = expanded_perms(user)
    return perm in perms or "*" in perms


# --- pod access checks ---
def pod_role(user, pod):
    """Return "owner", "member", or None for user's access to a pod dict.

    pod is a group dict from groups.json with optional owners/members lists.
    super/admin roles get owner-level access to all pods.
    """
    if not is_active(user) or not pod:
        return None
    role = user.get("role", "user")
    if role in ("super", "admin"):
        return "owner"
    username = user.get("username", "")
    if username in (pod.get("owners") or []):
        return "owner"
    if username in (pod.get("members") or []):
        return "member"
    return None


def pod_role_explicit(user, pod):
    """Role coming from the pod's own owners/members lists (no admin override).

    This is what the UI should show: super/admin hold owner-level access to every
    pod implicitly, but that implicit ownership is not a real membership.
    """
    if not user or not pod:
        return None
    username = user.get("username", "")
    if username in (pod.get("owners") or []):
        return "owner"
    if username in (pod.get("members") or []):
        return "member"
    return None


def pod_display_role(user, pod):
    """Role to *display* for this user on this pod.

    Explicit membership wins.  Super/admin otherwise display as 管理员, except on
    a pod with no explicit owner at all — there they are the only effective
    owner, so they display as 负责人.
    """
    explicit = pod_role_explicit(user, pod)
    if explicit:
        return explicit
    role = (user or {}).get("role", "user")
    if role in ("super", "admin"):
        return "owner" if not (pod.get("owners") or []) else role
    return None


def can_pod(user, pod, level):
    """Check if user has at least `level` access to pod.

    level: "member" (member or owner) or "owner" (owner only).
    """
    pr = pod_role(user, pod)
    if level == "owner":
        return pr == "owner"
    if level == "member":
        return pr in ("owner", "member")
    return False


# --- display labels ---
# External logins (SSE Market) auto-provision usernames like ``sse_1158``.
# Those are internal account ids, so everywhere we show a person we render
# ``昵称(sse_1158)`` — nickname first, account id in parens — falling back to
# the bare username when no distinct nickname is known.
def format_user_label(username, display_name=None):
    if not username:
        return ""
    username = str(username)
    name = str(display_name or "").strip()
    if name and name != username:
        return f"{name}({username})"
    return username


def _display_names(usernames):
    """Map username -> stored display_name for a batch of usernames."""
    names = sorted({str(u) for u in (usernames or []) if u})
    if not names:
        return {}
    _ensure_init()
    placeholders = ",".join(["%s"] * len(names))
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(f"SELECT username, display_name FROM users WHERE username IN ({placeholders})",
                        tuple(names))
            return {r["username"]: (r.get("display_name") or "") for r in cur.fetchall()}


def user_labels(usernames):
    """Resolve ``{username: label}`` for a batch of usernames in one query.
    Unknown usernames map to themselves so callers can render unconditionally."""
    names = [str(u) for u in (usernames or []) if u]
    dn = _display_names(names)
    return {u: format_user_label(u, dn.get(u)) for u in names}


# --- user CRUD ---
def list_users():
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            # Fall back to a bound OAuth identity's name when the local
            # display_name was never populated (accounts bound before the
            # nickname-sync existed).
            cur.execute(
                "SELECT u.user_id, u.username, u.role, "
                "COALESCE(NULLIF(u.display_name, ''), NULLIF(i.provider_name, ''), u.username) AS display_name, "
                "u.avatar_url, u.display_source, u.status "
                "FROM users u "
                "LEFT JOIN (SELECT user_id, MAX(provider_name) AS provider_name "
                "           FROM oauth_identities GROUP BY user_id) i ON i.user_id = u.user_id "
                "ORDER BY u.username")
            rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["label"] = format_user_label(r["username"], r.get("display_name"))
    return rows


def authenticate(username, password):
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("SELECT user_id, username, password, role, display_name, avatar_url, display_source, status FROM users WHERE username=%s",
                        (username,))
            r = cur.fetchone()
    if r and (r.get("status") or "active") == "active" and _verify_pw(password, r["password"]):
        display_name = r.get("display_name") or r["username"]
        return {"user_id": r["user_id"], "username": r["username"], "role": r["role"],
                "display_name": display_name,
                "label": format_user_label(r["username"], display_name),
                "avatar_url": r.get("avatar_url") or "", "display_source": r.get("display_source") or "", "status": r.get("status") or "active"}
    return None


def search_users_prefix(prefix, limit=10, excluded=()):
    """Prefix search over display name, legacy username, and OAuth name."""
    if not isinstance(prefix, str):
        return []
    prefix = prefix.strip()
    # Single ASCII chars match too many usernames; a lone CJK char is fine.
    min_len = 1 if any(ord(c) > 127 for c in prefix) else 2
    if len(prefix) < min_len or len(prefix) > 64:
        return []
    try:
        limit = max(1, min(int(limit), 20))
    except (TypeError, ValueError):
        limit = 10
    pattern = prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    excluded = sorted({str(x) for x in excluded if x})
    sql = ("SELECT DISTINCT u.user_id, u.username, "
           "COALESCE(NULLIF(u.display_name,''), u.username) AS display_name, "
           "COALESCE(u.avatar_url,'') AS avatar_url "
           "FROM users u LEFT JOIN oauth_identities i ON i.user_id=u.user_id "
           # Match each name field separately: a single CONCAT_WS + prefix LIKE
           # would only ever hit the username, since it leads the concatenation.
           "WHERE (u.username LIKE %s ESCAPE '!' "
           "    OR u.display_name LIKE %s ESCAPE '!' "
           "    OR i.provider_name LIKE %s ESCAPE '!')")
    params = [pattern, pattern, pattern]
    if excluded:
        sql += " AND u.username NOT IN (" + ",".join(["%s"] * len(excluded)) + ")"
        params.extend(excluded)
    sql += " ORDER BY display_name ASC, u.username ASC LIMIT %s"
    params.append(limit)
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(sql, tuple(params))
            result = []
            for row in cur.fetchall():
                item = {"username": row["username"]}
                if row.get("user_id") is not None:
                    dn = row.get("display_name") or row["username"]
                    item.update({"user_id": row["user_id"], "display_name": dn,
                                 "label": format_user_label(row["username"], dn),
                                 "avatar_url": row.get("avatar_url") or ""})
                result.append(item)
            return result

def get_user(username):
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("SELECT user_id, username, role, display_name, avatar_url, display_source, status FROM users WHERE username=%s",
                        (username,))
            r = cur.fetchone()
    if r:
        display_name = r.get("display_name") or r["username"]
        return {"user_id": r["user_id"], "username": r["username"], "role": r["role"],
                "display_name": display_name,
                "label": format_user_label(r["username"], display_name),
                "avatar_url": r.get("avatar_url") or "", "display_source": r.get("display_source") or "", "status": r.get("status") or "active"}
    return None


def create_user(username, password, role="user"):
    username = (username or "").strip()
    if not username:
        return False, "用户名不能为空"
    if not password:
        return False, "密码不能为空"
    role = role if role in ROLE_PERMS else "user"
    _ensure_init()
    try:
        with _conn() as cn:
            with cn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (username, password, role, user_id, display_name) VALUES (%s,%s,%s,%s,%s)",
                    (username, _hash_pw(password), role, str(uuid.uuid4()), username))
            cn.commit()
    except pymysql.err.IntegrityError:
        return False, "用户名已存在"
    return True, None


def delete_user(username):
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("DELETE FROM users WHERE username=%s", (username,))
        cn.commit()


def set_role(username, role):
    role = role if role in ROLE_PERMS else "user"
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("UPDATE users SET role=%s WHERE username=%s", (role, username))
        cn.commit()


def set_password(username, password):
    if not password:
        return False, "密码不能为空"
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("UPDATE users SET password=%s WHERE username=%s",
                        (_hash_pw(password), username))
            if cur.rowcount == 0:
                return False, "用户不存在"
        cn.commit()
    return True, None


# --- API token CRUD ---
_TOKEN_HASH_PREFIX = "hmac$v1$"
_TOKEN_HASH_DOMAIN = b"yatterra-api-token-v1\0"
_TOKEN_PEPPER_FALLBACK = "yatterra-api-token-pepper-fallback-v1"
_TOKEN_SHAPE_RE = re.compile(r"^yt_([0-9a-f]{16})_([0-9a-f]{32})$")
_LEGACY_TOKEN_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_TOKEN_PEPPER = None


def _token_pepper():
    """Server-side pepper for API token hashing (env > secret.key > fallback)."""
    global _TOKEN_PEPPER
    if _TOKEN_PEPPER:
        return _TOKEN_PEPPER
    env = os.environ.get("YATTERRA_TOKEN_PEPPER")
    if env:
        _TOKEN_PEPPER = env
        return _TOKEN_PEPPER
    try:
        with open(siteconf.web_path("secret.key"), encoding="utf-8") as f:
            value = f.read().strip()
        if value:
            _TOKEN_PEPPER = value
            return _TOKEN_PEPPER
    except (OSError, UnicodeError):
        pass
    _TOKEN_PEPPER = _TOKEN_PEPPER_FALLBACK
    return _TOKEN_PEPPER


def _hash_token(token):
    pep = _token_pepper().encode("utf-8")
    digest = hmac.new(pep, _TOKEN_HASH_DOMAIN + token.encode("utf-8"), hashlib.sha256).hexdigest()
    return _TOKEN_HASH_PREFIX + digest


def create_token(username, name=""):
    """Create an API token for username. Returns the plaintext token (shown once)."""
    _ensure_init()
    tid = secrets.token_hex(8)       # 16 hex chars
    secret = secrets.token_hex(16)   # 32 hex chars
    token = f"yt_{tid}_{secret}"
    token_hash = _hash_token(token)
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "INSERT INTO api_tokens (id, token_hash, username, user_id, name) "
                "SELECT %s,%s,username,user_id,%s FROM users WHERE username=%s", (tid, token_hash, name, username))
        cn.commit()
    return token


def verify_token(token):
    """Verify a token string. Returns {username, role} or None."""
    if not isinstance(token, str):
        return None
    m = _TOKEN_SHAPE_RE.fullmatch(token)
    if not m:
        return None
    tid = m.group(1)
    _ensure_init()
    expected_hash = _hash_token(token)
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "SELECT t.token_hash, t.user_id, t.username, u.role, u.display_name, u.avatar_url, u.display_source, u.status FROM api_tokens t "
                "JOIN users u ON u.user_id = t.user_id "
                "WHERE t.id = %s AND COALESCE(u.status, 'active') = 'active'", (tid,))
            r = cur.fetchone()
            if not r:
                return None
            stored = r.get("token_hash")
            upgrade = False
            match = (isinstance(stored, str)
                     and hmac.compare_digest(stored.encode("utf-8"),
                                             expected_hash.encode("utf-8")))
            if not match and isinstance(stored, str) and _LEGACY_TOKEN_HASH_RE.fullmatch(stored):
                legacy_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
                if hmac.compare_digest(stored.encode("utf-8"), legacy_hash.encode("utf-8")):
                    match = True
                    upgrade = True
            if not match:
                return None
            if upgrade:
                cur.execute(
                    "UPDATE api_tokens SET token_hash=%s WHERE id=%s",
                    (expected_hash, tid))
            cur.execute(
                "UPDATE api_tokens SET last_used_at = NOW() WHERE id = %s", (tid,))
            cn.commit()
            return {"user_id": r["user_id"], "username": r["username"], "role": r["role"],
                    "display_name": r.get("display_name") or r["username"],
                    "avatar_url": r.get("avatar_url") or "", "display_source": r.get("display_source") or "", "status": r.get("status") or "active"}


def list_tokens(username):
    """List all tokens for username (without secrets)."""
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "SELECT id, name, created_at, last_used_at "
                "FROM api_tokens WHERE username = %s ORDER BY created_at DESC",
                (username,))
            return [dict(r) for r in cur.fetchall()]


def delete_token(username, token_id):
    """Delete a token. Only the owner can delete their own token."""
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "DELETE FROM api_tokens WHERE id = %s AND username = %s",
                (token_id, username))
            deleted = cur.rowcount
        cn.commit()
    return deleted > 0


# ---------------------------------------------------------------------------
# OAuth identity binding
# ---------------------------------------------------------------------------

def list_identities(username):
    """List all OAuth identities bound to a yatterra user."""
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "SELECT id, provider, provider_uid, provider_name, "
                "provider_email, provider_avatar, bound_at "
                "FROM oauth_identities WHERE username = %s ORDER BY bound_at",
                (username,))
            return [dict(r) for r in cur.fetchall()]


def find_user_by_identity(provider, provider_uid):
    """Find which yatterra username an external identity is bound to.
    Returns username string or None."""
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "SELECT username FROM oauth_identities "
                "WHERE provider = %s AND provider_uid = %s LIMIT 1",
                (provider, str(provider_uid)))
            row = cur.fetchone()
            return row["username"] if row else None


def bind_identity(username, provider, provider_uid,
                  provider_name="", provider_email="", provider_avatar=""):
    """Bind an external OAuth identity to a yatterra user.
    Returns (True, None) on success, (False, error_msg) on failure."""
    _ensure_init()
    provider_uid = str(provider_uid)
    target = get_user(username)
    if not target:
        return False, "用户不存在"
    # check if already bound to a different user
    existing = find_user_by_identity(provider, provider_uid)
    if existing:
        if existing == username:
            return False, "已绑定该外部账号"
        return False, f"该{provider}账号已被用户 {existing} 绑定"
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "INSERT INTO oauth_identities "
                "(username, user_id, provider, provider_uid, provider_name, "
                "provider_email, provider_avatar) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (username, target.get("user_id"), provider, provider_uid, provider_name,
                 provider_email, provider_avatar))
            # Keep the users-table display projection in sync on bind too, so a
            # freshly bound account shows its nickname without a second login.
            name = re.sub(r"[\x00-\x1f\x7f]", "", str(provider_name or "")).strip()[:128]
            avatar = str(provider_avatar or "").strip()[:512]
            if avatar and not avatar.startswith("https://"):
                avatar = ""
            cur.execute(
                "UPDATE users SET display_name=%s, avatar_url=%s, display_source=%s, "
                "display_updated_at=NOW() "
                "WHERE username=%s AND (display_name IS NULL OR display_name='' OR display_name=username)",
                (name or username, avatar, provider, username))
        cn.commit()
    return True, None


def sync_oauth_profile(username, provider, provider_uid, provider_name="", provider_email="", provider_avatar=""):
    """Refresh exact OAuth identity metadata and the current display projection."""
    _ensure_init()
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(provider_name or "")).strip()[:128]
    avatar = str(provider_avatar or "").strip()[:512]
    if avatar and not avatar.startswith("https://"):
        avatar = ""
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("UPDATE oauth_identities SET username=%s, user_id=(SELECT user_id FROM users WHERE username=%s), provider_name=%s, provider_email=%s, provider_avatar=%s, updated_at=NOW() WHERE provider=%s AND provider_uid=%s",
                        (username, username, name, str(provider_email or "")[:128], avatar, provider, str(provider_uid)))
            cur.execute("UPDATE users SET display_name=%s, avatar_url=%s, display_source=%s, display_updated_at=NOW() WHERE username=%s",
                        (name or username, avatar, provider, username))
        cn.commit()


def unbind_identity(username, identity_id):
    """Unbind an external OAuth identity. Only the owner can unbind."""
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute(
                "DELETE FROM oauth_identities WHERE id = %s AND username = %s",
                (identity_id, username))
            deleted = cur.rowcount
        cn.commit()
    return deleted > 0



def revoke_all_tokens(username):
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("DELETE FROM api_tokens WHERE username=%s", (username,))
            count = cur.rowcount
        cn.commit()
    return count


def set_display_name(username, display_name):
    _ensure_init()
    clean = re.sub(r"[\x00-\x1f\x7f]", "", str(display_name or "")).strip()[:128]
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("UPDATE users SET display_name=%s, display_source='local', display_updated_at=NOW() WHERE username=%s", (clean or username, username))
            changed = cur.rowcount
        cn.commit()
    return changed > 0


# --- user prefs (JSON column) ---
def _get_prefs(cur, username):
    cur.execute("SELECT prefs FROM users WHERE username=%s", (username,))
    r = cur.fetchone()
    if not r or not r.get("prefs"):
        return {}
    try:
        prefs = json.loads(r["prefs"])
        return prefs if isinstance(prefs, dict) else {}
    except (ValueError, TypeError):
        return {}


def get_push_kinds(username):
    """Return the user's push kind whitelist: None = 全部(默认), or a list of kinds."""
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            prefs = _get_prefs(cur, username)
    kinds = prefs.get("push_kinds")
    if kinds is None:
        return None
    if isinstance(kinds, list):
        return [str(k) for k in kinds if k]
    return None


def set_push_kinds(username, kinds):
    """Set push kind whitelist. kinds=None 恢复全部; 否则必须是字符串列表。"""
    _ensure_init()
    if kinds is not None:
        if not isinstance(kinds, list):
            return False, "push_kinds 必须是列表或 null"
        kinds = sorted({str(k).strip() for k in kinds if str(k).strip()})
        if len(kinds) > 32:
            return False, "kind 数量过多"
    with _conn() as cn:
        with cn.cursor() as cur:
            prefs = _get_prefs(cur, username)
            if kinds is None:
                prefs.pop("push_kinds", None)
            else:
                prefs["push_kinds"] = kinds
            cur.execute("UPDATE users SET prefs=%s WHERE username=%s",
                        (json.dumps(prefs, ensure_ascii=False), username))
            changed = cur.rowcount
        cn.commit()
    if not changed:
        return False, "用户不存在"
    return True, None


def set_user_status(username, active):
    _ensure_init()
    with _conn() as cn:
        with cn.cursor() as cur:
            cur.execute("UPDATE users SET status=%s WHERE username=%s", ("active" if active else "suspended", username))
            changed = cur.rowcount
        cn.commit()
    return changed > 0
