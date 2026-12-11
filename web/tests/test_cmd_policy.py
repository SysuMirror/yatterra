"""cmd_policy 规则柜子:分层裁决 + LLM 兜底 + pod 全局默认挡。

Pins:
- 规则层:deny 命中不进 LLM;_ops_safe 放行;pod 组内 allow、全局资源/提权
  deny、组外路径 unknown。
- LLM 层:allow → 自动执行(留痕 decision_layer=llm);uncertain+high → queue;
  uncertain+low → deny;LLM 异常 → fail-closed。
- 缓存:同命令二次不调 llm.chat;uncertain 不缓存。
- 端到端 approvals.gate 三档(off/rules/llm);pod 硬闸在 _approval_bypass
  重放时同样生效。

Loads agent.py + approvals.py + cmd_policy.py standalone — flat deps stubbed.
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_STUB = ["audit", "groups", "siteconf", "remote_hosts", "llm",
         "agent_conf", "mcp_client", "users", "cert_alerts", "kvcache",
         "llm_json"]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CmdPolicyTests(unittest.TestCase):
    def setUp(self):
        self.mp = patch.dict(sys.modules)
        self.mp.start()
        self.addCleanup(self.mp.stop)
        for n in _STUB:
            sys.modules[n] = MagicMock()
        self.agent = load("agent", "agent.py")
        sys.modules["agent"] = self.agent  # 惰性 import 解析到同一实例
        self.approvals = load("approvals_under_test", "approvals.py")
        self.approvals._load = lambda: {"seq": 0, "items": []}
        self.approvals._save = lambda data: None
        self.cp = load("cmd_policy", "cmd_policy.py")
        self.llm = sys.modules["llm"]
        self.llm_json = sys.modules["llm_json"]
        self.kvcache = sys.modules["kvcache"]
        self.kvcache.get.return_value = None
        self.kvcache.set.return_value = True
        # 持久假存储:_load 返回同一可变 dict,_create/_mark_rejected 的原地
        # 修改都落在同一份状态上(惰性 _load 每次返回新 dict 会让后者清掉前者)。
        self.store = {"seq": 0, "items": []}
        self.approvals._load = lambda: self.store
        self.approvals._save = lambda data: None

    def _judge(self, verdict="allow", risk="low", reason="测试"):
        """让 llm_json.parse_json_retry 返回固定评审结果(真调 call → llm.chat)。"""
        def _retry(call, messages, system="", schema=None, tries=2, **kw):
            call(messages, system=system, **kw)
            return ({"verdict": verdict, "risk": risk, "reason": reason}, "")
        self.llm_json.parse_json_retry = _retry

    # --- pod 全局默认挡 ---

    def test_pod_scope_allows_group_internal(self):
        for tool, args in (
            ("run", {"command": "ls -la /home/cloud"}),
            ("run", {"command": "python3 /data/train.py && echo done"}),
            ("run", {"command": "rm -rf build/"}),          # 相对路径
            ("run", {"command": "cat /tmp/x"}),
            ("read_file", {"path": "/data/out.csv"}),
            ("write_file", {"path": "/home/cloud/app.py", "content": "x"}),
            ("grep", {"pattern": "x", "path": "/interop"}),
        ):
            d, _ = self.cp.pod_scope_decision(tool, args, "some-pod")
            self.assertEqual(d, "allow", f"{tool} {args}")

    def test_pod_scope_denies_global_resources(self):
        for tool, args in (
            ("run", {"command": "sudo cat /etc/shadow"}),
            ("run", {"command": "kubectl get pods -A"}),
            ("run", {"command": "systemctl status nginx"}),
            ("run", {"command": "nvidia-smi"}),
            ("run", {"command": "ss -tunp"}),
            ("run", {"command": "dmesg | tail"}),
            ("run", {"command": "echo hi > /shared/f"}),
            ("write_file", {"path": "/shared/f", "content": "x"}),
        ):
            d, reason = self.cp.pod_scope_decision(tool, args, "some-pod")
            self.assertEqual(d, "deny", f"{tool} {args}: {reason}")

    def test_pod_scope_unknown_for_outside_paths(self):
        d, _ = self.cp.pod_scope_decision(
            "read_file", {"path": "/etc/hosts"}, "some-pod")
        self.assertEqual(d, "unknown")
        d, _ = self.cp.pod_scope_decision(
            "run", {"command": "cat /etc/hosts"}, "some-pod")
        self.assertEqual(d, "unknown")

    def test_pod_gate_returns_refusal_only_on_deny(self):
        self.assertIsInstance(self.cp.pod_gate(
            "run", {"command": "sudo id"}, "p"), str)
        self.assertIsNone(self.cp.pod_gate(
            "run", {"command": "ls /home/cloud"}, "p"))
        self.assertIsNone(self.cp.pod_gate(
            "run", {"command": "cat /etc/hosts"}, "p"))  # unknown → 交评审

    # --- decide 分层 ---

    def test_decide_deny_rules_without_llm(self):
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            v = self.cp.decide("run", {"command": "rm -rf /"}, "host")
        self.assertEqual(v["decision"], "deny")
        self.assertEqual(v["layer"], "deny_rules")

    def test_decide_allow_rules_without_llm(self):
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            v = self.cp.decide("run", {"command": "df -h"}, "host")
        self.assertEqual(v["decision"], "allow")
        self.assertEqual(v["layer"], "allow_rules")
        self.llm.chat.assert_not_called()

    def test_decide_llm_allow(self):
        self._judge("allow", "low", "只读诊断")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "allow")
        self.assertEqual(v["layer"], "llm")
        self.assertEqual(v["llm_verdict"], "allow")

    def test_decide_llm_uncertain_high_queues(self):
        self._judge("uncertain", "high", "影响范围不明")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "queue")

    def test_decide_llm_uncertain_low_denies(self):
        self._judge("uncertain", "low", "看不清")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "deny")

    def test_decide_llm_failure_fails_closed(self):
        self.llm_json.parse_json_retry = MagicMock(
            side_effect=RuntimeError("llm down"))
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm",
                                       "YATTERRA_APPROVAL_MODE": "high"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "queue")
        self.assertEqual(v["layer"], "llm_fail")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm",
                                       "YATTERRA_APPROVAL_MODE": "off"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "deny")

    def test_decide_off_mode_queues_everything(self):
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "off"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "queue")
        self.assertEqual(v["layer"], "off")

    def test_decide_rules_mode_skips_llm(self):
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "rules"}):
            v = self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(v["decision"], "queue")
        self.llm.chat.assert_not_called()

    # --- 缓存 ---

    def test_llm_verdict_cached(self):
        self._judge("allow", "low", "ok")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            self.cp.decide("run", {"command": "some-tool x"}, "host")
        self.assertEqual(self.llm.chat.call_count, 1)
        self.kvcache.set.assert_called_once()
        # 命中缓存:同 subject 二次评审不再调 llm.chat
        self.kvcache.get.return_value = {"verdict": "allow", "risk": "low",
                                         "reason": "ok"}
        v = self.cp.llm_judge({"runner": "host", "pod": "", "tool": "run",
                               "cmd": "some-tool x"})
        self.assertTrue(v.get("cached"))
        self.assertEqual(self.llm.chat.call_count, 1)

    def test_uncertain_not_cached(self):
        self._judge("uncertain", "high", "?")
        self.cp.llm_judge({"runner": "host", "pod": "", "tool": "run",
                            "cmd": "ss -s"})
        self.kvcache.set.assert_not_called()

    # --- 端到端:approvals.gate 三档 ---

    def test_gate_auto_allow_executes(self):
        self._judge("allow", "low", "只读")
        executed = {}
        def _resume(rec, user=None):
            executed["rec"] = rec
            return True, "done"
        self.agent.resume_approved = _resume
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            out = self.approvals.gate("run", {"command": "some-tool x"}, "host",
                                      None, None, None, {"username": "t", "role": "admin"})
        self.assertIn("自动审批已执行", out)
        self.assertIn("done", out)
        self.assertEqual(executed["rec"]["decision_layer"], "llm")

    def test_gate_auto_deny_rejects_record(self):
        self._judge("deny", "high", "危险")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            out = self.approvals.gate("run", {"command": "some-tool x"}, "host",
                                      None, None, None, {"username": "t", "role": "admin"})
        self.assertIn("自动审批拒绝", out)
        items = self.store.get("items", [])
        self.assertTrue(items)
        self.assertEqual(items[0]["status"], "rejected")
        self.assertEqual(items[0]["llm_verdict"], "deny")

    def test_gate_queue_still_pends(self):
        self._judge("uncertain", "high", "?")
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            out = self.approvals.gate("run", {"command": "some-tool x"}, "host",
                                      None, None, None, {"username": "t", "role": "admin"})
        self.assertIn("已挂起", out)

    def test_gate_off_mode_is_legacy_queue(self):
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "off"}):
            out = self.approvals.gate("run", {"command": "some-tool x"}, "host",
                                      None, None, None, {"username": "t", "role": "admin"})
        self.assertIn("已挂起", out)
        self.llm.chat.assert_not_called()

    def test_gate_pod_internal_runs_free(self):
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            out = self.approvals.gate("run", {"command": "ls /home/cloud"},
                                      "pod", None, "some-pod", None,
                                      {"username": "t", "role": "user"})
        self.assertIsNone(out)
        self.llm.chat.assert_not_called()

    def test_gate_pod_global_denied_with_record(self):
        saved = {}
        self.approvals._save = lambda data: saved.update(data)
        with patch.dict("os.environ", {"YATTERRA_AUTO_APPROVE": "llm"}):
            out = self.approvals.gate("run", {"command": "nvidia-smi"},
                                      "pod", None, "some-pod", None,
                                      {"username": "t", "role": "user"})
        self.assertIn("拒绝", out)
        self.llm.chat.assert_not_called()
        items = saved.get("items", [])
        self.assertTrue(items)
        self.assertEqual(items[0]["status"], "rejected")
        self.assertEqual(items[0]["decision_layer"], "pod_scope")

    # --- pod 硬闸在审批重放(_approval_bypass)时同样生效 ---

    def test_pod_gate_applies_on_replay(self):
        denied = self.agent._exec_tool(
            {"id": "ops", "runner": "pod"}, "some-pod", "run",
            {"command": "sudo id"}, {"limits": {"cmd_timeout": 5, "out_max_kb": 10}},
            user={"username": "t", "role": "admin"}, _approval_bypass=True)
        self.assertFalse(denied[0])
        self.assertIn("pod 全局默认挡", denied[1])


if __name__ == "__main__":
    unittest.main()
