"""Deployment state must fail closed when locking or parsing fails."""
import fcntl
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import deploys


class DeployStateSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = str(Path(self.tmp.name) / "deploys.json")
        self.lockdir = str(Path(self.tmp.name) / "locks")
        for name, value in (("STATE_FILE", self.state), ("LOCK_DIR", self.lockdir)):
            p = mock.patch.object(deploys, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.spec = {"name": "api", "repo": "https://github.com/acme/x.git"}

    def test_lock_timeout_raises_and_preserves_state(self):
        deploys.add("demo", self.spec)
        before = Path(self.state).read_bytes()
        other = os.open(os.path.join(self.lockdir, "deploys-state.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(TimeoutError):
                deploys.add("demo", dict(self.spec, name="second"))
        finally:
            os.close(other)
        self.assertEqual(Path(self.state).read_bytes(), before)

    def test_lock_open_failure_raises(self):
        with mock.patch.object(deploys.os, "open", side_effect=PermissionError("denied")):
            with self.assertRaises(RuntimeError):
                deploys.add("demo", self.spec)

    def test_corrupt_state_is_not_treated_as_empty(self):
        Path(self.state).write_text("{broken")
        with self.assertRaises(RuntimeError):
            deploys.load()
        with self.assertRaises(RuntimeError):
            deploys.add("demo", self.spec)
        self.assertEqual(Path(self.state).read_text(), "{broken")

    def test_save_failure_releases_lock(self):
        with mock.patch.object(deploys, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                deploys.add("demo", self.spec)
        deploys.add("demo", self.spec)
        self.assertEqual(len(deploys.list_for("demo")), 1)


if __name__ == "__main__":
    unittest.main()
