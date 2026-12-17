#!/usr/bin/python3
"""Generalized certificate sync/check (formerly /opt/ssemarket-internal/sync_cert.sh).

Fetches a PEM bundle from a configurable source (command or file), splits
fullchain/private key, validates expiry via openssl, then either prints a
dry-run diff (default/--check) or with --apply performs a locked, backed-up,
validated install + reload with rollback on failure.

All hosts, paths, ports, keys and commands come from a JSON config; secrets
are never logged. Failure on --apply is appended to an audit log and can be
pushed via a configured notify command.

Usage:
  cert_sync.py --config CFG [--check|--apply] [--json]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_REL = "deploy/interconnect/config.json"


def run_cmd(cmd, input_text=None, check=True, env=None, cwd=None):
    proc = subprocess.run(list(cmd), input=input_text, text=True,
                          capture_output=True, env=env, cwd=cwd)
    if check and proc.returncode != 0:
        raise RuntimeError(
            "command failed (%d): %s\n%s\n%s" % (
                proc.returncode, " ".join(str(c) for c in cmd),
                proc.stdout.strip()[:500], proc.stderr.strip()[:500]))
    return proc


def resolve_config_path(explicit=None):
    if explicit:
        return Path(explicit)
    env = os.environ.get("YATTERRA_INTERCONNECT_CONFIG")
    if env:
        return Path(env)
    return REPO_ROOT / DEFAULT_CONFIG_REL


def load_config(path):
    p = Path(path)
    if not p.is_file():
        raise RuntimeError("missing interconnect config: %s" % p)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("invalid interconnect config %s: %s" % (p, exc))
    if not isinstance(cfg, dict):
        raise RuntimeError("interconnect config must be a JSON object")
    section = cfg.get("cert_sync")
    if not isinstance(section, dict):
        raise RuntimeError("config missing cert_sync section")
    cfg["_path"] = str(p)
    return cfg


def split_bundle(text, separator="---SPLIT---"):
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sep = separator.strip()
    try:
        idx = next(i for i, line in enumerate(lines) if line.strip() == sep)
    except StopIteration:
        raise RuntimeError("bundle missing separator line %r" % sep)
    full = "\n".join(lines[:idx]).strip() + "\n"
    key = "\n".join(lines[idx + 1:]).strip() + "\n"
    if "-----BEGIN CERTIFICATE-----" not in full or "-----END CERTIFICATE-----" not in full:
        raise RuntimeError("bundle fullchain is not a PEM certificate chain")
    if "PRIVATE KEY-----" not in key or "-----BEGIN" not in key:
        raise RuntimeError("bundle private key is not PEM")
    return full, key


def _openssl_cmd(config):
    raw = config.get("openssl", "openssl")
    return list(raw) if isinstance(raw, (list, tuple)) else [str(raw)]


def check_cert_bundle(config, full_text, key_text, runner=run_cmd):
    """Validate PEM bundle, key match and expiry. Returns metadata dict."""
    openssl = _openssl_cmd(config)
    min_days = int(config.get("min_valid_days", 30))
    warn_days = int(config.get("warn_days", 7))
    if min_days < 0 or warn_days < 0:
        raise RuntimeError("min_valid_days/warn_days must be >= 0")
    with tempfile.TemporaryDirectory(prefix="yatterra-cert-") as tmp:
        full_p = Path(tmp) / "fullchain.pem"
        key_p = Path(tmp) / "privkey.pem"
        full_p.write_text(full_text, encoding="utf-8")
        key_p.write_text(key_text, encoding="utf-8")
        os.chmod(full_p, 0o600)
        os.chmod(key_p, 0o600)
        cert_pub = runner(openssl + ["x509", "-in", str(full_p), "-noout",
                                     "-pubkey"], check=False)
        key_pub = runner(openssl + ["pkey", "-in", str(key_p), "-pubout"],
                         check=False)
        if cert_pub.returncode != 0 or key_pub.returncode != 0:
            raise RuntimeError("openssl failed to parse certificate/key")
        if cert_pub.stdout.strip() != key_pub.stdout.strip():
            raise RuntimeError("private key does not match certificate")
        end_proc = runner(openssl + ["x509", "-in", str(full_p), "-noout",
                                     "-enddate"], check=False)
        enddate = end_proc.stdout.strip() if end_proc.returncode == 0 else ""
        valid_min = runner(openssl + [
            "x509", "-in", str(full_p), "-noout", "-checkend",
            str(min_days * 86400)], check=False).returncode == 0
        valid_warn = runner(openssl + [
            "x509", "-in", str(full_p), "-noout", "-checkend",
            str(warn_days * 86400)], check=False).returncode == 0
    if not valid_min:
        raise RuntimeError(
            "certificate is invalid or expires within %d days (min_valid_days) "
            "%s" % (min_days, enddate))
    return {"enddate": enddate, "valid_min_days": valid_min,
            "within_warn_days": not valid_warn,
            "sha256_fullchain": hashlib.sha256(full_text.encode()).hexdigest(),
            "sha256_key": hashlib.sha256(key_text.encode()).hexdigest()}


def _read_source(spec, runner):
    if not isinstance(spec, dict):
        raise RuntimeError("cert_sync.source must be an object")
    if spec.get("file"):
        try:
            return Path(spec["file"]).read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError("cannot read cert source file: %s" % exc)
    cmd = spec.get("cmd")
    if not cmd:
        raise RuntimeError("cert_sync.source needs 'file' or 'cmd'")
    return runner(cmd, check=True).stdout


class Lock:
    def __init__(self, path):
        self.path = Path(path)
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            import fcntl
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            raise RuntimeError("lock busy: %s" % self.path)
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                import fcntl
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None
        return False


def _read_maybe(path, prefix, runner):
    if not prefix:
        try:
            return Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
    proc = runner(list(prefix) + ["cat", str(path)], check=False)
    return proc.stdout if proc.returncode == 0 else None


def _write_atomic(path, text, prefix, runner, mode):
    if prefix:
        fd, tmp = tempfile.mkstemp(prefix=".yatterra-cert-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp, mode)
            runner(list(prefix) + ["install", "-m", "%04o" % mode, tmp,
                                   str(path)], check=True)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".yatterra-cert-", suffix=".tmp",
                               dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _backup_pair(paths, backup_dir, prefix, runner, stamp, name):
    bdir = Path(backup_dir)
    if prefix:
        runner(list(prefix) + ["install", "-d", "-m", "0700", str(bdir)],
               check=True)
    else:
        bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = {}
    for label, path in paths.items():
        if prefix:
            exists = runner(list(prefix) + ["test", "-e", str(path)],
                            check=False).returncode == 0
            if not exists:
                saved[label] = None
                continue
            dst = bdir / ("%s-%s.%s.bak" % (name, label, stamp))
            runner(list(prefix) + ["cp", "-a", str(path), str(dst)], check=True)
        else:
            p = Path(path)
            if not p.exists():
                saved[label] = None
                continue
            dst = bdir / ("%s-%s.%s.bak" % (name, label, stamp))
            import shutil
            shutil.copy2(p, dst)
            os.chmod(dst, 0o600)
        saved[label] = str(dst)
    return saved


def _audit(config, record, out=None):
    log_path = (config.get("cert_sync") or {}).get("audit_log")
    if not log_path:
        return
    try:
        p = Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        os.chmod(p, 0o600)
    except OSError as exc:
        if out:
            out("audit log warning: %s" % exc)


def _notify(config, message, runner):
    cmd = (config.get("cert_sync") or {}).get("notify_cmd")
    if not cmd:
        return
    try:
        runner(list(cmd) + [message], check=False)
    except Exception:
        pass


def _mode(value, default):
    if value is None:
        return default
    if isinstance(value, int):
        return value
    return int(str(value), 8)


def run_sync(config, apply=False, runner=run_cmd, out=print):
    cs = config.get("cert_sync")
    if not isinstance(cs, dict):
        raise RuntimeError("config missing cert_sync section")
    separator = cs.get("separator", "---SPLIT---")
    bundle = _read_source(cs.get("source"), runner)
    full_text, key_text = split_bundle(bundle, separator)
    meta = check_cert_bundle(cs, full_text, key_text, runner)
    if meta.get("within_warn_days"):
        out("warning: certificate expires within warn_days=%s (%s)"
            % (cs.get("warn_days", 7), meta.get("enddate", "")))
    out("bundle ok: %s" % meta.get("enddate", ""))
    out("  fullchain sha256=%s..." % meta["sha256_fullchain"][:16])
    out("  key       sha256=%s..." % meta["sha256_key"][:16])

    targets = cs.get("targets")
    if not isinstance(targets, list) or not targets:
        raise RuntimeError("cert_sync.targets must be a non-empty list")
    full_mode = _mode(cs.get("fullchain_mode"), 0o644)
    key_mode = _mode(cs.get("key_mode"), 0o600)

    plans = []
    for tgt in targets:
        if not isinstance(tgt, dict):
            raise RuntimeError("invalid cert_sync target")
        name = tgt.get("name") or Path(tgt.get("fullchain", "target")).name
        full_path = tgt.get("fullchain")
        key_path = tgt.get("key")
        if not full_path or not key_path:
            raise RuntimeError("target %s needs fullchain and key paths" % name)
        prefix = list(tgt.get("privileged_prefix") or [])
        old_full = _read_maybe(full_path, prefix, runner)
        old_key = _read_maybe(key_path, prefix, runner)
        changed = (old_full != full_text) or (old_key != key_text)
        plans.append({"target": tgt, "name": name, "prefix": prefix,
                      "old_full": old_full, "old_key": old_key,
                      "changed": changed})
        out("target %s: %s (%s, %s)" % (
            name, "changed" if changed else "unchanged", full_path, key_path))
        if changed and old_full is not None and old_key is not None:
            old_fh = hashlib.sha256(old_full.encode()).hexdigest()[:16]
            old_kh = hashlib.sha256(old_key.encode()).hexdigest()[:16]
            out("  --- current:%s\n  +++ bundle:%s\n"
                "  - fullchain=%s key=%s\n  + fullchain=%s key=%s" % (
                    full_path, full_path, old_fh, old_kh,
                    meta["sha256_fullchain"][:16], meta["sha256_key"][:16]))

    any_changed = any(p["changed"] for p in plans)
    if not apply:
        return {"changed": [p["name"] for p in plans if p["changed"]],
                "enddate": meta.get("enddate", ""), "applied": False}

    if not any_changed:
        out("certificates already up to date")
        return {"changed": [], "enddate": meta.get("enddate", ""),
                "applied": False}

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    lock_path = cs.get("lock_file") or "/run/lock/yatterra-cert-sync.lock"
    backup_dir = cs.get("backup_dir") or "/var/backups/yatterra-interconnect/cert-sync"
    changed_names = []
    try:
        with Lock(lock_path):
            rollback = []
            try:
                for plan in plans:
                    if not plan["changed"]:
                        continue
                    tgt = plan["target"]
                    changed_names.append(plan["name"])
                    saved = _backup_pair(
                        {"fullchain": tgt["fullchain"], "key": tgt["key"]},
                        backup_dir, plan["prefix"], runner, stamp, plan["name"])

                    def make_restore(plan=plan, saved=saved):
                        def restore():
                            for label, path, mode in (
                                ("fullchain", plan["target"]["fullchain"], full_mode),
                                ("key", plan["target"]["key"], key_mode),
                            ):
                                bak = saved.get(label)
                                if bak is not None:
                                    prev = _read_maybe(bak, plan["prefix"], runner)
                                    if prev is not None:
                                        _write_atomic(path, prev, plan["prefix"],
                                                      runner, mode)
                        return restore

                    # Register rollback before the first write so a failure
                    # after updating fullchain restores the whole pair.
                    rollback.append((plan["name"], make_restore(), plan))
                    _write_atomic(tgt["fullchain"], full_text, plan["prefix"],
                                  runner, full_mode)
                    _write_atomic(tgt["key"], key_text, plan["prefix"],
                                  runner, key_mode)
                    validate = tgt.get("validate_cmd")
                    if validate:
                        runner(list(plan["prefix"]) + list(validate), check=True)
                    reload_cmd = tgt.get("reload_cmd")
                    if reload_cmd:
                        runner(list(plan["prefix"]) + list(reload_cmd),
                               check=True)
            except Exception:
                for _name, restore, plan in reversed(rollback):
                    try:
                        restore()
                        reload_cmd = plan["target"].get("reload_cmd")
                        if reload_cmd:
                            runner(list(plan["prefix"]) + list(reload_cmd),
                                   check=False)
                    except Exception as exc:  # pragma: no cover
                        out("rollback warning: %s" % exc)
                raise
    except Exception as exc:
        _audit(config, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "ok": False, "changed": changed_names, "error": str(exc)[:500],
        }, out)
        _notify(config, "yatterra cert_sync failed: %s" % str(exc)[:300], runner)
        raise
    _audit(config, {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ok": True, "changed": changed_names,
        "enddate": meta.get("enddate", ""),
    }, out)
    out("certificates updated and reloaded: %s" % ", ".join(changed_names))
    return {"changed": changed_names, "enddate": meta.get("enddate", ""),
            "applied": True}


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config")
    ap.add_argument("--check", action="store_true", help="dry-run (default)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    if args.check and args.apply:
        print("error: --check and --apply are mutually exclusive", file=sys.stderr)
        return 2
    try:
        cfg = load_config(resolve_config_path(args.config))
        result = run_sync(cfg, apply=bool(args.apply))
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
