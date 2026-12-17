"""Agent admission control must reject overflow, never evict active runs."""
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_runs():
    agent = types.ModuleType("agent")
    started = __import__('threading').Event()
    release = __import__('threading').Event()
    def generate(*args, **kwargs):
        started.set()
        release.wait(5)
        return iter(())
    agent.run_agent = mock.MagicMock(side_effect=generate)
    agent.stop = mock.MagicMock()
    siteconf = types.ModuleType("siteconf")
    siteconf.path = lambda name: str(Path(tempdir) / name)
    with mock.patch.dict(sys.modules, {"agent": agent, "siteconf": siteconf}):
        spec = importlib.util.spec_from_file_location("agent_runs_under_test", ROOT / "agent_runs.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod, agent


with tempfile.TemporaryDirectory() as tempdir:
    runs, fake_agent = load_runs()


class AgentCapacityTests(unittest.TestCase):
    def setUp(self):
        with runs._LOCK:
            runs.RUNS.clear()
            runs.MAX_RUNS = 2

    def tearDown(self):
        with runs._LOCK:
            runs.RUNS.clear()
            runs.MAX_RUNS = 30

    def test_full_active_pool_rejects_without_stopping_or_inserting(self):
        first = runs.start("ops", None, "one", [], "r1")
        second = runs.start("ops", None, "two", [], "r2")
        with self.assertRaises(runs.RunCapacityError):
            runs.start("ops", None, "three", [], "r3")
        self.assertEqual(set(runs.RUNS), {"r1", "r2"})
        fake_agent.stop.assert_not_called()
        self.assertFalse(first.done or second.done)

    def test_completed_slot_is_reclaimed(self):
        runs.start("ops", None, "one", [], "r1")
        runs.RUNS["r1"].finish()
        runs.start("ops", None, "two", [], "r2")
        self.assertNotIn("r1", runs.RUNS)
        self.assertIn("r2", runs.RUNS)

    def test_duplicate_id_rejected(self):
        runs.start("ops", None, "one", [], "r1")
        with self.assertRaises(ValueError):
            runs.start("ops", None, "two", [], "r1")
        self.assertEqual(len(runs.RUNS), 1)


if __name__ == "__main__":
    unittest.main()
