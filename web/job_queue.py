#!/usr/bin/env python3
"""PostgreSQL-backed job queue, steps, events and outbox primitives.

Design notes
------------
* No business handlers live here; callers claim jobs and execute work.
* Every lease decision (eligibility, expiry, renewal, fencing) is evaluated by
  PostgreSQL ``now()`` inside SQL.  This module never reads a local clock.
* Claiming uses ``FOR UPDATE SKIP LOCKED`` so concurrent workers never receive
  the same job.
* ``heartbeat`` / ``complete`` / ``fail`` / outbox ``ack`` / ``fail`` fence on
  ``lease_owner`` + ``lease_token`` (and a still-valid ``lease_until``); zero
  affected rows raises :class:`LeaseLost`.
* ``complete_step`` is write-once per ``(job_id, step_key)``: a duplicate call
  returns the stored result with ``created=False`` and never overwrites it.
"""
from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping

import control_db
from control_db import ControlDbError


class JobQueueError(RuntimeError):
    """Base error for queue operations."""


class LeaseLost(JobQueueError):
    """The caller no longer owns a valid lease for the job/message."""


class JobNotFound(JobQueueError):
    """No job exists with the requested id."""


ACTIVE_JOB_STATUSES = ("queued", "running", "retry_wait")
TERMINAL_JOB_STATUSES = ("succeeded", "failed", "dead", "cancelled")

JOB_COLUMNS = (
    "id", "kind", "idempotency_key", "payload", "status", "priority",
    "run_after", "attempts", "max_attempts", "lease_owner", "lease_token",
    "lease_until", "error", "result", "cancel_requested", "cancel_reason",
    "created_at", "updated_at", "finished_at",
)
_JOB_RETURNING = ", ".join("j." + col for col in JOB_COLUMNS)

HEARTBEAT_COLUMNS = (
    "id", "lease_owner", "lease_until", "cancel_requested", "cancel_reason",
)
EVENT_COLUMNS = ("id", "job_id", "event_type", "data", "created_at")
STEP_COLUMNS = (
    "id", "job_id", "step_key", "status", "result", "error",
    "created_at", "updated_at",
)
OUTBOX_ENQUEUE_COLUMNS = (
    "id", "event_key", "topic", "state", "attempts", "max_attempts",
    "available_at", "created_at",
)
OUTBOX_CLAIM_COLUMNS = (
    "id", "event_key", "topic", "payload", "headers", "state", "attempts",
    "max_attempts", "lease_owner", "lease_token", "lease_until",
    "created_at", "updated_at",
)
OUTBOX_ACK_COLUMNS = ("id", "event_key", "state", "published_at", "finished_at")
OUTBOX_FAIL_COLUMNS = (
    "id", "event_key", "state", "attempts", "max_attempts", "available_at",
    "error", "finished_at",
)
OUTBOX_REAP_COLUMNS = (
    "id", "event_key", "state", "attempts", "max_attempts", "available_at",
    "error", "finished_at", "updated_at",
)

# ---------------------------------------------------------------------------
# SQL statements (module-level constants so structure can be inspected/tests)
# ---------------------------------------------------------------------------
SQL_ENQUEUE = """
INSERT INTO jobs (kind, idempotency_key, payload, max_attempts, priority, run_after)
VALUES (%s, %s, %s::jsonb, %s, %s,
        CASE WHEN %s::double precision IS NULL THEN now()
             ELSE now() + make_interval(secs => %s::double precision) END)
ON CONFLICT (idempotency_key)
  WHERE idempotency_key IS NOT NULL
    AND status IN ('queued', 'running', 'retry_wait')
  DO NOTHING
RETURNING id
""".strip()

SQL_FIND_ACTIVE_BY_KEY = """
SELECT id
FROM jobs
WHERE idempotency_key = %s
  AND status IN ('queued', 'running', 'retry_wait')
ORDER BY created_at ASC, id ASC
LIMIT 1
""".strip()

SQL_CLAIM = """
WITH next_job AS (
    SELECT id
    FROM jobs
    WHERE status IN ('queued', 'retry_wait')
      AND cancel_requested = false
      AND run_after <= now()
      AND (%s::text[] IS NULL OR kind = ANY(%s::text[]))
    ORDER BY priority DESC, run_after ASC, created_at ASC, id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE jobs AS j
SET status = 'running',
    lease_owner = %s,
    lease_token = gen_random_uuid(),
    lease_until = now() + make_interval(secs => %s::double precision),
    attempts = j.attempts + 1,
    updated_at = now()
FROM next_job
WHERE j.id = next_job.id
RETURNING {returning}
""".strip()

