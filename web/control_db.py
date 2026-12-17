#!/usr/bin/env python3
"""PostgreSQL persistence plumbing for the Yatterra distributed control plane.

Configuration is explicit and opt-in:

  * ``DATABASE_URL`` (any libpq URI / conninfo string) takes precedence.
  * Otherwise ``YATTERRA_CONTROL_DB_*`` variables are assembled into a DSN:
    HOST, PORT, DBNAME (alias NAME/DB), USER, PASSWORD, SSLMODE,
    CONNECT_TIMEOUT, APPLICATION_NAME, OPTIONS.

This module never reads ``db.conf`` / ``db_creds.json`` and never falls back
to the shared production PostgreSQL.  Migrations are *not* executed on import
or at application startup; run the explicit CLI::

    python3 control_db.py migrate [--dsn ...] [--migrations-dir ...]
    python3 control_db.py status  [--dsn ...]

``psycopg2`` is imported lazily so pure helpers (DSN construction, migration
discovery, SQL inspection) work in environments without the driver installed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations" / "control"

# Session-level advisory lock key ("YATT") guarding schema migrations.
MIGRATION_LOCK_KEY = 0x59415454

ENV_PREFIX = "YATTERRA_CONTROL_DB_"

_REQUIRED_PARTS = (
    ("HOST", "host"),
    ("DBNAME", "dbname"),
    ("USER", "user"),
)

_OPTIONAL_PARTS = (
    ("PORT", "port"),
    ("PASSWORD", "password"),
    ("SSLMODE", "sslmode"),
    ("CONNECT_TIMEOUT", "connect_timeout"),
    ("APPLICATION_NAME", "application_name"),
    ("OPTIONS", "options"),
)

_CREATE_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    name text NOT NULL,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


class ControlDbError(RuntimeError):
    """Base error for control-plane database configuration / operations."""


class ControlDbConfigError(ControlDbError):
    """DSN is missing or malformed."""


class ControlDbUnavailable(ControlDbError):
    """psycopg2 (or another driver) is not installed."""


class MigrationError(ControlDbError):
    """Migration files are invalid or a migration failed."""


class MigrationChecksumError(MigrationError):
    """An already-applied migration file changed since it was applied."""


def load_psycopg2():
    """Import and return psycopg2, raising a clear error when it is missing."""
    try:
        import psycopg2  # noqa: WPS433 (intentional lazy import)
    except ImportError as exc:
        raise ControlDbUnavailable(
            "psycopg2 is required for the Yatterra control-plane database but is "
            "not installed in this Python environment. Install 'psycopg2-binary' "
            "(or build 'psycopg2' against libpq) for the interpreter that runs "
            "Yatterra / this CLI. Original import error: %s" % (exc,)
        ) from exc
    return psycopg2


# ---------------------------------------------------------------------------
# DSN construction
# ---------------------------------------------------------------------------
def _dsn_quote(value):
    """Quote a libpq conninfo value (single-quoted, backslash-escaped)."""
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return "'" + escaped + "'"


def build_dsn_from_env(environ=None):
    """Build a DSN from DATABASE_URL or YATTERRA_CONTROL_DB_* variables.

    Raises ControlDbConfigError when nothing is configured or required fields
    are missing.  Never guesses defaults that could point at production.
    """
    env = os.environ if environ is None else environ

    url = (env.get("DATABASE_URL") or "").strip()
    if url:
        return url

    values = {}
    missing = []
    for env_key, dsn_key in _REQUIRED_PARTS:
        raw = (env.get(ENV_PREFIX + env_key) or "").strip()
        if env_key == "DBNAME" and not raw:
            for alias in ("NAME", "DB"):
                raw = (env.get(ENV_PREFIX + alias) or "").strip()
                if raw:
                    break
        if not raw:
            missing.append(ENV_PREFIX + env_key)
        else:
            values[dsn_key] = raw

    if missing and len(missing) == len(_REQUIRED_PARTS):
        raise ControlDbConfigError(
            "control-plane database is not configured: set DATABASE_URL or "
            "YATTERRA_CONTROL_DB_HOST / _DBNAME / _USER (plus optional _PORT, "
            "_PASSWORD, _SSLMODE, _CONNECT_TIMEOUT, _APPLICATION_NAME, _OPTIONS)"
        )
    if missing:
        raise ControlDbConfigError(
            "incomplete YATTERRA_CONTROL_DB_* configuration; missing: %s"
            % (", ".join(missing),)
        )

    for env_key, dsn_key in _OPTIONAL_PARTS:
        raw = env.get(ENV_PREFIX + env_key)
        if raw is not None and str(raw).strip() != "":
            values[dsn_key] = str(raw).strip()

    # Deterministic key order for logs/tests.
    ordered = (
        "host", "port", "dbname", "user", "password",
        "sslmode", "connect_timeout", "application_name", "options",
    )
    return " ".join("%s=%s" % (key, _dsn_quote(values[key]))
                    for key in ordered if key in values)


def resolve_dsn(dsn=None, environ=None):
    """Return an explicit DSN, or build one from the environment."""
    if dsn is not None:
        text = str(dsn).strip()
        if not text:
            raise ControlDbConfigError("DSN must not be empty")
        return text
    return build_dsn_from_env(environ)


# ---------------------------------------------------------------------------
# Connection / transaction helpers
# ---------------------------------------------------------------------------
def connect(dsn=None, *, connect_timeout=None, application_name=None):
    """Open a new psycopg2 connection.  Caller owns the connection."""
    target = resolve_dsn(dsn)
    psycopg2 = load_psycopg2()
    kwargs = {}
    if connect_timeout is not None:
        kwargs["connect_timeout"] = int(connect_timeout)
    if application_name:
        kwargs["application_name"] = application_name
    try:
        return psycopg2.connect(target, **kwargs)
    except Exception as exc:  # psycopg2.OperationalError etc.
        raise ControlDbError(
            "failed to connect to control-plane PostgreSQL: %s" % (exc,)
        ) from exc


@contextmanager
def connection(dsn=None, *, factory=None, connect_timeout=None,
               application_name=None):
    """Yield a connection and always close it afterwards.

    ``factory`` (zero-argument callable returning a connection) exists for
    tests and for embedding; when supplied it is used instead of ``connect``.
    No implicit commit happens here, so callers can group statements in
    :func:`transaction`.  Unexpected exceptions trigger a best-effort rollback.
    """
    conn = factory() if factory is not None else connect(
        dsn, connect_timeout=connect_timeout,
        application_name=application_name)
    try:
        yield conn
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


@contextmanager
def transaction(conn):
    """Commit on success, roll back on any error."""
    try:
        yield conn
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    else:
        conn.commit()


def cursor(conn, *, dict_rows=True):
    """Create a cursor.

    With psycopg2 installed and ``dict_rows=True`` this uses RealDictCursor so
    rows look like mappings; otherwise it falls back to ``conn.cursor()``.
    """
    if not dict_rows:
        return conn.cursor()
    try:
        from psycopg2.extras import RealDictCursor
    except Exception:
        return conn.cursor()
    return conn.cursor(cursor_factory=RealDictCursor)


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------
def _version_sort_key(version):
    if str(version).isdigit():
        return (0, int(version), str(version))
    return (1, 0, str(version))


def _split_version(stem):
    version, sep, name = stem.partition("_")
    if not sep:
        name = version
    return version, name


def discover_migrations(migrations_dir=None):
    """Read and checksum all ``*.sql`` migration files in version order."""
    base = Path(migrations_dir) if migrations_dir else DEFAULT_MIGRATIONS_DIR
    if not base.is_dir():
        raise MigrationError("migrations directory not found: %s" % (base,))

    migrations = []
    seen = {}
    for path in sorted(base.glob("*.sql")):
        version, name = _split_version(path.stem)
        if not version or not version.isdigit():
            raise MigrationError(
                "migration filename must start with a numeric version "
                "(e.g. 0001_init.sql): %s" % (path.name,)
            )
        if version in seen:
            raise MigrationError(
                "duplicate migration version %s: %s and %s"
                % (version, seen[version], path.name)
            )
        seen[version] = path.name
        raw = path.read_bytes()
        migrations.append({
            "version": version,
            "name": name,
            "filename": path.name,
            "path": str(path),
            "sql": raw.decode("utf-8"),
            "checksum": hashlib.sha256(raw).hexdigest(),
        })
    migrations.sort(key=lambda m: _version_sort_key(m["version"]))
    return migrations


def _applied_rows(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT version, name, checksum, applied_at "
            "FROM schema_migrations ORDER BY version"
        )
        return cur.fetchall() or []


def _row_to_dict(row):
    if isinstance(row, dict):
        return dict(row)
    # psycopg2 default cursor returns tuples in SELECT order.
    keys = ("version", "name", "checksum", "applied_at")
    return dict(zip(keys, row))


def _schema_migrations_exists(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('schema_migrations')")
        row = cur.fetchone()
    if row is None:
        return False
    if isinstance(row, dict):
        return next(iter(row.values())) is not None
    return row[0] is not None


def _ensure_schema_migrations_table(conn):
    with conn.cursor() as cur:
        cur.execute(_CREATE_SCHEMA_MIGRATIONS_SQL)
    conn.commit()


def migrate(dsn=None, *, migrations_dir=None, factory=None):
    """Apply pending migrations under a PostgreSQL advisory lock.

    Must be called explicitly (CLI or deliberate application call).  Each
    migration runs in its own transaction together with its schema_migrations
    row.  Already-applied migrations are checksum-verified and skipped.
    """
    migrations = discover_migrations(migrations_dir)
    base = Path(migrations_dir) if migrations_dir else DEFAULT_MIGRATIONS_DIR

    with connection(dsn, factory=factory) as conn:
        locked = False
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(%s::bigint)",
                            (MIGRATION_LOCK_KEY,))
            conn.commit()
            locked = True

            _ensure_schema_migrations_table(conn)
            applied_rows = [_row_to_dict(r) for r in _applied_rows(conn)]
            conn.commit()
            applied = {str(r["version"]): r for r in applied_rows}

            # Verify integrity of everything already recorded.
            for m in migrations:
                prior = applied.get(m["version"])
                if prior is not None and prior.get("checksum") != m["checksum"]:
                    raise MigrationChecksumError(
                        "migration %s (%s) checksum changed since it was applied "
                        "(recorded %s, current %s)"
                        % (m["version"], m["filename"],
                           prior.get("checksum"), m["checksum"])
                    )

            newly_applied = []
            skipped = []
            applied_versions = set(applied)
            for m in migrations:
                if m["version"] in applied_versions:
                    skipped.append(m["version"])
                    continue
                later = [
                    v for v in applied_versions
                    if _version_sort_key(v) > _version_sort_key(m["version"])
                ]
                if later:
                    raise MigrationError(
                        "cannot apply migration %s (%s): later version(s) %s "
                        "are already recorded in schema_migrations"
                        % (m["version"], m["filename"], ", ".join(sorted(later)))
                    )
                try:
                    with conn.cursor() as cur:
                        cur.execute(m["sql"])
                    with conn.cursor() as cur:
                        cur.execute(
                            "INSERT INTO schema_migrations (version, name, checksum) "
                            "VALUES (%s, %s, %s)",
                            (m["version"], m["name"], m["checksum"]),
                        )
                    conn.commit()
                except MigrationError:
                    raise
                except Exception as exc:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise MigrationError(
                        "migration %s (%s) failed: %s"
                        % (m["version"], m["filename"], exc)
                    ) from exc
                applied_versions.add(m["version"])
                newly_applied.append({
                    "version": m["version"],
                    "name": m["name"],
                    "checksum": m["checksum"],
                })

            return {
                "migrations_dir": str(base),
                "applied": newly_applied,
                "skipped": skipped,
            }
        finally:
            if locked:
                try:
                    conn.rollback()
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s::bigint)",
                                    (MIGRATION_LOCK_KEY,))
                    conn.commit()
                except Exception:
                    pass


def status(dsn=None, *, migrations_dir=None, factory=None):
    """Read-only migration status (does not create tables or apply SQL)."""
    migrations = discover_migrations(migrations_dir)
    base = Path(migrations_dir) if migrations_dir else DEFAULT_MIGRATIONS_DIR

    applied_map = {}
    with connection(dsn, factory=factory) as conn:
        try:
            exists = _schema_migrations_exists(conn)
            if exists:
                for r in _applied_rows(conn):
                    entry = _row_to_dict(r)
                    applied_map[str(entry["version"])] = entry
        finally:
            try:
                conn.rollback()
            except Exception:
                pass

    applied_entries = []
    pending_entries = []
    mismatched = []
    known_versions = set()
    for m in migrations:
        known_versions.add(m["version"])
        prior = applied_map.get(m["version"])
        if prior is not None:
            checksum_match = prior.get("checksum") == m["checksum"]
            if not checksum_match:
                mismatched.append(m["version"])
            applied_entries.append({
                "version": m["version"],
                "name": m["name"],
                "filename": m["filename"],
                "checksum": m["checksum"],
                "checksum_match": checksum_match,
                "applied_at": prior.get("applied_at"),
            })
        else:
            pending_entries.append({
                "version": m["version"],
                "name": m["name"],
                "filename": m["filename"],
                "checksum": m["checksum"],
            })

    unknown_applied = [
        {
            "version": v,
            "name": applied_map[v].get("name"),
            "applied_at": applied_map[v].get("applied_at"),
        }
        for v in sorted(applied_map, key=_version_sort_key)
        if v not in known_versions
    ]
    return {
        "migrations_dir": str(base),
        "applied": applied_entries,
        "pending": pending_entries,
        "mismatched": mismatched,
        "unknown_applied": unknown_applied,
    }


# ---------------------------------------------------------------------------
# Explicit CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="control_db.py",
        description="Yatterra control-plane PostgreSQL migration tool "
                    "(explicit invocation only).",
    )
    parser.add_argument("--dsn", default=None,
                        help="DSN override (default: DATABASE_URL or "
                             "YATTERRA_CONTROL_DB_* env vars)")
    parser.add_argument("--migrations-dir", default=None,
                        help="directory with NNNN_name.sql migrations "
                             "(default: web/migrations/control)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="apply pending migrations under advisory lock")
    sub.add_parser("status", help="show applied/pending migrations (read-only)")
    args = parser.parse_args(argv)

    try:
        if args.command == "migrate":
            result = migrate(args.dsn, migrations_dir=args.migrations_dir)
        else:
            result = status(args.dsn, migrations_dir=args.migrations_dir)
    except ControlDbUnavailable as exc:
        print("error: %s" % (exc,), file=sys.stderr)
        return 2
    except ControlDbError as exc:
        print("error: %s" % (exc,), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, default=str))
    if args.command == "status" and result.get("mismatched"):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
