#!/usr/bin/env python3
"""Move-node jobs: run a pod migration in the background and stream progress.

Copying home across machines can take many minutes. The HTTP client gives up
at 20s, so a synchronous migrate leaves the user with a timeout while the
server is still copying. This buffer matches rename_jobs.
"""
import json
import threading
import time
import uuid

import groups
import nodes


class Job:
    def __init__(self, jid, name, node, username):
        self.id = jid
        self.name = name
        self.node = node
        self.username = username or ""
        self.t0 = time.time()
        self.events = []
        self.cond = threading.Condition()
        self.done = False
        self.ok = None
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
    with _LOCK:
        while len(JOBS) > MAX_JOBS:
            victim = next((k for k, j in JOBS.items() if j.done), None)
            if victim is None:
                break
            JOBS.pop(victim, None)


def precheck(name, new_node):
    """Raise ValueError before a worker starts. Returns (old_node, new_node)."""
    state = groups.load_state()
    g = state["groups"].get(name)
    if not g:
        raise ValueError(f"组 {name} 不存在")
    old_node, new_node = groups._check_move_target(g, new_node)
    with _LOCK:
        for job in JOBS.values():
            if job.name == name and not job.done:
                raise RuntimeError(f"{name} 正在换节点，请等当前这次结束")
    busy = groups.operation(name)
    if busy:
        raise RuntimeError(f"{name} 正在{busy}，请等它结束再换节点")
    return old_node, new_node


def start(name, new_node, exclude_weights=True, username=None):
    """Validate, then migrate in a background thread. Returns the Job."""
    _old, new_node = precheck(name, new_node)
    jid = uuid.uuid4().hex[:12]
    job = Job(jid, name, new_node, username)
    with _LOCK:
        for other in JOBS.values():
            if other.name == name and not other.done:
                raise RuntimeError(f"{name} 正在换节点，请等当前这次结束")
        JOBS[jid] = job
    _evict()
    src = nodes.node_for(groups.load_state()["groups"].get(name) or {}) or ""
    job.append({"type": "start", "name": name, "node": new_node, "from": src})

    def worker():
        try:
            g = groups.migrate_group(
                name, new_node, exclude_weights=bool(exclude_weights),
                progress=lambda ev: job.append(dict(ev, type="step")))
            result = {"name": g.get("node") or new_node, "node": g.get("node") or new_node,
                      "detail": "源目录还在，后台会再删" if g.get("source_cleanup") else ""}
            job.append(dict(result, type="result"))
            job.finish(True, result=result)
        except Exception as e:
            job.append({"type": "failed", "error": str(e)})
            job.finish(False, error=str(e))

    threading.Thread(target=worker, daemon=True).start()
    return job


def get(jid):
    with _LOCK:
        return JOBS.get(jid)


def snapshot(jid):
    job = get(jid)
    if not job:
        return None
    return {"id": job.id, "name": job.name, "node": job.node,
            "done": job.done, "ok": job.ok, "error": job.error,
            "events": list(job.events)}


def stream_events(jid, after=0):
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
    yield ": open\n\n"
    for item in stream_events(jid, after):
        if item is None:
            yield ": ping\n\n"
            continue
        idx, ev = item
        yield f"id: {idx}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
