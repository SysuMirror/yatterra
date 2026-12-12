import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from maintenance_patches import PatchError, PatchService, content_hash


class PatchServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.target = os.path.join(self.root, "sample.py")
        self.original = b"x = 1\n"
        self.candidate = "x = 2\n"
        with open(self.target, "wb") as f:
            f.write(self.original)
        self.base = content_hash(self.original)
        self.service = PatchService(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_prepare_apply_verify_rollback(self):
        prepared = self.service.prepare("a1", "sample.py", self.base, self.candidate)
        self.assertIn("-x = 1", prepared.diff)
        self.assertEqual(Path(self.target).read_bytes(), self.original)
        result = self.service.apply("a1")
        self.assertEqual(result["state"], "applied")
        self.assertEqual(Path(self.target).read_bytes(), self.candidate.encode())
        self.assertTrue(self.service.verify_artifact("a1")["ok"])
        self.assertFalse(self.service.verify_artifact("a1", self.base)["ok"])
        self.service.rollback("a1")
        self.assertEqual(Path(self.target).read_bytes(), self.original)
        self.assertTrue(self.service.verify_artifact("a1")["ok"])
        with self.assertRaises(PatchError):
            self.service.rollback("a1")

    def test_stale_hash_rejected(self):
        with self.assertRaises(PatchError):
            self.service.prepare("a1", "sample.py", "0" * 64, self.candidate)
        self.service.prepare("a1", "sample.py", self.base, self.candidate)
        with open(self.target, "wb") as f:
            f.write(b"x = 9\n")
        with self.assertRaises(PatchError):
            self.service.apply("a1")
        self.assertEqual(Path(self.target).read_bytes(), b"x = 9\n")

    def test_path_traversal_and_outside_root_rejected(self):
        for path in ("../escape.py", "/etc/passwd", "sub/../../escape.py"):
            with self.subTest(path=path), self.assertRaises(PatchError):
                self.service.prepare("a1", path, self.base, self.candidate)

    def test_symlink_target_and_parent_rejected(self):
        outside = os.path.join(self.tmp.name, "outside.py")
        with open(outside, "wb") as f:
            f.write(self.original)
        os.symlink(outside, os.path.join(self.root, "link.py"))
        with self.assertRaises(PatchError):
            self.service.prepare("a1", "link.py", self.base, self.candidate)
        os.mkdir(os.path.join(self.root, "real"))
        os.symlink(outside, os.path.join(self.root, "real", "x.py"))
        os.symlink(self.root, os.path.join(self.root, "loop"))
        with self.assertRaises(PatchError):
            self.service.prepare("a1", "loop/sample.py", self.base, self.candidate)

    def test_atomic_replace_used_and_fsync_failure_preserves_target(self):
        real_replace = os.replace
        with patch("maintenance_patches.os.replace", wraps=real_replace) as replace:
            self.service.prepare("a1", "sample.py", self.base, self.candidate)
            self.service.apply("a1")
            self.assertTrue(replace.called)
        self.service.prepare("a2", "sample.py", content_hash(self.candidate.encode()), "x = 3\n")
        with patch("maintenance_patches.os.fsync", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.service.apply("a2")
        self.assertEqual(Path(self.target).read_bytes(), self.candidate.encode())

    def test_size_limit_and_extension_allowlist(self):
        small = PatchService(self.root, max_bytes=20)
        with self.assertRaises(PatchError):
            small.prepare("a1", "sample.py", self.base, "#" * 21 + "\n")
        os.symlink("/bin/sh", os.path.join(self.root, "run.sh"))
        with self.assertRaises(PatchError):
            self.service.prepare("a1", "run.sh", self.base, self.candidate)
        with self.assertRaises(PatchError):
            self.service.prepare("bad/id", "sample.py", self.base, self.candidate)

    def test_syntax_and_schema_failure(self):
        for content in ("x = (\n", "x = 2\0"):
            with self.subTest(content=content), self.assertRaises(PatchError):
                self.service.prepare("a1", "sample.py", self.base, content)
        config = os.path.join(self.root, "app.json")
        with open(config, "w") as f:
            f.write("{}")
        with self.assertRaises(PatchError):
            self.service.prepare("j1", "app.json", content_hash(b"{}"), "{bad")

    def test_rollback_refuses_intervening_edit(self):
        self.service.prepare("a1", "sample.py", self.base, self.candidate)
        self.service.apply("a1")
        with open(self.target, "wb") as f:
            f.write(b"x = 99\n")
        with self.assertRaises(PatchError):
            self.service.rollback("a1")
        self.assertEqual(Path(self.target).read_bytes(), b"x = 99\n")

    def test_artifact_payload_and_metadata_names_do_not_collide(self):
        self.service.prepare("a", "sample.py", self.base, "x = 2\n")
        self.service.prepare("a.json", "sample.py", self.base, "x = 3\n")
        self.assertEqual(self.service.apply("a")["hash"], content_hash(b"x = 2\n"))
        self.service.prepare("a.json.next", "sample.py", content_hash(b"x = 2\n"), "x = 3\n")
        self.assertEqual(self.service.apply("a.json.next")["hash"], content_hash(b"x = 3\n"))

    def test_parent_renamed_outside_root_cannot_redirect_replace(self):
        # Anchor the authorized root inside a trusted parent so the escaped
        # directory really is outside the authorization boundary.
        trusted = os.path.join(self.tmp.name, "trusted")
        os.mkdir(trusted, 0o700)
        root = os.path.join(trusted, "root")
        os.mkdir(root, 0o700)
        os.mkdir(os.path.join(root, "sub"), 0o700)
        escaped = os.path.join(trusted, "escaped")
        target = os.path.join(root, "sub", "sample.py")
        with open(target, "wb") as f:
            f.write(self.original)
        service = PatchService(root)
        service.prepare("rename", "sub/sample.py", self.base, self.candidate)
        original_read = service._read_regular
        swapped = False

        def rename_during_check(directory_fd, name):
            nonlocal swapped
            if not swapped and name == "sample.py":
                swapped = True
                os.rename(os.path.join(root, "sub"), escaped)
                os.mkdir(os.path.join(root, "sub"), 0o700)
                with open(target, "wb") as f:
                    f.write(self.original)
            return original_read(directory_fd, name)

        with patch.object(service, "_read_regular", side_effect=rename_during_check):
            with self.assertRaises(PatchError):
                service.apply("rename")
        self.assertTrue(swapped)
        self.assertEqual(Path(os.path.join(escaped, "sample.py")).read_bytes(), self.original)
        self.assertEqual(Path(target).read_bytes(), self.original)

    def test_untrusted_root_and_intermediate_directory_fail_closed(self):
        for path in (self.root, os.path.join(self.root, "sub")):
            with self.subTest(path=path):
                if path != self.root:
                    os.mkdir(path, 0o700)
                    with open(os.path.join(path, "sample.py"), "wb") as f:
                        f.write(self.original)
                os.chmod(path, 0o777)
                try:
                    if path == self.root:
                        with self.assertRaises(PatchError):
                            PatchService(path)
                    else:
                        with self.assertRaises(PatchError):
                            self.service.prepare("untrusted", "sub/sample.py", self.base, self.candidate)
                finally:
                    os.chmod(path, 0o700)

    def test_metadata_failure_after_replace_restores_production(self):
        self.service.prepare("a1", "sample.py", self.base, self.candidate)
        real_save = self.service._save
        calls = []

        def fail_applied(artifact_id, record):
            calls.append(record["state"])
            if record["state"] == "applied":
                raise OSError("metadata unavailable")
            return real_save(artifact_id, record)

        with patch.object(self.service, "_save", side_effect=fail_applied):
            with self.assertRaises(OSError):
                self.service.apply("a1")
        self.assertEqual(calls, ["applying", "applied", "rolled_back"])
        self.assertEqual(Path(self.target).read_bytes(), self.original)
        self.assertEqual(self.service._load("a1")["state"], "rolled_back")

    def test_crash_before_replace_keeps_production_and_reconciles(self):
        self.service.prepare("a1", "sample.py", self.base, self.candidate)
        real_write = self.service._write_atomic
        def crash_target(dfd, name, data, mode=0o600):
            if name == "sample.py":
                raise SystemExit("crash before replace")
            return real_write(dfd, name, data, mode)
        with patch.object(self.service, "_write_atomic", side_effect=crash_target):
            with self.assertRaises(SystemExit):
                self.service.apply("a1")
        self.assertEqual(Path(self.target).read_bytes(), self.original)
        self.assertEqual(self.service.reconcile("a1")["state"], "rolled_back")

    def test_crash_after_replace_reconciles_and_rolls_back(self):
        self.service.prepare("a1", "sample.py", self.base, self.candidate)
        real_replace = os.replace
        def replace_then_crash(*args, **kwargs):
            real_replace(*args, **kwargs)
            if str(args[1]) == "sample.py":
                raise SystemExit("crash after replace")
        with patch("maintenance_patches.os.replace", side_effect=replace_then_crash):
            with self.assertRaises(SystemExit):
                self.service.apply("a1")
        # Simulated crash: the durable intent remains applying, candidate is live.
        record = self.service._load("a1")
        self.assertEqual(record["state"], "applying")
        Path(self.target).write_bytes(self.candidate.encode())
        self.assertEqual(self.service.reconcile("a1")["state"], "applied")
        self.assertEqual(self.service.rollback("a1")["state"], "rolled_back")
        self.assertEqual(Path(self.target).read_bytes(), self.original)

    def test_explicit_uid_grant_is_required(self):
        uid = os.getuid()
        if uid == 0:
            uid = 1000
        os.chown(self.root, uid, os.getgid())
        try:
            with patch("maintenance_patches.os.geteuid", return_value=0), patch.dict(os.environ, {"YATTERRA_MAINTENANCE_TRUSTED_UIDS": ""}):
                with self.assertRaisesRegex(PatchError, "TRUSTED_UIDS"):
                    PatchService(self.root)
                granted = PatchService(self.root, trusted_uids={uid})
                self.assertIn(uid, granted.trusted_uids)
        finally:
            os.chown(self.root, 0, os.getgid())
        with patch.dict(os.environ, {"YATTERRA_MAINTENANCE_TRUSTED_UIDS": "1000,1001"}):
            self.assertEqual(__import__("maintenance_patches").trusted_uids_from_env(), {1000, 1001})
        with patch.dict(os.environ, {"YATTERRA_MAINTENANCE_TRUSTED_UIDS": "1000,root"}):
            with self.assertRaises(PatchError):
                __import__("maintenance_patches").trusted_uids_from_env()

    def test_concurrent_prepare_same_id_only_one_succeeds(self):
        original_target = self.service._target
        results = []
        errors = []
        guard = threading.Lock()

        def synchronized_target(path):
            # Both callers pass the old pre-lock existence check before this
            # validation delay; the fixed implementation serializes it.
            time.sleep(0.05)
            return original_target(path)

        def prepare(content):
            try:
                results.append(self.service.prepare("same", "sample.py", self.base, content))
            except Exception as exc:
                with guard:
                    errors.append(exc)

        with patch.object(self.service, "_target", side_effect=synchronized_target):
            threads = [threading.Thread(target=prepare, args=(value,))
                       for value in ("x = 2\n", "x = 3\n")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], PatchError)


if __name__ == "__main__":
    unittest.main()
