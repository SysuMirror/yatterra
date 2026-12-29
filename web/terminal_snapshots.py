"""Private, bounded terminal screen snapshots.

Snapshots restore the browser view only. They are never replayed as shell input
and do not preserve processes, environment variables or external connections.
"""
import fcntl
import hashlib
import logging
import os
import re
import tempfile
import time

import terminal_snapshot_store as snapshot_store

log = logging.getLogger("terminal.snapshots")
ID_RE = re.compile(r"^t_[0-9a-f]{32}$")
MAX_SIZE = 512 * 1024


class _TerminalFileLock:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.fh = open(self.path, "a+b")
        os.chmod(self.path, 0o600)
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


class SnapshotStore:
    def __init__(self, registry, backend, root=None, interval=30, enabled=False):
        self.registry = registry
        self.backend = backend
        self.root = root or os.environ.get(
            "YATTERRA_TERMINAL_SNAPSHOT_DIR", "/var/lib/yatterra/terminal-snapshots")
        self.interval = max(5, int(interval))
        self.enabled = enabled
        self._last = {}
        self._inflight = set()
        self._lock = __import__("threading").Lock()

    def _exclusive(self, tid):
        """Serialize save/prune/cleanup across gunicorn workers."""
        return _TerminalFileLock(os.path.join(self._root(), tid + ".lock"))

    def _root(self):
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        os.chmod(self.root, 0o700)
        return self.root

    def save(self, row, force=False):
        if not self.enabled:
            return None
        tid = row["id"]
        now = time.time()
        with self._lock:
            if tid in self._inflight or (not force and now - self._last.get(tid, 0) < self.interval):
                return None
            self._inflight.add(tid)
        try:
            with self._exclusive(tid):
                # A worker may have captured this row before kill/archive won.
                current = self.registry.get(tid)
                if not current or current["archived_at"] or current["pod_uid"] != row["pod_uid"]:
                    return None
                return self._save_locked(row, force)
        except Exception:
            log.warning("terminal snapshot failed tid=%s", tid, exc_info=True)
            return None
        finally:
            with self._lock:
                self._inflight.discard(tid)

    def _save_locked(self, row, force):
        tid = row["id"]
        payload = self.backend.snapshot(row["pod"], row, light=True).encode("utf-8")
        if len(payload) > MAX_SIZE:
            log.warning("terminal snapshot skipped tid=%s size=%d", tid, len(payload))
            return None
        captured = time.time()
        directory = os.path.join(self._root(), tid)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".writing-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            mode = snapshot_store.object_store_mode()
            use_minio = mode in ("minio", "dual")
            ref = snapshot_store.encode_ref(tid, captured, use_minio=use_minio)
            if mode != "minio":
                local_ref = os.path.join(tid, f"{captured:.6f}.ans")
                final = os.path.join(self._root(), local_ref)
                os.replace(tmp, final)
                os.chmod(final, 0o600)
            else:
                os.unlink(tmp)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        digest = hashlib.sha256(payload).hexdigest()
        if mode in ("minio", "dual"):
            try:
                snapshot_store.put_payload(ref, payload)
            except Exception:
                log.warning("terminal snapshot minio upload failed tid=%s", tid, exc_info=True)
                if mode == "minio":
                    return None
                ref = os.path.join(tid, f"{captured:.6f}.ans")
        self.registry.put_snapshot(tid, row["pod_uid"], captured, ref, len(payload), digest)
        with self._lock:
            self._last[tid] = captured
        self._prune(row)
        log.info("terminal snapshot saved tid=%s size=%d", tid, len(payload))
        return {"captured_at": captured, "payload_ref": ref,
                "payload_sha256": digest, "payload_size": len(payload)}

    def load(self, tid, meta=None):
        if not isinstance(tid, str) or not ID_RE.fullmatch(tid):
            return None
        meta = meta or self.registry.latest_snapshot(tid)
        if not meta:
            return None
        try:
            ref = meta["payload_ref"]
            text = snapshot_store.load_payload(ref, self._root(), tid, meta, MAX_SIZE)
            if text is None:
                return None
            return text, meta
        except (OSError, UnicodeError):
            log.warning("terminal snapshot unreadable tid=%s", tid)
            return None

    def _prune(self, row):
        # Metadata is bounded by put_snapshot; remove payloads no longer referenced.
        try:
            directory = os.path.join(self._root(), row["id"])
            names = set(os.listdir(directory))
            with self.registry.connect() as db:
                rows = db.execute(self.registry._sql(
                    "SELECT payload_ref FROM terminal_snapshots WHERE terminal_id=?"),
                    (row["id"],)).fetchall()
            keep = {os.path.basename(r["payload_ref"]) for r in rows}
            for name in names - keep:
                if name.endswith(".ans"):
                    os.unlink(os.path.join(directory, name))
        except OSError:
            log.warning("terminal snapshot prune failed tid=%s", row["id"], exc_info=True)

    def cleanup_terminal(self, tid):
        if not isinstance(tid, str) or not ID_RE.fullmatch(tid):
            return
        import shutil
        with self._exclusive(tid):
            shutil.rmtree(os.path.join(self._root(), tid), ignore_errors=True)
            with self.registry._transaction() as db:
                db.execute(self.registry._sql("DELETE FROM terminal_snapshots WHERE terminal_id=?"), (tid,))
            with self._lock:
                self._last.pop(tid, None)
