"""Unit tests for per-worker PTY ownership helpers."""
import os
import unittest
from unittest import mock

import terminal_broker


class TerminalBrokerTests(unittest.TestCase):
    def test_multi_worker_follows_env_override(self):
        with mock.patch.dict(os.environ, {"YATTERRA_TERMINAL_MULTI_WORKER": "1"}, clear=False):
            self.assertTrue(terminal_broker.multi_worker_enabled())
        with mock.patch.dict(os.environ, {"YATTERRA_TERMINAL_MULTI_WORKER": "0"}, clear=False):
            self.assertFalse(terminal_broker.multi_worker_enabled())

    def test_should_delegate_when_owner_differs(self):
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch.object(terminal_broker, "worker_id", return_value="w1"), \
             mock.patch.object(terminal_broker, "pty_owner", return_value="w2"):
            self.assertTrue(terminal_broker.should_delegate("t1"))
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch.object(terminal_broker, "worker_id", return_value="w1"), \
             mock.patch.object(terminal_broker, "pty_owner", return_value="w1"):
            self.assertFalse(terminal_broker.should_delegate("t1"))

    def test_publish_rpc_targets_owner(self):
        with mock.patch.object(terminal_broker, "pty_owner", return_value="owner"), \
             mock.patch.object(terminal_broker, "worker_id", return_value="other"), \
             mock.patch("kvcache.publish", return_value=True) as pub:
            ok = terminal_broker.publish_rpc(
                "input", {"terminal_id": "tid", "data": "x"}, "sid1")
        self.assertTrue(ok)
        pub.assert_called_once()
        _ch, payload = pub.call_args[0]
        self.assertEqual(payload["op"], "input")
        self.assertEqual(payload["target_worker"], "owner")
        self.assertEqual(payload["sid"], "sid1")

    def test_publish_client_emit_targets_conn_worker(self):
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch.object(terminal_broker, "worker_id", return_value="pty"), \
             mock.patch.object(terminal_broker, "connection_worker", return_value="conn"), \
             mock.patch("kvcache.publish", return_value=True) as pub:
            ok = terminal_broker.publish_client_emit("sid1", "terminal_output", {"data": "x"})
        self.assertTrue(ok)
        payload = pub.call_args[0][1]
        self.assertEqual(payload["op"], "client_emit")
        self.assertEqual(payload["target_worker"], "conn")

    def test_publish_session_disconnect_targets_pty_owner(self):
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch.object(terminal_broker, "worker_id", return_value="conn"), \
             mock.patch.object(terminal_broker, "pty_owner", return_value="pty"), \
             mock.patch("kvcache.publish", return_value=True) as pub:
            ok = terminal_broker.publish_session_disconnect(
                "sid1", "transport close", terminal_id="tid")
        self.assertTrue(ok)
        payload = pub.call_args[0][1]
        self.assertEqual(payload["op"], "disconnect")
        self.assertEqual(payload["target_worker"], "pty")

    def test_publish_session_disconnect_skips_same_worker(self):
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch.object(terminal_broker, "worker_id", return_value="w1"), \
             mock.patch.object(terminal_broker, "attachment_worker", return_value="w1"), \
             mock.patch("kvcache.publish") as pub:
            ok = terminal_broker.publish_session_disconnect("sid1", None, terminal_id="tid")
        self.assertFalse(ok)
        pub.assert_not_called()

    def test_attachment_worker_falls_back_to_broker_hint(self):
        with mock.patch.object(terminal_broker, "pty_owner", return_value=None), \
             mock.patch("terminal_control.broker_hint",
                        return_value={"worker_id": "broker-w"}):
            self.assertEqual(terminal_broker.attachment_worker("tid"), "broker-w")

    def test_publish_session_disconnect_uses_broker_fallback(self):
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch.object(terminal_broker, "worker_id", return_value="conn"), \
             mock.patch.object(terminal_broker, "attachment_worker", return_value="broker-w"), \
             mock.patch("kvcache.publish", return_value=True) as pub:
            ok = terminal_broker.publish_session_disconnect(
                "sid1", "transport close", terminal_id="tid")
        self.assertTrue(ok)
        self.assertEqual(pub.call_args[0][1]["target_worker"], "broker-w")

    def test_touch_connection_extends_foreign_worker_mapping(self):
        with mock.patch.object(terminal_broker, "multi_worker_enabled", return_value=True), \
             mock.patch("kvcache.set") as set_, \
             mock.patch.object(terminal_broker, "worker_id", return_value="pty-owner"):
            terminal_broker.touch_connection(
                "sid1", terminal_id="tid",
                current={"worker": "conn-worker", "terminal_id": ""})
        set_.assert_called_once()
        args = set_.call_args[0]
        self.assertEqual(args[1]["worker"], "conn-worker")
        self.assertEqual(args[1]["terminal_id"], "tid")


if __name__ == "__main__":
    unittest.main()