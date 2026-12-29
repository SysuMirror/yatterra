import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pod_exec_budget import FilePodExecBudget, PodExecBudget


class PodExecBudgetTests(unittest.TestCase):
    def test_min_gap_delays_back_to_back(self):
        budget = PodExecBudget(max_inflight=3, min_gap_s=0.15)
        self.assertTrue(budget.wait("g", timeout=1))
        budget.release("g")
        self.assertFalse(budget.wait("g", timeout=0.05))
        time.sleep(0.16)
        self.assertTrue(budget.wait("g", timeout=0.1))
        budget.release("g")

    def test_max_inflight_blocks(self):
        budget = PodExecBudget(max_inflight=1, min_gap_s=0)
        self.assertTrue(budget.wait("g", timeout=1))
        self.assertFalse(budget.wait("g", timeout=0.05))
        budget.release("g")
        self.assertTrue(budget.wait("g", timeout=0.1))
        budget.release("g")


    def test_file_budget_serializes_across_instances(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            a = FilePodExecBudget(root=tmp, max_inflight=1, min_gap_s=0)
            b = FilePodExecBudget(root=tmp, max_inflight=1, min_gap_s=0)
            self.assertTrue(a.wait("g", timeout=1))
            self.assertFalse(b.wait("g", timeout=0.05))
            a.release("g")
            self.assertTrue(b.wait("g", timeout=1))
            b.release("g")

    def test_file_budget_reclaims_expired_slots_without_release(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            crashed = FilePodExecBudget(root=tmp, max_inflight=1, min_gap_s=0, slot_ttl_s=0.05)
            self.assertTrue(crashed.wait("g", timeout=1))
            time.sleep(0.08)
            other = FilePodExecBudget(root=tmp, max_inflight=1, min_gap_s=0, slot_ttl_s=0.05)
            self.assertTrue(other.wait("g", timeout=1))
            other.release("g")


if __name__ == "__main__":
    unittest.main()
