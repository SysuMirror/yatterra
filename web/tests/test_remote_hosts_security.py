"""Credential-handling safety checks for remote host transport."""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import remote_hosts


class RemoteHostAuthTests(unittest.TestCase):
    def test_identity_preferred_and_password_uses_env(self):
        cfg = {"identity_file": str(Path(__file__)), "user": "u", "host": "h",
               "port": 2222, "password": "secret-pw"}
        argv = remote_hosts._ssh_argv(cfg, "true")
        self.assertIn("-i", argv)
        self.assertNotIn("sshpass", argv)
        self.assertNotIn("secret-pw", " ".join(argv))

        cfg2 = dict(cfg, identity_file="/no/such/key")
        argv2 = remote_hosts._ssh_argv(cfg2, "true")
        self.assertEqual(argv2[:2], ["sshpass", "-e"])
        self.assertNotIn("secret-pw", " ".join(argv2))
        self.assertEqual(remote_hosts._ssh_env(cfg2)["SSHPASS"], "secret-pw")

    def test_collect_passes_sudo_secret_via_stdin_not_argv(self):
        cfg = {"name": "n", "host": "h", "user": "u", "port": 22,
               "identity_file": str(Path(__file__)), "password": "p",
               "sudo_password": "sudo-secret", "vllm": {}}
        done = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with mock.patch.object(remote_hosts.subprocess, "run", return_value=done) as run:
            remote_hosts.collect(cfg, timeout=5)
        args, kwargs = run.call_args
        joined = " ".join(args[0])
        self.assertNotIn("sudo-secret", joined)
        self.assertNotIn("c3Vkby1zZWNyZXQ", joined)  # base64 of the secret
        self.assertEqual(kwargs.get("input"), "sudo-secret")


class RemoteHostsParallelTests(unittest.TestCase):
    def test_all_hosts_preserves_order(self):
        cfg = [{"name": "a"}, {"name": "b"}]
        with mock.patch.object(remote_hosts, "load", return_value=cfg), \
                mock.patch.object(remote_hosts, "collect", side_effect=lambda c: {"n": c["name"]}):
            out = remote_hosts.all_hosts()
        self.assertEqual([x["name"] for x in out], ["a", "b"])
        self.assertEqual([x["data"]["n"] for x in out], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
