"""Tests for deploy_state_assets: the git-ignored state drift auditor.

The split deploy runs code from CODE but keeps git-ignored state/assets in the
dev tree (ROOT); forgetting to symlink one is a silent runtime failure. These
tests pin the denylist (what must NOT be shared) and the audit/heal behaviour.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT))


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        "ops_assets_" + name, REPO / "scripts" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DenyRules(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("deploy_state_assets")

    def test_shareable_entries_are_not_denied(self):
        for rel in ("web/static/vendor", "web/vapid.json", "web/secret.key",
                    "web/secret.key", "deploy/distributed/config.json",
                    "web/fleet_metrics.db", "web/frontend/node_modules",
                    "web/frontend/.env", "web/static/icons", "web/data",
                    "web/kb_state.json", "web/pwa_alerts.db-wal"):
            self.assertFalse(self.mod._denied(rel), rel)

    def test_junk_and_generated_entries_are_denied(self):
        for rel in ("web/__pycache__", "web/api/__pycache__",
                    "scripts/__pycache__", "web/.ruff_cache", "web/.spa-staging",
                    "web/static/spa", "web/static/spa/assets",
                    "web/static/.spa.publish.lock",
                    "web/agent_conf.py.bak-20261007",
                    "web/FileBrowser.tsx.backup.v3OqJ7",
                    "web/pwa_alerts.db.bak-recipients-20261009",
                    "web/.touch-fix-backups",
                    "web/.universal-assistant-backup-20260918",
                    "web/frontend/tsconfig.tsbuildinfo",
                    "systemd/yatterra-web.service.d/llm-concurrency.conf"):
            self.assertTrue(self.mod._denied(rel), rel)


class AuditAndHeal(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("deploy_state_assets")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "root"
        self.code = base / "code"
        (self.root / "web" / "static").mkdir(parents=True)
        (self.code / ".git" / "info").mkdir(parents=True)
        self.exclude = self.code / ".git" / "info" / "exclude"
        self.exclude.write_text("# base\n")

    def _audit_with(self, rels):
        p = mock.patch.object(self.mod, "share_set", return_value=list(rels))
        p.start()
        self.addCleanup(p.stop)
        return p

    def test_missing_then_heal_round_trip(self):
        (self.root / "web" / "static" / "vendor").mkdir()
        self._audit_with(["web/static/vendor"])
        result = self.mod.audit(self.root, self.code)
        self.assertEqual(result["missing"], ["web/static/vendor"])
        self.assertFalse(result["ok"])

        created = self.mod.heal(self.root, self.code, result["items"])
        self.assertEqual(created, ["web/static/vendor"])
        self.assertTrue((self.code / "web" / "static" / "vendor").is_symlink())
        self.assertIn("web/static/vendor", self.exclude.read_text().splitlines())
        self.assertTrue(self.mod.audit(self.root, self.code)["ok"])

    def test_heal_is_idempotent(self):
        (self.root / "web" / "vapid.json").write_text("{}")
        self._audit_with(["web/vapid.json"])
        items = self.mod.audit(self.root, self.code)["items"]
        self.assertEqual(self.mod.heal(self.root, self.code, items), ["web/vapid.json"])
        self.assertEqual(self.mod.heal(self.root, self.code, items), [])
        lines = self.exclude.read_text().splitlines()
        self.assertEqual(lines.count("web/vapid.json"), 1)

    def test_check_returns_1_when_drift(self):
        (self.root / "web" / "static" / "vendor").mkdir()
        self._audit_with(["web/static/vendor"])
        rc = self.mod.main(["--root", str(self.root), "--code", str(self.code),
                            "--check"])
        self.assertEqual(rc, 1)

    def test_clean_check_returns_0(self):
        (self.root / "web" / "vapid.json").write_text("{}")
        self._audit_with(["web/vapid.json"])
        self.mod.heal(self.root, self.code,
                      self.mod.audit(self.root, self.code)["items"])
        rc = self.mod.main(["--root", str(self.root), "--code", str(self.code),
                            "--check"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
