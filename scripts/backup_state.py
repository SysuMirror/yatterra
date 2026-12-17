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
import fcntl
import hashlib
import os
import sqlite3
import stat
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
STATE_NAMES = {".env", ".release"}
SQLITE_SUFFIXES = {".db", ".sqlite3", ".sqlite"}
WEB_DB_SUFFIXES = {".db", ".sqlite3"}
SYSTEMD_SUFFIXES = {
    ".service", ".timer", ".socket", ".target", ".path", ".mount",
    ".automount", ".swap", ".slice", ".scope", ".device", ".netdev",
    ".network", ".conf",
}
SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh", ".pl", ".rb"}
CONFIG_SUFFIXES = {".conf", ".toml", ".ini", ".yaml", ".yml"}

EXCLUDED_NAME_SUFFIXES = (".lock", ".tmp", ".part", ".swp", ".swx", "~")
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


def _collect_sources(root: Path, include_host_configs: bool) -> dict[str, Path]:
    """Map archive-relative paths to source files without following symlinks."""
    sources: dict[str, Path] = {}

    def add(rel: str, path: Path) -> None:
        rel = Path(rel).as_posix().lstrip("/")
        if not rel or rel in sources:
            return
        if _is_regular_file(path):
            sources[rel] = path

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


def _run_backup_locked(root: Path, dest: Path, keep_days: int) -> dict:
    sources = _collect_sources(root, _host_configs_enabled(root))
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


def run_backup(root=None, dest=None, keep_days=None) -> dict:
    """Run one snapshot.  ``None`` arguments resolve YATTERRA_* env vars."""
    if root is None:
        env_root = os.environ.get("YATTERRA_ROOT")
        root_path = Path(env_root) if env_root is not None else Path(ROOT)
    else:
        root_path = Path(root)
    if dest is None:
        env_dest = os.environ.get("YATTERRA_STATE_BACKUP_DIR")
        dest_path = Path(env_dest) if env_dest is not None else Path(DEST)
    else:
        dest_path = Path(dest)
    keep_days_val = _resolve_keep_days(keep_days)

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
            return _run_backup_locked(root_path, dest_path, keep_days_val)
    finally:
        os.umask(old_umask)


def main(argv=None) -> int:
    try:
        result = run_backup()
    except Exception as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    if result.get("skipped"):
        return 0
    print(f"backup completed: {result['archive'].name} "
          f"files={result['files']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
