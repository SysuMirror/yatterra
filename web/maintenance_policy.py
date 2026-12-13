#!/usr/bin/env python3
"""Deterministic action catalog and authorization for maintenance plans."""
import hashlib
import json
import re
from urllib.parse import urlsplit

# Code, not the model, defines the trust boundary. Unknown operations fail closed.
CATALOG = {
    "pod.restart": {"changes": 0, "restarts": 1, "risk": "low"},
    "pod.recreate": {"changes": 1, "restarts": 1, "risk": "medium"},
    "supervisor.restart": {"changes": 0, "restarts": 1, "risk": "medium"},
    "health.verify": {"changes": 0, "restarts": 0, "risk": "low"},
    "harness.create": {"changes": 1, "restarts": 0, "risk": "low"},
    "harness.revise": {"changes": 1, "restarts": 0, "risk": "medium"},
    "harness.retire": {"changes": 1, "restarts": 0, "risk": "low"},
    "patch.apply": {"changes": 1, "restarts": 0, "risk": "medium"},
    "deploy.rollback": {"changes": 1, "restarts": 1, "risk": "medium"},
}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MAX_PLAN_BYTES = 128 * 1024
SUPERVISOR_SERVICES = frozenset({"supervisord", "gunicorn", "nginx", "redis-server", "postgresql", "ssemarket", "yatterra", "flask"})
_TOP_KEYS = frozenset({"diagnosis", "actions", "confidence", "read_only"})
_ACTION_KEYS = frozenset({"op", "target", "rollback", "verify", "harness", "service", "risk", "cost", "artifact_id", "deploy_id"})


def _private_literal_url(url):
    """Only literal loopback/private IPs; never resolve or follow redirects."""
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        raise PolicyError("invalid verification URL")
    try:
        u = urlsplit(url)
        host = u.hostname
        _ = u.port  # validate malformed/out-of-range ports
    except ValueError as exc:
        raise PolicyError("invalid verification URL") from exc
    if u.scheme not in ("http", "https") or not host or u.username is not None or u.password is not None:
        raise PolicyError("verification URL requires scheme and literal private host")
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise PolicyError("verification URL host must be an IP literal") from exc
    if not (ip.is_loopback or ip.is_private) or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        raise PolicyError("verification URL must use a private or loopback IP")
    return ip.is_loopback


def _validate_verification(verify, target, incident):
    kind = verify.get("kind")
    if kind == "http":
        _private_literal_url(verify.get("url", ""))
    elif kind in ("ready", "quiet"):
        if verify.get("target") != target:
            raise PolicyError("verification target must match action target")
        if kind == "quiet" and (type(verify.get("seconds")) is not int or not 1 <= verify["seconds"] <= 3600):
            raise PolicyError("invalid quiet verification duration")
    elif kind == "file.hash":
        path = verify.get("path")
        if not isinstance(path, str) or not path or "\0" in path or path.startswith("/") or ".." in path.replace("\\", "/").split("/"):
            raise PolicyError("invalid verification file path")
        if any(not isinstance(verify.get(k), str) or not re.fullmatch(r"[0-9a-f]{64}", verify[k]) for k in ("base", "new_hash")):
            raise PolicyError("file.hash requires base and new_hash sha256")
    elif kind == "harness":
        if verify.get("target") != target:
            raise PolicyError("verification target must match harness")



def _platform_resource(resource):
    """Managed groups may receive service-lifecycle maintenance, never code edits."""
    try:
        import groups
        return resource in groups.load_state().get("groups", {}) or resource.startswith("platform:")
    except Exception:
        return False


class PolicyError(ValueError):
    pass


