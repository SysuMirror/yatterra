import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from pymysql.err import OperationalError
except ImportError:  # pymysql is optional in local test environments
    OperationalError = RuntimeError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terminal_registry import Registry, TerminalError
from terminal_recovery import Recovery
from terminal_snapshots import SnapshotStore


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"YATTERRA_TERMINAL_RECOVERY_ENABLED": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.reg = Registry(os.path.join(self.tmp.name, "db.sqlite"))
        self.row = self.reg.create("g", "old", "personal", "alice", "work")
        self.backend = Mock()
        self.backend.pod_identity.return_value = {"name": "p", "uid": "new", "phase": "Running"}
        self.backend.probe_session.return_value = False
        self.backend.ensure_session.return_value = True
        self.store = SnapshotStore(self.reg, self.backend, root=os.path.join(self.tmp.name, "shots"), enabled=True)
        self.recovery = Recovery(self.reg, self.backend, self.store)

    def test_uid_change_creates_once_and_rebinds(self):
        row, meta = self.recovery.ensure(self.row)
        self.assertEqual(row["pod_uid"], "new")
        self.assertEqual(row["restore_state"], "restored")
        self.backend.ensure_session.assert_called_once()
        self.backend.probe_session.return_value = True
        self.recovery.ensure(row)
        self.backend.ensure_session.assert_called_once()

    def test_pending_is_retryable_not_lost(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "new", "phase": "Pending"}
        with self.assertRaises(TerminalError) as caught:
            self.recovery.ensure(self.row)
        self.assertEqual(caught.exception.code, "POD_NOT_RUNNING")
        self.assertEqual(self.reg.get(self.row["id"])["restore_state"], "waiting_pod")
        self.assertEqual(self.reg.get(self.row["id"])["lost"], 0)

    def test_second_uid_change_does_not_bind(self):
        self.backend.pod_identity.side_effect = [
            {"name": "p", "uid": "new", "phase": "Running"},
            {"name": "p", "uid": "newer", "phase": "Running"},
        ]
        with self.assertRaises(TerminalError):
            self.recovery.ensure(self.row)
        self.assertEqual(self.reg.get(self.row["id"])["pod_uid"], "old")
        self.assertEqual(self.reg.get(self.row["id"])["restore_state"], "waiting_pod")

    def test_restore_lock_serializes_and_expires(self):
        clock = [100.0]
        reg = Registry(self.reg.path, now=lambda: clock[0])
        self.assertTrue(reg.acquire_restore_lock("k", "one", lease=10))
        self.assertFalse(reg.acquire_restore_lock("k", "two", lease=10))
        clock[0] = 111
        self.assertTrue(reg.acquire_restore_lock("k", "two", lease=10))

    def test_resume_working_continues_once_after_session_start(self):
        import time
        sid = "12345678-1234-1234-1234-123456789abc"
        old = {"session_id": sid, "pod_uid": "old", "state": "working", "event_at": time.time()}
        restored = {**self.row, "pod_uid": "new"}
        self.reg.rebind_pod_uid_if(self.row["id"], "old", "new", self.row["revision"], reason="test")
        def ready(*args):
            self.reg.put_claude_state(self.row["id"], {**old, "pod_uid": "new", "state": "starting", "generation": args[3]})
            return True
        self.backend.claude_ready.side_effect = ready
        self.backend._remote.return_value = SimpleNamespace(returncode=0)
        with patch.dict(os.environ, {"YATTERRA_TERMINAL_CLAUDE_AUTO_CONTINUE": "1"}):
            self.recovery._resume_claude(restored, old)
            self.recovery._resume_claude(restored, old)
        calls = [call.args[2] for call in self.backend._remote.call_args_list]
        self.assertEqual(calls.count("send_literal"), 1)
        self.assertEqual(calls.count("send_enter"), 1)
        self.assertEqual(self.reg.get_claude_state(self.row["id"])["continue_result"], "sent")
        self.assertEqual(self.backend.launch_claude.call_args.args[-1], "old")

    def test_resume_completed_never_continues(self):
        import time
        sid = "12345678-1234-1234-1234-123456789abc"
        old = {"session_id": sid, "pod_uid": "old", "state": "completed", "event_at": time.time()}
        restored = {**self.row, "pod_uid": "new"}
        self.backend.claude_ready.return_value = True
        self.recovery._resume_claude(restored, old)
        self.backend.launch_claude.assert_not_called()
        self.backend._remote.assert_not_called()

    def test_sweep_survives_transient_store_errors(self):
        """A dropped store connection must not kill the sweep thread."""
        waits = iter([False, False, True])
        with patch.object(self.recovery._stop, "wait", side_effect=lambda *_: next(waits)), \
             patch.object(self.reg, "acquire_restore_lock",
                          side_effect=[OperationalError("lost"), False, False]):
            self.recovery._run()

    def _sweep(self, iterations=1):
        waits = iter([False] * iterations + [True])
        with patch.object(self.reg, "acquire_restore_lock", return_value=True), \
             patch.object(self.recovery._stop, "wait", side_effect=lambda *_: next(waits)), \
             patch.object(self.reg, "release_restore_lock", return_value=True):
            self.recovery._run()

    def test_stale_row_skips_capture_and_is_restored_proactively(self):
        """A row bound to a replaced Pod must not pay for a capture exec."""
        self.reg.set_restore_state_if(self.row["id"], self.row["revision"],
                                      "waiting_pod", "test")
        with patch.object(self.recovery.snapshots, "save") as save:
            self._sweep(1)
        save.assert_not_called()
        self.assertEqual(self.reg.get(self.row["id"])["pod_uid"], "new")
        self.assertEqual(self.reg.get(self.row["id"])["restore_state"], "restored")

    def test_proactive_restore_is_throttled_and_disabled_pods_are_skipped(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "old", "phase": "Pending"}
        self.reg.set_restore_state_if(self.row["id"], self.row["revision"],
                                      "waiting_pod", "test")
        other = self.reg.create("not-allowed", "uid", "personal", "bob", "w")
        self.reg.set_restore_state_if(other["id"], other["revision"], "waiting_pod", "test")
        with patch.dict(os.environ, {"YATTERRA_TERMINAL_RECOVERY_PODS": "g"}), \
             patch.object(self.recovery.snapshots, "save", return_value=None):
            self._sweep(1)
            first = self.backend.pod_identity.call_count
            self._sweep(1)
        # A pending Pod is probed once per window, not on every sweep.
        self.assertEqual(self.backend.pod_identity.call_count, first)
        self.assertEqual(self.reg.get(other["id"])["restore_state"], "waiting_pod")

    def test_archived_terminal_cannot_be_restored(self):
        self.reg.update(self.row["id"], archived_at=100)
        with self.assertRaises(TerminalError):
            self.recovery.ensure(self.row)
        self.backend.ensure_session.assert_not_called()

    def test_capture_true_uses_one_merged_inspect_exec(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "old", "phase": "Running"}
        self.backend.inspect.return_value = {"exists": True, "snapshot": "live-screen", "claude": None}
        row, meta, capture = self.recovery.ensure(self.row, capture=True, screen=True)
        self.assertEqual(row["id"], self.row["id"])
        self.assertIsNone(meta)
        self.assertEqual(capture["snapshot"], "live-screen")
        self.backend.inspect.assert_called_once()
        self.assertTrue(self.backend.inspect.call_args.kwargs.get("include_screen"))
        self.backend.probe_session.assert_not_called()
        self.backend.snapshot.assert_not_called()
        self.backend.read_claude_state.assert_not_called()

    def test_healthy_fast_path_skips_restore_lock(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "old", "phase": "Running"}
        self.backend.inspect.return_value = {"exists": True, "snapshot": "live", "claude": None}
        with patch.object(self.reg, "acquire_restore_lock",
                          side_effect=AssertionError("restore lock")):
            row, meta, capture = self.recovery.ensure(self.row, capture=True, screen=True)
        self.assertEqual(capture["snapshot"], "live")
        self.assertEqual(row["id"], self.row["id"])

    def test_capture_true_persists_claude_metadata_from_inspect(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "old", "phase": "Running"}
        captured = {"pod_uid": "old", "session_id": "12345678-1234-1234-1234-123456789abc",
                    "state": "working", "event_at": 1.0}
        self.backend.inspect.return_value = {"exists": True, "snapshot": "s", "claude": captured}
        with patch.dict(os.environ, {"YATTERRA_TERMINAL_CLAUDE_RECOVERY_ENABLED": "1"}):
            _, _, capture = self.recovery.ensure(self.row, capture=True, screen=True)
        self.assertIsNotNone(self.recovery.registry.get_claude_state(self.row["id"]))
        self.assertEqual(capture["claude"], captured)
        self.assertTrue(self.backend.inspect.call_args.kwargs["include_claude"])

    def test_capture_probe_skips_screen_without_writer_lease(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "old", "phase": "Running"}
        self.backend.inspect.return_value = {"exists": True, "snapshot": "", "claude": None}
        _, _, capture = self.recovery.ensure(self.row, capture=True, screen=False)
        self.assertEqual(capture["snapshot"], "")
        self.assertFalse(self.backend.inspect.call_args.kwargs.get("include_screen"))

    def test_capture_true_restores_missing_session_and_captures_live_screen(self):
        self.backend.pod_identity.return_value = {"name": "p", "uid": "old", "phase": "Running"}
        self.backend.inspect.return_value = {"exists": False, "snapshot": "", "claude": None}
        self.backend.ensure_session.return_value = True
        self.backend.snapshot.return_value = "fresh-screen"
        row, _, capture = self.recovery.ensure(self.row, capture=True, screen=True)
        self.backend.ensure_session.assert_called_once()
        self.assertEqual(capture["snapshot"], "fresh-screen")
        self.assertEqual(row["restore_state"], "restored")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reg = Registry(os.path.join(self.tmp.name, "db.sqlite"))
        self.row = self.reg.create("g", "uid", "personal", "alice", "work")
        self.backend = Mock()
        self.store = SnapshotStore(self.reg, self.backend, root=os.path.join(self.tmp.name, "shots"), enabled=True)

    def test_atomic_roundtrip_and_private_permissions(self):
        self.backend.snapshot.return_value = "hello\x1b[K"
        meta = self.store.save(self.row, force=True)
        text, loaded = self.store.load(self.row["id"])
        self.assertEqual(text, "hello\x1b[K")
        self.assertEqual(loaded["payload_sha256"], meta["payload_sha256"])
        path = os.path.join(self.store.root, meta["payload_ref"])
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.store.root).st_mode & 0o777, 0o700)

    def test_corrupt_snapshot_is_rejected(self):
        self.backend.snapshot.return_value = "safe"
        meta = self.store.save(self.row, force=True)
        with open(os.path.join(self.store.root, meta["payload_ref"]), "wb") as fh:
            fh.write(b"tampered")
        self.assertIsNone(self.store.load(self.row["id"]))

    def test_cleanup_removes_payload_and_metadata(self):
        self.backend.snapshot.return_value = "safe"
        self.store.save(self.row, force=True)
        self.store.cleanup_terminal(self.row["id"])
        self.assertIsNone(self.reg.latest_snapshot(self.row["id"]))
        self.assertFalse(os.path.exists(os.path.join(self.store.root, self.row["id"])))
    def test_stale_save_after_cleanup_does_not_recreate_metadata(self):
        self.backend.snapshot.return_value = "safe"
        self.store.save(self.row, force=True)
        self.store.cleanup_terminal(self.row["id"])
        self.reg.update(self.row["id"], archived_at=100)
        self.store.save(self.row, force=True)
        self.assertIsNone(self.reg.latest_snapshot(self.row["id"]))
        self.assertFalse(os.path.exists(os.path.join(self.store.root, self.row["id"])))

    def test_separate_stores_serialize_save_and_prune(self):
        import threading
        other = SnapshotStore(self.reg, self.backend, root=self.store.root, enabled=True)
        self.backend.snapshot.side_effect = lambda *args, **kwargs: "x" * 1000
        errors = []

        def run(store):
            try:
                for _ in range(5):
                    meta = store.save(self.row, force=True)
                    if meta:
                        self.assertIsNotNone(store.load(self.row["id"], meta))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(s,)) for s in (self.store, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        text, _ = self.store.load(self.row["id"])
        self.assertIsNotNone(text)


if __name__ == "__main__":
    unittest.main()
