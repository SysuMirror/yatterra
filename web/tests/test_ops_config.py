"""Config/render checks for node interconnect and role deployment scripts."""
import importlib.util
import json
import os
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
        "ops_" + name, REPO / "scripts" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DeployRolesConfig(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("deploy_roles")

    def test_example_renders_without_placeholders(self):
        cfg = json.loads((REPO / "deploy/distributed/config.example.json").read_text())
        ctx = self.mod.render_context(cfg)
        self.assertEqual(ctx["ROOT"], "/opt/yatterra")
        for name in self.mod.UNIT_NAMES:
            tpl = (REPO / "systemd" / (name + ".template")).read_text()
            out = self.mod.render_text(tpl, ctx)
            self.assertNotIn("@ROOT@", out)
            self.assertNotIn("@API_BIND@", out)
        router = self.mod.render_text(
            (REPO / "deploy/distributed/router.conf.template").read_text(), ctx)
        self.assertIn("listen 127.0.0.1:8090;", router)
        self.assertIn("X-Forwarded-Proto $yatterra_proto", router)

    def test_missing_config_fails_instead_of_silent_example_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            with self.assertRaises(RuntimeError):
                self.mod.load_config(repo)

    def test_explicit_config_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(json.dumps({"root": "/srv/yatterra"}))
            cfg = self.mod.load_config(Path(tmp), str(path))
            self.assertEqual(cfg["root"], "/srv/yatterra")


class FrpcConfig(unittest.TestCase):
    def test_reload_uses_configured_admin_url_and_password_required(self):
        import groups
        with mock.patch.object(groups, "FRPC_ADMIN", ("admin", "")):
            with self.assertRaises(RuntimeError):
                groups.reload_frpc()

    def test_rewrite_is_atomic_and_preserves_static_config(self):
        import groups
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "frpc.toml"
            path.write_text("serverAddr = \"relay.example\"\n" + groups.FRPC_MARK_BEGIN
                            + "\nold\n" + groups.FRPC_MARK_END + "\n")
            with mock.patch.object(groups, "FRPC_FILE", str(path)):
                groups.rewrite_frpc({"groups": {}})
            text = path.read_text()
            self.assertIn('serverAddr = "relay.example"', text)
            self.assertIn("platform-gui", text)
            self.assertNotIn("old", text)
            self.assertFalse([p for p in Path(tmp).iterdir() if p.name.endswith(".tmp")])

    def test_platform_local_port_is_configurable(self):
        import siteconf
        self.assertTrue(hasattr(siteconf, "PLATFORM_LOCAL_PORT"))
        self.assertTrue(hasattr(siteconf, "FRPC_FILE"))


if __name__ == "__main__":
    unittest.main()
