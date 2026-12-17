#!/usr/bin/env python3
"""Process-role and background-thread policy for the YatTerra web service.

Roles are selected with ``YATTERRA_ROLE``:

* ``legacy``    - single-process compatibility mode (default)
* ``api``       - HTTP API workers (no background loops, multiple workers OK)
* ``realtime``  - single-worker Socket.IO/terminal process
* ``worker``    - background job worker skeleton
* ``scheduler`` - central background/scheduler loops

``YATTERRA_BG_THREADS=0|1`` (and the usual false/true words) overrides the
role-derived default.  Without an explicit override, background threads are
enabled for ``legacy`` and ``scheduler`` only.

This module is intentionally dependency-free (stdlib only) so it can be
imported from Gunicorn configuration, entrypoints and tests without triggering
application side effects.
"""
import os

ROLES = ("legacy", "api", "realtime", "worker", "scheduler")
VALID_ROLES = ROLES
DEFAULT_ROLE = "legacy"

_TRUE_VALUES = frozenset(("1", "true", "yes", "on"))
_FALSE_VALUES = frozenset(("0", "false", "no", "off"))


def validate_role(value=None):
    """Return a normalized role name or raise ``ValueError``.

    ``None`` and an empty string mean the default role (``legacy``).
    Case and surrounding whitespace are ignored.
    """
    if value is None:
        return DEFAULT_ROLE
    if not isinstance(value, str):
        raise ValueError("YATTERRA_ROLE must be a string, got %r" % (value,))
    role = value.strip().lower()
    if not role:
        return DEFAULT_ROLE
    if role not in ROLES:
        raise ValueError(
            "invalid YATTERRA_ROLE %r; expected one of: %s"
            % (value, ", ".join(ROLES))
        )
    return role


def get_role(environ=None):
    """Return the validated role from ``environ`` (defaults to os.environ)."""
    env = os.environ if environ is None else environ
    return validate_role(env.get("YATTERRA_ROLE"))


# Convenient aliases for callers/tests.
current_role = get_role


def role(environ=None):
    """Alias for :func:`get_role`."""
    return get_role(environ)


def _validate_role_arg(value, environ):
    if value is None:
        return get_role(environ)
    if isinstance(value, str):
        return validate_role(value)
    raise ValueError("role must be a string, got %r" % (value,))


def background_threads_enabled(role=None, environ=None):
    """Whether this process should start background/scheduler threads.

    ``YATTERRA_BG_THREADS`` forces the decision when set to a recognised
    boolean token (``0/1``, ``false/true``, ``no/yes``, ``off/on``).  Otherwise
    only the ``legacy`` and ``scheduler`` roles enable background threads;
    ``api``, ``realtime`` and ``worker`` never do.
    """
    env = os.environ if environ is None else environ
    selected = _validate_role_arg(role, env)
    raw = env.get("YATTERRA_BG_THREADS")
    if raw is not None:
        token = str(raw).strip().lower()
        if token in _FALSE_VALUES:
            return False
        if token in _TRUE_VALUES:
            return True
    return selected in ("legacy", "scheduler")


def legacy_pty_enabled(role=None, environ=None):
    """Whether the legacy in-memory PTY protocol may be initialized/used."""
    env = os.environ if environ is None else environ
    selected = _validate_role_arg(role, env)
    return selected in ("legacy", "realtime")


def capabilities(role=None, environ=None):
    """Return a small read-only capability map for ``/.well-known/yatterra``."""
    env = os.environ if environ is None else environ
    selected = _validate_role_arg(role, env)
    return {
        "api": selected in ("legacy", "api"),
        "realtime": selected in ("legacy", "realtime"),
        "worker": selected in ("legacy", "worker"),
        "scheduler": selected in ("legacy", "scheduler"),
        "legacy_pty": selected in ("legacy", "realtime"),
        "background_threads": background_threads_enabled(selected, env),
    }


__all__ = [
    "ROLES",
    "VALID_ROLES",
    "DEFAULT_ROLE",
    "validate_role",
    "get_role",
    "current_role",
    "role",
    "background_threads_enabled",
    "legacy_pty_enabled",
    "capabilities",
]
