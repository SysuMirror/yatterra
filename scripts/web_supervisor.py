#!/usr/bin/python3
"""Keep a stable systemd MainPID across Gunicorn USR2 master replacement."""
import ctypes
import os
import signal
import sys
import time

ROOT = os.environ.get("YATTERRA_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
GUNICORN = os.environ.get("YATTERRA_GUNICORN", "/usr/local/bin/gunicorn")
BIND = os.environ.get("YATTERRA_GUNICORN_BIND", "127.0.0.1:8090")

# Gunicorn's USR2 child is initially grandchild. Adopt it when the old master
# exits so this supervisor remains the service's stable MainPID.
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
    raise OSError(ctypes.get_errno(), "prctl(PR_SET_CHILD_SUBREAPER)")

master_pid = os.fork()
if master_pid == 0:
    os.setsid()
    os.chdir(WEB)
    os.execv(GUNICORN, [GUNICORN, "-c", "gunicorn.conf.py", "--bind", BIND, "app:app"])

stopping = False


def stop(signum, _frame):
    global stopping
    stopping = True
    try:
        os.killpg(master_pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)

status = 0
while True:
    try:
        pid, waited = os.waitpid(-1, 0)
    except ChildProcessError:
        break
    except InterruptedError:
        continue
    if pid == master_pid and not stopping:
        status = os.waitstatus_to_exitcode(waited)
    # During USR2 the old master exits but the adopted new master remains.
    # With no children left (normal crash or completed shutdown), exit and let
    # systemd apply Restart=always.
    while True:
        try:
            reaped, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            sys.exit(status)
        except InterruptedError:
            continue
        if reaped == 0:
            break
