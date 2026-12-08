"""Safe placement repairs: grow a short /data image, drop a leftover source tree.

The group module is the same temp-root double as test_group_move. Nothing here
SSHes or calls kubectl.
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_group_move import GroupMove


class GuardRepair(unittest.TestCase):
    def setUp(self):
        self.inner = GroupMove()
        self.inner.setUp()
        self.addCleanup(self.inner.doCleanups)
        previous = sys.modules.get("groups")
        sys.modules["groups"] = self.inner.groups
        def _restore_groups():
            if previous is None:
                sys.modules.pop("groups", None)
            else:
                sys.modules["groups"] = previous
        self.addCleanup(_restore_groups)
        import group_guard
        self.guard = group_guard
        self.guard.audit = self.inner.audit
        self.inner._write({"alpha": self.inner._group()})
        self.inner.groups.req_estimate.request_for = lambda g: ("100m", "128Mi", "1Gi")

    def test_short_image_is_grown_and_a_leftover_source_is_removed(self):
        g = self.inner.groups
        state = g.load_state()
        state["groups"]["alpha"]["source_cleanup"] = "spark"
        g.save_state(state)
        size = {"n": 1024 ** 3}

        def probe(name, node):
            return {"image_bytes": size["n"], "mounted": True}

        def grow(name, storage, node=None):
            size["n"] = 10 * 1024 ** 3
            return "grew", "ok"

        import hdd_quota
        with patch.object(hdd_quota, "grow", grow), \
             patch.object(g.nodes, "shares_group_storage", lambda src, dst: False), \
             patch.object(g.nodes, "run_on", lambda *a, **k: (True, "")):
            report = self.guard.inspect("alpha", refresh=True, probe=probe, limits=lambda name: None)
            codes = {f["code"] for f in report["findings"]}
            self.assertIn("short", codes)
            self.assertIn("source_cleanup", codes)
            self.assertTrue(report["findings"][0]["auto"])
            result = self.guard.repair("alpha", probe=probe, limits=lambda name: None)
        messages = " ".join(a["message"] for a in result["actions"])
        self.assertIn("grew", messages)
        self.assertIn("spark", messages)
        self.assertNotIn("source_cleanup", self.inner._state()["alpha"])
        self.assertTrue(result["report"]["healthy"])
        self.assertIn("一致", self.guard.summary("alpha"))

    def test_larger_image_is_not_an_automatic_fix(self):
        def probe(name, node):
            return {"image_bytes": 30 * 1024 ** 3, "mounted": True}

        report = self.guard.inspect("alpha", refresh=True, probe=probe, limits=lambda name: {
            "cpu": "2", "mem": "4Gi",
        })
        codes = {f["code"]: f for f in report["findings"]}
        self.assertIn("larger", codes)
        self.assertFalse(codes["larger"]["auto"])
        self.assertNotIn("limits_drift", codes)

    def test_live_limit_drift_is_reported_and_not_auto(self):
        def probe(name, node):
            return {"image_bytes": 10 * 1024 ** 3, "mounted": True}

        report = self.guard.inspect("alpha", refresh=True, probe=probe, limits=lambda name: {
            "cpu": "1", "mem": "1Gi",
        })
        drift = next(f for f in report["findings"] if f["code"] == "limits_drift")
        self.assertFalse(drift["auto"])
        self.assertIn("重启", drift["message"])
