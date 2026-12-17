"""Shared rotating log writer for yatterra background daemons.

Append a line to ``path``, rotating when the file exceeds ``max_bytes``.
Rotation keeps ``backups`` old copies (``path.1 .. path.<backups>``),
logrotate style: drop the oldest, shift the rest down, move current to .1.

Multi-process safety
--------------------
Rotation and append happen under one ``flock`` on ``<path>.lock`` and the
destination file is opened *after* the rotation decision, so concurrent web
workers / daemons never rename each other's files or keep writing to a rotated
inode.  The lock file lives next to the log (state directory), never in the
source tree.

Never raises — all errors are silently ignored so a logging failure can
never kill the daemon loop.  Only imports stdlib modules, so it is safe to
import from standalone daemons (pressure_writer) that avoid yatterra core.

Size configuration is unified through ``YATTERRA_LOG_MAX_BYTES`` (default
50 MiB) and ``YATTERRA_LOG_BACKUPS`` (default 3); ``audit.py`` uses the same
defaults (with optional ``YATTERRA_AUDIT_LOG_*`` overrides).
"""
import fcntl
import os


def _env_int(name, default, minimum=0):
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


DEFAULT_MAX_BYTES = _env_int("YATTERRA_LOG_MAX_BYTES", 50 * 1024 * 1024, 1)
DEFAULT_BACKUPS = _env_int("YATTERRA_LOG_BACKUPS", 3, 0)


def _limits(max_bytes, backups):
    try:
        limit = DEFAULT_MAX_BYTES if max_bytes is None else int(max_bytes)
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_BYTES
    try:
        keep = DEFAULT_BACKUPS if backups is None else int(backups)
    except (TypeError, ValueError):
        keep = DEFAULT_BACKUPS
    return max(1, limit), max(0, keep)


def _rotate_unlocked(path, max_bytes, backups):
    """Rotate one file; caller must hold the path's advisory lock."""
    if not os.path.exists(path) or os.path.getsize(path) < max_bytes:
        return
    if backups <= 0:
        with open(path, "w", encoding="utf-8"):
            pass
        return
    oldest = f"{path}.{backups}"
    try:
        if os.path.exists(oldest):
            os.remove(oldest)
    except OSError:
        pass
    for i in range(backups - 1, 0, -1):
        src = f"{path}.{i}"
        dst = f"{path}.{i + 1}"
        if os.path.exists(src):
            os.replace(src, dst)
    os.replace(path, f"{path}.1")


def _rotate(path, max_bytes, backups):
    """Backward-compatible helper: rotate if needed. Never raises."""
    try:
        limit, keep = _limits(max_bytes, backups)
        _rotate_unlocked(path, limit, keep)
    except Exception:
        pass


def _locked_fd(path):
    """Open and exclusively lock ``<path>.lock``; returns fd."""
    lock_path = path + ".lock"
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _unlock_fd(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def rotate_if_needed(path, max_bytes=None, backups=None):
    """Rotate ``path`` under the cross-process lock when it exceeds the limit.

    Never raises; returns True when a rotation happened.
    """
    fd = None
    try:
        limit, keep = _limits(max_bytes, backups)
        fd = _locked_fd(path)
        before = os.path.getsize(path) if os.path.exists(path) else 0
        if before < limit:
            return False
        _rotate_unlocked(path, limit, keep)
        return True
    except Exception:
        return False
    finally:
        _unlock_fd(fd)


def write(path, line, max_bytes=None, backups=None):
    """Append ``line`` to ``path`` with size-based rotation. Never raises."""
    fd = None
    try:
        limit, keep = _limits(max_bytes, backups)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # Hold the lock across rotate + reopen + append.  Reopening the path
        # after rotation guarantees the new line lands in the current inode.
        fd = _locked_fd(path)
        _rotate_unlocked(path, limit, keep)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    finally:
        _unlock_fd(fd)
