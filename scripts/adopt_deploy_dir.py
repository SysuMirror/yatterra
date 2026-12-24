#!/usr/bin/env python3
"""Create the deployment checkout and point WEB_DIR at it (plan step 2).

Splits "code that runs" from "the tree you edit": a clean checkout at CODE is
the only source of running code; /opt/yatterra keeps all mutable state. The
checkout is cloned from the local dev repo (this host cannot reach github.com
directly — see deploy notes), so a commit made in the dev tree is what deploys.

State that today lives under web/ but is git-ignored is carried over as
symlinks back to the original file: bytes never move, writes land in the same
place, and rollback is a one-line env change. Those links (plus build outputs)
are written into CODE/.git/info/exclude so the checkout's `git status` stays
clean — the update driver relies on that.

Idempotent. Use --dry-run to print the plan without touching anything.

Rollback: set YATTERRA_WEB_DIR back to <root>/web in .env, re-run
    scripts/deploy_roles.py install
    sudo systemctl restart yatterra-api yatterra-realtime yatterra-router
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy_snapshot  # noqa: E402

# Git-ignored state/assets that must be shared from the dev tree into CODE by
# symlink. Derived from git — NOT hand-listed — because a hand-maintained
# allowlist kept losing entries (vendor → terminal 404, vapid.json → push
# FileNotFoundError, deploy config → "missing deploy config"). The set is every
# ignored entry under CODE_PATHS present in ROOT and not denylisted; the same
# derivation drives scripts/deploy_state_assets.py, which audits it on a
# schedule so a newly-added dependency is caught before a user notices.
import deploy_state_assets as state_assets  # noqa: E402


def state_links(root: Path) -> list[str]:
    """Repo-relative git-ignored entries to symlink CODE/rel → ROOT/rel."""
    return state_assets.share_set(Path(root))



def run(args, check=True, cwd=None):
    proc = subprocess.run(args, text=True, capture_output=True, cwd=cwd)
    if check and proc.returncode != 0:
        raise SystemExit("command failed: %s\n%s%s"
                         % (" ".join(args), proc.stdout, proc.stderr))
    return proc


def git_dev(root: Path, *args, check=True):
    # the dev repo is owned by another user; running as root needs safe.directory
    return run(["git", "-c", "safe.directory=%s" % root, "-C", str(root), *args],
               check=check)


def snapshot_live_tree(root: Path, code: Path) -> None:
    """Commit the dev tree's *current working content* as CODE's baseline.

    The live platform runs the dev tree's working state, not its HEAD (dozens of
    uncommitted files). Cloning HEAD alone would regress them at cutover, so we
    overlay the live content and commit it as the first revision.
    """
    _sha, copied, removed = deploy_snapshot.snapshot(
        root, code, message="adopt: snapshot live tree")
    print("baseline revision committed (%d files copied, %d removed)"
          % (copied, removed))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--code", default=os.environ.get("YATTERRA_CODE_DIR",
                                                     "/opt/yatterra-code"))
    ap.add_argument("--root", default=os.environ.get("YATTERRA_ROOT",
                                                     "/opt/yatterra"))
    ap.add_argument("--no-install", action="store_true",
                    help="skip deploy_roles.py install (units/env regen)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    code = Path(args.code)
    root = Path(args.root)
    dev_web = root / "web"
    want_web_dir = str(code / "web")

    if not (dev_web / "app.py").is_file():
        raise SystemExit("dev tree missing %s/app.py (wrong --root?)" % dev_web)

    plan = [f"clone {root} -> {code} (local, no network)",
            "symlink CODE/<rel> -> ROOT/<rel> for each derived git-ignored "
            "state/asset",
            f"exclude links in {code}/.git/info/exclude",
            f"set YATTERRA_WEB_DIR={want_web_dir} in {root}/.env"]
    if args.dry_run:
        print("dry-run plan:")
        for line in plan:
            print("  -", line)
        return 0

    # ── 1. checkout ────────────────────────────────────────────────────────
    if (code / ".git").is_dir():
        print("reusing existing checkout at %s" % code)
    elif code.exists():
        raise SystemExit("%s exists but is not a git checkout" % code)
    else:
        code.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "-c", "safe.directory=%s" % root, "clone", "--quiet",
             str(root), str(code)])
        run(["git", "-C", str(code), "remote", "rename", "origin", "dev"])
        # The clone holds committed history only, but the live platform runs the
        # dev tree's *working state* (dozens of uncommitted files). Snapshot that
        # state as the baseline revision so the cutover is behaviour-preserving.
        snapshot_live_tree(root, code)



    # ── 2. symlink farm ────────────────────────────────────────────────────
    excluded: list[str] = []
    for rel in state_links(root):
        src = root / rel
        dst = code / rel
        excluded.append(rel)
        if not src.exists() and not src.is_symlink():
            continue
        if dst.is_symlink() or dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(src, dst)
        print("linked %s" % rel)

    # ── 3. keep the checkout clean ─────────────────────────────────────────
    exclude = code / ".git" / "info" / "exclude"
    existing = exclude.read_text() if exclude.is_file() else ""
    header = "# yatterra adopt_deploy_dir: shared state + build outputs\n"
    lines = [header] + [f"{rel}\n" for rel in excluded]
    lines += ["web/static/spa/\n", "web/.spa-staging/\n", "web/.release\n",
              "web/__pycache__/\n", "**/__pycache__/\n",
              # scratch files the unit-test suite writes into its cwd
              "<MagicMock*\n"]
    with exclude.open("a") as fh:
        fh.write("\n" + "".join(lines))
    print("wrote %s" % exclude)

    # ── 4. point WEB_DIR at the checkout ───────────────────────────────────
    env_path = root / ".env"
    env = env_path.read_text()
    key = "YATTERRA_WEB_DIR="
    out = []
    seen = False
    for line in env.splitlines():
        if line.startswith(key):
            out.append(key + want_web_dir); seen = True
        else:
            out.append(line)
    if not seen:
        out.append(key + want_web_dir)
    env_path.write_text("\n".join(out) + "\n")
    os.chmod(env_path, 0o600)
    print("set %s%s" % (key, want_web_dir))

    # ── 5. re-render units ─────────────────────────────────────────────────
    if not args.no_install:
        run(["sudo", sys.executable, str(root / "scripts" / "deploy_roles.py"),
             "install"], cwd=str(root))

    print("\nnext: sudo systemctl restart yatterra-api yatterra-realtime yatterra-router")
    print("rollback: set YATTERRA_WEB_DIR=%s/web in .env, re-install, restart" % root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
