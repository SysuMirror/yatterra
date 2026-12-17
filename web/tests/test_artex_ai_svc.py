"""ARTEX AI 编排层测试：同步→分类→任务聚合/回写→自动 issue 队列。"""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _make_llm_stub():
    mod = types.ModuleType("llm")
    mod.load_conf = lambda: {"model": "stub-model"}

    def chat(messages, system="", max_tokens=4096, caller=None, user=None):
        content = messages[-1]["content"]
        data = json.loads(content.split("\n", 1)[1])
        results = []
        for c in data:
            text = (c.get("name", "") + " " + c.get("summary", "") + " " + c.get("vulnclass", "")).lower()
            if "sql" in text or "越权" in text or "rce" in text:
                results.append({
                    "finding_id": c["finding_id"], "category": "core_code",
                    "sub_tags": ["sqli"], "confidence": 0.92 if "report" in c else 0.85,
                    "reason": "代码逻辑缺陷", "is_code_issue": True, "worth_issue": True,
                    "issue_title": "登录接口存在 SQL 注入",
                    "issue_summary": "输入被直接拼接到查询语句，建议参数化查询并补充校验。",
                })
            else:
                results.append({
                    "finding_id": c["finding_id"], "category": "credential",
                    "sub_tags": ["secret_exposure"], "confidence": 0.9,
                    "reason": "暴露凭据", "is_code_issue": False, "worth_issue": False,
                    "issue_title": "凭据暴露", "issue_summary": "建议轮换凭据。",
                })
        return json.dumps({"results": results}, ensure_ascii=False)

    mod.chat = chat
    return mod


_llm_stub = _make_llm_stub()
_orig_llm = sys.modules.get("llm")
sys.modules["llm"] = _llm_stub

_audit = MagicMock()
_orig_audit = sys.modules.get("audit")
sys.modules["audit"] = _audit

_artex = types.ModuleType("artex_svc")


class ArtexError(RuntimeError):
    pass


_artex.ArtexError = ArtexError
_artex.list_tasks = MagicMock()
_artex.iter_findings = MagicMock()
_artex.finding_detail = MagicMock()
_artex.list_task_categories = MagicMock()
_artex.find_or_create_task_category = MagicMock()
_artex.patch_task_category = MagicMock()
_orig_artex = sys.modules.get("artex_svc")
sys.modules["artex_svc"] = _artex

import artex_ai_store as store  # noqa: E402
import artex_triage as triage  # noqa: E402
triage.llm = _llm_stub  # 其他测试可能先导入 artex_triage 并替换了 llm
import artex_ai_svc as svc  # noqa: E402
import artex_github as gh  # noqa: E402


def tearDownModule():
    for name, orig in (("llm", _orig_llm), ("audit", _orig_audit),
                       ("artex_svc", _orig_artex)):
        if orig is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = orig

def _item(fid, **kw):
    d = {
        "finding_id": str(fid), "task_id": "1", "task_description": "yatterra",
        "name": "SQL injection in login", "vulnclass": "sqli",
        "severity": "high", "status": "pending",
        "summary": "login endpoint vulnerable to SQL injection",
        "assets": [{"type": "ip", "label": "1.2.3.4"}], "ts": "2026-12-17T00:00:00Z",
    }
    d.update(kw)
    return d


