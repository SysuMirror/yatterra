import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terminal_snapshot_store import encode_ref, _parse_minio_ref


class SnapshotStoreRefTests(unittest.TestCase):
    def test_encode_local_and_minio(self):
        self.assertEqual(encode_ref("t_x", 1.5, use_minio=False), "t_x/1.500000.ans")
        ref = encode_ref("t_x", 1.5, use_minio=True)
        self.assertTrue(ref.startswith("minio:"))
        parsed = _parse_minio_ref(ref)
        self.assertIsNotNone(parsed)
        self.assertIn("t_x/1.500000.ans", parsed[1])


if __name__ == "__main__":
    unittest.main()