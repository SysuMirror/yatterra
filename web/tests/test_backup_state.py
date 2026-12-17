"""Functional tests for scripts/backup_state.py using temp ROOT/DEST env."""
import fcntl
import hashlib
import importlib.util
import os
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BACKUP_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_state.py"
_spec = importlib.util.spec_from_file_location("backup_state_under_test",
                                               BACKUP_SCRIPT)
backup_state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup_state)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_sqlite(path: Path, values) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE items(v TEXT)")
        conn.executemany("INSERT INTO items(v) VALUES (?)",
                         [(v,) for v in values])
        conn.commit()
    finally:
        conn.close()


def _extract_files(archive: Path, dest: Path) -> set[str]:
    names = set()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            names.add(member.name)
            if member.isfile():
                target = dest / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                with open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                os.chmod(target, member.mode)
    return names


class BackupStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "root"
        self.dest = base / "dest"
        self.outside = base / "outside"
        self.root.mkdir()
        self.dest.mkdir()
        self.outside.mkdir()
        self._env = mock.patch.dict(os.environ, {
            "YATTERRA_ROOT": str(self.root),
            "YATTERRA_STATE_BACKUP_DIR": str(self.dest),
            "YATTERRA_STATE_BACKUP_KEEP_DAYS": "14",
            "YATTERRA_STATE_BACKUP_HOST_CONFIGS": "0",
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def _write(self, rel: str, content: str = "x") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _build_fixture(self) -> None:
        outside_file = self.outside / "secret.json"
        outside_file.write_text('{"secret": true}', encoding="utf-8")
        _make_sqlite(self.outside / "secret.db", ["outside"])

        self._write("agent_history.json", '{"ok": true}')
        self._write(".env", "KEY=value\n")
        self._write("groups.json", '{"groups": {}}')
        self._write("groups.json.lock", "")
        self._write("agent_history.json.tmp", "partial")
        _make_sqlite(self.root / "runtime.sqlite3", ["alpha", "beta"])
        (self.root / "empty.db").write_bytes(b"")

        # Non-regular files must be skipped without hanging.
        os.mkfifo(self.root / "pipe.json")
        os.symlink(outside_file, self.root / "evil.json")

        # web/*.db only; .spa-staging and symlinks/temp files stay out.
        _make_sqlite(self.root / "web" / "pwa_alerts.db", ["alert"])
        (self.root / "web" / ".spa-staging").mkdir(parents=True)
        _make_sqlite(self.root / "web" / ".spa-staging" / "hidden.db",
                     ["hidden"])
        (self.root / "web" / "pwa_alerts.db-wal").write_bytes(b"wal")
        (self.root / "web" / "pwa_alerts.db-shm").write_bytes(b"shm")
        (self.root / "web" / "pwa_alerts.db.lock").write_bytes(b"")
        (self.root / "web" / "notes.txt").write_text("not a db")
        os.symlink(self.outside / "secret.db", self.root / "web" / "evil.db")

        # systemd units and drop-ins.
        self._write("systemd/yatterra-web.service", "[Unit]\n")
        self._write("systemd/yatterra-state-backup.timer", "[Timer]\n")
        self._write("systemd/yatterra-web.service.d/llm-concurrency.conf",
                    "[Service]\n")
        self._write("systemd/junk.txt", "not a unit")
        os.mkfifo(self.root / "systemd" / "pipe.service")
        os.symlink(outside_file, self.root / "systemd" / "evil.service")

        # Key scripts; __pycache__ is skipped.
        self._write("scripts/reload_web.sh", "#!/bin/sh\n")
        self._write("scripts/web_supervisor.py", "print('ok')\n")
        self._write("scripts/__pycache__/junk.pyc", "pyc")
        os.symlink(outside_file, self.root / "scripts" / "evil.sh")

        # nginx/frp configs present under ROOT.
        self._write("nginx.conf", "events {}\n")
        self._write("nginx/conf.d/site.conf", "server {}\n")
        self._write("frp/frpc.toml", "serverAddr = \"example\"\n")

    def _run_main(self) -> int:
        return backup_state.main()

    def _single_archive(self) -> Path:
        archives = sorted(self.dest.glob("yatterra-state-*.tar.gz"))
        self.assertEqual(len(archives), 1, [p.name for p in archives])
        return archives[0]

    def test_snapshot_coverage_sqlite_symlinks_and_manifest(self):
        self._build_fixture()
        self.assertEqual(self._run_main(), 0)
        archive = self._single_archive()
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)

        extract = Path(self.tmp.name) / "extract"
        extract.mkdir()
        names = _extract_files(archive, extract)
        self.assertIn("yatterra-state/runtime.sqlite3", names)
        self.assertIn("yatterra-state/empty.db", names)
        self.assertIn("yatterra-state/web/pwa_alerts.db", names)
        self.assertIn("yatterra-state/systemd/yatterra-web.service", names)
        self.assertIn(
            "yatterra-state/systemd/yatterra-web.service.d/llm-concurrency.conf",
            names)
        self.assertIn("yatterra-state/systemd/yatterra-state-backup.timer",
                      names)
        self.assertIn("yatterra-state/scripts/reload_web.sh", names)
        self.assertIn("yatterra-state/scripts/web_supervisor.py", names)
        self.assertIn("yatterra-state/nginx.conf", names)
        self.assertIn("yatterra-state/nginx/conf.d/site.conf", names)
        self.assertIn("yatterra-state/frp/frpc.toml", names)
        self.assertIn("yatterra-state/SHA256SUMS", names)

        joined = "\n".join(names)
        for forbidden in ("spa-staging", "hidden.db", "evil", "pipe",
                          ".lock", "-wal", "-shm", "notes.txt",
                          "junk", "__pycache__"):
            self.assertNotIn(forbidden, joined)

        snap = extract / "yatterra-state"
        conn = sqlite3.connect(str(snap / "runtime.sqlite3"))
        try:
            rows = conn.execute("SELECT v FROM items ORDER BY v").fetchall()
            self.assertEqual(rows, [("alpha",), ("beta",)])
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()
        conn = sqlite3.connect(str(snap / "web" / "pwa_alerts.db"))
        try:
            rows = conn.execute("SELECT v FROM items").fetchall()
            self.assertEqual(rows, [("alert",)])
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()
        conn = sqlite3.connect(str(snap / "empty.db"))
        try:
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

        # Every archived regular file must be root-only 0600.
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                if member.isfile():
                    self.assertEqual(stat.S_IMODE(member.mode), 0o600,
                                     member.name)
                self.assertTrue(member.isfile() or member.isdir(), member.name)

        # Internal SHA256SUMS: relative paths + hashes, verifiable.
        sums_path = snap / "SHA256SUMS"
        parsed = {}
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            digest, rel = line.split("  ", 1)
            self.assertFalse(os.path.isabs(rel))
            self.assertNotIn("..", Path(rel).parts)
            parsed[rel] = digest
            self.assertEqual(_sha256(snap / rel), digest, rel)
        payload = {str(p.relative_to(snap)) for p in snap.rglob("*")
                   if p.is_file() and p.name != "SHA256SUMS"}
        self.assertEqual(set(parsed), payload)

        res = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=snap,
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        # External sidecar: <archive>.sha256 with basename-only entry.
        sidecar = archive.with_name(archive.name + ".sha256")
        self.assertTrue(sidecar.is_file())
        self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)
        archive_digest = _sha256(archive)
        self.assertEqual(sidecar.read_text(encoding="ascii"),
                         f"{archive_digest}  {archive.name}\n")
        res = subprocess.run(["sha256sum", "-c", sidecar.name], cwd=self.dest,
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        # Moving archive + sidecar to another directory stays verifiable.
        moved = Path(self.tmp.name) / "moved"
        moved.mkdir()
        shutil.copy2(archive, moved / archive.name)
        shutil.copy2(sidecar, moved / sidecar.name)
        res = subprocess.run(["sha256sum", "-c", sidecar.name], cwd=moved,
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_retention_uses_mtime_and_keep_days_env(self):
        self._write("groups.json", "{}")
        now = time.time()
        old_archive = self.dest / "yatterra-state-20200101T000000Z.tar.gz"
        old_sidecar = old_archive.with_name(old_archive.name + ".sha256")
        old_archive.write_bytes(b"old")
        old_sidecar.write_text("old", encoding="ascii")
        recent_archive = self.dest / "yatterra-state-20261217T000000Z.tar.gz"
        recent_sidecar = recent_archive.with_name(recent_archive.name + ".sha256")
        recent_archive.write_bytes(b"recent")
        recent_sidecar.write_text("recent", encoding="ascii")
        old_mtime = now - 10 * 86400
        recent_mtime = now - 1 * 86400
        for path, mtime in ((old_archive, old_mtime),
                            (old_sidecar, old_mtime),
                            (recent_archive, recent_mtime),
                            (recent_sidecar, recent_mtime)):
            os.utime(path, (mtime, mtime))

        with mock.patch.dict(os.environ,
                             {"YATTERRA_STATE_BACKUP_KEEP_DAYS": "7"}):
            with mock.patch.object(backup_state.time, "time", return_value=now):
                result = backup_state.run_backup()
        self.assertFalse(old_archive.exists())
        self.assertFalse(old_sidecar.exists())
        self.assertTrue(recent_archive.exists())
        self.assertTrue(recent_sidecar.exists())
        self.assertTrue(result["archive"].exists())
        self.assertIn(old_archive.name, result["removed"])
        self.assertIn(old_sidecar.name, result["removed"])

    def test_same_second_runs_get_unique_names(self):
        self._write("groups.json", "{}")
        with mock.patch.object(backup_state, "_stamp",
                               return_value="20261218T000000Z"):
            self.assertEqual(self._run_main(), 0)
            self.assertEqual(self._run_main(), 0)
        archives = {p.name for p in
                    self.dest.glob("yatterra-state-20261218T000000Z*.tar.gz")}
        self.assertEqual(archives, {
            "yatterra-state-20261218T000000Z.tar.gz",
            "yatterra-state-20261218T000000Z-1.tar.gz",
        })
        for name in archives:
            archive = self.dest / name
            sidecar = archive.with_name(name + ".sha256")
            self.assertTrue(sidecar.is_file(), name)
            digest, listed = sidecar.read_text(encoding="ascii").split()
            self.assertEqual(listed, name)
            self.assertEqual(digest, _sha256(archive))

    def test_error_cleans_snapshot_tmp_and_leaves_no_partial(self):
        self._write("groups.json", "{}")
        (self.root / "broken.sqlite3").write_bytes(b"not a sqlite database")
        self.assertEqual(self._run_main(), 1)
        leftovers = {p.name for p in self.dest.iterdir()}
        self.assertEqual(leftovers, {".backup.lock"})
        self.assertEqual(list(self.dest.glob("*.tmp")), [])
        self.assertEqual(list(self.dest.glob(".snapshot-*")), [])

    def test_publish_failure_rolls_back_archive_and_tmp(self):
        self._write("groups.json", "{}")
        real_replace = os.replace
        calls = {"count": 0}

        def flaky_replace(src, dst):
            if str(dst).endswith(".sha256"):
                raise OSError("simulated sidecar failure")
            calls["count"] += 1
            return real_replace(src, dst)

        with mock.patch.object(backup_state.os, "replace",
                               side_effect=flaky_replace):
            self.assertEqual(self._run_main(), 1)
        self.assertEqual(calls["count"], 1)
        leftovers = {p.name for p in self.dest.iterdir()}
        self.assertEqual(leftovers, {".backup.lock"})

    def test_lock_busy_skips_without_touching_existing_archive(self):
        self._write("groups.json", "{}")
        old = self.dest / "yatterra-state-20200101T000000Z.tar.gz"
        old.write_bytes(b"old")
        lock_path = self.dest / ".backup.lock"
        with open(lock_path, "a+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self._run_main(), 0)
        self.assertEqual(list(self.dest.glob("yatterra-state-*.tar.gz")),
                         [old])
        self.assertEqual(old.read_bytes(), b"old")


if __name__ == "__main__":
    unittest.main()
