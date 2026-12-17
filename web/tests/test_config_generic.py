"""Generic site configuration, path-derived security rules and scan locking.

All checks run against temporary roots; no production state, DB or .env file
is read or written.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import siteconf


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SiteConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def test_root_and_paths_follow_env(self):
        env = {
            "YATTERRA_ROOT": self.root,
            "YATTERRA_INFRA_NS": "infra-test",
            "YATTERRA_INFRA_NODE": "node-a",
            "YATTERRA_GPU_COUNT": "5",
            "YATTERRA_DNS_SERVERS": "9.9.9.9,1.1.1.1",
            "YATTERRA_RELAY_PORT_BASE": "25000",
        }
        with patch.dict(os.environ, env, clear=False):
            sc = _load("siteconf_generic", "siteconf.py")
            self.assertEqual(sc.ROOT, self.root)
            self.assertEqual(sc.platform_roots(), [os.path.abspath(self.root)])
            self.assertTrue(sc.is_platform_path(os.path.join(self.root, "web/app.py")))
            self.assertFalse(sc.is_platform_path("/tmp/elsewhere/app.py"))
            markers = sc.platform_secret_markers()
            self.assertIn(os.path.join(self.root, ".env"), markers)
            self.assertIn(os.path.join(self.root, "llm.conf"), markers)
            self.assertEqual(sc.INFRA_NS, "infra-test")
            self.assertEqual(sc.INFRA_NODE, "node-a")
            self.assertEqual(sc.DEFAULT_NODE, "node-a")
            self.assertEqual(sc.GPU_COUNT, 5)
            self.assertEqual(sc.dns_servers(), ["9.9.9.9", "1.1.1.1"])
            self.assertEqual(sc.RELAY_PORT_BASE, 25000)
            cfg = sc.public_config()
            self.assertEqual(cfg["infra_ns"], "infra-test")
            self.assertEqual(cfg["default_node"], "node-a")
            self.assertEqual(cfg["relay_port_base"], 25000)
            self.assertTrue({"minio", "mysql", "redis", "qdrant"}
                            <= set(cfg["services"]))
            self.assertIn("relay_host", cfg)
            self.assertIn("relay_ports", cfg)
            self.assertEqual(cfg["relay_host"], cfg["public_host"])
            self.assertEqual(cfg["services"]["mysql"], "mysql.infra-test.svc.cluster.local")
            self.assertNotIn("password", json.dumps(cfg).lower())
            self.assertNotIn("secret", json.dumps(cfg).lower())

    def test_unconfigured_root_keeps_legacy_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            sc = _load("siteconf_legacy", "siteconf.py")
            self.assertEqual(sc.ROOT, sc.DEFAULT_ROOT)
            self.assertIn(os.path.abspath(sc.LEGACY_ROOT), sc.platform_roots())
            self.assertTrue(sc.is_platform_path(
                os.path.join(sc.LEGACY_ROOT, "web/app.py")))
            self.assertTrue(sc.default_install_web_path().startswith(sc.LEGACY_ROOT))

    def test_dns_defaults_are_configurable(self):
        with patch.dict(os.environ, {"YATTERRA_CLUSTER_DNS_SERVER": "10.96.0.10",
                                     "YATTERRA_PUBLIC_DNS_SERVERS": "1.1.1.1,8.8.8.8"},
                         clear=False):
            sc = _load("siteconf_dns", "siteconf.py")
            self.assertEqual(sc.dns_servers(), ["10.96.0.10", "1.1.1.1", "8.8.8.8"])
        with patch.dict(os.environ, {"YATTERRA_DNS_SERVERS": ""}, clear=False):
            os.environ.pop("YATTERRA_DNS_SERVERS", None)
            sc = _load("siteconf_dns2", "siteconf.py")
            self.assertIn("10.43.0.10", sc.dns_servers())
            self.assertIn("223.5.5.5", sc.dns_servers())

    def test_lock_helper_cross_process(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("YATTERRA_")}
        env["YATTERRA_ROOT"] = self.root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import siteconf\n"
            "fd = siteconf.acquire_file_lock('scan', blocking=False)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        try:
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "LOCKED", proc.stderr.read() if not line else "")
            with patch.dict(os.environ, {"YATTERRA_ROOT": self.root}), \
                 patch.object(siteconf, "ROOT", self.root):
                with self.assertRaises(BlockingIOError):
                    siteconf.acquire_file_lock("scan", blocking=False)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        with patch.dict(os.environ, {"YATTERRA_ROOT": self.root}), \
             patch.object(siteconf, "ROOT", self.root):
            fd = siteconf.acquire_file_lock("scan", blocking=False)
            siteconf.release_file_lock(fd)
            # Explicitly release so the next test is independent.
            self.assertEqual(os.path.dirname(siteconf.lock_path("scan")),
                             os.path.join(self.root, ".locks"))


class PathDerivedSecurityRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.abspath(self.tmp.name)
        os.makedirs(os.path.join(self.root, "web"), exist_ok=True)
        self.ctx = patch.dict(os.environ, {"YATTERRA_ROOT": self.root})
        self.ctx.start()
        self.addCleanup(self.ctx.stop)
        self.root_patch = patch.object(siteconf, "ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def test_credential_exposure_sql_uses_dynamic_root(self):
        import credential_exposure as ce
        sql, _ = ce._risk_clause("l.file", "review")
        self.assertIn(self.root + "/", sql)
        self.assertNotIn("'/opt/yatterra/%'", sql)

    def test_platform_source_classification_uses_dynamic_root(self):
        sec = self._load_security()
        self.assertTrue(sec._platform_source(os.path.join(self.root, "web/app.py")))
        self.assertFalse(sec._platform_source("/opt/yatterra/web/app.py"))

    def test_agent_rules_follow_dynamic_root(self):
        import agent
        self.assertTrue(agent._ops_denied(f"cat {self.root}/.env"))
        self.assertTrue(agent._ops_denied(f"cat {self.root}/llm.conf"))
        self.assertTrue(agent._ops_denied(
            f"echo x > {self.root}/web/app.py"))
        self.assertFalse(agent._ops_denied("cat /opt/yatterra/.env"))
        self.assertIsNotNone(agent._host_write_denied(
            os.path.join(self.root, "web/approvals.py")))
        self.assertIsNone(agent._host_write_denied("/opt/yatterra/web/approvals.py"))
        ok, _ = agent._read_file_host(os.path.join(self.root, ".env"))
        self.assertFalse(ok)
        entries = agent._host_read_deny_entries()
        self.assertIn(os.path.join(self.root, ".env").lower(), entries)

    def test_ai_service_and_ide_agent_deny_lists_follow_dynamic_root(self):
        import ai_service
        import ide_agent
        for mod in (ai_service, ide_agent):
            entries = mod._read_file_deny_entries()
            self.assertIn(os.path.join(self.root, ".env").lower(), entries)
            self.assertIn(os.path.join(self.root, "llm.conf").lower(), entries)
            self.assertNotIn("/opt/yatterra/.env", entries)

    def test_platform_capacity_reads_db_conf_from_root(self):
        import platform_capacity as cap
        payloads = [
            {"result": {"collections": [{"name": "a"}]}},
            {"result": {"points_count": 1, "config": {"params": {"vectors": {"size": 3}}}}},
        ]
        import io
        fake_resp = [
            MagicMock(__enter__=MagicMock(return_value=io.BytesIO(json.dumps(p).encode())),
                      __exit__=MagicMock(return_value=False))
            for p in payloads
        ]
        m = mock_open(read_data=json.dumps({"qdrant_api_key": "tmp-key"}))
        with patch.object(cap.kb_service, "_qdrant_api_key", return_value=""), \
             patch.object(cap, "_qdrant_url", return_value="http://127.0.0.1:6333"), \
             patch.object(cap.urllib.request, "urlopen", side_effect=fake_resp), \
             patch("builtins.open", m):
            out = cap._qdrant()
        self.assertEqual(out["collection_count"], 1)
        m.assert_called_once_with(os.path.join(self.root, "db.conf"))

    def test_maintenance_defaults_follow_root(self):
        import maintenance_actions
        import maintenance_patches
        os.makedirs(os.path.join(self.root, "web"), exist_ok=True)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YATTERRA_MAINTENANCE_PATCH_ROOT", None)
            service = maintenance_actions.patch_service()
            self.assertEqual(service.root,
                             os.path.realpath(os.path.join(self.root, "web")))
            patch_service = maintenance_patches.PatchService()
            self.assertEqual(patch_service.root,
                             os.path.realpath(os.path.join(self.root, "web")))

    def test_maintenance_ingest_podwatch_default_root(self):
        import maintenance_ingest
        from maintenance_store import MaintenanceStore
        podwatch = os.path.join(self.root, "podwatch")
        profiles = os.path.join(podwatch, "profiles")
        os.makedirs(profiles, exist_ok=True)
        with open(os.path.join(profiles, "p.json"), "w") as f:
            json.dump({"findings": [{"id": "f1", "category": "service",
                                     "severity": "warning", "summary": "down"}]}, f)
        store = MaintenanceStore(os.path.join(self.root, "maintenance.db"))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YATTERRA_PODWATCH_DIR", None)
            self.assertEqual(maintenance_ingest.ingest_podwatch(store), 1)

    def test_relay_probe_host_prefers_explicit_config(self):
        with patch.dict(os.environ, {"YATTERRA_RELAY_CONNECT_HOST": "relay.test"},
                        clear=False):
            self.assertEqual(siteconf.relay_probe_host(), "relay.test")
        with patch.dict(os.environ, {"YATTERRA_RELAY_CONNECT_HOST": "",
                                     "YATTERRA_RELAY_HOST": "relay-entry"},
                        clear=False):
            self.assertEqual(siteconf.relay_probe_host(), "relay-entry")

    def test_oauth_defense_tmux_configurable(self):
        import defense_svc
        import tmux_terminal
        with patch.dict(os.environ, {
                "YATTERRA_DEFENSE_HOST": "relay-x",
                "YATTERRA_DEFENSE_JAILS": "j1,j2",
                "YATTERRA_REMOTE_TERMINAL_HOST": "term.example.test",
                "YATTERRA_REMOTE_TERMINAL_USER": "ops",
                "YATTERRA_REMOTE_TERMINAL_PORT": "2222",
        }, clear=False):
            self.assertEqual(defense_svc._defense_host(), "relay-x")
            self.assertEqual(defense_svc._defense_jails(), ["j1", "j2"])
            backend = tmux_terminal.RemoteTmuxBackend(key="/tmp/test-key")
            self.assertEqual((backend.host, backend.user, backend.port),
                             ("term.example.test", "ops", 2222))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SSEMARKET_OAUTH_APP_ID", None)
            os.environ.pop("UNISSO_OAUTH_TOKEN_URL", None)
            os.environ.pop("UNISSO_OAUTH_USERINFO_URL", None)
            os.environ.pop("YATERRA_BASE_URL", None)
            with patch.multiple(
                    siteconf,
                    SSEMARKET_OAUTH_APP_ID="app-test",
                    UNISSO_INTERNAL_BASE="http://sso.internal:9999",
                    PLATFORM_URL="https://console.example.test",
                    SSO_HOST="sso.example.test",
                    PUBLIC_SCHEME="https"):
                oauth = _load("oauth2_login_generic", "oauth2_login.py")
        self.assertEqual(oauth.SSEMARKET_APP_ID, "app-test")
        self.assertEqual(oauth.UNISSO_TOKEN_URL,
                         "http://sso.internal:9999/api/oauth/token")
        self.assertEqual(oauth.YATERRA_BASE_URL, "https://console.example.test")
        self.assertEqual(oauth._SSO_HOST, "https://sso.example.test")

    def test_infra_defaults_configured(self):
        with patch.dict(os.environ, {
                "YATTERRA_INFRA_NODE": "infra-node-x",
                "YATTERRA_INFRA_NS": "infra-ns",
                "YATTERRA_KAFKA_SERVICE": "kafka.infra-ns.svc.cluster.local",
                "YATTERRA_REDIS_SERVICE": "redis.infra-ns.svc.cluster.local",
                "YATTERRA_CLICKHOUSE_SERVICE": "ch.infra-ns.svc.cluster.local",
                "YATTERRA_GPU_COUNT": "7",
                "YATTERRA_DNS_SERVERS": "10.0.0.2",
        }, clear=False):
            sc = _load("siteconf_infra", "siteconf.py")
            self.assertEqual(sc.INFRA_NODE, "infra-node-x")
            self.assertEqual(sc.KAFKA_SERVICE, "kafka.infra-ns.svc.cluster.local")
            self.assertEqual(sc.GPU_COUNT, 7)
            self.assertEqual(sc.dns_servers(), ["10.0.0.2"])
        self.assertTrue(hasattr(siteconf, "GPU_COUNT"))
        self.assertTrue(hasattr(siteconf, "INFRA_NODE"))
        self.assertTrue(hasattr(siteconf, "FRPC_INTERNAL_PORT_OFFSET"))
        self.assertTrue(hasattr(siteconf, "REMOTE_TERMINAL_HOST"))

    def test_scan_lock_guard_serializes_across_handles(self):
        sec = self._load_security()
        try:
            import locks
            held = locks.FileLock("scan_svc", timeout=0)
            self.assertTrue(held.acquire())
            release = held.release
        except ImportError:
            fd = siteconf.acquire_file_lock("scan", blocking=False)
            release = lambda: siteconf.release_file_lock(fd)
        try:
            self.assertIsNone(sec._acquire_scan_guard())
        finally:
            release()
        guard = sec._acquire_scan_guard()
        self.assertIsNotNone(guard)
        try:
            self.assertIsNone(sec._acquire_scan_guard())
        finally:
            sec._release_scan_guard(guard)
        guard = sec._acquire_scan_guard()
        self.assertIsNotNone(guard)
        sec._release_scan_guard(guard)

    def _load_security(self):
        mp = patch.dict(sys.modules)
        mp.start()
        self.addCleanup(mp.stop)
        for name in ("audit", "groups", "scan_svc", "artex_svc"):
            sys.modules[name] = MagicMock()
        api_pkg = types.ModuleType("api")
        api_pkg.__path__ = [str(ROOT / "api")]
        sys.modules["api"] = api_pkg
        auth = types.ModuleType("api._auth")
        auth.require_auth = lambda *a, **k: (lambda fn: fn)
        auth.current_username = lambda: "tester"
        sys.modules["api._auth"] = auth
        spec = importlib.util.spec_from_file_location(
            "security_generic_under_test", ROOT / "api/security.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class SubprocessConfigTests(unittest.TestCase):
    def test_fresh_imports_with_custom_site(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = r"""
