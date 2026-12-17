"""Node join safety/config tests: no hardcoded credentials or local-only server."""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import node_install
import node_join
import nodes


class NodeJoinAuthAndServer(unittest.TestCase):
    def test_no_hardcoded_default_password_or_server(self):
        src = (ROOT / "node_join.py").read_text()
        self.assertNotIn("041104", src)
        self.assertNotIn("172.16.156.28", src)
        self.assertNotIn("--password\", default=", src)

    def test_loopback_kubeconfig_server_is_rejected(self):
        args = mock.Mock(server=None)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YATTERRA_K3S_SERVER", None)
            with mock.patch.object(node_join, "_run", return_value=(
                    True, "https://127.0.0.1:6443", "")):
                with self.assertRaises(RuntimeError):
                    node_join._resolve_server(args)

    def test_explicit_env_server_wins(self):
        args = mock.Mock(server=None)
        with mock.patch.dict(os.environ, {"YATTERRA_K3S_SERVER": "https://10.0.0.1:6443"}):
            self.assertEqual(node_join._resolve_server(args), "https://10.0.0.1:6443")

    def test_identity_file_uses_key_and_password_uses_env_not_argv(self):
        args = mock.Mock(port=2222, user="deploy", host="node.example")
        cmd, env = node_join._ssh_cmd(args, "true", "/tmp/id", None)
        self.assertIn("-i", cmd)
        self.assertNotIn("sshpass", cmd)
        self.assertNotIn("SSHPASS", env)
        cmd2, env2 = node_join._ssh_cmd(args, "true", None, "very-secret")
        self.assertEqual(cmd2[:2], ["sshpass", "-e"])
        self.assertNotIn("very-secret", " ".join(cmd2))
        self.assertEqual(env2["SSHPASS"], "very-secret")

    def test_locked_json_update_is_atomic_and_preserves_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "remote_hosts.json"
            path.write_text("[]\n")
            os.chmod(path, 0o640)
            out = node_join._locked_update_json(
                path, lambda data: data + [{"name": "n1"}])
            self.assertEqual(out, [{"name": "n1"}])
            self.assertEqual(json.loads(path.read_text()), [{"name": "n1"}])
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual([p.name for p in Path(tmp).iterdir()
                              if p.name.endswith(".tmp")], [])
            with self.assertRaises(RuntimeError):
                path.write_text("{broken")
                node_join._locked_update_json(path, lambda data: data)

    def test_node_names_are_rfc1123_lowercase(self):
        for bad in ("Upper", "has_under", "-dash", "dash-", "a" * 64, "local"):
            with self.assertRaises(node_install.PlanError):
                node_install.plan_node(bad, "cpu", ["/"], "host.example")
        self.assertEqual(
            node_install.plan_node("node-01", "cpu", ["/"], "host.example")["name"],
            "node-01")


class NodeProfileConcurrency(unittest.TestCase):
    def test_concurrent_profile_updates_do_not_lose_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nodes.json"
            with mock.patch.dict(os.environ, {"YATTERRA_NODES_JSON_PATH": str(path)}):
                errors = []

                def worker(i):
                    try:
                        ok, _ = nodes.update_profiles({("node%d" % i): {"gpu_ids": [i]}})
                        if not ok:
                            errors.append(i)
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
                saved = json.loads(path.read_text())
                self.assertEqual({k for k in saved if k.startswith("node")},
                                 {"node%d" % i for i in range(12)})


if __name__ == "__main__":
    unittest.main()
