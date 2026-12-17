#!/usr/bin/python3
"""Retention cleanup for SPA staging releases, old backups and custom rules.

Dry-run by default (--check): prints every candidate that would be removed
with its age/size and writes nothing. --apply acquires a flock lock, re-scans
and deletes only regular files / real directories matching configured rules;
symlinks are never followed or removed.

Config (JSON, or env YATTERRA_RETENTION_CONFIG, or flags / --rule JSON):
  {
    "lock_file": "/run/lock/yatterra-retention.lock",
    "spa_staging": {"path": "/srv/yatterra/web/.spa-staging",
                    "keep_releases": 5, "prefix": "release-"},
    "backups": [{"name": "state",
                 "path": "/srv/yatterra/backups/state",
                 "keep_days": 14,
                 "glob": "yatterra-state-*.tar.gz",
                 "keep_last": 1}],
    "rules": [{"name": "old-logs", "path": "/var/log/yatterra",
               "pattern": "*.log", "keep_days": 30, "type": "file",
               "recursive": false}]
  }

Usage:
  retention_cleanup.py --config CFG [--check|--apply] [--json]
  retention_cleanup.py --spa-staging DIR --keep-releases 5 [--apply]
"""
import argparse
import fnmatch
import fcntl
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MAX_AGE_DAYS = 3650


def _now(now=None):
    return time.time() if now is None else now


def load_config(path):
    p = Path(path)
    if not p.is_file():
        raise RuntimeError("missing retention config: %s" % p)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("invalid retention config %s: %s" % (p, exc))
    if not isinstance(cfg, dict):
        raise RuntimeError("retention config must be a JSON object")
    cfg["_path"] = str(p)
    return cfg


def _safe_base(path_value):
    if not path_value:
        raise RuntimeError("retention rule missing path")
    p = Path(path_value)
    if str(p) in ("/", "."):
        raise RuntimeError("refusing unsafe path: %r" % path_value)
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return p, None
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError("refusing symlink base path: %s" % p)
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("base path is not a directory: %s" % p)
    return p, st


def _validate_pattern(pattern):
    pattern = pattern or "*"
    if "/" in pattern or "\\" in pattern or ".." in pattern:
        raise RuntimeError("unsafe pattern (must be a basename glob): %r"
                           % pattern)
    return pattern


def _age_days(st, now):
    return max(0.0, (now - st.st_mtime) / 86400.0)


def _entry_size(path, st, approximate=True):
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not approximate or not stat.S_ISDIR(st.st_mode):
        return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(est.st_mode):
                        total += est.st_size
                    elif stat.S_ISDIR(est.st_mode):
                        stack.append(Path(entry.path))
        except OSError:
            continue
    return total


def _plan_spa(cfg, now):
    spa = cfg.get("spa_staging")
    items = []
    if not spa:
        return items
    if spa is False or (isinstance(spa, dict) and spa.get("enabled") is False):
        return items
    if not isinstance(spa, dict):
        raise RuntimeError("spa_staging must be an object")
    base, _st = _safe_base(spa.get("path"))
    if _st is None:
        return items
    keep = int(spa.get("keep_releases", 5))
    if keep < 0:
        raise RuntimeError("spa_staging.keep_releases must be >= 0")
    prefix = spa.get("prefix", "release-")
    releases = []
    with os.scandir(base) as it:
        for entry in it:
            if not entry.name.startswith(prefix):
                continue
            try:
                est = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISDIR(est.st_mode):
                continue
            releases.append((est.st_mtime, entry.name, Path(entry.path), est))
    releases.sort(key=lambda t: (t[0], t[1]), reverse=True)
    protected = {name for _, name, _, _ in releases[:keep]}
    for mtime, name, path, est in releases[keep:]:
        items.append({
            "category": "spa_staging", "name": name, "path": str(path),
            "reason": "older than newest %d %s* dirs" % (keep, prefix),
            "age_days": round(_age_days(est, now), 2),
            "size": _entry_size(path, est),
            "kind": "dir", "mtime": mtime,
        })
    # Also honor explicit spa keep_days if configured (never touching non-release dirs).
    keep_days = spa.get("keep_days")
    if keep_days is not None:
        cutoff = now - int(keep_days) * 86400
        seen = {i["path"] for i in items}
        for mtime, name, path, est in releases:
            if name in protected or str(path) in seen:
                continue
            if mtime < cutoff:
                items.append({
                    "category": "spa_staging", "name": name, "path": str(path),
                    "reason": "older than %s days" % keep_days,
                    "age_days": round(_age_days(est, now), 2),
                    "size": _entry_size(path, est),
                    "kind": "dir", "mtime": mtime,
                })
    return items


