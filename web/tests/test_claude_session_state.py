import json
import os
import time
import unittest
from unittest import mock

import claude_session_state as state


class ClaudeStateTests(unittest.TestCase):
    def setUp(self):
        self.sid = "12345678-1234-1234-1234-123456789abc"

    def event(self, name, **extra):
        return {"hook_event_name": name, "session_id": self.sid, **extra}

    @mock.patch.dict(os.environ, {"YATTERRA_TERMINAL_CLAUDE_AUTO_CONTINUE": "1"})
    def test_only_fresh_working_continues(self):
        for name, expected in (("PreToolUse", "working"), ("Stop", "completed"),
                               ("StopFailure", "unknown"), ("SessionEnd", "exited"),
                               ("SessionStart", "starting")):
            with self.subTest(name=name):
                meta = state.reduce_event(None, self.event(name))
                self.assertEqual(meta["state"], expected)
                self.assertEqual(state.should_continue(meta), expected == "working")
        waiting = state.reduce_event(None, self.event("Notification", notification_type="permission_prompt"))
        self.assertFalse(state.should_continue(waiting))

    def test_subagent_and_malformed_events_do_not_change_state(self):
        previous = state.reduce_event(None, self.event("PreToolUse"))
        for event in (None, {}, self.event("SubagentStop"),
                      {"hook_event_name": "Stop", "session_id": "bad"}):
            self.assertIs(state.reduce_event(previous, event), previous)

    @mock.patch.dict(os.environ, {"YATTERRA_TERMINAL_CLAUDE_AUTO_CONTINUE": "1"})
    def test_stale_and_claimed_states_never_continue(self):
        meta = state.reduce_event(None, self.event("PreToolUse"))
        meta["event_at"] -= 601
        self.assertFalse(state.should_continue(meta))
        for result in ("sending", "sent", "unknown"):
            self.assertFalse(state.should_continue({**meta, "event_at": time.time(), "continue_result": result}))

    def test_hook_is_private_and_ignores_stale_session(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            tid = "t_" + "a" * 32
            env = {"YATTERRA_CLAUDE_STATE_DIR": directory, "YATTERRA_POD_UID": "uid-new",
                   "YATTERRA_TERMINAL_ID": tid, "YATTERRA_CLAUDE_SESSION_ID": "other",
                   "YATTERRA_CLAUDE_GENERATION": "a" * 32}
            raw = json.dumps(self.event("PreToolUse")).encode()
            stdin = mock.Mock()
            stdin.buffer.read.return_value = raw
            with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", stdin):
                state.hook_main()
            self.assertEqual(os.listdir(directory), [])

    def test_hook_writes_metadata_without_prompt(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            tid = "t_" + "a" * 32
            env = {"YATTERRA_CLAUDE_STATE_DIR": directory, "YATTERRA_POD_UID": "uid-new",
                   "YATTERRA_TERMINAL_ID": tid, "YATTERRA_CLAUDE_SESSION_ID": self.sid,
                   "YATTERRA_CLAUDE_GENERATION": "a" * 32}
            stdin = mock.Mock()
            stdin.buffer.read.return_value = json.dumps(self.event("Stop", prompt="secret")).encode()
            with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", stdin):
                state.hook_main()
            path = os.path.join(directory, tid + ".json")
            with open(path) as fh:
                meta = json.load(fh)
            self.assertEqual(meta["state"], "completed")
            self.assertNotIn("prompt", meta)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
