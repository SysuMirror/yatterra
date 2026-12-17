"""Role-based runtime config, background-thread guards and app health contract.

Uses only stdlib unittest; app-level checks run in isolated subprocesses with a
temporary YATTERRA_ROOT/state dir so no production DB/state or background
threads are touched.
"""
import contextlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import runtime_config


@contextlib.contextmanager
def env_with(**updates):
    """Run with only the given YATTERRA_* variables (other env preserved)."""
    base = {k: v for k, v in os.environ.items() if not k.startswith("YATTERRA_")}
    base.update({k: str(v) for k, v in updates.items()})
    with patch.dict(os.environ, base, clear=True):
        yield


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeThread:
    instances = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.started = False
        FakeThread.instances.append(self)

    def start(self):
        self.started = True


class RuntimeConfigTests(unittest.TestCase):
    def test_default_role_is_legacy(self):
        with env_with():
            self.assertEqual(runtime_config.get_role(), "legacy")
            self.assertEqual(runtime_config.role(), "legacy")

    def test_valid_roles_and_normalization(self):
        for role in ("legacy", "api", "realtime", "worker", "scheduler"):
            with env_with(YATTERRA_ROLE="  " + role.upper() + " "):
                self.assertEqual(runtime_config.get_role(), role)
                self.assertEqual(runtime_config.validate_role(role), role)

    def test_invalid_role_raises(self):
        for bad in ("bogus", "API2", "scheduler,api"):
            with self.assertRaises(ValueError):
                runtime_config.validate_role(bad)
        with env_with(YATTERRA_ROLE="bogus"):
            with self.assertRaises(ValueError):
                runtime_config.get_role()
            with self.assertRaises(ValueError):
                runtime_config.background_threads_enabled()

    def test_background_threads_role_defaults(self):
        expected = {
            "legacy": True,
            "api": False,
            "realtime": False,
            "worker": False,
            "scheduler": True,
        }
        for role, want in expected.items():
            with env_with(YATTERRA_ROLE=role):
                self.assertEqual(runtime_config.background_threads_enabled(), want, role)
        with env_with():  # default legacy
            self.assertTrue(runtime_config.background_threads_enabled())

    def test_background_threads_env_override(self):
        for role in ("legacy", "api", "realtime", "worker", "scheduler"):
            with env_with(YATTERRA_ROLE=role, YATTERRA_BG_THREADS="0"):
                self.assertFalse(runtime_config.background_threads_enabled(), role)
            with env_with(YATTERRA_ROLE=role, YATTERRA_BG_THREADS="1"):
                self.assertTrue(runtime_config.background_threads_enabled(), role)
        with env_with(YATTERRA_ROLE="api", YATTERRA_BG_THREADS="false"):
            self.assertFalse(runtime_config.background_threads_enabled())
        with env_with(YATTERRA_ROLE="worker", YATTERRA_BG_THREADS="true"):
            self.assertTrue(runtime_config.background_threads_enabled())

    def test_legacy_pty_and_capabilities(self):
        for role, pty in (("legacy", True), ("realtime", True), ("api", False),
                          ("worker", False), ("scheduler", False)):
            with env_with(YATTERRA_ROLE=role):
                self.assertEqual(runtime_config.legacy_pty_enabled(), pty, role)
                caps = runtime_config.capabilities()
                self.assertEqual(caps["legacy_pty"], pty)
                self.assertIsInstance(caps["background_threads"], bool)


class GunicornConfigTests(unittest.TestCase):
    def _load(self, **env):
        with env_with(**env):
            mod = load_module("gunicorn_conf_under_test", "gunicorn.conf.py")
            return {k: getattr(mod, k) for k in
                    ("workers", "worker_class", "max_requests", "preload_app")}

    def test_legacy_default_single_worker(self):
        cfg = self._load()
        self.assertEqual(cfg["workers"], 1)
        self.assertEqual(cfg["worker_class"], "gthread")
        self.assertEqual(cfg["max_requests"], 0)
        self.assertFalse(cfg["preload_app"])

    def test_api_workers_and_max_requests(self):
        cfg = self._load(YATTERRA_ROLE="api")
        self.assertEqual(cfg["workers"], 2)
        self.assertEqual(cfg["max_requests"], 0)
        cfg = self._load(YATTERRA_ROLE="api", YATTERRA_GUNICORN_WORKERS="4",
                         YATTERRA_GUNICORN_MAX_REQUESTS="500")
        self.assertEqual(cfg["workers"], 4)
        self.assertEqual(cfg["max_requests"], 500)

    def test_realtime_forced_single_worker(self):
        cfg = self._load(YATTERRA_ROLE="realtime", YATTERRA_GUNICORN_WORKERS="8",
                         YATTERRA_GUNICORN_MAX_REQUESTS="100")
        self.assertEqual(cfg["workers"], 1)
        self.assertEqual(cfg["max_requests"], 0)


