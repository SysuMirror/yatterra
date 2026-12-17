"""Cross-process advisory locks for periodic/triggered yatterra daemons.

A timer firing at the same moment as a manual ``--once`` run (or two role
processes starting the same loop) must not execute the same migration/eviction
pass twice.  This module wraps ``fcntl.flock`` in a tiny context manager and
decorator with non-blocking and timeout modes.

Lock files live under the state directory, never under the source tree:

* ``YATTERRA_LOCK_DIR`` when set (also honoured by tests and standalone tools)
* otherwise ``siteconf.path("locks")`` (i.e. ``<YATTERRA_ROOT>/locks``)
* otherwise a per-user fallback (``$XDG_STATE_HOME/yatterra/locks``) when the
  state directory is not writable from the current user.  Daemons that run as
  root share the primary state-dir lock; non-root ad-hoc invocations on a
  root-owned state dir fall back to their own state dir instead of crashing.

Usage::

    import locks

    with locks.try_lock("gpu_loop") as ok:
        if not ok:
            return                      # another process owns the loop
        run_loop()

    with locks.lock("scan_svc", timeout=5):   # raises LockTimeout
        run_once()

    @locks.with_lock("node_label_sync")
    def tick():
        ...
"""
import contextlib
import errno
import fcntl
import functools
import os
import time


class LockTimeout(RuntimeError):
    """Raised by the blocking context/decorator when the timeout expires."""


def _state_lock_dir():
    env = os.environ.get("YATTERRA_LOCK_DIR")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    try:
        import siteconf
        candidate = siteconf.path("locks")
    except Exception:
        root = os.environ.get("YATTERRA_ROOT") or "/srv/yatterra"
        candidate = os.path.join(root, "locks")
    if _writable_location(candidate):
        return candidate
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(xdg, "yatterra", "locks")


def _writable_location(path):
    """True when ``path`` exists+writable, or can be created by this user."""
    if not path:
        return False
    if os.path.isdir(path):
        return os.access(path, os.W_OK | os.X_OK)
    if os.path.exists(path):
        return False
    parent = os.path.dirname(path) or "."
    while parent and not os.path.exists(parent):
        nxt = os.path.dirname(parent)
        if nxt == parent:
            break
        parent = nxt
    return bool(parent and os.path.isdir(parent)
                and os.access(parent, os.W_OK | os.X_OK))


def default_lock_dir():
    """Return the directory used for lock files for the current process."""
    return _state_lock_dir()


def _safe_name(name):
    name = str(name or "").strip()
    if not name:
        raise ValueError("lock name is required")
    out = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in name)
    if out.startswith("."):
        out = "_" + out
    return out


def lock_path(name, lock_dir=None):
    """Full path of the lock file for ``name`` (state dir, never source dir)."""
    directory = os.path.abspath(os.path.expanduser(lock_dir)) if lock_dir else default_lock_dir()
    return os.path.join(directory, _safe_name(name) + ".lock")


class FileLock:
    """Exclusive ``flock`` on a state-dir lock file.

    ``timeout=0`` is non-blocking (``acquire`` returns False immediately when
    another process owns the lock).  A positive timeout polls until acquired or
    the deadline passes.  A lock handle is never recursively re-entrant; nested
    locks on the same name use the same file and will fail/timeout, which is the
    intended guard against re-entrant daemon execution.
    """

    def __init__(self, name, lock_dir=None, timeout=0.0, poll=0.05):
        self.name = str(name)
        self.path = lock_path(name, lock_dir)
        self.timeout = max(0.0, float(timeout or 0.0))
        self.poll = max(0.005, float(poll or 0.05))
        self._fd = None
        self.acquired = False

    def acquire(self):
        if self._fd is not None:
            return True
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    os.close(fd)
                    raise
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(self.poll)
        self._fd = fd
        self.acquired = True
        try:
            os.ftruncate(fd, 0)
            os.write(fd, (str(os.getpid()) + "\n").encode("ascii"))
        except OSError:
            pass
        return True

    def release(self):
        fd, self._fd = self._fd, None
        self.acquired = False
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

    def __enter__(self):
        if not self.acquire():
            raise LockTimeout("lock busy: %s (%s)" % (self.name, self.path))
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


@contextlib.contextmanager
def try_lock(name, timeout=0.0, lock_dir=None, poll=0.05):
    """Yield True when the lock was acquired, False when busy/timeout.

    Always releases on exit.  Never raises for contention (only for invalid
    names or filesystem errors).
    """
    lock = FileLock(name, lock_dir=lock_dir, timeout=timeout, poll=poll)
    acquired = lock.acquire()
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


@contextlib.contextmanager
def lock(name, timeout=0.0, lock_dir=None, poll=0.05):
    """Acquire ``name`` or raise :class:`LockTimeout` after ``timeout`` seconds."""
    lock_obj = FileLock(name, lock_dir=lock_dir, timeout=timeout, poll=poll)
    if not lock_obj.acquire():
        raise LockTimeout("lock busy: %s (%s)" % (name, lock_obj.path))
    try:
        yield lock_obj
    finally:
        lock_obj.release()


def with_lock(name=None, *, timeout=0.0, lock_dir=None, poll=0.05):
    """Decorator form of :func:`lock`; ``name`` defaults to the function name."""
    def decorator(fn):
        lock_name = name or fn.__name__
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with lock(lock_name, timeout=timeout, lock_dir=lock_dir, poll=poll):
                return fn(*args, **kwargs)
        return wrapper
    return decorator


def clear_stale_test_locks(lock_dir=None):
    """Remove lock files under ``lock_dir``; intended for isolated tests only."""
    directory = os.path.abspath(os.path.expanduser(lock_dir)) if lock_dir else default_lock_dir()
    try:
        for entry in os.listdir(directory):
            if entry.endswith(".lock"):
                try:
                    os.remove(os.path.join(directory, entry))
                except OSError:
                    pass
    except OSError:
        pass


__all__ = [
    "LockTimeout", "FileLock", "default_lock_dir", "lock_path",
    "lock", "try_lock", "with_lock",
]

# Friendly aliases for callers/tests that use lock-flavoured names.
file_lock = lock
process_lock = lock
locked = try_lock
with_file_lock = with_lock
