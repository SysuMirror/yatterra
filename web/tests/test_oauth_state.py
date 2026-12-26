"""Signed stateless OAuth state: round-trip, tamper, key and expiry rejection.

The state must survive crossing gunicorn workers (the api role runs with
YATTERRA_GUNICORN_WORKERS=2), so it is now a signed token rather than a
process-local dict.  No app context is used here: the module falls back to the
shared YATTERRA_SECRET_KEY env, which is exactly what a real worker uses.
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OAuthStateTests(unittest.TestCase):
    def setUp(self):
        self._orig = os.environ.get("YATTERRA_SECRET_KEY")
        os.environ["YATTERRA_SECRET_KEY"] = "unit-test-shared-key"
        self.addCleanup(self._restore)
        self.m = load("oauth2_login_under_test", "oauth2_login.py")

    def _restore(self):
        if self._orig is None:
            os.environ.pop("YATTERRA_SECRET_KEY", None)
        else:
            os.environ["YATTERRA_SECRET_KEY"] = self._orig

    def test_roundtrip_unisso_keeps_legacy_shape(self):
        t = self.m._generate_state("unisso", {"code_verifier": "V" * 48, "intent": "login"})
        entry = self.m._consume_state(t)
        # Callers read these keys verbatim — the payload's compact keys must map back.
        self.assertEqual(entry["provider"], "unisso")
        self.assertEqual(entry["intent"], "login")
        self.assertEqual(entry["code_verifier"], "V" * 48)
        self.assertNotIn("bind_username", entry)

    def test_roundtrip_bind(self):
        t = self.m._generate_state("ssemarket", {"intent": "bind", "bind_username": "alice"})
        entry = self.m._consume_state(t)
        self.assertEqual(entry["provider"], "ssemarket")
        self.assertEqual(entry["intent"], "bind")
        self.assertEqual(entry["bind_username"], "alice")
        self.assertNotIn("code_verifier", entry)

    def test_tampered_state_rejected(self):
        t = self.m._generate_state("unisso", {})
        bad = t[:-1] + ("x" if t[-1] != "x" else "y")
        self.assertIsNone(self.m._consume_state(bad))

    def test_garbage_and_empty_rejected(self):
        self.assertIsNone(self.m._consume_state("garbage"))
        self.assertIsNone(self.m._consume_state(""))
        self.assertIsNone(self.m._consume_state(None))

    def test_different_key_rejected(self):
        t = self.m._generate_state("unisso", {})
        os.environ["YATTERRA_SECRET_KEY"] = "a-completely-different-key"
        self.assertIsNone(self.m._consume_state(t))

    def test_expired_state_rejected(self):
        # A fresh token's age (a hair > 0) exceeds a negative max_age, so this
        # exercises the SignatureExpired branch without waiting a real 10 min.
        t = self.m._generate_state("unisso", {})
        with patch.object(self.m, "_STATE_TTL", -1):
            self.assertIsNone(self.m._consume_state(t))

    def test_no_secret_cannot_sign(self):
        os.environ.pop("YATTERRA_SECRET_KEY", None)
        with self.assertRaises(RuntimeError):
            self.m._generate_state("unisso", {})


if __name__ == "__main__":
    unittest.main()