class ModuleStartupTests(unittest.TestCase):
    def setUp(self):
        FakeThread.instances = []

    def test_cert_alerts_has_no_import_start_and_is_idempotent(self):
        with env_with(), patch.object(threading, "Thread", FakeThread):
            mod = load_module("cert_alerts_under_test", "cert_alerts.py")
            self.assertEqual(FakeThread.instances, [])
            mod.start()
            mod.start()
            self.assertEqual(len(FakeThread.instances), 1)
            self.assertTrue(FakeThread.instances[0].started)
            self.assertEqual(FakeThread.instances[0].kwargs.get("name"), "cert-alerts")

    def test_scan_svc_has_no_import_start_and_is_idempotent(self):
        with env_with(), patch.object(threading, "Thread", FakeThread):
            mod = load_module("scan_svc_under_test", "scan_svc.py")
            self.assertEqual(FakeThread.instances, [])
            mod.start()
            mod.start()
            self.assertEqual(len(FakeThread.instances), 1)
            self.assertTrue(FakeThread.instances[0].started)
            self.assertEqual(FakeThread.instances[0].kwargs.get("name"), "scan-svc")

    def test_podwatch_insight_follow_runtime_config(self):
        with env_with(YATTERRA_ROLE="api"), patch.object(threading, "Thread", FakeThread):
            podwatch = load_module("podwatch_under_test", "podwatch.py")
            insight = load_module("insight_under_test", "insight.py")
            self.assertEqual(FakeThread.instances, [])
            self.assertFalse(podwatch._autostart_ok())
            self.assertFalse(insight._autostart_ok())
            os.environ["YATTERRA_ROLE"] = "legacy"
            self.assertTrue(podwatch._autostart_ok())
            self.assertTrue(insight._autostart_ok())
            os.environ["YATTERRA_BG_THREADS"] = "0"
            self.assertFalse(podwatch._autostart_ok())
            self.assertFalse(insight._autostart_ok())
            os.environ["YATTERRA_BG_THREADS"] = "1"
            self.assertTrue(podwatch._autostart_ok())
            self.assertTrue(insight._autostart_ok())

    def test_metrics_start_uses_runtime_config(self):
        with env_with(YATTERRA_ROLE="api"), patch.object(threading, "Thread", FakeThread):
            metrics = load_module("metrics_under_test_api", "metrics.py")
            self.assertEqual(FakeThread.instances, [])
            self.assertFalse(metrics._started)
            os.environ["YATTERRA_ROLE"] = "legacy"
            metrics._start_thread()
            self.assertEqual(len(FakeThread.instances), 1)
            self.assertTrue(metrics._started)
            metrics._start_thread()
            self.assertEqual(len(FakeThread.instances), 1)
        FakeThread.instances = []
        with env_with(YATTERRA_ROLE="legacy"), patch.object(threading, "Thread", FakeThread):
            metrics = load_module("metrics_under_test_legacy", "metrics.py")
            self.assertEqual(len(FakeThread.instances), 1)
            self.assertEqual(FakeThread.instances[0].kwargs.get("name"), "metrics-sampler")


