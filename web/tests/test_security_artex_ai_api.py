"""ARTEX AI 工作台 API 测试（standalone blueprint，stub 依赖）。"""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_USERS = {
    "root": {"username": "root", "role": "super"},
    "admin": {"username": "admin", "role": "admin"},
}
_VIEW = {"finding_id": "7", "task_id": "1", "name": "x", "severity": "high",
         "effective_category": "core_code", "effective_sub_tags": ["sqli"],
         "label_source": "ai", "issue": None}


class ArtexAiApiTest(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)

        users = MagicMock()
        users.get_user.side_effect = lambda n: _USERS.get(n)
        users.verify_token.return_value = None
        users.has_perm.return_value = True
        sys.modules["users"] = users

        audit = MagicMock()
        sys.modules["audit"] = audit
        self.audit = audit

        # store
        store = types.ModuleType("artex_ai_store")
        store._INIT_PATHS = set()
        store.list_findings_view = MagicMock(return_value={"items": [], "total": 0})
        store.finding_view = MagicMock(return_value=dict(_VIEW))
        store.set_override = MagicMock()
        store.clear_override = MagicMock()
        store.create_run = MagicMock(return_value={"id": "r1", "status": "queued"})
        store.get_run = MagicMock(return_value={"id": "r1", "status": "finished"})
        store.get_task = MagicMock(return_value={"task_id": "1", "name": "yatterra"})
        store.save_task_repo = MagicMock()
        store.get_issue = MagicMock(return_value={"finding_id": "7", "state": "failed",
                                                   "repo": "a/b", "marker": "m"})
        store.update_issue = MagicMock()
        sys.modules["artex_ai_store"] = store
        self.store = store

        svc = types.ModuleType("artex_ai_svc")
        svc.overview = MagicMock(return_value={"categories": {}})
        svc.recompute_task_agg = MagicMock()
        svc.wake = MagicMock()
        svc.tasks_view = MagicMock(return_value={"tasks": []})
        svc.issue_preview = MagicMock(return_value={"ok": True, "title": "t"})
        svc.ensure_issue = MagicMock(return_value={"ok": True, "state": "queued",
                                                   "repo": "a/b"})
        svc.resolve_task_repo = MagicMock(return_value={"repo": "a/b", "mode": "auto"})
        svc.get_settings = MagicMock(return_value={"auto_triage": True})
        svc.update_settings = MagicMock(return_value={"auto_triage": False})
        sys.modules["artex_ai_svc"] = svc
        self.svc = svc

        gh = types.ModuleType("artex_github")
        gh.find_issue_by_marker = MagicMock(return_value=None)
        gh.marker_for = MagicMock(return_value="<!-- m -->")
        sys.modules["artex_github"] = gh
        self.gh = gh

        repos = types.ModuleType("artex_repos")
        repos.normalize_github_repo = MagicMock(
            side_effect=lambda v: (None if ("://" in str(v) and "github.com" not in str(v))
                                   else (str(v).lower() if "/" in str(v) else None)))
        repos.candidates_for_task = MagicMock(return_value={"candidates": []})
        sys.modules["artex_repos"] = repos

        triage = types.ModuleType("artex_triage")
        triage.CATEGORIES = ("core_code", "credential", "exposure", "other")
        triage.SUBTAGS = {
            "core_code": {"sqli": "SQLi", "authz_bypass": "authz"},
            "credential": {"secret_exposure": "secret"},
            "exposure": {"info_disclosure": "info"},
            "other": {"unknown": "unknown"},
        }
        sys.modules["artex_triage"] = triage

        api_pkg = types.ModuleType("api")
        api_pkg.__path__ = [str(ROOT / "api")]
        sys.modules["api"] = api_pkg
        for name, rel in (("api._auth", "api/_auth.py"),
                          ("api.artex_ai", "api/artex_ai.py")):
            spec = importlib.util.spec_from_file_location(name, ROOT / rel)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            if name == "api.artex_ai":
                self.mod = mod

        from flask import Flask
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(self.mod.artex_ai_bp)
        self.client = app.test_client()

    def _login(self, who):
        with self.client.session_transaction() as s:
            s["logged_in"] = True
            s["user"] = who

    def test_auth_gates(self):
        r = self.client.get("/api/security/artex/ai/overview")
        self.assertEqual(r.status_code, 401)
        self._login("admin")
        r = self.client.get("/api/security/artex/ai/overview")
        self.assertEqual(r.status_code, 403)
        self._login("root")
        r = self.client.get("/api/security/artex/ai/overview")
        self.assertEqual(r.status_code, 200)

    def test_analyze_creates_run(self):
        self._login("root")
        r = self.client.post("/api/security/artex/ai/findings/analyze",
                             json={"ids": ["1", "2"], "force": True, "limit": 20})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.get_json()["run"]["id"], "r1")
        self.store.create_run.assert_called_once()
        args = self.store.create_run.call_args[0]
        self.assertEqual(args[0], "triage")
        self.assertEqual(args[1]["ids"], ["1", "2"])
        self.assertTrue(args[1]["force"])

    def test_override_validation(self):
        self._login("root")
        r = self.client.patch("/api/security/artex/ai/findings/7/override",
                              json={"category": "core_code", "sub_tags": ["secret_exposure"]})
        self.assertEqual(r.status_code, 400)
        r = self.client.patch("/api/security/artex/ai/findings/7/override",
                              json={"category": "core_code", "sub_tags": ["sqli"],
                                    "reason": "manual"})
        self.assertEqual(r.status_code, 200)
        self.store.set_override.assert_called_once()
        self.store.create_run.assert_called_once()

    def test_issue_create_validation_and_blocked(self):
        self._login("root")
        self.store.finding_view.return_value = None
        r = self.client.post("/api/security/artex/ai/findings/7/issue", json={})
        self.assertEqual(r.status_code, 404)
        self.store.finding_view.return_value = dict(_VIEW)
        r = self.client.post("/api/security/artex/ai/findings/7/issue",
                             json={"title": "only title"})
        self.assertEqual(r.status_code, 400)
        self.svc.ensure_issue.return_value = {"ok": False, "state": "blocked",
                                              "error": "仓库未启用 Issues", "repo": "a/b"}
        r = self.client.post("/api/security/artex/ai/findings/7/issue", json={})
        self.assertEqual(r.status_code, 409)
        self.svc.ensure_issue.return_value = {"ok": True, "state": "queued", "repo": "a/b"}
        r = self.client.post("/api/security/artex/ai/findings/7/issue", json={})
        self.assertEqual(r.status_code, 202)

    def test_issue_retry_unknown_reconciles(self):
        self._login("root")
        self.store.get_issue.return_value = {"finding_id": "7", "state": "unknown",
                                              "repo": "a/b", "marker": "m"}
        r = self.client.post("/api/security/artex/ai/issues/7/retry")
        self.assertEqual(r.status_code, 409)
        self.gh.find_issue_by_marker.return_value = {"number": 5, "url": "u5"}
        r = self.client.post("/api/security/artex/ai/issues/7/retry")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"], "created")
        self.store.update_issue.assert_called_once()

    def test_repo_and_settings_and_runs(self):
        self._login("root")
        r = self.client.put("/api/security/artex/ai/tasks/1/repo",
                            json={"mode": "set", "repo": "SysuMirror/yatterra"})
        self.assertEqual(r.status_code, 200)
        self.store.save_task_repo.assert_called_once()
        r = self.client.put("/api/security/artex/ai/tasks/1/repo",
                            json={"mode": "set", "repo": "https://gitee.com/a/b"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/security/artex/ai/runs", json={"kind": "bad"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/security/artex/ai/runs", json={"kind": "sync"})
        self.assertEqual(r.status_code, 202)
        r = self.client.get("/api/security/artex/ai/runs/r1")
        self.assertEqual(r.status_code, 200)
        r = self.client.put("/api/security/artex/ai/settings",
                            json={"auto_issue": False})
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/security/artex/ai/findings")
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