def _plan_backups(cfg, now):
    items = []
    for idx, spec in enumerate(cfg.get("backups") or []):
        if not isinstance(spec, dict):
            raise RuntimeError("backups[%d] must be an object" % idx)
        name = spec.get("name") or "backup-%d" % idx
        base, _st = _safe_base(spec.get("path"))
        if _st is None:
            continue
        keep_days = int(spec.get("keep_days", 14))
        if keep_days < 0 or keep_days > MAX_AGE_DAYS:
            raise RuntimeError("backups[%s].keep_days out of range" % name)
        glob = _validate_pattern(spec.get("glob", "*"))
        keep_last = int(spec.get("keep_last", 0))
        if keep_last < 0:
            raise RuntimeError("backups[%s].keep_last must be >= 0" % name)
        sidecar = spec.get("sidecar_suffix", ".sha256")
        cutoff = now - keep_days * 86400
        matched = []
        with os.scandir(base) as it:
            for entry in it:
                if not fnmatch.fnmatch(entry.name, glob):
                    continue
                try:
                    est = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(est.st_mode):
                    continue
                matched.append((est.st_mtime, entry.name, Path(entry.path), est))
        matched.sort(key=lambda t: (t[0], t[1]), reverse=True)
        protected = {name_ for _, name_, _, _ in matched[:keep_last]}
        for mtime, fname, path, est in matched:
            if fname in protected or mtime >= cutoff:
                continue
            items.append({
                "category": "backups", "rule": name, "name": fname,
                "path": str(path),
                "reason": "older than %d days" % keep_days,
                "age_days": round(_age_days(est, now), 2),
                "size": est.st_size, "kind": "file", "mtime": mtime,
            })
            if sidecar:
                side = Path(str(path) + sidecar)
                try:
                    sst = os.lstat(side)
                except OSError:
                    continue
                if stat.S_ISREG(sst.st_mode):
                    items.append({
                        "category": "backups", "rule": name,
                        "name": side.name, "path": str(side),
                        "reason": "sidecar of %s" % fname,
                        "age_days": round(_age_days(sst, now), 2),
                        "size": sst.st_size, "kind": "file",
                        "mtime": sst.st_mtime,
                    })
    return items


def _iter_rule_candidates(base, pattern, recursive, depth=0):
    try:
        entries = sorted(os.scandir(base), key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        try:
            est = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        path = Path(entry.path)
        if stat.S_ISDIR(est.st_mode):
            if recursive and depth < 8 and not entry.name.startswith("."):
                yield from _iter_rule_candidates(path, pattern, recursive,
                                                 depth + 1)
            continue
        if stat.S_ISLNK(est.st_mode):
            continue
        if fnmatch.fnmatch(entry.name, pattern):
            yield path, est


def _plan_rules(cfg, now):
    items = []
    for idx, rule in enumerate(cfg.get("rules") or []):
        if not isinstance(rule, dict):
            raise RuntimeError("rules[%d] must be an object" % idx)
        name = rule.get("name") or "rule-%d" % idx
        raw_path = rule.get("path")
        if not raw_path:
            raise RuntimeError("rules[%s] missing path" % name)
        pattern = _validate_pattern(rule.get("pattern", rule.get("glob", "*")))
        kind = rule.get("type", "file")
        if kind not in ("file", "dir"):
            raise RuntimeError("rules[%s].type must be file or dir" % name)
        keep_days = int(rule.get("keep_days", 30))
        if keep_days < 0 or keep_days > MAX_AGE_DAYS:
            raise RuntimeError("rules[%s].keep_days out of range" % name)
        keep_count = rule.get("keep_count")
        if keep_count is not None:
            keep_count = int(keep_count)
            if keep_count < 0:
                raise RuntimeError("rules[%s].keep_count must be >= 0" % name)
        recursive = bool(rule.get("recursive", False))
        cutoff = now - keep_days * 86400
        p = Path(raw_path)
        base, st = _safe_base(p) if not (p.exists() and p.is_file()
                                         and not p.is_symlink()) else (p, None)
        candidates = []
        if st is None and p.exists() and not p.is_symlink() and p.is_file():
            est = os.lstat(p)
            if fnmatch.fnmatch(p.name, pattern):
                candidates.append((p, est))
        elif st is not None:
            for path, est in _iter_rule_candidates(base, pattern, recursive):
                if kind == "file" and not stat.S_ISREG(est.st_mode):
                    continue
                if kind == "dir" and not stat.S_ISDIR(est.st_mode):
                    continue
                candidates.append((path, est))
            if kind == "dir":
                # directory entries themselves (non-recursive) under base
                try:
                    entries = sorted(os.scandir(base), key=lambda e: e.name)
                except OSError:
                    entries = []
                for entry in entries:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISDIR(est.st_mode):
                        continue
                    if fnmatch.fnmatch(entry.name, pattern):
                        candidates.append((Path(entry.path), est))
        seen = set()
        uniq = []
        for path, est in sorted(candidates, key=lambda t: t[1].st_mtime,
                                reverse=True):
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            uniq.append((path, est))
        protected = set()
        if keep_count is not None:
            protected = {str(p) for p, _ in uniq[:keep_count]}
        for path, est in uniq:
            if str(path) in protected or est.st_mtime >= cutoff:
                continue
            items.append({
                "category": "rules", "rule": name, "name": path.name,
                "path": str(path),
                "reason": "rule %s: older than %d days" % (name, keep_days),
                "age_days": round(_age_days(est, now), 2),
                "size": _entry_size(path, est),
                "kind": "dir" if stat.S_ISDIR(est.st_mode) else "file",
                "mtime": est.st_mtime,
            })
    return items


def plan_cleanup(config, now=None):
    now = _now(now)
    items = []
    items.extend(_plan_spa(config, now))
    items.extend(_plan_backups(config, now))
    items.extend(_plan_rules(config, now))
    # de-duplicate by path (first rule wins)
    seen = set()
    dedup = []
    for item in items:
        if item["path"] in seen:
            continue
        seen.add(item["path"])
        dedup.append(item)
    return {"items": dedup, "now": now,
            "count": len(dedup),
            "bytes": sum(i["size"] for i in dedup)}


class Lock:
    def __init__(self, path):
        self.path = Path(path)
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            raise RuntimeError("lock busy: %s" % self.path)
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None
        return False


def _delete_item(item):
    path = Path(item["path"])
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError("refusing to delete symlink: %s" % path)
    if item["kind"] == "dir":
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError("expected directory: %s" % path)
        shutil.rmtree(path)
    else:
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError("expected regular file: %s" % path)
        path.unlink()


def run_cleanup(config, apply=False, now=None, out=print):
    plan = plan_cleanup(config, now=now)
    for item in plan["items"]:
        out("%s %s [%s] age=%.1fd size=%d -- %s" % (
            "REMOVE" if apply else "WOULD REMOVE",
            item["path"], item["category"], item["age_days"],
            item["size"], item["reason"]))
    out("summary: %d item(s), %d bytes" % (plan["count"], plan["bytes"]))
    if not apply:
        return {"planned": plan["count"], "removed": 0, "bytes": plan["bytes"],
                "items": plan["items"], "applied": False}
    if plan["count"] == 0:
        return {"planned": 0, "removed": 0, "bytes": 0,
                "items": [], "applied": False}
    lock_path = config.get("lock_file") or str(
        Path(tempfile.gettempdir()) / "yatterra-retention.lock")
    removed = 0
    errors = []
    freed = 0
    with Lock(lock_path):
        # Re-plan under lock so deletion never acts on a stale listing.
        plan = plan_cleanup(config, now=now)
        for item in plan["items"]:
            try:
                _delete_item(item)
                removed += 1
                freed += item["size"]
            except FileNotFoundError:
                continue
            except Exception as exc:
                errors.append({"path": item["path"], "error": str(exc)})
                out("warning: failed to remove %s: %s" % (item["path"], exc))
        audit_path = config.get("audit_log")
        if audit_path:
            try:
                p = Path(audit_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(p, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "removed": removed, "errors": errors,
                        "items": [i["path"] for i in plan["items"]],
                    }, ensure_ascii=False) + "\n")
                os.chmod(p, 0o600)
            except OSError as exc:
                out("audit log warning: %s" % exc)
    if errors:
        raise RuntimeError("retention cleanup had %d error(s)" % len(errors))
    out("removed %d item(s), freed %d bytes" % (removed, freed))
    return {"planned": plan["count"], "removed": removed, "bytes": freed,
            "items": plan["items"], "errors": errors, "applied": True}


