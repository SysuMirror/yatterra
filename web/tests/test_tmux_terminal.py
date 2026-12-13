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

    def test_nested_scripts_expand_socket_path_once(self):
        self.backend._pod = Mock(return_value="pod-name")
        for command, marker in (("new", "yt-new"), ("configure", "yt-configure"),
                                ("capture", "yt-screen"), ("attach", "yt-attach")):
            with self.subTest(command=command):
                script = self.backend._fixed("pod", self.row, command)[-4]
                self.assertEqual(script.count(TMUX_DIR), 1)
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
