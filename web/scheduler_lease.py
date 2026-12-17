#!/usr/bin/python3
"""Singleton lease for scheduler daemons using PostgreSQL as the arbiter.

Lease validity is always judged by database ``now()``. A standby process must
not start background loops until it owns the row; the active owner renews
before expiry and exits hard if renewal is lost so systemd can restart it.
"""
import secrets
import socket
import time
import uuid

import control_db


class LeaseUnavailable(RuntimeError):
    """Another scheduler instance currently owns the singleton lease."""


class LeaseLost(RuntimeError):
    """This owner no longer holds the lease and must stop serving."""


def default_owner():
    return "%s:%s:%s" % (socket.gethostname(), __import__("os").getpid(),
                         uuid.uuid4().hex)


class SchedulerLease:
    def __init__(self, name="yatterra.scheduler", owner=None, lease_seconds=60,
                 dsn=None):
        if not name or not name.strip():
            raise ValueError("lease name is required")
        if int(lease_seconds) < 9:
            raise ValueError("lease_seconds must be >= 9")
        self.name = name.strip()
        self.owner = owner or default_owner()
        self.lease_seconds = int(lease_seconds)
        self.dsn = dsn
        self.token = None

    def acquire(self):
        """Try to acquire/renew; return token or raise LeaseUnavailable."""
        token = str(uuid.uuid4())
        sql = """
        INSERT INTO singleton_lease(name, owner, token, lease_until, acquired_at, updated_at)
        VALUES (%s, %s, %s::uuid, now() + (%s * interval '1 second'), now(), now())
        ON CONFLICT (name) DO UPDATE
           SET owner = EXCLUDED.owner,
               token = EXCLUDED.token,
               lease_until = EXCLUDED.lease_until,
               acquired_at = now(),
               updated_at = now()
         WHERE singleton_lease.lease_until <= now()
        RETURNING token::text
        """
        with control_db.connection(self.dsn) as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(sql, (self.name, self.owner, token,
                                      self.lease_seconds))
                    row = cur.fetchone()
        if not row:
            raise LeaseUnavailable(self.name)
        self.token = row[0] if isinstance(row, (tuple, list)) else row["token"]
        return self.token

    def renew(self):
        """Renew only if still owner and not expired; return bool."""
        if not self.token:
            return False
        sql = """
        UPDATE singleton_lease
           SET lease_until = now() + (%s * interval '1 second'),
               updated_at = now()
         WHERE name = %s AND owner = %s AND token = %s::uuid
           AND lease_until > now()
        RETURNING token::text
        """
        with control_db.connection(self.dsn) as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(sql, (self.lease_seconds, self.name, self.owner,
                                      self.token))
                    row = cur.fetchone()
        return bool(row)

    def release(self):
        """Release the lease if still owned by this process."""
        if not self.token:
            return False
        sql = """
        DELETE FROM singleton_lease
         WHERE name = %s AND owner = %s AND token = %s::uuid
        RETURNING name
        """
        with control_db.connection(self.dsn) as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(sql, (self.name, self.owner, self.token))
                    row = cur.fetchone()
        self.token = None
        return bool(row)


def wait_until_acquired(lease, stop_event, retry_seconds=10):
    """Block until lease acquired or stop_event set. Returns True on success."""
    delay = min(5, lease.lease_seconds // 4)
    while not stop_event.is_set():
        try:
            lease.acquire()
            return True
        except LeaseUnavailable:
            stop_event.wait(retry_seconds)
        except Exception:
            # Fail closed: no lease proof means no scheduler loops.
            stop_event.wait(min(retry_seconds, delay))
    return False
