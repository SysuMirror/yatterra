"""安全巡检 AI 工作台 API 测试（standalone blueprint，stub 依赖）。"""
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


class SecurityAiApiTest(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)

        users = MagicMock()
        users.get_user.side_effect = lambda n: _USERS.get(n)
        users.verify_token.return_value = None
        users.has_perm.return_value = True
        sys.modules["users"] = users
        self.audit = MagicMock()
        sys.modules["audit"] = self.audit

        self.store = types.ModuleType("security_ai_store")

        class ActiveRunError(RuntimeError):
            def __init__(self, run):
                self.run = run
                super().__init__("busy")

        self.store.ActiveRunError = ActiveRunError
        self.store.list_runs = MagicMock(return_value=[{"id": "r0", "module": "static"}])
        sys.modules["security_ai_store"] = self.store

        svc = types.ModuleType("security_ai_svc")

        class ServiceError(RuntimeError):
            pass

        class NotFoundError(ServiceError):
            pass

        class ConflictError(ServiceError):
            pass

        svc.ServiceError = ServiceError
        svc.NotFoundError = NotFoundError
        svc.ConflictError = ConflictError
        svc.MODULES = ("static", "credential", "pod")
        svc.overview = MagicMock(return_value={"modules": {}, "runs": []})
        svc.static_review = MagicMock(return_value={
            "item": {"fingerprint": "fp1"}, "ai": None, "chat": []})
        svc.credential_review = MagicMock(return_value={
            "item": {"location_id": "lid1"}, "ai": None, "chat": []})
        svc.pod_review = MagicMock(return_value={
            "item": {"pod": "cloud", "profile": {}}, "ai": None, "chat": []})
        svc.analyze = MagicMock(return_value={"state": "done", "verdict": "true_positive"})
        svc.create_run = MagicMock(return_value={"id": "run1", "module": "static"})
        svc.chat = MagicMock(return_value={"reply": "ok", "message": {"id": 5}})
        svc.apply_chat_proposal = MagicMock(return_value={"ok": True, "result": {}})
        svc.dismiss_chat_proposal = MagicMock(return_value={"ok": True})
        sys.modules["security_ai_svc"] = svc
        self.svc = svc

        api_pkg = types.ModuleType("api")
        api_pkg.__path__ = [str(ROOT / "api")]
        sys.modules["api"] = api_pkg
        for name, rel in (("api._auth", "api/_auth.py"),
                          ("api.security_ai", "api/security_ai.py")):
            spec = importlib.util.spec_from_file_location(name, ROOT / rel)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            if name == "api.security_ai":
                self.mod = mod

        from flask import Flask
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(self.mod.security_ai_bp)
        self.client = app.test_client()

    def _login(self, who):
        with self.client.session_transaction() as s:
            s["logged_in"] = True
            s["user"] = who

    def test_auth_and_overview(self):
        r = self.client.get("/api/security/ai/overview")
        self.assertEqual(r.status_code, 401)
        self._login("admin")
        r = self.client.get("/api/security/ai/overview")
        self.assertEqual(r.status_code, 403)
        self._login("root")
        r = self.client.get("/api/security/ai/overview")
        self.assertEqual(r.status_code, 200)
        self.svc.overview.assert_called_once()

    def test_review_endpoints(self):
        self._login("root")
        for module, path in (("static", "fp1"), ("credential", "lid1"), ("pod", "cloud")):
            r = self.client.get(f"/api/security/ai/{module}/{path}/review")
            self.assertEqual(r.status_code, 200, module)
        r = self.client.get("/api/security/ai/bogus/x/review")
        self.assertEqual(r.status_code, 404)
        self.svc.static_review.return_value = None
        r = self.client.get("/api/security/ai/static/nope/review")
        self.assertEqual(r.status_code, 404)

    def test_analyze_errors_mapping(self):
        self._login("root")
        r = self.client.post("/api/security/ai/static/fp1/analyze", json={"force": True})
        self.assertEqual(r.status_code, 200)
        args, kw = self.svc.analyze.call_args
        self.assertEqual(args, ("static", "fp1"))
        self.assertTrue(kw["force"])
        self.svc.analyze.side_effect = self.svc.ServiceError("LLM 调用失败: timeout")
        r = self.client.post("/api/security/ai/static/fp1/analyze", json={})
        self.assertEqual(r.status_code, 502)
        self.svc.analyze.side_effect = self.svc.ServiceError("bad input")
        r = self.client.post("/api/security/ai/static/fp1/analyze", json={})
        self.assertEqual(r.status_code, 400)
        self.svc.analyze.side_effect = self.svc.NotFoundError("missing")
        r = self.client.post("/api/security/ai/static/fp1/analyze", json={})
        self.assertEqual(r.status_code, 404)
        self.svc.analyze.side_effect = None

    def test_run_endpoint_params_conflict(self):
        self._login("root")
        r = self.client.post("/api/security/ai/static/run",
                             json={"status": "open", "limit": 30, "force": True,
                                   "evil": "x"})
        self.assertEqual(r.status_code, 202)
        args, kw = self.svc.create_run.call_args
        self.assertEqual(args[0], "static")
        self.assertEqual(args[1], {"status": "open", "limit": 30, "force": True})
        r = self.client.post("/api/security/ai/static/run", json={"limit": "abc"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/security/ai/pod/run", json={"pods": "cloud"})
        self.assertEqual(r.status_code, 400)
        self.svc.create_run.side_effect = self.store.ActiveRunError({"id": "r9"})
        r = self.client.post("/api/security/ai/static/run", json={})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["current"]["id"], "r9")
        self.svc.create_run.side_effect = None
        r = self.client.post("/api/security/ai/bad/run", json={})
        self.assertEqual(r.status_code, 404)

    def test_chat_apply_dismiss_and_runs(self):
        self._login("root")
        r = self.client.post("/api/security/ai/static/fp1/chat", json={"message": "why"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["reply"], "ok")
        args = self.svc.chat.call_args[0]
        self.assertEqual(args[:3], ("static", "fp1", "why"))
        r = self.client.post("/api/security/ai/static/fp1/chat/5/apply", json={})
        self.assertEqual(r.status_code, 200)
        self.svc.apply_chat_proposal.assert_called_once()
        r = self.client.post("/api/security/ai/credential/lid1/chat/5/dismiss", json={})
        self.assertEqual(r.status_code, 200)
        self.svc.dismiss_chat_proposal.assert_called_once_with("credential", "lid1", 5)
        r = self.client.get("/api/security/ai/runs?module=pod&limit=5")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["runs"][0]["id"], "r0")
        r = self.client.get("/api/security/ai/runs?module=bad")
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
