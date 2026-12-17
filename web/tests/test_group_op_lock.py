"""Group mutations are serialized across processes, not just threads."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import groups


class GroupOperationLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(groups, "STATE_FILE", str(Path(self.tmp.name) / "groups.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        with groups._inflight_lock:
            groups._inflight.clear()

    def test_nested_operation_rejects_and_releases(self):
        with groups.group_operation("demo", "调整资源"):
            self.assertEqual(groups.operation("demo"), "调整资源")
            with self.assertRaises(RuntimeError):
                with groups.group_operation("demo", "换节点"):
                    pass
        self.assertIsNone(groups.operation("demo"))

    def test_independent_names_do_not_block(self):
        with groups.group_operation("one", "换节点"):
            with groups.group_operation("two", "调整资源"):
                self.assertEqual(groups.operation("two"), "调整资源")
        self.assertIsNone(groups.operation("one"))
        self.assertIsNone(groups.operation("two"))

    def test_lock_survives_only_for_context_lifetime(self):
        with groups.group_operation("demo", "自动修复"):
            path = Path(groups._op_lock_path("demo"))
            self.assertTrue(path.exists())
            self.assertEqual(path.read_text(), "自动修复")
        self.assertIsNone(groups.operation("demo"))


if __name__ == "__main__":
    unittest.main()
