"""Qwen 仓库识别测试（stub llm，不访问网络）。"""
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
import artex_repo_catalog as cat  # noqa: E402
import artex_repo_map as rm  # noqa: E402

rm.llm = _llm_stub
# Restore the real llm into sys.modules now — discovery imports all test files
# before running any, so a later file binding llm at import must not see this stub.
sys.modules["llm"] = _orig_llm


def tearDownModule():
    if _orig_llm is None:
        sys.modules.pop("llm", None)
    else:
        sys.modules["llm"] = _orig_llm


def _finding(fid="1", label="https://ssemarket.cn/api/x", **kw):
    d = {"finding_id": str(fid), "task_id": "1", "task_description": "t1",
         "name": "API 越权", "vulnclass": "authz", "severity": "high",
         "status": "pending", "summary": "接口未授权", "assets": [{"label": label}],
         "ts": "2026-12-17T00:00:00Z"}
    d.update(kw)
    return d


class RepoMapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old = os.environ.get("YATTERRA_ARTEX_AI_DB")
        os.environ["YATTERRA_ARTEX_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)
        self.catalog = cat.build_catalog(fetch_github=False)
        store.upsert_findings([_finding("1")], now_ts=1000)
        self.finding = store.get_finding("1")
        self.detail = lambda fid: {"summary": "s", "evidence": "e", "report": "## r\napi /api/x"}

    def tearDown(self):
        if self._old is None:
            os.environ.pop("YATTERRA_ARTEX_AI_DB", None)
        else:
            os.environ["YATTERRA_ARTEX_AI_DB"] = self._old
        store._INIT_PATHS.discard(self.db)

    def _ctx_ids(self, finding=None):
        ctx = rm.build_prompt_context(finding or self.finding, self.catalog)
        return ctx, {c["repo_key"]: c["id"] for c in ctx["all_cards"]}

    def _fake_chat(self, resp_builder):
        calls = []

        def chat(messages, system="", **kw):
            calls.append(messages)
            payload = json.loads(messages[-1]["content"].split("\n", 1)[1])
            return json.dumps(resp_builder(payload), ensure_ascii=False)
        return chat, calls

    def test_validate_rejects_invented_candidate_id(self):
        cases = [{"case_id": "c1"}]
        cards = {"k1": {"repo_key": "gh:a/b"}}
        data = {"results": [{"case_id": "c1", "decision": "repo", "candidate_id": "k999",
                             "confidence": 0.9, "reason": "x"}]}
        valid, problems = rm.validate_repo_results(data, cases, cards)
        self.assertEqual(valid, {})
        self.assertTrue(any("不在候选" in p for p in problems))

    def test_identify_maps_to_selected_repo(self):
        ctx, ids = self._ctx_ids()
        want = ids["gh:sysumirror/ssemarket-server"]

        def build(payload):
            case = payload["cases"][0]
            return {"results": [{"case_id": case["case_id"], "decision": "repo",
                                 "candidate_id": want, "confidence": 0.88,
                                 "reason": "接口属于 Go 后端", "evidence": ["path:/api/x"],
                                 "alternates": [ids["gh:sysumirror/ssemarket-client"]]}]}
        chat, calls = self._fake_chat(build)
        rm.llm.chat = chat
        row, changed = rm.identify_finding_repo(
            self.finding, catalog=self.catalog, detail_fetcher=self.detail)
        self.assertTrue(changed)
        self.assertEqual(row["auto_status"], "mapped")
        self.assertEqual(row["auto_repo_key"], "gh:sysumirror/ssemarket-server")
        self.assertAlmostEqual(row["auto_confidence"], 0.88)
        self.assertIn("Go 后端", row["auto_reason"])
        self.assertEqual(len(calls), 1)
        # 同样的输入不再调用 qwen
        row2, changed2 = rm.identify_finding_repo(
            self.finding, catalog=self.catalog, detail_fetcher=self.detail)
        self.assertFalse(changed2)
        self.assertEqual(len(calls), 1)

    def test_low_confidence_not_effective(self):
        ctx, ids = self._ctx_ids()
        want = ids["gh:sysumirror/ssemarket-server"]

        def build(payload):
            return {"results": [{"case_id": payload["cases"][0]["case_id"],
                                 "decision": "repo", "candidate_id": want,
                                 "confidence": 0.2, "reason": "不确定"}]}
        rm.llm.chat = self._fake_chat(build)[0]
        row, _ = rm.identify_finding_repo(
            self.finding, catalog=self.catalog, detail_fetcher=self.detail)
        self.assertEqual(row["auto_status"], "low_confidence")
        with patch.object(rm.artex_github, "issue_target_status",
                          return_value={"writable": False, "reason": "x"}):
            eff = rm.effective_mapping("1")
        self.assertEqual(eff["repo_key"], "")
        self.assertFalse(eff["writable"])

    def test_invalid_output_becomes_error(self):
        def build(payload):
            return {"results": [{"case_id": payload["cases"][0]["case_id"],
                                 "decision": "repo", "candidate_id": "k999",
                                 "confidence": 0.9, "reason": "bad"}]}
        rm.llm.chat = self._fake_chat(build)[0]
        row, _ = rm.identify_finding_repo(
            self.finding, catalog=self.catalog, detail_fetcher=self.detail)
        self.assertEqual(row["auto_status"], "error")
        self.assertEqual(row["auto_repo_key"], "")
        self.assertTrue(row["error"])

    def test_no_repo_local_service(self):
        store.upsert_findings([_finding("2", label="registration.ssemarket.cn")])
        f = store.get_finding("2")

        def build(payload):
            return {"results": [{"case_id": payload["cases"][0]["case_id"],
                                 "decision": "no_repo", "confidence": 0.9,
                                 "reason": "本地应用"}]}
        rm.llm.chat = self._fake_chat(build)[0]
        row, _ = rm.identify_finding_repo(f, catalog=self.catalog,
                                          detail_fetcher=self.detail)
        self.assertEqual(row["auto_status"], "no_repo")
        self.assertEqual(row["auto_repo_key"], "")
        self.assertIn("本地", row["auto_reason"])

    def test_override_precedence(self):
        store.save_repo_map_auto(
            "1", targets=[], candidates=[], auto_status="mapped",
            auto_repo_key="gh:sysumirror/ssemarket-server", auto_confidence=0.9,
            auto_reason="qwen", signature="s1")
        with patch.object(rm.artex_github, "issue_target_status",
                          side_effect=lambda key, force=False: {
                              "writable": key == "gh:sysumirror/ssemarket-client",
                              "public": True,
                              "reason": "ok" if key == "gh:sysumirror/ssemarket-client" else "no",
                              "ok": key == "gh:sysumirror/ssemarket-client"}):
            eff = rm.effective_mapping("1")
            self.assertEqual(eff["repo_key"], "gh:sysumirror/ssemarket-server")
            self.assertEqual(eff["source"], "qwen")
            store.set_repo_map_override("1", "set", "gh:sysumirror/ssemarket-client",
                                        "manual", "tester")
            eff2 = rm.effective_mapping("1")
            self.assertEqual(eff2["repo_key"], "gh:sysumirror/ssemarket-client")
            self.assertEqual(eff2["source"], "manual")
            self.assertTrue(eff2["writable"])
            store.set_repo_map_override("1", "none", reason="no", by="tester")
            eff3 = rm.effective_mapping("1")
            self.assertEqual(eff3["repo_key"], "")
            self.assertEqual(eff3["mode"], "none")


if __name__ == "__main__":
    unittest.main()
