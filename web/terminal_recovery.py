"""Recovery orchestration for terminals whose Pod was recreated."""
import logging
import os
import secrets
import threading
import time
import uuid

import claude_session_state

from terminal_registry import TerminalError

log = logging.getLogger("terminal.recovery")


def _flag():
    import os
    return os.environ.get("YATTERRA_TERMINAL_RECOVERY_ENABLED", "0").lower() in {"1", "true", "yes", "on"}


def allowed_pods():
    """Optional rollout allowlist. Empty means every Pod is eligible."""
    import os
    import re
    raw = os.environ.get("YATTERRA_TERMINAL_RECOVERY_PODS", "").strip()
    if not raw:
        return None
    return {item for item in re.split(r"[\s,]+", raw) if item}


CLAUDE_SEED_WINDOW = 600


def should_capture_claude(row, states, now=None):
    """Probe a Pod for Claude metadata only when it is worth an exec.

    ``states`` is the batched map from ``Registry.claude_states()``: a recorded
    row means the terminal really is a Claude terminal. A short seed window
    after creation covers the gap before the first hook event lands, so an
    ordinary shell terminal stops being probed after that window.
    """
    if row["id"] in states:
        return True
    now = time.time() if now is None else now
    return (now - (row.get("created_at") or 0)) < CLAUDE_SEED_WINDOW


def enabled(pod=None):
    """A single env switch covers the whole web process, so the optional
    allowlist scopes a staged rollout to the named Pods only."""
    if not _flag():
        return False
    pods = allowed_pods()
    return pods is None or pod is None or pod in pods


