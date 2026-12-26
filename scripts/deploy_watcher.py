#!/usr/bin/env python3
"""Event-driven auto-deploy trigger (dev tree → live).

Poll the dev tree's *deploy-relevant* files — the exact set deploy_snapshot
captures (tracked + untracked-non-ignored under CODE_PATHS) — every few seconds.
When they change and stay quiet for a short debounce window, run the self-update
driver so an edit goes live in ~15s instead of waiting for the 10-minute timer.

The timer (yatterra-autoupdate.timer) stays as a reconciliation safety net for
changes made while the watcher was down.

Debounce matters: without it a multi-file save would trigger a deploy per file,
and a half-written edit could ship. It is a cheap stat walk, so it can poll
often. Never deploys on its own boot; only on a real change.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy_snapshot as ds  # noqa: E402

POLL = float(os.environ.get("YATTERRA_WATCH_POLL", "4"))
QUIET = float(os.environ.get("YATTERRA_WATCH_QUIET", "10"))


def dev_root() -> Path:
    return Path(os.environ.get("YATTERRA_DEV_ROOT") or "/opt/yatterra")


def relevant_files(root: Path) -> list[str]:
    """Deploy-relevant paths, respecting .gitignore (so .release/.db/*.log and
    other runtime state never count as changes)."""
    rels: list[str] = []
    for extra in (["--"], ["--others", "--exclude-standard", "--"]):
        out = ds.git_dev(root, "ls-files", "-z", *extra, *ds.CODE_PATHS).stdout
        rels += [p for p in out.split("\0") if p]
    return sorted(set(rels))


def signature(root: Path, rels: list[str]) -> tuple:
    sig = []
    for rel in rels:
        try:
            st = (root / rel).stat()
            sig.append((rel, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((rel, -1, -1))
    return tuple(sig)


def main() -> int:
    root = dev_root()
    driver = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        os.path.dirname(os.path.abspath(__file__))) / "self_update.py"
    if not driver.is_file():
        print("deploy-watcher: driver not found: %s" % driver, file=sys.stderr)
        return 1
    print("deploy-watcher: watching %s (poll=%ss quiet=%ss) -> %s"
          % (root, POLL, QUIET, driver), flush=True)

    rels = relevant_files(root)
    sig = signature(root, rels)
    dirty_since = None
    while True:
        time.sleep(POLL)
        try:
            new_rels = relevant_files(root)
            if new_rels != rels:
                rels = new_rels
            new_sig = signature(root, rels)
        except Exception as exc:  # noqa: BLE001 — never die on a transient FS blip
            print("deploy-watcher: scan error: %s" % exc, flush=True)
            continue
        if new_sig != sig:
            sig = new_sig
            dirty_since = time.time()
            continue
        if dirty_since is not None and time.time() - dirty_since >= QUIET:
            dirty_since = None
            print("deploy-watcher: change detected, deploying", flush=True)
            try:
                subprocess.run([sys.executable, str(driver), "--gate", "fast"],
                               timeout=1800)
            except (OSError, subprocess.SubprocessError) as exc:
                print("deploy-watcher: deploy failed: %s" % exc, flush=True)
            # Re-baseline: the driver may have taken seconds; dev is unchanged,
            # so this coalesces any further edits into the next trigger.
            rels = relevant_files(root)
            sig = signature(root, rels)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


