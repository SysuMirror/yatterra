#!/usr/bin/env python3
"""Narrow, audited maintenance execution with functional verification.

No model-generated shell is accepted. Effects are executed only through the
existing approval/agent path or explicit kubectl operations on resolved group
resources. Restart recovery never blindly replays an interrupted change.
"""
import json
import time
import urllib.request

import agent_conf
import approvals
import audit
import groups
from maintenance_policy import authorize, validate_plan
from maintenance_actions import ActionError, load_patch, patch_service, rollback_deployment


class ExecutionError(RuntimeError):
    pass


def _group(name):
    group = groups.load_state().get("groups", {}).get(name)
    if not group:
        raise ExecutionError(f"unknown group: {name}")
    return group


def _precheck(action, incident):
    target = action["target"]
    if action["op"].startswith("harness."):
        if target != action.get("harness", {}).get("name"):
            raise ExecutionError("harness target/name mismatch")
        return
    if action["op"] == "supervisor.restart":
        if action.get("group") != incident["resource"]:
            raise ExecutionError("supervisor group outside incident scope")
        return
    _group(target)
    if target != incident["resource"]:
        raise ExecutionError("action target outside incident scope")


def _execute(action, store):
    op, target = action["op"], action["target"]
    if op == "patch.apply":
        service, record = load_patch(action["artifact_id"])
        if record["path"] != action["verify"]["path"] or record["base_hash"] != action["verify"]["base"] or record["new_hash"] != action["verify"]["new_hash"]:
            raise ExecutionError("artifact does not match verification metadata")
        service.apply(action["artifact_id"], expected_hash=record["base_hash"])
        return {"changed": True, "artifact_id": action["artifact_id"]}
    if op == "deploy.rollback":
        rollback_deployment(target, action["deploy_id"])
        return {"changed": True, "deploy_id": action["deploy_id"]}
    if op in ("pod.restart", "pod.recreate"):
        kpod = groups.resolve_pod_name(target)
        if not kpod:
            raise ExecutionError("group pod is not resolvable")
        # Kubernetes restart semantics: delete the failed pod and let the
        # Deployment recreate it. A live pod is never deleted by pod.restart.
        if op == "pod.recreate":
            groups.kubectl("delete", "pod", kpod, "--wait=false", timeout=30)
        else:
            r = groups.kubectl("get", "pod", kpod, "-o", "jsonpath={.status.phase}", check=False, timeout=15)
            if r.returncode != 0:
                raise ExecutionError("pod lookup failed")
            if r.stdout.strip() not in ("Failed", "Unknown"):
                return {"changed": False, "reason": "pod is not failed; no destructive restart"}
            groups.kubectl("delete", "pod", kpod, "--wait=false", timeout=30)
        return {"changed": True, "pod": kpod}
    if op == "supervisor.restart":
        # Existing governance path: authorization, audit, and role/pod guards.
        service = action["target"]
        if not service or service != action.get("service"):
            raise ExecutionError("supervisor service must match target")
        ok, out = approvals.auto_execute(
            "run", {"command": f"supervisorctl restart {service}"}, "pod", pod=action["group"],
            user={"username": "maintenance", "role": "admin"},
            reason=f"autonomous maintenance: {action.get('reason', 'service recovery')}", origin="maintenance")
        if not ok:
            raise ExecutionError(str(out)[:500])
        return {"changed": True, "output": str(out)[:1000]}
    if op in ("harness.create", "harness.revise"):
        doc = action["harness"]
        if op == "harness.revise":
            base = action.get("base_revision")
            rows = [r for r in store.list_harnesses() if r["name"] == target and r["status"] == "active"]
            if not rows or (base is not None and rows[0]["revision"] != int(base)):
                raise ExecutionError("active harness revision mismatch")
            if action.get("base_hash") and rows[0]["content_hash"] != action["base_hash"]:
                raise ExecutionError("active harness hash mismatch")
            rev, digest = store.save_harness_revision(target, doc, base_revision=rows[0]["revision"], base_hash=rows[0]["content_hash"], status="active", activate=True)
        else:
            if any(r["name"] == target for r in store.list_harnesses()):
                raise ExecutionError("harness already exists")
            rev, digest = store.save_harness_revision(target, doc, status="active", activate=True)
        agent_conf.save_harness(target, doc)
        return {"changed": True, "revision": rev, "hash": digest}
    if op == "harness.retire":
        if any(r["status"] == "running" for r in store._conn().execute("SELECT status FROM maintenance_runs WHERE request LIKE ?", (f'%{target}%',))):
            raise ExecutionError("harness has run references")
        store.retire_harness(target)
        agent_conf.delete_harness(target)
        return {"changed": True}
    if op == "health.verify":
        return {"changed": False}
    raise ExecutionError("unsupported operation")


