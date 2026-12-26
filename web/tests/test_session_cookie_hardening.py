"""Session-cookie read/eviction hardening.

Two showerproofing measures added after the 2026-12-18 cookie-scope/key change:

* ``open_session`` must use the newest cookie that *verifies*, not blindly
  trust the first one — browsers list same-path cookies oldest-first, so a
  leftover cookie from a former scope shadows the live one and silently logs
  the user out.
* Every response on a host under a former (legacy) cookie scope must evict the
  stale ``session`` cookie, except on immutable-cached assets.

Imports the real app module; run with a role that skips terminal-schema init
(e.g. YATTERRA_ROLE=api) when the local terminal DB is not writable.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as webapp


class DuplicateCookieReadTests(unittest.TestCase):
    def _valid_cookie(self, payload):
        s = webapp.app.session_interface.get_signing_serializer(webapp.app)
        return s.dumps(payload)

    def test_newest_valid_cookie_wins_over_stale(self):
        valid = self._valid_cookie({"logged_in": True, "user": "u", "role": "user"})
        # Browser sends the stale (now-invalid) shared-domain cookie first.
        with webapp.app.test_request_context(
            "/", headers={"Cookie": "session=stale-garbage; session=" + valid}
        ):
            got = webapp.app.session_interface.open_session(webapp.app, webapp.request)
        self.assertTrue(got.get("logged_in"))
        self.assertEqual(got.get("user"), "u")

    def test_order_independent(self):
        valid = self._valid_cookie({"logged_in": True, "user": "u"})
        with webapp.app.test_request_context(
            "/", headers={"Cookie": "session=" + valid + "; session=stale-garbage"}
        ):
            got = webapp.app.session_interface.open_session(webapp.app, webapp.request)
        self.assertTrue(got.get("logged_in"))

    def test_only_invalid_cookie_is_empty_session(self):
        with webapp.app.test_request_context("/", headers={"Cookie": "session=stale-garbage"}):
            got = webapp.app.session_interface.open_session(webapp.app, webapp.request)
        self.assertFalse(got.get("logged_in"))

    def test_no_cookie_is_empty_session(self):
        with webapp.app.test_request_context("/"):
            got = webapp.app.session_interface.open_session(webapp.app, webapp.request)
        self.assertEqual(dict(got), {})


class LegacyCookieEvictionTests(unittest.TestCase):
    def setUp(self):
        self.client = webapp.app.test_client()
        p = patch.multiple(
            webapp.siteconf,
            SESSION_COOKIE_DOMAINS=["host-only"],
            SESSION_COOKIE_LEGACY_DOMAINS=[".ssemarket.cn"],
        )
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _deletions(resp):
        return [v for v in resp.headers.getlist("Set-Cookie") if v.startswith("session=;")]

    def test_evicts_legacy_cookie_on_platform_host_https(self):
        r = self.client.get(
            "/healthz",
            headers={"X-Forwarded-Host": "cloud.ssemarket.cn", "X-Forwarded-Proto": "https"},
        )
        dels = self._deletions(r)
        self.assertTrue(dels, "expected a session= eviction Set-Cookie")
        self.assertTrue(any("Domain=ssemarket.cn" in v for v in dels))

    def test_skips_immutable_asset_paths(self):
        r = self.client.get(
            "/assets/index-abc12345.js",
            headers={"X-Forwarded-Host": "cloud.ssemarket.cn", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(self._deletions(r), [])

    def test_no_eviction_on_unrelated_host(self):
        r = self.client.get(
            "/healthz",
            headers={"X-Forwarded-Host": "yatterra.mony.eu.org", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(self._deletions(r), [])


if __name__ == "__main__":
    unittest.main()
