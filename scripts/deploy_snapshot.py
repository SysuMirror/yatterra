#!/usr/bin/env python3
"""Snapshot the dev tree's working state as a deploy revision.

The deployment model is "CODE holds the running revision; /opt/yatterra is the
tree you edit". Since that tree is usually dirty, the natural deploy unit is not
a commit but the *current working state* — this materialises it as a real commit
inside CODE so the self-update driver has something concrete to check out, gate,
and roll back to. Shared by adopt_deploy_dir.py (baseline) and self_update.py.

Only CODE_PATHS are captured: everything else under the repo root is docs/state.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

# Paths that make up "running code" — everything else under the repo root is
# docs/state and is not part of a deploy revision.
CODE_PATHS = ["web", "scripts", "systemd", "deploy", "Makefile"]


def _run(args, check=True):
    proc = subprocess.run(args, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError("command failed: %s\n%s%s"
                          % (" ".join(args), proc.stdout, proc.stderr))
    return proc


def git_dev(root, *args, check=True):
    # the dev repo may be owned by another user; root needs safe.directory
    return _run(["git", "-c", "safe.directory=%s" % root, "-C", str(root), *args],
                check=check)


def snapshot(root, code, message=None) -> str:
    """Overlay the dev tree's working content of CODE_PATHS into CODE and commit.

    Returns the new commit sha. Assumes CODE is a clean checkout.
    """
    root, code = Path(root), Path(code)
    rels: list[str] = []
    for extra in (["--"], ["--others", "--exclude-standard", "--"]):
        out = git_dev(root, "ls-files", "-z", *extra, *CODE_PATHS).stdout
        rels += [p for p in out.split("\0") if p]

    copied = removed = 0
    for rel in rels:
        src, dst = root / rel, code / rel
        if src.is_file() or src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
        elif dst.is_file():
            dst.unlink()
            removed += 1

    _run(["git", "-C", str(code), "add", "-A", "--", *CODE_PATHS])
    # No working-tree change since the last revision → nothing to commit. This
    # is the common case for a *frequent* poll timer, so it must be a clean no-op
    # (git commit would otherwise fail and look like a broken update).
    staged = _run(["git", "-C", str(code), "diff", "--cached", "--quiet"],
                  check=False)
    if staged.returncode == 0:
        sha = _run(["git", "-C", str(code), "rev-parse", "HEAD"]).stdout.strip()
        return sha, 0, 0
    if staged.returncode != 1:
        raise RuntimeError("git diff --cached failed: %s" % staged.stderr)
    msg = message or "snapshot %s" % time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    _run(["git", "-C", str(code), "-c", "user.name=yatterra-deploy",
          "-c", "user.email=deploy@localhost", "commit", "--quiet", "-m", msg])
    sha = _run(["git", "-C", str(code), "rev-parse", "HEAD"]).stdout.strip()
    return sha, copied, removed

