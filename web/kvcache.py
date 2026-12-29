#!/usr/bin/env python3
"""Redis-backed TTL cache for k3s/metrics data.

Provides a simple cache-aside pattern: get/set/get_or_compute.
Falls back gracefully if Redis is unavailable — callers just skip the
cache and compute directly, identical to pre-cache behavior.

Redis connection is lazy and auto-discovered:
  1. REDIS_HOST / REDIS_PORT / REDIS_PASSWORD env vars
  2. kubectl to find the Redis pod IP in the configured infra namespace
  3. <platform root>/db_creds.json for the password

All keys are prefixed with ``yt:`` to avoid colliding with Flask
session keys (``g<hash>:session:*``) already stored in the same Redis.
"""
import json
import logging
import os
import subprocess
import threading
import time

import siteconf

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Redis connection (lazy singleton)
# ---------------------------------------------------------------------------
_redis = None
_redis_lock = threading.Lock()
_PREFIX = "yt:"
_SENTINEL = object()  # internal marker for "tried and failed"
_retry_at = 0.0       # wall time before which a failed attempt is not retried
RETRY_S = 60          # re-attempt Redis after a failure (self-heal on restart)
_PROBE_TIMEOUT = 2.0  # fast TCP pre-flight so a dead endpoint can't stall callers


def _infra_ns():
    ns = getattr(siteconf, "INFRA_NS", "")
    return ns if isinstance(ns, str) and ns else "platform-infra"


def _redis_service_name():
    svc = getattr(siteconf, "REDIS_SERVICE", "")
    if isinstance(svc, str) and svc.strip():
        return svc.strip().split(".", 1)[0]
    return "redis"


def _tcp_reachable(host, port, timeout=_PROBE_TIMEOUT):
    """Cheap pre-flight: is anything listening on ``host:port`` right now?

    redis-py retries a dead endpoint *internally*, which can stall a caller for
    tens of seconds. We probe the socket ourselves with a short timeout first
    and only build the client when the connection actually succeeds.
    """
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _get_redis():
    """Return connected Redis instance, or None if unavailable.

    Thread-safe. A failure is not cached forever: ``_retry_at`` gates a cheap
    re-attempt (``RETRY_S``), so Redis coming back after a restart heals
    without a process restart.
    """
    global _redis, _retry_at
    if _redis is not None and _redis is not _SENTINEL:
        return _redis
    if _redis is _SENTINEL and time.time() < _retry_at:
        return None
    with _redis_lock:
        if _redis is not None and _redis is not _SENTINEL:
            return _redis
        if _redis is _SENTINEL and time.time() < _retry_at:
            return None
        _redis = None  # clear a stale sentinel so we re-attempt below
        try:
            import redis as _redis_mod

            host = os.environ.get("REDIS_HOST", "")
            port = int(os.environ.get("REDIS_PORT", "")
                       or getattr(siteconf, "REDIS_PORT", 6379))
            password = os.environ.get("REDIS_PASSWORD", "")

            # Auto-discover host via kubectl if not set
            if not host:
                try:
                    r = subprocess.run(
                        [
                            "kubectl", "-n", _infra_ns(), "get", "pod",
                            "-l", f"app={_redis_service_name()}",
                            "-o", "jsonpath={.items[0].status.podIP}",
                        ],
                        capture_output=True, text=True, timeout=5,
                    )
                    if r.returncode == 0 and r.stdout.strip():
                        host = r.stdout.strip()
                except Exception:
                    pass

            # Auto-discover password: try creds file, then k8s secret
            if not password:
                try:
                    with open(siteconf.path("db_creds.json")) as f:
                        creds = json.load(f)
                    password = creds.get("redis_password", "")
                except Exception:
                    pass
            if not password:
                try:
                    import base64 as _b64
                    r = subprocess.run(
                        [
                            "kubectl", "-n", _infra_ns(), "get", "secret",
                            "db-creds", "-o", "jsonpath={.data.REDIS_PASSWORD}",
                        ],
                        capture_output=True, text=True, timeout=5,
                    )
                    if r.returncode == 0 and r.stdout.strip():
                        password = _b64.b64decode(r.stdout.strip()).decode()
                except Exception:
                    pass

            if host and password and _tcp_reachable(host, port):
                _redis = _redis_mod.Redis(
                    host=host, port=port, password=password,
                    decode_responses=True,
                    socket_timeout=3,
                    socket_connect_timeout=3,
                )
                _redis.ping()
                log.info("kvcache: Redis connected %s:%d", host, port)
                return _redis
            else:
                log.warning(
                    "kvcache: Redis %s:%d unreachable (host/password ok=%s), "
                    "memory-only mode; retry in %ds",
                    host or "-", port, bool(host and password), RETRY_S)
                _redis = _SENTINEL
        except Exception as e:
            log.warning("kvcache: Redis unavailable, falling back to no-cache: %s", e)
            _redis = _SENTINEL
        _retry_at = time.time() + RETRY_S
    return None


