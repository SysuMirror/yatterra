"""Issue 草稿审核/打回修订/对话/手动发送测试（stub llm / GitHub）。"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _make_llm():
    mod = types.ModuleType("llm")
    mod.load_conf = lambda: {"model": "qwen-stub"}
    mod.chat = lambda *a, **k: "{}"
    return mod


_llm_stub = _make_llm()
_orig_llm = sys.modules.get("llm")
if _orig_llm is None or not hasattr(_orig_llm, "load_conf"):
    # Discovery imports every test module before running any, so sys.modules may
    # already hold a previous test file's module-level stub. Restore from the
    # real source, otherwise llm.load_conf never comes back for later tests.
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("llm", ROOT / "llm.py")
    _orig_llm = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_orig_llm)
sys.modules["llm"] = _llm_stub

import artex_ai_store as store  # noqa: E402
import artex_issue_policy as policy  # noqa: E402

policy.llm = _llm_stub
# Restore the real llm into sys.modules now — discovery imports all test files
# before running any, so a later file binding llm at import must not see this stub.
sys.modules["llm"] = _orig_llm


def tearDownModule():
    if _orig_llm is None:
        sys.modules.pop("llm", None)
    else:
        sys.modules["llm"] = _orig_llm


def _finding(fid="1", **kw):
    d = {"finding_id": str(fid), "task_id": "1", "task_description": "t1",
         "name": "登录接口缺少权限校验", "vulnclass": "authz_bypass",
         "severity": "high", "status": "pending",
         "summary": "接口允许匿名调用", "assets": [{"label": "https://cloud.ssemarket.cn/api/x"}],
         "ts": "2026-12-17T00:00:00Z"}
    d.update(kw)
    return d


class IssuePolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old = os.environ.get("YATTERRA_ARTEX_AI_DB")
        os.environ["YATTERRA_ARTEX_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)
        store.upsert_findings([_finding("1")], now_ts=1000)
        store.set_ai_result("1", {
            "category": "core_code", "sub_tags": ["authz_bypass"], "confidence": 0.9,
            "reason": "缺少权限校验", "is_code_issue": True, "worth_issue": True,
            "issue_title": "登录接口缺少权限校验",
            "issue_summary": "接口允许匿名访问，建议增加权限校验。", "stage": "report",
        }, "k", "qwen", "1")
        self.view = store.finding_view("1")
        # 默认映射与可写性
        self.map_patch = patch.object(
            policy.artex_repo_map, "effective_mapping",
            return_value={"repo_key": "gh:sysumirror/yatterra", "host": "github.com",
                          "repo": "sysumirror/yatterra", "source": "qwen",
                          "mode": "auto", "writable": True, "candidates": []})
        self.map_patch.start()
        self.addCleanup(self.map_patch.stop)
        self.info_patch = patch.object(
            policy.artex_github, "repo_info",
            return_value={"ok": True, "repo": "sysumirror/yatterra", "public": True,
                          "private": False, "archived": False, "has_issues": True,
                          "can_push": True, "default_branch": "master"})
        self.info_patch.start()
        self.addCleanup(self.info_patch.stop)
        self.status_override = None

        def _status(key, force=False):
            if self.status_override is not None:
                return dict(self.status_override)
            return {
                "ok": True, "writable": True, "repo_key": key, "host": "github.com",
                "repo": key.split(":", 1)[1] if ":" in key else key,
                "public": True, "visibility": "public", "reason": "可发"}

        self.status_patch = patch.object(
            policy.artex_github, "issue_target_status", side_effect=_status)
        self.status_patch.start()
        self.addCleanup(self.status_patch.stop)
        self.excerpt_patch = patch.object(policy, "_detail_excerpt", return_value="")
        self.excerpt_patch.start()
        self.addCleanup(self.excerpt_patch.stop)
        self.cards_patch = patch.object(
            policy, "_allowed_repo_cards",
            return_value=([{"id": "r1", "repo_key": "gh:sysumirror/yatterra",
                            "host": "github.com", "repo": "sysumirror/yatterra",
                            "description": "平台", "roles": ["platform"]}],
                          {"r1": "gh:sysumirror/yatterra"}))
        self.cards_patch.start()
        self.addCleanup(self.cards_patch.stop)
        self.audit_patch = patch.object(policy, "_actor_audit")
        self.audit_patch.start()
        self.addCleanup(self.audit_patch.stop)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("YATTERRA_ARTEX_AI_DB", None)
        else:
            os.environ["YATTERRA_ARTEX_AI_DB"] = self._old
        store._INIT_PATHS.discard(self.db)

    def test_create_draft_and_baseline_safe(self):
        draft, created = policy.get_or_create_draft("1", actor="tester")
        self.assertTrue(created)
        self.assertEqual(draft["version"], 1)
        self.assertEqual(draft["repo_key"], "gh:sysumirror/yatterra")
        self.assertIn("核心代码", draft["title"])
        self.assertNotIn("yatterra-artex-finding:", draft["body"])
        self.assertNotIn("cloud.ssemarket.cn", draft["body"])  # 公开仓库不含目标
        draft2, created2 = policy.get_or_create_draft("1", actor="tester")
        self.assertFalse(created2)
        self.assertEqual(draft2["version"], 1)

    def test_public_validation_blocks_urls_secrets_ip(self):
        errs = policy.validate_content("标题", "见 https://evil.example/x", "gh:sysumirror/yatterra",
                                       self.view, {"public": True})
        self.assertTrue(any("URL" in e for e in errs))
        errs = policy.validate_content("标题", "token ghp_" + "a" * 30, "gh:sysumirror/yatterra",
                                       self.view, {"public": True})
        self.assertTrue(any("敏感" in e for e in errs))
        errs = policy.validate_content("标题", "连接 10.0.0.1 端口", "gh:sysumirror/yatterra",
                                       self.view, {"public": True})
        self.assertTrue(any("IP" in e for e in errs))
        errs = policy.validate_content("标题", "正文 <!-- comment -->", "gh:sysumirror/yatterra",
                                       self.view, {"public": True})
        self.assertTrue(any("HTML" in e for e in errs))
        # 私有仓库允许普通 URL，但凭据仍阻断
        errs = policy.validate_content("标题", "见 https://example.com 文档", "gh:sysumirror/yatterra",
                                       self.view, {"public": False})
        self.assertEqual(errs, [])

    def test_manual_update_cas_and_conflict(self):
        d, _ = policy.get_or_create_draft("1", actor="tester")
        d2 = policy.update_draft_manual("1", 1, "新标题", "新的正文内容", "gh:sysumirror/yatterra", "tester")
        self.assertEqual(d2["version"], 2)
        with self.assertRaises(store.DraftConflict) as cm:
            policy.update_draft_manual("1", 1, "旧标题", "旧正文", "gh:sysumirror/yatterra", "tester")
        self.assertEqual(cm.exception.current["version"], 2)
        with self.assertRaises(policy.ValidationError):
            policy.update_draft_manual("1", 2, "标题", "泄露 gho_" + "b" * 30,
                                       "gh:sysumirror/yatterra", "tester")

    def _fake_chat(self, payload_obj):
        return lambda messages, system="", **kw: json.dumps(payload_obj, ensure_ascii=False)

    def test_reject_revises_and_records_feedback(self):
        d, _ = policy.get_or_create_draft("1", actor="tester")
        policy.llm.chat = self._fake_chat({
            "title": "登录接口权限校验缺失",
            "body": "修订后的正文：请为接口补充权限校验。",
            "repo_id": "r1",
            "change_summary": "按打回意见修改标题与正文",
        })
        res = policy.reject_and_revise("1", "标题太笼统，请更明确并简化正文", 1, "tester")
        self.assertEqual(res["draft"]["version"], 2)
        self.assertEqual(res["draft"]["title"], "登录接口权限校验缺失")
        revs = store.list_revisions("1")
        self.assertEqual(revs[0]["kind"], "reject_ai")
        self.assertIn("打回意见", revs[0]["change_summary"])
        fb = store.list_feedback("1")[0]
        self.assertEqual(fb["state"], "applied")
        self.assertEqual(fb["revision_version"], 2)

    def test_reject_failure_keeps_original(self):
        d, _ = policy.get_or_create_draft("1", actor="tester")
        # 模型返回非法 repo_id 两次
        policy.llm.chat = self._fake_chat({"title": "t", "body": "b", "repo_id": "r999"})
        with self.assertRaises(policy.PolicyError):
            policy.reject_and_revise("1", "请改标题", 1, "tester")
        cur = store.get_draft("1")
        self.assertEqual(cur["version"], 1)
        self.assertEqual(cur["title"], d["title"])
        fb = store.list_feedback("1")[0]
        self.assertEqual(fb["state"], "failed")

    def test_reject_public_leak_rejected(self):
        policy.get_or_create_draft("1", actor="tester")
        policy.llm.chat = self._fake_chat({
            "title": "t", "body": "访问 https://cloud.ssemarket.cn/api/secret 可复现",
            "repo_id": "r1", "change_summary": "x"})
        with self.assertRaises(policy.PolicyError):
            policy.reject_and_revise("1", "加上复现地址", 1, "tester")
        self.assertEqual(store.get_draft("1")["version"], 1)

    def test_chat_proposal_apply_and_obsolete(self):
        policy.get_or_create_draft("1", actor="tester")
        policy.llm.chat = self._fake_chat({
            "reply": "可以更简洁地描述",
            "proposal": {"title": "更简洁标题", "body": "更简洁的正文内容",
                         "repo_id": "r1", "change_summary": "简化措辞"}})
        res = policy.chat("1", "帮我再简洁一点", "tester")
        self.assertEqual(res["reply"], "可以更简洁地描述")
        msg = res["message"]
        self.assertEqual(msg["proposal_state"], "open")
        self.assertEqual(store.get_draft("1")["version"], 1)  # 对话不改草稿
        d2 = policy.apply_chat_proposal("1", msg["id"], 1, "tester")
        self.assertEqual(d2["version"], 2)
        self.assertEqual(d2["title"], "更简洁标题")
        self.assertEqual(store.get_chat_message(msg["id"])["proposal_state"], "applied")
        # 生成第二个 proposal 后手动改草稿 → 应用时冲突并标记 obsolete
        policy.llm.chat = self._fake_chat({
            "reply": "再改一次", "proposal": {"title": "t2", "body": "b2",
                                              "repo_id": "r1", "change_summary": "x"}})
        res2 = policy.chat("1", "再改", "tester")
        mid2 = res2["message"]["id"]
        policy.update_draft_manual("1", 2, "t3", "b3", "gh:sysumirror/yatterra", "tester")
        with self.assertRaises(store.DraftConflict):
            policy.apply_chat_proposal("1", mid2, 2, "tester")
        self.assertEqual(store.get_chat_message(mid2)["proposal_state"], "obsolete")

    def test_send_success_and_dedup(self):
        d, _ = policy.get_or_create_draft("1", actor="tester")
        with patch.object(policy.artex_github, "lookup_marker",
                          return_value={"ok": True, "found": None}), \
                patch.object(policy.artex_github, "create_issue",
                             return_value={"ok": True, "status": 201, "number": 5,
                                           "url": "https://github.com/sysumirror/yatterra/issues/5"}) as m_create:
            res = policy.send_draft("1", 1, "tester")
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "sent")
        cur = store.get_draft("1")
        self.assertEqual(cur["status"], "sent")
        self.assertEqual(cur["send_issue_number"], 5)
        args = m_create.call_args[0]
        self.assertEqual(args[0], "sysumirror/yatterra")
        self.assertIn("yatterra-artex-finding:1", args[2])
        # legacy issues 表同步写入
        self.assertEqual(store.get_issue("1")["state"], "created")
        # 已发送后再发送直接返回，不重复调用
        res2 = policy.send_draft("1", 1, "tester")
        self.assertTrue(res2["ok"])
        m_create.assert_called_once()

    def test_send_duplicate_marker_adopts_without_create(self):
        policy.get_or_create_draft("1", actor="tester")
        with patch.object(policy.artex_github, "lookup_marker",
                          return_value={"ok": True, "found": {"number": 9, "url": "u9"}}), \
                patch.object(policy.artex_github, "create_issue") as m_create:
            res = policy.send_draft("1", 1, "tester")
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("adopted"))
        self.assertEqual(res["number"], 9)
        m_create.assert_not_called()

    def test_send_ambiguous_unknown_then_reconcile(self):
        policy.get_or_create_draft("1", actor="tester")
        with patch.object(policy.artex_github, "lookup_marker",
                          return_value={"ok": True, "found": None}), \
                patch.object(policy.artex_github, "create_issue",
                             return_value={"ok": False, "status": 0, "error": "timeout",
                                           "ambiguous": True}):
            res = policy.send_draft("1", 1, "tester")
        self.assertFalse(res["ok"])
        self.assertEqual(res["state"], "unknown")
        cur = store.get_draft("1")
        self.assertEqual(cur["status"], "unknown")
        # unknown 状态下不可编辑
        with self.assertRaises(store.DraftConflict):
            policy.update_draft_manual("1", 1, "t", "b", "gh:sysumirror/yatterra", "tester")
        with patch.object(policy.artex_github, "lookup_marker",
                          return_value={"ok": True, "found": None}):
            rec = policy.reconcile_draft("1", "tester")
            self.assertFalse(rec["ok"])
            self.assertEqual(store.get_draft("1")["status"], "unknown")
        with patch.object(policy.artex_github, "lookup_marker",
                          return_value={"ok": True, "found": {"number": 11, "url": "u11"}}):
            rec = policy.reconcile_draft("1", "tester")
        self.assertTrue(rec["ok"])
        self.assertEqual(store.get_draft("1")["status"], "sent")
        self.assertEqual(store.get_draft("1")["send_issue_number"], 11)

    def test_send_non_writable_rejected(self):
        policy.get_or_create_draft("1", actor="tester")
        self.status_override = {"ok": False, "writable": False, "public": True,
                                "reason": "非 GitHub 仓库"}
        with self.assertRaises(policy.ValidationError):
            policy.send_draft("1", 1, "tester")
        self.assertEqual(store.get_draft("1")["status"], "editing")


if __name__ == "__main__":
    unittest.main()
