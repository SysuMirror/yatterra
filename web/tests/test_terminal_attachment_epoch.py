import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terminal_registry import Registry, TerminalError


class AttachmentEpochTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Registry(self.tmp.name + "/t.db")

    def test_claim_increments_epoch(self):
        row = self.reg.create("g", "uid", "personal", "alice", "work")
        first = self.reg.claim(row["id"], "conn-a")
        self.assertEqual(first["attachment_epoch"], 1)
        second = self.reg.claim(row["id"], "conn-a")
        self.assertEqual(second["attachment_epoch"], 2)

    def test_renew_requires_matching_epoch_when_provided(self):
        row = self.reg.create("g", "uid", "personal", "alice", "work")
        claimed = self.reg.claim(row["id"], "conn-a")
        epoch = claimed["attachment_epoch"]
        self.assertTrue(self.reg.renew(row["id"], "conn-a", attachment_epoch=epoch))
        self.assertFalse(self.reg.renew(row["id"], "conn-a", attachment_epoch=epoch - 1))

    def test_stale_epoch_release_is_noop(self):
        row = self.reg.create("g", "uid", "personal", "alice", "work")
        claimed = self.reg.claim(row["id"], "conn-a")
        epoch = claimed["attachment_epoch"]
        self.reg.release(row["id"], "conn-a", attachment_epoch=epoch)
        self.assertFalse(self.reg.writer_lease_active(self.reg.get(row["id"])))
        claimed2 = self.reg.claim(row["id"], "conn-b", take_over=True)
        self.reg.release(row["id"], "conn-b", attachment_epoch=epoch)
        self.assertTrue(self.reg.writer_lease_active(self.reg.get(row["id"])))
        self.assertEqual(self.reg.get(row["id"])["connection_id"], "conn-b")
        self.reg.release(row["id"], "conn-b", attachment_epoch=claimed2["attachment_epoch"])


if __name__ == "__main__":
    unittest.main()