def validate_plan(plan, harness_validator=None, incident=None):
    if not isinstance(plan, dict):
        raise PolicyError("plan must be an object")
    if len(json.dumps(plan, ensure_ascii=False).encode()) > MAX_PLAN_BYTES:
        raise PolicyError("plan too large")
    if set(plan) - _TOP_KEYS:
        raise PolicyError("unknown plan field")
    if plan.get("confidence", "medium") not in ("high", "medium", "low") or "read_only" in plan and type(plan["read_only"]) is not bool:
        raise PolicyError("invalid plan metadata")
    if not isinstance(plan.get("diagnosis"), str) or not plan["diagnosis"].strip():
        raise PolicyError("diagnosis required")
    actions = plan.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= 8:
        raise PolicyError("1..8 actions required")
    clean = []
    for action in actions:
        if not isinstance(action, dict):
            raise PolicyError("action must be an object")
        if set(action) - _ACTION_KEYS:
            raise PolicyError("unknown action field")
        op = action.get("op")
        if op not in CATALOG:
            raise PolicyError(f"unknown operation: {op}")
        target = action.get("target")
        if not isinstance(target, str) or not _NAME.fullmatch(target):
            raise PolicyError("invalid target")
        verify = action.get("verify")
        if not isinstance(verify, dict) or verify.get("kind") not in ("http", "ready", "quiet", "harness", "file.hash"):
            raise PolicyError("functional verification required")
        _validate_verification(verify, target, incident)
        if op == "patch.apply":
            if not isinstance(action.get("artifact_id"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", action["artifact_id"]):
                raise PolicyError("invalid artifact_id")
            if verify["kind"] != "file.hash":
                raise PolicyError("patch.apply requires file.hash verification")
        if op == "deploy.rollback":
            if not isinstance(action.get("deploy_id"), str) or not _NAME.fullmatch(action["deploy_id"]):
                raise PolicyError("invalid deploy_id")
            if verify["kind"] not in ("ready", "http", "file.hash"):
                raise PolicyError("deploy.rollback requires functional verification")
        if incident is not None and not _platform_resource(incident.get("resource")):
            raise PolicyError("incident is outside platform maintenance scope")
        if incident is not None and target != incident.get("resource"):
            raise PolicyError("action target must match incident resource")
        if op == "supervisor.restart":
            service = action.get("service")
            if not isinstance(service, str) or service not in SUPERVISOR_SERVICES:
                raise PolicyError("supervisor service is not whitelisted")
        item = dict(action)
        item.update(CATALOG[op])
        if item["risk"] == "medium" and not action.get("rollback"):
            raise PolicyError("medium risk action requires rollback")
        harness = action.get("harness")
        if op.startswith("harness."):
            if harness.get("name") != target:
                raise PolicyError("harness name must match action target")
            if not isinstance(harness, dict) or not isinstance(harness.get("nodes"), list) or not isinstance(harness.get("edges"), list):
                raise PolicyError("harness definition required")
            if harness_validator:
                harness_validator(harness)
        clean.append(item)
    # Verification-only action is useful for recovery but not a remediation plan.
    if all(a["op"] == "health.verify" for a in clean) and not plan.get("read_only"):
        raise PolicyError("plan has no remediation")
    return {"diagnosis": plan["diagnosis"], "actions": clean, "confidence": plan.get("confidence", "medium"), **({"read_only": True} if plan.get("read_only") else {})}


def authorize(plan, store, incident, mode, actor_role="system"):
    """Reserve budgets only after all deterministic checks pass."""
    if mode == "observe":
        return False, "observe mode: no changes"
    if plan["actions"] and any(a["target"] != incident.get("resource") for a in plan["actions"]):
        return False, "action target outside incident scope"
    if any(a["op"] == "supervisor.restart" and a.get("service") not in SUPERVISOR_SERVICES for a in plan["actions"]):
        return False, "supervisor service is not whitelisted"
    if actor_role not in ("system", "admin", "super"):
        return False, "role not authorized"
    if incident.get("status") not in ("open", "planned", "failed"):
        return False, "incident is not actionable"
    ok, reason = store.guard(incident["resource"], incident["id"])
    if not ok:
        return False, reason
    if len(plan["actions"]) > int(store.control("budgets", {}) .get("max_actions_per_incident", 4)):
        return False, "incident action budget exhausted"
    cost = sum(float(a.get("cost", 0) or 0) for a in plan["actions"])
    # LLM cost is accounted by the planner; action reservations are bounded.
    cost = min(cost, 0.05)
    return store.reserve(incident["id"], runs=1, cost=cost,
                         changes=sum(a["changes"] for a in plan["actions"]),
                         restarts=sum(a["restarts"] for a in plan["actions"]))


def verify_artifact(path, expected_hash):
    with open(path, "rb") as f:
        actual = hashlib.sha256(f.read()).hexdigest()
    if actual != expected_hash:
        raise PolicyError("artifact base hash mismatch; refresh plan")
