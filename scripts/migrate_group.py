#!/usr/bin/python3
"""Move a Yatterra group to another node from the CLI.

Generic replacement for one-off personal migration snippets:
  scripts/migrate_group.py GROUP NODE [--include-weights]
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "web"))


def _load_env():
    env_path = os.environ.get("YATTERRA_ENV_FILE") or str(ROOT / ".env")
    try:
        lines = Path(env_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("group")
    ap.add_argument("node")
    ap.add_argument("--include-weights", action="store_true",
                    help="copy model weights instead of excluding them")
    ap.add_argument("--json", action="store_true", help="print final JSON only")
    ap.add_argument("--dry-run", action="store_true",
                    help="print current placement and target without migrating")
    args = ap.parse_args(argv)
    _load_env()
    import groups
    if args.dry_run:
        state = groups.load_state()
        g = (state.get("groups") or {}).get(args.group)
        if not g:
            print("group not found: %s" % args.group, file=sys.stderr)
            return 2
        print(json.dumps({"group": args.group, "from": g.get("node"),
                          "to": args.node,
                          "exclude_weights": not args.include_weights},
                         ensure_ascii=False))
        return 0

    def progress(event):
        if args.json:
            return
        print("[%s] %s: %s %s" % (
            event.get("pct"), event.get("label"), event.get("status"),
            event.get("detail", "")), file=sys.stderr)

    try:
        group = groups.migrate_group(
            args.group, args.node,
            exclude_weights=not args.include_weights,
            progress=progress)
    except Exception as exc:
        print("migration failed: %s" % exc, file=sys.stderr)
        return 1
    out = {k: group.get(k) for k in
           ("name", "node", "index", "ssh_public", "web_public")}
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print("migrated %(name)s to %(node)s (index %(index)s)" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
