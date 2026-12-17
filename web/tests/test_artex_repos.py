"""ARTEX 任务 → GitHub 仓库推导测试（本地 fixture，不访问网络）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import artex_repos as repo  # noqa: E402


class RepoParseTest(unittest.TestCase):
    def test_parse_remote(self):
        cases = {
            "git@github.com:SysuMirror/yatterra.git": "sysumirror/yatterra",
            "https://github.com/SysuMirror/yatterra.git": "sysumirror/yatterra",
            "https://user:token@github.com/SysuMirror/yatterra": "sysumirror/yatterra",
            "ssh://git@github.com/SysuMirror/yatterra.git": "sysumirror/yatterra",
        }
        for raw, want in cases.items():
            self.assertEqual(repo.parse_remote(raw)["repo"], want, raw)
        p = repo.parse_remote("https://gitee.com/xindonhub/iwiki.git")
        self.assertEqual(p["host"], "gitee.com")
        self.assertEqual(p["repo"], "")
        self.assertIsNone(repo.parse_remote("/local/path"))
        self.assertEqual(repo.normalize_github_repo("SysuMirror/yatterra"), "sysumirror/yatterra")
        self.assertEqual(repo.normalize_github_repo("https://github.com/a/b.git"), "a/b")
        self.assertIsNone(repo.normalize_github_repo("https://gitee.com/a/b.git"))

    def test_candidates_from_task_text_and_groups(self):
        with tempfile.TemporaryDirectory() as td:
            deploys = os.path.join(td, "deploys.json")
            groups = os.path.join(td, "groups.json")
            home = os.path.join(td, "groups", "app", "home")
            os.makedirs(os.path.join(home, "proj", ".git"))
            with open(os.path.join(home, "proj", ".git", "config"), "w") as f:
                f.write('[remote "origin"]\n\turl = git@github.com:SysuMirror/app.git\n')
            with open(deploys, "w") as f:
                json.dump({"deploys": {
                    "app": [{"name": "app", "repo": "https://github.com/SysuMirror/app.git"}],
                    "iwiki": [{"name": "x", "repo": "https://gitee.com/xindonhub/iwiki.git"}],
                    "multi": [{"repo": "https://github.com/a/one.git"},
                              {"repo": "https://github.com/a/two.git"}],
                }}, f)
            with open(groups, "w") as f:
                json.dump({"groups": {"app": {}, "iwiki": {}, "multi": {}}}, f)

            # 任务文本里的 GitHub URL 最优先
            res = repo.candidates_for_task(
                {"name": "x", "description": "看 https://github.com/Foo/Bar"},
                deploys_path=deploys, groups_path=groups)
            self.assertEqual(res["repo"], "foo/bar")

            # group 名匹配 deploy/git 唯一 GitHub 仓库
            res = repo.candidates_for_task(
                {"name": "app", "description": "scan app"},
                deploys_path=deploys, groups_path=groups,
                group_root=os.path.join(td, "groups", "app", "home"))
            self.assertEqual(res["repo"], "sysumirror/app")

            # gitee → 只给说明，不自动选
            res = repo.candidates_for_task(
                {"name": "iwiki", "description": "scan iwiki"},
                deploys_path=deploys, groups_path=groups,
                group_root=os.path.join(td, "no-such"))
            self.assertIsNone(res["repo"])
            self.assertTrue(any("gitee.com" in n for n in res["notes"]))

            # 多仓库歧义 → 候选但不自动选
            res = repo.candidates_for_task(
                {"name": "multi", "description": "scan multi"},
                deploys_path=deploys, groups_path=groups,
                group_root=os.path.join(td, "no-such"))
            self.assertIsNone(res["repo"])
            self.assertGreaterEqual(len(res["candidates"]), 2)

    def test_resolve_override_modes(self):
        task = {"name": "x", "description": ""}
        self.assertEqual(repo.resolve_task_repo(task, {"mode": "none"})["repo"], "")
        self.assertEqual(repo.resolve_task_repo(task, {"mode": "set", "repo": "a/B"})["repo"], "a/b")
        self.assertEqual(repo.resolve_task_repo(
            task, {"mode": "set", "repo": "https://gitee.com/a/b"})["repo"], "")

    def test_platform_repo_needs_name_or_target_not_prose(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, ".git"))
            with open(os.path.join(td, ".git", "config"), "w") as f:
                f.write('[remote "origin"]\n\turl = https://github.com/SysuMirror/yatterra.git\n')
            old_root = repo.siteconf.ROOT
            repo.siteconf.ROOT = td
            try:
                missing = os.path.join(td, "none.json")
                res = repo.candidates_for_task(
                    {"name": "pod-scan:sdpy-image-p",
                     "description": "scan pod", "goal": "验证 yatterra 内网链路"},
                    deploys_path=missing, groups_path=missing,
                    group_root=os.path.join(td, "nohome"))
                self.assertIsNone(res["repo"])
                res2 = repo.candidates_for_task(
                    {"name": "yatterra", "description": "测试 cloud.ssemarket.cn"},
                    deploys_path=missing, groups_path=missing,
                    group_root=os.path.join(td, "nohome"))
                self.assertEqual(res2["repo"], "sysumirror/yatterra")
            finally:
                repo.siteconf.ROOT = old_root


if __name__ == "__main__":
    unittest.main()
