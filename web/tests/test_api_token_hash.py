"""API token hashing tests (ARTEX #405).

Tokens must be stored as a peppered HMAC-SHA256 ("hmac$v1$" + hex digest),
not as an unsalted SHA-256 that can be guessed offline.  Legacy bare-SHA256
rows are accepted once and upgraded in place.  All DB access is faked in
memory -- no production state or DB connection is touched.
"""
import hashlib
import hmac
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import users

TEST_PEPPER = "unit-test-token-pepper"
TOKEN_RE = re.compile(r"^yt_([0-9a-f]{16})_([0-9a-f]{32})$")


def expected_hash(token, pepper=TEST_PEPPER):
    digest = hmac.new(
        pepper.encode("utf-8"),
        b"yatterra-api-token-v1\0" + token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return "hmac$v1$" + digest


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._result = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO api_tokens"):
            tid, token_hash, name, username = params
            user = self.db["users"].get(username)
            if not user:
                self.rowcount = 0
                return
            self.db["tokens"][tid] = {
                "id": tid,
                "token_hash": token_hash,
                "username": username,
                "user_id": user["user_id"],
                "name": name,
                "last_used_at": None,
            }
            self.rowcount = 1
        elif s.startswith("SELECT "):
            (tid,) = params
            row = self.db["tokens"].get(tid)
            user = self.db["users"].get(row["username"]) if row else None
            if row and user and (user.get("status") or "active") == "active":
                self._result = {
                    "token_hash": row["token_hash"],
                    "user_id": row["user_id"],
                    "username": row["username"],
                    "role": user["role"],
                    "display_name": user.get("display_name"),
                    "avatar_url": user.get("avatar_url", ""),
                    "display_source": user.get("display_source", ""),
                    "status": user.get("status") or "active",
                }
            else:
                self._result = None
        elif s.startswith("UPDATE api_tokens SET token_hash=%s WHERE id=%s"):
            token_hash, tid = params
            row = self.db["tokens"].get(tid)
            if row is not None:
                row["token_hash"] = token_hash
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif s.startswith("UPDATE api_tokens SET last_used_at = NOW() WHERE id = %s"):
            (tid,) = params
            row = self.db["tokens"].get(tid)
            if row is not None:
                row["last_used_at"] = "NOW"
                self.rowcount = 1
            else:
                self.rowcount = 0
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self):
        return self._result


class FakeConn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor(self.db)

    def commit(self):
        self.db["commits"] += 1


