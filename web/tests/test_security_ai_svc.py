"""安全巡检 AI 服务测试（stub LLM / 扫描数据）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import security_ai_store as store  # noqa: E402
import security_ai_svc as svc  # noqa: E402


def _static_row(**kw):
    d = {
        "fingerprint": "fp123", "check_id": "secret/aws_key", "category": "secret",
        "severity": "high", "title": "硬编码 AWS Key", "file": "/home/x/app.py",
        "line": 12, "scope": "cloud", "source": "static", "confidence": "rule",
        "status": "open", "detail": "密钥硬编码",
        "snippet": "AKIAIOSFODNN7EXAMPLE api_key=abcdef1234567890",
    }
    d.update(kw)
    return d


class SecurityAiSvcTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old = os.environ.get("YATTERRA_SECURITY_AI_DB")
        os.environ["YATTERRA_SECURITY_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(svc.llm, "load_conf", return_value={"model": "test-model"})
        self.mock_conf = p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("YATTERRA_SECURITY_AI_DB", None)
        else:
            os.environ["YATTERRA_SECURITY_AI_DB"] = self._old
        store._INIT_PATHS.discard(self.db)

    def test_static_analyze_cache_retry_and_redaction(self):
        row = _static_row()
        payload_seen = {}

        def fake_chat(msgs, **kw):
            payload_seen["text"] = msgs[0]["content"]
            payload_seen["caller"] = kw.get("caller")
            return '```json\n' + json.dumps({
                "verdict": "true_positive", "severity": "high", "confidence": 0.88,
                "reason": "硬编码密钥", "fix": "改为环境变量",
                "verify_steps": ["搜索同文件"], "cwe": "CWE-798",
                "suggested_status": "open",
            }, ensure_ascii=False) + '\n``` trailing ]}'

        with patch.object(svc.scan_svc, "get_finding", return_value=row), \
                patch.object(svc.llm, "chat", side_effect=fake_chat) as chat:
            out = svc.analyze_static("fp123", actor="root")
            self.assertEqual(out["state"], "done")
            self.assertEqual(out["verdict"], "true_positive")
            self.assertAlmostEqual(out["confidence"], 0.88)
            self.assertEqual(out["data"]["cwe"], "CWE-798")
            self.assertEqual(chat.call_count, 1)
            self.assertEqual(payload_seen["caller"], svc.CALLER_ANALYZE)
            # 发送给 LLM 的内容已脱敏，不包含原始 key/口令明文
            self.assertNotIn("AKIAIOSFODNN7EXAMPLE", payload_seen["text"])
            self.assertNotIn("abcdef1234567890", payload_seen["text"])
            # 同签名缓存：不重复调 LLM
            out2 = svc.analyze_static("fp123", actor="root")
            self.assertEqual(out2["verdict"], "true_positive")
            self.assertEqual(chat.call_count, 1)
            # force 重跑
            svc.analyze_static("fp123", force=True, actor="root")
            self.assertEqual(chat.call_count, 2)

    def test_static_analyze_invalid_retry_and_failure(self):
        row = _static_row()
        bad = json.dumps({"verdict": "bogus", "severity": "high",
                          "confidence": 0.5, "reason": "x"})
        good = json.dumps({"verdict": "false_positive", "severity": "low",
                           "confidence": 0.9, "reason": "示例值", "fix": "无"})
        with patch.object(svc.scan_svc, "get_finding", return_value=row), \
                patch.object(svc.llm, "chat", side_effect=[bad, good]) as chat:
            out = svc.analyze_static("fp123")
            self.assertEqual(out["verdict"], "false_positive")
            self.assertEqual(chat.call_count, 2)
        with patch.object(svc.scan_svc, "get_finding", return_value=row), \
                patch.object(svc.llm, "chat", side_effect=RuntimeError("down")):
            with self.assertRaises(svc.ServiceError):
                svc.analyze_static("fp123", force=True)
        self.assertEqual(store.get_analysis("static", "fp123")["state"], "failed")

    def test_static_not_found(self):
        with patch.object(svc.scan_svc, "get_finding", return_value=None):
            with self.assertRaises(svc.NotFoundError):
                svc.analyze_static("missing")

    def test_static_chat_and_apply_proposal(self):
        row = _static_row()
        reply = json.dumps({
            "reply": "这是误报样例",
            "proposal": {"status": "ignored", "reason": "官方示例 AKIA 密钥"},
        }, ensure_ascii=False)
        with patch.object(svc.scan_svc, "get_finding", return_value=row), \
                patch.object(svc.llm, "chat", return_value=reply):
            out = svc.chat("static", "fp123", "这是不是误报？", actor="root")
        self.assertIn("误报", out["reply"])
        msg_id = out["message"]["id"]
        self.assertEqual(out["message"]["proposal"]["status"], "ignored")
        self.assertEqual(out["message"]["proposal_state"], "open")
        self.assertEqual(out["message"]["base_ref"], "open")
        # 应用建议：调用 scan_svc.set_status
        with patch.object(svc.scan_svc, "get_finding", return_value=row), \
                patch.object(svc.scan_svc, "set_status") as set_status:
            res = svc.apply_chat_proposal("static", "fp123", msg_id, actor="root")
            set_status.assert_called_once_with("fp123", "ignored")
            self.assertEqual(res["result"], {"status": "ignored"})
        self.assertEqual(store.get_chat(msg_id)["proposal_state"], "applied")
        # 已应用不能再应用
        with self.assertRaises(svc.ServiceError):
            svc.apply_chat_proposal("static", "fp123", msg_id)

    def test_static_proposal_expires_when_status_changed(self):
        open_row = _static_row()
        reply = json.dumps({
            "reply": "建议忽略",
            "proposal": {"status": "ignored", "reason": "误报"},
        }, ensure_ascii=False)
        with patch.object(svc.scan_svc, "get_finding", return_value=open_row), \
                patch.object(svc.llm, "chat", return_value=reply):
            out = svc.chat("static", "fp123", "忽略它")
        msg_id = out["message"]["id"]
        changed = _static_row(status="resolved")
        with patch.object(svc.scan_svc, "get_finding", return_value=changed):
            with self.assertRaises(svc.ConflictError):
                svc.apply_chat_proposal("static", "fp123", msg_id)
        self.assertEqual(store.get_chat(msg_id)["proposal_state"], "obsolete")

    def test_credential_analyze_and_apply(self):
        ctx = {
            "dto": {
                "location_id": "lid1", "version": 3, "title": "私钥暴露",
                "credential_id": "cred1", "path": "/home/x/.ssh/id_rsa",
                "line": 0, "scope_kind": "pod", "group": "cloud",
                "key_type": "openssh-private", "encrypted": False,
                "state": "present", "disposition": "open", "risk": "expected",
                "risk_label": "常规 SSH 密钥", "historical": False,
                "first_seen": 1, "last_seen": 2, "missing_since": None,
                "quarantine_effect": "none", "advice": "核对权限",
                "severity": "high", "scope": "cloud",
            },
            "same": [], "events": [], "quarantines": [],
        }
        llm_out = json.dumps({
            "verdict": "expected", "severity": "low", "confidence": 0.7,
            "reason": "用户常规 SSH 私钥", "advice": "核对权限",
            "suggested_disposition": "acknowledged", "quarantine_recommended": False,
            "risk_factors": ["位于 .ssh"], "next_steps": ["确认权限 600"],
        }, ensure_ascii=False)
        with patch.object(svc, "_credential_context", return_value=ctx), \
                patch.object(svc.llm, "chat", return_value=llm_out):
            ai = svc.analyze_credential("lid1", actor="root")
        self.assertEqual(ai["verdict"], "expected")
        self.assertEqual(ai["data"]["suggested_disposition"], "acknowledged")
        # 聊天建议处置
        chat_out = json.dumps({
            "reply": "建议确认知悉",
            "proposal": {"disposition": "acknowledged", "reason": "常规 SSH 密钥"},
        }, ensure_ascii=False)
        with patch.object(svc, "_credential_context", return_value=ctx), \
                patch.object(svc.llm, "chat", return_value=chat_out):
            out = svc.chat("credential", "lid1", "怎么处置？", actor="root")
        msg_id = out["message"]["id"]
        fake_ce = MagicMock()
        with patch.object(svc, "_credential_context", return_value=ctx), \
                patch.dict(sys.modules, {"credential_exposure": fake_ce}):
            res = svc.apply_chat_proposal("credential", "lid1", msg_id, actor="root")
        fake_ce.set_disposition.assert_called_once()
        args, kwargs = fake_ce.set_disposition.call_args
        self.assertEqual(args[0], "lid1")
        self.assertEqual(args[1], "acknowledged")
        self.assertEqual(kwargs["expected_version"], 3)
        self.assertEqual(res["result"], {"disposition": "acknowledged"})

    def test_pod_analyze(self):
        ctx = {
            "profile": {"pod": "cloud", "last_scan": "2026-12-18 01:00:00"},
            "payload": {"pod": "cloud", "purpose": "平台", "open_findings_total": 1,
                        "open_findings": [], "risk": "", "risk_level": "",
                        "last_scan": "2026-12-18 01:00:00", "sec": {},
                        "hygiene": {}, "deep_notes": ""},
            "findings": [], "findings_total": 1,
        }
        llm_out = json.dumps({
            "verdict": "watch", "severity": "medium", "confidence": 0.6,
            "summary": "有 1 条开放静态发现", "reason": "静态发现",
            "advice": "尽快复核", "concerns": [
                {"title": "开放发现", "severity": "high", "detail": "1 条", "suggestion": "复核"}],
            "suggested_actions": ["查看静态检查"],
        }, ensure_ascii=False)
        with patch.object(svc, "_pod_context", return_value=ctx), \
                patch.object(svc.llm, "chat", return_value=llm_out):
            ai = svc.analyze_pod("cloud", actor="root")
        self.assertEqual(ai["verdict"], "watch")
        self.assertEqual(ai["data"]["concerns"][0]["title"], "开放发现")

    def test_lenient_chat_parse_unescaped_quotes(self):
        raw = ('```json\n{"reply":"这是"坏文件"样本","proposal":'
               '{"status":"ignored","reason":"测试夹具"}}\n```')
        out = svc._lenient_chat_parse(raw)
        self.assertIn('坏文件', out["reply"])
        self.assertEqual(out["proposal"]["status"], "ignored")
        self.assertEqual(out["proposal"]["reason"], "测试夹具")
        # 截断的输出不当作完整回复
        self.assertIsNone(svc._lenient_chat_parse('{"reply":"开头但没有结尾'))

    def test_run_worker_progress(self):
        run = store.create_run("static", {"limit": 2}, "root")
        calls = []

        def fake_analyze(item_id, force=False, actor="system"):
            calls.append(item_id)
            if item_id == "b":
                raise svc.ServiceError("bad")
            return {}

        with patch.object(svc, "_batch_items", return_value=["a", "b"]), \
                patch.dict(svc._ANALYZERS, {"static": fake_analyze}):
            svc._run_worker(run["id"], "static", {"limit": 2}, "root")
        got = store.get_run(run["id"])
        self.assertEqual(got["status"], "finished")
        self.assertEqual(got["total"], 2)
        self.assertEqual(got["done"], 2)
        self.assertEqual(got["ok"], 1)
        self.assertEqual(got["failed"], 1)
        self.assertEqual(sorted(calls), ["a", "b"])
        self.assertIsNone(store.active_run("static"))


if __name__ == "__main__":
    unittest.main()