class Recovery:
    def __init__(self, registry, backend, snapshots, coalescer=None):
        self.registry = registry
        self.backend = backend
        self.snapshots = snapshots
        self.coalescer = coalescer
        self._stop = threading.Event()
        self._thread = None
        self._restore_next = {}
        # Pod UID cache shared across sweeps so a Pod is resolved once per TTL.
        self._uid_cache = {}
        self._pod_snapshot_next = {}
        try:
            self._pod_snapshot_gap = max(0.5, float(os.environ.get(
                "YATTERRA_TERMINAL_SNAPSHOT_POD_SPACING", "2")))
        except (TypeError, ValueError):
            self._pod_snapshot_gap = 2.0

    def _inspect(self, row, include_claude=False, include_screen=True, adaptive=False):
        if self.coalescer:
            return self.coalescer.inspect(
                self.backend, row,
                include_claude=include_claude,
                include_screen=include_screen,
                adaptive=adaptive)
        return self.backend.inspect(
            row["pod"], row,
            include_claude=include_claude,
            include_screen=include_screen,
            adaptive=adaptive)

    def ensure(self, row, capture=False, screen=None, writer_attach=False):
        """Return a current row, restoring the workspace when necessary.

        The caller must have authorized this terminal. The browser snapshot is
        returned separately; no terminal content is written into the new shell.
        With capture=True the live snapshot is fetched in the same exec as the
        liveness probe and returned as a third element when *screen* is true.
        Observers should pass screen=False to probe liveness only.
        """
        if not enabled(row["pod"]) or row["pod"] == "tencentcloud":
            identity = self.backend.pod_identity(row["pod"], fresh=True)
            if identity["uid"] != row["pod_uid"]:
                raise TerminalError("SESSION_GONE", "Pod 已重建，原终端丢失", 409)
            return (row, None, None) if capture else (row, None)
        current = self.registry.get(row["id"])
        if current["archived_at"]:
            raise TerminalError("SESSION_GONE", "终端已结束", 409)
        # Fast path: a healthy live session only needs a read-only probe/capture
        # and does not take the cross-process restore lock, so concurrent
        # attaches (multiple tabs, switching, observers) run their execs in
        # parallel instead of rejecting each other with RESTORING.
        identity = self.backend.pod_identity(current["pod"], fresh=True)
        if identity["phase"] != "Running":
            self.registry.set_restore_state_if(current["id"], current["revision"],
                                                "waiting_pod", "pod_not_running")
            raise TerminalError("POD_NOT_RUNNING", "Pod 正在启动，将自动恢复", 409)
        snapshot_meta = None
        if current.get("restore_state") == "restored":
            snapshot_meta = self.snapshots.registry.latest_snapshot(current["id"])
        old_claude = None
        inspected = None
        uid_same = identity["uid"] == current["pod_uid"]
        want_screen = screen
        if capture and want_screen is None:
            want_screen = writer_attach or self.registry.writer_lease_active(current)
        if uid_same and capture:
            # One PTY: session liveness + optional Claude metadata + optional capture.
            inspected = self._inspect(
                current,
                include_claude=claude_session_state.enabled(),
                include_screen=bool(want_screen),
                adaptive=bool(want_screen))
            captured = inspected.get("claude") if inspected else None
            if captured and captured.get("pod_uid") == current["pod_uid"]:
                old_claude = captured
                self.registry.put_claude_state(current["id"], captured)
        elif claude_session_state.enabled():
            captured = self.backend.read_claude_state(current["pod"], current)
            if captured and captured.get("pod_uid") == current["pod_uid"]:
                old_claude = captured
                self.registry.put_claude_state(current["id"], captured)
        if uid_same:
            if capture:
                exists = bool(inspected and inspected.get("exists"))
            else:
                exists = self.backend.probe_session(current["pod"], current)
            if exists:
                state = current.get("restore_state")
                if state != "restored" and (state != "unknown" or current.get("restore_reason")):
                    self.registry.set_restore_state_if(current["id"], current["revision"],
                                                        "unknown", None)
                if not capture:
                    return self.registry.get(current["id"]), None
                snapshot = (inspected or {}).get("snapshot") or ""
                if current.get("restore_state") == "restored" and self.snapshots and snapshot_meta:
                    saved = self.snapshots.load(current["id"], snapshot_meta)
                    if saved:
                        snapshot = saved[0]
                return (self.registry.get(current["id"]), None,
                        {"snapshot": snapshot, "claude": old_claude})
        return self._restore(current, identity, capture, snapshot_meta, old_claude)

    def _restore(self, current, identity, capture, snapshot_meta, old_claude):
        """Restore/create the tmux workspace under the cross-process lock."""
        owner = secrets.token_hex(16)
        key = "terminal:" + current["id"]
        deadline = time.monotonic() + 6.0
        waited = False
        while not self.registry.acquire_restore_lock(key, owner):
            if time.monotonic() >= deadline:
                raise TerminalError("RESTORING", "终端正在恢复，请稍后重试", 409)
            waited = True
            time.sleep(0.05)
        try:
            # Re-read after acquiring the cross-process lock.
            current = self.registry.get(current["id"])
            if current["archived_at"]:
                raise TerminalError("SESSION_GONE", "终端已结束", 409)
            if waited:
                identity = self.backend.pod_identity(current["pod"], fresh=True)
                if identity["phase"] != "Running":
                    self.registry.set_restore_state_if(current["id"], current["revision"],
                                                        "waiting_pod", "pod_not_running")
                    raise TerminalError("POD_NOT_RUNNING", "Pod 正在启动，将自动恢复", 409)
            if snapshot_meta is None and current.get("restore_state") == "restored":
                snapshot_meta = self.snapshots.registry.latest_snapshot(current["id"])
            created = False
            if identity["uid"] == current["pod_uid"]:
                if not self.registry.set_restore_state_if(current["id"], current["revision"],
                                                           "restoring", "session_missing"):
                    raise TerminalError("RESTORING", "终端状态已变化，请重试", 409)
                current = self.registry.get(current["id"])
                created = self.backend.ensure_session(current["pod"], current)
                if not self.registry.rebind_pod_uid_if(current["id"], identity["uid"],
                        identity["uid"], current["revision"], reason="session_missing"):
                    raise TerminalError("RESTORING", "终端状态已变化，请重试", 409)
            else:
                if not self.registry.set_restore_state_if(current["id"], current["revision"],
                                                           "restoring", "pod_uid_changed"):
                    raise TerminalError("RESTORING", "终端状态已变化，请重试", 409)
                current = self.registry.get(current["id"])
                created = self.backend.ensure_session(current["pod"], current)
                # Never bind to a Pod that was replaced while restore ran.
                after = self.backend.pod_identity(current["pod"], fresh=True)
                if after["uid"] != identity["uid"] or after["phase"] != "Running":
                    raise TerminalError("POD_NOT_RUNNING", "Pod 再次重建，请稍后重试", 409)
                if not self.registry.rebind_pod_uid_if(current["id"], current["pod_uid"],
                        identity["uid"], current["revision"], reason="pod_uid_changed"):
                    raise TerminalError("RESTORING", "终端状态已变化，请重试", 409)
                if created:
                    log.info("terminal workspace restored tid=%s", current["id"])
            restored = self.registry.get(current["id"])
            if created and old_claude and claude_session_state.should_continue(old_claude):
                self._resume_claude(restored, old_claude)
            if capture:
                snapshot = ""
                if restored.get("restore_state") == "restored" and self.snapshots and snapshot_meta:
                    saved = self.snapshots.load(restored["id"], snapshot_meta)
                    if saved:
                        snapshot = saved[0]
                if not snapshot:
                    snapshot = self.backend.snapshot(restored["pod"], restored, configure=False)
                return restored, snapshot_meta, {"snapshot": snapshot, "claude": old_claude}
            return restored, snapshot_meta
        except TerminalError as exc:
            latest = self.registry.get(current["id"])
            if exc.code in {"POD_NOT_RUNNING", "RESTORING"}:
                self.registry.set_restore_state_if(latest["id"], latest["revision"],
                                                    "waiting_pod", exc.code.lower(), exc.message)
            elif latest.get("restore_state") == "restoring":
                self.registry.set_restore_state_if(latest["id"], latest["revision"],
                                                    "restore_failed", "restore_error", exc.message)
            raise
        finally:
            self.registry.release_restore_lock(key, owner)

    def _resume_claude(self, row, old):
        if not claude_session_state.should_continue(old):
            return
        generation = uuid.uuid4().hex
        tid, sid = row["id"], old["session_id"]
        try:
            self.backend.launch_claude(row["pod"], row, sid, generation, old["pod_uid"])
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                current = self.registry.get(tid)
                if current["archived_at"] or current["pod_uid"] != row["pod_uid"]:
                    return
                if self.backend.claude_ready(row["pod"], row, sid, generation):
                    break
                time.sleep(0.25)
            else:
                raise TerminalError("RESTORE_FAILED", "Claude 会话恢复超时", 502)
            # SessionStart is expected after launch. Only a newer substantive
            # event from this same generation may veto the captured working state.
            latest = self.registry.get_claude_state(tid)
            if latest and latest.get("session_id") == sid and latest.get("event_generation") == generation and latest.get("state") not in {"working", "starting"}:
                return
            if not self.registry.claim_claude_continue(tid, old["pod_uid"], sid, generation):
                return
            # Literal and Enter are separate, non-retried mutations.
            r = self.backend._remote(row["pod"], row, "send_literal", "continue", timeout=10)
            if r.returncode:
                raise TerminalError("RESTORE_FAILED", "Claude continue 发送失败", 502)
            r = self.backend._remote(row["pod"], row, "send_enter", timeout=10)
            if r.returncode:
                self.registry.finish_claude_continue(tid, generation, "unknown")
                raise TerminalError("RESTORE_FAILED", "Claude continue 提交失败", 502)
            self.registry.finish_claude_continue(tid, generation, "sent")
            log.info("claude session continued tid=%s", tid)
        except TerminalError as exc:
            self.registry.finish_claude_continue(tid, generation, "failed" if "发送失败" in exc.message else "unknown")
            log.warning("claude resume failed tid=%s: %s", tid, exc.message)

    def probe(self, row):
        """List-time recovery; never mutates a Pod, only reports status."""
        try:
            snap = self.registry.latest_snapshot(row["id"])
            identity = self.backend.pod_identity(row["pod"], fresh=True)
            base = {"snapshotAt": snap["captured_at"] if snap else None}
            if identity["phase"] != "Running":
                return {**base, "state": "waiting_pod", "restore_state": "waiting_pod"}
            if identity["uid"] != row["pod_uid"]:
                state = "restored" if row.get("restore_state") == "restored" else "waiting_pod"
                return {**base, "state": state, "restore_state": row.get("restore_state", "unknown"),
                        "restoreReason": "pod_uid_changed"}
            sessions = self.backend._session_list(row["pod"], row)
            return {**base, "state": "alive" if row["tmux_name"] in sessions else "gone"}
        except TerminalError:
            return {"state": "waiting_pod", "restore_state": "waiting_pod"}

    def start(self):
        if not enabled() or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="terminal-recovery", daemon=True)
        self._thread.start()

    def _live_uid(self, pod, cache, ttl=30):
        """Cache a Pod's live UID so a stale row costs no kubectl exec."""
        now = time.monotonic()
        hit = cache.get(pod)
        if hit and now - hit[0] < ttl:
            return hit[1]
        try:
            uid = self.backend.pod_identity(pod)["uid"]
        except Exception:
            uid = None
        cache[pod] = (now, uid)
        return uid

    def _run(self):
        while not self._stop.wait(5):
            owner = secrets.token_hex(16)
            # A transient store error must never kill the sweep thread: the
            # lock call sits inside the guarded region too.
            try:
                held = self.registry.acquire_restore_lock("terminal:snapshot-worker", owner, lease=30)
            except Exception:
                log.warning("terminal recovery lock acquire failed", exc_info=True)
                continue
            if not held:
                continue
            try:
                now = time.monotonic()
                claude_states = (self.registry.claude_states()
                                 if claude_session_state.enabled() else {})
                for row in self.registry.active():
                    if self._stop.is_set():
                        break
                    if not enabled(row["pod"]) or row["pod"] == "tencentcloud":
                        continue
                    live = self._live_uid(row["pod"], self._uid_cache)
                    # Capture only from the Pod the row is bound to; a replaced
                    # (or unreachable) Pod has nothing to give, so we skip the
                    # exec and the log noise. Restore still runs below.
                    if live == row["pod_uid"]:
                        # Best-effort: one exec per row, only when the row is
                        # due. Skip heavy capture for idle terminals (no writer
                        # lease); disk snapshots still serve observers.
                        saved_meta = None
                        current_for_snap = self.registry.get(row["id"])
                        if (self.registry.writer_lease_active(current_for_snap)
                                and now >= self._pod_snapshot_next.get(row["pod"], 0)):
                            saved_meta = self.snapshots.save(row)
                            if saved_meta:
                                self._pod_snapshot_next[row["pod"]] = now + self._pod_snapshot_gap
                        if saved_meta and should_capture_claude(row, claude_states):
                            try:
                                captured = self.backend.read_claude_state(
                                    row["pod"], row, timeout=3)
                                if captured and captured.get("pod_uid") == row["pod_uid"]:
                                    self.registry.put_claude_state(row["id"], captured)
                            except Exception:
                                log.debug("Claude state capture failed tid=%s", row["id"], exc_info=True)
                    # Proactive restore also covers tabs that are not open. A
                    # pending Pod would otherwise be probed on every sweep.
                    current = self.registry.get(row["id"])
                    tid = row["id"]
                    if (current.get("restore_state") in {"waiting_pod", "restore_failed"}
                            and now >= self._restore_next.get(tid, 0)):
                        self._restore_next[tid] = now + 60
                        try:
                            self.ensure(current)
                        except Exception:
                            log.debug("proactive restore skipped tid=%s", tid, exc_info=True)
            except Exception:
                log.warning("terminal recovery sweep failed", exc_info=True)
            finally:
                try:
                    self.registry.release_restore_lock("terminal:snapshot-worker", owner)
                except Exception:
                    log.debug("terminal recovery lock release failed", exc_info=True)
