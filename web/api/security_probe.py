"""安全巡检 · 定向排查 API — /api/security/probe

超级管理员填一个方向，平台 AI 真进指定 Pod 只读取证，给结论 + 可编辑/可执行的
处置方案，并支持继续对话修正。全部仅超级管理员可用；执行不走审批链路，但必过
Layer-0 硬拒绝闸并全程 audit（见 sec_probe_svc）。
"""
from flask import Blueprint, request, jsonify

import audit
import sec_probe_svc as svc

from api._auth import require_auth, current_username

security_probe_bp = Blueprint("api_security_probe", __name__,
                              url_prefix="/api/security/probe")


def _actor():
    return current_username() or "unknown"


def _err(msg, code=400, **extra):
    payload = {"error": msg}
    payload.update(extra)
    return jsonify(payload), code


def _handle(fn):
    try:
        return fn()
    except svc.NotFoundError as e:
        return _err(str(e), 404)
    except svc.ConflictError as e:
        return _err(str(e), 409)
    except svc.ServiceError as e:
        msg = str(e)
        code = 502 if ("LLM 调用失败" in msg or "模型输出" in msg) else 400
        return _err(msg, code)
    except ValueError as e:
        return _err(str(e), 400)


@security_probe_bp.route("", methods=["GET"])
@security_probe_bp.route("/", methods=["GET"])
@require_auth(min_role="super")
def probe_list():
    pod = (request.args.get("pod") or "").strip() or None
    try:
        limit = max(1, min(200, int(request.args.get("limit", 50))))
    except (TypeError, ValueError):
        limit = 50
    return jsonify({"probes": svc.list_probes(limit=limit, pod=pod)})


@security_probe_bp.route("", methods=["POST"])
@security_probe_bp.route("/", methods=["POST"])
@require_auth(min_role="super")
def probe_create():
    body = request.get_json(silent=True) or {}
    pod = str(body.get("pod") or "").strip()
    direction = str(body.get("direction") or "").strip()

    def do():
        probe = svc.create(pod, direction, actor=_actor())
        audit.record("sec_probe_create",
                     detail=f"probe={probe.get('id')} pod={pod}",
                     actor=_actor())
        return jsonify({"ok": True, "probe": probe}), 201
    return _handle(do)


@security_probe_bp.route("/<pid>", methods=["GET"])
@require_auth(min_role="super")
def probe_get(pid):
    return _handle(lambda: jsonify(svc.get(pid)))


@security_probe_bp.route("/<pid>", methods=["DELETE"])
@require_auth(min_role="super")
def probe_delete(pid):
    def do():
        svc.delete(pid)
        audit.record("sec_probe_delete", detail=f"probe={pid}", actor=_actor())
        return jsonify({"ok": True})
    return _handle(do)


@security_probe_bp.route("/<pid>/stop", methods=["POST"])
@require_auth(min_role="super")
def probe_stop(pid):
    return _handle(lambda: jsonify({"ok": True, "investigation": svc.stop(pid)}))


@security_probe_bp.route("/<pid>/rerun", methods=["POST"])
@require_auth(min_role="super")
def probe_rerun(pid):
    def do():
        probe = svc.rerun(pid, actor=_actor())
        audit.record("sec_probe_rerun",
                     detail=f"src={pid} new={probe.get('id')}", actor=_actor())
        return jsonify({"ok": True, "probe": probe}), 202
    return _handle(do)


@security_probe_bp.route("/<pid>/chat", methods=["POST"])
@require_auth(min_role="super")
def probe_chat(pid):
    body = request.get_json(silent=True) or {}
    message = str(body.get("message") or "").strip()

    def do():
        out = svc.chat(pid, message, actor=_actor())
        audit.record("sec_probe_chat",
                     detail=f"probe={pid} len={len(message)}", actor=_actor())
        return jsonify({"ok": True, **out})
    return _handle(do)


@security_probe_bp.route("/<pid>/chat/<int:mid>/apply", methods=["POST"])
@require_auth(min_role="super")
def probe_chat_apply(pid, mid):
    def do():
        out = svc.apply_chat_plan(pid, mid, actor=_actor())
        audit.record("sec_probe_chat_apply",
                     detail=f"probe={pid} msg={mid}", actor=_actor())
        return jsonify(out)
    return _handle(do)


@security_probe_bp.route("/<pid>/chat/<int:mid>/dismiss", methods=["POST"])
@require_auth(min_role="super")
def probe_chat_dismiss(pid, mid):
    return _handle(lambda: jsonify(svc.dismiss_chat_plan(pid, mid)))


@security_probe_bp.route("/<pid>/plan", methods=["POST"])
@require_auth(min_role="super")
def probe_save_plan(pid):
    body = request.get_json(silent=True) or {}
    steps = body.get("steps")
    if steps is None:
        steps = body.get("plan")
    plan_md = body.get("plan_md")

    def do():
        out = svc.save_plan(pid, steps, plan_md=plan_md, actor=_actor())
        return jsonify({"ok": True, **out})
    return _handle(do)


@security_probe_bp.route("/<pid>/steps/<int:idx>/execute", methods=["POST"])
@require_auth(min_role="super")
def probe_execute_step(pid, idx):
    def do():
        execution = svc.execute_step(pid, idx, actor=_actor())
        return jsonify({"ok": True, "execution": execution})
    return _handle(do)


@security_probe_bp.route("/<pid>/steps/execute", methods=["POST"])
@require_auth(min_role="super")
def probe_execute_all(pid):
    body = request.get_json(silent=True) or {}
    try:
        from_idx = int(body.get("from_idx", 0))
    except (TypeError, ValueError):
        from_idx = 0

    def do():
        out = svc.execute_all(pid, actor=_actor(), from_idx=from_idx)
        audit.record("sec_probe_execute_all",
                     detail=f"probe={pid} from={from_idx} queued={out.get('queued')}",
                     actor=_actor())
        return jsonify(out), 202
    return _handle(do)
