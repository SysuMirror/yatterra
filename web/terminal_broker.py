"""Per-terminal PTY ownership across gunicorn workers on one host.

With ``YATTERRA_GUNICORN_WORKERS>1`` (realtime) and Redis, one worker owns the
kubectl PTY; others delegate ``attach``/``input``/… via pub/sub.  Downlink
events use ``client_emit`` RPC to the worker that holds the browser session
(native WebSocket ``_ws_emit`` or Socket.IO sid).  ``disconnect`` is forwarded
to the PTY owner so grace/close runs even when the socket lived on another worker.
"""
import logging
import os
import secrets
import time

import kvcache

log = logging.getLogger("terminal.broker")

OWNER_PREFIX = "terminal:pty_owner:"
CONN_PREFIX = "terminal:conn:"
RPC_CHANNEL = "terminal:worker_rpc"
_OWNER_TTL = 60
_CONN_TTL = 3600


def multi_worker_enabled():
    if os.environ.get("YATTERRA_TERMINAL_MULTI_WORKER", "").lower() in {
            "0", "false", "no", "off"}:
        return False
    if os.environ.get("YATTERRA_TERMINAL_MULTI_WORKER", "").lower() in {
            "1", "true", "yes", "on"}:
        return True
    try:
        import runtime_config
        if runtime_config.get_role() != "realtime":
            return False
        return int(os.environ.get("YATTERRA_GUNICORN_WORKERS", "1")) > 1
    except Exception:
        return False


def worker_id():
    return os.environ.get("YATTERRA_WORKER_ID") or ("pid:%d" % os.getpid())


def machine_id():
    import socket
    explicit = os.environ.get("YATTERRA_REALTIME_INSTANCE", "").strip()
    return explicit or socket.gethostname()


def _owner_key(tid):
    return OWNER_PREFIX + tid


def _conn_key(sid):
    return CONN_PREFIX + sid


def pty_owner(tid):
    r = kvcache._get_redis()
    if not r:
        return None
    try:
        return r.get(kvcache._PREFIX + _owner_key(tid))
    except Exception:
        return None


def register_connection(sid, terminal_id=None):
    """Record which worker holds the browser session for *sid*."""
    if not sid or not multi_worker_enabled():
        return
    kvcache.set(_conn_key(sid), {
        "worker": worker_id(),
        "terminal_id": terminal_id or "",
    }, ttl=_CONN_TTL)


def renew_connection(sid, terminal_id=None):
    """Refresh conn mapping when this worker holds the browser socket."""
    if not sid or not multi_worker_enabled():
        return
    key = _conn_key(sid)
    cur = kvcache.get(key)
    if isinstance(cur, dict) and cur.get("worker") == worker_id():
        touch_connection(sid, terminal_id=terminal_id, current=cur)


def touch_connection(sid, terminal_id=None, current=None):
    """Extend ``terminal:conn`` TTL (any worker; used from PTY owner reader)."""
    if not sid or not multi_worker_enabled():
        return
    cur = current if isinstance(current, dict) else kvcache.get(_conn_key(sid))
    if not isinstance(cur, dict):
        return
    if terminal_id:
        cur = {**cur, "terminal_id": terminal_id}
    kvcache.set(_conn_key(sid), cur, ttl=_CONN_TTL)


def unregister_connection(sid):
    if not sid or not multi_worker_enabled():
        return
    r = kvcache._get_redis()
    if not r:
        return
    try:
        r.delete(kvcache._PREFIX + _conn_key(sid))
    except Exception:
        pass


def connection_worker(sid):
    if not multi_worker_enabled():
        return None
    reg = kvcache.get(_conn_key(sid))
    if isinstance(reg, dict):
        return reg.get("worker")
    return None


def connection_terminal_id(sid):
    reg = kvcache.get(_conn_key(sid))
    if isinstance(reg, dict):
        tid = reg.get("terminal_id")
        if isinstance(tid, str) and tid:
            return tid
    return None


def try_claim_pty(tid):
    if not multi_worker_enabled():
        return True
    r = kvcache._get_redis()
    if not r:
        log.warning("terminal multi-worker enabled but Redis unavailable; "
                    "PTY ownership not enforced")
        return True
    wid = worker_id()
    key = kvcache._PREFIX + _owner_key(tid)
    try:
        if r.set(key, wid, nx=True, ex=_OWNER_TTL):
            return True
        cur = r.get(key)
        if cur == wid:
            r.expire(key, _OWNER_TTL)
            return True
        return False
    except Exception:
        log.warning("pty claim failed tid=%s", tid, exc_info=True)
        return True


def renew_pty_owner(tid):
    if not multi_worker_enabled():
        return
    r = kvcache._get_redis()
    if not r:
        return
    key = kvcache._PREFIX + _owner_key(tid)
    wid = worker_id()
    try:
        if r.get(key) == wid:
            r.expire(key, _OWNER_TTL)
    except Exception:
        pass