class ArtexAiSvcTest(unittest.TestCase):
    def setUp(self):
        triage.llm = _llm_stub
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old_env = os.environ.get("YATTERRA_ARTEX_AI_DB")
        os.environ["YATTERRA_ARTEX_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)
        _artex.list_tasks.reset_mock()
        _artex.iter_findings.reset_mock()
        _artex.finding_detail.reset_mock()
        _artex.list_task_categories.reset_mock()
        _artex.find_or_create_task_category.reset_mock()
        _artex.patch_task_category.reset_mock()
        _audit.reset_mock()

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("YATTERRA_ARTEX_AI_DB", None)
        else:
            os.environ["YATTERRA_ARTEX_AI_DB"] = self._old_env
        store._INIT_PATHS.discard(self.db)

    def _setup_artex(self, items):
        task = {"id": "1", "name": "yatterra", "description": "测试 cloud.ssemarket.cn",
                "goal": "检查漏洞", "status": "done", "paused": False}
        _artex.list_tasks.return_value = {"tasks": [task], "active": ""}
        _artex.iter_findings.return_value = items
        details = {}
        for it in items:
            fid = str(it["finding_id"])
            details[fid] = {
                **it,
                "evidence": "GET /login HTTP/1.1 Authorization: Bearer secret",
                "report": "## SQL 注入\n登录接口 SQL 拼接，可绕过认证。" if "sql" in it["name"].lower() else "",
            }
        _artex.finding_detail.side_effect = lambda fid: details.get(str(fid))
        _artex.list_task_categories.return_value = []
        _artex.find_or_create_task_category.return_value = {"id": 9, "name": "YT · 核心代码"}
        _artex.patch_task_category.side_effect = lambda tid, cid: {
            "id": tid, "name": "yatterra", "description": "测试 cloud.ssemarket.cn",
            "goal": "检查漏洞", "status": "done", "paused": False,
            "category_id": cid, "category_name": "YT · 核心代码"}
        store.save_task_repo("1", "set", "sysumirror/yatterra", [], [], "tester")

    def test_sync_triage_sync_category_and_auto_issue(self):
        self._setup_artex([
            _item(1, name="SQL injection in login", summary="SQL 注入 可绕过登录"),
            _item(2, name="凭证泄露", vulnclass="credential_exposure",
                  summary="配置文件暴露了数据库账号密码"),
        ])
        s = svc.sync_snapshot()
        self.assertEqual(s["findings"], 2)
        self.assertEqual(s["inserted"], 2)
        self.assertEqual(store.get_finding("1")["ai_state"], "new")

        fake_meta = {"ok": True, "repo": "sysumirror/yatterra", "public": True,
                     "private": False, "archived": False, "has_issues": True,
                     "can_push": True}
        created = {"ok": True, "status": 201, "number": 5,
                   "url": "https://github.com/sysumirror/yatterra/issues/5"}
        with patch.object(gh, "repo_info", return_value=fake_meta), \
                patch.object(gh, "create_issue", return_value=created) as m_create:
            res = svc.triage_findings(force=True, limit=10, actor="tester")
            self.assertEqual(res["total"], 2)
            self.assertEqual(res["ok"], 2)
            f1 = store.finding_view("1")
            self.assertEqual(f1["ai_category"], "core_code")
            self.assertEqual(f1["ai_sub_tags"], ["sqli"])
            self.assertEqual(f1["ai_stage"], "report")
            self.assertEqual(f1["report_state"], "fetched")
            f2 = store.finding_view("2")
            self.assertEqual(f2["ai_category"], "credential")
            # 任务聚合：未解决高危 core_code → core_code；回写 ARTEX category
            t = store.get_task("1")
            self.assertEqual(t["agg_category"], "core_code")
            self.assertEqual(t["sync_state"], "synced")
            self.assertEqual(t["category_name"], "YT · 核心代码")
            _artex.find_or_create_task_category.assert_called_with("YT · 核心代码")
            _artex.patch_task_category.assert_called_with("1", 9)
            # 只有 core_code finding 自动入队并创建 issue
            issue = store.get_issue("1")
            self.assertIsNotNone(issue)
            self.assertEqual(issue["state"], "queued")
            self.assertIsNone(store.get_issue("2"))
            proc = svc.process_issue_queue()
            self.assertEqual(proc["created"], 1)
            issue = store.get_issue("1")
            self.assertEqual(issue["state"], "created")
            self.assertEqual(issue["issue_number"], 5)
            self.assertIn("yatterra-artex-finding:1", issue["body"])
            # 公开仓库 issue 不含原始目标/证据
            self.assertNotIn("1.2.3.4", issue["body"])
            self.assertNotIn("Authorization", issue["body"])
            m_create.assert_called_once()
            # 二次处理不重复创建
            self.assertEqual(svc.process_issue_queue()["created"], 0)

    def test_category_drift_not_overwritten(self):
        self._setup_artex([_item(1)])
        _artex.list_tasks.return_value = {"tasks": [{
            "id": "1", "name": "yatterra", "description": "d", "goal": "g",
            "status": "done", "paused": False, "category_id": 77,
            "category_name": "人工分类"}], "active": ""}
        svc.sync_snapshot()
        store.set_ai_result("1", {
            "category": "core_code", "sub_tags": ["sqli"], "confidence": 0.9,
            "reason": "r", "is_code_issue": True, "worth_issue": True,
            "issue_title": "t", "issue_summary": "s", "stage": "list",
        }, "k", "m", "1")
        store.update_task_agg("1", "core_code", {}, "r")
        r = svc.sync_task_category("1", force=False)
        self.assertFalse(r["ok"])
        self.assertTrue(r.get("drift"))
        _artex.patch_task_category.assert_not_called()
        r = svc.sync_task_category("1", force=True)
        self.assertTrue(r["ok"])
        _artex.patch_task_category.assert_called_once()

    def test_issue_timeout_unknown_then_reconciled(self):
        self._setup_artex([_item(1)])
        svc.sync_snapshot()
        store.set_ai_result("1", {
            "category": "core_code", "sub_tags": ["sqli"], "confidence": 0.9,
            "reason": "r", "is_code_issue": True, "worth_issue": True,
            "issue_title": "登录接口 SQL 注入", "issue_summary": "建议参数化查询",
            "stage": "report",
        }, "k", "m", "1")
        store.set_report_state("1", report_hash="rh", report_state="fetched")
        fake_meta = {"ok": True, "repo": "sysumirror/yatterra", "public": True,
                     "private": False, "archived": False, "has_issues": True,
                     "can_push": True}
        with patch.object(gh, "repo_info", return_value=fake_meta), \
                patch.object(gh, "create_issue", return_value={
                    "ok": False, "status": 0, "error": "timeout", "ambiguous": True}):
            r = svc.ensure_issue("1", repo="sysumirror/yatterra", actor="tester")
            self.assertTrue(r["ok"])
            proc = svc.process_issue_queue()
            self.assertEqual(proc["failed"], 1)
            issue = store.get_issue("1")
            self.assertEqual(issue["state"], "unknown")
            # 未到对账时间不处理
            self.assertEqual(svc.process_issue_queue()["processed"], 0)
            store.update_issue("1", "unknown", next_try=time.time() - 1)
            with patch.object(gh, "find_issue_by_marker", return_value=None):
                svc.process_issue_queue()
                self.assertEqual(store.get_issue("1")["state"], "unknown")
            store.update_issue("1", "unknown", next_try=time.time() - 1)
            with patch.object(gh, "find_issue_by_marker",
                              return_value={"number": 8, "url": "u8"}) as m_find:
                svc.process_issue_queue()
                issue = store.get_issue("1")
                self.assertEqual(issue["state"], "created")
                self.assertEqual(issue["issue_number"], 8)
                m_find.assert_called_once()

    def test_failure_marks_failed_with_backoff(self):
        self._setup_artex([_item(1)])
        svc.sync_snapshot()

        def bad_chat(*a, **k):
            raise RuntimeError("llm down")

        with patch.object(svc.triage, "classify_batch",
                          side_effect=RuntimeError("llm down")):
            r = svc.triage_findings(ids=["1"], actor="tester", force=True)
            self.assertEqual(r["failed"], 1)
        row = store.get_finding("1")
        self.assertEqual(row["ai_state"], "failed")
        self.assertGreater(row["next_try"], time.time())
        self.assertEqual(row["attempts"], 1)

    def test_override_issue_preview_blocked(self):
        self._setup_artex([_item(1)])
        svc.sync_snapshot()
        store.set_ai_result("1", {
            "category": "core_code", "sub_tags": ["sqli"], "confidence": 0.9,
            "reason": "r", "is_code_issue": True, "worth_issue": True,
            "issue_title": "t", "issue_summary": "s", "stage": "list",
        }, "k", "m", "1")
        store.save_task_repo("1", "none", "", [], [], "tester")
        out = svc.issue_preview("1")
        self.assertIn("未映射 GitHub 仓库", out["blocked"])
        res = svc.ensure_issue("1", actor="tester")
        self.assertEqual(res["state"], "unmapped")
        self.assertIsNone(store.get_issue("1"))

    def test_overview_shape(self):
        self._setup_artex([_item(1)])
        svc.sync_snapshot()
        with patch.object(gh, "auth_status",
                          return_value={"configured": True, "source": "gh_cli",
                                        "login": "tester", "error": None}):
            ov = svc.overview()
        self.assertIn("categories", ov)
        self.assertEqual(set(ov["categories"]), {"core_code", "credential", "exposure", "other"})
        self.assertEqual(ov["unlabeled"], 1)
        self.assertIn("settings", ov)
        self.assertIn("subtags", ov)
        tv = svc.tasks_view()
        self.assertEqual(tv["tasks"][0]["task_id"], "1")


if __name__ == "__main__":
    unittest.main()
