import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terminal_inspect_coalesce import InspectCoalescer


class InspectCoalesceTests(unittest.TestCase):
    def test_joins_concurrent_inspect_for_same_session(self):
        backend = Mock()
        backend.inspect.return_value = {"exists": True, "snapshot": "one", "claude": None}
        row = {"pod": "g", "socket_key": "sk", "tmux_name": "t1"}
        co = InspectCoalescer(ttl=2.0)
        barrier = threading.Barrier(3)

        def worker():
            barrier.wait(timeout=2)
            out = co.inspect(backend, row, include_screen=True)
            self.assertEqual(out["snapshot"], "one")

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(backend.inspect.call_count, 1)

    def test_serves_cached_result_within_ttl(self):
        backend = Mock()
        backend.inspect.return_value = {"exists": True, "snapshot": "cached", "claude": None}
        row = {"pod": "g", "socket_key": "sk", "tmux_name": "t2"}
        co = InspectCoalescer(ttl=1.0)
        self.assertEqual(co.inspect(backend, row, include_screen=True)["snapshot"], "cached")
        self.assertEqual(co.inspect(backend, row, include_screen=True)["snapshot"], "cached")
        self.assertEqual(backend.inspect.call_count, 1)

    def test_probe_cache_does_not_satisfy_screen_request(self):
        backend = Mock()
        backend.inspect.side_effect = [
            {"exists": True, "snapshot": "", "claude": None},
            {"exists": True, "snapshot": "full", "claude": None},
        ]
        row = {"pod": "g", "socket_key": "sk", "tmux_name": "t3"}
        co = InspectCoalescer(ttl=2.0)
        co.inspect(backend, row, include_screen=False)
        self.assertEqual(co.inspect(backend, row, include_screen=True)["snapshot"], "full")
        self.assertEqual(backend.inspect.call_count, 2)


if __name__ == "__main__":
    unittest.main()