def release_pty_owner(tid):
    if not multi_worker_enabled():
        return
    r = kvcache._get_redis()
    if not r:
        return
    key = kvcache._PREFIX + _owner_key(tid)
    wid = worker_id()
    try:
        if r.get(key) == wid:
            r.delete(key)
    except Exception:
        pass


def attachment_worker(tid):
    """Worker that should run ``disconnect`` / hold the live kubectl session."""
    owner = pty_owner(tid)
    if owner:
        return owner
    if not tid:
        return None
    try:
        import terminal_control
        hint = terminal_control.broker_hint(tid)
    except Exception:
        hint = None
    if isinstance(hint, dict):
        wid = hint.get("worker_id")
        if isinstance(wid, str) and wid:
            return wid
    return None


def should_delegate(tid):
    if not multi_worker_enabled():
        return False
    owner = attachment_worker(tid)
    return bool(owner and owner != worker_id())


def _publish_rpc_message(payload, retries=1):
    if kvcache.publish(RPC_CHANNEL, payload):
        return True
    for _ in range(max(0, int(retries))):
        time.sleep(0.05)
        if kvcache.publish(RPC_CHANNEL, payload):
            return True
    log.warning("terminal rpc publish failed op=%s target=%s sid=%s",
                payload.get("op"), payload.get("target_worker"), payload.get("sid"))
    return False


def publish_rpc(op, data, sid):
    tid = data.get("terminal_id") if isinstance(data, dict) else None
    if not tid:
        return False
    owner = attachment_worker(tid)
    if not owner or owner == worker_id():
        return False
    payload = {
        "op": op,
        "terminal_id": tid,
        "sid": sid,
        "data": data,
        "target_worker": owner,
        "source_worker": worker_id(),
        "request_id": secrets.token_hex(8),
        "at": time.time(),
    }
    return _publish_rpc_message(payload)


def publish_client_emit(sid, event, payload):
    """Route a server→client event to the worker that owns the browser socket."""
    if not sid or not event or not multi_worker_enabled():
        return False
    target = connection_worker(sid)
    if not target or target == worker_id():
        return False
    body = {
        "op": "client_emit",
        "sid": sid,
        "event": event,
        "data": {"payload": payload},
        "target_worker": target,
        "source_worker": worker_id(),
        "request_id": secrets.token_hex(8),
        "at": time.time(),
    }
    return _publish_rpc_message(body)


def publish_session_disconnect(sid, reason, terminal_id=None):
    """Ask the PTY owner to run ``disconnect`` for *sid* (grace/PTY teardown)."""
    if not sid or not multi_worker_enabled():
        return False
    tid = terminal_id or connection_terminal_id(sid)
    if not tid:
        return False
    owner = attachment_worker(tid)
    if not owner or owner == worker_id():
        return False
    body = {
        "op": "disconnect",
        "sid": sid,
        "reason": reason or "transport close",
        "terminal_id": tid,
        "target_worker": owner,
        "source_worker": worker_id(),
        "request_id": secrets.token_hex(8),
        "at": time.time(),
    }
    return _publish_rpc_message(body)


def start_rpc_listener(terminal_socket, stop_event=None):
    if not multi_worker_enabled():
        return None

    def on_message(msg):
        if not isinstance(msg, dict):
            return
        if msg.get("target_worker") != worker_id():
            return
        op = msg.get("op")
        sid = msg.get("sid")
        if not op or not sid:
            return
        if op == "client_emit":
            event = msg.get("event")
            data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
            payload = data.get("payload", data)
            try:
                terminal_socket._deliver_client_event(sid, event, payload)
            except Exception:
                log.warning("terminal client_emit failed sid=%s event=%s",
                            sid, event, exc_info=True)
            return
        if op == "disconnect":
            try:
                with terminal_socket.bind_sid(sid):
                    terminal_socket.disconnect(msg.get("reason") or "transport close")
            except Exception:
                log.warning("terminal disconnect rpc failed sid=%s", sid, exc_info=True)
            return
        data = msg.get("data")
        if not isinstance(data, dict):
            return
        handler = getattr(terminal_socket, op, None)
        if not callable(handler):
            return
        try:
            with terminal_socket.bind_sid(sid):
                handler(data)
        except Exception:
            log.warning("terminal rpc %s failed tid=%s", op,
                        data.get("terminal_id"), exc_info=True)

    return kvcache.subscribe(RPC_CHANNEL, on_message, stop_event=stop_event,
                             name="terminal-worker-rpc")


def socketio_message_queue_url():
    """Redis URL for Flask-SocketIO cross-worker emits (db 1 avoids kvcache keys)."""
    return kvcache.socketio_redis_url()