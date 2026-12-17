"""GET /api/site-config: authenticated, read-only, non-secret site display config."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SiteConfigApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "web"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)

    def _env(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("YATTERRA_")}
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "YATTERRA_ROOT": self.root,
            "YATTERRA_WEB_DIR": os.path.join(self.root, "web"),
            "YATTERRA_STATE_DIR": os.path.join(self.root, "state"),
            "YATTERRA_ROLE": "api",
            "YATTERRA_SECRET_KEY": "test-secret",
            "YATTERRA_TERMINAL_BACKEND": "sqlite",
            "YATTERRA_DB_BACKEND": "sqlite",
            "YATTERRA_SCAN_DISABLED": "1",
            "YATTERRA_CERT_ALERTS_DISABLED": "1",
            "YATTERRA_GROUP_GUARD": "0",
            "YATTERRA_TERMINAL_RECOVERY_ENABLED": "0",
            "YATTERRA_DOMAIN": "site.example.test",
            "YATTERRA_PUBLIC_HOST": "site.example.test",
            "YATTERRA_PUBLIC_SCHEME": "https",
            "YATTERRA_INFRA_NS": "infra-test",
            "YATTERRA_GROUP_NS": "groups-test",
            "YATTERRA_INFRA_NODE": "node-test",
            "YATTERRA_DEFAULT_NODE": "node-default",
            "YATTERRA_WEB_PUBLIC_BASE": "25000",
            "YATTERRA_SSH_PUBLIC_BASE": "24000",
            "YATTERRA_GUI_PORT": "26000",
            "YATTERRA_MINIO_SERVICE": "minio.infra-test.svc.cluster.local",
            "YATTERRA_MYSQL_SERVICE": "mysql.infra-test.svc.cluster.local",
            "YATTERRA_REDIS_SERVICE": "redis.infra-test.svc.cluster.local",
            "YATTERRA_QDRANT_SERVICE": "qdrant.infra-test.svc.cluster.local",
            "YATTERRA_RESERVED_SUBDOMAINS": "www,cloud,sso,admin,reserved",
            "YATTERRA_RELAY_PORTS": '{"mysql": 25006}',
        })
        return env

    def _run(self, script):
        proc = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                              env=self._env(), capture_output=True, text=True,
                              timeout=120)
        if proc.returncode != 0:
            self.fail("subprocess failed rc=%s\nSTDOUT:\n%s\nSTDERR:\n%s"
                      % (proc.returncode, proc.stdout, proc.stderr))
        for line in proc.stdout.splitlines():
            if line.startswith("RESULT:"):
                return json.loads(line[len("RESULT:"):])
        self.fail("no RESULT line:\n%s\n%s" % (proc.stdout, proc.stderr))

    def test_requires_login_and_returns_non_secret_display_config(self):
        script = r"""
import json
import app
c = app.app.test_client()
out = {}
r = c.get("/api/site-config")
out["anon"] = {"status": r.status_code, "json": r.get_json()}
with c.session_transaction() as s:
    s["logged_in"] = True
    s["user"] = "alice"
r = c.get("/api/site-config")
out["session"] = {"status": r.status_code, "json": r.get_json(),
                  "cache": r.headers.get("Cache-Control")}
orig = app.users.verify_token
app.users.verify_token = lambda token: ({"username": "api", "role": "user"}
                                        if token == "test-token" else None)
try:
    r = c.get("/api/site-config", headers={"Authorization": "Bearer test-token"})
    out["bearer"] = {"status": r.status_code, "json": r.get_json()}
finally:
    app.users.verify_token = orig
print("RESULT:" + json.dumps(out))
"""
        out = self._run(script)
        self.assertEqual(out["anon"]["status"], 401)
        self.assertEqual(out["session"]["status"], 200)
        self.assertIn("no-store", out["session"]["cache"])
        self.assertEqual(out["bearer"]["status"], 200)
        data = out["session"]["json"]
        self.assertEqual(data["domain"], "site.example.test")
        self.assertEqual(data["public_host"], "site.example.test")
        self.assertEqual(data["public_scheme"], "https")
        self.assertEqual(data["infra_ns"], "infra-test")
        self.assertEqual(data["group_ns"], "groups-test")
        self.assertEqual(data["default_node"], "node-default")
        self.assertEqual(data["relay_port_base"], 25000)
        self.assertEqual(data["ssh_port_base"], 24000)
        self.assertEqual(data["gui_port"], 26000)
        self.assertTrue({"minio", "mysql", "redis", "qdrant"}
                        <= set(data["services"]))
        self.assertEqual(data["relay_host"], "site.example.test")
        self.assertEqual(data["relay_ports"], {"mysql": 25006})
        self.assertEqual(data["services"]["mysql"],
                         "mysql.infra-test.svc.cluster.local")
        self.assertEqual(data["services"]["minio"],
                         "minio.infra-test.svc.cluster.local")
        self.assertIn("reserved", data["reserved_subdomains"])
        self.assertEqual(out["bearer"]["json"], data)
        body = json.dumps(data).lower()
        for secret_word in ("password", "secret", "token", "private_key",
                            "access_key", "db.conf", "minio.conf"):
            self.assertNotIn(secret_word, body)


if __name__ == "__main__":
    unittest.main()
