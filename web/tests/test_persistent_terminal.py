"""Backend tests: no live kubectl, browser, or platform DB required."""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flask import Flask
from terminal_registry import Registry, TerminalError, socket_key, valid_name, terminal_bp
from tmux_terminal import TMUX_DIR, TmuxBackend, validate_socket, validate_tmux_name
from terminal_socket import TerminalSocket, transport_retry_delay


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Registry(os.path.join(self.tmp.name, "terminal_sessions.db"))

    def row(self, scope="personal"):
        return self.reg.create("g", "uid1", scope, "alice", "build")

    def test_names_ids_and_visibility(self):
        self.assertTrue(valid_name("a" * 64))
        for bad in ("", "x" * 65, "a\nb", "a\x00b", None, 12):
            self.assertFalse(valid_name(bad))
        personal = self.row()
        shared = self.row("shared")
        self.assertRegex(personal["id"], r"^t_[0-9a-f]{32}$")
        self.assertEqual(personal["tmux_name"], "yt_" + personal["id"])
        self.assertEqual(personal["socket_key"], "shared.sock")
        self.assertEqual(socket_key("personal", "alice"), socket_key("shared", "alice"))
        self.assertEqual([r["id"] for r in self.reg.visible("g", "alice", "personal")], [personal["id"]])
        self.assertEqual(len(self.reg.visible("g", "bob", "shared")), 1)

    def test_uid_persists_and_survives_registry_restart(self):
        row = self.row()
        self.reg.update(row["id"], lost=1)
        reopened = Registry(self.reg.path)
        self.assertEqual(reopened.get(row["id"])["pod_uid"], "uid1")
        self.assertEqual(reopened.get(row["id"])["lost"], 1)

    def test_lease_takeover_and_old_writer_rejected(self):
        row = self.row()
        self.reg.claim(row["id"], "conn-aaaa")
        with self.assertRaises(TerminalError) as ctx:
            self.reg.claim(row["id"], "conn-cccc")
        self.assertEqual(ctx.exception.code, "BUSY")
        self.reg.claim(row["id"], "conn-aaaa")
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.reg.claim(row["id"], "conn-bbbb", take_over=True)
        self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.assertTrue(self.reg.is_writer(row["id"], "conn-bbbb"))
        self.reg.release(row["id"], "conn-aaaa")
        self.assertTrue(self.reg.is_writer(row["id"], "conn-bbbb"))
        self.reg.release(row["id"], "conn-bbbb")
        self.assertFalse(self.reg.is_writer(row["id"], "conn-bbbb"))

    def test_expired_lease(self):
        row = self.row()
        self.reg.claim(row["id"], "conn-aaaa", lease=0)
        self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.reg.claim(row["id"], "conn-bbbb")

    def test_injection_rejected_before_transport(self):
        for name in ("x;touch /tmp/pwn", "$(id)", "../shared", "yt_t_bad"):
            with self.assertRaises(TerminalError):
                validate_tmux_name(name)
        for key in ("../../x", "/tmp/s.sock", "u-x.sock", "shared.sock;id"):
            with self.assertRaises(TerminalError):
                validate_socket(key)
        with self.assertRaises(TerminalError):
            self.reg.get("t_'; DROP TABLE terminals;--")


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def runner(*args, **kwargs):
            self.calls.append((args, kwargs))
            if args[:2] == ("get", "pod") and "jsonpath={.items[0].metadata.name}" in args:
                return SimpleNamespace(returncode=0, stdout="group-g-pod", stderr="")
            if args[:2] == ("get", "pod"):
                return SimpleNamespace(returncode=0, stdout="uid-new", stderr="")
            if "tmux" in args and "-V" in args:
                return SimpleNamespace(returncode=0, stdout="tmux 3.4\n", stderr="")
            if "capture-pane" in args[args.index("-c") + 1]:
                return SimpleNamespace(returncode=0, stdout="0\t0\t0\t24\nhello\n\x1eold\nhello\n", stderr="")
            if "list-sessions" in args[args.index("-c") + 1]:
                return SimpleNamespace(returncode=0, stdout="$0\tyt_t_" + "a" * 32 + "\t123\t0\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        self.backend = TmuxBackend(exec_budget=False, runner=runner, uid_getter=lambda p: "uid-new",
                                   status_getter=lambda p: "Running")

    def row(self):
        return {"id": "t_" + "a" * 32, "pod": "g", "pod_uid": "uid-new", "scope": "personal", "owner": "alice",
                "tmux_name": "yt_t_" + "a" * 32, "socket_key": socket_key("personal", "alice")}

    def test_commands_are_fixed_script_plus_positional_args(self):
        self.backend.kill("g", self.row())
        args, _ = self.calls[-1]
        self.assertEqual(args[:3], ("exec", "group-g-pod", "--"))
        script = args[args.index("-c") + 1]
        self.assertIn('runuser -u cloud -- tmux -S', script)
        self.assertIn('"$2"', script)
        self.assertNotIn(self.row()["tmux_name"], script)
        self.assertNotIn(self.row()["socket_key"], script)
        self.assertIn(self.row()["tmux_name"], args)
        self.assertIn("runuser -u cloud", script)

    def test_copy_scroll_uses_tmux_copy_mode_not_application_keys(self):
        self.backend.scroll("g", self.row(), 4, "down")
        args, _ = self.calls[-1]
        script = args[args.index("-c") + 1]
        self.assertIn("copy-mode", script)
        self.assertIn("send-keys -X", script)
        self.assertIn('scroll-"$4"', script)
        self.assertNotIn("send-keys -l", script)
        self.assertEqual(args[-2:], ("4", "down"))

    def test_attach_uses_script_and_requests_pty(self):
        commands = []
        def popen(args, **kwargs):
            commands.append(args)
            return SimpleNamespace(kill=lambda: None)
        backend = TmuxBackend(exec_budget=False, popen=popen, runner=lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="group-g-pod", stderr=""))
        with patch("tmux_terminal.pty.openpty", return_value=(10, 11)), \
             patch("tmux_terminal.os.close"), patch("fcntl.ioctl"):
            backend.attach("g", self.row(), 80, 24, lambda fd: None)
        self.assertEqual(commands[0][3:6], ["exec", "-i", "-t"])
        self.assertIn("attach-session", commands[0][commands[0].index("-c") + 1])
        self.assertIn(TMUX_DIR + '/$1', commands[0][commands[0].index("-c") + 1])

    def test_capability_missing_never_falls_back(self):
        def missing(*args, **kwargs):
            self.calls.append((args, kwargs))
            if args[0] == "get":
                return SimpleNamespace(returncode=0, stdout="group-g-pod", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")
        backend = TmuxBackend(exec_budget=False, runner=missing, uid_getter=lambda p: "uid-new",
                              status_getter=lambda p: "Running")
        self.assertFalse(backend.capabilities("g")["installed"])
        self.assertIn("apt-get install", backend.capabilities("g")["installHint"])
        with self.assertRaises(TerminalError) as ctx:
            backend.ensure_capability("g")
        self.assertEqual(ctx.exception.code, "TMUX_NOT_INSTALLED")

    def test_snapshot_bounded(self):
        self.assertEqual(self.backend.snapshot("g", self.row()), "\x1b[?1049l\x1b[1;1Hhello\x1b[K\x1b[1;1H")

    def test_snapshot_restores_alternate_screen_and_cursor(self):
        self.backend.runner = lambda *a, **kw: (
            SimpleNamespace(returncode=0, stdout="group-g-pod", stderr="")
            if a[:2] == ("get", "pod") else
            SimpleNamespace(returncode=0, stdout="12\t3\t1\t24\n\x1b[32mTUI\x1b[0m\n\x1eold\n", stderr=""))
        snap = self.backend.snapshot("g", self.row())
        self.assertIn("\x1b[?1049h", snap)
        self.assertNotIn("old", snap)
        self.assertIn("\x1b[1;1H\x1b[32mTUI\x1b[0m", snap)
        self.assertTrue(snap.endswith("\x1b[4;13H"))

    def test_terminal_policy_and_utf8_environment(self):
        args = self.backend._fixed("g", self.row(), "attach")
        joined = " ".join(args)
        for option in ("focus-events on", "extended-keys on", "history-limit 10000",
                       "mouse off", "automatic-rename off", "visual-bell off",
                       "remain-on-exit off", "status off", "set-clipboard on",
                       "allow-passthrough on", "mode-style \"bg=colour33,fg=colour231\""):
            self.assertIn(option, self.backend._fixed("g", self.row(), "configure")[args.index("-c") + 1])
        self.assertIn("LANG=C.UTF-8", args)
        self.assertIn("LC_ALL=C.UTF-8", args)
        self.assertIn("TERM=xterm-256color", joined)

    def test_snapshot_utf8_boundary_is_not_replaced(self):
        header = "0\t0\t0\t24\n".encode()
        separator = b"\x1e"
        text = header + b"a" * (256 * 1024 - len(header) - 1) + "中".encode() + separator
        self.backend.runner = lambda *a, **kw: (
            SimpleNamespace(returncode=0, stdout="group-g-pod", stderr="")
            if a[:2] == ("get", "pod") else
            SimpleNamespace(returncode=0, stdout=text.decode(), stderr=""))
        snap = self.backend.snapshot("g", self.row())
        self.assertNotIn("�", snap)

    def test_batch_list_one_uid_lookup(self):
        rows = [self.row(), dict(self.row(), id="t_" + "b" * 32, tmux_name="yt_t_" + "b" * 32)]
        with patch.object(self.backend, "pod_uid", wraps=self.backend.pod_uid) as uid:
            desc = self.backend.list_terminals("g", rows)
        self.assertEqual(uid.call_count, 1)
        self.assertEqual(desc[rows[0]["id"]]["state"], "alive")
        self.assertEqual(desc[rows[1]["id"]]["state"], "gone")

    def test_pod_uid_change_is_lost(self):
        row = dict(self.row(), pod_uid="uid-old")
        self.assertEqual(self.backend.list_terminals("g", [row])[row["id"]]["state"], "lost")


class FakeSocket:
    def __init__(self):
        self.events = []
    def emit(self, event, payload, to=None, namespace=None):
        self.events.append((to, event, payload))
    def on_event(self, *args):
        pass


class FakeThread:
    def __init__(self, *args, **kwargs):
        pass
    def start(self):
        pass
    def is_alive(self):
        return False


class FakeAttachment:
    def __init__(self):
        self.killed = False
    def kill(self):
        self.killed = True


class FakeTimer:
    def __init__(self, interval, fn, args=(), kwargs=None):
        self.interval = interval
        self.fn = fn
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = False
        self.cancelled = False
        self.started = False
    def start(self):
        self.started = True
    def cancel(self):
        self.cancelled = True


class SocketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Registry(os.path.join(self.tmp.name, "db.sqlite"))
        self.backend = TmuxBackend(exec_budget=False, uid_getter=lambda p: "uid1", status_getter=lambda p: "Running",
                                   capability_ttl=100)
        self.sio = FakeSocket()
        self.terminal = TerminalSocket(self.sio, self.reg, self.backend, lambda *a: None, lambda fd: None)
        self.app = Flask(__name__)
        self.app.secret_key = "test"
        self.actor = {"username": "alice", "role": "user"}
        self.patches = [patch("terminal_socket.Thread", FakeThread),
                        patch("terminal_registry.current_user_obj", return_value=self.actor),
                        patch("terminal_registry.groups.load_state", return_value={"groups": {"g": {"owners": ["alice"], "members": ["alice"]}}}),
                        patch("terminal_registry.users.can_pod", return_value=True),
                        patch("terminal_socket.Timer", FakeTimer)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.backend.ensure_capability = lambda pod: None
        self.backend.snapshot = lambda pod, row, **kw: "snapshot"
        self.master, slave = os.openpty()
        os.close(slave)
        self.addCleanup(self.close_master)
        self.attach_count = 0
        self.attach_calls = []
        def attach(*args, **kwargs):
            self.attach_count += 1
            self.attach_calls.append({"args": args, "kwargs": kwargs})
            master, slave = os.openpty()
            os.close(slave)
            return master, FakeAttachment()
        self.backend.attach = attach

    def close_master(self):
        try:
            os.close(self.master)
        except OSError:
            pass

    def context(self, sid="sid-1"):
        ctx = self.app.test_request_context("/", environ_overrides={"flask.testing": True})
        ctx.request.sid = sid
        return ctx

    def create(self, owner="alice", scope="personal"):
        self.reg.create("g", "uid1", scope, owner, "test")

    def events(self, sid, event):
        return [p for to, e, p in self.sio.events if to == sid and e == event]

    def test_attach_snapshot_and_nonmember_personal_forbidden(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
            self.assertTrue(self.events("sid-1", "terminal_attached"))
        self.actor["username"] = "bob"
        # Still a pod member but not the personal owner.
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-2"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-bbbb"})
            self.assertEqual(self.events("sid-2", "terminal_error")[-1]["code"], "FORBIDDEN")
        # Teardown fd only once.
        self.reg.release(row["id"], "conn-aaaa")

    def test_busy_takeover_and_old_input_rejected(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"]}
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach(dict(payload, connection_id="conn-aaaa"))
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-2"
            self.terminal.attach(dict(payload, connection_id="conn-bbbb"))
            attached = self.events("sid-2", "terminal_attached")
            self.assertTrue(attached[-1]["read_only"])
            self.assertFalse(self.events("sid-2", "terminal_busy"))
            self.terminal.attach(dict(payload, connection_id="conn-bbbb", take_over=True))
            self.assertFalse(self.events("sid-2", "terminal_attached")[-1]["read_only"])
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.input(dict(payload, connection_id="conn-aaaa", data="rm -rf /\n"))
            self.assertEqual(self.events("sid-1", "terminal_error")[-1]["code"], "TAKEOVER_REQUIRED")
        rec = self.terminal.attachments[row["id"]]
        self.assertEqual(rec["cid"], "conn-bbbb")
        self.terminal._close(rec)

    def test_send_never_waits_on_the_global_lock(self):
        # The reader emits output while holding rec["io_lock"]
        # (_emit_output_locked); a concurrent close holds self.lock and then
        # takes io_lock (_close_transport). If _send also took self.lock the
        # two orders would ABBA-deadlock the single realtime worker and wedge
        # every terminal on "正在恢复终端…".
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        done = threading.Event()

        def emit():
            with rec["io_lock"]:
                self.terminal._safe_send("sid-1", "terminal_output",
                                         {"terminal_id": row["id"], "seq": 1, "data": "x"})
            done.set()

        with self.terminal.lock:  # a closer holding self.lock while it waits for io_lock
            threading.Thread(target=emit, daemon=True).start()
            self.assertTrue(done.wait(2), "emit blocked on self.lock while holding io_lock")
        self.terminal._close(rec)

    def test_transport_loop_reauthorizes_without_request_context(self):
        # _transport_loop runs in a background thread with no Flask context,
        # so it must re-verify with the actor captured at attach.
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        self.assertEqual(rec["actor"]["username"], "alice")
        with patch("terminal_socket.authorize",
                   side_effect=AssertionError("must not resolve the user from request context")):
            actor, _info = self.terminal._authorize_terminal(row, actor=rec["actor"])
        self.assertEqual(actor["username"], "alice")
        self.terminal._close(rec)

    def test_observers_are_readonly_and_disconnect_independently(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        payload = {"terminal_id": row["id"]}
        for sid, cid in (("sid-1", "conn-aaaa"), ("sid-2", "conn-bbbb"), ("sid-3", "conn-cccc")):
            with self.context(sid):
                self.terminal.attach(dict(payload, connection_id=cid))
        self.assertEqual(len(self.terminal.observers[row["id"]]), 2)
        self.assertTrue(self.events("sid-2", "terminal_attached")[-1]["read_only"])
        with self.context("sid-2"):
            self.terminal.input(dict(payload, connection_id="conn-bbbb", data="x"))
            self.assertEqual(self.events("sid-2", "terminal_error")[-1]["code"], "TAKEOVER_REQUIRED")
            self.terminal.disconnect()
        self.assertEqual(len(self.terminal.observers[row["id"]]), 1)
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        # Observer readers forward output without renewing or releasing the lease.
        observer = self.terminal.observers[row["id"]][0]
        os.write(observer["master"], b"live output")
        expiry = self.reg.get(row["id"])["lease_until"]
        with patch("terminal_socket.select.select", return_value=([observer["master"]], [], [])):
            self.terminal._reader(observer)
        self.assertTrue(any(p.get("data") == "live output" for _, e, p in self.sio.events
                            if e == "terminal_output" and p["terminal_id"] == row["id"]))
        self.assertEqual(self.reg.get(row["id"])["lease_until"], expiry)
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_observer_can_scroll_without_writer_lease_or_input(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        payload = {"terminal_id": row["id"]}
        for sid, cid in (("sid-1", "conn-aaaa"), ("sid-2", "conn-bbbb")):
            with self.context(sid):
                self.terminal.attach(dict(payload, connection_id=cid))
        self.assertEqual([(r["sid"], r["cid"], r["closed"]) for r in self.terminal.observers[row["id"]]], [("sid-2", "conn-bbbb", False)])
        scrolled = []
        self.backend.scroll = lambda pod, rec, lines, direction: scrolled.append((pod, rec["id"], lines, direction))
        with self.context("sid-2"):
            self.terminal.scroll(dict(payload, connection_id="conn-bbbb", lines=5, direction="up"))
        self.assertFalse([p for _, e, p in self.sio.events if e == "terminal_error"])
        self.assertEqual(scrolled, [("g", row["id"], 5, "up")])
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.assertFalse(any(e == "terminal_error" for _, e, _ in self.sio.events))
        # A connection that owns neither attachment cannot scroll by guessing a cid.
        with self.context("sid-3"):
            self.terminal.scroll(dict(payload, connection_id="conn-bbbb", lines=5, direction="up"))
        self.assertEqual(self.events("sid-3", "terminal_error")[-1]["code"], "SESSION_GONE")
        self.terminal._close(self.terminal.attachments[row["id"]])
        self.terminal._close(self.terminal.observers[row["id"]][0])

    def test_reader_preserves_utf8_across_packet_boundaries(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
            rec = self.terminal.attachments[row["id"]]
            self.sio.events.clear()
            with patch("terminal_socket.os.read", side_effect=[b"a\xe4", b"\xb8", b"\xad\xf0", b"\x9f", b"\x98\x80", b""]), \
                    patch("terminal_socket.select.select", return_value=([rec["master"]], [], [])):
                self.terminal._reader(rec)
        output = [p["data"] for _, event, p in self.sio.events if event == "terminal_output"]
        self.assertEqual("".join(output), "a中😀")
        self.assertNotIn("�", "".join(output))
        self.assertFalse(rec["closed"])

    def test_reader_flushes_incomplete_utf8_at_eof(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
            rec = self.terminal.attachments[row["id"]]
            self.sio.events.clear()
            with patch("terminal_socket.os.read", side_effect=[b"x\xe4", b""]), \
                    patch("terminal_socket.select.select", return_value=([rec["master"]], [], [])):
                self.terminal._reader(rec)
        output = [p["data"] for _, event, p in self.sio.events if event == "terminal_output"]
        self.assertEqual("".join(output), "x�")

    def test_renew_keeps_idle_writer_alive_without_adopting_stale_reader(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        self.reg.claim(row["id"], "conn-aaaa", lease=30)
        first_expiry = self.reg.get(row["id"])["lease_until"]
        self.reg.renew(row["id"], "conn-aaaa", lease=30)
        self.assertGreater(self.reg.get(row["id"])["lease_until"], first_expiry)
        self.reg.claim(row["id"], "conn-bbbb", take_over=True)
        self.reg.renew(row["id"], "conn-aaaa", lease=30)
        self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.assertTrue(self.reg.is_writer(row["id"], "conn-bbbb"))

    def test_same_connection_reconnect_replaces_old_attachment(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach(payload)
            old = self.terminal.attachments[row["id"]]
            old["seq"] = 4
            with self.context("sid-2"):
                self.terminal.attach(payload)
            new = self.terminal.attachments[row["id"]]
            self.assertIs(old, new)
            self.assertEqual(new["sid"], "sid-2")
            self.assertEqual(self.events("sid-2", "terminal_attached")[-1]["snapshot_seq"], 4)
            self.assertFalse(old["closed"])
            self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
            self.terminal._close(new)

    def test_transport_eof_reattaches_with_monotonic_snapshot(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context():
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        old_master, old_proc = rec["master"], rec["proc"]
        rec["seq"] = 7
        with patch("terminal_socket.os.read", return_value=b""), \
                patch("terminal_socket.select.select", return_value=([old_master], [], [])), \
                patch("terminal_socket.Thread", FakeThread), \
                patch.object(rec["cancel"], "wait", return_value=True):
            self.terminal._read_and_supervise(rec, rec["generation"])
        self.assertFalse(rec["closed"])
        self.assertEqual(rec["seq"], 7)
        self.assertTrue(old_proc.killed)
        self.assertEqual(self.events("sid-1", "terminal_status")[-1]["status"], "reconnecting")
        # Exercise the actual replacement without the retry delay.
        with patch.object(rec["cancel"], "wait", return_value=False):
            self.terminal._transport_loop(rec, rec["generation"])
        self.assertFalse(rec["closed"])
        self.assertEqual(self.events("sid-1", "terminal_attached")[-1]["snapshot_seq"], 7)
        self.assertTrue(self.events("sid-1", "terminal_attached")[-1]["resynced"])
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._close(rec)

    def test_same_cid_setup_failure_keeps_logical_record_and_schedules_retry(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context():
            self.terminal.attach(payload)
        rec = self.terminal.attachments[row["id"]]
        self.backend.snapshot = lambda *a: (_ for _ in ()).throw(OSError("ssh down"))
        with self.context("sid-2"), patch.object(self.terminal, "_retry_transport") as retry:
            self.terminal.attach(payload)
        self.assertIs(self.terminal.attachments[row["id"]], rec)
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.assertTrue(retry.called)
        self.terminal._close(rec)

    def test_duplicate_input_failures_schedule_one_retry(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context():
            self.terminal.attach(payload)
            rec = self.terminal.attachments[row["id"]]
            with patch("terminal_socket.os.write", side_effect=OSError("eio")), \
                    patch.object(rec["cancel"], "wait", return_value=True), \
                    patch.object(self.terminal, "_retry_transport", wraps=self.terminal._retry_transport) as retry:
                self.terminal.input(dict(payload, data="x"))
                self.terminal.input(dict(payload, data="x"))
                self.assertEqual(sum(e == "terminal_status" and p.get("status") == "reconnecting"
                                     for _, e, p in self.sio.events), 1)
        self.terminal._close(rec)

    def test_observer_can_reconnect_after_writer_leaves(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        payload = {"terminal_id": row["id"]}
        with self.context("sid-1"):
            self.terminal.attach(dict(payload, connection_id="conn-aaaa"))
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, connection_id="conn-bbbb"))
        self.terminal._close(self.terminal.attachments[row["id"]])
        observer = self.terminal.observers[row["id"]][0]
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, connection_id="conn-bbbb"))
        self.assertIs(self.terminal.observers[row["id"]][0], observer)
        self.assertTrue(self.events("sid-2", "terminal_attached")[-1]["read_only"])
        self.terminal._close(observer)

    def test_initial_snapshot_emit_failure_closes_attachment(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        def broken(*args, **kwargs):
            raise OSError("browser gone")
        self.sio.emit = broken
        with self.context():
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        self.assertNotIn(row["id"], self.terminal.attachments)
        self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))

    def test_stale_transport_cannot_replace_current_generation(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context():
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        master = rec["master"]
        with patch("terminal_socket.os.read", return_value=b""), \
                patch("terminal_socket.select.select", return_value=([master], [], [])):
            self.assertFalse(self.terminal._read_and_supervise(rec, rec["generation"] - 1))
        self.assertEqual(self.terminal.attachments[row["id"]]["master"], master)
        self.terminal._close(rec)

    def test_backoff_bounds(self):
        from unittest.mock import Mock
        self.assertAlmostEqual(transport_retry_delay(0, Mock(uniform=lambda a, b: 0.8)), 0.8)
        self.assertAlmostEqual(transport_retry_delay(20, Mock(uniform=lambda a, b: 1.2)), 12.0)

    def test_disconnect_does_not_kill_tmux(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
            rec = self.terminal.attachments[row["id"]]
            self.terminal.disconnect()
            self.assertTrue(rec["closed"])
            self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))
            # tmux kill-session is never called on attachment close.
            self.assertNotIn(row["id"], self.terminal.attachments)

    def test_shared_member_can_attach_not_manage(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        self.actor["username"] = "bob"
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-2"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-bbbb"})
            self.assertTrue(self.events("sid-2", "terminal_attached"))
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_emit_failure_only_destroys_attachment(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context():
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        def broken(*args, **kwargs):
            raise OSError("browser gone")
        self.sio.emit = broken
        with patch("terminal_socket.os.read", return_value=b"output"), \
                patch("terminal_socket.select.select", return_value=([rec["master"]], [], [])):
            self.terminal._read_and_supervise(rec, rec["generation"])
        self.assertTrue(rec["closed"])
        self.assertFalse(rec["proc"].killed is False)  # only fake kubectl attachment was killed
        self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))

    def test_rebuilt_pod_cannot_attach(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        self.backend.uid_getter = lambda p: "different-uid"
        with self.context():
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
            self.assertEqual(self.events("sid-1", "terminal_error")[-1]["code"], "SESSION_GONE")
        self.assertEqual(self.reg.get(row["id"])["lost"], 1)

    def test_bad_dimensions_and_connection_ids(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context() as ctx:
            from flask import request
            request.sid = "sid-1"
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "x;id"})
            self.assertEqual(self.events("sid-1", "terminal_error")[-1]["code"], "BAD_CONNECTION")
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa", "cols": -999, "rows": 999})
            self.assertEqual(self.events("sid-1", "terminal_attached")[-1]["cols"], 2)
            self.assertEqual(self.events("sid-1", "terminal_attached")[-1]["rows"], 300)
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_reader_handles_missing_master_without_typeerror(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        rec["master"] = None
        with patch("terminal_socket.os.read") as read:
            self.assertTrue(self.terminal._reader(rec))
            read.assert_not_called()
        self.terminal._close(rec)

    def test_reader_rechecks_master_after_select(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        master = rec["master"]
        def fake_select(*args, **kwargs):
            rec["master"] = None
            return ([master], [], [])
        with patch("terminal_socket.select.select", side_effect=fake_select), \
             patch("terminal_socket.os.read") as read:
            self.assertTrue(self.terminal._reader(rec))
            read.assert_not_called()
        self.terminal._close(rec)

    def test_disconnect_ignores_record_moved_to_another_socket(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        with self.context("sid-2"):
            self.terminal.attach(payload)
        rec = self.terminal.attachments[row["id"]]
        # Simulate the race: disconnect popped the stale sid list before a
        # same-CID reconnect moved the record to sid-2.
        self.terminal.sid_attachments.setdefault("sid-old", []).append(rec)
        with self.context("sid-old"):
            self.terminal.disconnect()
        self.assertFalse(rec["closed"])
        self.assertIs(self.terminal.attachments[row["id"]], rec)
        self.terminal._close(rec)

    def test_attach_uses_merged_capture_and_passes_keep_tokens(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        calls = []
        class FakeRecovery:
            def ensure(self, r, capture=False, screen=None, writer_attach=False):
                calls.append(capture)
                return r, None, {"snapshot": "merged-snapshot", "claude": None}
        self.terminal.recovery = FakeRecovery()
        self.backend.snapshot = lambda *a: (_ for _ in ()).throw(AssertionError("separate snapshot exec"))
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        self.assertEqual(calls, [True])
        self.assertEqual(self.events("sid-1", "terminal_attached")[-1]["snapshot"], "merged-snapshot")
        writer = self.terminal.attachments[row["id"]]
        self.assertEqual(self.attach_calls[-1]["kwargs"]["token"], writer["token"])
        self.assertEqual(self.attach_calls[-1]["kwargs"]["keep_tokens"], [])
        with self.context("sid-2"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-bbbb"})
        observer = self.terminal.observers[row["id"]][0]
        self.assertEqual(self.attach_calls[-1]["kwargs"]["keep_tokens"], [writer["token"]])
        self.assertNotEqual(observer["token"], writer["token"])
        self.assertTrue(self.events("sid-2", "terminal_attached")[-1]["read_only"])
        self.assertEqual(self.events("sid-2", "terminal_attached")[-1]["writer"], "conn-aaaa")
        old_token = observer["token"]
        with self.context("sid-3"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-bbbb"})
        self.assertEqual(self.terminal.observers[row["id"]][0]["token"], old_token)
        self.assertEqual(set(self.attach_calls[-1]["kwargs"]["keep_tokens"]), {writer["token"]})
        self.terminal._close(writer)
        self.terminal._close(self.terminal.observers[row["id"]][0])

    def test_attach_adopts_stale_db_lease_without_live_writer(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        self.reg.claim(row["id"], "conn-old1")
        self.assertTrue(self.reg.is_writer(row["id"], "conn-old1"))
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-new1"})
        attached = self.events("sid-1", "terminal_attached")[-1]
        self.assertFalse(attached["read_only"])
        self.assertTrue(self.reg.is_writer(row["id"], "conn-new1"))
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_duplicate_attach_same_socket_is_ignored(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
            attaches = self.attach_count
            self.sio.events.clear()
            self.terminal.attach(payload)
        self.assertEqual(self.attach_count, attaches)
        self.assertEqual(self.events("sid-1", "terminal_attached"), [])
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_takeover_suppresses_disconnect_to_same_socket(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        payload = {"terminal_id": row["id"]}
        with self.context("sid-1"):
            self.terminal.attach(dict(payload, connection_id="conn-aaaa"))
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, connection_id="conn-bbbb"))
            self.sio.events.clear()
            self.terminal.attach(dict(payload, connection_id="conn-bbbb", take_over=True))
            self.assertFalse(self.events("sid-2", "terminal_attached")[-1]["read_only"])
            self.assertEqual(self.events("sid-2", "terminal_status"), [])
        old_events = [p for to, e, p in self.sio.events if to == "sid-1" and e == "terminal_status"]
        self.assertTrue(any(p.get("reason") == "takeover" for p in old_events))
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_input_hot_path_avoids_registry_queries(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
            with patch.object(self.reg, "get", side_effect=AssertionError("db get")), \
                 patch.object(self.reg, "is_writer", side_effect=AssertionError("db is_writer")), \
                 patch("terminal_socket.os.write", return_value=1) as write:
                self.terminal.input(dict(payload, data="x"))
                write.assert_called_once()
        self.assertFalse([p for _, e, p in self.sio.events if e == "terminal_error"])
        self.terminal._close(self.terminal.attachments[row["id"]])

    def test_reader_avoids_registry_queries_per_chunk(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        with patch.object(self.reg, "is_writer", side_effect=AssertionError("db is_writer")), \
             patch.object(self.reg, "renew", side_effect=AssertionError("db renew")), \
             patch("terminal_socket.os.read", side_effect=[b"hello", b""]), \
             patch("terminal_socket.select.select", return_value=([rec["master"]], [], [])):
            self.assertTrue(self.terminal._reader(rec))
        self.assertEqual([p["data"] for _, e, p in self.sio.events if e == "terminal_output"], ["hello"])
        self.terminal._close(rec)

    def test_scroll_bursts_coalesce_into_one_exec(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "alice", "shared")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        rec = self.terminal.attachments[row["id"]]
        scrolled = []
        self.backend.scroll = lambda pod, row, lines, direction: scrolled.append((lines, direction))
        rec["scroll_lock"].acquire()
        try:
            with self.context("sid-1"):
                self.terminal.scroll(dict(payload, lines=3, direction="up"))
                self.assertEqual(scrolled, [])
        finally:
            rec["scroll_lock"].release()
        self.terminal._drain_scroll(rec, 0)
        self.assertEqual(scrolled, [(3, "up")])
        self.terminal._close(rec)

    def test_resize_dedups_and_coalesces_same_size(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(dict(payload, cols=80, rows=24))
            rec = self.terminal.attachments[row["id"]]
            resized = []
            self.backend.resize = lambda pod, row, cols, rows: resized.append((cols, rows))
            self.terminal.resize(dict(payload, cols=80, rows=24))
            self.assertEqual(resized, [])
            self.terminal.resize(dict(payload, cols=100, rows=30))
            self.terminal.resize(dict(payload, cols=100, rows=30))
            self.assertEqual(resized, [(100, 30)])
            self.assertEqual((rec["cols"], rec["rows"]), (100, 30))
        self.terminal._close(rec)

    def test_one_socket_multiplexes_two_terminals(self):
        first = self.reg.create("g", "uid1", "personal", "alice", "one")
        second = self.reg.create("g", "uid1", "personal", "alice", "two")
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": first["id"], "connection_id": "conn-aaaa"})
            self.terminal.attach({"terminal_id": second["id"], "connection_id": "conn-bbbb"})
            self.assertEqual(len(self.terminal.attachments), 2)
            self.terminal.detach({"terminal_id": first["id"], "connection_id": "conn-aaaa"})
            self.assertNotIn(first["id"], self.terminal.attachments)
            self.assertIn(second["id"], self.terminal.attachments)
            self.terminal._close(self.terminal.attachments[second["id"]])


    def test_binary_output_splits_utf8_without_replacement(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa",
                                  "binary_output": True})
        rec = self.terminal.attachments[row["id"]]
        self.assertTrue(self.events("sid-1", "terminal_attached")[-1]["binary_output"])
        self.sio.events.clear()
        with patch("terminal_socket.os.read",
                   side_effect=[b"a\xe4", b"\xb8", b"\xad\xf0", b"\x9f", b"\x98\x80", b""]), \
                patch("terminal_socket.select.select", return_value=([rec["master"]], [], [])):
            self.assertTrue(self.terminal._reader(rec))
        outputs = [(p["seq"], p["data"]) for _, e, p in self.sio.events if e == "terminal_output"]
        self.assertTrue(all(isinstance(data, bytes) for _, data in outputs))
        self.assertEqual([seq for seq, _ in outputs], [1, 2, 3])
        self.assertEqual("".join(data.decode("utf-8") for _, data in outputs), "a中😀")
        self.terminal._close(rec)

    def test_binary_output_flushes_partial_tail_at_eof(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa",
                                  "binary_output": True})
        rec = self.terminal.attachments[row["id"]]
        self.sio.events.clear()
        with patch("terminal_socket.os.read", side_effect=[b"x\xe4", b""]), \
                patch("terminal_socket.select.select", return_value=([rec["master"]], [], [])):
            self.assertTrue(self.terminal._reader(rec))
        outputs = [(p["seq"], p["data"]) for _, e, p in self.sio.events if e == "terminal_output"]
        self.assertEqual([seq for seq, _ in outputs], [1, 2])
        self.assertEqual(b"".join(data for _, data in outputs).decode("utf-8", "replace"), "x�")
        self.terminal._close(rec)

    def test_grace_resume_replays_buffer_without_new_transport(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        rec = self.terminal.attachments[row["id"]]
        self.terminal._emit_output(rec, rec["generation"], "one")
        self.terminal._emit_output(rec, rec["generation"], "two")
        self.sio.events.clear()
        attaches = self.attach_count
        with self.context("sid-1"):
            self.terminal.disconnect("transport close")
        self.assertFalse(rec["closed"])
        self.assertNotIn(row["id"], self.terminal.attachments)
        self.assertIs(self.terminal.graces[(row["id"], "conn-aaaa")], rec)
        timer = rec["grace_timer"]
        self.assertEqual(self.terminal.sid_attachments.get("sid-1", []), [])
        # Output produced while the browser is gone is retained, not emitted.
        self.terminal._emit_output(rec, rec["generation"], "three")
        self.assertEqual([p for _, e, p in self.sio.events if e == "terminal_output"], [])
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, resume_seq=2, cols=80, rows=24))
        self.assertEqual(self.attach_count, attaches)
        resumed = self.events("sid-2", "terminal_resumed")[-1]
        self.assertEqual(resumed["data"], "three")
        self.assertEqual(resumed["seq"], 3)
        self.assertFalse(resumed["read_only"])
        self.assertIs(self.terminal.attachments[row["id"]], rec)
        self.assertEqual(rec["sid"], "sid-2")
        self.assertFalse(rec["grace"])
        self.assertTrue(timer.cancelled)
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._close(rec)

    def test_grace_resume_binary_buffer_and_dimension_guard(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa", "binary_output": True}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        rec = self.terminal.attachments[row["id"]]
        self.terminal._emit_output(rec, rec["generation"], "中".encode())
        self.terminal._emit_output(rec, rec["generation"], "😀".encode())
        with self.context("sid-1"):
            self.terminal.disconnect("ping timeout")
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, resume_seq=1, cols=80, rows=24))
        resumed = self.events("sid-2", "terminal_resumed")[-1]
        self.assertIsInstance(resumed["data"], bytes)
        self.assertEqual(resumed["data"].decode("utf-8"), "😀")
        self.assertEqual(resumed["seq"], 2)
        self.assertTrue(resumed["binary_output"])
        self.terminal._close(rec)

    def test_grace_resume_falls_back_when_range_missing(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        old = self.terminal.attachments[row["id"]]
        self.terminal._emit_output(old, old["generation"], "one")
        self.sio.events.clear()
        attaches = self.attach_count
        with self.context("sid-1"):
            self.terminal.disconnect("transport close")
        with old["io_lock"]:
            old["outbuf"].clear()
            old["outbuf_bytes"] = 0
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, resume_seq=0, cols=80, rows=24))
        self.assertTrue(old["closed"])
        self.assertEqual(self.attach_count, attaches + 1)
        new = self.terminal.attachments[row["id"]]
        self.assertIsNot(new, old)
        attached = self.events("sid-2", "terminal_attached")[-1]
        self.assertEqual(attached["snapshot"], "snapshot")
        self.assertEqual(attached["snapshot_seq"], 0)
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._close(new)

    def test_same_cid_without_resume_closes_old_grace(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        old = self.terminal.attachments[row["id"]]
        old_proc = old["proc"]
        with self.context("sid-1"):
            self.terminal.disconnect("transport close")
        with self.context("sid-2"):
            self.terminal.attach(dict(payload, cols=80, rows=24))
        self.assertTrue(old["closed"])
        self.assertTrue(old_proc.killed)
        new = self.terminal.attachments[row["id"]]
        self.assertIsNot(new, old)
        self.assertNotIn((row["id"], "conn-aaaa"), self.terminal.graces)
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._close(new)

    def test_grace_expires_releases_lease_and_transport(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        rec = self.terminal.attachments[row["id"]]
        proc = rec["proc"]
        with self.context("sid-1"):
            self.terminal.disconnect("transport error")
        self.assertFalse(rec["closed"])
        self.assertTrue(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.terminal._grace_expire(rec)
        self.assertTrue(rec["closed"])
        self.assertTrue(proc.killed)
        self.assertFalse(self.reg.is_writer(row["id"], "conn-aaaa"))
        self.assertNotIn((row["id"], "conn-aaaa"), self.terminal.graces)

    def test_different_cid_attachment_closes_grace(self):
        self.create(scope="shared")
        row = self.reg.visible("g", "shared")[0]
        with self.context("sid-1"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-aaaa"})
        old = self.terminal.attachments[row["id"]]
        with self.context("sid-1"):
            self.terminal.disconnect("transport close")
        self.assertIs(self.terminal.graces[(row["id"], "conn-aaaa")], old)
        attaches = self.attach_count
        with self.context("sid-2"):
            self.terminal.attach({"terminal_id": row["id"], "connection_id": "conn-bbbb",
                                  "cols": 80, "rows": 24})
        self.assertTrue(old["closed"])
        self.assertEqual(self.attach_count, attaches + 1)
        new = self.terminal.attachments[row["id"]]
        self.assertIsNot(new, old)
        self.assertFalse(self.events("sid-2", "terminal_attached")[-1]["read_only"])
        self.assertTrue(self.reg.is_writer(row["id"], "conn-bbbb"))
        self.terminal._close(new)

    def test_resync_attach_bypasses_duplicate_guard(self):
        self.create()
        row = self.reg.visible("g", "alice")[0]
        payload = {"terminal_id": row["id"], "connection_id": "conn-aaaa"}
        with self.context("sid-1"):
            self.terminal.attach(payload)
        rec = self.terminal.attachments[row["id"]]
        old_proc = rec["proc"]
        old_generation = rec["generation"]
        rec["seq"] = 3
        self.sio.events.clear()
        attaches = self.attach_count
        with self.context("sid-1"):
            self.terminal.attach(dict(payload, resync=True, cols=80, rows=24))
        self.assertIs(self.terminal.attachments[row["id"]], rec)
        self.assertEqual(self.attach_count, attaches + 1)
        self.assertTrue(old_proc.killed)
        self.assertGreater(rec["generation"], old_generation)
        self.assertEqual(self.events("sid-1", "terminal_attached")[-1]["snapshot_seq"], 3)
        self.terminal._close(rec)

class RestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Registry(os.path.join(self.tmp.name, "db.sqlite"))
        self.backend = SimpleNamespace(
            capabilities=lambda pod: {"installed": True, "version": "tmux 3.4"},
            ensure_capability=lambda pod: None, pod_uid=lambda pod: "uid1",
            create=lambda pod, row: None, rename=lambda *a: None, kill=lambda *a: None,
            list_terminals=lambda pod, rows: {r["id"]: {"state": "alive", "tmuxInstalled": True} for r in rows})
        app = Flask(__name__)
        app.register_blueprint(terminal_bp(self.reg, self.backend))
        self.client = app.test_client()
        actor = {"username": "alice", "role": "user"}
        self.patches = [patch("terminal_registry.current_user_obj", return_value=actor),
                        patch("terminal_registry.groups.load_state", return_value={"groups": {"g": {"owners": ["alice"], "members": ["alice"]}}}),
                        patch("terminal_registry.users.can_pod", return_value=True),
                        patch("terminal_registry.audit.record")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_create_list_rename_kill_and_isolation(self):
        r = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "build"})
        self.assertEqual(r.status_code, 201)
        tid = r.json["id"]
        listing = self.client.get("/api/pods/g/terminals?scope=personal").json
        self.assertEqual(listing[0]["canWrite"], True)
        self.assertEqual(listing[0]["canManage"], True)
        self.assertNotIn("socket_key", listing[0])
        self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/rename", json={"name": "new"}).status_code, 200)
        self.assertEqual(self.reg.get(tid)["display_name"], "new")
        self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/kill", json={}).status_code, 200)
        self.assertTrue(self.reg.get(tid)["archived_at"])

    def test_transfer_changes_only_scope_and_preserves_live_socket(self):
        r = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "build"})
        tid = r.json["id"]
        before = self.reg.get(tid)
        with self.reg.connect() as db:
            db.execute("UPDATE terminals SET socket_key=? WHERE id=?", ("u-legacy.sock", tid))
        with patch.object(self.backend, "create") as create, patch.object(self.backend, "kill") as kill:
            r = self.client.post(f"/api/pods/g/terminals/{tid}/transfer", json={"scope": "shared"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json["scope"], "shared")
            self.assertNotIn("socket_key", r.json)
            create.assert_not_called()
            kill.assert_not_called()
        after = self.reg.get(tid)
        self.assertEqual(after["socket_key"], "u-legacy.sock")
        self.assertEqual(after["tmux_name"], before["tmux_name"])
        self.assertEqual(len(self.reg.visible("g", "bob", "shared")), 1)
        r = self.client.post(f"/api/pods/g/terminals/{tid}/transfer", json={"scope": "personal"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.reg.visible("g", "bob", "shared"), [])

    def test_transfer_rejects_same_scope_and_non_manager(self):
        r = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "build"})
        tid = r.json["id"]
        self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/transfer", json={"scope": "personal"}).status_code, 400)
        self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/transfer", json={"scope": "other"}).status_code, 400)
        with patch("terminal_registry.current_user_obj", return_value={"username": "bob", "role": "user"}):
            self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/transfer", json={"scope": "shared"}).status_code, 403)

    def test_kill_invokes_tmux_kill_and_archives(self):
        r = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "build"})
        tid = r.json["id"]
        with patch.object(self.backend, "kill") as kill:
            self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/kill", json={}).status_code, 200)
            kill.assert_called_once()
        row = self.reg.get(tid)
        self.assertTrue(row["archived_at"])
        self.assertIsNone(row["writer"])
        self.assertIsNone(row["connection_id"])

    def test_flags_persist_and_sort_pinned_first(self):
        first = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "first"}).json
        second = self.client.post("/api/pods/g/terminals", json={"scope": "shared", "name": "second"}).json
        self.assertFalse(first["pinned"])
        self.assertFalse(first["locked"])
        r = self.client.post(f"/api/pods/g/terminals/{second['id']}/flags", json={"pinned": True, "locked": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["pinned"])
        self.assertTrue(r.json["locked"])
        self.assertEqual([s["id"] for s in self.client.get("/api/pods/g/terminals?scope=shared").json], [second["id"]])
        self.assertEqual([s["id"] for s in self.client.get("/api/pods/g/terminals?scope=personal").json], [first["id"]])
        rows = self.reg.visible("g", "alice", None)
        self.assertEqual([s["id"] for s in rows], [second["id"], first["id"]])
        r = self.client.post(f"/api/pods/g/terminals/{second['id']}/flags", json={"pinned": False, "locked": False})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json["pinned"])
        self.assertFalse(r.json["locked"])

    def test_flags_validate_booleans_and_manager(self):
        tid = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "build"}).json["id"]
        url = f"/api/pods/g/terminals/{tid}/flags"
        self.assertEqual(self.client.post(url, json={}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"pinned": "yes"}).status_code, 400)
        with patch("terminal_registry.current_user_obj", return_value={"username": "bob", "role": "user"}):
            self.assertEqual(self.client.post(url, json={"locked": True}).status_code, 403)

    def test_locked_session_cannot_be_killed_until_unlocked(self):
        tid = self.client.post("/api/pods/g/terminals", json={"scope": "personal", "name": "build"}).json["id"]
        self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/flags", json={"locked": True}).status_code, 200)
        with patch.object(self.backend, "kill") as kill:
            r = self.client.post(f"/api/pods/g/terminals/{tid}/kill", json={})
            self.assertEqual(r.status_code, 409)
            kill.assert_not_called()
            self.assertIsNone(self.reg.get(tid)["archived_at"])
            self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/flags", json={"locked": False}).status_code, 200)
            self.assertEqual(self.client.post(f"/api/pods/g/terminals/{tid}/kill", json={}).status_code, 200)
            kill.assert_called_once()

    def test_bad_name_and_scope(self):
        self.assertEqual(self.client.post("/api/pods/g/terminals", json={"name": "x\n"}).status_code, 400)
        self.assertEqual(self.client.get("/api/pods/g/terminals?scope=other").status_code, 400)


if __name__ == "__main__":
    unittest.main()
