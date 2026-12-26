#!/usr/bin/env python3
"""Single-writer platform self-update driver (plan step 3).

Pins a revision in the deployment checkout, gates it, builds+publishes the SPA,
runs migrations, hot-reloads the api role through the readiness gate, and rolls
back to the previous revision if the cutover fails. The old generation keeps
serving until the new one is proven; the dev tree (/opt/yatterra) is never
touched, so concurrent editors are unaffected.

Fetch source defaults to the local dev repo (this host reaches github.com only
through a proxy), so a revision you commit in /opt/yatterra is what deploys.

Run detached — it must not be a child of the process it reloads. Either:
    systemd-run --unit=yatterra-self-update --collect \
        /usr/bin/python3 /opt/yatterra-code/scripts/self_update.py --rev <ref>
or manually:
    sudo python3 scripts/self_update.py [--rev <ref>] [--dry-run]
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy_snapshot  # noqa: E402

LOCK = "/run/yatterra-self-update.lock"
STATE = "/run/yatterra-self-update.json"


def log(msg: str) -> None:
    print("[self-update] %s" % msg, flush=True)


def run(args, cwd=None, check=True, timeout=None):
    proc = subprocess.run(args, text=True, capture_output=True, cwd=cwd,
                          timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError("command failed: %s\n%s%s"
                           % (" ".join(args), proc.stdout, proc.stderr))
    return proc


def git(code: Path, *args, check=True):
    return run(["git", "-C", str(code), *args], check=check)


def run_gate(mode: str, code: Path, tests_cwd: Path) -> None:
    """Pre-deploy quality gate. `fast` catches syntax/type breakage cheaply (no
    cluster-touching test suite); `full` adds the backend unit tests.

    The suite is run with cwd = the *dev tree*, not CODE: some tests write
    scratch files (e.g. `<MagicMock ...>`) into their cwd, and CODE must stay
    clean for the next update.
    """
    pys = []
    for base in (code / "web", code / "scripts"):
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            posix = p.as_posix()
            if "/node_modules/" in posix or "/.git/" in posix:
                continue
            pys.append(str(p))
    if pys:
        run([sys.executable, "-m", "py_compile", *pys], timeout=300)
    tsc = code / "web" / "frontend" / "node_modules" / ".bin" / "tsc"
    if tsc.is_file():
        run([str(tsc), "--noEmit"], cwd=str(code / "web" / "frontend"), timeout=900)
    if mode == "full":
        run([sys.executable, "-B", "-m", "unittest", "discover",
             "-s", "web/tests", "-q"], cwd=str(tests_cwd), timeout=1800)


def notify(code: Path, title: str, body: str, key: str, url: str = "/ops") -> None:
    """Best-effort push of a deploy outcome to supers/admins (notification
    center + Web Push). Never lets a notification failure touch the deploy."""
    try:
        web = Path(os.environ.get("YATTERRA_WEB_DIR") or (Path(code) / "web"))
        if str(web) not in sys.path:
            sys.path.insert(0, str(web))
        import pwa_alerts
        import users
        recips = {u["username"] for u in users.list_users()
                  if u.get("role") in ("super", "admin")
                  and (u.get("status") or "active") == "active"}
        if recips:
            ok = pwa_alerts.notify_event(key, "*", title, body, url=url,
                                         recipients=recips)
            log("notified %d admin(s) for %s (claimed=%s)"
                % (len(recips), key, ok))
        else:
            log("notify: no active admin recipients")
    except Exception as exc:  # noqa: BLE001
        log("notify skipped: %s" % exc)


def write_state(**fields) -> None:
    tmp = STATE + ".tmp"
    Path(tmp).write_text(json.dumps({**fields, "ts": time.time()}))
    os.replace(tmp, STATE)


def http_get(url: str, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers)
    except (urllib.error.URLError, OSError):
        return 0, {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--code", default=os.environ.get("YATTERRA_CODE_DIR",
                                                     "/opt/yatterra-code"))
    ap.add_argument("--source", default=os.environ.get("YATTERRA_DEV_ROOT",
                                                       "/opt/yatterra"))
    ap.add_argument("--branch", default=os.environ.get("YATTERRA_DEPLOY_BRANCH"),
                    help="deploy branch on the source repo (default: its current HEAD)")
    ap.add_argument("--rev", default=None, help="target ref (default: source/<branch>)")
    ap.add_argument("--release-prefix", default="", help="prefix for the release id")
    ap.add_argument("--api-bind", default=os.environ.get("YATTERRA_API_BIND",
                                                         "127.0.0.1:8092"))
    ap.add_argument("--router-listen", default=os.environ.get("YATTERRA_ROUTER_LISTEN",
                                                              "127.0.0.1:8090"))
    ap.add_argument("--gate", choices=("none", "fast", "full"), default="full",
                    help="pre-deploy quality gate: full=tests+typecheck (manual), "
                         "fast=compile+typecheck (timer), none")
    ap.add_argument("--skip-gate", action="store_true",
                    help="alias for --gate none")
    ap.add_argument("--force", action="store_true",
                    help="deploy even if it would remove live source files")
    ap.add_argument("--migrate", action="store_true", help="run control-db migrations")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if os.geteuid() != 0 and not args.dry_run:
        raise SystemExit("run as root (needs to reload units + write live SPA)")

    lock = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another update is running")

    code = Path(args.code)
    source = Path(args.source)
    if not (code / ".git").is_dir():
        raise SystemExit("%s is not a git checkout — run adopt_deploy_dir.py first" % code)

    dirty = git(code, "status", "--porcelain").stdout.strip()
    if dirty:
        raise SystemExit("checkout %s is dirty (should only hold symlinks/ignored):\n%s"
                         % (code, dirty))

    prev = git(code, "rev-parse", "HEAD").stdout.strip()
    short = lambda rev: git(code, "rev-parse", "--short", rev).stdout.strip()

    # Default source is the dev tree's *working state* (snapshot mode): that is
    # what a live-editing workflow deploys. --rev pins a committed revision from
    # the source repo instead.
    snapshot_mode = not args.rev
    if snapshot_mode:
        target, copied, removed = deploy_snapshot.snapshot(
            source, code, message=None)
        if target == prev:
            log("up to date (working tree unchanged) at %s" % short(prev))
            write_state(state="up-to-date", rev=short(prev))
            return 0
        log("snapshot: %d files copied, %d removed" % (copied, removed))
    else:
        branch = args.branch
        if not branch:
            branch = run(["git", "-c", "safe.directory=%s" % source, "-C", str(source),
                          "rev-parse", "--abbrev-ref", "HEAD"],
                         check=False).stdout.strip() or "HEAD"
        git(code, "fetch", "--quiet", str(source), branch)
        target = git(code, "rev-parse", args.rev).stdout.strip()
        if target == prev:
            log("up to date at %s" % short(prev))
            write_state(state="up-to-date", rev=short(prev))
            return 0
        # Safety: refuse a target that would drop source files the live revision
        # has (the "dev repo is behind the running tree" trap — deploying an
        # older commit would silently revert live features).
        lost = [p for p in git(code, "diff", "--name-only", "--diff-filter=D",
                               "HEAD", target).stdout.splitlines()
                if p == "Makefile" or p.split("/", 1)[0] in
                ("web", "scripts", "systemd", "deploy")]
        if lost and not args.force:
            log("refusing: %d live source file(s) would be removed (dev repo behind?):"
                % len(lost))
            for p in lost[:10]:
                log("  - %s" % p)
            log("deploy with --snapshot, or pass --force")
            write_state(state="refused", to_rev=short(target), lost=len(lost))
            return 2

    new_release = args.release_prefix + short(target)

    log("update %s -> %s" % (short(prev), short(target)))
    if args.dry_run:
        log("dry-run: would check out, build+publish SPA, reload yatterra-api")
        return 0

    write_state(state="running", from_rev=short(prev), to_rev=short(target))

    def publish_spa(rev: str) -> None:
        frontend = code / "web" / "frontend"
        built = run([sys.executable, "scripts/publish_spa.py", "build"],
                    cwd=str(frontend))
        staging = built.stdout.strip().splitlines()[-1].strip()
        run([sys.executable, "scripts/publish_spa.py", "publish", "--staging", staging],
            cwd=str(frontend))
        log("published SPA for %s" % rev)

    def reload_api(release: str) -> None:
        run([sys.executable, str(code / "scripts" / "reload_role.py"),
             "--unit", "yatterra-api", "--web-dir", str(code / "web"),
             "--release", release,
             "--readiness", "http://%s/internal/readiness" % args.api_bind])

    def health_ok(release: str) -> bool:
        for _ in range(30):
            code_http, headers = http_get(
                "http://%s/healthz" % args.router_listen)
            if code_http == 200 and headers.get("X-Yatterra-Release") == release:
                return True
            time.sleep(1)
        return False

    try:
        if not snapshot_mode:
            git(code, "checkout", "--force", "--quiet", "--detach", target)
        gate = "none" if args.skip_gate else args.gate
        if gate != "none":
            log("gate(%s): compile + typecheck%s"
                % (gate, " + tests" if gate == "full" else ""))
            run_gate(gate, code, source)
        publish_spa(new_release)
        if args.migrate:
            run([sys.executable, str(code / "scripts" / "provision_control_db.py")],
                cwd=str(code / "scripts"))
        reload_api(new_release)
        if not health_ok(new_release):
            raise RuntimeError("new generation did not report release %s" % new_release)
        log("success: %s" % new_release)
        write_state(state="success", rev=new_release, from_rev=short(prev))
        notify(code, "平台已自动部署",
               "%s → %s" % (short(prev), new_release),
               "selfupdate:ok:%s" % new_release)
        return 0
    except Exception as exc:  # noqa: BLE001 — roll back on any failure
        log("FAILED (%s) — rolling back to %s" % (exc, short(prev)))
        try:
            git(code, "reset", "--hard", prev)
            publish_spa(short(prev))
            reload_api(short(prev))
            ok = health_ok(short(prev))
            write_state(state="rolled-back", rev=short(prev), to_rev=short(target),
                        error=str(exc), healthy=ok)
            log("rolled back to %s (healthy=%s)" % (short(prev), ok))
            notify(code, "平台自动部署失败,已回滚",
                   "%s ← %s(healthy=%s): %s" % (short(prev), short(target), ok, exc),
                   "selfupdate:rollback:%s" % new_release)
        except Exception as rollback_exc:  # noqa: BLE001
            write_state(state="rollback-failed", rev=short(prev),
                        error=str(exc), rollback_error=str(rollback_exc))
            log("ROLLBACK FAILED: %s" % rollback_exc)
            notify(code, "平台部署回滚失败,需人工介入",
                   "目标 %s 失败:%s;回滚也失败:%s" % (short(target), exc, rollback_exc),
                   "selfupdate:rollbackfail:%s:%s" % (new_release, int(time.time())))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
