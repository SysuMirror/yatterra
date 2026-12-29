"""Socket.IO control channel for persistent tmux terminals.

Disconnect/detach closes only the kubectl attachment; tmux keeps running.
Leases and attachments are guarded per-terminal so takeover is atomic in this
single-worker deployment.  Every input checks the current writer lease.
"""
import codecs
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import random
import re
import secrets
import select
from contextlib import contextmanager
from threading import Event, Lock, RLock, Thread, Timer, local
import time

_tls_sid = local()

import audit
from flask import request
import terminal_broker
import terminal_control
from terminal_registry import TerminalError, authorize, authorize_actor, ID_RE

log = logging.getLogger("terminal")
INPUT_MAX = 64 * 1024
CONNECTION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# Keep a short browser reconnect window alive in memory. The reader keeps
# draining the PTY into a bounded retention buffer, so a same-CID reconnect
# can catch up by sequence instead of paying for a fresh kubectl exec/snapshot.
GRACE_SECONDS = 15.0
OUTPUT_BUFFER_BYTES = 256 * 1024
GRACE_REASONS = {"transport close", "transport error", "ping timeout"}


def utf8_complete_prefix(data):
    """Split *data* into a complete UTF-8 prefix and a trailing partial tail.

    Binary terminal frames are emitted without server-side text decoding, but
    must still end on a character boundary so a reconnect can resume from the
    last sequence without losing the leading bytes of a multibyte character.
    Invalid bytes are passed through unchanged (the browser decoder replaces
    them), and at most three trailing bytes are ever held back.
    """
    if not data:
        return b"", b""
    n = len(data)
    i = n - 1
    cont = 0
    while i >= 0 and 0x80 <= data[i] <= 0xBF and cont < 3:
        i -= 1
        cont += 1
    if i < 0:
        return data, b""
    lead = data[i]
    if lead < 0x80:
        return data, b""
    if 0xC2 <= lead <= 0xDF:
        need = 2
    elif 0xE0 <= lead <= 0xEF:
        need = 3
    elif 0xF0 <= lead <= 0xF4:
        need = 4
    else:
        return data, b""
    remaining = n - i
    if remaining >= need:
        return data, b""
    return data[:i], data[i:]


def transport_retry_delay(attempt, rng=None):
    """Jittered exponential delay for PTY/SSH transport replacement."""
    delay = min(1.0 * 2 ** min(12, max(0, attempt)), 10.0)
    return delay * (rng or random).uniform(0.8, 1.2)



def dimension(value, low, high, default):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


