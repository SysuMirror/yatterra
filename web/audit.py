"""Audit logging module.

Records JSON-line audit entries to ``<state root>/audit.log`` with automatic,
multi-process-safe rotation.  Writes go through :mod:`logutil`, which holds a
cross-process ``flock`` across rotate+reopen+append so concurrent gunicorn
workers cannot race on rename or write into a rotated inode.

Rotation size/backups default to the unified ``logutil`` configuration
(``YATTERRA_LOG_MAX_BYTES`` / ``YATTERRA_LOG_BACKUPS``) with optional
``YATTERRA_AUDIT_LOG_MAX_BYTES`` / ``YATTERRA_AUDIT_LOG_BACKUPS`` overrides.
All I/O is wrapped so that no exception ever escapes; failures are silently
swallowed on write and yield an empty list on read.
"""

import json
import os
from collections import deque

import logutil
import siteconf

AUDIT_FILE = siteconf.path("audit.log")


def _env_int(name, default, minimum=0):
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


_MAX_BYTES = _env_int("YATTERRA_AUDIT_LOG_MAX_BYTES", logutil.DEFAULT_MAX_BYTES, 1)
_BACKUPS = _env_int("YATTERRA_AUDIT_LOG_BACKUPS", logutil.DEFAULT_BACKUPS, 0)


def _rotate_if_needed(path):
    """Rotate ``path`` under lock when it exceeds the size limit.

    Kept for callers/tests that exercised the old helper; normal writes go
    through :func:`logutil.write`, which performs rotate+append atomically.
    Any error is silently ignored.
    """
    try:
        logutil.rotate_if_needed(path, max_bytes=_MAX_BYTES, backups=_BACKUPS)
    except Exception:
        pass


def resolve_operator():
    """Return the username behind the current request, or "system".

    Priority: g.api_user (Bearer token) > session (browser) > "system".
    Never raises.
    """
    try:
        from flask import g as flask_g, session as flask_session
        api_user = (getattr(flask_g, "api_user", None)
                    or getattr(flask_g, "_api_user_cache", None))
        if api_user and isinstance(api_user, dict):
            return api_user.get("username") or "system"
        return flask_session.get("user") or "system"
    except Exception:
        return "system"


def _write_line(line):
    """Append one JSON line with locking/rotation. Never raises."""
    try:
        logutil.write(AUDIT_FILE, line, max_bytes=_MAX_BYTES, backups=_BACKUPS)
    except Exception:
        pass


def record(action, detail="", actor=None, module=None):
    """Append one audit entry as a JSON line.

    {"ts": <utc iso>, "action": action, "detail": detail, "actor": actor}

    Two ways to attribute an entry:

    * ``actor=<username>`` — the actor IS the operator (login, user CRUD, …).
    * ``module=<name>`` — the entry describes something a *subsystem* did
      (proxy_map, minio_svc, db_svc, deploys, …). ``actor`` becomes the module
      name and the resolved operator is appended to ``detail`` as
      ``by=<user>``, so the audit trail shows both who triggered it and which
      subsystem acted. Use this for anything a background job or a shared
      helper performs on the user's behalf.

    With neither, the actor is auto-resolved from the Flask context and
    falls back to "system".

    Rotation + append are serialized across processes via ``logutil``.
    Never raises; all I/O errors are silently caught.
    """
    try:
        from datetime import datetime

        if module:
            operator = resolve_operator()
            actor = module
            detail = f"{detail} by={operator}" if detail else f"by={operator}"
        elif actor is None:
            actor = resolve_operator()

        entry = {
            "ts": datetime.utcnow().isoformat(),
            "action": action,
            "detail": detail,
            "actor": actor,
        }
        line = json.dumps(entry, ensure_ascii=False)
        _write_line(line + "\n")
    except Exception:
        pass


def audit_entries(limit=100):
    """Return up to `limit` most recent audit entries, newest first.

    Reads the tail of the log, parses each JSON line, and returns the list
    in reverse chronological order. On any failure returns [].
    """
    entries, _total = audit_query(limit=limit)
    return entries


def audit_query(limit=100, offset=0, actor=None, action=None, since=None, until=None):
    """Return ``(entries, total)`` for a filtered, paginated audit window.

    Single forward pass over the log file (line-by-line, no readlines), so
    memory stays bounded to the ``offset + limit`` window kept in a deque.
    ``total`` is the real number of entries matching the filters. Entries
    are returned newest first; ``offset`` skips that many newest matches.
    On any failure returns ``([], 0)``.
    """
    try:
        if not os.path.exists(AUDIT_FILE):
            return [], 0
        limit = max(0, int(limit or 0))
        offset = max(0, int(offset or 0))
        keep = deque(maxlen=(offset + limit) if (offset + limit) > 0 else 1)
        total = 0
        with open(AUDIT_FILE, "r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    e = json.loads(raw)
                except Exception:
                    continue
                if actor and e.get("actor") != actor:
                    continue
                if action and action not in (e.get("action") or ""):
                    continue
                if since and (e.get("ts") or "") < since:
                    continue
                if until and (e.get("ts") or "") > until:
                    continue
                total += 1
                keep.append(e)
        # deque holds the newest (offset+limit) matches in chronological
        # order (oldest first). Page 1 is the newest `limit` entries, so
        # drop the newest `offset` (at the tail), then reverse to newest-first.
        window = list(keep)
        if offset:
            window = window[: max(len(window) - offset, 0)]
        window.reverse()
        return window[:limit] if limit else [], total
    except Exception:
        return [], 0
