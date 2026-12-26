"""ARTEX finding 目标提取 / 仓库候选目录测试（不访问网络）。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import artex_ai_store as store  # noqa: E402
import artex_repo_catalog as cat  # noqa: E402


class RepoCatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "state.db")
        self._old = os.environ.get("YATTERRA_ARTEX_AI_DB")
        os.environ["YATTERRA_ARTEX_AI_DB"] = self.db
        store._INIT_PATHS.discard(self.db)
        self.addCleanup(self.tmp.cleanup)
        self.catalog = cat.build_catalog(fetch_github=False)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("YATTERRA_ARTEX_AI_DB", None)
        else:
            os.environ["YATTERRA_ARTEX_AI_DB"] = self._old
        store._INIT_PATHS.discard(self.db)

    def _keys(self, finding):
        ctx = cat.candidates_for_finding(finding, self.catalog)
        return ctx, [c["repo_key"] for c in ctx["candidates"]]

    def test_cloud_yatterra(self):
        ctx, keys = self._keys({"assets": [{"label": "https://cloud.ssemarket.cn/api/x"}],
                                "name": "x", "summary": ""})
        self.assertEqual(keys, ["gh:sysumirror/yatterra"])

    def test_ssemarket_backend_and_frontend_candidates(self):
        ctx, keys = self._keys({"assets": [{"label": "POST https://ssemarket.cn/api/auth/getMusicList"}]})
        self.assertIn("gh:sysumirror/ssemarket-server", keys)
        self.assertIn("gh:sysumirror/ssemarket-client", keys)
        # 共享域名保留两个候选，不强行选唯一
        self.assertGreaterEqual(len(keys), 2)
        admin_ctx, admin_keys = self._keys({"assets": [{"label": "https://admin.ssemarket.cn/admin/"}]})
        self.assertIn("gh:sysumirror/ssemarket-server", admin_keys)
        self.assertIn("gh:sysumirror/ssemarket-client", admin_keys)

    def test_developer_override(self):
        _, keys = self._keys({"assets": [{"label": "developer.ssemarket.cn"}]})
        self.assertEqual(keys, ["gh:sysumirror/develop"])

    def test_gitee_rag_iwiki(self):
        _, keys = self._keys({"assets": [{"label": "https://rag.ssemarket.cn/kb/search"}]})
        self.assertEqual(keys, ["gitee:sousalaw/rag"])
        ctx, keys = self._keys({"assets": [{"label": "https://iwiki.ssemarket.cn/iwiki-api/doc"}]})
        self.assertEqual(keys, ["gitee:xindonhub/iwiki"])
        self.assertIn("path_hint", {t.get("kind") for t in ctx["targets"]})

    def test_octop_artex_local_only_unknown(self):
        _, keys = self._keys({"assets": [{"label": "https://octop.ssemarket.cn/api/setup/status"}]})
        self.assertEqual(keys, ["gh:tencentcloud/octop"])
        _, keys = self._keys({"assets": [{"label": "https://artex.ssemarket.cn/"}]})
        self.assertEqual(keys, ["gh:mhtsec/artex"])
        ctx, keys = self._keys({"assets": [{"label": "registration.ssemarket.cn"}]})
        self.assertEqual(keys, [])
        self.assertTrue(ctx["no_repo_reason"])
        ctx, keys = self._keys({"assets": [{"label": "unknown-host.internal"}]})
        self.assertEqual(keys, [])

    def test_port_and_group_inference(self):
        groups = {"octop": {"web_public": 23031, "web_nodeport": 32031, "index": 31},
                  "rag": {"web_public": 23019, "web_nodeport": 32019}}
        self.assertEqual(cat._group_for_port(32031, groups), "octop")
        self.assertEqual(cat._group_for_port(23019, groups), "rag")
        self.assertEqual(cat._group_for_port(13019, groups), "rag")
        self.assertEqual(cat._group_for_port(39999, groups), "")
        targets = cat.extract_targets({"assets": [{"label": "http://172.16.156.28:32031"}]})
        t = [x for x in targets if x.get("kind") == "host"][0]
        self.assertEqual(t["port"], 32031)
        self.assertEqual(t["host"], "172.16.156.28")

    def test_task_text_does_not_override_host(self):
        # 任务描述提到 yatterra，但 finding 目标是 rag：只应得到 rag 仓库
        _, keys = self._keys({
            "task_name": "yatterra 测试 cloud.ssemarket.cn",
            "name": "rag.ssemarket.cn 未授权",
            "summary": "目标 rag.ssemarket.cn 存在信息泄露",
            "assets": [{"label": "rag.ssemarket.cn"}],
        })
        self.assertNotIn("gh:sysumirror/yatterra", keys)
        self.assertIn("gitee:sousalaw/rag", keys)

    def test_issue_target_status_gitee_and_missing(self):
        st = cat.artex_github.issue_target_status("gitee:sousalaw/rag")
        self.assertFalse(st["writable"])
        self.assertIn("非 GitHub", st["reason"])
        st = cat.artex_github.issue_target_status("")
        self.assertFalse(st["writable"])


if __name__ == "__main__":
    unittest.main()
