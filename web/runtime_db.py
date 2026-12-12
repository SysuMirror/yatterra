"""Shared MySQL runtime storage plumbing.

Business stores keep explicit SQLite/MySQL implementations: this module only
provides backend selection, table names, pooled reads and short transactions.
It deliberately does not translate SQL dialects.
"""
import os
import re
import threading
import time
from contextlib import contextmanager
from queue import Empty, Full, Queue

import pymysql

_TABLE_RE = __import__("re").compile(r"^[a-z][a-z0-9_]*$")
_pools = {}
_pools_lock = threading.Lock()
_backend_locks = {}
_backend_locks_lock = threading.Lock()


def backend(name):
    explicit = os.environ.get("YATTERRA_%s_BACKEND" % name.upper(), "")
    value = (explicit or os.environ.get("YATTERRA_DB_BACKEND", "sqlite")).lower()
    if value not in ("sqlite", "mysql"):
        raise ValueError("unsupported runtime database backend: %s" % value)
    return value


def table(name):
    if not _TABLE_RE.fullmatch(name):
        raise ValueError("invalid runtime table name")
    return "rt_" + name


def _config():
    # Lazy import keeps store modules importable without bootstrapping users.
    import users
    config = dict(users._db_config())
    config["database"] = os.environ.get("YATTERRA_MYSQL_DATABASE", config["database"])
    config["user"] = os.environ.get("YATTERRA_MYSQL_USER", config["user"])
    if "YATTERRA_MYSQL_PASSWORD" in os.environ:
        config["password"] = os.environ["YATTERRA_MYSQL_PASSWORD"]
    return config


def _pool(name):
    with _pools_lock:
        return _pools.setdefault(name, Queue(maxsize=12))


def _init_lock(name):
    with _backend_locks_lock:
        return _backend_locks.setdefault(name, threading.Lock())


@contextmanager
def connect(name):
    """Borrow a healthy autocommit DictCursor connection for a short read."""
    pool = _pool(name)
    while True:
        try:
            cn = pool.get_nowait()
        except Empty:
            cn = None
        if cn is not None:
            try:
                cn.ping(reconnect=True)
                break
            except Exception:
                try:
                    cn.close()
                except Exception:
                    pass
        else:
            cn = pymysql.connect(**_config())
            break
    try:
        yield cn
    finally:
        try:
            if cn.open:
                pool.put_nowait(cn)
            else:
                cn.close()
        except Full:
            cn.close()


@contextmanager
def tx(name):
    """A dedicated non-autocommit connection; never borrow the read pool."""
    cn = pymysql.connect(**_config())
    try:
        cn.autocommit(False)
        with cn.cursor() as cur:
            yield cn, cur
        cn.commit()
    except BaseException:
        try:
            cn.rollback()
        finally:
            cn.close()
        raise
    else:
        cn.close()


@contextmanager
def writing(name):
    """Compatibility name for callers that need an explicit transaction."""
    with tx(name) as (cn, cur):
        yield cn, cur


def params(sql):
    """Adapt placeholders without letting literal LIKE percent signs reach pyMySQL."""
    sql = re.sub(r"%(?!s)", "%%", sql)
    return sql.replace("?", "%s")


def execute_ddl(name, statements):
    """Run idempotent DDL once per process; statement lists are explicit SQL."""
    with _init_lock(name):
        with connect(name) as cn, cn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)


def insert_ignore(cur, sql, values):
    cur.execute(sql, values)
    return cur.rowcount == 1