class ApiTokenHashTests(unittest.TestCase):
    def setUp(self):
        env_patch = mock.patch.dict(os.environ, {"YATTERRA_TOKEN_PEPPER": TEST_PEPPER})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        pepper_patch = mock.patch.object(users, "_TOKEN_PEPPER", None)
        pepper_patch.start()
        self.addCleanup(pepper_patch.stop)
        init_patch = mock.patch.object(users, "_ensure_init", lambda: None)
        init_patch.start()
        self.addCleanup(init_patch.stop)
        self.db = {
            "users": {
                "alice": {
                    "user_id": "uid-alice",
                    "username": "alice",
                    "role": "user",
                    "display_name": "Alice",
                    "avatar_url": "",
                    "display_source": "local",
                    "status": "active",
                },
            },
            "tokens": {},
            "commits": 0,
        }
        conn_patch = mock.patch.object(users, "_conn", side_effect=lambda: FakeConn(self.db))
        conn_patch.start()
        self.addCleanup(conn_patch.stop)

    def test_create_and_verify_roundtrip_uses_peppered_hmac(self):
        token = users.create_token("alice", "cli")
        m = TOKEN_RE.fullmatch(token)
        self.assertIsNotNone(m)
        tid = m.group(1)
        row = self.db["tokens"][tid]
        self.assertEqual(row["token_hash"], expected_hash(token))
        self.assertTrue(row["token_hash"].startswith("hmac$v1$"))
        user = users.verify_token(token)
        self.assertEqual(user["username"], "alice")
        self.assertEqual(user["user_id"], "uid-alice")
        self.assertEqual(user["role"], "user")
        self.assertEqual(row["last_used_at"], "NOW")

    def test_legacy_sha256_accepted_and_upgraded(self):
        token = users.create_token("alice")
        tid = TOKEN_RE.fullmatch(token).group(1)
        legacy = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.db["tokens"][tid]["token_hash"] = legacy
        user = users.verify_token(token)
        self.assertEqual(user["username"], "alice")
        self.assertEqual(self.db["tokens"][tid]["token_hash"], expected_hash(token))
        self.assertNotEqual(self.db["tokens"][tid]["token_hash"], legacy)
        self.assertEqual(self.db["tokens"][tid]["last_used_at"], "NOW")
        # Subsequent verification succeeds with the upgraded format.
        self.assertEqual(users.verify_token(token)["username"], "alice")

    def test_wrong_token_rejected(self):
        token = users.create_token("alice")
        m = TOKEN_RE.fullmatch(token)
        tid, secret = m.group(1), m.group(2)
        other_secret = "0" * 32 if secret != "0" * 32 else "1" * 32
        wrong_secret = f"yt_{tid}_{other_secret}"
        self.assertIsNone(users.verify_token(wrong_secret))
        self.assertIsNone(self.db["tokens"][tid]["last_used_at"])
        wrong_id = f"yt_{'0' * 16}_{secret}"
        self.assertIsNone(users.verify_token(wrong_id))

    def test_malformed_token_rejected_without_db_access(self):
        bad = [
            None,
            "",
            "yt_",
            "garbage",
            "yt_" + "a" * 15 + "_" + "b" * 32,
            "yt_" + "a" * 16 + "_" + "b" * 31,
            "yt_" + "a" * 16 + "_" + "b" * 33,
            "yt_" + "A" * 16 + "_" + "b" * 32,
            "yt_" + "g" * 16 + "_" + "b" * 32,
            "yt_" + "a" * 16 + "_" + "b" * 32 + "\n",
            "xx_" + "a" * 16 + "_" + "b" * 32,
            123,
            b"yt_" + b"a" * 16 + b"_" + b"b" * 32,
        ]
        with mock.patch.object(users, "_conn",
                               side_effect=AssertionError("malformed token must not hit DB")):
            for tok in bad:
                self.assertIsNone(users.verify_token(tok), repr(tok))

    def test_stored_hash_does_not_contain_or_equal_raw_sha256(self):
        token = users.create_token("alice")
        tid = TOKEN_RE.fullmatch(token).group(1)
        stored = self.db["tokens"][tid]["token_hash"]
        raw = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.assertNotEqual(stored, raw)
        self.assertNotIn(raw, stored)
        self.assertNotIn(token, stored)

    def test_pepper_prefers_env_and_reads_secret_file(self):
        with mock.patch.dict(os.environ, {"YATTERRA_TOKEN_PEPPER": "env-pepper"}):
            with mock.patch.object(users, "_TOKEN_PEPPER", None):
                self.assertEqual(users._token_pepper(), "env-pepper")
        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / "secret.key"
            key_path.write_text("  file-pepper\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "YATTERRA_TOKEN_PEPPER"}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(users, "_TOKEN_PEPPER", None):
                    with mock.patch.object(users.siteconf, "web_path",
                                           return_value=str(key_path)):
                        self.assertEqual(users._token_pepper(), "file-pepper")

    def test_pepper_fallback_when_secret_unreadable(self):
        env = {k: v for k, v in os.environ.items() if k != "YATTERRA_TOKEN_PEPPER"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(users, "_TOKEN_PEPPER", None):
                with mock.patch.object(users.siteconf, "web_path",
                                       return_value="/nonexistent/yatterra-secret.key"):
                    pepper = users._token_pepper()
        self.assertEqual(pepper, users._TOKEN_PEPPER_FALLBACK)
        self.assertTrue(pepper)
