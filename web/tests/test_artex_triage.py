"""ARTEX AI 分类器测试：校验、脱敏、批处理、任务聚合。"""
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# stub llm before importing artex_triage
_llm = types.ModuleType("llm")
_llm.chat = lambda *a, **k: "{}"
_orig_llm = sys.modules.get("llm")
if _orig_llm is None or not hasattr(_orig_llm, "load_conf"):
    # Discovery imports every test module before running any, so sys.modules may
    # already hold a previous test file's module-level stub. Restore from the
    # real source, otherwise llm.load_conf never comes back for later tests.
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("llm", ROOT / "llm.py")
    _orig_llm = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_orig_llm)
sys.modules["llm"] = _llm

import artex_triage as tr  # noqa: E402
# Put the real llm back in sys.modules *now*: discovery imports every test file
# before running any, so a later file that binds `llm` at its own import time
# (e.g. security_ai_svc) must not capture this stub.
sys.modules["llm"] = _orig_llm


def tearDownModule():
    if _orig_llm is None:
        sys.modules.pop("llm", None)
    else:
        sys.modules["llm"] = _orig_llm


def _res(fid, **kw):
    d = {
        "finding_id": fid, "category": "credential", "sub_tags": ["secret_exposure"],
        "confidence": 0.9, "reason": "exposed secret", "is_code_issue": False,
        "worth_issue": False, "issue_title": "凭据暴露", "issue_summary": "需要轮换凭据",
    }
    d.update(kw)
    return d


class TriageTest(unittest.TestCase):
    def setUp(self):
        self._orig_chat = tr.llm.chat

        def _restore():
            tr.llm.chat = self._orig_chat
        self.addCleanup(_restore)

    def test_validate_results_filters_bad_items(self):
        data = {"results": [
            _res("1"),
            _res("2", category="core_code", sub_tags=["secret_exposure"]),  # 非法组合
            _res("3", confidence=2),                                     # 越界
            _res("4", issue_summary="see https://evil.example/x"),       # URL
            _res("5", issue_title="token ghp_abcdefghijklmnopqrstuvwxyz012345"),  # 密钥
            _res("9"),                                                   # 未知 id
        ]}
        valid, problems = tr.validate_results(data, ["1", "2", "3", "4", "5"])
        self.assertEqual(list(valid.keys()), ["1"])
        self.assertTrue(problems)
        self.assertEqual(valid["1"]["category"], "credential")

    def test_secret_scan(self):
        self.assertIn("private_key", tr.secret_scan("-----BEGIN RSA PRIVATE KEY-----"))
        self.assertIn("jwt", tr.secret_scan("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk"))
        self.assertIn("github_token", tr.secret_scan("gho_" + "a" * 30))
        self.assertIn("url_with_credentials", tr.secret_scan("https://u:p@example.com/x"))
        self.assertEqual(tr.secret_scan("需要修复越权访问问题，建议增加对象归属校验"), [])

    def test_anonymize_removes_identifiers(self):
        s = tr.anonymize(
            "Target https://app.example.com/api user@example.com 10.1.2.3 "
            "secret=supersecretvalue123", limit=1000)
        self.assertNotIn("example.com", s)
        self.assertNotIn("10.1.2.3", s)
        self.assertNotIn("supersecretvalue123", s)
        self.assertIn("<URL>", s)

    def test_classify_batch_retries_on_invalid_output(self):
        calls = []

        def fake_chat(messages, system="", **kw):
            calls.append(messages)
            if len(calls) == 1:
                return "not json"
            return json.dumps({"results": [_res("1")]})

        tr.llm.chat = fake_chat
        valid = tr.classify_batch([{"finding_id": "1", "name": "n", "summary": "s"}])
        self.assertEqual(valid["1"]["category"], "credential")
        self.assertEqual(len(calls), 2)

    def test_classify_batch_raises_after_retries(self):
        tr.llm.chat = lambda *a, **k: json.dumps({"results": []})
        with self.assertRaises(tr.TriageError):
            tr.classify_batch([{"finding_id": "1"}])

    def test_aggregate_task_label_priority(self):
        rows = [
            {"ov_category": None, "ai_category": "credential", "ai_confidence": 0.9,
             "severity": "medium", "status": "pending"},
            {"ov_category": None, "ai_category": "core_code", "ai_confidence": 0.8,
             "severity": "high", "status": "pending"},
            {"ov_category": None, "ai_category": "exposure", "ai_confidence": 0.9,
             "severity": "critical", "status": "fixed"},
        ]
        agg = tr.aggregate_task_label(rows)
        self.assertEqual(agg["category"], "core_code")
        # 已修复的问题不主导聚合
        rows2 = [
            {"ov_category": None, "ai_category": "core_code", "ai_confidence": 0.95,
             "severity": "critical", "status": "fixed"},
            {"ov_category": None, "ai_category": "credential", "ai_confidence": 0.9,
             "severity": "high", "status": "pending"},
        ]
        self.assertEqual(tr.aggregate_task_label(rows2)["category"], "credential")
        self.assertIsNone(tr.aggregate_task_label([])["category"])

    def test_fallback_issue_fields(self):
        title, summary = tr.fallback_issue_fields("core_code", "high")
        self.assertIn("核心代码", title)
        self.assertEqual(tr.secret_scan(title + summary), [])


if __name__ == "__main__":
    unittest.main()
