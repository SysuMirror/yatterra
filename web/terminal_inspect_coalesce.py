"""Coalesce tmux inspect+capture calls for the same session within a short TTL.

Multiple tabs attaching as read-only observers, or a writer plus observers in
the same second, should not each spawn their own kubectl exec.  Results are
cached briefly and shared; in-flight work is joined.

With ``YATTERRA_TERMINAL_INSPECT_SHARED=1`` (default), a filesystem lock plus a
small on-disk cache let ``realtime`` and ``scheduler`` (and multiple API workers
on one host) share the same inspect result without each paying for kubectl exec.
"""
import copy
import fcntl
import hashlib
import json
import os
import re
import threading
import time


def _float_env(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _shared_disk_enabled():
    return os.environ.get("YATTERRA_TERMINAL_INSPECT_SHARED", "1").lower() in {
        "1", "true", "yes", "on"}


_MAX_DISK_BYTES = 512 * 1024


class _InspectFileLock:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)

    def __enter__(self):
        self.fh = open(self.path, "a+b")
        os.chmod(self.path, 0o600)
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


class _DiskInspectCache:
    def __init__(self, root=None, ttl=1.0):
        self.root = root or os.environ.get(
            "YATTERRA_TERMINAL_INSPECT_CACHE_DIR",
            "/var/lib/yatterra/terminal-inspect-cache")
        self.ttl = max(0.1, float(ttl))
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        os.chmod(self.root, 0o700)

    def _paths(self, digest):
        base = os.path.join(self.root, digest)
        return base + ".json", base + ".lock"

    @staticmethod
    def digest(row, include_claude, include_screen, adaptive):
        parts = (
            row.get("pod"), row.get("socket_key"), row.get("tmux_name"),
            int(include_claude), int(include_screen), int(adaptive),
        )
        return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:32]

    def get(self, digest, need_screen):
        path, _lock = self._paths(digest)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "rb") as fh:
                payload = json.loads(fh.read().decode("utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        expires = float(payload.get("expires", 0))
        if expires <= time.time():
            try:
                os.remove(path)
            except OSError:
                pass
            return None
        cached_screen = bool(payload.get("screen"))
        if not cached_screen and need_screen:
            return None
        result = payload.get("result")
        return copy.deepcopy(result) if isinstance(result, dict) else None

    def _write_payload(self, path, body):
        tmp = path + ".writing"
        try:
            with open(tmp, "wb") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def put(self, digest, include_screen, result):
        if not isinstance(result, dict):
            return
        snap = result.get("snapshot") or ""
        if isinstance(snap, str) and len(snap.encode("utf-8", "replace")) > _MAX_DISK_BYTES:
            result = dict(result)
            result["snapshot"] = ""
            result["_disk_snapshot_omitted"] = True
        body = json.dumps(
            {"expires": time.time() + self.ttl, "screen": bool(include_screen), "result": result},
            ensure_ascii=False,
        ).encode("utf-8")
        if len(body) > _MAX_DISK_BYTES + 4096:
            return
        path, lock_path = self._paths(digest)
        with _InspectFileLock(lock_path):
            self._write_payload(path, body)

    def put_under_lock(self, digest, include_screen, result):
        """Write cache entry; caller must already hold the session ``.lock``."""
        if not isinstance(result, dict):
            return
        snap = result.get("snapshot") or ""
        if isinstance(snap, str) and len(snap.encode("utf-8", "replace")) > _MAX_DISK_BYTES:
            result = dict(result)
            result["snapshot"] = ""
            result["_disk_snapshot_omitted"] = True
        body = json.dumps(
            {"expires": time.time() + self.ttl, "screen": bool(include_screen), "result": result},
            ensure_ascii=False,
        ).encode("utf-8")
        if len(body) > _MAX_DISK_BYTES + 4096:
            return
        path, _lock = self._paths(digest)
        self._write_payload(path, body)


class InspectCoalescer:
    __slots__ = ("ttl", "_lock", "_cache", "_inflight", "_disk", "_disk_enabled")

    def __init__(self, ttl=1.0, disk=None, disk_enabled=None):
        self.ttl = max(0.1, float(ttl))
        self._lock = threading.Lock()
        self._cache = {}
        self._inflight = {}
        self._disk_enabled = _shared_disk_enabled() if disk_enabled is None else bool(disk_enabled)
        self._disk = disk if disk is not None else (
            _DiskInspectCache(ttl=self.ttl) if self._disk_enabled else None)

    @classmethod
    def from_env(cls):
        ttl = _float_env("YATTERRA_TERMINAL_INSPECT_COALESCE_S", 1.0)
        return cls(ttl=ttl)

    @staticmethod
    def session_key(row):
        return (row["pod"], row["socket_key"], row["tmux_name"])

    def _cache_get(self, key, need_screen):
        now = time.monotonic()
        hit = self._cache.get(key)
        if not hit:
            return None
        expires, cached_screen, result = hit
        if expires <= now:
            self._cache.pop(key, None)
            return None
        if cached_screen or not need_screen:
            return copy.deepcopy(result)
        return None

    def _cache_put(self, key, need_screen, result):
        self._cache[key] = (
            time.monotonic() + self.ttl,
            bool(need_screen),
            copy.deepcopy(result),
        )

    def _run_inspect(self, backend, row, include_claude, include_screen, adaptive):
        digest = None
        if self._disk is not None:
            digest = self._disk.digest(row, include_claude, include_screen, adaptive)
            _, lock_path = self._disk._paths(digest)
            with _InspectFileLock(lock_path):
                hit = self._disk.get(digest, include_screen)
                if hit is not None:
                    return hit
                result = backend.inspect(
                    row["pod"], row,
                    include_claude=include_claude,
                    include_screen=include_screen,
                    adaptive=adaptive,
                )
                self._disk.put_under_lock(digest, include_screen, result)
                return copy.deepcopy(result)
        return backend.inspect(
            row["pod"], row,
            include_claude=include_claude,
            include_screen=include_screen,
            adaptive=adaptive,
        )

    def inspect(self, backend, row, include_claude=False, include_screen=True, adaptive=False):
        key = self.session_key(row)
        cached = self._cache_get(key, include_screen)
        if cached is not None:
            return cached
        leader = False
        slot = None
        with self._lock:
            cached = self._cache_get(key, include_screen)
            if cached is not None:
                return cached
            slot = self._inflight.get(key)
            if slot is None:
                slot = {"event": threading.Event(), "result": None, "error": None}
                self._inflight[key] = slot
                leader = True
        if not leader:
            if not slot["event"].wait(timeout=15):
                raise TimeoutError("inspect coalesce wait timed out")
            if slot["error"] is not None:
                raise slot["error"]
            return copy.deepcopy(slot["result"])
        try:
            result = self._run_inspect(
                backend, row, include_claude, include_screen, adaptive)
            self._cache_put(key, include_screen, result)
            slot["result"] = result
            return copy.deepcopy(result)
        except Exception as exc:
            slot["error"] = exc
            raise
        finally:
            slot["event"].set()
            with self._lock:
                self._inflight.pop(key, None)


_SHARED = None
_SHARED_LOCK = threading.Lock()


def shared_coalescer():
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None:
            _SHARED = InspectCoalescer.from_env()
        return _SHARED


def verify_role_worker_count(role=None, workers=None):
    """Log when terminal roles run with workers > 1 without broker support."""
    import logging
    role = (role or os.environ.get("YATTERRA_ROLE") or "legacy").strip().lower()
    if workers is None:
        raw = os.environ.get("YATTERRA_GUNICORN_WORKERS", "")
        workers = int(raw) if str(raw).strip().isdigit() else None
    if workers is None or workers <= 1:
        return
    if role == "realtime":
        try:
            import terminal_broker
            if terminal_broker.multi_worker_enabled():
                return
        except Exception:
            pass
    if role in ("realtime", "legacy"):
        logging.getLogger("terminal").critical(
            "YATTERRA_ROLE=%s with %d gunicorn workers breaks in-memory "
            "terminal sessions unless Redis PTY broker is enabled (realtime) "
            "or workers=1.",
            role, workers)