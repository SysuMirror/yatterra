#!/usr/bin/python3
"""Scheduler-role entrypoint with a PostgreSQL singleton lease.

Standby processes wait without starting any background thread.  The winner
starts the legacy scheduler services and renews its lease; losing the lease is
fatal so systemd restarts this process as a clean standby.  Legacy/dev setups
without a configured control DB may opt out explicitly with
YATTERRA_SCHEDULER_LEASE=0.
"""
import logging
import os
import signal
import threading

os.environ.setdefault("YATTERRA_ROLE", "scheduler")
# Prevent import-time background loops while standby/importing app.
os.environ["YATTERRA_BG_THREADS"] = "0"

import app  # noqa: E402
import runtime_config  # noqa: E402

log = logging.getLogger("scheduler")
_STOP = threading.Event()


def _handle_signal(signum, frame):
    _STOP.set()


def _install_signal_handlers():
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass


def _lease_enabled():
    flag = (os.environ.get("YATTERRA_SCHEDULER_LEASE") or "auto").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    try:
        import control_db
        control_db.build_dsn_from_env()
        return True
    except Exception:
        return False


def main():
    _STOP.clear()
    _install_signal_handlers()
    if not _lease_enabled():
        log.warning("scheduler lease disabled; single-instance assumption required")
        os.environ["YATTERRA_BG_THREADS"] = "1"
        app.start_scheduler_services()
        while not _STOP.wait(1.0):
            pass
        os._exit(0)

    import scheduler_lease
    lease = scheduler_lease.SchedulerLease(
        lease_seconds=int(os.environ.get("YATTERRA_SCHEDULER_LEASE_SECONDS", "60")))
    if not scheduler_lease.wait_until_acquired(lease, _STOP,
                                                retry_seconds=10):
        os._exit(0)
    os.environ["YATTERRA_BG_THREADS"] = "1"
    app.start_scheduler_services()
    log.info("scheduler lease acquired owner=%s", lease.owner)
    renew_every = max(3, lease.lease_seconds // 3)
    while not _STOP.wait(renew_every):
        try:
            ok = lease.renew()
        except Exception:
            log.exception("scheduler lease renew failed")
            os._exit(70)
        if not ok:
            log.error("scheduler lease lost; exiting for failover")
            os._exit(70)
    try:
        lease.release()
    except Exception:
        log.exception("scheduler lease release failed")
    # Worker libraries may leave non-daemon executor threads behind; after
    # lease release there is no user-visible work to drain in a scheduler.
    os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
