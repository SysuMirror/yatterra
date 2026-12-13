import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tmux_terminal import TMUX_DIR, TmuxBackend
from terminal_registry import TerminalError


class TmuxKillTests(unittest.TestCase):
    def setUp(self):
        self.backend = TmuxBackend()
        self.row = {"tmux_name": "yt_t_" + "a" * 32, "socket_key": "shared.sock", "scope": "shared"}

    def test_uid_lookup_reuses_pod_name_without_status_query(self):
        self.backend.status_getter = Mock(side_effect=AssertionError("extra status query"))
        self.backend.runner = Mock(return_value=SimpleNamespace(
            returncode=0, stdout='pod-name\tuid-value'))
        self.assertEqual(self.backend.pod_uid("pod"), "uid-value")
        self.assertEqual(self.backend._pod("pod"), "pod-name")
        self.backend.runner.assert_called_once()

    def test_create_uses_single_prepare_round_trip(self):
        self.backend._remote = Mock(return_value=SimpleNamespace(returncode=0))
        self.backend.create("pod", self.row)
        self.backend._remote.assert_called_once_with("pod", self.row, "prepare", timeout=15)

    def test_restore_combines_policy_and_capture(self):
        self.backend._pod = Mock(return_value="pod-name")
        script = self.backend._fixed("pod", self.row, "restore")[-4]
        self.assertEqual(script.count(TMUX_DIR), 1)
        self.assertIn("status off", script)
        self.assertIn("capture-pane -p -e $flag", script)

    def test_attach_does_not_repeat_configuration(self):
        self.backend._pod = Mock(return_value="pod-name")
        self.backend._remote = Mock(side_effect=AssertionError("unexpected remote call"))
        from unittest.mock import patch
        with patch("tmux_terminal.pty.openpty", side_effect=RuntimeError("pty reached")):
            with self.assertRaisesRegex(RuntimeError, "pty reached"):
                self.backend.attach("pod", self.row, 80, 24, lambda fd: None)

    def test_pod_name_lookup_is_briefly_cached(self):
        self.backend.runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="pod-name"))
        self.assertEqual(self.backend._pod("pod"), "pod-name")
        self.assertEqual(self.backend._pod("pod"), "pod-name")
        self.backend.runner.assert_called_once()

    def test_nested_scripts_expand_socket_path_once(self):
        self.backend._pod = Mock(return_value="pod-name")
        for command, marker in (("new", "yt-new"), ("configure", "yt-configure"),
                                ("capture", "yt-screen"), ("attach", "yt-attach"),
                                ("prepare", "yt-prepare"), ("restore", "yt-restore")):
            with self.subTest(command=command):
                script = self.backend._fixed("pod", self.row, command)[-4]
                self.assertGreaterEqual(script.count(TMUX_DIR), 1)
                self.assertIn(marker + ' "' + TMUX_DIR + '/$1" "$2"', script)
                self.assertIn('tmux -S "$1"', script)

    def test_normal_capture_does_not_request_alternate_buffer(self):
        self.backend._pod = Mock(return_value="pod-name")
        script = self.backend._fixed("pod", self.row, "capture")[-4]
        self.assertIn('flag=-a', script)
        self.assertIn('capture-pane -p -e $flag', script)

    def test_kill_already_gone_is_idempotent(self):
        self.backend._remote = Mock(return_value=SimpleNamespace(returncode=1, stderr="can't find session: yt_t_aaa"))
        self.backend.kill("pod", self.row)

    def test_kill_failure_is_reported(self):
        self.backend._remote = Mock(return_value=SimpleNamespace(returncode=1, stderr="server exited unexpectedly"))
        with self.assertRaises(TerminalError) as caught:
            self.backend.kill("pod", self.row)
        self.assertEqual(caught.exception.code, "KILL_FAILED")


if __name__ == "__main__":
    unittest.main()
