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
        self.backend = TmuxBackend(exec_budget=False)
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
        self.assertIn("tail -c 262144", script)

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
                                ("prepare", "yt-prepare"), ("restore", "yt-restore"),
                                ("inspect", "yt-inspect")):
            with self.subTest(command=command):
                args = self.backend._fixed("pod", self.row, command)
                script = args[args.index("-c") + 1]
                self.assertGreaterEqual(script.count(TMUX_DIR), 1)
                self.assertIn(marker + ' "' + TMUX_DIR + '/$1"', script)
                self.assertIn("tmux -S", script)

    def test_normal_capture_does_not_request_alternate_buffer(self):
        self.backend._pod = Mock(return_value="pod-name")
        script = self.backend._fixed("pod", self.row, "capture")[-4]
        self.assertIn('flag=-a', script)
        self.assertIn('capture-pane -p -e $flag', script)

    def test_inspect_merges_liveness_claude_and_snapshot(self):
        import base64
        from unittest.mock import patch
        self.backend._pod = Mock(return_value="pod-name")
        payload = base64.b64encode(b'{"pod_uid":"uid1","session_id":"s"}').decode()
        output = "OK\nC:%s\n0\t0\t0\t24\nhello\n\x1eold\nhello\n" % payload
        self.backend.runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=output, stderr=""))
        result = self.backend.inspect("pod", self.row, include_claude=True)
        self.assertTrue(result["exists"])
        self.assertEqual(result["claude"]["pod_uid"], "uid1")
        self.assertIn("hello", result["snapshot"])
        self.assertEqual(self.backend.runner.call_count, 1)
        args = self.backend.runner.call_args.args
        script = args[args.index("-c") + 1]
        for needle in ("has-session", "base64", "capture-pane"):
            self.assertIn(needle, script)
        self.assertNotIn("set-option", script)

    def test_inspect_reports_missing_session_without_raising(self):
        self.backend._pod = Mock(return_value="pod-name")
        self.backend.runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="MISSING\nC:\n", stderr=""))
        result = self.backend.inspect("pod", self.row)
        self.assertFalse(result["exists"])
        self.assertEqual(result["snapshot"], "")
        self.assertIsNone(result["claude"])

    def test_inspect_probe_only_skips_screen_capture(self):
        self.backend._pod = Mock(return_value="pod-name")
        self.backend.runner = Mock(return_value=SimpleNamespace(returncode=0, stdout="OK\nC:\n", stderr=""))
        result = self.backend.inspect("pod", self.row, include_screen=False)
        self.assertTrue(result["exists"])
        self.assertEqual(result["snapshot"], "")
        argv = self.backend.runner.call_args.args
        # kubectl exec argv ends with socket, tmux_name, claude_flag, screen_flag, adaptive_flag
        self.assertEqual(argv[-2], "0")
        self.assertEqual(argv[-1], "0")

    def test_inspect_adaptive_uses_history_size(self):
        self.backend._pod = Mock(return_value="pod-name")
        output = "OK\nC:\n0\t0\t0\t24\nv\n\x1es\nv\n"
        self.backend.runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=output, stderr=""))
        self.backend.inspect("pod", self.row, adaptive=True)
        script = self.backend.runner.call_args.args[self.backend.runner.call_args.args.index("-c") + 1]
        self.assertIn("history_size", script)
        self.assertIn("cap_lines", script)

    def test_attach_passes_marker_and_prunes_stale_clients(self):
        from unittest.mock import patch
        commands = []
        def popen(args, **kwargs):
            commands.append(args)
            return SimpleNamespace(kill=lambda: None)
        backend = TmuxBackend(popen=popen, runner=lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="group-g-pod", stderr=""))
        with patch("tmux_terminal.pty.openpty", return_value=(10, 11)), \
             patch("tmux_terminal.os.close"), patch("fcntl.ioctl"):
            backend.attach("g", self.row, 80, 24, lambda fd: None,
                           token="0123456789abcdef",
                           keep_tokens=("abcdef0123456789", "bad;token"))
        args = commands[0]
        self.assertEqual(args[-2:], ["0123456789abcdef", "abcdef0123456789"])
        script = args[args.index("-c") + 1]
        for needle in ("list-clients", "detach-client", "clients", ".mark", "attach-session"):
            self.assertIn(needle, script)

    def test_kill_already_gone_is_idempotent(self):
        self.backend._remote = Mock(return_value=SimpleNamespace(returncode=1, stderr="can't find session: yt_t_aaa"))
        self.backend.kill("pod", self.row)

    def test_kill_failure_is_reported(self):
        self.backend._remote = Mock(return_value=SimpleNamespace(returncode=1, stderr="server exited unexpectedly"))
        with self.assertRaises(TerminalError) as caught:
            self.backend.kill("pod", self.row)
        self.assertEqual(caught.exception.code, "KILL_FAILED")


    def test_snapshot_hot_path_uses_capture_not_restore(self):
        seen = []
        def runner(*args, **kwargs):
            script = args[args.index("-c") + 1]
            seen.append(script)
            return SimpleNamespace(returncode=0, stdout="0\t0\t0\t24\nhi\n\x1e\n", stderr="")
        backend = TmuxBackend(runner=runner, exec_budget=False)
        backend._pod = Mock(return_value="pod-name")
        backend.snapshot("pod", self.row)
        self.assertIn("capture-pane", seen[0])
        self.assertNotIn("set-option", seen[0])

    def test_snapshot_light_uses_shorter_scrollback(self):
        backend = TmuxBackend(exec_budget=False)
        backend._pod = Mock(return_value="pod-name")
        script = backend._fixed("pod", self.row, "capture_light")[-4]
        self.assertIn("tail -c", script)
        self.assertNotIn("set-option", script)

if __name__ == "__main__":
    unittest.main()
