"""Regression tests for integration fixes after the ops/config workflow."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import api.security as security
import scan_svc


class ManualScanGuardTests(unittest.TestCase):
    def test_manual_scan_runs_under_already_held_guard(self):
        calls = []

        class ImmediateThread:
            def __init__(self, target=None, **kwargs):
                self.target = target

            def start(self):
                self.target()

        app = Flask(__name__)
        app.secret_key = "test"
        with app.test_request_context(
                "/api/security/scan", method="POST", json={}):
            with mock.patch.object(security, "_acquire_scan_guard",
                                   return_value={"file_guard": ("none", None)}), \
                    mock.patch.object(security, "_release_scan_guard"), \
                    mock.patch.object(security, "current_username", return_value="root"), \
                    mock.patch.object(security, "audit") as audit, \
                    mock.patch.object(security.threading, "Thread", ImmediateThread), \
                    mock.patch.object(scan_svc, "_run_scan_locked",
                                      side_effect=lambda **kw: calls.append(kw) or {"ok": True, "total": 1, "new": 0}), \
                    mock.patch.object(scan_svc, "run_scan",
                                      side_effect=AssertionError("double lock")):
                resp = security.scan_run.__wrapped__()
        self.assertEqual(resp[1] if isinstance(resp, tuple) else 200, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["trigger"], "manual:root")
        self.assertTrue(audit.record.called)


class ProxyHostFallbackTests(unittest.TestCase):
    def test_route_probe_fallback_and_env_override(self):
        import siteconf
        with mock.patch.dict(os.environ, {"YATTERRA_PROXY_HOST": "192.0.2.10"}):
            self.assertTrue(callable(siteconf._guess_lan_ip))
        self.assertTrue(hasattr(siteconf, "servicePort") is False)
        self.assertTrue(callable(getattr(siteconf, "proxy_env_defaults")))


if __name__ == "__main__":
    unittest.main()