class TerminalSocket:
    def __init__(self, socketio, registry, backend, winsize, child_setup,
                 rate_limit=200, recovery=None, snapshots=None, inspect_coalescer=None):
        self.socketio = socketio
        self.registry = registry
        self.backend = backend
        self.winsize = winsize
        self.child_setup = child_setup
        self.rate_limit = rate_limit
        self.recovery = recovery
        self.snapshots = snapshots
        if inspect_coalescer is None and recovery is not None:
            inspect_coalescer = getattr(recovery, "coalescer", None)
        self.inspect_coalescer = inspect_coalescer
        self.attachments = {}  # terminal id -> writer attachment
        self.observers = {}  # terminal id -> read-only attachments
        self.sid_attachments = {}  # sid -> set(attachment records)
        self.sid_terminals = {}  # sid -> set(ids), retained for compatibility
        self.graces = {}  # (terminal id, connection id) -> detached live record
        self.send_locks = {}  # sid -> lock serializing multi-packet emits
        # Leaf lock guarding self.send_locks alone.  _send runs under rec['io_lock']
        # (the reader emits output while holding it), so it must never touch self.lock:
        # self.lock->io_lock (close/attach) and io_lock->self.lock would be an ABBA
        # deadlock that wedges every event handler on the single realtime worker.
        self.send_guard = Lock()
        self.lock = RLock()
        self.rates = {}  # (sid,event) -> [second,count]
        self.grace_seconds = GRACE_SECONDS
        self._control_stop = None
        self._control_thread = None
        self._ws_emit = {}

    def _sid(self):
        override = getattr(_tls_sid, "value", None)
        if override:
            return override
        return request.sid

    @contextmanager
    def bind_sid(self, sid):
        _tls_sid.value = sid
        try:
            yield
        finally:
            if hasattr(_tls_sid, "value"):
                delattr(_tls_sid, "value")

    def register(self):
        if self._control_stop is None:
            self._control_stop = Event()
        if self._control_thread is None:
            self._control_thread = terminal_control.start_listener(
                self._handle_control_event, stop_event=self._control_stop)
        if terminal_broker.multi_worker_enabled():
            terminal_broker.start_rpc_listener(self, stop_event=self._control_stop)
        self.socketio.on_event("terminal_attach", self.attach)
        self.socketio.on_event("terminal_input", self.input)
        self.socketio.on_event("terminal_scroll", self.scroll)
        self.socketio.on_event("terminal_resize", self.resize)
        self.socketio.on_event("terminal_detach", self.detach)
        self.socketio.on_event("disconnect", self.disconnect)

    def _throttle(self, event):
        now = time.monotonic()
        key = (self._sid(), event)
        with self.lock:
            bucket = self.rates.get(key)
            if not bucket or now - bucket[0] >= 1:
                self.rates[key] = [now, 1]
                return True
            bucket[1] += 1
            return bucket[1] <= self.rate_limit

    def _send(self, sid, event, payload):
        # python-socketio is not thread safe for multi-packet (binary) emits to
        # one client: serialize every emit per sid so a BINARY_EVENT header and
        # its attachment cannot interleave with another terminal's frame.
        if not sid:
            return
        with self.send_guard:
            lock = self.send_locks.get(sid)
            if lock is None:
                lock = Lock()
                self.send_locks[sid] = lock
        with lock:
            # Never let a dead browser tear down the reader/session.
            self.socketio.emit(event, payload, to=sid, namespace="/")

    def _deliver_client_event(self, sid, event, payload):
        """Deliver to a client on this worker only (no cross-worker forward)."""
        if not sid or not event:
            return False
        ws_emit = self._ws_emit.get(sid)
        if ws_emit is not None:
            try:
                ws_emit(event, payload if isinstance(payload, dict) else {"data": payload})
                return True
            except Exception:
                log.warning("terminal ws emit failed for sid=%s event=%s", sid, event, exc_info=True)
                return False
        try:
            self._send(sid, event, payload)
            return True
        except Exception:
            log.warning("terminal emit failed for sid=%s event=%s", sid, event, exc_info=True)
            return False

    def _safe_send(self, sid, event, payload):
        if not sid:
            return True
        if self._deliver_client_event(sid, event, payload):
            return True
        if terminal_broker.publish_client_emit(sid, event, payload):
            return True
        tid = payload.get("terminal_id") if isinstance(payload, dict) else ""
        log.warning("terminal deliver failed sid=%s event=%s terminal_id=%s",
                    sid, event, tid)
        audit.record("terminal_emit_failed",
                     detail="sid=%s event=%s terminal_id=%s" % (sid, event, tid))
        return False

    def _error(self, exc, tid="", cid=""):
        self._safe_send(self._sid(), "terminal_error",
                        {"code": exc.code, "error": exc.message, "terminal_id": tid, "connection_id": cid})
        audit.record("terminal_error", detail=self._detail("error", tid, cid, exc.code))

    def _handle_control_event(self, msg):
        if not isinstance(msg, dict):
            return
        action = msg.get("action")
        if action == "handoff_request":
            tid = msg.get("terminal_id")
            if not isinstance(tid, str):
                return
            with self.lock:
                live = self.attachments.get(tid)
            if not live or live.get("read_only") or live.get("closed"):
                return
            log.info("terminal handoff request tid=%s target=%s", tid, msg.get("target"))
            self._close(live, notify=False)
            return
        if action != "lease_revoked":
            return
        tid = msg.get("terminal_id")
        if not isinstance(tid, str):
            return
        epoch = int(msg.get("attachment_epoch") or 0)
        with self.lock:
            live = self.attachments.get(tid)
        if not live or live.get("read_only") or live.get("closed"):
            return
        if int(live.get("attachment_epoch") or 0) >= epoch:
            return
        log.info("terminal lease fenced tid=%s local_epoch=%s new_epoch=%s",
                 tid, live.get("attachment_epoch"), epoch)
        self._safe_send(live.get("sid"), "terminal_error",
                        {"code": "LEASE_REVOKED", "error": "写入租约已失效",
                         "terminal_id": tid, "connection_id": live.get("cid")})
        self._close(live, notify=False)

    @staticmethod
    def _detail(action, tid, cid, result="ok", row=None):
        text = f"terminal_id={tid} connection_id={cid} result={result}"
        if row:
            text += f" pod={row['pod']} scope={row['scope']} owner={row['owner']}"
        return text

    def _validate(self, data):
        data = data if isinstance(data, dict) else {}
        tid, cid = data.get("terminal_id"), data.get("connection_id")
        if not isinstance(tid, str) or not ID_RE.fullmatch(tid):
            raise TerminalError("BAD_TERMINAL", "终端 ID 无效")
        if not isinstance(cid, str) or not CONNECTION_RE.fullmatch(cid):
            raise TerminalError("BAD_CONNECTION", "connection_id 无效")
        return tid, cid

    def _authorize_terminal(self, row, actor=None):
        if actor is None:
            actor, info = authorize(row["pod"])
        else:
            actor, info = authorize_actor(actor, row["pod"])
        if row["scope"] != "shared" and row["owner"] != actor["username"]:
            raise TerminalError("FORBIDDEN", "无权访问个人终端", 403)
        return actor, info

    def _keep_tokens(self, tid, exclude=None, cid=None):
        """Tokens of the attachments that must survive the next attach prune."""
        keep = []
        for rec in [self.attachments.get(tid), *self.observers.get(tid, [])]:
            if not rec or rec is exclude or rec.get("closed"):
                continue
            if cid is not None and rec.get("cid") == cid:
                continue
            token = rec.get("token")
            if token:
                keep.append(token)
        return keep

    def _delegate(self, op, data):
        tid = (data or {}).get("terminal_id")
        if tid:
            terminal_broker.touch_connection(self._sid(), terminal_id=tid)
        if tid and terminal_broker.should_delegate(tid):
            if terminal_broker.publish_rpc(op, data, self._sid()):
                return True
            raise TerminalError("POD_BUSY", "终端会话正在其他 worker 初始化", 503)
        return False

    def attach(self, data):
        started = time.monotonic()
        tid = cid = ""
        rec = None
        preserved_record = False
        try:
            if not self._throttle("attach"):
                raise TerminalError("RATE_LIMITED", "操作过于频繁", 429)
            tid, cid = self._validate(data)
            terminal_broker.register_connection(self._sid(), tid)
            if self._delegate("attach", data):
                return
            take_over = data.get("take_over") is True
            resync = data.get("resync") is True
            if not take_over and not resync:
                with self.lock:
                    duplicate = next((r for r in [self.attachments.get(tid),
                                                  *self.observers.get(tid, [])]
                                      if r and r.get("cid") == cid
                                      and r.get("sid") == self._sid()
                                      and not r.get("closed")
                                      and r.get("master") is not None), None)
                if duplicate is not None:
                    return
            row = self.registry.get(tid)
            actor, _info = self._authorize_terminal(row)
            if row["archived_at"]:
                raise TerminalError("SESSION_GONE", "终端已结束", 409)
            if (os.environ.get("YATTERRA_TERMINAL_BROKER_CHECK", "1").lower()
                    in {"1", "true", "yes", "on"}):
                hint = terminal_control.wrong_node_hint(tid)
                if hint and not take_over:
                    terminal_control.publish_handoff_request(
                        tid, cid, row.get("attachment_epoch"))
                    self._safe_send(self._sid(), "terminal_wrong_node", {
                        "code": "WRONG_NODE",
                        "error": "连接到了错误的 realtime 节点，正在切换…",
                        "terminal_id": tid, "connection_id": cid,
                        "broker_instance": hint.get("instance"),
                        "reconnect": True,
                    })
                    raise TerminalError("WRONG_NODE", "连接到了错误的 realtime 节点", 409)
            cols = dimension(data.get("cols"), 2, 500, 80)
            rows = dimension(data.get("rows"), 2, 300, 24)
            binary_output = data.get("binary_output") is True
            self._close_stale_graces(tid, cid, take_over)
            if not take_over:
                resumed = self._try_resume(row, tid, cid, cols, rows,
                                           data.get("resume_seq"), binary_output, self._sid(),
                                           actor=actor)
                if resumed is not None:
                    audit.record("terminal_resume",
                                 detail=self._detail("attach", tid, cid, result="resumed", row=row))
                    log.info("terminal_resume tid=%s elapsed_ms=%d", tid,
                             int((time.monotonic() - started) * 1000))
                    return resumed
            # No resume happened: drop any remaining grace record for this
            # terminal before creating a fresh transport under the same CID.
            self._close_stale_graces(tid, None, True)
            db_lease_cid = None
            if self.registry.writer_lease_active(row):
                db_lease_cid = row.get("connection_id")
            with self.lock:
                live_peek = self.attachments.get(tid)
                existing_peek = next((r for r in [live_peek, *self.observers.get(tid, [])]
                                      if r and r["cid"] == cid), None)
                will_be_read_only = (
                    bool(existing_peek and existing_peek.get("read_only")) if existing_peek and not take_over
                    else bool(live_peek and live_peek["cid"] != cid and not take_over))
                if (not will_be_read_only and not take_over and live_peek is None
                        and db_lease_cid and db_lease_cid != cid):
                    will_be_read_only = True
                need_screen = not will_be_read_only or take_over
            snapshot_meta = None
            live_capture = None
            if self.recovery:
                try:
                    row, snapshot_meta, live_capture = self.recovery.ensure(
                        row, capture=True, screen=need_screen, writer_attach=need_screen)
                except TerminalError as exc:
                    if exc.code in {"POD_NOT_RUNNING", "RESTORING"}:
                        self._safe_send(self._sid(), "terminal_restore_status",
                                        {"terminal_id": tid, "state": exc.code.lower(),
                                         "retryable": True, "error": exc.message})
                    raise
            with self.lock:
                live = self.attachments.get(tid)
                existing = next((r for r in [live, *self.observers.get(tid, [])]
                                 if r and r["cid"] == cid), None)
                preserve = existing is not None
                preserved_seq = existing["seq"] if preserve else 0
                # A second browser becomes a read-only observer. Only an
                # explicit takeover may evict the current writer.
                read_only = (bool(existing and existing["read_only"]) if preserve and not take_over
                             else bool(live and live["cid"] != cid and not take_over))
                if existing is not None and take_over and existing is not live:
                    existing = None
                    preserve = False
                epoch = int(row.get("attachment_epoch") or 0)
                for old in [live, *self.observers.get(tid, [])]:
                    if old and old is not existing and (old["cid"] == cid or (not read_only and old is live)):
                        notify = not read_only and old is live and old["cid"] != cid
                        # Replacing our own observer record during takeover
                        # must not tell this same socket it was disconnected.
                        announce = not (old["sid"] == self._sid() and old["cid"] == cid)
                        self._close_locked(old, notify=notify, announce=announce)
                if preserve:
                    preserved_record = True
                    rec = existing
                    # Browser reconnect replaces only the transport; retain the
                    # logical record, lease, and output sequence watermark.
                    existing["closed"] = False
                    existing["alive"] = True
                    old_sid = existing["sid"]
                    existing["sid"] = self._sid()
                    if old_sid != self._sid():
                        old_recs = self.sid_attachments.get(old_sid, [])
                        if existing in old_recs:
                            old_recs.remove(existing)
                        self.sid_attachments.setdefault(self._sid(), []).append(existing)
                        old_ids = self.sid_terminals.get(old_sid)
                        if old_ids:
                            old_ids.discard(tid)
                            if not old_ids:
                                self.sid_terminals.pop(old_sid, None)
                        self.sid_terminals.setdefault(self._sid(), set()).add(tid)
                    existing["generation"] = existing.get("generation", 0) + 1
                    existing["actor"] = actor
                    existing["cancel"].set()
                    existing["retry_attempt"] = 0
                    existing["retry_pending"] = False
                    if bool(existing.get("binary_output")) != binary_output:
                        existing["outbuf"] = deque()
                        existing["outbuf_bytes"] = 0
                    existing["binary_output"] = binary_output
                    existing["out_carry"] = b""
                    existing.setdefault("io_lock", RLock())
                    existing.setdefault("resize_lock", Lock())
                    existing.setdefault("scroll_lock", Lock())
                    existing.setdefault("scroll_pending", 0)
                    self._close_transport(existing)
                    if not read_only:
                        existing["attachment_epoch"] = int(existing.get("attachment_epoch") or epoch)
                elif not read_only:
                    claimed = self.registry.claim(tid, cid, take_over=take_over or live is None)
                    row = claimed
                    epoch = int(claimed.get("attachment_epoch") or 0)
                    terminal_control.publish_lease_revoked(
                        tid, epoch, cid, reason="takeover" if take_over else "claim")
                    terminal_control.register_broker(tid, epoch)
                token = existing.get("token") if preserve else secrets.token_hex(8)
                if preserve:
                    existing["token"] = token
                keep_tokens = self._keep_tokens(tid, exclude=existing if preserve else None, cid=cid)
                if self.recovery:
                    if live_capture is not None:
                        snapshot = live_capture.get("snapshot") or ""
                        if (not snapshot and row.get("restore_state") == "restored"
                                and self.snapshots):
                            saved = self.snapshots.load(row["id"], snapshot_meta)
                            if saved:
                                snapshot = saved[0]
                    else:
                        snapshot = ""
                        if row.get("restore_state") == "restored" and self.snapshots:
                            saved = self.snapshots.load(row["id"], snapshot_meta)
                            if saved:
                                snapshot = saved[0]
                        if not snapshot and need_screen:
                            snapshot = self.backend.snapshot(row["pod"], row, light=False)
                else:
                    # Legacy path: UID validation and screen capture are independent reads.
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        uid_future = pool.submit(self.backend.pod_uid, row["pod"])
                        snapshot_future = pool.submit(self.backend.snapshot, row["pod"], row)
                        uid = uid_future.result()
                        snapshot = snapshot_future.result()
                    if uid != row["pod_uid"]:
                        self.registry.update(tid, lost=1)
                        raise TerminalError("SESSION_GONE", "Pod 已重建，原终端丢失", 409)
                if not terminal_broker.try_claim_pty(tid):
                    if self._delegate("attach", data):
                        return
                    raise TerminalError("POD_BUSY", "终端 PTY 忙", 503)
                master, proc = self.backend.attach(
                    row["pod"], row, cols, rows, self.child_setup,
                    token=token, keep_tokens=keep_tokens)
                if preserve:
                    rec = existing
                    rec.update(master=master, proc=proc, row=row, closed=False, alive=True,
                               decoder=codecs.getincrementaldecoder("utf-8")("replace"),
                               out_carry=b"", grace=False, binary_output=binary_output)
                else:
                    rec = {"tid": tid, "cid": cid, "sid": self._sid(), "row": row,
                           "master": master, "proc": proc, "seq": 0, "closed": False,
                           "thread": None, "alive": True, "read_only": read_only,
                           "attachment_epoch": epoch if not read_only else 0,
                           "token": token,
                           "io_lock": RLock(), "resize_lock": Lock(),
                           "scroll_lock": Lock(), "scroll_pending": 0,
                           "decoder": codecs.getincrementaldecoder("utf-8")("replace"),
                           "binary_output": binary_output, "out_carry": b"",
                           "outbuf": deque(), "outbuf_bytes": 0, "grace": False,
                           "actor": actor}
                rec.update(generation=rec.get("generation", 0) + 1,
                           cancel=Event(), retry_attempt=0, stable_since=time.monotonic(),
                           connected_at=0.0, cols=cols, rows=rows,
                           size=(cols, rows), auth_at=time.monotonic())
                rec["seq"] = preserved_seq
                attach_generation = rec["generation"]
                writer_cid = live["cid"] if read_only and live else None
                if not preserve:
                    if read_only:
                        self.observers.setdefault(tid, []).append(rec)
                    else:
                        self.attachments[tid] = rec
                    self.sid_attachments.setdefault(self._sid(), []).append(rec)
                    self.sid_terminals.setdefault(self._sid(), set()).add(tid)
                if not read_only:
                    last = row.get("last_attached_at") or 0
                    if time.time() - last > 30:
                        self.registry.update(tid, last_attached_at=time.time())
                thread = Thread(target=self._read_and_supervise, args=(rec, rec["generation"]), daemon=True)
                rec["thread"] = thread
            try:
                import quarantine
                quarantine_info = quarantine.member_status(row["pod"])
            except Exception:
                quarantine_info = {"quarantined": False, "status": "none"}
            with self.lock:
                # A newer attach (same-CID takeover or reconnect) may have
                # superseded this one while quarantine metadata was resolved.
                if (rec["closed"] or rec.get("generation") != attach_generation
                        or not self._current(rec, attach_generation)):
                    return
                attached_ok = self._safe_send(self._sid(), "terminal_attached",
                                {"terminal_id": tid, "connection_id": cid, "cols": cols, "rows": rows,
                                 "snapshot": snapshot, "snapshot_seq": rec["seq"], "read_only": read_only,
                                 "writer": writer_cid, "binary_output": bool(rec.get("binary_output")),
                                 "quarantine": quarantine_info,
                                 "history_may_be_incomplete": True,
                                 "restored": row.get("restore_state") == "restored",
                                 "restore_state": row.get("restore_state", "unknown"),
                                 "snapshot_at": (snapshot_meta or {}).get("captured_at"),
                                 "processes_preserved": False})
            if not attached_ok:
                self._close(rec)
                return
            # Start the reader only after the snapshot event: clients can rely
            # on seq=0 snapshot preceding every incremental output packet.
            thread.start()
            audit.record("terminal_takeover" if take_over else "terminal_attach",
                         detail=self._detail("attach", tid, cid, row=row))
            log.info("terminal_attach_complete tid=%s elapsed_ms=%d", tid,
                     int((time.monotonic() - started) * 1000))
        except TerminalError as exc:
            if preserved_record and rec and exc.code not in {"FORBIDDEN", "SESSION_GONE", "NOT_FOUND"}:
                self._close_transport(rec)
                self._retry_transport(rec, rec.get("generation", 0))
            elif rec:
                self._close(rec)
            else:
                if not rec or not rec["read_only"]:
                    self.registry.release(tid, cid)
            if exc.code == "BUSY":
                self._safe_send(self._sid(), "terminal_busy", {"terminal_id": tid, "code": exc.code})
            elif exc.code != "WRONG_NODE":
                self._error(exc, tid, cid)
        except Exception as exc:
            log.exception("terminal attach failed")
            if preserved_record and rec:
                self._close_transport(rec)
                self._retry_transport(rec, rec.get("generation", 0))
            elif rec:
                self._close(rec)
            else:
                if not rec or not rec["read_only"]:
                    self.registry.release(tid, cid)
            self._error(TerminalError("ATTACH_FAILED", "附件连接失败", 502), tid, cid)

    def _close_stale_graces(self, tid, cid, take_over):
        """A grace record must never coexist with a different attachment."""
        with self.lock:
            for key, rec in list(self.graces.items()):
                if key[0] != tid or rec.get("closed"):
                    continue
                if take_over or key[1] != cid:
                    self._close_locked(rec, notify=False, announce=False)

    def _try_resume(self, row, tid, cid, cols, rows, resume_seq, binary_output, sid,
                    actor=None):
        """Resume a same-CID reconnect from the retention buffer when possible."""
        if not isinstance(resume_seq, int) or isinstance(resume_seq, bool) or resume_seq < 0:
            return None
        with self.lock:
            rec = self.graces.get((tid, cid))
            if not rec or rec.get("closed") or not rec.get("grace"):
                return None
            if (rec.get("cols") != cols or rec.get("rows") != rows
                    or bool(rec.get("binary_output")) != binary_output
                    or rec.get("master") is None or rec.get("retry_pending")):
                self._close_locked(rec, notify=False, announce=False)
                return None
            live = self.attachments.get(tid)
            if not rec["read_only"] and live is not None and live is not rec:
                self._close_locked(rec, notify=False, announce=False)
                return None
            timer = rec.pop("grace_timer", None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            # Hold the record I/O lock so the running reader cannot emit between
            # the replay boundary and the sid switch.
            with rec["io_lock"]:
                missed = self._collect_missed_locked(rec, resume_seq)
                if missed is None:
                    self._close_locked(rec, notify=False, announce=False)
                    return None
                end_seq, missed_data = missed
                self.graces.pop((tid, cid), None)
                rec["grace"] = False
                rec["sid"] = sid
                rec["row"] = row
                rec["actor"] = actor
                rec["auth_at"] = time.monotonic()
                rec["cols"], rec["rows"] = cols, rows
                rec["binary_output"] = binary_output
                if rec["read_only"]:
                    self.observers.setdefault(tid, []).append(rec)
                else:
                    self.attachments[tid] = rec
                self.sid_attachments.setdefault(sid, []).append(rec)
                self.sid_terminals.setdefault(sid, set()).add(tid)
                writer_cid = None
                if rec["read_only"]:
                    writer = self.attachments.get(tid)
                    writer_cid = writer["cid"] if writer else None
                ok = self._safe_send(sid, "terminal_resumed",
                                     {"terminal_id": tid, "connection_id": cid,
                                      "cols": cols, "rows": rows, "seq": end_seq,
                                      "data": missed_data, "read_only": rec["read_only"],
                                      "writer": writer_cid,
                                      "binary_output": binary_output, "resumed": True})
                if not ok:
                    self._close_locked(rec, notify=False, announce=False)
                    return None
                return rec

    @staticmethod
    def _collect_missed_locked(rec, resume_seq):
        end = rec.get("seq", 0)
        if resume_seq > end:
            return None
        binary = bool(rec.get("binary_output"))
        if resume_seq == end:
            return end, (b"" if binary else "")
        outbuf = rec.get("outbuf")
        if not outbuf:
            return None
        if outbuf[0][0] > resume_seq + 1:
            return None
        parts = [chunk for seq, chunk in outbuf if seq > resume_seq]
        if binary:
            if any(not isinstance(chunk, (bytes, bytearray)) for chunk in parts):
                return None
            return end, b"".join(bytes(part) for part in parts)
        if any(not isinstance(chunk, str) for chunk in parts):
            return None
        return end, "".join(parts)

    def _enter_grace(self, rec, sid):
        """Detach a transport drop into a short reconnect window."""
        with self.lock:
            if rec.get("closed") or rec.get("sid") != sid or rec.get("grace"):
                return False
            if rec.get("master") is None or rec.get("retry_pending"):
                return False
            if rec.get("cancel"):
                rec["cancel"].set()
            if not rec["read_only"]:
                if self.attachments.get(rec["tid"]) is rec:
                    self.attachments.pop(rec["tid"], None)
            else:
                observers = self.observers.get(rec["tid"], [])
                if rec in observers:
                    observers.remove(rec)
                if not observers:
                    self.observers.pop(rec["tid"], None)
            attachments = self.sid_attachments.get(sid, [])
            if rec in attachments:
                attachments.remove(rec)
            ids = self.sid_terminals.get(sid)
            if ids:
                ids.discard(rec["tid"])
                if not ids:
                    self.sid_terminals.pop(sid, None)
            rec["grace"] = True
            rec["grace_sid"] = sid
            rec["sid"] = None
            timer = Timer(self.grace_seconds, self._grace_expire, args=(rec,))
            timer.daemon = True
            rec["grace_timer"] = timer
            self.graces[(rec["tid"], rec["cid"])] = rec
        timer.start()
        return True

    def _grace_expire(self, rec):
        with self.lock:
            key = (rec["tid"], rec["cid"])
            if self.graces.get(key) is not rec:
                return
            self.graces.pop(key, None)
            if rec.get("closed"):
                return
            self._close_locked(rec, notify=False, announce=False)

    def _writer(self, data, cols_rows=False):
        tid, cid = self._validate(data)
        with self.lock:
            rec = self.attachments.get(tid)
            has_attachments = rec is not None or bool(self.observers.get(tid))
        if not rec or rec.get("cid") != cid or rec.get("closed"):
            if has_attachments:
                raise TerminalError("TAKEOVER_REQUIRED", "当前连接只读", 409)
            raise TerminalError("SESSION_GONE", "附件已断开", 409)
        now = time.monotonic()
        if now - rec.get("auth_at", 0) > 15:
            actor, _info = authorize(rec["row"]["pod"])
            if rec["row"]["scope"] != "shared" and rec["row"]["owner"] != actor["username"]:
                raise TerminalError("FORBIDDEN", "无权访问个人终端", 403)
            rec["auth_at"] = now
        if cols_rows:
            return rec, (dimension(data.get("cols"), 2, 500, 80),
                         dimension(data.get("rows"), 2, 300, 24))
        return rec

    def _drain_scroll(self, rec, delta):
        """Coalesce wheel bursts into sequential tmux scroll execs."""
        lock = rec.get("scroll_lock")
        if lock is None:
            lock = Lock()
            rec["scroll_lock"] = lock
        while True:
            if not lock.acquire(blocking=False):
                with self.lock:
                    rec["scroll_pending"] = max(-600, min(600, rec.get("scroll_pending", 0) + delta))
                return
            try:
                while delta:
                    step = max(-200, min(200, delta))
                    direction = "up" if step > 0 else "down"
                    self.backend.scroll(rec["row"]["pod"], rec["row"], abs(step), direction)
                    delta -= step
                    with self.lock:
                        extra = rec.get("scroll_pending", 0)
                        rec["scroll_pending"] = 0
                    delta = max(-600, min(600, delta + extra))
            finally:
                lock.release()
            with self.lock:
                extra = rec.get("scroll_pending", 0)
                rec["scroll_pending"] = 0
            if not extra:
                return
            delta = max(-600, min(600, extra))

    def scroll(self, data):
        """Scroll tmux history for an authorized writer or observer.

        Unlike terminal_input this deliberately does not require the writer
        lease: a read-only viewer must be able to navigate copy-mode without
        taking over the shared terminal or typing into its application.
        """
        tid = cid = ""
        try:
            if not self._throttle("terminal_scroll"):
                raise TerminalError("RATE_LIMITED", "滚动过于频繁", 429)
            tid, cid = self._validate(data)
            if self._delegate("scroll", data):
                return
            with self.lock:
                candidates = [self.attachments.get(tid), *self.observers.get(tid, [])]
                rec = next((item for item in candidates if item and not item["closed"]
                            and item["sid"] == self._sid() and item["cid"] == cid), None)
                if rec is None:
                    raise TerminalError("SESSION_GONE", "附件已断开", 409)
            now = time.monotonic()
            if now - rec.get("auth_at", 0) > 15:
                self._authorize_terminal(rec["row"])
                rec["auth_at"] = now
            try:
                lines = int(data.get("lines", 1))
            except (TypeError, ValueError):
                lines = 1
            direction = data.get("direction")
            if direction not in {"up", "down"}:
                raise TerminalError("BAD_SCROLL", "滚动方向无效", 400)
            lines = max(1, min(200, lines))
            self._drain_scroll(rec, lines if direction == "up" else -lines)
        except TerminalError as exc:
            self._error(exc, tid, cid)
        except Exception:
            log.exception("terminal scroll failed")
            self._error(TerminalError("SCROLL_FAILED", "滚动失败", 502), tid, cid)

    def input(self, data):
        tid = cid = ""
        rec = None
        try:
            if not self._throttle("input"):
                raise TerminalError("RATE_LIMITED", "输入过于频繁", 429)
            tid, cid = self._validate(data)
            if self._delegate("input", data):
                return
            rec = self._writer(data)
            value = data.get("data")
            if not isinstance(value, str):
                raise TerminalError("BAD_INPUT", "输入必须是字符串")
            raw = value.encode("utf-8", "replace")
            if len(raw) > INPUT_MAX:
                raise TerminalError("BAD_INPUT", "输入包过大", 413)
            with self.lock:
                if rec["closed"]:
                    raise TerminalError("TAKEOVER_REQUIRED", "当前连接只读", 409)
                fd = rec.get("master")
                generation = rec.get("generation", 0)
            if fd is None:
                raise OSError("transport reconnecting")
            io_lock = rec.get("io_lock") or self.lock
            view = memoryview(raw)
            total = 0
            with io_lock:
                if rec["closed"] or rec.get("generation") != generation:
                    if self.attachments.get(tid) is not rec:
                        raise TerminalError("TAKEOVER_REQUIRED", "当前连接只读", 409)
                    raise TerminalError("SESSION_GONE", "附件已断开", 409)
                while total < len(view):
                    total += os.write(fd, view[total:])
            log.debug("terminal_input tid=%s bytes=%d", tid, total)
        except TerminalError as exc:
            self._error(exc, tid, cid)
        except (OSError, ValueError):
            if rec is not None and not rec["closed"]:
                generation = rec.get("generation", 0)
                if self._current(rec, generation):
                    self._close_transport(rec)
                    self._retry_transport(rec, generation)

    def _drain_resize(self, rec):
        """Apply only the newest pending window size to tmux."""
        lock = rec.get("resize_lock")
        if lock is None:
            lock = Lock()
            rec["resize_lock"] = lock
        while True:
            if not lock.acquire(blocking=False):
                return
            try:
                while True:
                    with self.lock:
                        size = rec.pop("pending_size", None)
                    if size is None:
                        break
                    if rec["closed"]:
                        return
                    if rec.get("size") == size:
                        continue
                    self.backend.resize(rec["row"]["pod"], rec["row"], size[0], size[1])
                    rec["size"] = size
            finally:
                lock.release()
            with self.lock:
                pending = rec.get("pending_size")
            if not pending:
                return

    def resize(self, data):
        tid = cid = ""
        try:
            if not self._throttle("resize"):
                raise TerminalError("RATE_LIMITED", "操作过于频繁", 429)
            tid, cid = self._validate(data)
            if self._delegate("resize", data):
                return
            with self.lock:
                rec = self.attachments.get(tid)
                if rec and rec["sid"] == self._sid() and rec["cid"] == cid:
                    read_only = False
                else:
                    rec = next((r for r in self.observers.get(tid, [])
                                if r["sid"] == self._sid() and r["cid"] == cid and not r["closed"]), None)
                    read_only = True
                if not rec:
                    raise TerminalError("SESSION_GONE", "附件已断开", 409)
                master = rec.get("master")
                if master is None or rec["closed"]:
                    raise TerminalError("SESSION_GONE", "附件重连中", 409)
                cols = dimension(data.get("cols"), 2, 500, 80)
                rows = dimension(data.get("rows"), 2, 300, 24)
                rec["cols"], rec["rows"] = cols, rows
                if not read_only:
                    rec["pending_size"] = (cols, rows)
            self.winsize(master, cols, rows)
            if not read_only:
                self._drain_resize(rec)
        except TerminalError as exc:
            self._error(exc, tid, cid)
        except Exception:
            self._error(TerminalError("ATTACH_FAILED", "调整尺寸失败", 502), tid, cid)

    def detach(self, data):
        tid = cid = ""
        closed = None
        try:
            tid, cid = self._validate(data)
            if self._delegate("detach", data):
                return
            with self.lock:
                rec = self.attachments.get(tid)
                if not rec or rec["sid"] != self._sid() or rec["cid"] != cid:
                    rec = next((r for r in self.observers.get(tid, [])
                                if r["sid"] == self._sid() and r["cid"] == cid), None)
                if rec and not rec.get("closed") and rec.get("sid") == self._sid():
                    self._close_locked(rec, notify=False)
                    closed = rec
            if closed:
                audit.record("terminal_detach", detail=self._detail("detach", tid, cid, row=closed["row"]))
        except TerminalError as exc:
            self._error(exc, tid, cid)

    def disconnect(self, reason=None):
        sid = self._sid()
        if terminal_broker.multi_worker_enabled():
            tid = terminal_broker.connection_terminal_id(sid)
            terminal_broker.publish_session_disconnect(sid, reason, terminal_id=tid)
        grace = reason in GRACE_REASONS
        with self.lock:
            for key in list(self.rates):
                if key[0] == sid:
                    self.rates.pop(key, None)
            recs = list(self.sid_attachments.pop(sid, set()))
            self.sid_terminals.pop(sid, None)
        for rec in recs:
            with self.lock:
                # A same-CID reconnect may have moved this record to a new
                # socket between popping the list and closing it; never close
                # an attachment that now belongs to another connection.
                if rec.get("closed") or rec.get("sid") != sid:
                    continue
            if grace and self._enter_grace(rec, sid):
                audit.record("terminal_grace",
                             detail=self._detail("disconnect", rec["tid"], rec["cid"], result="grace", row=rec["row"]))
                continue
            self._close(rec)
            audit.record("terminal_detach", detail=self._detail("disconnect", rec["tid"], rec["cid"], row=rec["row"]))
        with self.send_guard:
            self.send_locks.pop(sid, None)
        terminal_broker.unregister_connection(sid)

    def _current(self, rec, generation):
        if rec["closed"] or rec.get("generation") != generation:
            return False
        if rec.get("grace"):
            return self.graces.get((rec["tid"], rec["cid"])) is rec
        if rec["read_only"]:
            return any(r is rec for r in self.observers.get(rec["tid"], []))
        # The single realtime worker's in-memory map is authoritative; the DB
        # lease is renewed periodically by the reader for cross-process visibility.
        return self.attachments.get(rec["tid"]) is rec

    def _remember_output(self, rec, seq, chunk):
        outbuf = rec.get("outbuf")
        if outbuf is None:
            outbuf = deque()
            rec["outbuf"] = outbuf
        outbuf.append((seq, chunk))
        rec["outbuf_bytes"] = rec.get("outbuf_bytes", 0) + len(chunk)
        while rec["outbuf_bytes"] > OUTPUT_BUFFER_BYTES and len(outbuf) > 1:
            _old_seq, old = outbuf.popleft()
            rec["outbuf_bytes"] -= len(old)

    def _emit_output_locked(self, rec, generation, chunk):
        """Emit and retain one output frame; caller holds rec['io_lock']."""
        if rec["closed"] or rec.get("generation") != generation:
            return True
        rec["seq"] += 1
        seq = rec["seq"]
        self._remember_output(rec, seq, chunk)
        sid = rec.get("sid")
        if sid is None:
            return True
        return self._safe_send(sid, "terminal_output",
                               {"terminal_id": rec["tid"], "seq": seq, "data": chunk})

    def _emit_output(self, rec, generation, chunk):
        with rec["io_lock"]:
            return self._emit_output_locked(rec, generation, chunk)

    def _reader(self, rec, generation=None):
        """Return True only when a transport failure is retryable."""
        if generation is None:
            generation = rec.get("generation", 0)
        renewed_at = time.monotonic()
        io_lock = rec.get("io_lock") or self.lock
        try:
            while not rec["closed"] and rec.get("generation") == generation:
                now = time.monotonic()
                if now - renewed_at >= 10 and not rec["read_only"]:
                    try:
                        if self.registry.renew(rec["tid"], rec["cid"], lease=30,
                                               attachment_epoch=rec.get("attachment_epoch")) is False:
                            log.warning("terminal lease lost tid=%s cid=%s", rec["tid"], rec["cid"])
                            self._close(rec)
                            return False
                    except Exception:
                        log.warning("terminal lease renew failed tid=%s", rec["tid"], exc_info=True)
                    renewed_at = now
                    terminal_broker.renew_pty_owner(rec["tid"])
                    terminal_broker.touch_connection(rec.get("sid"), rec["tid"])
                master = rec.get("master")
                if master is None:
                    return not rec["closed"] and rec.get("generation") == generation
                if not select.select([master], [], [], 1)[0]:
                    continue
                # Re-validate and read under the record's I/O lock: a concurrent
                # transport replacement must never close/reuse the fd underneath
                # os.read or hand None to the syscall.
                with io_lock:
                    if rec["closed"] or rec.get("generation") != generation or rec.get("master") != master:
                        return True
                    data = os.read(master, 65536)
                    decoder = rec["decoder"]
                    binary = bool(rec.get("binary_output"))
                    if not data and not binary:
                        tail = decoder.decode(b"", final=True)
                    else:
                        tail = ""
                if not data:
                    if binary:
                        with io_lock:
                            if rec["closed"] or rec.get("generation") != generation:
                                return True
                            carry = rec.get("out_carry") or b""
                            rec["out_carry"] = b""
                            if carry and not self._emit_output_locked(rec, generation, carry):
                                return False
                        return True
                    if tail and not rec["closed"]:
                        if not self._emit_output(rec, generation, tail):
                            return False
                    return True
                if binary:
                    with io_lock:
                        if rec["closed"] or rec.get("generation") != generation:
                            return True
                        combined = (rec.get("out_carry") or b"") + data
                        safe, carry = utf8_complete_prefix(combined)
                        rec["out_carry"] = carry
                        if not safe:
                            continue
                        if not self._emit_output_locked(rec, generation, safe):
                            return False
                    continue
                text = decoder.decode(data, final=False)
                if not text:
                    continue
                if not self._emit_output(rec, generation, text):
                    return False
        except OSError:
            log.debug("attachment reader OSError", exc_info=True)
        except Exception:
            log.warning("attachment reader failed", exc_info=True)
        return not rec["closed"] and generation == rec.get("generation")

    def _read_and_supervise(self, rec, generation):
        retryable = self._reader(rec, generation)
        with self.lock:
            active = self._current(rec, generation)
            in_grace = bool(rec.get("grace"))
        if active and retryable:
            if in_grace:
                # No browser is attached during grace; don't start a background
                # transport replacement under a dead sid.
                self._close(rec)
            else:
                self._close_transport(rec)
                self._retry_transport(rec, generation)
        elif active:
            self._close(rec)

    def _close_transport(self, rec):
        io_lock = rec.get("io_lock")
        if io_lock is not None:
            io_lock.acquire()
        try:
            master = rec.get("master")
            rec["master"] = None
            proc = rec.get("proc")
        finally:
            if io_lock is not None:
                io_lock.release()
        if master is not None:
            try:
                os.close(master)
            except (OSError, KeyError, TypeError):
                pass
        try:
            if proc is not None:
                proc.kill()  # kubectl/SSH attachment only; never tmux
        except Exception:
            pass

    def _retry_transport(self, rec, generation):
        with self.lock:
            if (rec["closed"] or rec.get("grace") or not self._current(rec, generation)
                    or rec.get("retry_pending")):
                return
            rec["retry_pending"] = True
        delay = transport_retry_delay(rec.get("retry_attempt", 0))
        self._safe_send(rec["sid"], "terminal_status",
                        {"terminal_id": rec["tid"], "status": "reconnecting",
                         "attempt": rec.get("retry_attempt", 0), "retry_ms": int(delay * 1000),
                         "reason": "transport"})
        rec["retry_attempt"] = rec.get("retry_attempt", 0) + 1
        cancel = rec["cancel"]
        if cancel.wait(delay):
            return
        rec["retry_pending"] = False
        Thread(target=self._transport_loop, args=(rec, generation), daemon=True).start()

    def _transport_loop(self, rec, generation):
        """Replace only SSH/kubectl transport; tmux and logical identity stay."""
        with self.lock:
            rec["retry_pending"] = False
        while self._current(rec, generation) and not rec.get("grace"):
            if not rec["read_only"]:
                try:
                    if self.registry.renew(rec["tid"], rec["cid"], lease=30,
                                           attachment_epoch=rec.get("attachment_epoch")) is False:
                        self._close(rec)
                        return
                except Exception:
                    log.warning("terminal lease renew failed tid=%s", rec["tid"], exc_info=True)
            if rec.get("stable_since") and time.monotonic() - rec["stable_since"] >= 30:
                rec["retry_attempt"] = 0
            master = proc = None
            try:
                row = self.registry.get(rec["tid"])
                # Background thread: no Flask context, so re-verify with the
                # actor captured at attach instead of resolving the user.
                self._authorize_terminal(row, actor=rec.get("actor"))
                if row["archived_at"] or row.get("lost"):
                    raise TerminalError("SESSION_GONE", "终端已结束", 409)
                if self.backend.pod_uid(row["pod"]) != row["pod_uid"]:
                    self.registry.update(rec["tid"], lost=1)
                    raise TerminalError("SESSION_GONE", "Pod 已重建，原终端丢失", 409)
                snapshot = self.backend.snapshot(row["pod"], row)
                if row.get("restore_state") == "restored" and self.snapshots:
                    saved = self.snapshots.load(row["id"], None)
                    if saved:
                        snapshot = saved[0]
                with self.lock:
                    token = rec.get("token") or secrets.token_hex(8)
                    rec["token"] = token
                    keep_tokens = self._keep_tokens(rec["tid"], exclude=rec, cid=rec["cid"])
                master, proc = self.backend.attach(
                    row["pod"], row, rec["cols"], rec["rows"], self.child_setup,
                    token=token, keep_tokens=keep_tokens)
                if not rec["read_only"]:
                    try:
                        self.registry.renew(rec["tid"], rec["cid"], lease=30,
                                            attachment_epoch=rec.get("attachment_epoch"))
                    except Exception:
                        log.warning("terminal lease renew failed tid=%s", rec["tid"], exc_info=True)
                with self.lock:
                    if not self._current(rec, generation):
                        try:
                            os.close(master)
                        except OSError:
                            pass
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        return
                    rec.update(master=master, proc=proc, row=row,
                               decoder=codecs.getincrementaldecoder("utf-8")("replace"),
                               out_carry=b"",
                               generation=generation + 1, connected_at=time.monotonic(),
                               size=(rec.get("cols", 80), rec.get("rows", 24)))
                    generation += 1
                    rec["thread"] = Thread(target=self._read_and_supervise, args=(rec, generation), daemon=True)
                with self.lock:
                    if not self._current(rec, generation):
                        if rec.get("generation") == generation:
                            self._close_transport(rec)
                        return
                    if not self._safe_send(rec["sid"], "terminal_attached",
                                           {"terminal_id": rec["tid"], "connection_id": rec["cid"],
                                            "cols": rec["cols"], "rows": rec["rows"], "snapshot": snapshot,
                                            "snapshot_seq": rec["seq"], "read_only": rec["read_only"],
                                            "history_may_be_incomplete": True, "resynced": True,
                                            "restored": row.get("restore_state") == "restored",
                                            "restore_state": row.get("restore_state", "unknown"),
                                            "processes_preserved": False}):
                        self._close(rec)
                        return
                    rec["stable_since"] = time.monotonic()
                    rec["thread"].start()
                    return
            except TerminalError as exc:
                self._safe_send(rec["sid"], "terminal_error",
                                {"code": exc.code, "error": exc.message,
                                 "terminal_id": rec["tid"], "connection_id": rec["cid"]})
                self._close(rec)
                return
            except Exception:
                log.warning("terminal transport replacement failed", exc_info=True)
                if master is not None:
                    try:
                        os.close(master)
                    except OSError:
                        pass
                if proc:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with self.lock:
                    if not self._current(rec, generation):
                        return
                    cancel = rec["cancel"]
                if cancel.wait(transport_retry_delay(rec.get("retry_attempt", 0))):
                    return
                rec["retry_attempt"] = rec.get("retry_attempt", 0) + 1
                self._safe_send(rec["sid"], "terminal_status",
                                {"terminal_id": rec["tid"], "status": "reconnecting",
                                 "attempt": rec["retry_attempt"], "reason": "transport"})

    def _close(self, rec):
        with self.lock:
            if rec["closed"]:
                return
            self._close_locked(rec, notify=False)

    def _close_locked(self, rec, notify, announce=True):
        rec["closed"] = True
        rec["alive"] = False
        rec["grace"] = False
        timer = rec.pop("grace_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if self.graces.get((rec["tid"], rec["cid"])) is rec:
            self.graces.pop((rec["tid"], rec["cid"]), None)
        if rec.get("cancel"):
            rec["cancel"].set()
        self._close_transport(rec)
        if not rec["read_only"]:
            try:
                self.registry.release(rec["tid"], rec["cid"],
                                      attachment_epoch=rec.get("attachment_epoch"))
            except Exception:
                log.warning("failed to release terminal lease", exc_info=True)
            if self.attachments.get(rec["tid"]) is rec:
                self.attachments.pop(rec["tid"], None)
                terminal_broker.release_pty_owner(rec["tid"])
        else:
            observers = self.observers.get(rec["tid"], [])
            if rec in observers:
                observers.remove(rec)
            if not observers:
                self.observers.pop(rec["tid"], None)
        sid = rec.get("sid")
        if sid is not None:
            attachments = self.sid_attachments.get(sid, [])
            if rec in attachments:
                attachments.remove(rec)
            ids = self.sid_terminals.get(sid)
            if ids:
                ids.discard(rec["tid"])
                if not ids:
                    self.sid_terminals.pop(sid, None)
        if announce and sid is not None:
            if notify:
                self._safe_send(rec["sid"], "terminal_status",
                                {"terminal_id": rec["tid"], "status": "readonly",
                                 "reason": "takeover", "code": "TAKEOVER_REQUIRED"})
            self._safe_send(rec["sid"], "terminal_status",
                            {"terminal_id": rec["tid"], "status": "detached",
                             "reason": "takeover" if notify else "disconnect"})
        if (announce and not notify and self.snapshots
                and not self.attachments.get(rec["tid"])
                and not self.observers.get(rec["tid"])):
            row = self.registry.get(rec["tid"])
            if not row.get("archived_at"):
                Thread(target=self.snapshots.save, args=(row, True), daemon=True).start()
