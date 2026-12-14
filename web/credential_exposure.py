"""Bounded private-key discovery and redacted exposure persistence.

Never persists, logs or returns private key material. Detection uses both the
OpenSSH text envelope and cryptography parsers (RSA/EC/PKCS8 and encrypted PEM).
"""
import logging
import os
import re
import stat
import time

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed25519, ed448, rsa

import redaction
import runtime_db
import siteconf

log = logging.getLogger(__name__)
MYSQL_TABLES = ("credential_exposure",)
MYSQL_DDL = ("""CREATE TABLE IF NOT EXISTS rt_credential_exposure (
  identity VARCHAR(64) NOT NULL PRIMARY KEY, file TEXT, line INTEGER,
  scope TEXT, key_type VARCHAR(32), encrypted INTEGER, first_seen DOUBLE,
  last_seen DOUBLE, KEY rt_cred_scope (scope(32))) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",)
SQLITE_DDL = ("""CREATE TABLE IF NOT EXISTS credential_exposure (
  identity TEXT PRIMARY KEY, file TEXT, line INTEGER, scope TEXT,
  key_type TEXT, encrypted INTEGER, first_seen REAL, last_seen REAL)""",)
OPENSSH = re.compile(
    rb"-----BEGIN OPENSSH PRIVATE KEY-----\s*([A-Za-z0-9+/=\r\n]+?)\s*"
    rb"-----END OPENSSH PRIVATE KEY-----")
PEM = re.compile(
    rb"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?-----END \1-----", re.S)
_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519",
          "identity", "ssh_host_rsa_key", "ssh_host_ecdsa_key",
          "ssh_host_ed25519_key", "ssh_host_dsa_key")


def _key_file(path):
    b = os.path.basename(path).lower()
    return b in _NAMES or (b.startswith(("id_rsa_", "id_dsa_", "id_ecdsa_", "id_ed25519_"))
                           and not b.endswith(".pub"))


def _parse(blob):
    """Return (kind, encrypted) for a private key, else None."""
    try:
        obj = serialization.load_pem_private_key(blob, password=None)
        return type(obj).__name__, False
    except TypeError:
        # A password is required. Do not attempt to decrypt.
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
    # Encrypted PKCS#8 rejects a wrong password with ValueError rather than
    # TypeError across cryptography versions; its standard envelope is enough
    # to classify without decrypting or retaining any secret.
    if blob.startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----") or b"Proc-Type: 4,ENCRYPTED" in blob:
        return "encrypted-private", True
    if blob.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"):
        return "openssh-private", False
    try:
        obj = serialization.load_ssh_private_key(blob, password=None)
        return type(obj).__name__, False
    except TypeError:
        return "openssh-private", True
    except (ValueError, UnsupportedAlgorithm):
        return None


def detect(data, path=""):
    """Yield (line, kind, encrypted, identity_source) for private keys only."""
    candidates = list(PEM.finditer(data))
    for m in OPENSSH.finditer(data):
        if not any(m.start() >= p.start() and m.end() <= p.end() for p in candidates):
            candidates.append(m)
    seen = set()
    for m in candidates:
        raw = m.group(0)
        parsed = _parse(raw)
        if not parsed:
            continue
        kind, encrypted = parsed
        line = data.count(b"\n", 0, m.start()) + 1
        sig = (kind, line)
        if sig in seen:
            continue
        seen.add(sig)
        yield line, kind, encrypted, raw
    # OpenSSH keys are PEM too, but some legacy RSA keys are not. Only inspect
    # likely private-key filenames, avoiding arbitrary binary/source content.
    if not candidates and _key_file(path) and len(data) <= 1024 * 1024:
        parsed = _parse(data)
        if parsed:
            kind, encrypted = parsed
            yield 1, kind, encrypted, data


def scan_file(path, read_text=None, key=None):
    """Return a redacted finding for a file, or None. Bounded to 1 MiB/10 keys."""
    import siteconf
    key = key or redaction.load_or_create_key(siteconf.path("credential_identity.key"))
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
            return None
        with open(path, "rb") as f:
            data = f.read(1024 * 1024)
    except OSError:
        return None
    for line, kind, encrypted, raw in detect(data, path):
        return {"file": path, "line": line, "key_type": kind,
                "encrypted": int(encrypted), "identity": redaction.identity(raw, key)}
    return None


def _backend():
    return runtime_db.backend("credential_exposure") == "mysql"


def init_db():
    if _backend():
        runtime_db.execute_ddl("credential_exposure", MYSQL_DDL)
    else:
        import sqlite3
        import siteconf
        os.makedirs(os.path.dirname(siteconf.path("credential_exposure.db")), exist_ok=True)
        with sqlite3.connect(siteconf.path("credential_exposure.db")) as db:
            db.execute(SQLITE_DDL[0])


def upsert(records, now=None):
    """Persist only redacted metadata. Returns number of input records written."""
    records = list(records)
    if not records:
        return 0
    init_db()
    now = time.time() if now is None else now
    values = [(r["identity"], r["file"], r["line"], r.get("scope") or "platform",
               r["key_type"], int(bool(r.get("encrypted"))), now, now) for r in records]
    if _backend():
        with runtime_db.tx("credential_exposure") as (cn, cur):
            for row in values:
                cur.execute("INSERT INTO rt_credential_exposure(identity,file,line,scope,key_type,"
                            "encrypted,first_seen,last_seen) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) "
                            "ON DUPLICATE KEY UPDATE file=VALUES(file),line=VALUES(line),scope=VALUES(scope),"
                            "key_type=VALUES(key_type),encrypted=VALUES(encrypted),last_seen=VALUES(last_seen)", row)
    else:
        import sqlite3
        import siteconf
        with sqlite3.connect(siteconf.path("credential_exposure.db")) as db:
            db.executemany("INSERT INTO credential_exposure VALUES(?,?,?,?,?,?,?,?) "
                           "ON CONFLICT(identity) DO UPDATE SET file=excluded.file,line=excluded.line,"
                           "scope=excluded.scope,key_type=excluded.key_type,encrypted=excluded.encrypted,"
                           "last_seen=excluded.last_seen", values)
    return len(values)


def query(scope=None, limit=100):
    """List redacted exposure records, newest first."""
    init_db()
    limit = max(1, min(1000, int(limit)))
    sql = "SELECT identity,file,line,scope,key_type,encrypted,first_seen,last_seen FROM {}"
    args = []
    if scope:
        sql += " WHERE scope=?"
        args.append(scope)
    sql += " ORDER BY last_seen DESC LIMIT ?"
    args.append(limit)
    table = "rt_credential_exposure" if _backend() else "credential_exposure"
    if _backend():
        with runtime_db.connect("credential_exposure") as cn, cn.cursor() as cur:
            cur.execute(runtime_db.params(sql.format(table)), args)
            return list(cur.fetchall())
    import sqlite3
    import siteconf
    with sqlite3.connect(siteconf.path("credential_exposure.db")) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(sql.format(table), args)]


def list_exposures(scope=None, limit=100):
    return query(scope=scope, limit=limit)
