#!/usr/bin/python3
"""Read-only audit/diff of repository systemd assets vs the installed unit dir.

Compares:
  * static unit/drop-in files under <repo>/systemd (e.g. yatterra-*.service)
  * *.template files rendered with the deploy config (see deploy_roles.py)
against <unit-dir> (default /etc/systemd/system).

This script NEVER writes, copies, renders-to-disk, reloads or restarts
anything. It is safe to run on production as an audit; drift/missing results
with --check return exit code 1 so CI/inspection can alert.

Usage:
  systemd_assets.py [--repo REPO] [--unit-dir DIR] [--config CFG]
                    [--check] [--json]
"""
import argparse
import difflib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deploy_roles  # noqa: E402

ASSET_SUFFIXES = (
    ".service", ".timer", ".socket", ".target", ".path", ".mount",
    ".automount", ".swap", ".slice", ".scope", ".device", ".netdev",
    ".network", ".conf",
)
MANAGED_PREFIXES = ("yatterra", "mihomo", "sse-", "gpu-scheduler")


def _repo_assets(repo):
    """Return ({rel_target: path}, {rel_target: template_path})."""
    base = Path(repo) / "systemd"
    static = {}
    templates = {}
    if not base.is_dir():
        return static, templates
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(base).as_posix()
        if rel.endswith(".template"):
            static.pop(rel, None)
            templates[rel[:-len(".template")]] = path
        elif path.name.endswith(ASSET_SUFFIXES):
            static[rel] = path
    # template wins if both existing (e.g. legacy static drop-in)
    for rel in list(templates):
        if rel in static:
            static.pop(rel)
    return static, templates


def _config_for(repo, explicit=None):
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise RuntimeError("missing deploy config: %s" % p)
        return deploy_roles.load_config(repo, str(p))
    env_cfg = os.environ.get("YATTERRA_DEPLOY_CONFIG")
    if env_cfg:
        p = Path(env_cfg)
        if not p.is_file():
            raise RuntimeError("missing deploy config: %s" % p)
        return deploy_roles.load_config(repo, str(p))
    p = Path(repo) / "deploy" / "distributed" / "config.json"
    if p.is_file():
        return deploy_roles.load_config(repo, str(p))
    return None


def _diff_text(old, new, target):
    return "".join(difflib.unified_diff(
        (old or "").splitlines(keepends=True),
        (new or "").splitlines(keepends=True),
        fromfile="installed:%s" % target, tofile="repo:%s" % target))


def _list_installed_extras(unit_dir, known):
    extras = []
    unit_dir = Path(unit_dir)
    if not unit_dir.is_dir():
        return extras
    for path in sorted(unit_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(unit_dir).as_posix()
        if rel in known:
            continue
        top = rel.split("/", 1)[0]
        if not any(top.startswith(p) for p in MANAGED_PREFIXES):
            continue
        if path.name.endswith(ASSET_SUFFIXES):
            extras.append(rel)
    return extras


def audit(repo, unit_dir, config=None, config_path=None):
    """Return a read-only audit result dictionary."""
    repo = Path(repo)
    unit_dir = Path(unit_dir)
    static, templates = _repo_assets(repo)
    cfg = config
    if cfg is None and templates:
        cfg = _config_for(repo, config_path)
        if cfg is None:
            raise RuntimeError(
                "deploy config required to render templates: pass --config or "
                "create deploy/distributed/config.json")
    values = deploy_roles.render_context(cfg) if cfg is not None else None

    items = []
    for rel in sorted(set(static) | set(templates)):
        target = unit_dir / rel
        is_template = rel in templates
        if is_template:
            desired = deploy_roles.render_text(
                templates[rel].read_text(encoding="utf-8"), values)
        else:
            desired = static[rel].read_text(encoding="utf-8")
        if not target.exists():
            items.append({
                "target": rel, "source": str(templates.get(rel, static.get(rel))),
                "template": is_template, "status": "missing",
                "diff": "",
            })
            continue
        try:
            actual = target.read_text(encoding="utf-8")
        except OSError as exc:
            items.append({
                "target": rel, "source": str(templates.get(rel, static.get(rel))),
                "template": is_template, "status": "unreadable",
                "error": str(exc), "diff": "",
            })
            continue
        if actual == desired:
            items.append({
                "target": rel, "source": str(templates.get(rel, static.get(rel))),
                "template": is_template, "status": "match", "diff": "",
            })
        else:
            items.append({
                "target": rel, "source": str(templates.get(rel, static.get(rel))),
                "template": is_template, "status": "drift",
                "diff": _diff_text(actual, desired, rel),
            })
    drift = [i["target"] for i in items if i["status"] == "drift"]
    missing = [i["target"] for i in items if i["status"] == "missing"]
    unreadable = [i["target"] for i in items if i["status"] == "unreadable"]
    extras = _list_installed_extras(unit_dir, {i["target"] for i in items})
    return {
        "repo": str(repo),
        "unit_dir": str(unit_dir),
        "config": cfg.get("_path") if cfg else None,
        "items": items,
        "drift": drift,
        "missing": missing,
        "unreadable": unreadable,
        "extra": extras,
        "ok": not (drift or missing or unreadable),
    }


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=os.environ.get("YATTERRA_ROOT") or str(REPO_ROOT))
    ap.add_argument("--unit-dir", default="/etc/systemd/system")
    ap.add_argument("--config")
    ap.add_argument("--check", action="store_true",
                    help="exit 1 when drift/missing assets are found")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    try:
        result = audit(Path(args.repo).resolve(), Path(args.unit_dir).resolve(),
                       config_path=args.config)
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        for item in result["items"]:
            print("%-10s %s%s" % (
                item["status"].upper(), item["target"],
                " (template)" if item["template"] else ""))
            if item["status"] == "drift" and item.get("diff"):
                sys.stdout.write(item["diff"])
        for extra in result["extra"]:
            print("EXTRA      %s" % extra)
        print("summary: drift=%d missing=%d unreadable=%d extra=%d" % (
            len(result["drift"]), len(result["missing"]),
            len(result["unreadable"]), len(result["extra"])))
    if args.check and not result["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
