#!/usr/bin/python3
"""Create a root-only, crash-consistent snapshot of Yatterra platform state.

Coverage:
  * top-level state files in YATTERRA_ROOT (json/conf/db/key/sqlite3, .env, .release)
  * top-level web/*.db (and web/*.sqlite3) without descending into web/.spa-staging
  * systemd unit configs, key scripts, and nginx/frp config files when present
  * SQLite databases via the online backup API, verified with PRAGMA integrity_check

The archive contains ``yatterra-state/SHA256SUMS`` with paths relative to
``yatterra-state/``.  A sidecar ``<archive>.sha256`` next to the archive also
uses only the archive basename so both remain verifiable after the archive (and
its sidecar) are moved elsewhere.
"""
import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

DEFAULT_ROOT = Path(os.environ.get("YATTERRA_ROOT") or str(Path(__file__).resolve().parents[1]))
DEFAULT_DEST = Path(os.environ.get(
    "YATTERRA_STATE_BACKUP_DIR", str(DEFAULT_ROOT / "backups" / "state")))
DEFAULT_KEEP_DAYS = 14

# Kept for compatibility with callers that patched module globals; run_backup()
# resolves YATTERRA_* environment variables at call time first.
ROOT = Path(os.environ.get("YATTERRA_ROOT", str(DEFAULT_ROOT)))
DEST = Path(os.environ.get("YATTERRA_STATE_BACKUP_DIR", str(DEFAULT_DEST)))
KEEP_DAYS = DEFAULT_KEEP_DAYS

ARCHIVE_ROOT = "yatterra-state"
STATE_SUFFIXES = {".json", ".conf", ".db", ".key", ".sqlite3", ".sqlite"}
STATE_NAMES = {".env", ".release", ".readiness-secret"}
SQLITE_SUFFIXES = {".db", ".sqlite3", ".sqlite"}
WEB_DB_SUFFIXES = {".db", ".sqlite3"}
SYSTEMD_SUFFIXES = {
    ".service", ".timer", ".socket", ".target", ".path", ".mount",
    ".automount", ".swap", ".slice", ".scope", ".device", ".netdev",
    ".network", ".conf",
}
SYSTEMD_ASSET_SUFFIXES = SYSTEMD_SUFFIXES | {".template"}
TARGET_NAMES = (
    "state",
    "harnesses",
    "kb_uploads",
    "podwatch_profiles",
    "secret_key",
    "readiness_secret",
    "release",
    "deploy_config",
    "systemd_assets",
)
DEFAULT_TARGETS = TARGET_NAMES
HOST_SYSTEMD_PREFIXES = ("yatterra", "mihomo", "sse-", "gpu-scheduler")
CONFIG_ENV = "YATTERRA_STATE_BACKUP_CONFIG"
SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh", ".pl", ".rb"}
CONFIG_SUFFIXES = {".conf", ".toml", ".ini", ".yaml", ".yml"}

EXCLUDED_NAME_SUFFIXES = (
    ".lock", ".tmp", ".part", ".swp", ".swx", "-wal", "-shm", "~")
DERIVED_EXCLUDED_NAMES = {
    "fleet_metrics.db",  # large sampled metrics history; rebuildable telemetry
}
SKIP_DIR_NAMES = {
    "__pycache__", ".git", ".spa-staging", "node_modules",
    ".venv", "venv", "backups",
}


def _is_excluded_name(name: str) -> bool:
    return name.startswith(".#") or name.endswith(EXCLUDED_NAME_SUFFIXES)


def _lstat(path: Path):
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_regular_file(path: Path) -> bool:
    st = _lstat(path)
    return bool(st is not None and stat.S_ISREG(st.st_mode))


def _is_real_dir(path: Path) -> bool:
    st = _lstat(path)
    return bool(st is not None and stat.S_ISDIR(st.st_mode))


