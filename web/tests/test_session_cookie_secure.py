"""Session cookie Secure follows the request scheme.

cloud.ssemarket.cn is HTTPS in front of the app. The plain-HTTP frp entry must
still be able to store a session, so Secure is per request, not global.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as webapp


class SessionCookieSecureTests(unittest.TestCase):
    def test_https_forwarded_proto_is_secure(self):
        with webapp.app.test_request_context("/", headers={"X-Forwarded-Proto": "https"}):
            self.assertTrue(webapp.app.session_interface.get_cookie_secure(webapp.app))

    def test_plain_http_is_not_secure(self):
        with webapp.app.test_request_context("/"):
            self.assertFalse(webapp.app.session_interface.get_cookie_secure(webapp.app))

    def test_first_forwarded_proto_wins(self):
        with webapp.app.test_request_context(
            "/", headers={"X-Forwarded-Proto": "http, https"}
        ):
            self.assertFalse(webapp.app.session_interface.get_cookie_secure(webapp.app))


if __name__ == "__main__":
    unittest.main()
