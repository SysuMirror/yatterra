"""ARTEX AI review API 测试（standalone blueprint，stub 依赖）。"""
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


class ReviewApiTest(unittest.TestCase):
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

        # store stub with DraftConflict class
        class DraftConflict(Exception):
            def __init__(self, current=None, message=""):
                super().__init__(message or "conflict")
                self.current = current

        store = types.ModuleType("artex_ai_store")
        store.DraftConflict = DraftConflict
        store.finding_view = MagicMock(return_value={"finding_id": "7", "task_id": "1"})
        store.get_draft = MagicMock(return_value={"finding_id": "7", "version": 1,
                                                  "status": "editing", "repo_key": "gh:a/b"})
        store.create_run = MagicMock(return_value={"id": "r1", "kind": "repo_map"})
        store.set_repo_map_override = MagicMock()
        store.list_chat = MagicMock(return_value=[])
        sys.modules["artex_ai_store"] = store
        self.store = store

        class ValidationError(Exception):
            def __init__(self, errors):
                self.errors = list(errors)
                super().__init__("; ".join(self.errors))

        class PolicyError(Exception):
            pass

        policy = types.ModuleType("artex_issue_policy")
        policy.ValidationError = ValidationError
        policy.PolicyError = PolicyError
        policy._norm_repo_key = lambda v: (
            (str(v).lower() if str(v).lower().startswith(("gh:", "gitee:")) else
             ("gh:" + str(v).lower() if "/" in str(v) and "://" not in str(v) else
              ("" if not v else None))))
        policy.review_data = MagicMock(return_value={"finding": {"finding_id": "7"},
                                                     "draft": {"version": 1}})
        policy.artex_detail = MagicMock(return_value={"ok": True, "report": "r"})
        policy.get_or_create_draft = MagicMock(return_value=(
            {"finding_id": "7", "version": 1, "title": "t"}, False))
        policy.update_draft_manual = MagicMock(return_value={
            "finding_id": "7", "version": 2, "title": "nt"})
        policy.reject_and_revise = MagicMock(return_value={
            "draft": {"finding_id": "7", "version": 2}, "feedback_id": "fb1",
            "change_summary": "改", "reply": "改"})
        policy.chat = MagicMock(return_value={
            "reply": "ok", "message": {"id": "m1"}, "draft": {"version": 1}})
        policy.apply_chat_proposal = MagicMock(return_value={
            "finding_id": "7", "version": 2})
        policy.dismiss_chat_proposal = MagicMock(return_value=True)
        policy.send_draft = MagicMock(return_value={
            "ok": True, "state": "sent", "number": 5, "url": "u5"})
        policy.reconcile_draft = MagicMock(return_value={"ok": True, "state": "sent"})
        sys.modules["artex_issue_policy"] = policy
        self.policy = policy

        repo_map = types.ModuleType("artex_repo_map")
        repo_map.identify_finding_repo = MagicMock(return_value=({}, True))
        repo_map.effective_mapping = MagicMock(return_value={
            "repo_key": "gh:a/b", "writable": True})
        sys.modules["artex_repo_map"] = repo_map
        self.repo_map = repo_map

        svc = types.ModuleType("artex_ai_svc")
        svc.wake = MagicMock()
        sys.modules["artex_ai_svc"] = svc

        api_pkg = types.ModuleType("api")
        api_pkg.__path__ = [str(ROOT / "api")]
        sys.modules["api"] = api_pkg
        for name, rel in (("api._auth", "api/_auth.py"),
                          ("api.artex_ai_review", "api/artex_ai_review.py")):
            spec = importlib.util.spec_from_file_location(name, ROOT / rel)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            if name == "api.artex_ai_review":
                self.mod = mod

        from flask import Flask
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(self.mod.artex_ai_review_bp)
        self.client = app.test_client()

    def _login(self, who):
        with self.client.session_transaction() as s:
            s["logged_in"] = True
            s["user"] = who

    def test_auth(self):
        r = self.client.get("/api/security/artex/ai/findings/7/review")
        self.assertEqual(r.status_code, 401)
        self._login("admin")
        r = self.client.get("/api/security/artex/ai/findings/7/review")
        self.assertEqual(r.status_code, 403)
        self._login("root")
        r = self.client.get("/api/security/artex/ai/findings/7/review")
        self.assertEqual(r.status_code, 200)

    def test_repo_map_run_and_override(self):
        self._login("root")
        r = self.client.post("/api/security/artex/ai/repo-map/run",
                             json={"task_id": "1", "force": True, "limit": 100})
        self.assertEqual(r.status_code, 202)
        args = self.store.create_run.call_args[0]
        self.assertEqual(args[0], "repo_map")
        self.assertEqual(args[1]["task_id"], "1")
        r = self.client.put("/api/security/artex/ai/findings/7/repo-map/override",
                            json={"mode": "bad"})
        self.assertEqual(r.status_code, 400)
        r = self.client.put("/api/security/artex/ai/findings/7/repo-map/override",
                            json={"mode": "set", "repo": "SysuMirror/yatterra"})
        self.assertEqual(r.status_code, 200)
        self.store.set_repo_map_override.assert_called_once()
        r = self.client.post("/api/security/artex/ai/findings/7/repo-map/identify",
                             json={"force": True})
        self.assertEqual(r.status_code, 200)
        self.repo_map.identify_finding_repo.assert_called_once()

    def test_draft_put_conflict_and_validation_mapping(self):
        self._login("root")
        r = self.client.put("/api/security/artex/ai/findings/7/draft",
                            json={"expected_version": 1, "title": "t", "body": "b",
                                  "repo_key": "gh:sysumirror/yatterra"})
        self.assertEqual(r.status_code, 200)
        self.policy.update_draft_manual.side_effect = self.store.DraftConflict(
            {"version": 2}, "草稿版本已变化")
        r = self.client.put("/api/security/artex/ai/findings/7/draft",
                            json={"expected_version": 1, "title": "t", "body": "b"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["current"]["version"], 2)
        self.policy.update_draft_manual.side_effect = self.policy.ValidationError(["含敏感信息"])
        r = self.client.put("/api/security/artex/ai/findings/7/draft",
                            json={"expected_version": 1, "title": "t", "body": "b"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("errors", r.get_json())
        r = self.client.put("/api/security/artex/ai/findings/7/draft", json={"title": "t"})
        self.assertEqual(r.status_code, 400)

    def test_reject_chat_send_endpoints(self):
        self._login("root")
        r = self.client.post("/api/security/artex/ai/findings/7/draft/reject",
                             json={"expected_version": 1, "comment": "请改措辞"})
        self.assertEqual(r.status_code, 200)
        self.policy.reject_and_revise.assert_called_once()
        r = self.client.post("/api/security/artex/ai/findings/7/draft/reject",
                             json={"expected_version": 1, "comment": ""})
        self.assertEqual(r.status_code, 200)  # stub policy returns ok; real impl validates
        r = self.client.post("/api/security/artex/ai/findings/7/draft/chat",
                             json={"message": "帮我修改"})
        self.assertEqual(r.status_code, 200)
        self.policy.chat.assert_called_once()
        r = self.client.post("/api/security/artex/ai/findings/7/draft/chat/m1/apply",
                             json={"expected_version": 1})
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/security/artex/ai/findings/7/draft/send",
                             json={"expected_version": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"], "sent")
        r = self.client.post("/api/security/artex/ai/findings/7/draft/reconcile")
        self.assertEqual(r.status_code, 200)

    def test_404s(self):
        self._login("root")
        self.store.finding_view.return_value = None
        self.policy.review_data.return_value = None
        r = self.client.get("/api/security/artex/ai/findings/7/review")
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/api/security/artex/ai/findings/7/artex-detail")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
