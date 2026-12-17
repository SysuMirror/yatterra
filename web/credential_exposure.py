"""Redacted credential inventory: stable keys, durable locations and events.

Only HMAC fingerprints and metadata are stored. Legacy exposure rows remain the
migration baseline (historical/pending rescan), never authoritative presence.
"""
import base64
import hashlib
from contextlib import closing, contextmanager
import logging
import os
import re
import sqlite3
import stat
import time

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography import x509

import redaction
import runtime_db
import siteconf

log = logging.getLogger(__name__)
MYSQL_TABLES = ("credential_exposure", "credential", "credential_location",
               "credential_event", "credential_coverage")
MYSQL_DDL = (
    """CREATE TABLE IF NOT EXISTS rt_credential_exposure (
      identity VARCHAR(64) NOT NULL PRIMARY KEY, file TEXT, line INTEGER,
      scope TEXT, key_type VARCHAR(32), encrypted INTEGER, first_seen DOUBLE,
      last_seen DOUBLE, KEY rt_cred_scope (scope(32))) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS rt_credential (
      fingerprint VARCHAR(64) PRIMARY KEY, key_type VARCHAR(64), encrypted INTEGER,
      first_seen DOUBLE, last_seen DOUBLE, disposition VARCHAR(32) DEFAULT 'open') ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS rt_credential_location (
      location_id VARCHAR(64) PRIMARY KEY, fingerprint VARCHAR(64), scope VARCHAR(255),
      file TEXT, line INTEGER, key_type VARCHAR(64), encrypted INTEGER,
      present INTEGER DEFAULT 0, historical INTEGER DEFAULT 0,
      first_seen DOUBLE, last_seen DOUBLE, last_scan_id VARCHAR(64), location_disposition VARCHAR(32) DEFAULT 'open', version INTEGER DEFAULT 1,
      KEY rt_credloc_scope (scope(32))) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS rt_credential_event (
      id BIGINT AUTO_INCREMENT PRIMARY KEY, location_id VARCHAR(64), fingerprint VARCHAR(64),
      event_type VARCHAR(64), disposition VARCHAR(32), scan_id VARCHAR(64),
      created_at DOUBLE, detail TEXT, KEY rt_credevent_loc (location_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS rt_credential_coverage (
      scan_id VARCHAR(64) PRIMARY KEY, scope VARCHAR(255), started_at DOUBLE,
      finished_at DOUBLE, files_visited INTEGER, files_read INTEGER, bytes_read INTEGER,
      skipped_files INTEGER DEFAULT 0, truncated INTEGER DEFAULT 0, complete INTEGER DEFAULT 0,
      detail TEXT) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
)
OPENSSH = re.compile(rb"-----BEGIN OPENSSH PRIVATE KEY-----\s*([A-Za-z0-9+/=\r\n]+?)\s*-----END OPENSSH PRIVATE KEY-----")
PEM = re.compile(rb"-----BEGIN ([A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE))-----.*?-----END \1-----", re.S)
_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "identity",
          "ssh_host_rsa_key", "ssh_host_ecdsa_key", "ssh_host_ed25519_key", "ssh_host_dsa_key")
PUBLIC = re.compile(rb"(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-nistp\w+)")
MAX_FILE_BYTES = 1024 * 1024


def _key_file(path):
    b = os.path.basename(path).lower()
    return b in _NAMES or (b.startswith(("id_rsa_", "id_dsa_", "id_ecdsa_", "id_ed25519_")) and not b.endswith(".pub"))


def _parse(blob):
    # PEM candidates also match regex/source literals. Require a strict base64
    # body before asking the key parsers (which may ignore invalid bytes).
    lines = blob.strip().splitlines()
    if len(lines) < 3 or not re.fullmatch(rb"-----BEGIN [A-Z0-9 ]+-----", lines[0]) or \
            lines[-1] != b"-----END " + lines[0][11:]:
        return None
    try:
        body = base64.b64decode(b"".join(lines[1:-1]), validate=True)
    except ValueError:
        return None
    if blob.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----") and not body.startswith(b"openssh-key-v1\x00"):
        return None
    if b"-----BEGIN CERTIFICATE-----" in blob:
        try:
            cert = x509.load_pem_x509_certificate(blob)
            try:
                ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            except x509.ExtensionNotFound:
                ca = False
            return "certificate-ca" if ca else "certificate", 0
        except (ValueError, UnsupportedAlgorithm):
            return None
    if PUBLIC.search(blob.split(b"\n", 1)[0]) and b"PRIVATE KEY" not in blob:
        return None
    try:
        return type(serialization.load_pem_private_key(blob, password=None)).__name__, False
    except TypeError:
        if blob.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"):
            return "openssh-private", True
        try:
            serialization.load_pem_private_key(blob, password=b"invalid-probe")
            return "private", False
        except TypeError:
            return "encrypted-private", True
        except Exception:
            pass
    except (ValueError, UnsupportedAlgorithm):
        pass
    if blob.startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----") or b"Proc-Type: 4,ENCRYPTED" in blob:
        return "encrypted-private", True
    if blob.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"):
        return "openssh-private", False
    try:
        return type(serialization.load_ssh_private_key(blob, password=None)).__name__, False
    except TypeError:
        return "openssh-private", True
    except (ValueError, UnsupportedAlgorithm):
        return None


def detect(data, path=""):
    """Yield every key block: (line, kind, encrypted, bytes). No early return."""
    candidates = list(PEM.finditer(data)) + list(OPENSSH.finditer(data))
    candidates = sorted(candidates, key=lambda m: m.start())
    deduped = []
    for m in candidates:
        if any(m.start() >= p.start() and m.end() <= p.end() for p in deduped):
            continue
        deduped.append(m)
    candidates = deduped
    if not candidates and _key_file(path) and len(data) <= MAX_FILE_BYTES:
        candidates = [type("M", (), {"start": lambda s: 0, "group": lambda s, n=0: data})()]
    for m in candidates:
        raw = m.group(0)
        parsed = _parse(raw)
        if parsed:
            yield data.count(b"\n", 0, m.start()) + 1, parsed[0], parsed[1], raw


class _Paths(list):
    def __init__(self):
        self.truncated = False
        self.count = 0


def walk_roots(roots, limit, skip=None):
    """Bounded traversal with explicit truncation (including os.walk errors)."""
    skip = skip or {}
    result = _Paths()
    for root in roots:
        if result.count >= limit:
            result.truncated = True
            break
        def onerror(exc):
            result.truncated = True
        for directory, dirs, files in os.walk(root, onerror=onerror):
            dirs[:] = [d for d in dirs if d not in skip.get("dirs", set())
                       and not skip.get("dir_rx", re.compile(r"(?!x)x")).search(d)]
            for name in files:
                if result.count >= limit:
                    result.truncated = True
                    return result
                if name in skip.get("names", set()) or any(name.lower().endswith(x) for x in skip.get("suffixes", ())):
                    continue
                path = os.path.join(directory, name)
                if skip.get("path_rx") and skip["path_rx"].search(path):
                    continue
                try:
                    st = os.stat(path)
                    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
                        continue
                except OSError:
                    result.truncated = True
                    continue
                result.append(path)
                result.count += 1
    return result


def _backend():
    return runtime_db.backend("credential_exposure") == "mysql"


def _path():
    return siteconf.path("credential_exposure.db")


@contextmanager
def _sqlite_tx():
    db = sqlite3.connect(_path())
    try:
        with db:
            yield db
    finally:
        db.close()


def init_db():
    if _backend():
        runtime_db.execute_ddl("credential_exposure", MYSQL_DDL)
        # CREATE TABLE IF NOT EXISTS cannot add columns to an earlier inventory.
        with runtime_db.tx("credential_exposure") as (cn, cur):
            cur.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='rt_credential_location'")
            columns = {row[0] for row in cur.fetchall()}
            for name, ddl in (("location_disposition", "VARCHAR(32) DEFAULT 'open'"),
                              ("version", "INTEGER DEFAULT 1")):
                if name not in columns:
                    cur.execute("ALTER TABLE rt_credential_location ADD COLUMN " + name + " " + ddl)
        return
    os.makedirs(os.path.dirname(_path()), exist_ok=True)
    with _sqlite_tx() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS credential_exposure (
          identity TEXT PRIMARY KEY, file TEXT, line INTEGER, scope TEXT,
          key_type TEXT, encrypted INTEGER, first_seen REAL, last_seen REAL)""")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS credential (
          fingerprint TEXT PRIMARY KEY, key_type TEXT, encrypted INTEGER,
          first_seen REAL, last_seen REAL, disposition TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS credential_location (
          location_id TEXT PRIMARY KEY, fingerprint TEXT, scope TEXT, file TEXT,
          line INTEGER, key_type TEXT, encrypted INTEGER, present INTEGER DEFAULT 0,
          historical INTEGER DEFAULT 0, first_seen REAL, last_seen REAL, last_scan_id TEXT,
          location_disposition TEXT DEFAULT 'open', version INTEGER DEFAULT 1);
        CREATE INDEX IF NOT EXISTS rt_credloc_scope ON credential_location(scope);
        CREATE TABLE IF NOT EXISTS credential_event (
          id INTEGER PRIMARY KEY AUTOINCREMENT, location_id TEXT, fingerprint TEXT,
          event_type TEXT, disposition TEXT, scan_id TEXT, created_at REAL, detail TEXT);
        CREATE INDEX IF NOT EXISTS rt_credevent_loc ON credential_event(location_id);
        CREATE TABLE IF NOT EXISTS credential_coverage (
          scan_id TEXT PRIMARY KEY, scope TEXT, started_at REAL, finished_at REAL,
          files_visited INTEGER, files_read INTEGER, bytes_read INTEGER,
          skipped_files INTEGER DEFAULT 0, truncated INTEGER DEFAULT 0,
          complete INTEGER DEFAULT 0, detail TEXT);
        """)
        # Additive, idempotent migration for inventory tables created by older builds.
        columns = {row[1] for row in db.execute("PRAGMA table_info(credential_location)")}
        if "location_disposition" not in columns:
            db.execute("ALTER TABLE credential_location ADD COLUMN location_disposition TEXT DEFAULT 'open'")
        if "version" not in columns:
            db.execute("ALTER TABLE credential_location ADD COLUMN version INTEGER DEFAULT 1")


def location_id(scope, path, line, fingerprint):
    canonical = os.path.realpath(os.path.abspath(path))
    return redaction.identity("\0".join((str(scope), canonical, str(line), fingerprint)),
                              b"credential-location-v1")


def scan_file(path, read_text=None, key=None):
    """Backward-compatible first finding; new callers should use scan_file_all."""
    rows = scan_file_all(path, key=key)
    return rows[0] if rows else None


def scan_file_all(path, key=None, scope=None):
    key = key or redaction.load_or_create_key(siteconf.path("credential_identity.key"))
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return []
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES)
    except OSError:
        return []
    return [{"identity": redaction.identity(raw, key), "file": path,
             "line": line, "scope": scope or "platform", "key_type": kind,
             "encrypted": int(encrypted)} for line, kind, encrypted, raw in detect(data, path)]


_BASELINED = set()


def ensure_legacy_baseline():
    """Lazily copy old inventory once per DB path/process; never asserts presence."""
    init_db()
    mysql = _backend()
    token = ("mysql",) if mysql else ("sqlite", os.path.realpath(_path()))
    if token in _BASELINED:
        return
    now = time.time()
    with (runtime_db.tx("credential_exposure") if mysql else _sqlite_tx()) as ctx:
        cur = ctx[1] if mysql else ctx.cursor()
        _migrate_legacy(cur, now, mysql)
    _BASELINED.add(token)


def _migrate_legacy(cur, now, mysql):
    # Existing rows cannot prove current presence. Copy once, retaining originals.
    if not mysql:
        cur.connection.row_factory = sqlite3.Row
    if mysql:
        cur.execute("SELECT identity,file,line,scope,key_type,encrypted,first_seen,last_seen FROM rt_credential_exposure")
    else:
        cur.execute("SELECT identity,file,line,scope,key_type,encrypted,first_seen,last_seen FROM credential_exposure")
    for r in cur.fetchall():
        d = dict(zip(("identity", "file", "line", "scope", "key_type", "encrypted", "first_seen", "last_seen"), r)) if True else dict(r)
        scope = d.get("scope") or "platform"
        lid = location_id(scope, d["file"], d["line"], d["identity"])
        vals = (d["identity"], d["key_type"], int(bool(d["encrypted"])), d["first_seen"], d["last_seen"], "open")
        _insert(cur, "INSERT OR IGNORE INTO credential(fingerprint,key_type,encrypted,first_seen,last_seen,disposition) VALUES(?,?,?,?,?,?)" if not mysql else
                "INSERT IGNORE INTO rt_credential(fingerprint,key_type,encrypted,first_seen,last_seen,disposition) VALUES(%s,%s,%s,%s,%s,%s)", vals, mysql)
        vals = (lid, d["identity"], scope, d["file"], d["line"], d["key_type"], int(bool(d["encrypted"])), 0, 1,
                d["first_seen"], d["last_seen"], None)
        sql = ("INSERT OR IGNORE INTO credential_location(location_id,fingerprint,scope,file,line,key_type,encrypted,present,historical,first_seen,last_seen,last_scan_id,location_disposition,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'open',1)" if not mysql else
               "INSERT IGNORE INTO rt_credential_location(location_id,fingerprint,scope,file,line,key_type,encrypted,present,historical,first_seen,last_seen,last_scan_id,location_disposition,version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',1)")
        inserted = cur.execute(sql, vals)
        if not mysql and cur.rowcount == 1:
            _event(cur, lid, d["identity"], "historical_baseline", None, None, now,
                   "Legacy exposure retained; presence pending full rescan", mysql)


def _insert(cur, sqlite, values, mysql):
    cur.execute(sqlite if mysql else sqlite.replace("%s", "?"), values)


def _event(cur, lid, fp, kind, disposition, scan_id, now, detail, mysql):
    vals = (lid, fp, kind, disposition, scan_id, now, detail)
    cur.execute(("INSERT INTO rt_credential_event(location_id,fingerprint,event_type,disposition,scan_id,created_at,detail) VALUES(%s,%s,%s,%s,%s,%s,%s)" if mysql else
                 "INSERT INTO credential_event(location_id,fingerprint,event_type,disposition,scan_id,created_at,detail) VALUES(?,?,?,?,?,?,?)"), vals)


def upsert(records, now=None, complete=True, scope=None):
    """Additive legacy upsert. Does not assert presence for partial coverage."""
    records = list(records)
    if not records:
        return 0
    init_db()
    now = time.time() if now is None else now
    mysql = _backend()
    with (runtime_db.tx("credential_exposure") if mysql else _sqlite_tx()) as ctx:
        cur = ctx[1] if mysql else ctx.cursor()
        _migrate_legacy(cur, now, mysql)
        for r in records:
            vals = (r["identity"], r["file"], r["line"], r.get("scope") or "platform", r["key_type"], int(bool(r.get("encrypted"))), now, now)
            cur.execute(("INSERT INTO rt_credential_exposure(identity,file,line,scope,key_type,encrypted,first_seen,last_seen) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE file=VALUES(file),line=VALUES(line),scope=VALUES(scope),key_type=VALUES(key_type),encrypted=VALUES(encrypted),last_seen=VALUES(last_seen)" if mysql else
                         "INSERT INTO credential_exposure VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(identity) DO UPDATE SET file=excluded.file,line=excluded.line,scope=excluded.scope,key_type=excluded.key_type,encrypted=excluded.encrypted,last_seen=excluded.last_seen"), vals)
    return len(records)


def apply_scan(records, coverage, now=None):
    """Atomically record a scan, sightings and transitions. Partial scans never resolve."""
    records = list(records)
    now = time.time() if now is None else now
    init_db()
    mysql = _backend()
    complete = bool(coverage.get("complete"))
    scope = coverage.get("scope")
    target_scope = scope
    with (runtime_db.tx("credential_exposure") if mysql else _sqlite_tx()) as ctx:
        cur = ctx[1] if mysql else ctx.cursor()
        _migrate_legacy(cur, now, mysql)
        scan_id = coverage["scan_id"]
        for r in records:
            fp, scope = r["identity"], r.get("scope") or "platform"
            lid = location_id(scope, r["file"], r["line"], fp)
            cur.execute(("INSERT INTO rt_credential(fingerprint,key_type,encrypted,first_seen,last_seen) VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE last_seen=VALUES(last_seen)" if mysql else
                         "INSERT INTO credential(fingerprint,key_type,encrypted,first_seen,last_seen) VALUES(?,?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET last_seen=excluded.last_seen"),
                        (fp, r["key_type"], int(bool(r.get("encrypted"))), now, now))
            sql = ("INSERT INTO rt_credential_location(location_id,fingerprint,scope,file,line,key_type,encrypted,present,historical,first_seen,last_seen,last_scan_id,location_disposition,version) VALUES(%s,%s,%s,%s,%s,%s,%s,1,0,%s,%s,%s,'open',1) ON DUPLICATE KEY UPDATE present=1,historical=0,last_seen=VALUES(last_seen),last_scan_id=VALUES(last_scan_id)" if mysql else
                   "INSERT INTO credential_location(location_id,fingerprint,scope,file,line,key_type,encrypted,present,historical,first_seen,last_seen,last_scan_id,location_disposition,version) VALUES(?,?,?,?,?,?,?,1,0,?,?,?,'open',1) ON CONFLICT(location_id) DO UPDATE SET present=1,historical=0,last_seen=excluded.last_seen,last_scan_id=excluded.last_scan_id")
            cur.execute(sql, (lid, fp, scope, r["file"], r["line"], r["key_type"], int(bool(r.get("encrypted"))), now, now, scan_id))
            _event(cur, lid, fp, "observed", None, scan_id, now, None, mysql)
            legacy = (r["identity"], r["file"], r["line"], scope, r["key_type"], int(bool(r.get("encrypted"))), now, now)
            cur.execute(("INSERT INTO rt_credential_exposure VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE last_seen=VALUES(last_seen)" if mysql else
                         "INSERT INTO credential_exposure VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(identity) DO UPDATE SET last_seen=excluded.last_seen"), legacy)
        if complete and target_scope:
            cur.execute("SELECT location_id,fingerprint FROM credential_location WHERE scope=? AND present=1 AND last_scan_id<>?" + ("" if mysql else ""), (target_scope, scan_id))
            missing = cur.fetchall()
            cur.execute("UPDATE credential_location SET present=0,historical=0 WHERE scope=? AND present=1 AND last_scan_id<>?", (target_scope, scan_id))
            for lid, fp in missing:
                _event(cur, lid, fp, "missing", None, scan_id, now, "Full successful coverage", mysql)
        cov = (scan_id, target_scope, now, now, coverage.get("files_visited", 0), coverage.get("files_read", 0),
               coverage.get("bytes_read", 0), coverage.get("skipped_files", 0), int(bool(coverage.get("truncated"))),
               int(complete), redaction.redact(str(coverage.get("detail") or ""), limit=500))
        cur.execute(("INSERT INTO rt_credential_coverage VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)" if mysql else
                     "INSERT INTO credential_coverage VALUES(?,?,?,?,?,?,?,?,?,?,?)"), cov)
    return coverage


def set_disposition(location_id_value, disposition, actor="system", detail="", expected_version=None):
    if disposition not in ("open", "acknowledged", "false_positive", "rotated"):
        raise ValueError("invalid disposition")
    init_db()
    now = time.time()
    mysql = _backend()
    with (runtime_db.tx("credential_exposure") if mysql else _sqlite_tx()) as ctx:
        cur = ctx[1] if mysql else ctx.cursor()
        if expected_version is not None:
            expected_version = int(expected_version)
        cur.execute(("UPDATE rt_credential_location SET location_disposition=%s,version=version+1 WHERE location_id=%s" + (" AND version=%s" if expected_version is not None else "") if mysql else
                     "UPDATE credential_location SET location_disposition=?,version=version+1 WHERE location_id=?" + (" AND version=?" if expected_version is not None else "")),
                    (disposition, location_id_value, expected_version) if expected_version is not None else (disposition, location_id_value))
        if not cur.rowcount:
            raise (RuntimeError("version conflict") if expected_version is not None and cur.rowcount == 0 else KeyError(location_id_value))
        cur.execute(("SELECT fingerprint FROM rt_credential_location WHERE location_id=%s" if mysql else
                     "SELECT fingerprint FROM credential_location WHERE location_id=?"), (location_id_value,))
        fp = cur.fetchone()[0]
        _event(cur, location_id_value, fp, "disposition", disposition, None, now,
               redaction.redact(str(actor) + ": " + str(detail), limit=500), mysql)
    return True


def _query(sqlite_sql, args=()):
    init_db()
    mysql = _backend()
    table_sql = sqlite_sql
    if mysql:
        import re as _re
        table_sql = _re.sub(r"\b(credential_location|credential_event|credential_coverage|credential)\b",
                            lambda m: "rt_" + m.group(0), sqlite_sql).replace("?", "%s")
    if mysql:
        with runtime_db.connect("credential_exposure") as cn, cn.cursor() as cur:
            cur.execute(table_sql, args)
            return list(cur.fetchall())
    with closing(sqlite3.connect(_path())) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(table_sql, args)]


def _platform_source_clause(column):
    """SQL predicate matching paths under the configured platform root(s)."""
    roots = []
    try:
        found = siteconf.platform_roots()
        if isinstance(found, (list, tuple)):
            roots = [str(r) for r in found if isinstance(r, str) and r]
    except Exception:
        roots = []
    if not roots:
        for attr in ("ROOT", "LEGACY_ROOT"):
            value = getattr(siteconf, attr, "")
            if isinstance(value, str) and value:
                roots.append(value)
    if not roots:
        roots = [os.path.join(os.sep, "opt", "yatterra")]
    clauses = []
    for root in roots:
        safe = str(root or "").replace("'", "''").rstrip("/") or "/"
        clauses.append(f"{column} LIKE '{safe}/%'")
    return "(" + " OR ".join(clauses) + ")" if clauses else "0"


def _risk_clause(column, risk):
    if risk not in ("expected", "review"):
        return "", []
    source = _platform_source_clause(column)
    public = f"(LOWER({column}) LIKE '%.pub' OR (LOWER({column}) LIKE '%.pem' OR LOWER({column}) LIKE '%.crt' OR LOWER({column}) LIKE '%.cer'))"
    ssh = f"({column} LIKE '%/.ssh/%')"
    condition = f"({ssh} AND {source}=0)" if risk == "expected" else \
        f"({source}=0 AND {ssh}=0 AND {public}=0)"
    return " AND " + condition, []


def list_locations(scope=None, present=None, disposition=None, limit=50, offset=0,
                   historical=None, q=None, key_type=None, fingerprint=None,
                   credential_ref=None, state=None, risk=None):
    ensure_legacy_baseline()
    limit, offset = max(1, min(1000, int(limit))), max(0, int(offset))
    clauses, args = [], []
    for col, val in (("l.scope", scope), ("l.present", present),
                     ("l.location_disposition", disposition), ("l.historical", historical),
                     ("l.key_type", key_type)):
        if val is not None:
            clauses.append(col + "=?"); args.append(val)
    if state == "needs_review":
        clauses.append("(l.historical=1 OR (l.present=1 AND l.location_disposition='open'))")
    fp = fingerprint or credential_ref
    if fp:
        clauses.append("l.fingerprint=?"); args.append(fp)
    if q:
        clauses.append("(l.file LIKE ? OR l.scope LIKE ? OR l.fingerprint LIKE ?)")
        args.extend(["%" + str(q) + "%", "%" + str(q) + "%", "%" + str(q) + "%"])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    risk_sql, risk_args = _risk_clause("l.file", risk)
    where = (where or " WHERE 1=1") + risk_sql
    args += risk_args + [limit, offset]
    return _query("SELECT l.*,l.location_disposition AS disposition FROM credential_location l" + where + " ORDER BY l.last_seen DESC LIMIT ? OFFSET ?", args)


def count_locations(scope=None, present=None, disposition=None, historical=None,
                    q=None, key_type=None, fingerprint=None, credential_ref=None, state=None,
                    location_ids=None, risk=None):
    ensure_legacy_baseline()
    clauses, args = [], []
    for col, val in (("scope", scope), ("present", present),
                     ("location_disposition", disposition), ("historical", historical),
                     ("key_type", key_type)):
        if val is not None:
            clauses.append(col + "=?"); args.append(val)
    if state == "needs_review":
        clauses.append("(historical=1 OR (present=1 AND location_disposition='open'))")
    fp = fingerprint or credential_ref
    if fp:
        clauses.append("fingerprint=?"); args.append(fp)
    if location_ids is not None:
        location_ids = list(location_ids)
        if not location_ids:
            return 0
        clauses.append("location_id IN (" + ",".join("?" for _ in location_ids) + ")")
        args.extend(location_ids)
    if q:
        clauses.append("(file LIKE ? OR scope LIKE ? OR fingerprint LIKE ?)")
        args.extend(["%" + str(q) + "%", "%" + str(q) + "%", "%" + str(q) + "%"])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    risk_sql, risk_args = _risk_clause("file", risk)
    where = (where or " WHERE 1=1") + risk_sql
    args += risk_args
    rows = _query("SELECT COUNT(*) AS n FROM credential_location" + where, args)
    return int(rows[0]["n"])


def summary_locations():
    ensure_legacy_baseline()
    rows = _query("SELECT COUNT(*) AS total,COALESCE(SUM(present),0) AS present,COALESCE(SUM(CASE WHEN present=0 AND historical=0 THEN 1 ELSE 0 END),0) AS missing,COALESCE(SUM(historical),0) AS historical,COALESCE(SUM(CASE WHEN historical=1 OR (present=1 AND location_disposition='open') THEN 1 ELSE 0 END),0) AS needs_review FROM credential_location")
    return {k: int(rows[0][k]) for k in ("total", "present", "missing", "historical", "needs_review")}


def location_detail(location_id_value):
    ensure_legacy_baseline()
    rows = _query("SELECT l.*,l.location_disposition AS disposition FROM credential_location l WHERE l.location_id=?", (location_id_value,))
    if not rows:
        return None
    result = rows[0]
    result["events"] = _query("SELECT * FROM credential_event WHERE location_id=? ORDER BY id ASC", (location_id_value,))
    result["same_fingerprint_locations"] = _query(
        "SELECT * FROM credential_location WHERE fingerprint=? AND location_id<>? ORDER BY scope,file,line",
        (result["fingerprint"], location_id_value))
    result["latest_coverage"] = _query(
        "SELECT * FROM credential_coverage WHERE scope=? ORDER BY started_at DESC LIMIT 1", (result["scope"],))
    return result


def list_coverage(scope=None, limit=50, offset=0):
    args = [max(1, min(1000, int(limit))), max(0, int(offset))]
    where = ""
    if scope:
        where = " WHERE scope=?"; args.insert(0, scope)
    return _query("SELECT * FROM credential_coverage" + where + " ORDER BY started_at DESC LIMIT ? OFFSET ?", args)


def query(scope=None, limit=100):
    """Legacy additive baseline reader (not presence/disposition state)."""
    init_db()
    args = []
    where = " WHERE scope=?" if scope else ""
    if scope:
        args.append(scope)
    args.append(max(1, min(1000, int(limit))))
    sql = "SELECT identity AS fingerprint,identity,file,line,scope,key_type,encrypted,first_seen,last_seen FROM credential_exposure" + where + " ORDER BY last_seen DESC LIMIT ?"
    mysql = _backend()
    if mysql:
        with runtime_db.connect("credential_exposure") as cn, cn.cursor() as cur:
            cur.execute(sql.replace("credential_exposure", "rt_credential_exposure").replace("?", "%s"), args)
            return list(cur.fetchall())
    with closing(sqlite3.connect(_path())) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(sql, args)]


def list_exposures(scope=None, limit=100):
    return query(scope=scope, limit=limit)
