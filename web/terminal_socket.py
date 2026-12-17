"""Socket.IO control channel for persistent tmux terminals.

Disconnect/detach closes only the kubectl attachment; tmux keeps running.
Leases and attachments are guarded per-terminal so takeover is atomic in this
single-worker deployment.  Every input checks the current writer lease.
"""
import codecs
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import random
import re
import secrets
import select
from threading import Event, Lock, RLock, Thread
import time

import audit
from flask import request
from terminal_registry import TerminalError, authorize, ID_RE

log = logging.getLogger("terminal")
INPUT_MAX = 64 * 1024
CONNECTION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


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
                 rate_limit=200, recovery=None, snapshots=None):
        self.socketio = socketio
        self.registry = registry
        self.backend = backend
        self.winsize = winsize
        self.child_setup = child_setup
        self.rate_limit = rate_limit
        self.recovery = recovery
        self.snapshots = snapshots
        self.attachments = {}  # terminal id -> writer attachment
        self.observers = {}  # terminal id -> read-only attachments
        self.sid_attachments = {}  # sid -> set(attachment records)
        self.sid_terminals = {}  # sid -> set(ids), retained for compatibility
        self.lock = RLock()
        self.rates = {}  # (sid,event) -> [second,count]

    def register(self):
        self.socketio.on_event("terminal_attach", self.attach)
        self.socketio.on_event("terminal_input", self.input)
        self.socketio.on_event("terminal_scroll", self.scroll)
        self.socketio.on_event("terminal_resize", self.resize)
        self.socketio.on_event("terminal_detach", self.detach)
        self.socketio.on_event("disconnect", self.disconnect)

    def _throttle(self, event):
        now = time.monotonic()
        key = (request.sid, event)
        with self.lock:
            bucket = self.rates.get(key)
            if not bucket or now - bucket[0] >= 1:
                self.rates[key] = [now, 1]
                return True
            bucket[1] += 1
            return bucket[1] <= self.rate_limit

    def _send(self, sid, event, payload):
        # Never let a dead browser tear down the reader/session.
        self.socketio.emit(event, payload, to=sid, namespace="/")

    def _safe_send(self, sid, event, payload):
        try:
            self._send(sid, event, payload)
            return True
        except Exception:
            log.warning("terminal emit failed for sid=%s event=%s", sid, event, exc_info=True)
            return False

    def _error(self, exc, tid="", cid=""):
        self._safe_send(request.sid, "terminal_error",
                        {"code": exc.code, "error": exc.message, "terminal_id": tid, "connection_id": cid})
        audit.record("terminal_error", detail=self._detail("error", tid, cid, exc.code))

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

    def _authorize_terminal(self, row):
        actor, info = authorize(row["pod"])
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

    def attach(self, data):
        started = time.monotonic()
        tid = cid = ""
        rec = None
        preserved_record = False
        try:
            if not self._throttle("attach"):
                raise TerminalError("RATE_LIMITED", "操作过于频繁", 429)
            tid, cid = self._validate(data)
            take_over = data.get("take_over") is True
            if not take_over:
                with self.lock:
                    duplicate = next((r for r in [self.attachments.get(tid),
                                                  *self.observers.get(tid, [])]
                                      if r and r.get("cid") == cid
                                      and r.get("sid") == request.sid
                                      and not r.get("closed")
                                      and r.get("master") is not None), None)
                if duplicate is not None:
                    return
            row = self.registry.get(tid)
            self._authorize_terminal(row)
            if row["archived_at"]:
                raise TerminalError("SESSION_GONE", "终端已结束", 409)
            cols = dimension(data.get("cols"), 2, 500, 80)
            rows = dimension(data.get("rows"), 2, 300, 24)
            snapshot_meta = None
            live_capture = None
            if self.recovery:
                try:
                    row, snapshot_meta, live_capture = self.recovery.ensure(row, capture=True)
                except TerminalError as exc:
                    if exc.code in {"POD_NOT_RUNNING", "RESTORING"}:
                        self._safe_send(request.sid, "terminal_restore_status",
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
                for old in [live, *self.observers.get(tid, [])]:
                    if old and old is not existing and (old["cid"] == cid or (not read_only and old is live)):
                        notify = not read_only and old is live and old["cid"] != cid
                        # Replacing our own observer record during takeover
                        # must not tell this same socket it was disconnected.
                        announce = not (old["sid"] == request.sid and old["cid"] == cid)
                        self._close_locked(old, notify=notify, announce=announce)
                if preserve:
                    preserved_record = True
                    rec = existing
                    # Browser reconnect replaces only the transport; retain the
                    # logical record, lease, and output sequence watermark.
                    existing["closed"] = False
                    existing["alive"] = True
                    old_sid = existing["sid"]
                    existing["sid"] = request.sid
                    if old_sid != request.sid:
                        old_recs = self.sid_attachments.get(old_sid, [])
                        if existing in old_recs:
                            old_recs.remove(existing)
                        self.sid_attachments.setdefault(request.sid, []).append(existing)
                        old_ids = self.sid_terminals.get(old_sid)
                        if old_ids:
                            old_ids.discard(tid)
                            if not old_ids:
                                self.sid_terminals.pop(old_sid, None)
                        self.sid_terminals.setdefault(request.sid, set()).add(tid)
                    existing["generation"] = existing.get("generation", 0) + 1
                    existing["cancel"].set()
                    existing["retry_attempt"] = 0
                    existing["retry_pending"] = False
                    existing.setdefault("io_lock", RLock())
                    existing.setdefault("resize_lock", Lock())
                    existing.setdefault("scroll_lock", Lock())
                    existing.setdefault("scroll_pending", 0)
                    self._close_transport(existing)
                elif not read_only:
                    # Single-worker gateway: with no in-memory writer, any DB
                    # lease left behind by a previous process is stale.
                    self.registry.claim(tid, cid, take_over=take_over or live is None)
                token = existing.get("token") if preserve else secrets.token_hex(8)
                if preserve:
                    existing["token"] = token
                keep_tokens = self._keep_tokens(tid, exclude=existing if preserve else None, cid=cid)
                if self.recovery:
                    if live_capture is not None:
                        snapshot = live_capture.get("snapshot") or ""
                    else:
                        uid = row["pod_uid"]
                        snapshot = self.backend.snapshot(row["pod"], row)
                        if row.get("restore_state") == "restored" and self.snapshots:
                            saved = self.snapshots.load(row["id"], snapshot_meta)
                            if saved:
                                snapshot = saved[0]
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
                master, proc = self.backend.attach(
                    row["pod"], row, cols, rows, self.child_setup,
                    token=token, keep_tokens=keep_tokens)
                if preserve:
                    rec = existing
                    rec.update(master=master, proc=proc, row=row, closed=False, alive=True,
                               decoder=codecs.getincrementaldecoder("utf-8")("replace"))
                else:
                    rec = {"tid": tid, "cid": cid, "sid": request.sid, "row": row,
                           "master": master, "proc": proc, "seq": 0, "closed": False,
                           "thread": None, "alive": True, "read_only": read_only,
                           "token": token,
                           "io_lock": RLock(), "resize_lock": Lock(),
                           "scroll_lock": Lock(), "scroll_pending": 0,
                           "decoder": codecs.getincrementaldecoder("utf-8")("replace")}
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
                    self.sid_attachments.setdefault(request.sid, []).append(rec)
                    self.sid_terminals.setdefault(request.sid, set()).add(tid)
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
                attached_ok = self._safe_send(request.sid, "terminal_attached",
                                {"terminal_id": tid, "connection_id": cid, "cols": cols, "rows": rows,
                                 "snapshot": snapshot, "snapshot_seq": rec["seq"], "read_only": read_only,
                                 "writer": writer_cid,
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
                self._safe_send(request.sid, "terminal_busy", {"terminal_id": tid, "code": exc.code})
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
            with self.lock:
                candidates = [self.attachments.get(tid), *self.observers.get(tid, [])]
                rec = next((item for item in candidates if item and not item["closed"]
                            and item["sid"] == request.sid and item["cid"] == cid), None)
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
            with self.lock:
                rec = self.attachments.get(tid)
                if rec and rec["sid"] == request.sid and rec["cid"] == cid:
                    read_only = False
                else:
                    rec = next((r for r in self.observers.get(tid, [])
                                if r["sid"] == request.sid and r["cid"] == cid and not r["closed"]), None)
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
            with self.lock:
                rec = self.attachments.get(tid)
                if not rec or rec["sid"] != request.sid or rec["cid"] != cid:
                    rec = next((r for r in self.observers.get(tid, [])
                                if r["sid"] == request.sid and r["cid"] == cid), None)
                if rec and not rec.get("closed") and rec.get("sid") == request.sid:
                    self._close_locked(rec, notify=False)
                    closed = rec
            if closed:
                audit.record("terminal_detach", detail=self._detail("detach", tid, cid, row=closed["row"]))
        except TerminalError as exc:
            self._error(exc, tid, cid)

    def disconnect(self, reason=None):
        sid = request.sid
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
            self._close(rec)
            audit.record("terminal_detach", detail=self._detail("disconnect", rec["tid"], rec["cid"], row=rec["row"]))

    def _current(self, rec, generation):
        if rec["closed"] or rec.get("generation") != generation:
            return False
        if rec["read_only"]:
            return any(r is rec for r in self.observers.get(rec["tid"], []))
        # The single realtime worker's in-memory map is authoritative; the DB
        # lease is renewed periodically by the reader for cross-process visibility.
        return self.attachments.get(rec["tid"]) is rec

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
                        if self.registry.renew(rec["tid"], rec["cid"], lease=30) is False:
                            log.warning("terminal lease lost tid=%s cid=%s", rec["tid"], rec["cid"])
                            self._close(rec)
                            return False
                    except Exception:
                        log.warning("terminal lease renew failed tid=%s", rec["tid"], exc_info=True)
                    renewed_at = now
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
                if not data:
                    tail = decoder.decode(b"", final=True)
                    if tail and not rec["closed"]:
                        with io_lock:
                            if rec["closed"] or rec.get("generation") != generation:
                                return True
                            rec["seq"] += 1
                            ok = self._safe_send(rec["sid"], "terminal_output",
                                                 {"terminal_id": rec["tid"], "seq": rec["seq"], "data": tail})
                        if not ok:
                            return False
                    return True
                text = decoder.decode(data, final=False)
                if not text:
                    continue
                with io_lock:
                    if rec["closed"] or rec.get("generation") != generation:
                        return True
                    rec["seq"] += 1
                    if not self._safe_send(rec["sid"], "terminal_output",
                                           {"terminal_id": rec["tid"], "seq": rec["seq"], "data": text}):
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
        if active and retryable:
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
            if rec["closed"] or not self._current(rec, generation) or rec.get("retry_pending"):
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
        while self._current(rec, generation):
            if not rec["read_only"]:
                try:
                    if self.registry.renew(rec["tid"], rec["cid"], lease=30) is False:
                        self._close(rec)
                        return
                except Exception:
                    log.warning("terminal lease renew failed tid=%s", rec["tid"], exc_info=True)
            if rec.get("stable_since") and time.monotonic() - rec["stable_since"] >= 30:
                rec["retry_attempt"] = 0
            master = proc = None
            try:
                row = self.registry.get(rec["tid"])
                self._authorize_terminal(row)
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
                        self.registry.renew(rec["tid"], rec["cid"], lease=30)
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
        if rec.get("cancel"):
            rec["cancel"].set()
        self._close_transport(rec)
        if not rec["read_only"]:
            try:
                self.registry.release(rec["tid"], rec["cid"])
            except Exception:
                log.warning("failed to release terminal lease", exc_info=True)
            if self.attachments.get(rec["tid"]) is rec:
                self.attachments.pop(rec["tid"], None)
        else:
            observers = self.observers.get(rec["tid"], [])
            if rec in observers:
                observers.remove(rec)
            if not observers:
                self.observers.pop(rec["tid"], None)
        attachments = self.sid_attachments.get(rec["sid"], [])
        if rec in attachments:
            attachments.remove(rec)
        ids = self.sid_terminals.get(rec["sid"])
        if ids:
            ids.discard(rec["tid"])
            if not ids:
                self.sid_terminals.pop(rec["sid"], None)
        if announce:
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