def socketio_redis_url():
    """Build a ``redis://`` URL for Flask-SocketIO ``message_queue`` (if reachable)."""
    host = os.environ.get("REDIS_HOST", "")
    port = int(os.environ.get("REDIS_PORT", "") or getattr(siteconf, "REDIS_PORT", 6379))
    password = os.environ.get("REDIS_PASSWORD", "")
    if not host:
        try:
            r = subprocess.run(
                ["kubectl", "-n", _infra_ns(), "get", "pod",
                 "-l", f"app={_redis_service_name()}",
                 "-o", "jsonpath={.items[0].status.podIP}"],
                capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                host = r.stdout.strip()
        except Exception:
            pass
    if not password:
        try:
            with open(siteconf.path("db_creds.json")) as f:
                password = json.load(f).get("redis_password", "") or ""
        except Exception:
            pass
    if not (host and password and _tcp_reachable(host, port)):
        return None
    db = int(os.environ.get("YATTERRA_SOCKETIO_REDIS_DB", "1"))
    from urllib.parse import quote
    return "redis://:%s@%s:%d/%d" % (quote(password, safe=""), host, port, db)


def reset():
    """Force re-discovery of Redis (useful after connectivity changes)."""
    global _redis, _retry_at
    with _redis_lock:
        _redis = None
        _retry_at = 0.0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get(key, default=None):
    """Get a cached value by key. Returns parsed Python object or *default*."""
    r = _get_redis()
    if r:
        try:
            raw = r.get(_PREFIX + key)
            if raw is not None:
                return json.loads(raw)
        except Exception:
            pass
    return default


def set(key, value, ttl=10):
    """Store *value* under *key* with TTL in seconds. Returns True on success."""
    r = _get_redis()
    if r:
        try:
            r.setex(_PREFIX + key, ttl, json.dumps(value, ensure_ascii=False))
            return True
        except Exception:
            pass
    return False


def delete(key):
    """Remove a cached key."""
    r = _get_redis()
    if r:
        try:
            r.delete(_PREFIX + key)
        except Exception:
            pass


def drain_list(key):
    """Atomically drain a Redis list (LLEN + DEL); returns entry count.

    Event-notification trigger plumbing: MinIO RPUSHes object events to
    ``yt:minio-events`` (pod 直传等平台外写入); readers drain the list to
    detect them. Returns 0 when Redis is unavailable.
    """
    r = _get_redis()
    if r is None:
        return 0
    try:
        pipe = r.pipeline()
        pipe.llen(_PREFIX + key)
        pipe.delete(_PREFIX + key)
        n, _ = pipe.execute()
        return int(n or 0)
    except Exception:
        return 0


def get_or_compute(key, compute_fn, ttl=10):
    """Cache-aside: return cached value or compute, store, and return it.

    *compute_fn* is only called on cache miss. If it returns None the
    result is NOT cached (avoids caching empty/error results).
    """
    val = get(key)
    if val is not None:
        return val
    val = compute_fn()
    if val is not None:
        set(key, val, ttl)
    return val


def publish(channel, message):
    """Publish JSON *message* on a channel (prefix ``yt:`` applied). Best-effort."""
    r = _get_redis()
    if not r:
        return False
    try:
        r.publish(_PREFIX + channel, json.dumps(message, ensure_ascii=False))
        return True
    except Exception:
        return False


def subscribe(channel, handler, stop_event=None, name="kvcache-sub"):
    """Run *handler(payload_dict)* for each message until *stop_event* is set.

    Returns a started daemon thread, or None when Redis is unavailable.
  """
    import threading
    r = _get_redis()
    if not r:
        return None
    stop = stop_event or threading.Event()

    def run():
        pubsub = r.pubsub(ignore_subscribe_messages=True)
        try:
            pubsub.subscribe(_PREFIX + channel)
            while not stop.is_set():
                item = pubsub.get_message(timeout=1.0)
                if not item or item.get("type") != "message":
                    continue
                data = item.get("data")
                if isinstance(data, bytes):
                    data = data.decode("utf-8", "replace")
                try:
                    payload = json.loads(data)
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict):
                    try:
                        handler(payload)
                    except Exception:
                        log.warning("kvcache subscriber handler failed", exc_info=True)
        except Exception:
            log.warning("kvcache subscriber ended", exc_info=True)
        finally:
            try:
                pubsub.close()
            except Exception:
                pass

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread


def keys(pattern="*"):
    """List cached keys matching *pattern* (for debugging)."""
    r = _get_redis()
    if r:
        try:
            raw = r.keys(_PREFIX + pattern)
            return [k[len(_PREFIX):] for k in raw]
        except Exception:
            pass
    return []