def verify(action):
    spec = action["verify"]
    kind = spec["kind"]
    if kind == "file.hash":
        try:
            service = patch_service()
            result = service.verify_artifact(action["artifact_id"], spec["new_hash"])
            return bool(result["ok"]), f"file hash {result['actual_hash']}"
        except ActionError as exc:
            return False, str(exc)
    if kind == "http":
        # Only loopback/private service checks: planner cannot make the host
        # probe arbitrary public URLs or cloud metadata endpoints.
        from urllib.parse import urlparse
        import ipaddress
        import socket
        host = urlparse(spec["url"]).hostname
        if not host:
            return False, "missing host"
        try:
            addr = ipaddress.ip_address(socket.gethostbyname(host))
        except ValueError:
            return False, "verification host is not an IP literal"
        if not (addr.is_loopback or addr.is_private):
            return False, "verification URL must be private/loopback"
        try:
            with urllib.request.urlopen(spec["url"], timeout=10) as response:
                return response.status == int(spec.get("expect", 200)), f"HTTP {response.status}"
        except Exception as exc:
            return False, str(exc)[:300]
    if kind == "ready":
        target = spec.get("target")
        _group(target)
        kpod = groups.resolve_pod_name(target)
        if not kpod:
            return False, "pod missing"
        r = groups.kubectl("get", "pod", kpod, "-o", "jsonpath={.status.phase}", check=False, timeout=15)
        return r.returncode == 0 and r.stdout.strip() == "Running", r.stdout.strip() or r.stderr.strip()[:200]
    if kind == "quiet":
        # A stable process snapshot is stronger than a successful command exit.
        target = spec.get("target")
        if target != action["target"]:
            return False, "verification target outside scope"
        before = groups.kubectl("exec", groups.resolve_pod_name(target), "--", "ps", "-eo", "comm=", check=False, timeout=15)
        if before.returncode:
            return False, "process snapshot failed"
        time.sleep(min(120, max(5, int(spec.get("seconds", 60)))))
        after = groups.kubectl("exec", groups.resolve_pod_name(target), "--", "ps", "-eo", "comm=", check=False, timeout=15)
        return after.returncode == 0 and before.stdout == after.stdout, "process set stable" if after.returncode == 0 else "process snapshot failed"
    if kind == "harness":
        from maintenance_planner import validate_harness
        try:
            validate_harness(spec["harness"])
            return True, "harness schema/cycle validation passed"
        except Exception as exc:
            return False, str(exc)
    return False, "unknown verification"


