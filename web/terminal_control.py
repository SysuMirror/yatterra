"""Cross-realtime control plane for persistent terminal leases.

When multiple ``yatterra-realtime`` replicas share one MySQL terminal registry,
``attachment_epoch`` fences stale writers and Redis pub/sub tells every replica
to drop kubectl transports that lost the lease.
"""
import logging
import os
import socket
import time

import kvcache

log = logging.getLogger("terminal.control")

CHANNEL = "terminal:control"
_BROKER_PREFIX = "terminal:broker:"


def realtime_instance_id():
    """Stable per-process identity for broker hints and logs."""
    explicit = os.environ.get("YATTERRA_REALTIME_INSTANCE", "").strip()
    if explicit:
        return explicit
    return "%s:%d" % (socket.gethostname(), os.getpid())


def _control_enabled():
    return os.environ.get("YATTERRA_TERMINAL_CONTROL_CHANNEL", "1").lower() in {
        "1", "true", "yes", "on"}


def publish_lease_revoked(terminal_id, attachment_epoch, connection_id, reason="takeover"):
    if not _control_enabled():
        return False
    payload = {
        "action": "lease_revoked",
        "terminal_id": terminal_id,
        "attachment_epoch": int(attachment_epoch or 0),
        "connection_id": connection_id,
        "reason": reason,
        "source": realtime_instance_id(),
        "at": time.time(),
    }
    ok = kvcache.publish(CHANNEL, payload)
    if ok:
        log.debug("terminal lease revoked broadcast tid=%s epoch=%s", terminal_id, attachment_epoch)
    return ok


def register_broker(terminal_id, attachment_epoch, lease_seconds=30):
    """Hint which realtime instance owns the live kubectl transport."""
    ttl = max(30, int(lease_seconds) + 30)
    kvcache.set(_BROKER_PREFIX + terminal_id, {
        "instance": realtime_instance_id(),
        "attachment_epoch": int(attachment_epoch or 0),
    }, ttl=ttl)


def broker_hint(terminal_id):
    return kvcache.get(_BROKER_PREFIX + terminal_id)


def wrong_node_hint(terminal_id):
    """If another realtime instance owns the kubectl broker, return its hint."""
    hint = broker_hint(terminal_id)
    if not hint or not isinstance(hint, dict):
        return None
    owner = hint.get("instance")
    if not owner or owner == realtime_instance_id():
        return None
    return hint


def publish_handoff_request(terminal_id, connection_id, attachment_epoch=0):
    if not _control_enabled():
        return False
    payload = {
        "action": "handoff_request",
        "terminal_id": terminal_id,
        "connection_id": connection_id,
        "attachment_epoch": int(attachment_epoch or 0),
        "target": realtime_instance_id(),
        "at": time.time(),
    }
    return kvcache.publish(CHANNEL, payload)


def start_listener(handler, stop_event=None):
    if not _control_enabled():
        return None
    return kvcache.subscribe(CHANNEL, handler, stop_event=stop_event, name="terminal-control")