class AppSubprocessTests(unittest.TestCase):
    """Exercise app.py in a clean subprocess with an isolated temp state root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "web"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        self.release_path = os.path.join(self.root, "release")
        with open(self.release_path, "w") as f:
            f.write("rel-test-123\n")
        self.ready_secret = os.path.join(self.root, "readysecret")
        with open(self.ready_secret, "w") as f:
            f.write("rdy-test-secret\n")

    def _env(self, **updates):
        env = {k: v for k, v in os.environ.items() if not k.startswith("YATTERRA_")}
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "YATTERRA_ROOT": self.root,
            "YATTERRA_WEB_DIR": os.path.join(self.root, "web"),
            "YATTERRA_STATE_DIR": os.path.join(self.root, "state"),
            "YATTERRA_TERMINAL_BACKEND": "sqlite",
            "YATTERRA_DB_BACKEND": "sqlite",
            "YATTERRA_SCAN_DISABLED": "1",
            "YATTERRA_CERT_ALERTS_DISABLED": "1",
            "YATTERRA_GROUP_GUARD": "0",
            "YATTERRA_TERMINAL_RECOVERY_ENABLED": "0",
            "YATTERRA_READINESS_RELEASE_FILE": self.release_path,
            "YATTERRA_READINESS_SECRET_FILE": self.ready_secret,
        })
        env.update({k: str(v) for k, v in updates.items()})
        return env

    def _run(self, script, env):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0:
            self.fail("subprocess failed rc=%s\nSTDOUT:\n%s\nSTDERR:\n%s"
                      % (proc.returncode, proc.stdout, proc.stderr))
        for line in proc.stdout.splitlines():
            if line.startswith("RESULT:"):
                return json.loads(line[len("RESULT:"):])
        self.fail("no RESULT line in output:\n%s\nSTDERR:\n%s"
                  % (proc.stdout, proc.stderr))

    def test_api_role_health_ready_discovery_headers_secret_and_no_pty(self):
        script = r"""
import json, os
import app
c = app.app.test_client()
out = {
    "role": app._ROLE,
    "legacy_pty": app._LEGACY_PTY_ENABLED,
    "has_pty_globals": [hasattr(app, n) for n in ("SESSIONS", "_TERM_TOKENS", "_SESSIONS_LOCK")],
    "scheduler_started": app._SCHEDULER_STARTED,
    "secret_file_created": os.path.exists(app.SECRET_FILE),
}
import cert_alerts, scan_svc, quarantine_worker, group_guard, podwatch, insight, metrics
out["started"] = {
    "cert": cert_alerts._started, "scan": scan_svc._started,
    "quarantine": quarantine_worker._started, "group_guard": group_guard._started,
    "podwatch": podwatch._started, "insight": insight._started,
    "metrics": metrics._started,
}
r = c.get("/healthz")
out["healthz"] = {
    "status": r.status_code, "json": r.get_json(),
    "release": r.headers.get("X-Yatterra-Release"),
    "req": r.headers.get("X-Request-Id"),
}
r = c.get("/healthz", headers={"X-Request-Id": "client-req_123.abc-9"})
out["incoming_req"] = r.headers.get("X-Request-Id")
r = c.get("/healthz", headers={"X-Request-Id": "bad id!"})
out["bad_req"] = r.headers.get("X-Request-Id")
r = c.get("/readyz")
out["readyz"] = {"status": r.status_code, "json": r.get_json()}
state_dir = os.environ["YATTERRA_STATE_DIR"]
saved_key = app.app.secret_key
app.app.secret_key = ""
r = c.get("/readyz")
out["readyz_no_secret"] = {"status": r.status_code, "json": r.get_json()}
app.app.secret_key = saved_key
os.environ["YATTERRA_STATE_DIR"] = os.path.join(state_dir, "missing")
r = c.get("/readyz")
out["readyz_bad_state"] = {"status": r.status_code, "json": r.get_json()}
os.environ["YATTERRA_STATE_DIR"] = state_dir
r = c.get("/.well-known/yatterra")
out["well_known"] = {"status": r.status_code, "json": r.get_json()}
r = c.get("/health")
out["health"] = {"status": r.status_code, "json": r.get_json()}
r = c.get("/internal/readiness")
out["readiness_unauth"] = r.status_code
r = c.get("/internal/readiness", headers={"Authorization": "Bearer rdy-test-secret"})
out["readiness_auth"] = {"status": r.status_code, "json": r.get_json()}
# Secret env priority: env wins and does not touch the existing file.
with open(app.SECRET_FILE, "w") as f:
    f.write("file-secret-value")
os.environ["YATTERRA_SECRET_KEY"] = "env-secret-value"
out["secret_env"] = app.load_secret_key()
with open(app.SECRET_FILE) as f:
    out["secret_file_after_env"] = f.read()
