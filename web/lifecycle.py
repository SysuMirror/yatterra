#!/usr/bin/env python3
"""Group lifecycle ops via kubectl in the group namespace.

Every public function is defensive: any exception is caught and returned as an
error-bearing default value. Nothing here ever raises.
"""
import json
import subprocess

import kvcache

import siteconf

NS = siteconf.GROUP_NS
KUBECTL = "kubectl"
_DEFAULT_TIMEOUT = 30


def _run(args, timeout=_DEFAULT_TIMEOUT):
    """Run kubectl -n NS <args>. Returns (rc, stdout, stderr). Never raises."""
    try:
        cmd = [KUBECTL, "-n", NS] + list(args)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except Exception as e:
        return 99, "", str(e)


def _deploy(name):
    return f"group-{name}"


def _intent(name, stopped):
    """Persist lifecycle intent without coupling imports at module load."""
    try:
        import pwa_alerts
        pwa_alerts.set_intent(name, stopped)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("failed to persist lifecycle intent for %s", name)


def start_group(name):
    """Scale deployment/group-{name} to 1. Returns dict {ok, msg, error}."""
    try:
        rc, out, err = _run(["scale", f"deployment/{_deploy(name)}", "--replicas=1"])
        if rc != 0:
            return {"ok": False, "msg": "", "error": err.strip() or f"scale failed rc={rc}"}
        kvcache.delete(f"lifecycle:{name}")
        kvcache.delete("pod:statuses")
        kvcache.delete("pod:names")
        _intent(name, False)
        return {"ok": True, "msg": f"已启动 {name}", "error": ""}
    except Exception as e:
        return {"ok": False, "msg": "", "error": str(e)}


def _snapshot_terminals(name):
    """Capture best-effort screens and bounded Claude metadata before stop."""
    import threading
    import time
    try:
        import app
        rows = [row for row in app.terminal_registry_store.active() if row["pod"] == name]
    except Exception:
        import logging
        logging.getLogger(__name__).warning("terminal pre-stop lookup failed for %s", name, exc_info=True)
        return

    def screens():
        try:
            for row in rows:
                app.terminal_snapshot_store.save(row, force=True)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("terminal pre-stop snapshot failed for %s", name, exc_info=True)

    threading.Thread(target=screens, name="terminal-prestop-" + name, daemon=True).start()

    # State is tiny and must be durable before the Pod disappears. Never hold a
    # restore lock; stop after the whole-group budget even on a stuck transport.
    try:
        import claude_session_state
        if not claude_session_state.enabled():
            return
        import os
        import terminal_recovery as recovery
        budget = max(0.0, min(30.0, float(os.environ.get("YATTERRA_TERMINAL_CLAUDE_PRESTART_BUDGET", "10"))))
        deadline = time.monotonic() + budget
        # One query decides which terminals are worth a probe, so a group full
        # of plain shells does not burn the budget on execs.
        states = app.terminal_registry_store.claude_states()
        now = time.time()
        for row in rows:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            current = app.terminal_registry_store.get(row["id"])
            if current["archived_at"] or not recovery.should_capture_claude(current, states, now):
                continue
            captured = app.tmux_backend.read_claude_state(
                current["pod"], current, timeout=min(3.0, remaining))
            if captured and captured.get("pod_uid") == current["pod_uid"]:
                app.terminal_registry_store.put_claude_state(current["id"], captured)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("terminal pre-stop Claude capture failed for %s", name, exc_info=True)


def stop_group(name):
    """Scale deployment/group-{name} to 0. Returns dict {ok, msg, error}."""
    _snapshot_terminals(name)
    try:
        rc, out, err = _run(["scale", f"deployment/{_deploy(name)}", "--replicas=0"])
        if rc != 0:
            return {"ok": False, "msg": "", "error": err.strip() or f"scale failed rc={rc}"}
        kvcache.delete(f"lifecycle:{name}")
        kvcache.delete("pod:statuses")
        kvcache.delete("pod:names")
        _intent(name, True)
        return {"ok": True, "msg": f"已停止 {name}", "error": ""}
    except Exception as e:
        return {"ok": False, "msg": "", "error": str(e)}


