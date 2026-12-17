"""ARTEX GitHub issue 渲染/去重/客户端测试（全部 mock 网络）。"""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_llm = types.ModuleType("llm")
_llm.chat = lambda *a, **k: "{}"
sys.modules.setdefault("llm", _llm)

import artex_github as gh  # noqa: E402


class GithubRenderTest(unittest.TestCase):
    def setUp(self):
        self.finding = {
            "finding_id": "42", "task_id": "1", "severity": "high",
            "name": "SQL 注入 in /api/foo at app.example.com",
            "vulnclass": "sqli", "summary": "target https://app.example.com secret=abcdef123456",
            "status": "pending",
        }
        self.label = {
            "category": "core_code", "sub_tags": ["sqli"], "confidence": 0.9,
            "reason": "登录接口拼接 SQL", "issue_title": "登录接口存在 SQL 注入",
            "issue_summary": "原始 SQL 拼接导致可绕过认证，建议改用参数化查询并校验输入。",
            "source": "ai",
        }
        self.meta = {"ok": True, "repo": "sysumirror/yatterra", "public": True,
                     "private": False, "archived": False, "has_issues": True,
                     "can_push": True}

    def test_public_render_excludes_target_and_evidence(self):
        out = gh.render_issue(self.finding, {}, self.label, self.meta)
        self.assertEqual(out["blocked"], [])
        body = out["body"]
        self.assertIn("yatterra-artex-finding:42", body)
        self.assertIn("SQL 注入", out["title"])
        self.assertNotIn("app.example.com", body)
        self.assertNotIn("abcdef123456", body)
        self.assertNotIn("SQL 注入 in /api", body)

    def test_public_render_falls_back_if_ai_text_has_secret(self):
        bad = dict(self.label, issue_summary="泄露 ghp_" + "a" * 30)
        out = gh.render_issue(self.finding, {}, bad, self.meta)
        # 渲染器用安全兜底，正文不含该 token
        self.assertNotIn("ghp_", out["body"] + out["title"])

    def test_custom_body_with_secret_is_blocked(self):
        out = gh.render_issue(
            self.finding, {}, self.label, self.meta,
            custom_title="手动标题", custom_body="token: gho_" + "b" * 30)
        self.assertTrue(out["blocked"])
        self.assertTrue(any("敏感" in b for b in out["blocked"]))

    def test_public_repo_metadata_blocks(self):
        meta = dict(self.meta, ok=False, error="HTTP 404: Not Found")
        out = gh.render_issue(self.finding, {}, self.label, meta)
        self.assertTrue(out["blocked"])
        meta2 = dict(self.meta, archived=True)
        self.assertTrue(gh.render_issue(self.finding, {}, self.label, meta2)["blocked"])

    def test_private_render_redacts_raw_fields(self):
        meta = dict(self.meta, public=False, private=True)
        out = gh.render_issue(self.finding, {}, self.label, meta)
        self.assertEqual(out["blocked"], [])
        self.assertNotIn("abcdef123456", out["body"])

    def test_token_from_gh_hosts(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write('github.com:\n    oauth_token: gho_fixture_token_123\n    user: tester\n')
            path = f.name
        self.addCleanup(lambda: os.unlink(path))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YATTERRA_GITHUB_TOKEN", None)
            os.environ.pop("GITHUB_TOKEN", None)
            os.environ["YATTERRA_GH_HOSTS_FILE"] = path
            tok, src = gh.get_token()
            self.assertEqual(tok, "gho_fixture_token_123")
            self.assertEqual(src, "gh_cli")
            os.environ["YATTERRA_GITHUB_TOKEN"] = "envtok"
            self.assertEqual(gh.get_token(), ("envtok", "env"))

    def test_create_issue_result_mapping(self):
        with patch.object(gh, "_api", return_value={"ok": True, "status": 201,
                                                    "data": {"number": 12, "html_url": "u"}}):
            r = gh.create_issue("a/b", "t", "body")
            self.assertTrue(r["ok"])
            self.assertEqual(r["number"], 12)
        with patch.object(gh, "_api", return_value={"ok": False, "status": 0,
                                                    "error": "timeout", "ambiguous": True}):
            r = gh.create_issue("a/b", "t", "body")
            self.assertFalse(r["ok"])
            self.assertTrue(r["ambiguous"])
        with patch.object(gh, "_api", return_value={"ok": False, "status": 403,
                                                    "error": "HTTP 403: forbidden"}):
            r = gh.create_issue("a/b", "t", "body")
            self.assertEqual(r["status"], 403)
            self.assertFalse(r["ambiguous"])

    def test_find_issue_by_marker(self):
        marker = gh.marker_for("42")
        payload = {"ok": True, "data": {"items": [
            {"number": 3, "html_url": "u3", "state": "open", "body": "x " + marker}]}}
        with patch.object(gh, "_api", return_value=payload) as m:
            found = gh.find_issue_by_marker("a/b", marker)
            self.assertEqual(found["number"], 3)
            self.assertIn("search/issues", m.call_args[0][1])
            self.assertTrue(m.call_args[0][1].startswith("/search/issues?q="))


if __name__ == "__main__":
    unittest.main()
