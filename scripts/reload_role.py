#!/usr/bin/env python3
"""Readiness-gated Gunicorn worker reload for one systemd role unit.

Signals SIGHUP, *not* USR2. Under a plain ``Type=simple`` unit the systemd
MainPID must stay stable: USR2 makes Gunicorn exec a new master in place, the
old MainPID exits, and systemd then tears down the whole cgroup (SIGKILL to the
fresh master + workers) the moment ExecReload returns — the very failure the
legacy ``web_supervisor.py`` existed to paper over. HUP instead asks the *same*
master to boot fresh workers and gracefully retire the old ones, so MainPID is
unchanged and the cgroup survives. With ``preload_app=False`` the re-forked
workers import the new code, so code updates take effect without a restart.

Flow (old generation keeps serving on failure):
  1. preflight: py_compile app/gunicorn.conf + `gunicorn --check-config`
  2. snapshot master pid + current worker pids
  3. write the new release id to <web>/.release
  4. kill -HUP <master>  → master boots new workers, old workers drain
  5. poll /internal/readiness until a *new* worker reports the new release id
  6. success → exit 0; failure → restore the release id, exit 1

Run as root. Used as the unit's ExecReload and manually:
    reload_role.py --unit yatterra-api --readiness http://127.0.0.1:8092/internal/readiness
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

READY_TIMEOUT = float(os.environ.get("YATTERRA_RELOAD_READY_TIMEOUT", "120"))


def fail(msg: str) -> None:
    print("reload-role: %s" % msg, file=sys.stderr)
    raise SystemExit(1)


def run(args, check=True):
    proc = subprocess.run(args, text=True, capture_output=True)
    if check and proc.returncode != 0:
        fail("command failed: %s\n%s%s" % (" ".join(args),
                                           proc.stdout, proc.stderr))
    return proc


def web_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("YATTERRA_WEB_DIR")
    if env:
        return Path(env)
    return Path(os.environ.get("YATTERRA_ROOT", "/opt/yatterra")) / "web"


def read_pidfile_pid(unit: str) -> int:
    """systemd exports $MAINPID into ExecReload; read it back so manual runs work."""
    val = os.environ.get("MAINPID") or ""
    if not val.isdigit():
        val = run(["systemctl", "show", unit, "-p", "MainPID", "--value"],
                  check=False).stdout.strip()
    if not val.isdigit() or int(val) <= 1:
        fail("%s has no running MainPID" % unit)
    return int(val)


def children(pid: int) -> set[int]:
    out: set[int] = set()
    for task in Path("/proc/%d/task" % pid).glob("*"):
        try:
            raw = (task / "children").read_text()
        except OSError:
            continue
        out.update(int(tok) for tok in raw.split() if tok.isdigit())
    return out


def is_gunicorn(pid: int) -> bool:
    try:
        cmdline = Path("/proc/%d/cmdline" % pid).read_bytes().replace(b"\0", b" ")
    except OSError:
        return False
    return b"gunicorn" in cmdline


def worker_pids(master: int) -> set[int]:
    return {p for p in children(master) if is_gunicorn(p)}


def write_release(path: Path, release: str) -> None:
    tmp = path.parent / (path.name + ".tmp-%d" % os.getpid())
    tmp.write_text(release + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_release(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def readiness(url: str, secret: str):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + secret})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    return os.path.isdir("/proc/%d" % pid)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--unit", required=True, help="systemd unit, e.g. yatterra-api")
    ap.add_argument("--readiness", required=True, help="local readiness URL")
    ap.add_argument("--web-dir", default=None, help="override YATTERRA_WEB_DIR")
    ap.add_argument("--release", default=None, help="release id (default: generated)")
    args = ap.parse_args()

    if os.geteuid() != 0:
        fail("must run as root")

    web = web_dir(args.web_dir)
    if not (web / "app.py").is_file() or not (web / "gunicorn.conf.py").is_file():
        fail("missing %s/app.py or gunicorn.conf.py" % web)

    lock_path = Path("/run/yatterra-%s-reload.lock" % args.unit)
    lock = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fail("another reload is active (%s)" % lock_path)

    release_file = web / ".release"
    secret_file = web / ".readiness-secret"

    # ── 1. preflight, before any signal ────────────────────────────────────
    run([sys.executable, "-m", "py_compile",
         str(web / "app.py"), str(web / "gunicorn.conf.py")])
    check = run([sys.executable, "-m", "gunicorn",
                 "-c", str(web / "gunicorn.conf.py"), "--check-config", "app:app"],
                check=False)
    if check.returncode != 0:
        fail("gunicorn --check-config failed:\n%s%s" % (check.stdout, check.stderr))

    if not secret_file.is_file() or not secret_file.read_text().strip():
        fail("no readiness secret at %s" % secret_file)
    secret = secret_file.read_text().strip()

    master = read_pidfile_pid(args.unit)
    old_workers = worker_pids(master)
    if not old_workers:
        fail("no Gunicorn workers under master %d" % master)
    previous_release = read_release(release_file)

    release = args.release or "%s-%d" % (
        time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), os.getpid())
    write_release(release_file, release)

    def restore():
        if previous_release:
            write_release(release_file, previous_release)
        else:
            try:
                release_file.unlink()
            except OSError:
                pass

    # ── 2. HUP → master boots new workers, old workers drain in place ───────
    try:
        os.kill(master, signal.SIGHUP)
    except OSError as exc:
        restore()
        fail("cannot signal master %d: %s" % (master, exc))

    # ── 3. wait for a new worker (same master) reporting the new release ────
    new_worker = 0
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        if not _alive(master):
            break
        data = readiness(args.readiness, secret)
        pid = data.get("worker_pid") if isinstance(data, dict) else None
        if (isinstance(pid, int) and pid > 0 and pid not in old_workers
                and data.get("release_id") == release
                and pid in children(master)):
            time.sleep(1.0)  # skip transient forks; require the worker to stick
            if _alive(pid) and pid in children(master):
                new_worker = pid
                break
        time.sleep(1.0)

    if not new_worker:
        restore()
        fail("no worker reported the new release; master %d retained" % master)

    # ── 4. success: old workers retire on their own; confirm one is gone ────
    for _ in range(30):
        if old_workers and not (old_workers & worker_pids(master)):
            break
        time.sleep(1.0)

    print("reload complete: unit=%s release=%s master=%d old_workers=%s "
          "new_worker=%d" % (args.unit, release, master,
                             ",".join(map(str, sorted(old_workers))), new_worker))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
