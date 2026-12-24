#!/usr/bin/env python3
"""Read-only drift audit of git-ignored state shared between the dev tree and
the CODE checkout.

The deploy split runs code from CODE (``YATTERRA_WEB_DIR``) while mutable state
and non-sourced assets stay in the dev tree (ROOT). ``deploy_snapshot`` only
carries *tracked + untracked-non-ignored* files, so every **git-ignored** file
the running code needs must be symlinked CODE←ROOT at adopt time (see
``adopt_deploy_dir.py``). Forgetting one is invisible until runtime: a 404 for a
vendored asset (terminal "socket.io 加载失败"), a FileNotFoundError for the Web
Push keys (``vapid.json``), or ``deploy_roles.py`` refusing to render units
(``deploy/distributed/config.json``).

This audits the *derived* share-set instead of relying on a hand-maintained
allowlist: every ignored entry under ``CODE_PATHS`` that exists in ROOT and is
not denylisted must also exist in CODE. Run it from a timer / inspection to
catch a newly-added dependency *before* a user notices.

Usage:
  deploy_state_assets.py [--root ROOT] [--code CODE] [--check] [--json] [--heal]

  --check : exit 1 when a shareable entry is missing from CODE (for alerts/CI).
  --heal  : create the missing symlink(s) and CODE exclude entries, idempotently.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deploy_snapshot as ds  # noqa: E402

# Ignored entries that must NOT be shared: caches, backups, scratch, and
# per-release / per-host generated outputs.
DENY_SEGMENTS = {"__pycache__", ".ruff_cache", ".pytest_cache", ".spa-staging",
                 ".claude", ".touch-fix-backups"}
DENY_BASENAME_RE = re.compile(
    r"(\.bak|\.backup|-backup|backup-|\.log$|\.tsbuildinfo$|^MagicMock|"
    r"\.spa\.publish\.lock$|\.pyc$)")


def _denied(rel: str) -> bool:
    parts = rel.split("/")
    if any(seg in DENY_SEGMENTS for seg in parts):
        return True
    if DENY_BASENAME_RE.search(parts[-1]):
        return True
    # web/static/spa is published per-release *into* CODE (must be a real dir,
    # regenerated each deploy); systemd/ ignored entries are per-host rendered
    # drop-ins (the installed copy lives in /etc/systemd/system).
    if rel == "web/static/spa" or rel.startswith("web/static/spa/"):
        return True
    if rel.startswith("systemd/"):
        return True
    return False


def share_set(root: Path) -> list[str]:
    """Repo-relative ignored entries under CODE_PATHS present in ROOT, minus the
    denylist. Trailing slashes are stripped so a dir and a file compare equal."""
    out = ds.git_dev(root, "ls-files", "-z", "--others", "--ignored",
                     "--exclude-standard", "--directory", "--",
                     *ds.CODE_PATHS).stdout
    rels = {p.rstrip("/") for p in out.split("\0") if p}
    return [r for r in sorted(rels) if not _denied(r)]


def audit(root: Path, code: Path) -> dict:
    root, code = Path(root).resolve(), Path(code).resolve()
    items = []
    for rel in share_set(root):
        src = root / rel
        if not src.exists() and not src.is_symlink():
            continue
        dst = code / rel
        present = dst.exists() or dst.is_symlink()
        items.append({
            "path": rel, "source": str(src), "target": str(dst),
            "status": "ok" if present else "missing",
            "symlink": dst.is_symlink(),
        })
    missing = [i["path"] for i in items if i["status"] == "missing"]
    return {"root": str(root), "code": str(code), "items": items,
            "missing": missing, "ok": not missing}


def _ensure_excluded(exclude: Path, rels: list[str]) -> None:
    existing = exclude.read_text() if exclude.is_file() else ""
    # symlinks are not directories to git, so exclude rules must NOT end in "/".
    have = set(existing.splitlines())
    add = [r for r in rels if r not in have]
    if add:
        with exclude.open("a") as fh:
            fh.write("\n" + "".join(r + "\n" for r in add))


def heal(root: Path, code: Path, items: list[dict]) -> list[str]:
    root, code = Path(root).resolve(), Path(code).resolve()
    created = []
    for it in items:
        if it["status"] != "missing":
            continue
        rel = it["path"]
        dst = code / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or dst.exists():
            continue
        os.symlink(root / rel, dst)
        created.append(rel)
    if created:
        _ensure_excluded(code / ".git" / "info" / "exclude", created)
    return created


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=os.environ.get("YATTERRA_ROOT")
                    or os.environ.get("YATTERRA_DEV_ROOT") or "/opt/yatterra")
    ap.add_argument("--code", default=os.environ.get("YATTERRA_CODE_DIR")
                    or "/opt/yatterra-code")
    ap.add_argument("--check", action="store_true",
                    help="exit 1 when a shareable entry is missing from CODE")
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--heal", action="store_true",
                    help="create missing symlinks + exclude entries (idempotent)")
    args = ap.parse_args(argv)
    try:
        result = audit(Path(args.root), Path(args.code))
        healed = heal(Path(args.root), Path(args.code), result["items"]) \
            if args.heal else []
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    result["healed"] = healed
    if healed:
        result["missing"] = [m for m in result["missing"] if m not in healed]
        result["ok"] = not result["missing"]
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        for it in result["items"]:
            if it["status"] != "ok":
                print("%-8s %s" % (it["status"].upper(), it["path"]))
        for rel in healed:
            print("HEALED   %s" % rel)
        print("summary: total=%d missing=%d%s" % (
            len(result["items"]), len(result["missing"]),
            (" healed=%d" % len(healed)) if args.heal else ""))
    if args.check and not result["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