def execute_plan(store, incident_id, plan):
    """Execute a deterministic plan; rollback effects are explicitly reported.

    Restart/pod changes cannot be undone safely by this layer. Their rollback
    is a readiness check plus human escalation, and failure opens a breaker.
    """
    incident = store.get_incident(incident_id)
    if not incident:
        raise ExecutionError("incident not found")
    plan = validate_plan(plan)
    # Prepared artifacts are re-read before reserving budget; other actions keep
    # the existing observe/authorization ordering.
    patch_actions = [a for a in plan["actions"] if a["op"] == "patch.apply"]
    for action in patch_actions:
        try:
            _, record = load_patch(action["artifact_id"])
        except ActionError as exc:
            return {"status": "failed", "error": str(exc), "code": exc.code,
                    "rollback": "not applied; no rollback needed", "effects": []}
        spec = action["verify"]
        if (record["path"] != spec["path"] or record["base_hash"] != spec["base"]
                or record["new_hash"] != spec["new_hash"]):
            raise ExecutionError("artifact does not match verification metadata")
    allowed, reason = authorize(plan, store, incident, store.control("mode", "observe"))
    if not allowed:
        return {"status": "blocked", "reason": reason}
    for action in plan["actions"]:
        _precheck(action, incident)
    if not store.claim(incident_id, expected_status=incident["status"]):
        return {"status": "blocked", "reason": "incident lease/version conflict"}
    rid = store.create_run(incident_id, "remediate", "executing", request=plan)
    if not store.start_run(rid):
        return {"status": "blocked", "reason": "run lease conflict"}
    current = store.get_incident(incident_id)
    if not store.update_incident(incident_id, current["version"], status="executing"):
        raise ExecutionError("incident changed before execution")
    effects, verifications = [], []
    applied_artifacts = []
    manual = False
    try:
        for action in plan["actions"]:
            if action["op"] == "health.verify":
                effects.append({"changed": False})
                continue
            result = _execute(action, store)
            audit.record("maintenance_action", detail=json.dumps({"op": action["op"], "target": action["target"], "incident": incident_id}, ensure_ascii=False), actor="maintenance", module="maintenance")
            effects.append(result)
            if action["op"] == "patch.apply":
                applied_artifacts.append(action["artifact_id"])
            if action["op"].startswith("harness."):
                continue
            store.set_cooldown(incident["resource"], 600, "post-change stabilization")
            time.sleep(3)
            ok, detail = verify(action)
            verifications.append({"op": action["op"], "ok": ok, "detail": detail})
            if not ok:
                raise ExecutionError(f"functional verification failed: {detail}")
        # Quiet/readiness probes settle before resolution.
        time.sleep(3)
        store.finish_run(rid, "succeeded", result={"effects": effects, "verifications": verifications})
        current = store.get_incident(incident_id)
        store.update_incident(incident_id, current["version"], status="resolved")
        store._conn().execute("UPDATE maintenance_incidents SET resolved_at=? WHERE id=?", (time.time(), incident_id))
        store._event(store._conn(), "incident_resolved", {"verifications": verifications}, incident_id=incident_id)
        return {"status": "resolved", "run_id": rid, "verifications": verifications}
    except Exception as exc:
        rollback_result = "not safely reversible; manual reconciliation required"
        for artifact_id in reversed(applied_artifacts):
            try:
                service = patch_service()
                service.rollback(artifact_id)
                rollback_result = f"artifact {artifact_id} rolled back"
            except Exception as rollback_exc:
                manual = True
                rollback_result = f"artifact {artifact_id} rollback failed: {rollback_exc}; manual reconciliation required"
                break
        store.finish_run(rid, "failed", error=str(exc)[:1000], result={"effects": effects, "verifications": verifications})
        current = store.get_incident(incident_id)
        store.update_incident(incident_id, current["version"], status="failed", diagnosis={"summary": plan["diagnosis"], "error": str(exc)[:1000]})
        store.set_cooldown(incident["resource"], 1800, "verification/execution failure")
        store.open_breaker(incident["resource"], 3600, str(exc)[:300])
        audit.record("maintenance_failed", detail=f"{incident_id}: {exc}"[:1000], actor="maintenance", module="maintenance")
        if manual:
            current = store.get_incident(incident_id)
            store.update_incident(incident_id, current["version"], status="failed", diagnosis={"summary": plan["diagnosis"], "error": str(exc)[:1000], "manual": True})
        return {"status": "failed", "run_id": rid, "error": str(exc), "rollback": rollback_result, "manual": manual, "effects": effects}
