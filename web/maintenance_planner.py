#!/usr/bin/env python3
"""Evidence-bounded LLM investigation and strict plan generation.

The model never gets a shell and its output is validated by maintenance_policy.
"""
import json
import re

ESTIMATED_LLM_COST = 0.02
MAX_EVIDENCE_BYTES = 16 * 1024

import llm
from maintenance_policy import PolicyError, validate_plan

SYSTEM = """你是 Yatterra 平台的自治运维规划器。你只能分析给定证据并输出一个 JSON 对象。
格式: {"diagnosis":"...", "confidence":"high|medium|low", "actions":[{"op":"...", "target":"...", "rollback":"...", "verify":{"kind":"http|ready|quiet|harness",...}}]}
允许的 op 只有: pod.restart, pod.recreate, supervisor.restart, health.verify, harness.create, harness.revise, harness.retire。
target 是 Pod/组/harness 名称，不是命令。不得输出 shell、路径、凭据或推测的证据。
优先最小可逆动作；每个变更必须给出功能性 verify。http verify 使用 kind=http,url=...,expect=200；
ready 使用 kind=ready,target=...；quiet 使用 kind=quiet,target=...,seconds=120。
harness 动作还需 harness={name,nodes,edges}，节点 {id,agent,goal}，边 {from,to}，不能有环。
没有足够证据时返回 read_only=true 且 actions 仅含 health.verify。只输出 JSON，不要 markdown。
actions 每项只允许 op,target,rollback,verify,harness,service,risk,cost,artifact_id,deploy_id 字段；
不要输出 usage、changes、restarts 等执行统计，它们由执行器填写。"""


def _normalize_plan(plan):
    """Discard execution-stat fields the model sometimes copies from evidence.

    These two keys are descriptive counters, never controls. Only strip them
    from the top level of actions; every other unknown field is still rejected
    by validate_plan so arbitrary model-supplied controls cannot pass.
    """
    if isinstance(plan, dict) and isinstance(plan.get("actions"), list):
        for action in plan["actions"]:
            if isinstance(action, dict):
                action.pop("changes", None)
                action.pop("restarts", None)
    return plan


SECRET = re.compile(r"(?i)(api[_-]?key|authorization|bearer|password|passwd|secret|token|private[_-]?key)\s*[:=]\s*[^\s,;]+")


def sanitize(value, depth=0):
    if depth > 6:
        return "[truncated]"
    if isinstance(value, dict):
        return {str(k)[:80]: ("[redacted]" if any(x in str(k).lower() for x in ("password", "secret", "token", "key", "authorization")) else sanitize(v, depth+1)) for k, v in list(value.items())[:80]}
    if isinstance(value, list):
        return [sanitize(v, depth+1) for v in value[:10]]
    if isinstance(value, str):
        return SECRET.sub(r"\1=[redacted]", value[:1000])
    return value


def validate_harness(doc):
    if not isinstance(doc.get("nodes"), list) or not 1 <= len(doc["nodes"]) <= 64:
        raise PolicyError("harness requires 1..64 nodes")
    if not isinstance(doc.get("edges"), list) or len(doc["edges"]) > 256:
        raise PolicyError("invalid harness edges")
    ids = set()
    for n in doc["nodes"]:
        if not isinstance(n, dict) or not isinstance(n.get("id"), str) or not n["id"] or n["id"] in ids:
            raise PolicyError("duplicate/invalid harness node id")
        if not isinstance(n.get("agent"), str) or not isinstance(n.get("goal"), str):
            raise PolicyError("harness node requires agent and goal")
        ids.add(n["id"])
    for e in doc["edges"]:
        if not isinstance(e, dict) or e.get("from") not in ids or e.get("to") not in ids:
            raise PolicyError("edge references unknown node")
    remaining = set(ids)
    while remaining:
        ready = {n["id"] for n in doc["nodes"] if n["id"] in remaining and not any(e.get("to") == n["id"] and e.get("from") in remaining for e in doc["edges"])}
        if not ready:
            raise PolicyError("harness contains a cycle")
        remaining -= ready


