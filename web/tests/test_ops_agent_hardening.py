"""Ops agent / approval hardening tests for ARTEX findings #409/#412/#418/#420/#429/#415.

Covers:
- host command policy: sensitive platform names/globs are hard-denied (not just
  "confirm"), shell glob chars are rejected from the read-only allowlist, benign
  whitelisted commands still work;
- host read_file/grep/list_dir guards reject sensitive paths and _GREP_PY skips
  sensitive platform filenames, while pod runner behaviour is unchanged;
- cmd_policy.decide hard-denies sensitive/glob commands in every mode (incl.
  auto_mode=off/rules/llm) and never calls the LLM judge;
- approvals HTTP endpoints reject Bearer auth (even a valid super token) and
  still accept interactive admin sessions;
- POST /api/agents/run (and /api/harnesses/<name>/run) reject Bearer requests
  for host-runner agents while keeping session login and pod-runner tokens.

Loads flat modules standalone with stubbed deps — no DB, no production state.
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_AGENT_DEPS = ["audit", "groups", "siteconf", "remote_hosts", "llm",
               "agent_conf", "mcp_client", "users", "cert_alerts"]


class HostCmdPolicyHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)
        for n in _AGENT_DEPS:
            sys.modules[n] = MagicMock()
        self.agent = load("agent", "agent.py")

    # --- hard deny: sensitive platform names & globs ---

    def test_sensitive_globs_are_hard_denied(self):
        for cmd in (
            "cat /opt/yatterra/.*",
            "cat /opt/yatterra/*",
            "cat /opt/yatterra/.[a-z]*",
            "cat /mnt/sdb/groups/.*",
            "cat /root/.*",
            "cat /etc/rancher/.*",
            "cat /opt/yatterra/web/.*",
        ):
            self.assertTrue(self.agent.sensitive_cmd(cmd), cmd)
            self.assertFalse(self.agent._ops_safe(cmd), cmd)
            self.assertEqual(self.agent.host_cmd_decision(cmd), "deny", cmd)

    def test_sensitive_platform_names_are_hard_denied(self):
        names = (
            "remote_hosts.json", "groups.json", "db_creds.json",
            "minio_keys.json", "minio.conf", "db.conf", "llm.conf",
            "llm_providers.json", "agent.conf", "proxy_mappings.json",
            "secret.key", "credential_identity.key", "credential_exposure",
            ".runtime-fleet", ".runtime-fleet.env", "approvals.json",
            "deploys.json", "k3s.yaml", "k3s-serving", "client-admin",
            "client-ca", "server-ca", "service.key", "ipsec.psk",
            "authorized_keys", "id_ed25519", "id_rsa", "backup-identity",
            "cd_keys", "known_hosts",
        )
        for name in names:
            cmd = f"cat /opt/yatterra/{name}"
            self.assertTrue(self.agent.sensitive_cmd(cmd), cmd)
            self.assertEqual(self.agent.host_cmd_decision(cmd), "deny", cmd)
        for cmd in (
            "cat /etc/shadow",
            "cat /etc/sudoers",
            "cat /etc/rancher/k3s/k3s.yaml",
            "cat /root/.ssh/authorized_keys",
            "cat /root/.ssh/id_ed25519",
            "cat /home/cloud/.ssh/known_hosts",
            "cat /opt/yatterra/web/certs/server.pem",
            "cat /opt/yatterra/web/certs/private.key",
        ):
            self.assertTrue(self.agent.sensitive_cmd(cmd), cmd)
            self.assertEqual(self.agent.host_cmd_decision(cmd), "deny", cmd)

    def test_shell_glob_metachars_never_allow(self):
        for cmd in ("cat /tmp/*.txt", "ls ?", "ls [ab]", "cat ~/.bashrc"):
            self.assertIsNotNone(self.agent._SAFE_CMD_METACHAR_RE.search(cmd), cmd)
            self.assertNotEqual(self.agent.host_cmd_decision(cmd), "allow", cmd)

    # --- benign whitelist still allowed ---

    def test_benign_readonly_whitelist_still_allowed(self):
        for cmd in (
            "df -h", "du -sh /var/log", "free -m", "uptime",
            "ls -la /var/log", "ls /var/log", "cat /etc/hostname",
            "uname -a", "journalctl -u yatterra-web -n 50",
            "systemctl status yatterra-web", "kubectl get pods -A",
            "kubectl get nodes", "docker ps", "nvidia-smi",
            "grep -rn TODO /opt/yatterra/web", "ss -lntp", "ps aux",
        ):
            self.assertFalse(self.agent.sensitive_cmd(cmd), cmd)
            self.assertTrue(self.agent._ops_safe(cmd), cmd)
            self.assertEqual(self.agent.host_cmd_decision(cmd), "allow", cmd)

    # --- read_file host guard ---

    def test_read_file_host_denies_sensitive_names(self):
        for p in (
            "/opt/yatterra/remote_hosts.json",
            "/opt/yatterra/groups.json",
            "/opt/yatterra/db_creds.json",
            "/opt/yatterra/minio_keys.json",
            "/opt/yatterra/minio.conf",
            "/opt/yatterra/llm_providers.json",
            "/opt/yatterra/agent.conf",
            "/opt/yatterra/proxy_mappings.json",
            "/opt/yatterra/secret.key",
            "/opt/yatterra/credential_identity.key",
            "/opt/yatterra/credential_exposure",
            "/opt/yatterra/.runtime-fleet.env",
            "/opt/yatterra/approvals.json",
            "/opt/yatterra/deploys.json",
            "/opt/yatterra/web/.env",
            "/etc/rancher/k3s/k3s.yaml",
            "/etc/rancher/k3s/k3s-serving",
            "/etc/rancher/k3s/client-admin.key",
            "/etc/rancher/k3s/client-ca.crt",
            "/etc/rancher/k3s/server-ca.crt",
            "/etc/rancher/k3s/service.key",
            "/etc/shadow", "/etc/sudoers",
            "/root/.ssh/authorized_keys", "/root/.ssh/id_ed25519",
            "/root/.ssh/known_hosts", "/root/backup-identity",
            "/root/cd_keys", "/root/.ssh/config",
            "/home/cloud/.ssh/known_hosts",
            "/opt/yatterra/web/certs/server.pem",
        ):
            ok, out = self.agent._read_file_host(p)
            self.assertFalse(ok, p)
            self.assertIn("安全限制", out, p)

    def test_read_file_host_allows_benign_temp_file(self):
        fd, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("benign-info")
            ok, out = self.agent._read_file_host(path)
            self.assertTrue(ok)
            self.assertIn("benign-info", out)
        finally:
            os.remove(path)

    # --- grep/list_dir host path guard ---

    def test_grep_and_list_dir_host_deny_sensitive_paths(self):
        for p in (
            "/root", "/root/.ssh", "/root/.ssh/id_rsa",
            "/etc/rancher", "/etc/rancher/k3s",
            "/opt/yatterra/remote_hosts.json",
            "/opt/yatterra/groups.json",
            "/opt/yatterra/.env",
            "/home/cloud/.ssh",
        ):
            ok, out = self.agent._grep("host", None, "SECRET", p, "", 10, 5, 20000)
            self.assertFalse(ok, f"grep {p}")
            self.assertIn("安全限制", out, f"grep {p}")
            ok, out = self.agent._list_dir("host", None, p, 1, 10, 5, 20000)
            self.assertFalse(ok, f"list_dir {p}")
            self.assertIn("安全限制", out, f"list_dir {p}")

    def test_grep_host_guard_uses_realpath_for_symlink(self):
        tmp = tempfile.mkdtemp()
        try:
            link = os.path.join(tmp, "innocent")
            try:
                os.symlink("/root/.ssh", link)
            except OSError:
                self.skipTest("cannot create symlink")
            ok, out = self.agent._grep("host", None, "x", link, "", 10, 5, 20000)
            self.assertFalse(ok)
            self.assertIn("安全限制", out)
            ok, out = self.agent._list_dir("host", None, link, 1, 10, 5, 20000)
            self.assertFalse(ok)
            self.assertIn("安全限制", out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_grep_py_skips_sensitive_files_on_host(self):
        tmp = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmp, "notes.txt"), "w") as f:
                f.write("NEEDLE benign line\n")
            for secret in ("remote_hosts.json", "groups.json", ".env",
                           "llm.conf", "approvals.json", "secret.key"):
                with open(os.path.join(tmp, secret), "w") as f:
                    f.write("NEEDLE secret line\n")
            ok, out = self.agent._grep("host", None, "NEEDLE", tmp, "", 50, 10, 20000)
            self.assertTrue(ok, out)
            self.assertIn("notes.txt", out)
            for secret in ("remote_hosts.json", "groups.json", ".env",
                           "llm.conf", "approvals.json", "secret.key"):
                self.assertNotIn(secret, out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pod_runner_grep_list_dir_unchanged(self):
        with patch.object(self.agent, "_pytool", return_value=(True, "pod-ok")) as pt:
            ok, out = self.agent._list_dir("pod", "some-pod", "/root/.ssh",
                                           1, 10, 5, 20000)
            self.assertTrue(ok)
            self.assertEqual(out, "pod-ok")
            self.assertTrue(pt.called)
            pt.reset_mock()
            ok, out = self.agent._grep("pod", "some-pod", "x", "/root/.ssh",
                                       "", 10, 5, 20000)
            self.assertTrue(ok)
            self.assertEqual(out, "pod-ok")
            args = pt.call_args[0][1]
            self.assertEqual(args[-1], "0")  # sensitive-file skip off for pod

    def test_exec_tool_host_hard_denies_before_approval_gate(self):
        cfg = {"limits": {"cmd_timeout": 5, "out_max_kb": 10}}
        with patch.object(self.agent.approvals, "gate") as gate:
            for cmd in ("cat /opt/yatterra/.*",
                        "cat /opt/yatterra/remote_hosts.json"):
                ok, out = self.agent._exec_tool(
                    {"id": "ops", "runner": "host"}, None, "run",
                    {"command": cmd}, cfg,
                    user={"username": "a", "role": "admin"})
                self.assertFalse(ok, cmd)
                self.assertIn("拒绝", out, cmd)
            gate.assert_not_called()


class CmdPolicyHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)
        for n in _AGENT_DEPS + ["kvcache", "llm_json"]:
            sys.modules[n] = MagicMock()
        self.agent = load("agent", "agent.py")
        sys.modules["agent"] = self.agent
        self.approvals = load("approvals_under_test", "approvals.py")
        self.store = {"seq": 0, "items": []}
        self.approvals._load = lambda: self.store
        self.approvals._save = lambda data: None
        self.cp = load("cmd_policy", "cmd_policy.py")
        self.llm = sys.modules["llm"]
        self.llm_json = sys.modules["llm_json"]
        self.kvcache = sys.modules["kvcache"]
        self.kvcache.get.return_value = None
        self.kvcache.set.return_value = True

    def test_sensitive_and_glob_denied_in_llm_mode_without_llm(self):
        for cmd in (
            "cat /opt/yatterra/.*",
            "cat /opt/yatterra/remote_hosts.json",
            "cat /opt/yatterra/minio_keys.json",
            "cat /mnt/sdb/groups/.*",
            "cat /root/.*",
            "cat /etc/rancher/k3s/k3s.yaml",
        ):
            with patch.dict(os.environ, {"YATTERRA_AUTO_APPROVE": "llm"}):
                v = self.cp.decide("run", {"command": cmd}, "host")
            self.assertEqual(v["decision"], "deny", cmd)
            self.assertEqual(v["layer"], "deny_rules", cmd)
        self.llm.chat.assert_not_called()
        self.llm_json.parse_json_retry.assert_not_called()

    def test_read_file_sensitive_path_denied_in_llm_mode(self):
        with patch.dict(os.environ, {"YATTERRA_AUTO_APPROVE": "llm"}):
            v = self.cp.decide("read_file",
                               {"path": "/opt/yatterra/remote_hosts.json"}, "host")
        self.assertEqual(v["decision"], "deny")
        self.assertEqual(v["layer"], "deny_rules")
        self.llm.chat.assert_not_called()

    def test_hard_deny_precedes_off_mode(self):
        for cmd in ("cat /opt/yatterra/.*", "cat /opt/yatterra/remote_hosts.json",
                    "rm -rf /"):
            with patch.dict(os.environ, {"YATTERRA_AUTO_APPROVE": "off"}):
                v = self.cp.decide("run", {"command": cmd}, "host")
            self.assertEqual(v["decision"], "deny", cmd)
            self.assertEqual(v["layer"], "deny_rules", cmd)
        # normal command still queues under off mode (legacy semantics kept)
        with patch.dict(os.environ, {"YATTERRA_AUTO_APPROVE": "off"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "queue")
        self.assertEqual(v["layer"], "off")
        self.llm.chat.assert_not_called()

    def test_sensitive_denied_in_rules_mode(self):
        with patch.dict(os.environ, {"YATTERRA_AUTO_APPROVE": "rules"}):
            v = self.cp.decide("run", {"command": "cat /opt/yatterra/.*"}, "host")
        self.assertEqual(v["decision"], "deny")
        self.assertEqual(v["layer"], "deny_rules")
        self.llm.chat.assert_not_called()


_USERS = {
    "g": {"username": "g", "role": "guest"},
    "u": {"username": "u", "role": "user"},
    "a": {"username": "a", "role": "admin"},
    "s": {"username": "s", "role": "super"},
}


def fake_users():
    u = MagicMock()
    u.get_user.side_effect = lambda name: _USERS.get(name)
    u.verify_token.side_effect = lambda token: _USERS.get("s") if token else None
    u.has_perm.return_value = True
    u.can_pod.return_value = True
    u.is_active.side_effect = (
        lambda user: isinstance(user, dict)
        and (user.get("status") or "active") == "active")
    return u


class ApprovalsEndpointHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)
        sys.modules["siteconf"] = MagicMock()
        sys.modules["users"] = fake_users()
        sys.modules["cert_alerts"] = MagicMock()
        self.approvals = load("approvals_under_test", "approvals.py")
        self.approvals.list_records = lambda **kw: []
        self.approvals.mode = lambda: "high"
        self.approved, self.rejected, self.verified = [], [], []
        self.approvals.approve = lambda aid, actor_user=None: (
            self.approved.append((aid, actor_user)) or (True, "ok"))
        self.approvals.reject = lambda aid, actor_user=None, reason="": (
            self.rejected.append((aid, actor_user, reason)) or (True, "ok"))
        self.approvals.verify_pending = lambda limit=5: (
            self.verified.append(limit) or (0, []))

        from flask import Flask
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(self.approvals.approvals_bp)
        self.client = app.test_client()

    def _login(self, who):
        with self.client.session_transaction() as s:
            s["logged_in"] = True
            s["user"] = who

    def test_bearer_rejected_on_all_approval_endpoints(self):
        # verify_token returns super for any token: old code was a zero-login bypass
        endpoints = (
            ("get", "/api/agents/approvals", None),
            ("post", "/api/agents/approve", {"id": "ap-1"}),
            ("post", "/api/agents/reject", {"id": "ap-1"}),
            ("post", "/api/agents/approvals/verify", {"limit": 1}),
        )
        for method, path, body in endpoints:
            kwargs = {"headers": {"Authorization": "Bearer yt_super_token"}}
            if body is not None:
                kwargs["json"] = body
            resp = getattr(self.client, method)(path, **kwargs)
            self.assertEqual(resp.status_code, 403, path)
            msg = json.dumps(resp.get_json(), ensure_ascii=False)
            self.assertIn("Bearer", msg, path)
            self.assertIn("交互式", msg, path)
        self.assertEqual(self.approved, [])
        self.assertEqual(self.rejected, [])
        self.assertEqual(self.verified, [])

    def test_lowercase_bearer_also_rejected(self):
        resp = self.client.get(
            "/api/agents/approvals",
            headers={"Authorization": "bearer yt_super_token"})
        self.assertEqual(resp.status_code, 403)

    def test_session_admin_still_accepted(self):
        self._login("a")
        resp = self.client.get("/api/agents/approvals")
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post("/api/agents/approve", json={"id": "ap-1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.approved), 1)
        self.assertEqual(self.approved[0][0], "ap-1")
        self.assertEqual(self.approved[0][1].get("username"), "a")
        resp = self.client.post("/api/agents/reject",
                                json={"id": "ap-1", "reason": "no"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.rejected), 1)
        resp = self.client.post("/api/agents/approvals/verify", json={"limit": 1})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.verified, [1])

    def test_session_super_still_accepted(self):
        self._login("s")
        self.assertEqual(
            self.client.get("/api/agents/approvals").status_code, 200)


class AgentsRunBearerTests(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)

        self.users = fake_users()
        sys.modules["users"] = self.users

        self.agents_cfg = {
            "ops": {"id": "ops", "label": "ops", "runner": "host", "tools": {}},
            "custom": {"id": "custom", "label": "custom", "runner": "host",
                       "tools": {}},
            "build": {"id": "build", "label": "build", "runner": "pod",
                      "tools": {}},
        }
        self.agent_conf = MagicMock()
        self.agent_conf.load_agents.return_value = list(self.agents_cfg.values())
        self.agent_conf.get_agent.side_effect = lambda aid: self.agents_cfg.get(aid)
        self.harness_docs = {
            "hostflow": {"name": "hostflow",
                         "nodes": [{"id": "n1", "agent": "ops"}], "edges": []},
            "hostcustom": {"name": "hostcustom",
                           "nodes": [{"id": "n1", "agent": "custom"}], "edges": []},
            "podflow": {"name": "podflow",
                        "nodes": [{"id": "n1", "agent": "build"}], "edges": []},
        }
        self.agent_conf.load_harness.side_effect = (
            lambda name, username=None: self.harness_docs.get(name))
        sys.modules["agent_conf"] = self.agent_conf

        self.agent_mod = MagicMock()
        self.agent_mod.agent_required_perm.side_effect = (
            lambda adef: "group.terminal"
            if (adef or {}).get("runner") == "pod" else "infra.host")
        sys.modules["agent"] = self.agent_mod

        self.agent_runs = MagicMock()
        self.agent_runs.RunCapacityError = type("RunCapacityError", (Exception,), {})
        run = MagicMock()
        run.id = "run-abc"
        self.agent_runs.start.return_value = run
        self.agent_runs.load_history.return_value = []
        self.agent_runs.load_session_history.return_value = []
        sys.modules["agent_runs"] = self.agent_runs

        self.harness_runs = MagicMock()
        sys.modules["harness_runs"] = self.harness_runs
        sys.modules["browser_assistant"] = MagicMock()

        self.groups = MagicMock()
        self.groups.load_state.return_value = {
            "groups": {"pod1": {"name": "pod1"}}}
        self.groups.pod_status.return_value = "Running"
        sys.modules["groups"] = self.groups
        sys.modules["audit"] = MagicMock()

        api_pkg = types.ModuleType("api")
        api_pkg.__path__ = [str(ROOT / "api")]
        sys.modules["api"] = api_pkg
        auth = load("api._auth", "api/_auth.py")
        api_pkg._auth = auth
        sys.modules["api._auth"] = auth

        self.mod = load("agents_api_under_test", "api/agents.py")

        from flask import Flask
        from middleware.error_handler import register_error_handlers
        app = Flask(__name__)
        app.secret_key = "test"
        register_error_handlers(app)
        app.register_blueprint(self.mod.agents_bp)
        app.register_blueprint(self.mod.harnesses_bp)
        self.client = app.test_client()

    def _login(self, who):
        with self.client.session_transaction() as s:
            s["logged_in"] = True
            s["user"] = who

    def test_bearer_rejected_for_host_agents_run(self):
        for mode in ("ops", "custom"):
            self.agent_runs.start.reset_mock()
            resp = self.client.post(
                "/api/agents/run", json={"mode": mode, "message": "hi"},
                headers={"Authorization": "Bearer yt_super_token"})
            self.assertEqual(resp.status_code, 403, mode)
            msg = json.dumps(resp.get_json(), ensure_ascii=False)
            self.assertIn("宿主机 agent 仅允许交互式登录会话运行", msg, mode)
            self.agent_runs.start.assert_not_called()

    def test_session_allowed_for_host_agent_run(self):
        self._login("a")
        resp = self.client.post("/api/agents/run",
                                json={"mode": "ops", "message": "hi"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json().get("run_id"), "run-abc")
        self.agent_runs.start.assert_called_once()

    def test_bearer_still_allowed_for_pod_agent_run(self):
        resp = self.client.post(
            "/api/agents/run",
            json={"mode": "build", "name": "pod1", "message": "hi"},
            headers={"Authorization": "Bearer yt_super_token"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json().get("run_id"), "run-abc")
        self.agent_runs.start.assert_called_once()

    def test_harness_bearer_host_rejected_pod_allowed(self):
        for hname in ("hostflow", "hostcustom"):
            resp = self.client.post(
                f"/api/harnesses/{hname}/run", json={},
                headers={"Authorization": "Bearer yt_super_token"})
            self.assertEqual(resp.status_code, 403, hname)
            msg = json.dumps(resp.get_json(), ensure_ascii=False)
            self.assertIn("宿主机 agent 仅允许交互式登录会话运行", msg, hname)
        self.harness_runs.start.assert_not_called()

        resp = self.client.post(
            "/api/harnesses/podflow/run", json={},
            headers={"Authorization": "Bearer yt_super_token"})
        self.assertEqual(resp.status_code, 200)
        self.harness_runs.start.assert_called_once()

    def test_harness_session_host_allowed(self):
        self._login("a")
        resp = self.client.post("/api/harnesses/hostflow/run", json={})
        self.assertEqual(resp.status_code, 200)
        self.harness_runs.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
