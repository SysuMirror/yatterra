#!/usr/bin/python3
"""Move a Yatterra group to another node from the CLI.

Generic replacement for one-off personal migration snippets:
  scripts/migrate_group.py GROUP NODE [--include-weights]
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "web"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("group")
    ap.add_argument("node")
    ap.add_argument("--include-weights", action="store_true",
                    help="copy model weights instead of excluding them")
    ap.add_argument("--json", action="store_true", help="print final JSON only")
    args = ap.parse_args(argv)
    import groups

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
