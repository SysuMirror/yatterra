#!/usr/bin/env python3
"""Worker role entrypoint skeleton.

Stays alive until SIGTERM/SIGINT.  If a ``job_runner`` module with a
``run_once()`` function exists it is invoked once per idle interval; otherwise
the worker simply idles, ready for the future control-plane job queue.
"""
import logging
import os
import signal
import threading

os.environ.setdefault("YATTERRA_ROLE", "worker")

log = logging.getLogger("worker")
_STOP = threading.Event()


def _load_job_runner():
    """Optionally import job_runner; absence is expected in the skeleton."""
    try:
        import importlib
        return importlib.import_module("job_runner")
    except ImportError:
        return None
    except Exception:
        log.exception("job_runner import failed; continuing in idle mode")
        return None


def _handle_signal(signum, frame):
    _STOP.set()


def _install_signal_handlers():
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass


def main():
    _STOP.clear()
    _install_signal_handlers()
    interval = max(0.05, float(os.environ.get("YATTERRA_WORKER_IDLE_S", "5")))
    runner = _load_job_runner()
    log.info("worker skeleton started (interval=%ss, job_runner=%s)",
             interval, bool(runner))
    while not _STOP.is_set():
        if runner is not None:
            run_once = getattr(runner, "run_once", None)
            if callable(run_once):
                try:
                    run_once()
                except Exception:
                    log.exception("job_runner.run_once failed")
        # Wait interruptibly so SIGTERM/SIGINT exits promptly.
        _STOP.wait(interval)
    log.info("worker skeleton stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
