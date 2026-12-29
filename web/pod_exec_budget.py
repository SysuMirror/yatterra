"""Per-tenant-Pod budgets for kubectl exec / tmux probes.

Persistent terminals fan out many short-lived execs (inspect, capture, restore).
On small CPU limits that becomes a stampede.  This module caps concurrent execs
and enforces a minimum spacing per Pod name so snapshot workers and UI attaches
share the container politely.
"""
import os
import threading
import time


def _float_env(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class PodExecBudget:
    __slots__ = ("_lock", "_inflight", "_last", "_max_inflight", "_min_gap_s")

    def __init__(self, max_inflight=3, min_gap_s=0.25):
        self._lock = threading.Lock()
        self._inflight = {}
        self._last = {}
        self._max_inflight = max(1, int(max_inflight))
        self._min_gap_s = max(0.0, float(min_gap_s))

    @classmethod
    def from_env(cls):
        return cls(
            max_inflight=_int_env("YATTERRA_TERMINAL_POD_EXEC_MAX", 3),
            min_gap_s=_float_env("YATTERRA_TERMINAL_POD_EXEC_GAP_MS", 250) / 1000.0,
        )

    def wait(self, pod, timeout=15.0):
        """Block until this Pod may start another exec.  Returns False on timeout."""
        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            with self._lock:
                now = time.monotonic()
                inflight = self._inflight.get(pod, 0)
                last = self._last.get(pod, 0.0)
                gap_ok = (now - last) >= self._min_gap_s
                if inflight < self._max_inflight and gap_ok:
                    self._inflight[pod] = inflight + 1
                    self._last[pod] = now
                    return True
                sleep_for = max(0.02, self._min_gap_s - (now - last)) if gap_ok else 0.05
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(sleep_for, deadline - time.monotonic()))

    def release(self, pod):
        with self._lock:
            cur = self._inflight.get(pod, 0)
            if cur <= 1:
                self._inflight.pop(pod, None)
            else:
                self._inflight[pod] = cur - 1


import fcntl
import json
import re


class _PodBudgetFileLock:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)

    def __enter__(self):
        self.fh = open(self.path, "a+b")
        os.chmod(self.path, 0o600)
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self.fh

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


class FilePodExecBudget(PodExecBudget):
    """Cross-gunicorn-worker pod exec budget using a filesystem lock + counter."""

    __slots__ = ("_root",)

    def __init__(self, root=None, max_inflight=3, min_gap_s=0.25):
        super().__init__(max_inflight=max_inflight, min_gap_s=min_gap_s)
        self._root = root or os.environ.get(
            "YATTERRA_TERMINAL_POD_EXEC_DIR", "/var/lib/yatterra/terminal-exec-budget")

    @classmethod
    def from_env(cls):
        return cls(
            max_inflight=_int_env("YATTERRA_TERMINAL_POD_EXEC_MAX", 3),
            min_gap_s=_float_env("YATTERRA_TERMINAL_POD_EXEC_GAP_MS", 250) / 1000.0,
        )

    def _path(self, pod):
        safe = re.sub(r"[^\w.-]+", "_", pod or "unknown")
        return os.path.join(self._root, safe + ".json")

    @staticmethod
    def _read(fh):
        fh.seek(0)
        raw = fh.read().decode("utf-8", "replace").strip()
        if not raw:
            return {"inflight": 0, "last": 0.0}
        try:
            data = json.loads(raw)
        except ValueError:
            return {"inflight": 0, "last": 0.0}
        return {
            "inflight": max(0, int(data.get("inflight", 0))),
            "last": float(data.get("last", 0.0)),
        }

    @staticmethod
    def _write(fh, state):
        fh.seek(0)
        fh.truncate(0)
        fh.write(json.dumps(state).encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())

    def wait(self, pod, timeout=15.0):
        deadline = time.monotonic() + max(0.1, float(timeout))
        path = self._path(pod)
        while time.monotonic() < deadline:
            with _PodBudgetFileLock(path) as fh:
                state = self._read(fh)
                now = time.time()
                gap_ok = (now - state["last"]) >= self._min_gap_s
                if state["inflight"] < self._max_inflight and gap_ok:
                    state["inflight"] += 1
                    state["last"] = now
                    self._write(fh, state)
                    return True
                sleep_for = max(0.02, self._min_gap_s - (now - state["last"])) if gap_ok else 0.05
            time.sleep(min(sleep_for, deadline - time.monotonic()))
        return False

    def release(self, pod):
        path = self._path(pod)
        with _PodBudgetFileLock(path) as fh:
            state = self._read(fh)
            state["inflight"] = max(0, state["inflight"] - 1)
            self._write(fh, state)


def _shared_enabled():
    return os.environ.get("YATTERRA_TERMINAL_POD_EXEC_SHARED", "1").lower() in {
        "1", "true", "yes", "on"}


_GLOBAL = None
_GLOBAL_LOCK = threading.Lock()


def shared_budget():
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is None:
            if _shared_enabled():
                _GLOBAL = FilePodExecBudget.from_env()
            else:
                _GLOBAL = PodExecBudget.from_env()
        return _GLOBAL