def _config_from_args(args):
    if args.config:
        return load_config(args.config)
    env_cfg = os.environ.get("YATTERRA_RETENTION_CONFIG")
    if env_cfg:
        return load_config(env_cfg)
    cfg = {}
    if args.spa_staging:
        cfg["spa_staging"] = {"path": args.spa_staging,
                              "keep_releases": args.keep_releases}
    if args.backup_dir:
        cfg["backups"] = [
            {"name": "cli-%d" % i, "path": p,
             "keep_days": args.backup_keep_days, "glob": args.backup_glob}
            for i, p in enumerate(args.backup_dir)]
    if args.rule:
        cfg["rules"] = [json.loads(r) for r in args.rule]
    if args.lock_file:
        cfg["lock_file"] = args.lock_file
    if cfg:
        return cfg
    default = Path(os.environ.get("YATTERRA_ROOT") or str(REPO_ROOT)) / "retention.json"
    return load_config(default)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config")
    ap.add_argument("--spa-staging")
    ap.add_argument("--keep-releases", "--keep", dest="keep_releases",
                    type=int, default=5)
    ap.add_argument("--backup-dir", "--backups-dir", dest="backup_dir",
                    action="append", default=[])
    ap.add_argument("--backup-keep-days", "--days", dest="backup_keep_days",
                    type=int, default=14)
    ap.add_argument("--backup-glob", default="*")
    ap.add_argument("--rule", action="append", default=[],
                    help="JSON rule object (path/pattern/keep_days/type)")
    ap.add_argument("--lock-file")
    ap.add_argument("--check", action="store_true", help="dry-run (default)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    if args.check and args.apply:
        print("error: --check and --apply are mutually exclusive", file=sys.stderr)
        return 2
    try:
        cfg = _config_from_args(args)
        result = run_cleanup(cfg, apply=bool(args.apply))
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.as_json:
        printable = {k: v for k, v in result.items() if k != "items"}
        printable["items"] = [{k: i[k] for k in
                               ("path", "category", "reason", "age_days", "size")}
                              for i in result["items"]]
        print(json.dumps(printable, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