import json, os, sys
import siteconf
import agent, ai_service, ide_agent, credential_exposure, platform_capacity
import defense_svc, tmux_terminal, oauth2_login, users, minio_svc, db_svc
import kafka_svc, clickhouse_svc, groups
root = os.environ["YATTERRA_ROOT"]
out = {
    "root": siteconf.ROOT,
    "roots": siteconf.platform_roots(),
    "risk": credential_exposure._risk_clause("l.file", "review")[0],
    "agent_env": agent._ops_denied(f"cat {root}/.env"),
    "agent_old": agent._ops_denied("cat /opt/yatterra/.env"),
    "agent_write": agent._host_write_denied(f"{root}/web/x.py") is not None,
    "ai_deny": os.path.join(root, ".env").lower() in ai_service._read_file_deny_entries(),
    "ide_deny": os.path.join(root, ".env").lower() in ide_agent._read_file_deny_entries(),
    "infra_nodes": [m.INFRA_NODE for m in (minio_svc, db_svc, kafka_svc, clickhouse_svc)],
    "kafka_svc": kafka_svc.KAFKA_DNS,
    "gpu": groups.GPU_COUNT,
    "defense": defense_svc._defense_host(),
    "tmux_host": tmux_terminal.RemoteTmuxBackend(key="/tmp/k").host,
    "oauth_unisso": oauth2_login.UNISSO_TOKEN_URL,
    "users_fallback": users._mysql_fallback_host(),
    "cap_ns": platform_capacity.NS,
    "cap_conf": siteconf.path("db.conf"),
    "maint_web": siteconf.default_install_web_path(),
    "config": siteconf.public_config(),
}
print("RESULT:" + json.dumps(out))
"""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("YATTERRA_", "SSEMARKET_", "UNISSO_", "YATERRA_"))}
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "YATTERRA_ROOT": tmp.name,
            "YATTERRA_INFRA_NS": "infra-x",
            "YATTERRA_INFRA_NODE": "node-x",
            "YATTERRA_GPU_COUNT": "6",
            "YATTERRA_KAFKA_SERVICE": "kafka.infra-x.svc.cluster.local",
            "YATTERRA_DEFENSE_HOST": "relay-x",
            "YATTERRA_REMOTE_TERMINAL_HOST": "term-x",
            "YATTERRA_REMOTE_TERMINAL_KEY": "/tmp/k",
            "YATTERRA_REMOTE_TERMINAL_PODS": "tencentcloud",
            "UNISSO_OAUTH_INTERNAL_BASE": "http://sso.internal:9999",
            "YATTERRA_DOMAIN": "site.example.test",
            "YATTERRA_PUBLIC_HOST": "site.example.test",
            "YATTERRA_WEB_PUBLIC_BASE": "25000",
        })
        proc = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                              env=env, capture_output=True, text=True, timeout=90)
        if proc.returncode != 0:
            self.fail("subprocess failed:\n%s\n%s" % (proc.stdout, proc.stderr))
        line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT:"))
        out = json.loads(line[len("RESULT:"):])
        self.assertEqual(out["root"], tmp.name)
        self.assertEqual(out["roots"], [os.path.abspath(tmp.name)])
        self.assertIn(tmp.name + "/", out["risk"])
        self.assertTrue(out["agent_env"])
        self.assertFalse(out["agent_old"])
        self.assertTrue(out["agent_write"])
        self.assertTrue(out["ai_deny"])
        self.assertTrue(out["ide_deny"])
        self.assertEqual(out["infra_nodes"], ["node-x"] * 4)
        self.assertEqual(out["kafka_svc"], "kafka.infra-x.svc.cluster.local")
        self.assertEqual(out["gpu"], 6)
        self.assertEqual(out["defense"], "relay-x")
        self.assertEqual(out["tmux_host"], "term-x")
        self.assertEqual(out["oauth_unisso"], "http://sso.internal:9999/api/oauth/token")
        self.assertEqual(out["users_fallback"],
                         "mysql.infra-x.svc.cluster.local")
        self.assertEqual(out["cap_ns"], "infra-x")
        self.assertEqual(out["cap_conf"], os.path.join(tmp.name, "db.conf"))
        self.assertEqual(out["maint_web"], os.path.join(tmp.name, "web"))
        self.assertEqual(out["config"]["infra_ns"], "infra-x")
        self.assertEqual(out["config"]["default_node"], "node-x")
        self.assertEqual(out["config"]["relay_port_base"], 25000)
        self.assertEqual(out["config"]["services"]["minio"],
                         "minio.infra-x.svc.cluster.local")


if __name__ == "__main__":
    unittest.main()