def parse_json(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise PolicyError(f"invalid planner JSON: {exc}") from exc


def _evidence(store, incident):
    detail = store.detail(incident["id"])
    rows = [dict(r) for r in store._conn().execute("SELECT category,outcome,action,score FROM maintenance_learning WHERE fingerprint=? ORDER BY created_at DESC LIMIT 3", (incident["fingerprint"],))]
    evidence = sanitize({"incident": detail["incident"], "observations": detail["observations"][-8:], "similar": rows})
    # Bound the complete serialized payload, including a large incident when
    # there are no observations to discard. Drop optional collections first,
    # then shrink the remaining incident fields without changing its shape.
    def size():
        return len(json.dumps(evidence, ensure_ascii=False).encode())

    while size() > MAX_EVIDENCE_BYTES and evidence["observations"]:
        evidence["observations"].pop(0)
    while size() > MAX_EVIDENCE_BYTES and evidence["similar"]:
        evidence["similar"].pop(0)
    while size() > MAX_EVIDENCE_BYTES:
        shrunk = False

        def shorten(value):
            nonlocal shrunk
            if isinstance(value, dict):
                return {k: shorten(v) for k, v in value.items()}
            if isinstance(value, list):
                return [shorten(v) for v in value]
            if isinstance(value, str) and len(value) > 32:
                shrunk = True
                return value[:max(16, len(value) // 2)]
            return value

        evidence["incident"] = shorten(evidence["incident"])
        if not shrunk:
            raise PolicyError("evidence exceeds payload budget")
    return evidence


def _escalate(store, incident_id, run_id, error):
    incident = store.get_incident(incident_id)
    if incident:
        store.update_incident(incident_id, incident["version"], status="failed", diagnosis={"summary": "planner requires human review", "confidence": "low", "error": error[:1000]})
    store.open_breaker(incident["resource"], 3600, "planner validation failed twice; human review required")


def investigate(store, incident_id, run_id=None):
    """Investigate with one error-only retry; never execute an invalid plan."""
    incident = store.get_incident(incident_id)
    if not incident:
        raise ValueError("incident not found")
    from maintenance_policy import _platform_resource
    if not _platform_resource(incident["resource"]):
        raise PolicyError("incident is outside platform maintenance scope")
    # Both possible model calls must be covered atomically before any access.
    ok, reason = store.reserve(incident_id, runs=2, cost=2 * ESTIMATED_LLM_COST)
    if not ok:
        raise PolicyError(reason)
    if run_id is None:
        run_id = store.create_run(incident_id, "investigate", "investigating")
    if not store.start_run(run_id):
        raise PolicyError("could not start investigation")
    messages = [{"role": "user", "content": json.dumps(_evidence(store, incident), ensure_ascii=False)}]
    try:
        error = None
        calls = 0
        for attempt in range(2):
            usage = {}
            try:
                # Append feedback before the retry: llm.chat receives the
                # current message list, not a later mutation of it.
                if error is not None:
                    messages.append({"role": "user", "content": "Your previous response failed strict validation: " + error + ". Return only a corrected JSON object."})
                calls += 1
                raw = llm.chat(messages, system=SYSTEM, max_tokens=3000, caller="maintenance")
                plan = _normalize_plan(parse_json(raw))
                plan = validate_plan(plan, validate_harness, incident=incident)
                # Public usage carries token counts, not dollars. Record the
                # estimate explicitly whenever a monetary usage is unavailable.
                actual = usage.get("cost") if isinstance(usage, dict) else None
                if type(actual) not in (int, float):
                    actual = None
                cost = ESTIMATED_LLM_COST
                result = dict(plan)
                result["usage"] = {"cost": cost, "estimated": actual is None, "tokens": usage}
                store.finish_run(run_id, "succeeded", result=result, cost=calls * ESTIMATED_LLM_COST)
                store.update_incident(incident_id, incident["version"], diagnosis={"summary": plan["diagnosis"], "confidence": plan["confidence"]}, plan=plan, status="planned")
                return run_id, plan
            except PolicyError as exc:
                error = str(exc)[:1000]
        _escalate(store, incident_id, run_id, error or "planner validation failed")
        store.finish_run(run_id, "failed", error=error, cost=calls * ESTIMATED_LLM_COST)
        raise PolicyError(error or "planner validation failed")
    except Exception as exc:
        if store.get_incident(incident_id).get("status") != "failed":
            store.finish_run(run_id, "failed", error=str(exc)[:1000], cost=calls * ESTIMATED_LLM_COST)
        raise


def request_investigation(store, incident_id):
    """Queue durable work for the single-writer daemon; never run in a request thread."""
    incident = store.get_incident(incident_id)
    if not incident:
        raise ValueError("incident not found")
    return store.create_run(incident_id, "investigate", "investigating")
