"""Socket.IO control channel for persistent tmux terminals.

Disconnect/detach closes only the kubectl attachment; tmux keeps running.
Leases and attachments are guarded per-terminal so takeover is atomic in this
single-worker deployment.  Every input checks the current writer lease.
"""
import codecs
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
import select
from threading import RLock, Thread
import time

import audit
from flask import request
from terminal_registry import TerminalError, authorize, ID_RE

log = logging.getLogger("terminal")
INPUT_MAX = 64 * 1024
CONNECTION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def dimension(value, low, high, default):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


class TerminalSocket:
    def __init__(self, socketio, registry, backend, winsize, child_setup,
                 rate_limit=200):
        self.socketio = socketio
        self.registry = registry
        self.backend = backend
        self.winsize = winsize
        self.child_setup = child_setup
        self.rate_limit = rate_limit
        self.attachments = {}  # terminal id -> writer attachment
        self.observers = {}  # terminal id -> read-only attachments
        self.sid_attachments = {}  # sid -> set(attachment records)
        self.sid_terminals = {}  # sid -> set(ids), retained for compatibility
        self.lock = RLock()
        self.rates = {}  # (sid,event) -> [second,count]

    def register(self):
        self.socketio.on_event("terminal_attach", self.attach)
        self.socketio.on_event("terminal_input", self.input)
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

    def attach(self, data):
        started = time.monotonic()
        tid = cid = ""
        rec = None
        try:
            if not self._throttle("attach"):
                raise TerminalError("RATE_LIMITED", "操作过于频繁", 429)
            tid, cid = self._validate(data)
            row = self.registry.get(tid)
            self._authorize_terminal(row)
            if row["archived_at"]:
                raise TerminalError("SESSION_GONE", "终端已结束", 409)
            cols = dimension(data.get("cols"), 2, 500, 80)
            rows = dimension(data.get("rows"), 2, 300, 24)
            take_over = data.get("take_over") is True
            with self.lock:
                live = self.attachments.get(tid)
                # A second browser becomes a read-only observer. Only an
                # explicit takeover may evict the current writer.
                read_only = bool(live and live["cid"] != cid and not take_over)
                for old in [live, *self.observers.get(tid, [])]:
                    if old and (old["cid"] == cid or (not read_only and old is live)):
                        self._close_locked(old, notify=not read_only and old is live and old["cid"] != cid)
                if not read_only:
                    self.registry.claim(tid, cid, take_over=take_over)
                # UID validation and screen capture are independent reads. Run
                # them together so a remote Pod costs one network latency, not
                # two sequential ones. The UID is still checked before attach.
                with ThreadPoolExecutor(max_workers=2) as pool:
                    uid_future = pool.submit(self.backend.pod_uid, row["pod"])
                    snapshot_future = pool.submit(self.backend.snapshot, row["pod"], row)
                    uid = uid_future.result()
                    snapshot = snapshot_future.result()
                if uid != row["pod_uid"]:
                    self.registry.update(tid, lost=1)
                    raise TerminalError("SESSION_GONE", "Pod 已重建，原终端丢失", 409)
                master, proc = self.backend.attach(row["pod"], row, cols, rows, self.child_setup)
                rec = {"tid": tid, "cid": cid, "sid": request.sid, "row": row,
                       "master": master, "proc": proc, "seq": 0, "closed": False,
                       "thread": None, "alive": True, "read_only": read_only,
                       "decoder": codecs.getincrementaldecoder("utf-8")("replace")}
                if read_only:
                    self.observers.setdefault(tid, []).append(rec)
                else:
                    self.attachments[tid] = rec
                self.sid_attachments.setdefault(request.sid, []).append(rec)
                self.sid_terminals.setdefault(request.sid, set()).add(tid)
                if not read_only:
                    self.registry.update(tid, last_attached_at=time.time())
                thread = Thread(target=self._reader, args=(rec,), daemon=True)
                rec["thread"] = thread
            try:
                import quarantine
                quarantine_info = quarantine.member_status(row["pod"])
            except Exception:
                quarantine_info = {"quarantined": False, "status": "none"}
            self._safe_send(request.sid, "terminal_attached",
                            {"terminal_id": tid, "connection_id": cid, "cols": cols, "rows": rows,
                             "snapshot": snapshot, "snapshot_seq": 0, "read_only": read_only,
                             "writer": live["cid"] if read_only else None,
                             "quarantine": quarantine_info,
                             "history_may_be_incomplete": True})
            # Start the reader only after the snapshot event: clients can rely
            # on seq=0 snapshot preceding every incremental output packet.
            thread.start()
            audit.record("terminal_takeover" if take_over else "terminal_attach",
                         detail=self._detail("attach", tid, cid, row=row))
            log.info("terminal_attach_complete tid=%s elapsed_ms=%d", tid,
                     int((time.monotonic() - started) * 1000))
        except TerminalError as exc:
            if rec:
                self._close(rec)
            else:
                if not rec or not rec["read_only"]:
                    self.registry.release(tid, cid)
            if exc.code == "BUSY":
                self._safe_send(request.sid, "terminal_busy", {"terminal_id": tid, "code": exc.code})
            self._error(exc, tid, cid)
        except Exception as exc:
            log.exception("terminal attach failed")
            if rec:
                self._close(rec)
            else:
                if not rec or not rec["read_only"]:
                    self.registry.release(tid, cid)
            self._error(TerminalError("ATTACH_FAILED", "附件连接失败", 502), tid, cid)

    def _writer(self, data, cols_rows=False):
        tid, cid = self._validate(data)
        row = self.registry.get(tid)
        self._authorize_terminal(row)
        if not self.registry.is_writer(tid, cid):
            raise TerminalError("TAKEOVER_REQUIRED", "当前连接只读", 409)
        with self.lock:
            rec = self.attachments.get(tid)
            if not rec or rec["cid"] != cid or rec["closed"]:
                raise TerminalError("SESSION_GONE", "附件已断开", 409)
        if cols_rows:
            return rec, (dimension(data.get("cols"), 2, 500, 80),
                         dimension(data.get("rows"), 2, 300, 24))
        return rec

    def input(self, data):
        tid = cid = ""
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
            if not self.registry.is_writer(tid, cid):
                raise TerminalError("TAKEOVER_REQUIRED", "当前连接只读", 409)
            with self.lock:
                if rec["closed"]:
                    raise TerminalError("SESSION_GONE", "附件已断开", 409)
                fd = rec["master"]
            # Nonblocking-ish bounded write; do not hold the registry lock on I/O.
            view = memoryview(raw)
            total = 0
            while total < len(view) and self.registry.is_writer(tid, cid):
                total += os.write(fd, view[total:])
            log.info("terminal_input tid=%s bytes=%d", tid, total)
        except TerminalError as exc:
            self._error(exc, tid, cid)
        except (OSError, ValueError):
            with self.lock:
                rec = self.attachments.get(tid)
            if rec:
                self._close(rec)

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
            cols, rows = dimension(data.get("cols"), 2, 500, 80), dimension(data.get("rows"), 2, 300, 24)
            if not read_only:
                self.backend.resize(rec["row"]["pod"], rec["row"], cols, rows)
            self.winsize(rec["master"], cols, rows)
        except TerminalError as exc:
            self._error(exc, tid, cid)
        except Exception:
            self._error(TerminalError("ATTACH_FAILED", "调整尺寸失败", 502), tid, cid)

    def detach(self, data):
        tid = cid = ""
        try:
            tid, cid = self._validate(data)
            with self.lock:
                rec = self.attachments.get(tid)
                if not rec or rec["sid"] != request.sid or rec["cid"] != cid:
                    rec = next((r for r in self.observers.get(tid, [])
                                if r["sid"] == request.sid and r["cid"] == cid), None)
            if rec:
                self._close(rec)
                audit.record("terminal_detach", detail=self._detail("detach", tid, cid, row=rec["row"]))
        except TerminalError as exc:
            self._error(exc, tid, cid)

    def disconnect(self, reason=None):
        with self.lock:
            for key in list(self.rates):
                if key[0] == request.sid:
                    self.rates.pop(key, None)
            recs = list(self.sid_attachments.pop(request.sid, set()))
            self.sid_terminals.pop(request.sid, None)
        for rec in recs:
            self._close(rec)
            audit.record("terminal_detach", detail=self._detail("disconnect", rec["tid"], rec["cid"], row=rec["row"]))

    def _reader(self, rec):
        # Socket emit does not need Flask context when to=sid is supplied.
        renewed_at = time.monotonic()
        try:
            while not rec["closed"]:
                now = time.monotonic()
                if now - renewed_at >= 10 and not rec["read_only"]:
                    # Keep the writer lease alive even while the pane is idle.
                    # Without this, input starts failing after the 30s lease.
                    self.registry.renew(rec["tid"], rec["cid"], lease=30)
                    if not self.registry.is_writer(rec["tid"], rec["cid"]):
                        break
                    renewed_at = now
                if not select.select([rec["master"]], [], [], 1)[0]:
                    continue
                data = os.read(rec["master"], 4096)
                if not data:
                    tail = rec["decoder"].decode(b"", final=True)
                    if tail and not rec["closed"]:
                        rec["seq"] += 1
                        self._safe_send(rec["sid"], "terminal_output",
                                        {"terminal_id": rec["tid"], "seq": rec["seq"], "data": tail})
                    break
                # PTY reads may split a multibyte character.  Keep decoder
                # state per attachment so CJK/emoji never become U+FFFD just
                # because a socket packet boundary fell inside the character.
                text = rec["decoder"].decode(data, final=False)
                if not text:
                    continue
                rec["seq"] += 1
                if not self._safe_send(rec["sid"], "terminal_output",
                                       {"terminal_id": rec["tid"], "seq": rec["seq"],
                                        "data": text}):
                    break
        except OSError:
            if not rec["closed"]:
                log.debug("attachment reader OSError", exc_info=True)
        except Exception:
            log.warning("attachment reader failed", exc_info=True)
        self._close(rec)

    def _close(self, rec):
        with self.lock:
            if rec["closed"]:
                return
            self._close_locked(rec, notify=False)

    def _close_locked(self, rec, notify):
        rec["closed"] = True
        rec["alive"] = False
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
        try:
            os.close(rec["master"])
        except OSError:
            pass
        try:
            rec["proc"].kill()  # kubectl attachment only; never kill tmux server
        except Exception:
            pass
        if notify:
            self._safe_send(rec["sid"], "terminal_status",
                            {"terminal_id": rec["tid"], "status": "readonly",
                             "reason": "takeover", "code": "TAKEOVER_REQUIRED"})
        self._safe_send(rec["sid"], "terminal_status",
                        {"terminal_id": rec["tid"], "status": "detached",
                         "reason": "takeover" if notify else "disconnect"})
