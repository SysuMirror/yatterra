#!/usr/bin/env python3
"""Pod operation jobs (delete / restart) that stream progress over SSE.

Deleting a group erases its disk tree on every node — tens of seconds to
minutes — and a restart only counts as done once the new pod is Ready.
Blocking the HTTP request for either gives the user a spinner and, worse, a
20s client timeout while the server keeps working. Run the op in a worker
thread and buffer one event per step; any SSE subscriber replays the buffer
then follows live (resumable via Last-Event-ID), same shape as
``rename_jobs`` / ``migrate_jobs``.
"""
import json
import threading
import time
import uuid

import nodes


class Job:
    def __init__(self, jid, kind, name, node, username):
        self.id = jid
        self.kind = kind              # "delete" | "restart"
        self.name = name
        self.node = node or ""
        self.username = username or ""
        self.t0 = time.time()
        self.events = []
        self.cond = threading.Condition()
        self.done = False
        self.ok = None                # None=running, True=ok, False=failed
        self.error = ""
        self.result = None

    def append(self, ev):
        with self.cond:
            self.events.append(ev)
            self.cond.notify_all()

    def finish(self, ok, error="", result=None):
        with self.cond:
            self.ok = ok
            self.error = error
            self.result = result
            self.done = True
            self.cond.notify_all()


JOBS = {}
_LOCK = threading.Lock()
MAX_JOBS = 50


def _evict():
    """Drop the oldest finished job once we exceed the cap."""
    with _LOCK:
        while len(JOBS) > MAX_JOBS:
            victim = next((k for k, j in JOBS.items() if j.done), None)
            if victim is None:
                break
            JOBS.pop(victim, None)


def start(kind, name, worker, username=None, node=""):
    """Create a Job and run ``worker(job)`` in a background thread.

    ``worker`` appends step events via ``job.append`` and returns the result
    payload (or raises). Returns the Job immediately.
    """
    jid = uuid.uuid4().hex[:12]
    job = Job(jid, kind, name, node, username)
    with _LOCK:
        JOBS[jid] = job
    _evict()

    job.append({"type": "start", "kind": kind, "name": name, "node": node or ""})

    def run():
        try:
            result = worker(job) or {}
            job.append(dict(result, type="result"))
            job.finish(True, result=result)
        except Exception as e:
            job.append({"type": "failed", "error": str(e)})
            job.finish(False, error=str(e))

    threading.Thread(target=run, daemon=True).start()
    return job


def _node_for(name):
    import groups
    g = groups.load_state()["groups"].get(name) or {}
    return nodes.node_for(g) or ""


def _precheck(name):
    import groups
    if name not in groups.load_state()["groups"]:
        raise ValueError(f"组 {name} 不存在")


def start_delete(name, username=None):
    """Background group delete. Returns the Job (raises ValueError if absent)."""
    _precheck(name)

    def worker(job):
        import groups
        groups.remove_group(name, progress=lambda ev: job.append(dict(ev, type="step")))
        return {"name": name, "kind": "delete"}

    return start("delete", name, worker, username=username, node=_node_for(name))


def start_restart(name, username=None):
    """Background group restart. Returns the Job (raises ValueError if absent)."""
    _precheck(name)

    def worker(job):
        import lifecycle
        res = lifecycle.restart_group(name, progress=lambda ev: job.append(dict(ev, type="step")))
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "重启失败")
        return {"name": name, "kind": "restart"}

    return start("restart", name, worker, username=username, node=_node_for(name))


def get(jid):
    with _LOCK:
        return JOBS.get(jid)


def snapshot(jid):
    job = get(jid)
    if not job:
        return None
    return {"id": job.id, "kind": job.kind, "name": job.name, "node": job.node,
            "done": job.done, "ok": job.ok, "error": job.error,
            "events": list(job.events)}


def stream_events(jid, after=0):
    """Yield (index, event) after ``after``, or None on a keepalive tick.
    Stops once the job is done and its buffer has been drained."""
    job = get(jid)
    if not job:
        return
    i = after
    while True:
        with job.cond:
            n = len(job.events)
            if n > i:
                batch = [(i + k, job.events[i + k]) for k in range(n - i)]
                i = n
            else:
                batch = None
                if not job.done:
                    job.cond.wait(timeout=10)
                if job.done and len(job.events) <= i:
                    return
        if batch:
            for idx, ev in batch:
                yield idx, ev
        else:
            yield None


def sse(jid, after=0):
    """Yield ready-to-write SSE frames for the op stream."""
    yield ": open\n\n"
    for item in stream_events(jid, after):
        if item is None:
            yield ": ping\n\n"
            continue
        idx, ev = item
        yield f"id: {idx}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
