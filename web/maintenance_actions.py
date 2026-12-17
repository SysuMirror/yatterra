"""Adapters for prepared patches and existing deployment rollback primitives.

The model may only name an artifact_id (or deployment id) and an incident
resource. Paths, contents and environment values are resolved by trusted code.
"""
import os
import re
import time

import deploys
import siteconf
from maintenance_patches import PatchError, PatchService, trusted_uids_from_env

ARTIFACT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SENSITIVE = re.compile(r"(^|[._-])(\.env|env|credentials?|secrets?|keys?|id_rsa|id_ed25519)([._-]|$)", re.I)


class ActionError(RuntimeError):
    def __init__(self, message, *, code="action_rejected"):
        super().__init__(message)
        self.code = code


def _default_patch_root():
    try:
        root = siteconf.default_install_web_path()
        if isinstance(root, str) and root:
            return root
    except Exception:
        pass
    return os.path.join(os.environ.get("YATTERRA_ROOT") or "/srv/yatterra", "web")


def patch_service():
    # Only an explicitly configured environment value may add roots. An empty
    # value means the single default root, never "all filesystem".
    configured = os.environ.get("YATTERRA_MAINTENANCE_PATCH_ROOT")
    if configured is None:
        configured = _default_patch_root()
    roots = [os.path.abspath(p) for p in configured.split(os.pathsep) if p]
    if not roots:
        raise ActionError("YATTERRA_MAINTENANCE_PATCH_ROOT must name an absolute root")
    # Keep prepare/apply/load on one configuration, including the same explicit
    # uid grants and artifact storage location.
    return PatchService(roots[0], allowed_roots=roots,
                        trusted_uids=trusted_uids_from_env())


def sensitive_path(path):
    parts = path.replace("\\", "/").split("/")
    return any(_SENSITIVE.search(p) or p.startswith(".env") for p in parts)


def load_patch(artifact_id):
    if not isinstance(artifact_id, str) or not ARTIFACT_ID.fullmatch(artifact_id):
        raise ActionError("invalid artifact_id", code="invalid_artifact")
    try:
        service = patch_service()
        record = service._load(artifact_id)
        if record.get("state") != "prepared":
            raise ActionError("artifact must exist and be prepared", code="artifact_not_prepared")
        if sensitive_path(record["path"]):
            raise ActionError("patch target is a credential or environment file", code="sensitive_target")
        result = service.verify_artifact(artifact_id, record["base_hash"])
        if not result["ok"]:
            raise ActionError("artifact base hash mismatch; refresh plan", code="stale_base_hash")
        return service, record
    except PatchError as exc:
        raise ActionError(str(exc), code="invalid_artifact") from exc


def deploy_environment(group, dep):
    """Resolve env exactly as deploys does; never expose it to the planner."""
    if not isinstance(dep, dict) or not dep.get("last_good_ref"):
        raise ActionError("deployment has no last_good_ref", code="no_last_good_ref")
    try:
        return deploys._build_env(group, dep, gpu=dep.get("gpu"))
    except Exception as exc:
        raise ActionError(f"deployment environment unavailable: {exc}", code="deploy_env_failed") from exc


def rollback_deployment(group, deploy_id):
    dep = deploys.get(group, deploy_id)
    if not dep:
        raise ActionError("deployment does not exist", code="deploy_not_found")
    env = deploy_environment(group, dep)
    ok, msg = deploys._rollback(group, dep, env)
    if not ok:
        raise ActionError(f"deployment rollback failed: {msg}", code="rollback_failed")
    if not deploys._health_probe(group, dep, env):
        raise ActionError("deployment rollback health verification failed", code="rollback_verification_failed")
    return True, msg


def verify_deployment(group, dep, env, timeout):
    deadline = time.monotonic() + timeout
    while True:
        if deploys._health_probe(group, dep, env):
            return True, "health probe passed"
        current = deploys.get(group, dep["id"]) or {}
        if str((current.get("report") or {}).get("state", "")).lower() == "ready":
            return True, "app reported ready"
        if time.monotonic() >= deadline:
            return False, "deployment health/ready timeout"
        time.sleep(0.2)