def copy_sqlite(src: Path, dst: Path) -> None:
    """Snapshot a SQLite database through the backup API and verify the copy."""
    if not _is_regular_file(src):
        raise RuntimeError(f"sqlite source is not a regular file: {src}")
    uri = "file:" + quote(str(src), safe="/") + "?mode=ro"
    source = sqlite3.connect(uri, uri=True, timeout=30)
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
        rows = target.execute("PRAGMA integrity_check").fetchall()
        if rows != [("ok",)]:
            raise RuntimeError(
                f"sqlite integrity_check failed for {src}: {rows!r}")
    finally:
        target.close()
        source.close()
    os.chmod(dst, 0o600)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_plain(src: Path, dst: Path) -> str:
    """Copy a regular file with O_NOFOLLOW/O_EXCL and return its sha256."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(src, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {src}")
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb") as fsrc:
            fd = None  # ownership moved to fsrc
            out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(out_fd, "wb") as fdst:
                for chunk in iter(lambda: fsrc.read(1024 * 1024), b""):
                    digest.update(chunk)
                    fdst.write(chunk)
    finally:
        if fd is not None:
            os.close(fd)
    os.chmod(dst, 0o600)
    return digest.hexdigest()


def _iter_regular_files(base: Path, max_depth: int,
                        suffixes: set[str] | None) -> list[tuple[str, Path]]:
    """Safely walk ``base`` up to ``max_depth`` levels.

    Never follows directory or file symlinks and only returns regular files.
    Returned paths are relative POSIX paths sorted by name; ``max_depth=0``
    inspects direct children only.
    """
    found: list[tuple[str, Path]] = []
    if not _is_real_dir(base):
        return found

    def walk(directory: Path, rel_parts: list[str], depth: int) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if _is_excluded_name(name):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            rel = "/".join(rel_parts + [name])
            full = Path(entry.path)
            if stat.S_ISDIR(st.st_mode):
                if depth < max_depth and name not in SKIP_DIR_NAMES:
                    walk(full, rel_parts + [name], depth + 1)
            elif stat.S_ISREG(st.st_mode):
                if suffixes is None or Path(name).suffix in suffixes:
                    found.append((rel, full))

    walk(base, [], 0)
    found.sort(key=lambda item: item[0])
    return found


def _host_configs_enabled(root: Path) -> bool:
    flag = os.environ.get("YATTERRA_STATE_BACKUP_HOST_CONFIGS", "auto")
    flag = flag.strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    if flag in {"0", "false", "no", "off"}:
        return False
    try:
        return root.resolve() == DEFAULT_ROOT.resolve()
    except OSError:
        return False


def _load_backup_config(config=None):
    """Resolve optional JSON backup config (dict, path, or env)."""
    if config is None:
        env_cfg = os.environ.get(CONFIG_ENV)
        if not env_cfg:
            return {}
        config = env_cfg
    if isinstance(config, dict):
        return config
    path = Path(config)
    if not path.is_file():
        raise RuntimeError(f"missing backup config: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"invalid backup config {path}: {exc}") from None
    if not isinstance(data, dict):
        raise RuntimeError("backup config must be a JSON object")
    return data


def _resolve_targets(config):
    raw = config.get("include", config.get("targets"))
    if raw is None:
        env_raw = (os.environ.get("YATTERRA_STATE_BACKUP_TARGETS")
                   or os.environ.get("YATTERRA_STATE_BACKUP_INCLUDE"))
        raw = env_raw
    if raw is None:
        return list(DEFAULT_TARGETS)
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("backup targets must be a list or comma-separated string")
    targets = []
    for item in raw:
        name = str(item).strip()
        if not name:
            continue
        if name in ("all", "default"):
            for t in DEFAULT_TARGETS:
                if t not in targets:
                    targets.append(t)
            continue
        if name not in TARGET_NAMES:
            raise ValueError(f"unknown backup target: {name!r} "
                             f"(known: {', '.join(TARGET_NAMES)})")
        if name not in targets:
            targets.append(name)
    return targets


def _resolve_excludes(config):
    raw = config.get("exclude") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("backup exclude must be a list of patterns")
    return [str(x) for x in raw if str(x)]


def _add_targets(sources, root, targets, include_host_configs, exclude):
    """Add configured extra targets (harnesses/kb/podwatch/secrets/deploy/etc)."""
    def add(rel, path):
        rel = Path(rel).as_posix().lstrip("/")
        if not rel or rel in sources:
            return
        if any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat)
               for pat in exclude):
            return
        if _is_regular_file(path):
            sources[rel] = path

    def collect_dir(rel_base, base, depth, suffixes=None):
        for rel, full in _iter_regular_files(base, depth, suffixes):
            add(f"{rel_base}/{rel}", full)

    if "harnesses" in targets:
        collect_dir("harnesses", root / "harnesses", 4, None)

    if "kb_uploads" in targets:
        for sub in ("kb/uploads", "kb/uploads-public"):
            collect_dir(sub, root / sub, 4, None)

    if "podwatch_profiles" in targets:
        collect_dir("podwatch/profiles", root / "podwatch" / "profiles", 3, None)

    if "secret_key" in targets:
        for rel in ("web/secret.key", "secret.key"):
            add(rel, root / rel)

    if "readiness_secret" in targets:
        for rel in (".readiness-secret", "web/.readiness-secret"):
            add(rel, root / rel)

    if "release" in targets:
        for rel in (".release", "web/.release"):
            add(rel, root / rel)

    if "deploy_config" in targets:
        for rel in ("deploy/distributed/config.json",
                    "deploy/interconnect/config.json"):
            add(rel, root / rel)

    if "systemd_assets" in targets:
        collect_dir("systemd", root / "systemd", 3, SYSTEMD_ASSET_SUFFIXES)
        if include_host_configs:
            host_dir = Path("/etc/systemd/system")
            if _is_real_dir(host_dir):
                try:
                    entries = sorted(os.scandir(host_dir), key=lambda e: e.name)
                except OSError:
                    entries = []
                for entry in entries:
                    if not any(entry.name.startswith(p)
                               for p in HOST_SYSTEMD_PREFIXES):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode) and Path(entry.name).suffix in SYSTEMD_ASSET_SUFFIXES:
                        add(f"host/etc/systemd/system/{entry.name}",
                            Path(entry.path))
                    elif stat.S_ISDIR(st.st_mode) and entry.name.endswith(".service.d"):
                        for rel, full in _iter_regular_files(
                                Path(entry.path), 0, {".conf"}):
                            add(f"host/etc/systemd/system/{entry.name}/{rel}",
                                full)
    return sources


def _collect_sources(root: Path, include_host_configs: bool,
                     targets=None, config=None) -> dict[str, Path]:
    """Map archive-relative paths to source files without following symlinks."""
    if targets is None:
        targets = _resolve_targets(config or {})
    targets = set(targets)
    exclude = _resolve_excludes(config or {})
    sources: dict[str, Path] = {}

    def add(rel: str, path: Path) -> None:
        rel = Path(rel).as_posix().lstrip("/")
        if not rel or rel in sources:
            return
        if any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat)
               for pat in exclude):
            return
        if _is_regular_file(path):
            sources[rel] = path

    if "state" in targets:
        # Top-level state files (existing behavior plus *.sqlite3).
        if _is_real_dir(root):
            try:
                entries = sorted(os.scandir(root), key=lambda e: e.name)
            except OSError:
                entries = []
            for entry in entries:
                name = entry.name
                if _is_excluded_name(name):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                suffix = Path(name).suffix
                if suffix not in STATE_SUFFIXES and name not in STATE_NAMES:
                    continue
                add(name, Path(entry.path))

        # Top-level web/*.db only: never recurse into .spa-staging or other dirs.
        web = root / "web"
        if _is_real_dir(web):
            try:
                entries = sorted(os.scandir(web), key=lambda e: e.name)
            except OSError:
                entries = []
            for entry in entries:
                name = entry.name
                if _is_excluded_name(name) or name in DERIVED_EXCLUDED_NAMES:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if Path(name).suffix not in WEB_DB_SUFFIXES:
                    continue
                add(f"web/{name}", Path(entry.path))

        # systemd unit configs / drop-ins (bounded depth).
        for rel, full in _iter_regular_files(root / "systemd", 2,
                                             SYSTEMD_SUFFIXES):
            add(f"systemd/{rel}", full)

        # Key scripts (bounded depth, skips __pycache__ etc.).
        for rel, full in _iter_regular_files(root / "scripts", 1,
                                             SCRIPT_SUFFIXES):
            add(f"scripts/{rel}", full)

        # nginx/frp configs mirrored under ROOT (test fixtures or local overrides).
        for sub, depth in (("nginx", 1), ("frp", 1), ("etc/nginx", 1),
                           ("opt/frp", 0)):
            for rel, full in _iter_regular_files(root / sub, depth,
                                                 CONFIG_SUFFIXES):
                add(f"{sub}/{rel}", full)
        for name in ("nginx.conf", "frpc.toml", "frps.toml", "frp.toml"):
            add(name, root / name)

        # Host nginx/frp configs on the production host only (or explicit opt-in).
        if include_host_configs:
            for rel, path in (
                ("host/etc/nginx/nginx.conf", Path("/etc/nginx/nginx.conf")),
                ("host/etc/frp/frpc.toml", Path("/etc/frp/frpc.toml")),
                ("host/etc/frp/frps.toml", Path("/etc/frp/frps.toml")),
            ):
                add(rel, path)
            for base, prefix, suffixes in (
                (Path("/etc/nginx/conf.d"), "host/etc/nginx/conf.d", {".conf"}),
                (Path("/etc/nginx/sites-available"),
                 "host/etc/nginx/sites-available", {".conf"}),
                (Path("/etc/frp"), "host/etc/frp", CONFIG_SUFFIXES),
                (Path("/opt/frp"), "host/opt/frp", CONFIG_SUFFIXES),
            ):
                for rel, full in _iter_regular_files(base, 0, suffixes):
                    add(f"{prefix}/{rel}", full)

    _add_targets(sources, root, targets, include_host_configs, exclude)
    return sources


def _write_sha256sums(snap: Path, manifest: dict[str, str]) -> None:
    sums_path = snap / "SHA256SUMS"
    lines = [f"{manifest[rel]}  {rel}\n" for rel in sorted(manifest)]
    with open(sums_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.writelines(lines)
    os.chmod(sums_path, 0o600)


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _unique_targets(dest: Path, stamp: str) -> tuple[Path, Path]:
    """Pick archive + sidecar names, never reusing an existing target."""
    index = 0
    while True:
        suffix = "" if index == 0 else f"-{index}"
        stem = f"yatterra-state-{stamp}{suffix}"
        archive = dest / f"{stem}.tar.gz"
        sidecar = dest / f"{archive.name}.sha256"
        if not os.path.lexists(archive) and not os.path.lexists(sidecar):
            return archive, sidecar
        index += 1


def _prune_old_backups(dest: Path, keep_days: int,
                       current_archive: Path) -> list[str]:
    cutoff = time.time() - keep_days * 86400
    removed: list[str] = []
    try:
        entries = list(os.scandir(dest))
    except OSError:
        return removed
    for entry in entries:
        name = entry.name
        if not (name.startswith("yatterra-state-")
                and name.endswith(".tar.gz")):
            continue
        full = Path(entry.path)
        if full == current_archive:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
            continue
        try:
            full.unlink()
            removed.append(name)
        except OSError as exc:
            print(f"warning: failed to remove {name}: {exc}", file=sys.stderr)
            continue
        sidecar = dest / f"{name}.sha256"
        try:
            side = os.lstat(sidecar)
            if stat.S_ISREG(side.st_mode):
                sidecar.unlink()
                removed.append(sidecar.name)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"warning: failed to remove {sidecar.name}: {exc}",
                  file=sys.stderr)
    return removed


def _resolve_keep_days(value=None) -> int:
    if value is None:
        raw = os.environ.get("YATTERRA_STATE_BACKUP_KEEP_DAYS")
        if raw is None:
            value = KEEP_DAYS
        else:
            value = raw
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(
            f"invalid YATTERRA_STATE_BACKUP_KEEP_DAYS: {value!r}") from None
    if days < 0:
        raise ValueError(
            f"invalid YATTERRA_STATE_BACKUP_KEEP_DAYS: {value!r}")
    return days


def _resolve_control_db_dump(config):
    raw = (config or {}).get("control_db_dump")
    if raw is None or raw is False:
        return None
    if raw is True:
        raise RuntimeError("control_db_dump requires a command")
    if isinstance(raw, str):
        return {"command": shlex.split(raw)}
    if isinstance(raw, (list, tuple)):
        return {"command": [str(x) for x in raw]}
    if not isinstance(raw, dict):
        raise RuntimeError("control_db_dump must be an object, list or string")
    if raw.get("enabled") is False:
        return None
    cmd = raw.get("command", raw.get("cmd"))
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
    if not cmd:
        raise RuntimeError("control_db_dump.command is required")
    hook = dict(raw)
    hook["command"] = [str(x) for x in cmd]
    return hook


def _run_control_db_dump(hook, snap: Path, manifest: dict[str, str]) -> None:
    """Run optional control DB dump hook into the snapshot (0600)."""
    rel = hook.get("archive_path") or ("control-db/" + hook.get(
        "filename", "control-db.dump"))
    rel = Path(str(rel)).as_posix().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise RuntimeError(f"unsafe control_db_dump path: {rel!r}")
    dest = snap / rel
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    cmd = list(hook["command"])
    env = dict(os.environ)
    for key, value in (hook.get("env") or {}).items():
        if value is None:
            env.pop(str(key), None)
        else:
            env[str(key)] = str(value)
    timeout = hook.get("timeout", 600)
    allow_failure = bool(hook.get("allow_failure") or hook.get("optional"))
    uses_out = any("{out}" in arg for arg in cmd)
    try:
        if uses_out:
            resolved = [arg.replace("{out}", str(dest)) for arg in cmd]
            proc = subprocess.run(resolved, capture_output=True, text=True,
                                  env=env, timeout=timeout)
            if proc.returncode != 0:
                raise RuntimeError(f"control_db_dump failed rc={proc.returncode}")
            if not _is_regular_file(dest):
                raise RuntimeError("control_db_dump did not create output file")
        else:
            proc = subprocess.run(cmd, capture_output=True, env=env,
                                  timeout=timeout)
            if proc.returncode != 0:
                raise RuntimeError(f"control_db_dump failed rc={proc.returncode}")
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(proc.stdout)
    except Exception as exc:
        if allow_failure:
            print(f"warning: control_db_dump skipped: {exc}", file=sys.stderr)
            return
        raise RuntimeError(f"control_db_dump hook failed: {exc}") from None
    os.chmod(dest, 0o600)
    manifest[rel] = _sha256_file(dest)


def _run_backup_locked(root: Path, dest: Path, keep_days: int,
                       config=None, targets=None) -> dict:
    config = config or {}
    if targets is None:
        targets = _resolve_targets(config)
    sources = _collect_sources(root, _host_configs_enabled(root), targets, config)
    if not sources:
        raise RuntimeError("no state files found")

    stamp = _stamp()
    tmp_archive: Path | None = None
    tmp_sidecar: Path | None = None
    final_archive: Path | None = None
    final_sidecar: Path | None = None

    try:
        with tempfile.TemporaryDirectory(prefix=".snapshot-",
                                         dir=dest) as tmp:
            snap = Path(tmp) / "snapshot"
            snap.mkdir(mode=0o700)
            manifest: dict[str, str] = {}
            for rel in sorted(sources):
                src = sources[rel]
                dst = snap / rel
                dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if Path(rel).suffix in SQLITE_SUFFIXES:
                    copy_sqlite(src, dst)
                    manifest[rel] = _sha256_file(dst)
                else:
                    manifest[rel] = _copy_plain(src, dst)
                os.chmod(dst, 0o600)
            hook = _resolve_control_db_dump(config)
            if hook is not None:
                _run_control_db_dump(hook, snap, manifest)
            _write_sha256sums(snap, manifest)

            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{stamp}.", suffix=".tar.gz.tmp", dir=dest)
            os.close(fd)
            tmp_archive = Path(tmp_name)
            with tarfile.open(tmp_archive, "w:gz", compresslevel=3) as tar:
                tar.add(snap, arcname=ARCHIVE_ROOT)
            os.chmod(tmp_archive, 0o600)
            archive_digest = _sha256_file(tmp_archive)

            final_archive, final_sidecar = _unique_targets(dest, stamp)

            fd, sidecar_name = tempfile.mkstemp(
                prefix=f".{stamp}.", suffix=".sha256.tmp", dir=dest)
            os.close(fd)
            tmp_sidecar = Path(sidecar_name)
            with open(tmp_sidecar, "w", encoding="ascii", newline="\n") as fh:
                fh.write(f"{archive_digest}  {final_archive.name}\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_sidecar, 0o600)

            # Publish both files atomically; roll back the archive if the
            # sidecar cannot be put in place so no half pair is left behind.
            os.replace(tmp_archive, final_archive)
            tmp_archive = None
            try:
                os.replace(tmp_sidecar, final_sidecar)
                tmp_sidecar = None
            except BaseException:
                try:
                    final_archive.unlink()
                except OSError:
                    pass
                final_archive = None
                raise
    finally:
        for leftover in (tmp_archive, tmp_sidecar):
            if leftover is not None:
                try:
                    leftover.unlink()
                except OSError:
                    pass

    removed = _prune_old_backups(dest, keep_days, final_archive)
    return {
        "archive": final_archive,
        "sha256_file": final_sidecar,
        "sha256": archive_digest,
        "files": len(manifest),
        "manifest": manifest,
        "removed": removed,
        "skipped": False,
    }


def _resolve_root(root=None):
    if root is None:
        env_root = os.environ.get("YATTERRA_ROOT")
        return Path(env_root) if env_root is not None else Path(ROOT)
    return Path(root)


def _resolve_dest(dest=None):
    if dest is None:
        env_dest = os.environ.get("YATTERRA_STATE_BACKUP_DIR")
        return Path(env_dest) if env_dest is not None else Path(DEST)
    return Path(dest)


def run_backup(root=None, dest=None, keep_days=None, config=None) -> dict:
    """Run one snapshot.  ``None`` arguments resolve YATTERRA_* env vars."""
    root_path = _resolve_root(root)
    dest_path = _resolve_dest(dest)
    keep_days_val = _resolve_keep_days(keep_days)
    cfg = _load_backup_config(config)
    targets = _resolve_targets(cfg)
    _resolve_excludes(cfg)

    old_umask = os.umask(0o077)
    try:
        dest_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = dest_path / ".backup.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "a+") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("another backup is running", file=sys.stderr)
                return {"skipped": True, "reason": "lock-busy"}
            return _run_backup_locked(root_path, dest_path, keep_days_val,
                                      config=cfg, targets=targets)
    finally:
        os.umask(old_umask)


def run_dry_run(root=None, config=None, out=print) -> dict:
    """List what would be backed up without creating dest/lock/archive."""
    root_path = _resolve_root(root)
    cfg = _load_backup_config(config)
    targets = _resolve_targets(cfg)
    sources = _collect_sources(root_path, _host_configs_enabled(root_path),
                               targets, cfg)
    entries = []
    total = 0
    for rel in sorted(sources):
        st = os.lstat(sources[rel])
        size = int(st.st_size)
        total += size
        entries.append({"path": rel, "size": size})
        out(f"{rel}\t{size}")
    out(f"dry-run: {len(entries)} file(s), {total} byte(s); targets={','.join(targets)}")
    return {"files": entries, "count": len(entries), "bytes": total,
            "targets": targets}


def _parse_sha256sums_text(text):
    manifest = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        if "  " not in line:
            raise RuntimeError(f"malformed SHA256SUMS line: {line!r}")
        digest, rel = line.split("  ", 1)
        if not re_full_hex(digest):
            raise RuntimeError(f"invalid digest in SHA256SUMS: {digest!r}")
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise RuntimeError(f"unsafe path in SHA256SUMS: {rel!r}")
        posix = rel_path.as_posix().lstrip("/")
        if posix in manifest:
            raise RuntimeError(f"duplicate path in SHA256SUMS: {rel!r}")
        manifest[posix] = digest
    return manifest


def re_full_hex(value):
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value.lower())


def verify_archive(archive, sidecar=None) -> dict:
    """Verify sidecar digest + tar structure + internal SHA256SUMS hashes."""
    archive = Path(archive)
    if not _is_regular_file(archive):
        raise RuntimeError(f"archive not found or not a regular file: {archive}")
    sidecar_path = (Path(sidecar) if sidecar
                    else archive.with_name(archive.name + ".sha256"))
    if not _is_regular_file(sidecar_path):
        raise RuntimeError(f"missing sidecar: {sidecar_path}")
    lines = sidecar_path.read_text(encoding="ascii").splitlines()
    if not lines:
        raise RuntimeError("empty sidecar")
    parts = lines[0].split()
    if len(parts) < 2 or not re_full_hex(parts[0]):
        raise RuntimeError("malformed sidecar")
    expected_digest, listed_name = parts[0], parts[1]
    actual_digest = _sha256_file(archive)
    if actual_digest != expected_digest:
        raise RuntimeError(
            f"sidecar digest mismatch for {archive.name}: expected "
            f"{expected_digest}, got {actual_digest}")
    if listed_name != archive.name:
        raise RuntimeError(
            f"sidecar lists {listed_name!r} but archive is {archive.name!r}")
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            files = {}
            sums_member = None
            prefix = ARCHIVE_ROOT + "/"
            for m in members:
                name = m.name
                if name.startswith("/") or ".." in Path(name).parts:
                    raise RuntimeError(f"unsafe tar member: {name!r}")
                if not (m.isfile() or m.isdir()):
                    raise RuntimeError(f"unexpected non-regular tar member: {name!r}")
                if not (name == ARCHIVE_ROOT or name.startswith(prefix)):
                    raise RuntimeError(f"member outside {ARCHIVE_ROOT}/: {name!r}")
                if m.isfile():
                    rel = name[len(prefix):] if name.startswith(prefix) else ""
                    if rel == "SHA256SUMS":
                        sums_member = m
                    else:
                        files[rel] = m
            if sums_member is None:
                raise RuntimeError("archive missing SHA256SUMS")
            fh = tar.extractfile(sums_member)
            if fh is None:
                raise RuntimeError("cannot read SHA256SUMS")
            manifest = _parse_sha256sums_text(
                fh.read().decode("utf-8"))
            if not manifest:
                raise RuntimeError("SHA256SUMS is empty")
            if set(manifest) != set(files):
                missing = sorted(set(manifest) - set(files))
                extra = sorted(set(files) - set(manifest))
                raise RuntimeError(
                    f"manifest mismatch: missing={missing[:5]} extra={extra[:5]}")
            for rel, digest in manifest.items():
                fh = tar.extractfile(files[rel])
                if fh is None:
                    raise RuntimeError(f"cannot read {rel}")
                h = hashlib.sha256()
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
                if h.hexdigest() != digest:
                    raise RuntimeError(f"hash mismatch for {rel}")
    except tarfile.TarError as exc:
        raise RuntimeError(f"invalid tar archive: {exc}") from None
    return {"ok": True, "archive": str(archive), "sidecar": str(sidecar_path),
            "sha256": actual_digest, "files": len(manifest),
            "bytes": archive.stat().st_size}


def _latest_archive(dest=None):
    dest_path = _resolve_dest(dest)
    if not dest_path.is_dir():
        raise RuntimeError(f"backup destination does not exist: {dest_path}")
    archives = [p for p in dest_path.glob("yatterra-state-*.tar.gz")
                if _is_regular_file(p)]
    if not archives:
        raise RuntimeError(f"no yatterra-state archive found in {dest_path}")
    archives.sort(key=lambda p: (p.stat().st_mtime, p.name))
    return archives[-1]


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", help="JSON backup config (targets/excludes/control_db_dump)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list source manifest without writing anything")
    ap.add_argument("--verify", nargs="?", const="__latest__", metavar="ARCHIVE",
                    help="verify archive (+ .sha256 + SHA256SUMS); default latest")
    ap.add_argument("--dest", help="override backup destination directory")
    ap.add_argument("--keep-days", type=int)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    if args.verify is not None:
        try:
            archive = (_latest_archive(args.dest)
                       if args.verify == "__latest__" else args.verify)
            result = verify_archive(archive)
        except Exception as exc:
            print(f"verify failed: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"verify ok: {Path(result['archive']).name} "
                  f"files={result['files']}")
        return 0

    if args.dry_run:
        try:
            lines = []
            result = run_dry_run(config=args.config, out=lines.append)
        except Exception as exc:
            print(f"dry-run failed: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            for line in lines:
                print(line)
        return 0

    try:
        result = run_backup(dest=args.dest, keep_days=args.keep_days,
                            config=args.config)
    except Exception as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    if result.get("skipped"):
        return 0
    if args.as_json:
        printable = {k: v for k, v in result.items()
                     if k not in ("manifest", "archive", "sha256_file")}
        printable["archive"] = str(result["archive"])
        printable["sha256_file"] = str(result["sha256_file"])
        print(json.dumps(printable, ensure_ascii=False, sort_keys=True))
    else:
        print(f"backup completed: {result['archive'].name} "
              f"files={result['files']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
