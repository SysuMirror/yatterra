"""Safe placement repairs: grow a short /data image, drop a leftover source tree.

The group module is the same temp-root double as test_group_move. Nothing here
SSHes or calls kubectl.
"""
import json
import os
import sys
import unittest
from pathlib import Path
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


class OrphanReap(unittest.TestCase):
    """The orphan-disk reaper: reclaim dead group dirs, never live/recent ones."""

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
        self.groups = self.inner.groups
        # No live Deployments by default; individual tests override this.
        _orig = group_guard._deploy_exists
        group_guard._deploy_exists = lambda name: False
        self.addCleanup(lambda: setattr(group_guard, "_deploy_exists", _orig))
        self.inner._write({"alpha": self.inner._group()})

    def _write_state(self, groups_map):
        Path(self.groups.STATE_FILE).write_text(json.dumps({"groups": groups_map}))

    def test_old_orphan_reaped_live_and_recent_kept(self):
        import hdd_quota
        import nodes
        ran = []
        scan = {"wz8": (True, {"alpha": 999999, "ghost": 999999, "fresh": 5})}
        with patch.object(self.guard, "_scan_node", lambda node: scan[node]), \
             patch.object(self.groups, "_disk_nodes", lambda: ["wz8"]), \
             patch.object(nodes, "run_on",
                          lambda node, cmd, **k: ran.append((node, cmd)) or (True, "")), \
             patch.object(hdd_quota, "erase_script", lambda name: "erase:" + name):
            out = self.guard.reap_orphans()
        self.assertEqual([r["name"] for r in out["reaped"]], ["ghost"])
        self.assertEqual([s["name"] for s in out["skipped"]], ["fresh"])
        # only the orphan is erased; the live group and the fresh dir are not
        self.assertEqual(ran, [("wz8", "erase:ghost")])

    def test_dry_run_touches_nothing(self):
        with patch.object(self.guard, "_scan_node",
                          lambda node: (True, {"ghost": 999999})), \
             patch.object(self.groups, "_disk_nodes", lambda: ["wz8"]):
            out = self.guard.reap_orphans(report_only=True)
        self.assertTrue(out["dry_run"])
        self.assertEqual([r["name"] for r in out["reaped"]], ["ghost"])

    def test_empty_state_is_never_reaped(self):
        self._write_state({})
        called = []
        with patch.object(self.guard, "_scan_node",
                          lambda node: called.append(node) or (True, {"ghost": 999999})):
            out = self.guard.reap_orphans()
        self.assertTrue(out["suspect"])
        self.assertEqual(out["reaped"], [])
        self.assertEqual(called, [])  # never even scans when state looks wiped

    def test_suspicious_candidate_count_aborts(self):
        scan = {"wz8": (True, {f"ghost{i}": 999999 for i in range(5)})}
        ran = []
        import nodes
        with patch.object(self.guard, "_scan_node", lambda node: scan[node]), \
             patch.object(self.groups, "_disk_nodes", lambda: ["wz8"]), \
             patch.object(nodes, "run_on",
                          lambda node, cmd, **k: ran.append(node) or (True, "")):
            out = self.guard.reap_orphans()
        self.assertTrue(out["suspect"])
        self.assertEqual(out["reaped"], [])
        self.assertEqual(ran, [])

    def test_live_deployment_is_not_reaped(self):
        import hdd_quota
        import nodes
        ran = []
        with patch.object(self.guard, "_scan_node",
                          lambda node: (True, {"ghost": 999999})), \
             patch.object(self.groups, "_disk_nodes", lambda: ["wz8"]), \
             patch.object(self.guard, "_deploy_exists", lambda name: True), \
             patch.object(nodes, "run_on",
                          lambda node, cmd, **k: ran.append(node) or (True, "")), \
             patch.object(hdd_quota, "erase_script", lambda name: "erase:" + name):
            out = self.guard.reap_orphans()
        self.assertEqual(out["reaped"], [])
        self.assertEqual([s["reason"] for s in out["skipped"]], ["live-pod"])
        self.assertEqual(ran, [])

    def test_unknown_kubectl_keeps_the_dir(self):
        import nodes
        ran = []
        with patch.object(self.guard, "_scan_node",
                          lambda node: (True, {"ghost": 999999})), \
             patch.object(self.groups, "_disk_nodes", lambda: ["wz8"]), \
             patch.object(self.guard, "_deploy_exists", lambda name: None), \
             patch.object(nodes, "run_on",
                          lambda node, cmd, **k: ran.append(node) or (True, "")):
            out = self.guard.reap_orphans()
        self.assertEqual(out["reaped"], [])
        self.assertEqual([s["reason"] for s in out["skipped"]], ["kubectl-unknown"])
        self.assertEqual(ran, [])


class OrphanReapAuthFailure(unittest.TestCase):
    """An unreachable node is recorded, and an auth failure is flagged."""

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
        self.groups = self.inner.groups
        self.inner._write({"alpha": self.inner._group()})

    def test_auth_failure_is_recorded(self):
        with patch.object(self.guard, "_scan_node",
                          lambda node: (False, "sse@ssemarket.cn: Permission denied (publickey).")), \
             patch.object(self.groups, "_disk_nodes", lambda: ["spark"]):
            out = self.guard.reap_orphans()
        self.assertEqual([u["node"] for u in out["unreachable"]], ["spark"])
        actions = [c.args[0] for c in self.guard.audit.record.call_args_list]
        self.assertIn("orphan_scan_auth_failed", actions)