SQL_HEARTBEAT = """
UPDATE jobs AS j
SET lease_until = now() + make_interval(secs => %s::double precision),
    updated_at = now()
WHERE j.id = %s::uuid
  AND j.status = 'running'
  AND j.lease_owner = %s
  AND j.lease_token = %s::uuid
  AND j.lease_until > now()
RETURNING j.id, j.lease_owner, j.lease_until, j.cancel_requested, j.cancel_reason
""".strip()

SQL_COMPLETE = """
UPDATE jobs AS j
SET status = 'succeeded',
    result = %s::jsonb,
    error = NULL,
    finished_at = now(),
    updated_at = now(),
    lease_owner = NULL,
    lease_token = NULL,
    lease_until = NULL
WHERE j.id = %s::uuid
  AND j.status = 'running'
  AND j.lease_owner = %s
  AND j.lease_token = %s::uuid
  AND j.lease_until > now()
RETURNING {returning}
""".strip()

SQL_FAIL = """
UPDATE jobs AS j
SET status = CASE
        WHEN j.cancel_requested THEN 'cancelled'
        WHEN j.attempts >= j.max_attempts THEN 'dead'
        ELSE 'retry_wait'
    END,
    run_after = CASE
        WHEN j.cancel_requested OR j.attempts >= j.max_attempts THEN j.run_after
        ELSE now() + make_interval(secs => %s::double precision)
    END,
    finished_at = CASE
        WHEN j.cancel_requested OR j.attempts >= j.max_attempts THEN now()
        ELSE NULL
    END,
    error = %s,
    lease_owner = NULL,
    lease_token = NULL,
    lease_until = NULL,
    updated_at = now()
WHERE j.id = %s::uuid
  AND j.status = 'running'
  AND j.lease_owner = %s
  AND j.lease_token = %s::uuid
  AND j.lease_until > now()
RETURNING {returning}
""".strip()

SQL_REAP_EXPIRED = """
UPDATE jobs AS j
SET status = CASE
        WHEN j.cancel_requested THEN 'cancelled'
        WHEN j.attempts >= j.max_attempts THEN 'dead'
        ELSE 'retry_wait'
    END,
    run_after = CASE
        WHEN j.cancel_requested OR j.attempts >= j.max_attempts THEN j.run_after
        ELSE now()
    END,
    finished_at = CASE
        WHEN j.cancel_requested OR j.attempts >= j.max_attempts THEN now()
        ELSE NULL
    END,
    error = 'lease expired',
    lease_owner = NULL,
    lease_token = NULL,
    lease_until = NULL,
    updated_at = now()
WHERE j.status = 'running'
  AND j.lease_until IS NOT NULL
  AND j.lease_until <= now()
RETURNING {returning}
""".strip()

SQL_CANCEL = """
UPDATE jobs AS j
SET cancel_requested = true,
    cancel_reason = COALESCE(%s::text, j.cancel_reason),
    status = CASE
        WHEN j.status IN ('queued', 'retry_wait') THEN 'cancelled'
        ELSE j.status
    END,
    finished_at = CASE
        WHEN j.status IN ('queued', 'retry_wait') THEN now()
        ELSE j.finished_at
    END,
    updated_at = now()
WHERE j.id = %s::uuid
  AND j.status IN ('queued', 'retry_wait', 'running')
RETURNING {returning}
""".strip()

SQL_GET_JOB = """
SELECT {columns}
FROM jobs AS j
WHERE j.id = %s::uuid
""".strip()

SQL_APPEND_EVENT = """
INSERT INTO job_events (job_id, event_type, data)
VALUES (%s::uuid, %s, %s::jsonb)
RETURNING id, job_id, event_type, data, created_at
""".strip()

SQL_LIST_EVENTS = """
SELECT id, job_id, event_type, data, created_at
FROM job_events
WHERE id > %s
  AND (%s::uuid IS NULL OR job_id = %s::uuid)
ORDER BY id ASC
LIMIT %s
""".strip()