def _wait_ready(name, rep=None, timeout=150):
    """Poll until the group's pod is Ready again after a restart.

    Emits sub-progress via ``rep``. Returns True when Ready, False on timeout
    (the restart itself already succeeded; a slow boot is not a failure).
    """
    import time
    import groups
    t0 = time.time()
    while True:
        n, phase, ready, detail = groups._group_pods(name)
        elapsed = int(time.time() - t0)
        if n > 0 and ready:
            if rep:
                rep("ready", "新 Pod 已就绪", "done", pct=88, detail=phase or "")
            return True
        if elapsed >= timeout:
            if rep:
                rep("ready", "等待新 Pod 就绪", "error", pct=85,
                    detail="超时，Pod 仍在启动，请稍后在 Pod 页确认")
            return False
        if rep:
            rep("ready", "等待新 Pod 就绪", "running", pct=min(85, 45 + elapsed),
                detail=detail or phase or "")
        time.sleep(2)


def restart_group(name, progress=None):
    """kubectl rollout restart deployment/group-{name}. Returns dict.

    When ``progress`` is given, emits a step per phase (terminal snapshot →
    rollout → wait-for-Ready) so a UI can show the whole restart.
    """
    def _rep(key, label, status="running", node=None, pct=None, detail=""):
        if progress is None:
            return
        try:
            progress({"key": key, "label": label, "status": status,
                      "node": node, "pct": pct, "detail": detail})
        except Exception:
            pass

    _rep("snapshot", "保存终端会话", "running", pct=8)
    _snapshot_terminals(name)
    _rep("snapshot", "终端会话已保存", "done", pct=20)
    try:
        rc, out, err = _run(["rollout", "restart", f"deployment/{_deploy(name)}"])
        if rc != 0:
            _rep("rollout", "触发重启", "error", detail=(err.strip() or f"rollout failed rc={rc}"))
            return {"ok": False, "msg": "", "error": err.strip() or f"rollout failed rc={rc}"}
        _rep("rollout", "已触发重启", "done", pct=40)
        kvcache.delete(f"lifecycle:{name}")
        kvcache.delete(f"events:{name}")
        kvcache.delete("pod:statuses")
        kvcache.delete("pod:names")
        _intent(name, False)
        _wait_ready(name, _rep)
        _rep("done", "重启完成", "done", pct=100)
        return {"ok": True, "msg": f"已重启 {name}", "error": ""}
    except Exception as e:
        _rep("done", "重启失败", "error", detail=str(e))
        return {"ok": False, "msg": "", "error": str(e)}


def group_logs(name, lines=300):
    """kubectl logs --tail for the group pod. Returns dict {ok, logs, error}."""
    try:
        n = int(lines)
        if n <= 0:
            n = 300
    except Exception:
        n = 300
    try:
        rc, out, err = _run(
            ["logs", f"deployment/{_deploy(name)}", "--tail", str(n), "--timestamps"],
            timeout=40,
        )
        if rc != 0:
            return {"ok": False, "logs": "", "error": err.strip() or f"logs failed rc={rc}"}
        return {"ok": True, "logs": out, "error": ""}
    except Exception as e:
        return {"ok": False, "logs": "", "error": str(e)}


def _group_events_raw(name):
    """Raw kubectl get events for a group. Returns list[dict]."""
    empty = []
    rc, out, err = _run(
        ["get", "events", "--field-selector",
         f"involvedObject.name={_deploy(name)}",
         "-o", "json"],
    )
    if rc != 0:
        # fall back: try without field selector filter (broader)
        rc, out, err = _run(["get", "events", "-o", "json"])
        if rc != 0:
            return empty
    try:
        data = json.loads(out)
    except Exception:
        return empty
    items = data.get("items", []) if isinstance(data, dict) else []
    results = []
    dep = _deploy(name)
    for it in items:
        try:
            involved = it.get("involvedObject", {}) or {}
            iname = involved.get("name", "")
            # keep events for the deployment or its pods (group-{name}-xxxx)
            if dep not in iname:
                continue
            results.append({
                "type": it.get("type", "") or "",
                "reason": it.get("reason", "") or "",
                "message": it.get("message", "") or "",
                "lastTimestamp": it.get("lastTimestamp", "") or "",
            })
        except Exception:
            continue
    # newest first
    try:
        results.sort(key=lambda x: x.get("lastTimestamp", ""), reverse=True)
    except Exception:
        pass
    return results


