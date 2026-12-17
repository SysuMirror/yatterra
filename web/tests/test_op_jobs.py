"""op_jobs buffers a step per event and replays it over SSE.

No cluster, no groups file: the tests drive the Job buffer directly and via a
trivial worker so the frame shape (start / step / result / failed, `id:` lines)
stays stable for the SPA dialog.
"""
import json
import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import op_jobs  # noqa: E402


def _frames(stream):
    """Split a raw SSE generator into (id, data-dict) pairs, skipping comments."""
    out = []
    for chunk in stream:
        if chunk.startswith(":") or not chunk.strip():
            continue
        idx = None
        data = None
        for line in chunk.rstrip("\n").split("\n"):
            if line.startswith("id:"):
                idx = int(line[3:].strip())
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        out.append((idx, data))
    return out


class BufferShape(unittest.TestCase):
    def test_start_replays_and_reports_result(self):
        job = op_jobs.start(
            "restart", "alpha",
            lambda j: (j.append({"type": "step", "key": "rollout",
                                 "label": "触发重启", "status": "done", "pct": 40})
                       or {"name": "alpha", "kind": "restart"}),
            username="u1", node="wz8")
        # worker runs in a background thread — spin the stream until it ends
        got = _frames(op_jobs.sse(job.id))
        types = [d.get("type") for _i, d in got]
        self.assertEqual(types[0], "start")
        self.assertIn("step", types)
        self.assertEqual(types[-1], "result")
        self.assertEqual(got[-1][1]["name"], "alpha")
        snap = op_jobs.snapshot(job.id)
        self.assertTrue(snap["done"])
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["kind"], "restart")

    def test_worker_exception_surfaces_as_failed(self):
        def boom(job):
            raise RuntimeError("删除失败")
        job = op_jobs.start("delete", "alpha", boom, username="u1")
        got = _frames(op_jobs.sse(job.id))
        self.assertEqual(got[-1][1]["type"], "failed")
        self.assertIn("删除失败", got[-1][1]["error"])
        snap = op_jobs.snapshot(job.id)
        self.assertTrue(snap["done"])
        self.assertFalse(snap["ok"])

    def test_snapshot_unknown_job_is_none(self):
        self.assertIsNone(op_jobs.snapshot("nope"))

    def test_stream_from_offset_replays_only_the_tail(self):
        job = op_jobs.start("delete", "alpha", lambda j: ({"name": "alpha"}), username="u")
        # wait for the buffer to settle (the daemon worker finishes fast)
        deadline = time.time() + 2
        while time.time() < deadline and not job.done:
            time.sleep(0.01)
        tail = _frames(op_jobs.sse(job.id, after=0))  # id 0 == from start incl. "start"
        self.assertEqual(tail[0][1]["type"], "start")


class EntrypointGating(unittest.TestCase):
    def test_start_delete_rejects_unknown_group(self):
        with patch.object(op_jobs, "_precheck", side_effect=ValueError("组 nope 不存在")):
            with self.assertRaises(ValueError):
                op_jobs.start_delete("nope")

    def test_delete_and_restart_call_the_right_modules(self):
        calls = []

        def fake_remove(name, progress=None):
            calls.append(("remove", name))
            progress({"key": "done", "label": "删除完成", "status": "done", "pct": 100})

        def fake_restart(name, progress=None):
            calls.append(("restart", name))
            return {"ok": True}

        gmod = MagicMock()
        gmod.remove_group = fake_remove
        gmod.load_state = lambda: {"groups": {"alpha": {"name": "alpha", "node": "wz8"}}}
        lmod = MagicMock()
        lmod.restart_group = fake_restart
        with patch.dict(sys.modules, {"groups": gmod, "lifecycle": lmod}):
            dj = op_jobs.start_delete("alpha")
            rj = op_jobs.start_restart("alpha")
            deadline = time.time() + 2
            while time.time() < deadline and not (dj.done and rj.done):
                time.sleep(0.01)
        self.assertIn(("remove", "alpha"), calls)
        self.assertIn(("restart", "alpha"), calls)
        self.assertTrue(dj.ok)
        self.assertTrue(rj.ok)


if __name__ == "__main__":
    unittest.main()