SQL_STEP_CHECK_LEASE = """
SELECT 1
FROM jobs
WHERE id = %s::uuid
  AND status = 'running'
  AND lease_owner = %s
  AND lease_token = %s::uuid
  AND lease_until > now()
""".strip()

SQL_STEP_INSERT = """
INSERT INTO job_steps (job_id, step_key, status, result, error)
VALUES (%s::uuid, %s, %s, %s::jsonb, %s)
ON CONFLICT (job_id, step_key) DO NOTHING
RETURNING id, job_id, step_key, status, result, error, created_at, updated_at
""".strip()

SQL_STEP_GET = """
SELECT id, job_id, step_key, status, result, error, created_at, updated_at
FROM job_steps
WHERE job_id = %s::uuid
  AND step_key = %s
""".strip()

SQL_OUTBOX_ENQUEUE = """
INSERT INTO outbox (event_key, topic, payload, headers, max_attempts)
VALUES (%s, %s, %s::jsonb, %s::jsonb, %s)
ON CONFLICT (event_key) DO NOTHING
RETURNING id, event_key, topic, state, attempts, max_attempts,
          available_at, created_at
""".strip()

SQL_OUTBOX_FIND = """
SELECT id, event_key, topic, state, attempts, max_attempts,
       available_at, created_at
FROM outbox
WHERE event_key = %s
""".strip()

SQL_OUTBOX_CLAIM = """
WITH next_messages AS (
    SELECT id
    FROM outbox
    WHERE state IN ('pending', 'retry_wait')
      AND available_at <= now()
    ORDER BY available_at ASC, id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT %s
)
UPDATE outbox AS o
SET state = 'inflight',
    lease_owner = %s,
    lease_token = gen_random_uuid(),
    lease_until = now() + make_interval(secs => %s::double precision),
    attempts = o.attempts + 1,
    updated_at = now()
FROM next_messages
WHERE o.id = next_messages.id
RETURNING o.id, o.event_key, o.topic, o.payload, o.headers, o.state,
          o.attempts, o.max_attempts, o.lease_owner, o.lease_token,
          o.lease_until, o.created_at, o.updated_at
""".strip()

SQL_OUTBOX_ACK = """
UPDATE outbox AS o
SET state = 'published',
    published_at = now(),
    finished_at = now(),
    lease_owner = NULL,
    lease_token = NULL,
    lease_until = NULL,
    updated_at = now()
WHERE o.id = %s
  AND o.state = 'inflight'
  AND o.lease_token = %s::uuid
  AND o.lease_until > now()
  AND (%s::text IS NULL OR o.lease_owner = %s)
RETURNING o.id, o.event_key, o.state, o.published_at, o.finished_at
""".strip()

SQL_OUTBOX_FAIL = """
UPDATE outbox AS o
SET state = CASE
        WHEN o.attempts >= o.max_attempts THEN 'dead'
        ELSE 'retry_wait'
    END,
    available_at = CASE
        WHEN o.attempts >= o.max_attempts THEN o.available_at
        ELSE now() + make_interval(secs => %s::double precision)
    END,
    finished_at = CASE
        WHEN o.attempts >= o.max_attempts THEN now()
        ELSE NULL
    END,
    error = %s,
    lease_owner = NULL,
    lease_token = NULL,
    lease_until = NULL,
    updated_at = now()
WHERE o.id = %s
  AND o.state = 'inflight'
  AND o.lease_token = %s::uuid
  AND o.lease_until > now()
  AND (%s::text IS NULL OR o.lease_owner = %s)
RETURNING o.id, o.event_key, o.state, o.attempts, o.max_attempts,
          o.available_at, o.error, o.finished_at
""".strip()

SQL_OUTBOX_REAP = """
UPDATE outbox AS o
SET state = CASE
        WHEN o.attempts >= o.max_attempts THEN 'dead'
        ELSE 'retry_wait'
    END,
    available_at = CASE
        WHEN o.attempts >= o.max_attempts THEN o.available_at
        ELSE now()
    END,
    finished_at = CASE
        WHEN o.attempts >= o.max_attempts THEN now()
        ELSE NULL
    END,
    error = 'lease expired',
    lease_owner = NULL,
    lease_token = NULL,
    lease_until = NULL,
    updated_at = now()
WHERE o.state = 'inflight'
  AND o.lease_until IS NOT NULL
  AND o.lease_until <= now()
RETURNING o.id, o.event_key, o.state, o.attempts, o.max_attempts,
          o.available_at, o.error, o.finished_at, o.updated_at
""".strip()