os.environ.pop("YATTERRA_SECRET_KEY")
out["secret_file_fallback"] = app.load_secret_key()
os.unlink(app.SECRET_FILE)
generated = app.load_secret_key()
out["secret_generated_len"] = len(generated)
out["secret_generated_exists"] = os.path.exists(app.SECRET_FILE)
print("RESULT:" + json.dumps(out))
"""
        out = self._run(script, self._env(YATTERRA_ROLE="api",
                                          YATTERRA_SECRET_KEY="env-secret"))
        self.assertEqual(out["role"], "api")
        self.assertFalse(out["legacy_pty"])
        self.assertEqual(out["has_pty_globals"], [False, False, False])
        self.assertFalse(out["scheduler_started"])
        self.assertFalse(out["secret_file_created"])
        self.assertEqual(set(out["started"].values()), {False})

        hz = out["healthz"]
        self.assertEqual(hz["status"], 200)
        self.assertEqual(hz["json"], {"ok": True, "release": "rel-test-123"})
        self.assertEqual(hz["release"], "rel-test-123")
        self.assertRegex(hz["req"], r"^[0-9a-f]{32}$")
        self.assertEqual(out["incoming_req"], "client-req_123.abc-9")
        self.assertRegex(out["bad_req"], r"^[0-9a-f]{32}$")

        self.assertEqual(out["readyz"]["status"], 200)
        self.assertTrue(out["readyz"]["json"]["ready"])
        self.assertEqual(out["readyz"]["json"]["checks"],
                         {"secret": True, "state_dir": True})
        self.assertEqual(out["readyz_no_secret"]["status"], 503)
        self.assertFalse(out["readyz_no_secret"]["json"]["ready"])
        self.assertFalse(out["readyz_no_secret"]["json"]["checks"]["secret"])
        self.assertEqual(out["readyz_bad_state"]["status"], 503)
        self.assertFalse(out["readyz_bad_state"]["json"]["checks"]["state_dir"])
        self.assertNotIn("env-secret", json.dumps(out["readyz"]))

        wk = out["well_known"]
        self.assertEqual(wk["status"], 200)
        self.assertEqual(wk["json"]["role"], "api")
        self.assertIn("version", wk["json"])
        self.assertFalse(wk["json"]["capabilities"]["legacy_pty"])
        self.assertFalse(wk["json"]["capabilities"]["background_threads"])
        self.assertEqual(out["health"], {"status": 200, "json": {"health": "ok"}})
        self.assertEqual(out["readiness_unauth"], 401)
        self.assertEqual(out["readiness_auth"]["status"], 200)
        self.assertEqual(out["readiness_auth"]["json"]["release_id"], "rel-test-123")

        self.assertEqual(out["secret_env"], "env-secret-value")
        self.assertEqual(out["secret_file_after_env"], "file-secret-value")
        self.assertEqual(out["secret_file_fallback"], "file-secret-value")
        self.assertEqual(out["secret_generated_len"], 64)
        self.assertTrue(out["secret_generated_exists"])

    def test_scheduler_services_centralized_and_gated(self):
        script = r"""
import json, os
import app
import ide_agent
import runtime_config
calls = []
def make(name):
    def fn(*args, **kwargs):
        calls.append(name)
    return fn
app.quarantine_worker.start_background = make("quarantine_worker")
app.group_guard.start = make("group_guard")
app.terminal_recovery_service.start = make("terminal_recovery")
ide_agent.resume_goals = make("ide_agent")
app.cert_alerts.start = make("cert_alerts")
app.scan_svc.start = make("scan_svc")
out = {"initial_scheduler_started": app._SCHEDULER_STARTED}
runtime_config.background_threads_enabled = lambda *a, **k: True
out["first"] = app.start_scheduler_services()
out["after_first"] = list(calls)
out["second"] = app.start_scheduler_services()
out["after_second"] = list(calls)
app._SCHEDULER_STARTED = False
runtime_config.background_threads_enabled = lambda *a, **k: False
out["disabled"] = app.start_scheduler_services()
out["after_disabled"] = list(calls)
print("RESULT:" + json.dumps(out))
"""
        out = self._run(script, self._env(YATTERRA_ROLE="legacy",
                                          YATTERRA_BG_THREADS="0",
                                          YATTERRA_SECRET_KEY="env-secret"))
        self.assertFalse(out["initial_scheduler_started"])
        self.assertTrue(out["first"])
        self.assertEqual(
            out["after_first"],
            ["quarantine_worker", "group_guard", "terminal_recovery",
             "ide_agent", "cert_alerts", "scan_svc"],
        )
        self.assertFalse(out["second"])
        self.assertEqual(out["after_second"], out["after_first"])
        self.assertFalse(out["disabled"])
        self.assertEqual(out["after_disabled"], out["after_first"])

    def test_worker_entrypoint_stops_on_sigterm(self):
        env = self._env(YATTERRA_ROLE="worker", YATTERRA_WORKER_IDLE_S="0.1")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "run_worker.py")],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.4)
            self.assertIsNone(proc.poll())
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0, err)


if __name__ == "__main__":
    unittest.main()
