"""Runtime resilience & ops automation coverage.

Covers:
  * cross-process locks (non-blocking, timeout, decorator, concurrent writers)
  * host_alerts unit-state parsing / discovery / missing-unit dedup
  * module_reboot role topology, configurable health URL, dry-run + audit
  * maintenance crash recovery (executing/verifying -> failed/open, lease audit)
  * billing settle durable below-zero counters + suspend retry state
  * multi-process safe logutil/audit rotation
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import locks
import logutil


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _child_python(code, *args, env=None):
    full_env = dict(os.environ)
    full_env["PYTHONDONTWRITEBYTECODE"] = "1"
    full_env["PYTHONPATH"] = str(ROOT)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True, text=True, env=full_env, timeout=30)


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_nonblocking_try_lock_conflicts_across_processes(self):
        with locks.try_lock("demo", lock_dir=self.dir) as ok:
            self.assertTrue(ok)
            code = (
                "import sys; sys.path.insert(0, sys.argv[3]); import locks\n"
                "with locks.try_lock(sys.argv[1], lock_dir=sys.argv[2]) as ok:\n"
                "    print('ACQUIRED' if ok else 'BUSY')\n")
            r = _child_python(code, "demo", self.dir, str(ROOT))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "BUSY")
        # Released -> child can acquire immediately.
        r = _child_python(code, "demo", self.dir, str(ROOT))
        self.assertEqual(r.stdout.strip(), "ACQUIRED")

    def test_blocking_lock_waits_and_times_out(self):
        with locks.try_lock("wait", lock_dir=self.dir) as ok:
            self.assertTrue(ok)
            t0 = time.monotonic()
            with locks.try_lock("wait", lock_dir=self.dir, timeout=0.12, poll=0.02) as again:
                self.assertFalse(again)
            self.assertGreaterEqual(time.monotonic() - t0, 0.10)
            with self.assertRaises(locks.LockTimeout):
                with locks.lock("wait", lock_dir=self.dir, timeout=0.05, poll=0.01):
                    pass

    def test_decorator_and_env_lock_dir(self):
        calls = []
        with patch.dict(os.environ, {"YATTERRA_LOCK_DIR": self.dir}):
            @locks.with_lock("deco")
            def run(value):
                calls.append(value)
                return value * 2
            self.assertEqual(run(3), 6)
            self.assertTrue(os.path.isfile(locks.lock_path("deco")))
            with locks.try_lock("deco") as ok:
                self.assertTrue(ok)
                with self.assertRaises(locks.LockTimeout):
                    run(4)
            self.assertEqual(calls, [3])

    def test_thread_contention_only_one_writer(self):
        with locks.try_lock("threads", lock_dir=self.dir) as ok:
            self.assertTrue(ok)
            result = {}

            def worker():
                with locks.try_lock("threads", lock_dir=self.dir) as got:
                    result["got"] = got

            t = threading.Thread(target=worker)
            t.start()
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertFalse(result.get("got"))

    def test_scan_svc_run_scan_skips_when_locked(self):
        os.environ["YATTERRA_SCAN_DISABLED"] = "1"
        import scan_svc
        calls = []
        with patch.dict(os.environ, {"YATTERRA_LOCK_DIR": self.dir}), \
                patch.object(scan_svc, "_run_scan_locked",
                             side_effect=lambda kinds=None, trigger="manual": calls.append(trigger) or {"ok": True}):
            with locks.try_lock("scan_svc", lock_dir=self.dir) as ok:
                self.assertTrue(ok)
                res = scan_svc.run_scan(trigger="test")
                self.assertTrue(res.get("skipped"))
                self.assertEqual(calls, [])
            res = scan_svc.run_scan(trigger="test")
            self.assertTrue(res["ok"])
            self.assertEqual(calls, ["test"])


class HostAlertUnitTests(unittest.TestCase):
    def _run(self, stdout, rc=0):
        return types.SimpleNamespace(stdout=stdout, stderr="", returncode=rc)

    def test_unit_state_distinguishes_missing_from_stopped(self):
        import host_alerts
        cases = [
            (("active\n", 0), "active"),
            (("inactive\n", 3), "inactive"),
            (("inactive\n", 4), "not-found"),
            (("failed\n", 3), "failed"),
            (("not-found\n", 4), "not-found"),
            (("unknown\n", 0), "unknown"),
        ]
        for (out, rc), expected in cases:
            with self.subTest(out=out, rc=rc), \
                    patch.object(host_alerts.subprocess, "run", return_value=self._run(out, rc)):
                self.assertEqual(host_alerts._unit_state("x.service"), expected)
        with patch.object(host_alerts.subprocess, "run", side_effect=OSError("no systemd")):
            self.assertEqual(host_alerts._unit_state("x.service"), "unknown")

    def test_unit_active_skips_not_found(self):
        import host_alerts
        for out, rc, expected in (("active\n", 0, True),
                                  ("inactive\n", 3, False),
                                  ("inactive\n", 4, None)):
            with patch.object(host_alerts.subprocess, "run", return_value=self._run(out, rc)):
                self.assertIs(host_alerts._unit_active("x.service"), expected)

    def test_discover_units_by_role_enabled_active(self):
        import host_alerts
        states = {
            "yatterra-api": "active",
            "yatterra-realtime": "failed",
            "yatterra-scheduler": "inactive",
            "yatterra-router": "inactive",
            "yatterra-billing-settle": "inactive",
            "yatterra-maintenance": "not-found",
            "yatterra-web": "inactive",
        }
        enabled = {"yatterra-scheduler", "yatterra-billing-settle"}
        with patch.object(host_alerts, "_unit_state", side_effect=lambda u: states.get(u, "not-found")), \
                patch.object(host_alerts, "_unit_enabled", side_effect=lambda u: u in enabled):
            units = host_alerts.discover_units()
        for unit in ("yatterra-api", "yatterra-realtime", "yatterra-scheduler",
                     "yatterra-billing-settle", "sse-pressure-writer"):
            self.assertIn(unit, units)
        for unit in ("yatterra-router", "yatterra-maintenance", "yatterra-web"):
            self.assertNotIn(unit, units)
        for name in ("yatterra-api", "yatterra-realtime", "yatterra-scheduler",
                     "yatterra-router", "yatterra-billing-settle", "yatterra-maintenance"):
            self.assertIn(name, host_alerts.DEFAULT_WATCHED_UNITS)

    def test_env_watched_units_override(self):
        import host_alerts
        with patch.dict(os.environ, {"YATTERRA_WATCHED_UNITS": "a.service, b.service,a.service"}):
            self.assertEqual(host_alerts._watched_units(), ("a.service", "b.service"))

    def test_missing_unit_never_alerts_and_inactive_dedups(self):
        import host_alerts
        import pwa_alerts
        with tempfile.TemporaryDirectory() as tmp:
            old_db = pwa_alerts.DB_PATH
            pwa_alerts.DB_PATH = os.path.join(tmp, "alerts.db")
            old_units = host_alerts.WATCHED_UNITS
            try:
                pwa_alerts.init_db()
                pf = os.path.join(tmp, "pressure.json")
                with open(pf, "w") as f:
                    json.dump({"ts": 1000.0}, f)
                sent = []
                with patch.object(host_alerts, "_admins", return_value=["admin"]), \
                        patch("api.push.send_to_users",
                              side_effect=lambda users, payload: sent.append(payload)), \
                        patch.object(host_alerts, "WATCHED_UNITS", ("fake-unit.service",)), \
                        patch.object(host_alerts, "PRESSURE_FILE", pf), \
                        patch.object(host_alerts.time, "time", return_value=1000.0):
                    # Missing unit -> skipped entirely, no alert.
                    with patch.object(host_alerts, "_unit_state", return_value="not-found"):
                        self.assertEqual(host_alerts.check_daemons(), 0)
                    # Active -> no alert.
                    with patch.object(host_alerts, "_unit_state", return_value="active"):
                        self.assertEqual(host_alerts.check_daemons(), 0)
                    # Inactive -> one alert, deduped in same bucket.
                    with patch.object(host_alerts, "_unit_state", return_value="inactive"):
                        self.assertEqual(host_alerts.check_daemons(), 1)
                        self.assertEqual(host_alerts.check_daemons(), 0)
                    with patch.object(host_alerts, "_unit_state", return_value="inactive"), \
                            patch.object(host_alerts.time, "time",
                                         return_value=1000.0 + host_alerts.PRESSURE_STALE_S + 5000):
                        # stale pressure also fires here; inactive unit fires once in new bucket
                        self.assertGreaterEqual(host_alerts.check_daemons(), 1)
                # 3 pushes: inactive unit (new bucket) + stale pressure (new bucket)
                # plus the earlier inactive unit alert in the first bucket.
                self.assertEqual(len(sent), 3)
                with pwa_alerts._connect() as db:
                    keys = [r[0] for r in db.execute(
                        "SELECT event_key FROM alert_event ORDER BY event_key").fetchall()]
                self.assertEqual(sum(1 for k in keys if "daemon-down:fake-unit.service" in k), 2)
                self.assertTrue(any("pressure-file" in k for k in keys))
            finally:
                host_alerts.WATCHED_UNITS = old_units
                pwa_alerts.DB_PATH = old_db


class ModuleRebootResilienceTests(unittest.TestCase):
    def test_role_topology_checked_instead_of_yatterra_web(self):
        import module_reboot
        commands = []

        def fake_run(command):
            commands.append(command)
            if "kubectl" in command:
                return True, "wz8 Ready control-plane\n"
            if "curl" in command:
                return True, '{"health":"ok"}'
            if "frps" in command:
                return False, "not-found"
            return True, ""

        with patch.dict(os.environ, {"YATTERRA_ROLE": "api",
                                     "YATTERRA_REBOOT_TAILSCALE_PROVIDER": "none"}, clear=False):
            self.assertEqual(module_reboot.platform_units(fake_run), ("yatterra-api",))
            self.assertEqual(module_reboot.check_platform(fake_run), [])
        self.assertTrue(any("yatterra-api" in c for c in commands))
        self.assertFalse(any("yatterra-web" in c for c in commands))

    def test_configurable_health_url_accepts_readyz(self):
        import module_reboot
        seen = []

        def fake_run(command):
            seen.append(command)
            if "kubectl" in command:
                return True, "wz8 Ready\n"
            if "curl" in command:
                return True, '{"ready": true, "checks": {"secret": true}}'
            if "frps" in command:
                return False, "not-found"
            return True, ""

        with patch.dict(os.environ, {
                "YATTERRA_ROLE": "legacy",
                "YATTERRA_REBOOT_HEALTH_URL": "http://127.0.0.1:8090/readyz",
                "YATTERRA_REBOOT_TAILSCALE_PROVIDER": "off"}):
            self.assertEqual(module_reboot.check_platform(fake_run), [])
        self.assertTrue(any("/readyz" in c for c in seen))
        with patch.dict(os.environ, {
                "YATTERRA_ROLE": "legacy",
                "YATTERRA_REBOOT_HEALTH_URL": "http://127.0.0.1:8090/readyz",
                "YATTERRA_REBOOT_TAILSCALE_PROVIDER": "off"}):
            def bad_run(command):
                if "kubectl" in command:
                    return True, "wz8 Ready\n"
                if "curl" in command:
                    return True, '{"ready": false}'
                if "frps" in command:
                    return False, "not-found"
                return True, ""
            self.assertIn("yatterra 健康检查失败", module_reboot.check_platform(bad_run))

    def test_tailscale_provider_optional(self):
        import module_reboot
        with patch.dict(os.environ, {"YATTERRA_ROLE": "legacy",
                                     "YATTERRA_REBOOT_TAILSCALE_PROVIDER": "none"}, clear=False):
            self.assertEqual(module_reboot.tailscale_provider(), "none")
            def fake_run(command):
                if "kubectl" in command:
                    return True, "n Ready\n"
                if "curl" in command:
                    return True, '{"health":"ok"}'
                if "frps" in command:
                    return False, "not-found"
                return True, ""
            self.assertEqual(module_reboot.check_platform(fake_run), [])

    def test_timezone_and_window_configurable(self):
        import module_reboot
        from datetime import datetime, timezone as dt_timezone
        with patch.dict(os.environ, {
                "YATTERRA_REBOOT_TZ": "UTC",
                "YATTERRA_REBOOT_SLOT_HOUR": "3",
                "YATTERRA_REBOOT_WINDOW_H": "24",
                "YATTERRA_REBOOT_LEAD_MIN": "5"}, clear=False):
            now = datetime(2026, 12, 5, 1, 0, tzinfo=dt_timezone.utc).timestamp()
            slot = module_reboot.next_slot(now, now)
            self.assertEqual(module_reboot.format_local(slot), "2026-12-05 03:00")
            self.assertLessEqual(slot, now + 24 * 3600)
            self.assertGreaterEqual(slot, now + 5 * 60)

    def test_dry_run_does_not_persist_announce_or_reboot(self):
        import module_reboot
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "module_reboots.json")
            from datetime import datetime, timezone as dt_timezone
            now = datetime(2026, 12, 5, 22, 0, tzinfo=dt_timezone.utc).timestamp()
            with patch.dict(os.environ, {"YATTERRA_LOCK_DIR": tmp,
                                         "YATTERRA_MODULE_REBOOT": "1"}), \
                    patch("audit.record") as audit_mock:
                res = module_reboot.tick(
                    now, path=path,
                    observations={"wz8": {"running": "580.1", "installed": "580.2"}},
                    announce=lambda a: (_ for _ in ()).throw(AssertionError("no announce")),
                    reboot=lambda n: (_ for _ in ()).throw(AssertionError("no reboot")),
                    dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertFalse(os.path.exists(path))
            self.assertEqual(len(res["would_announce"]), 1)
            self.assertTrue(any(call.args and call.args[0] == "module_reboot_dry_run"
                                for call in audit_mock.call_args_list))


class MaintenanceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        from maintenance_store import MaintenanceStore
        self.store = MaintenanceStore(os.path.join(self.tmp.name, "m.db"))
        self.iid = self.store.ingest(source="test", source_key="1", fingerprint="f1",
                                     category="pod", resource="g", summary="down")

    def test_recover_executing_and_verifying_preserves_lease_audit(self):
        conn = self.store._conn()
        conn.execute("UPDATE maintenance_incidents SET status='executing', lease_until=1234.0 WHERE id=?", (self.iid,))
        v_before = self.store.get_incident(self.iid)["version"]
        recovered = self.store.recover()
        self.assertEqual(len(recovered), 1)
        inc = self.store.get_incident(self.iid)
        self.assertEqual(inc["status"], "failed")
        self.assertEqual(inc["lease_until"], 0)
        self.assertEqual(inc["version"], v_before + 1)
        events = [e for e in self.store.events(incident_id=self.iid) if e["kind"] == "incident_recovered"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"]["previous_status"], "executing")
        self.assertEqual(events[0]["data"]["lease_until"], 1234.0)
        self.assertEqual(events[0]["data"]["status"], "failed")
        # Recovery is idempotent.
        self.assertEqual(self.store.recover(), [])

        # verifying -> open
        conn.execute("UPDATE maintenance_incidents SET status='verifying', lease_until=99.0 WHERE id=?", (self.iid,))
        self.store.recover()
        self.assertEqual(self.store.get_incident(self.iid)["status"], "open")

    def test_stale_busy_incident_can_be_retried_and_resolved_via_api(self):
        from flask import Flask
        import api.maintenance as maintenance_api
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(maintenance_api.maintenance_bp)
        client = app.test_client()
        with patch.object(maintenance_api, "_STORE", self.store), \
                patch("users.has_perm", return_value=True), \
                patch("users.get_user", return_value={"username": "tester", "role": "admin"}), \
                patch.object(maintenance_api.audit, "record"):
            with client.session_transaction() as session:
                session["logged_in"] = True
                session["user"] = "tester"
            # Stale executing incident (expired lease + old updated_at) is recovered lazily.
            self.store._conn().execute(
                "UPDATE maintenance_incidents SET status='executing', lease_until=1.0, updated_at=0 WHERE id=?",
                (self.iid,))
            with patch("api.maintenance.request_investigation", return_value="rid1"):
                response = client.post(f"/api/maintenance/incidents/{self.iid}/retry")
            self.assertEqual(response.status_code, 202)
            inc = self.store.get_incident(self.iid)
            self.assertIn(inc["status"], ("failed", "open"))
            response = client.post(f"/api/maintenance/incidents/{self.iid}/resolve",
                                   json={"reason": "operator verified"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.store.get_incident(self.iid)["status"], "resolved")

    def test_fresh_executing_incident_still_blocked(self):
        import api.maintenance as maintenance_api
        now = time.time()
        self.assertTrue(maintenance_api._busy({"status": "executing", "lease_until": 0,
                                               "updated_at": now}))
        self.assertTrue(maintenance_api._busy({"status": "verifying", "lease_until": now + 60,
                                               "updated_at": now}))
        self.assertFalse(maintenance_api._busy({"status": "open", "updated_at": now}))
        self.assertFalse(maintenance_api._busy({"status": "executing", "lease_until": 1.0,
                                                "updated_at": 1.0}, now=now))


class BillingPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "billing_state.json")
        self.billing_store = MagicMock()
        self.billing_store.STATUS_ACTIVE = "active"
        self.billing_store.STATUS_SUSPENDED = "suspended"
        self.billing_store.STATUS_CLOSED = "closed"
        self.billing_store.balance_ratio.side_effect = lambda acct: None
        self.billing_store.arrears_limits_resources = lambda: True
        self.groups = MagicMock()
        self.groups.internal_groups.return_value = set()
        self.groups.load_state.return_value = {"groups": {}}
        self.lifecycle = MagicMock()
        self.lifecycle.stop_group.return_value = {"ok": True, "error": "", "msg": ""}
        self.pwa = MagicMock()
        self.status = "active"

        def set_account(group, status=None, **kwargs):
            if status is not None:
                self.status = status
            return {"group_name": group, "status": self.status}

        self.billing_store.set_account.side_effect = set_account
        self.mods = patch.dict(sys.modules, {
            "logutil": MagicMock(), "siteconf": MagicMock(), "usage_store": MagicMock(),
            "billing_store": self.billing_store, "billing_core": MagicMock(),
            "groups": self.groups, "pwa_alerts": self.pwa, "lifecycle": self.lifecycle,
        })
        self.mods.start()
        self.addCleanup(self.mods.stop)
        self.env = patch.dict(os.environ, {
            "YATTERRA_BILLING_STATE": self.state,
            "YATTERRA_BILLING_AUTO_SUSPEND": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.rows = lambda: [{"group_name": "ext-g", "billable": 1, "balance_cents": -100,
                              "status": self.status, "warn_ratio": 0.2}]

    def load(self, name):
        return load_module(name, "billing_settle.py")

    def read_state(self):
        with open(self.state, encoding="utf-8") as fh:
            return json.load(fh)

    def test_below_zero_counter_persists_across_restart(self):
        bs1 = self.load("billing_persist_1")
        out1 = bs1.enforce(self.rows())
        self.assertEqual(out1["suspended"], [])
        self.assertEqual(self.read_state()["below_zero"]["ext-g"], 1)
        # Fresh process/module: counter resumes at 2 then suspends at 3.
        bs2 = self.load("billing_persist_2")
        out2 = bs2.enforce(self.rows())
        self.assertEqual(out2["suspended"], [])
        self.assertEqual(self.read_state()["below_zero"]["ext-g"], 2)
        out3 = bs2.enforce(self.rows())
        self.assertEqual(out3["suspended"], ["ext-g"])
        self.assertEqual(self.status, "suspended")
        self.lifecycle.stop_group.assert_called_once_with("ext-g")
        state = self.read_state()
        self.assertEqual(state["suspend_pending"], {})

    def test_suspend_stop_failure_persists_pending_and_retries(self):
        bs = self.load("billing_retry_1")
        self.lifecycle.stop_group.return_value = {"ok": False, "error": "scale timeout"}
        bs.enforce(self.rows())
        bs.enforce(self.rows())
        out = bs.enforce(self.rows())
        self.assertIn("ext-g", out["suspended"])
        self.assertIn("ext-g", out["suspend_pending"])
        state = self.read_state()
        self.assertEqual(state["suspend_pending"]["ext-g"]["attempts"], 1)
        self.assertIn("scale timeout", state["suspend_pending"]["ext-g"]["last_error"])

        # A new process/module sees the pending retry and tries again (still failing).
        bs2 = self.load("billing_retry_2")
        out2 = bs2.enforce(self.rows())
        self.assertIn("ext-g", out2["suspend_pending"])
        state = self.read_state()
        self.assertEqual(state["suspend_pending"]["ext-g"]["attempts"], 2)

        # Stop succeeds on the next run; pending state is cleared.
        self.lifecycle.stop_group.return_value = {"ok": True, "msg": "", "error": ""}
        out3 = bs2.enforce(self.rows())
        self.assertIn("ext-g", out3["suspend_retried"])
        self.assertEqual(self.read_state()["suspend_pending"], {})
        self.assertEqual(self.lifecycle.stop_group.call_count, 3)

    def test_auto_suspend_disabled_is_warn_only_and_does_not_stop(self):
        with patch.dict(os.environ, {"YATTERRA_BILLING_AUTO_SUSPEND": "0"}):
            bs = self.load("billing_off")
            for _ in range(bs.BELOW_ZERO_RUNS + 1):
                out = bs.enforce(self.rows())
                self.assertEqual(out["suspended"], [])
            self.assertEqual(self.status, "active")
            self.lifecycle.stop_group.assert_not_called()
            self.billing_store.set_account.assert_not_called()
            self.assertEqual(self.read_state()["below_zero"]["ext-g"], bs.BELOW_ZERO_RUNS + 1)

    def test_topup_clears_persisted_counter(self):
        bs = self.load("billing_topup")
        bs.enforce(self.rows())
        self.assertEqual(self.read_state()["below_zero"]["ext-g"], 1)
        paid = [{"group_name": "ext-g", "billable": 1, "balance_cents": 500,
                 "status": "active", "warn_ratio": 0.2}]
        bs.enforce(paid)
        self.assertEqual(self.read_state()["below_zero"], {})


class LogRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_logutil_rotation_keeps_backups(self):
        path = os.path.join(self.dir, "a.log")
        line = "x" * 20 + "\n"
        for i in range(4):
            logutil.write(path, f"{i:02d}" + line, max_bytes=50, backups=2)
        self.assertTrue(os.path.exists(path))
        self.assertTrue(os.path.exists(path + ".1"))
        with open(path) as fh:
            self.assertEqual(len(fh.read().splitlines()), 1)
        with open(path + ".1") as fh:
            self.assertEqual(len(fh.read().splitlines()), 3)
        # More rotations create .2 and drop old files beyond backups.
        for i in range(40):
            logutil.write(path, f"{i:02d}" + line, max_bytes=50, backups=2)
        self.assertTrue(os.path.exists(path + ".2"))
        self.assertFalse(os.path.exists(path + ".3"))

    def test_concurrent_logutil_writes_no_loss_or_corruption(self):
        path = os.path.join(self.dir, "concurrent.log")
        code = (
            "import sys; sys.path.insert(0, sys.argv[3]); import logutil\n"
            "path, prefix = sys.argv[1], sys.argv[2]\n"
            "for i in range(40):\n"
            "    logutil.write(path, f'{prefix}-{i:03d}\\n', max_bytes=300, backups=50)\n")
        procs = [_child_python(code, path, f"p{n}", str(ROOT), env={"PYTHONDONTWRITEBYTECODE": "1"})
                 for n in range(4)]
        for p in procs:
            self.assertEqual(p.returncode, 0, p.stderr)
        lines = []
        for candidate in [path] + [f"{path}.{i}" for i in range(1, 60)]:
            if os.path.exists(candidate):
                with open(candidate, encoding="utf-8") as fh:
                    lines.extend(fh.read().splitlines())
        expected = {f"p{n}-{i:03d}" for n in range(4) for i in range(40)}
        self.assertEqual(len(lines), 160)
        self.assertEqual(set(lines), expected)
        self.assertTrue(os.path.exists(path + ".1"))
        # No leftover temp files in the log directory.
        self.assertFalse([n for n in os.listdir(self.dir) if n.endswith(".tmp")])

    def test_audit_record_is_locked_and_rotates_losslessly(self):
        audit_path = os.path.join(self.dir, "audit.log")
        code = (
            "import sys; sys.path.insert(0, sys.argv[4]); import audit\n"
            "audit.AUDIT_FILE = sys.argv[1]\n"
            "audit._MAX_BYTES = 300\n"
            "audit._BACKUPS = 80\n"
            "audit.resolve_operator = lambda: 'tester'\n"
            "prefix = sys.argv[2]\n"
            "for i in range(30):\n"
            "    audit.record('act-' + prefix, detail=f'entry-{prefix}-{i:03d}')\n")
        procs = [_child_python(code, audit_path, f"w{n}", "ignored", str(ROOT))
                 for n in range(4)]
        for p in procs:
            self.assertEqual(p.returncode, 0, p.stderr)
        entries = []
        for candidate in [audit_path] + [f"{audit_path}.{i}" for i in range(1, 90)]:
            if os.path.exists(candidate):
                with open(candidate, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if line:
                            entries.append(json.loads(line))
        self.assertEqual(len(entries), 120)
        self.assertEqual({e["detail"] for e in entries},
                         {f"entry-w{n}-{i:03d}" for n in range(4) for i in range(30)})
        self.assertTrue(os.path.exists(audit_path + ".1"))


if __name__ == "__main__":
    unittest.main()