# ---------------------------------------------------------------------------
# Validation / normalization helpers (pure, no database access)
# ---------------------------------------------------------------------------
def _require_nonempty_str(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s must be a non-empty string" % (field,))
    return value


def _optional_key(value, field="idempotency_key"):
    if value is None:
        return None
    return _require_nonempty_str(value, field)


def _require_int(value, field, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("%s must be an integer" % (field,))
    if minimum is not None and value < minimum:
        raise ValueError("%s must be >= %d" % (field, minimum))
    if maximum is not None and value > maximum:
        raise ValueError("%s must be <= %d" % (field, maximum))
    return value


def _validate_seconds(value, field, *, allow_none=False, positive=False):
    if value is None:
        if allow_none:
            return None
        raise ValueError("%s must not be None" % (field,))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s must be a number of seconds" % (field,))
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("%s must be finite" % (field,))
    if positive and number <= 0:
        raise ValueError("%s must be > 0" % (field,))
    if not positive and number < 0:
        raise ValueError("%s must be >= 0" % (field,))
    return number


def _validate_delay(value, field="run_after"):
    if value is None:
        return None
    return _validate_seconds(value, field, positive=False)


def _validate_uuid(value, field):
    if value is None:
        raise ValueError("%s must be a UUID" % (field,))
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("%s must be a UUID: %r" % (field, value)) from exc


def _validate_lease_pair(lease_owner, lease_token, *, required=False):
    if lease_owner is None and lease_token is None and not required:
        return None, None
    if lease_owner is None or lease_token is None:
        raise ValueError("lease_owner and lease_token must be provided together")
    owner = _require_nonempty_str(lease_owner, "lease_owner")
    token = _validate_uuid(lease_token, "lease_token")
    return owner, token


def _json_text(value, field, *, default=None):
    if value is None:
        return default
    try:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s must be JSON serializable: %s" % (field, exc)) from exc


def _row_dict(row, columns=None):
    if row is None:
        return None
    if isinstance(row, Mapping):
        return dict(row)
    if columns is None:
        raise JobQueueError("unexpected non-mapping database row")
    return dict(zip(columns, row))


def _normalize_job(row):
    data = _row_dict(row, JOB_COLUMNS)
    if data is None:
        return None
    if data.get("id") is not None:
        data["id"] = str(data["id"])
    if data.get("lease_token") is not None:
        data["lease_token"] = str(data["lease_token"])
    return data


def _normalize_row(row, columns, uuid_fields=(), int_fields=()):
    data = _row_dict(row, columns)
    if data is None:
        return None
    for field in uuid_fields:
        if data.get(field) is not None:
            data[field] = str(data[field])
    for field in int_fields:
        if data.get(field) is not None:
            data[field] = int(data[field])
    return data


class JobQueue:
    """Synchronous job queue client (opens one connection per operation).

    ``factory`` is an optional zero-argument callable returning a DB-API
    compatible connection; it is used by tests and embedded callers.
    """

    def __init__(self, dsn=None, *, factory=None, connect_timeout=None,
                 application_name="yatterra-control"):
        self._dsn = dsn
        self._factory = factory
        self._connect_timeout = connect_timeout
        self._application_name = application_name

    @property
    def dsn(self):
        return self._dsn

    def _connection(self):
        return control_db.connection(
            self._dsn,
            factory=self._factory,
            connect_timeout=self._connect_timeout,
            application_name=self._application_name,
        )

    # -- jobs ---------------------------------------------------------------
    def enqueue(self, kind, payload=None, idempotency_key=None,
                max_attempts=3, priority=0, run_after=None):
        """Insert a job, or return the id of the existing active key match.

        ``run_after`` is an optional delay in seconds measured by DB ``now()``.
        """
        kind = _require_nonempty_str(kind, "kind")
        idempotency_key = _optional_key(idempotency_key)
        max_attempts = _require_int(max_attempts, "max_attempts", minimum=1)
        priority = _require_int(priority, "priority")
        delay = _validate_delay(run_after, "run_after")
        payload_json = _json_text(payload if payload is not None else {},
                                  "payload", default="{}")

        params = (kind, idempotency_key, payload_json, max_attempts, priority,
                  delay, delay)
        with self._connection() as conn:
            with control_db.transaction(conn):
                for _ in range(3):
                    with control_db.cursor(conn) as cur:
                        cur.execute(SQL_ENQUEUE, params)
                        row = cur.fetchone()
                    if row is not None:
                        return _normalize_row(row, ("id",), uuid_fields=("id",))["id"]
                    if idempotency_key is None:
                        raise JobQueueError("enqueue returned no row")
                    with control_db.cursor(conn) as cur:
                        cur.execute(SQL_FIND_ACTIVE_BY_KEY, (idempotency_key,))
                        row = cur.fetchone()
                    if row is not None:
                        return _normalize_row(row, ("id",), uuid_fields=("id",))["id"]
                raise JobQueueError(
                    "enqueue raced with a concurrent state change; retry"
                )

    def claim(self, worker_id, kinds=None, lease_seconds=60):
        """Atomically claim the next eligible job, or return None."""
        worker_id = _require_nonempty_str(worker_id, "worker_id")
        lease = _validate_seconds(lease_seconds, "lease_seconds", positive=True)
        kind_list = None
        if kinds is not None:
            if isinstance(kinds, str):
                raise ValueError("kinds must be a sequence of kind strings")
            kind_list = list(kinds)
            if not kind_list:
                raise ValueError("kinds must not be empty when provided")
            for item in kind_list:
                _require_nonempty_str(item, "kinds[]")

        params = (kind_list, kind_list, worker_id, lease)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_CLAIM.format(returning=_JOB_RETURNING), params)
                    row = cur.fetchone()
                return _normalize_job(row)

    def heartbeat(self, job_id, lease_owner, lease_token, lease_seconds=60):
        """Renew a lease; raises LeaseLost if the fencing token is invalid."""
        job_id = _validate_uuid(job_id, "job_id")
        owner, token = _validate_lease_pair(
            lease_owner, lease_token, required=True)
        lease = _validate_seconds(lease_seconds, "lease_seconds", positive=True)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_HEARTBEAT, (lease, job_id, owner, token))
                    row = cur.fetchone()
                if row is None:
                    raise LeaseLost(
                        "job %s lease lost (owner/token mismatch or lease expired)"
                        % (job_id,)
                    )
                return _normalize_row(
                    row, HEARTBEAT_COLUMNS, uuid_fields=("id",))

    def complete(self, job_id, lease_owner, lease_token, result=None):
        """Mark a job succeeded; raises LeaseLost when fencing fails."""
        job_id = _validate_uuid(job_id, "job_id")
        owner, token = _validate_lease_pair(
            lease_owner, lease_token, required=True)
        result_json = _json_text(result, "result", default=None)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_COMPLETE.format(returning=_JOB_RETURNING),
                        (result_json, job_id, owner, token),
                    )
                    row = cur.fetchone()
                if row is None:
                    raise LeaseLost(
                        "job %s lease lost while completing" % (job_id,)
                    )
                return _normalize_job(row)

    def fail(self, job_id, lease_owner, lease_token, error,
             retry_after=None):
        """Record failure; retries until max_attempts, then dead.

        If cancellation was requested, the job becomes cancelled instead.
        """
        job_id = _validate_uuid(job_id, "job_id")
        owner, token = _validate_lease_pair(
            lease_owner, lease_token, required=True)
        delay = _validate_seconds(
            retry_after if retry_after is not None else 0.0,
            "retry_after", positive=False)
        error_text = "" if error is None else str(error)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_FAIL.format(returning=_JOB_RETURNING),
                        (delay, error_text, job_id, owner, token),
                    )
                    row = cur.fetchone()
                if row is None:
                    raise LeaseLost(
                        "job %s lease lost while failing" % (job_id,)
                    )
                return _normalize_job(row)

    def reap_expired(self):
        """Move expired running jobs to retry_wait/dead/cancelled and return them."""
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_REAP_EXPIRED.format(returning=_JOB_RETURNING), ())
                    rows = cur.fetchall() or []
                return [_normalize_job(r) for r in rows]

    def cancel(self, job_id, reason=None):
        """Cooperative cancel.

        Queued/retry_wait jobs become cancelled immediately; running jobs get
        ``cancel_requested=true`` and the worker observes it via heartbeat.
        """
        job_id = _validate_uuid(job_id, "job_id")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("reason must be a string or None")
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_CANCEL.format(returning=_JOB_RETURNING),
                        (reason, job_id),
                    )
                    row = cur.fetchone()
                if row is not None:
                    return _normalize_job(row)
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_GET_JOB.format(columns=_JOB_RETURNING), (job_id,))
                    row = cur.fetchone()
                if row is None:
                    raise JobNotFound("job not found: %s" % (job_id,))
                return _normalize_job(row)

    def get_job(self, job_id):
        """Return a job row by id, or None."""
        job_id = _validate_uuid(job_id, "job_id")
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_GET_JOB.format(columns=_JOB_RETURNING), (job_id,))
                    row = cur.fetchone()
                return _normalize_job(row)

    # -- events -------------------------------------------------------------
    def append_event(self, job_id, event_type, data=None):
        """Append an event and return it (its bigserial ``id`` is the SSE cursor)."""
        job_id = _validate_uuid(job_id, "job_id")
        event_type = _require_nonempty_str(event_type, "event_type")
        data_json = _json_text(data if data is not None else {}, "data",
                               default="{}")
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_APPEND_EVENT,
                                (job_id, event_type, data_json))
                    row = cur.fetchone()
                return _normalize_row(row, EVENT_COLUMNS,
                                      uuid_fields=("job_id",),
                                      int_fields=("id",))

    def list_events(self, job_id=None, after=0, limit=100):
        """List events with id > ``after`` ordered ascending (SSE replay)."""
        if job_id is not None:
            job_id = _validate_uuid(job_id, "job_id")
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("after must be a non-negative integer")
        limit = _require_int(limit, "limit", minimum=1, maximum=1000)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_LIST_EVENTS,
                                (after, job_id, job_id, limit))
                    rows = cur.fetchall() or []
                return [
                    _normalize_row(r, EVENT_COLUMNS, uuid_fields=("job_id",),
                                   int_fields=("id",))
                    for r in rows
                ]

    # -- steps --------------------------------------------------------------
    def complete_step(self, job_id, step_key, result=None, status="succeeded",
                      error=None, lease_owner=None, lease_token=None):
        """Record a job step exactly once.

        First call inserts and returns ``created=True``; duplicates return the
        stored row untouched with ``created=False``.  If lease credentials are
        supplied both are required and must still be valid.
        """
        job_id = _validate_uuid(job_id, "job_id")
        step_key = _require_nonempty_str(step_key, "step_key")
        if status not in ("succeeded", "failed"):
            raise ValueError("status must be 'succeeded' or 'failed'")
        result_json = _json_text(result, "result", default=None)
        owner, token = _validate_lease_pair(lease_owner, lease_token)
        with self._connection() as conn:
            with control_db.transaction(conn):
                if owner is not None:
                    with control_db.cursor(conn) as cur:
                        cur.execute(SQL_STEP_CHECK_LEASE,
                                    (job_id, owner, token))
                        lease_row = cur.fetchone()
                    if lease_row is None:
                        raise LeaseLost(
                            "job %s lease lost before recording step %s"
                            % (job_id, step_key)
                        )
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_STEP_INSERT,
                        (job_id, step_key, status, result_json, error),
                    )
                    row = cur.fetchone()
                created = row is not None
                if not created:
                    with control_db.cursor(conn) as cur:
                        cur.execute(SQL_STEP_GET, (job_id, step_key))
                        row = cur.fetchone()
                if row is None:
                    raise JobQueueError(
                        "step conflict for %s/%s but stored row is missing"
                        % (job_id, step_key)
                    )
                data = _normalize_row(row, STEP_COLUMNS,
                                      uuid_fields=("job_id",),
                                      int_fields=("id",))
                data["created"] = created
                return data

    # -- outbox -------------------------------------------------------------
    def outbox_enqueue(self, event_key, topic, payload=None, headers=None,
                       max_attempts=5):
        """Insert an outbox event idempotently by event_key."""
        event_key = _require_nonempty_str(event_key, "event_key")
        topic = _require_nonempty_str(topic, "topic")
        max_attempts = _require_int(max_attempts, "max_attempts", minimum=1)
        payload_json = _json_text(payload if payload is not None else {},
                                  "payload", default="{}")
        headers_json = _json_text(headers if headers is not None else {},
                                  "headers", default="{}")
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_OUTBOX_ENQUEUE,
                        (event_key, topic, payload_json, headers_json,
                         max_attempts),
                    )
                    row = cur.fetchone()
                created = row is not None
                if not created:
                    with control_db.cursor(conn) as cur:
                        cur.execute(SQL_OUTBOX_FIND, (event_key,))
                        row = cur.fetchone()
                if row is None:
                    raise JobQueueError(
                        "outbox event %s conflicted but stored row is missing"
                        % (event_key,)
                    )
                data = _normalize_row(row, OUTBOX_ENQUEUE_COLUMNS,
                                      int_fields=("id", "attempts",
                                                  "max_attempts"))
                data["created"] = created
                return data

    def outbox_claim(self, worker_id, limit=10, lease_seconds=60):
        """Claim up to ``limit`` due outbox events atomically."""
        worker_id = _require_nonempty_str(worker_id, "worker_id")
        limit = _require_int(limit, "limit", minimum=1, maximum=1000)
        lease = _validate_seconds(lease_seconds, "lease_seconds", positive=True)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_OUTBOX_CLAIM,
                                (limit, worker_id, lease))
                    rows = cur.fetchall() or []
                data = [
                    _normalize_row(r, OUTBOX_CLAIM_COLUMNS,
                                   uuid_fields=("lease_token",),
                                   int_fields=("id", "attempts",
                                               "max_attempts"))
                    for r in rows
                ]
                data.sort(key=lambda item: item.get("id", 0))
                return data

    def outbox_ack(self, event_id, lease_token, worker_id=None):
        """Mark an outbox event published; raises LeaseLost on fencing failure."""
        event_id = _require_int(event_id, "event_id", minimum=1)
        token = _validate_uuid(lease_token, "lease_token")
        if worker_id is not None:
            worker_id = _require_nonempty_str(worker_id, "worker_id")
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_OUTBOX_ACK,
                                (event_id, token, worker_id, worker_id))
                    row = cur.fetchone()
                if row is None:
                    raise LeaseLost(
                        "outbox event %s lease lost on ack" % (event_id,)
                    )
                return _normalize_row(row, OUTBOX_ACK_COLUMNS,
                                      int_fields=("id",))

    def outbox_fail(self, event_id, lease_token, error, retry_after=None,
                    worker_id=None):
        """Record outbox publish failure; retries until max_attempts, then dead."""
        event_id = _require_int(event_id, "event_id", minimum=1)
        token = _validate_uuid(lease_token, "lease_token")
        if worker_id is not None:
            worker_id = _require_nonempty_str(worker_id, "worker_id")
        delay = _validate_seconds(
            retry_after if retry_after is not None else 0.0,
            "retry_after", positive=False)
        error_text = "" if error is None else str(error)
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(
                        SQL_OUTBOX_FAIL,
                        (delay, error_text, event_id, token, worker_id,
                         worker_id),
                    )
                    row = cur.fetchone()
                if row is None:
                    raise LeaseLost(
                        "outbox event %s lease lost on fail" % (event_id,)
                    )
                return _normalize_row(
                    row, OUTBOX_FAIL_COLUMNS,
                    int_fields=("id", "attempts", "max_attempts"))

    def outbox_reap_expired(self):
        """Move expired inflight outbox events back to retry_wait/dead."""
        with self._connection() as conn:
            with control_db.transaction(conn):
                with control_db.cursor(conn) as cur:
                    cur.execute(SQL_OUTBOX_REAP, ())
                    rows = cur.fetchall() or []
                return [
                    _normalize_row(r, OUTBOX_REAP_COLUMNS,
                                   int_fields=("id", "attempts",
                                               "max_attempts"))
                    for r in rows
                ]

    # Convenience aliases (outbox_* and *_outbox spellings).
    enqueue_outbox = outbox_enqueue
    claim_outbox = outbox_claim
    ack_outbox = outbox_ack
    fail_outbox = outbox_fail
    reap_outbox = outbox_reap_expired


__all__ = [
    "ACTIVE_JOB_STATUSES",
    "TERMINAL_JOB_STATUSES",
    "JobNotFound",
    "JobQueue",
    "JobQueueError",
    "LeaseLost",
    "ControlDbError",
]
