"""Coalesce tmux inspect+capture calls for the same session within a short TTL.

Multiple tabs attaching as read-only observers, or a writer plus observers in
the same second, should not each spawn their own kubectl exec.  Results are
cached briefly and shared; in-flight work is joined.
"""
import copy
import os
import threading
import time


def _float_env(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class InspectCoalescer:
    __slots__ = ("ttl", "_lock", "_cache", "_inflight")

    def __init__(self, ttl=1.0):
        self.ttl = max(0.1, float(ttl))
        self._lock = threading.Lock()
        # key -> (expires_monotonic, screen_flag, result_dict)
        self._cache = {}
        # key -> {"event": Event, "result": None, "error": None, "waiters": int}
        self._inflight = {}

    @classmethod
    def from_env(cls):
        return cls(ttl=_float_env("YATTERRA_TERMINAL_INSPECT_COALESCE_S", 1.0))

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
            result = backend.inspect(
                row["pod"], row,
                include_claude=include_claude,
                include_screen=include_screen,
                adaptive=adaptive,
            )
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
