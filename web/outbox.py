#!/usr/bin/env python3
"""Transactional outbox publisher / relay built on :mod:`job_queue`.

This module is intentionally thin: storage and lease fencing live in
``job_queue.JobQueue.outbox_*``.  It adds a small relay loop that claims due
outbox rows with ``FOR UPDATE SKIP LOCKED``, dispatches them to a caller
supplied publisher, then acks (or fails with retry/dead-letter) using the same
lease token.  No background thread is started on import.
"""
from __future__ import annotations

import os
import socket

from job_queue import JobQueue, JobQueueError, LeaseLost


class OutboxError(RuntimeError):
    """Relay configuration or dispatch error."""


class OutboxRelay:
    """Claim-and-publish relay for the PostgreSQL outbox table.

    ``publisher`` is either a callable ``publisher(message_dict)`` or an object
    with a ``publish(message_dict)`` method.  Delivery is at-least-once:
    publishers must be idempotent using ``event_key``.
    """

    def __init__(self, dsn=None, *, queue=None, publisher=None, worker_id=None,
                 batch_size=10, lease_seconds=60, retry_delay=30.0):
        self.queue = queue if queue is not None else JobQueue(dsn)
        self.publisher = publisher
        self.worker_id = worker_id or _default_worker_id()
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) \
                or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        self.batch_size = batch_size
        self.lease_seconds = lease_seconds
        self.retry_delay = retry_delay

    def publish(self, event_key, topic, payload=None, headers=None,
                max_attempts=5):
        """Enqueue an outbox event idempotently by ``event_key``."""
        return self.queue.outbox_enqueue(
            event_key, topic, payload=payload, headers=headers,
            max_attempts=max_attempts,
        )

    def _dispatch(self, message):
        if self.publisher is None:
            raise OutboxError(
                "OutboxRelay has no publisher configured; pass publisher=callable "
                "or an object with .publish(message)"
            )
        if callable(self.publisher):
            return self.publisher(message)
        publish_fn = getattr(self.publisher, "publish", None)
        if callable(publish_fn):
            return publish_fn(message)
        raise OutboxError(
            "publisher must be callable or expose a callable .publish(message)"
        )

    def relay_once(self, limit=None):
        """Claim one batch of due events and dispatch them.

        Returns ``{"claimed", "published", "failed", "errors"}``.  Ack/fail
        lease loss is recorded in ``errors`` rather than raised so one stale
        message cannot abort the whole batch.
        """
        batch = self.batch_size if limit is None else limit
        messages = self.queue.outbox_claim(
            self.worker_id, limit=batch, lease_seconds=self.lease_seconds,
        )
        published = 0
        failed = 0
        errors = []
        for message in messages:
            event_id = message.get("id")
            token = message.get("lease_token")
            try:
                self._dispatch(message)
            except Exception as exc:
                failed += 1
                try:
                    self.queue.outbox_fail(
                        event_id, token, str(exc),
                        retry_after=self.retry_delay, worker_id=self.worker_id,
                    )
                except (LeaseLost, JobQueueError) as ack_exc:
                    errors.append({
                        "event_id": event_id, "phase": "fail",
                        "error": str(ack_exc),
                    })
                continue
            try:
                self.queue.outbox_ack(
                    event_id, token, worker_id=self.worker_id)
            except (LeaseLost, JobQueueError) as ack_exc:
                failed += 1
                errors.append({
                    "event_id": event_id, "phase": "ack",
                    "error": str(ack_exc),
                })
                continue
            published += 1
        return {
            "claimed": len(messages),
            "published": published,
            "failed": failed,
            "errors": errors,
        }


def _default_worker_id():
    return "outbox:%s:%s" % (socket.gethostname(), os.getpid())


# Thin module-level helpers mirroring the queue outbox operations.
def publish(dsn, event_key, topic, payload=None, headers=None, max_attempts=5):
    return JobQueue(dsn).outbox_enqueue(
        event_key, topic, payload=payload, headers=headers,
        max_attempts=max_attempts,
    )


def claim(dsn, worker_id, limit=10, lease_seconds=60):
    return JobQueue(dsn).outbox_claim(
        worker_id, limit=limit, lease_seconds=lease_seconds,
    )


def ack(dsn, event_id, lease_token, worker_id=None):
    return JobQueue(dsn).outbox_ack(
        event_id, lease_token, worker_id=worker_id,
    )


def fail(dsn, event_id, lease_token, error, retry_after=None, worker_id=None):
    return JobQueue(dsn).outbox_fail(
        event_id, lease_token, error,
        retry_after=retry_after, worker_id=worker_id,
    )


__all__ = [
    "OutboxError",
    "OutboxRelay",
    "ack",
    "claim",
    "fail",
    "publish",
]