def group_events(name):
    """kubectl get events related to group, as list[dict] with
    type/reason/message/lastTimestamp. Cached in Redis for 30s. Never raises."""
    cached = kvcache.get(f"events:{name}")
    if cached is not None:
        return cached
    try:
        result = _group_events_raw(name)
        kvcache.set(f"events:{name}", result, ttl=30)
        return result
    except Exception:
        return []


def _group_state_raw(name):
    """Raw kubectl get deployment + pod phase. Returns dict."""
    default = {
        "ok": False,
        "name": name,
        "replicas": 0,
        "readyReplicas": 0,
        "phase": "Unknown",
        "age": "",
        "error": "",
    }
    rc, out, err = _run(["get", "deployment", _deploy(name), "-o", "json"])
    if rc != 0:
        d = dict(default)
        d["error"] = err.strip() or f"deployment not found rc={rc}"
        d["phase"] = "NotFound"
        return d
    try:
        data = json.loads(out)
    except Exception as e:
        d = dict(default)
        d["error"] = f"json parse: {e}"
        return d
    spec_rep = 0
    ready_rep = 0
    created = ""
    try:
        spec_rep = int((data.get("spec", {}) or {}).get("replicas", 0) or 0)
    except Exception:
        spec_rep = 0
    try:
        ready_rep = int((data.get("status", {}) or {}).get("readyReplicas", 0) or 0)
    except Exception:
        ready_rep = 0
    try:
        created = (((data.get("metadata", {}) or {}).get("creationTimestamp")) or "")
    except Exception:
        created = ""

    # pod phase
    phase = "Unknown"
    try:
        prc, pout, perr = _run(
            ["get", "pod", "-l", f"app={_deploy(name)}",
             "-o", "jsonpath={.items[0].status.phase}"],
        )
        if prc == 0 and pout.strip():
            phase = pout.strip()
        elif prc == 0:
            phase = "NoPod"
    except Exception:
        phase = "Unknown"

    d = dict(default)
    d.update({
        "ok": True,
        "replicas": spec_rep,
        "readyReplicas": ready_rep,
        "phase": phase,
        "age": created,
        "error": "",
    })
    return d


def group_state(name, fresh=False):
    """kubectl get deployment -o json -> replicas/readyReplicas + pod phase + age.
    Cached in Redis for 10s. Returns dict. Never raises."""
    cached = None if fresh else kvcache.get(f"lifecycle:{name}")
    if cached is not None:
        return cached
    default = {
        "ok": False, "name": name, "replicas": 0,
        "readyReplicas": 0, "phase": "Unknown", "age": "", "error": "",
    }
    try:
        result = _group_state_raw(name)
        kvcache.set(f"lifecycle:{name}", result, ttl=10)
        return result
    except Exception as e:
        d = dict(default)
        d["error"] = str(e)
        return d


def group_lifecycle(name, log_lines=300):
    """Convenience aggregator returning everything the template needs in one
    dict: {state, logs, events}. Never raises."""
    try:
        return {
            "state": group_state(name),
            "logs": group_logs(name, log_lines),
            "events": group_events(name),
        }
    except Exception as e:
        return {
            "state": {"ok": False, "name": name, "replicas": 0, "readyReplicas": 0,
                      "phase": "Unknown", "age": "", "error": str(e)},
            "logs": {"ok": False, "logs": "", "error": str(e)},
            "events": [],
        }
