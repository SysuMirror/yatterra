"""安全巡检 AI 工作台 API — /api/security/ai

给 静态安全检查 / 暴露与隔离 / Pod 巡逻与画像 三个面板提供 AI 评估、批量分析、
审阅数据与 AI 对话。全部仅超级管理员可用；AI 只写入本地建议，不改域状态；
应用对话建议时才调用既有动作接口并留痕。
"""
from flask import Blueprint, request, jsonify

import audit
import security_ai_svc as svc
import security_ai_store as store

from api._auth import require_auth, current_username

security_ai_bp = Blueprint("api_security_ai", __name__,
                           url_prefix="/api/security/ai")

_RUN_PARAM_KEYS = {
    "static": ("status", "severity", "scope", "category", "limit", "force"),
    "credential": ("state", "scope", "limit", "force"),
    "pod": ("pods", "limit", "force"),
}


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
    except store.ActiveRunError as e:
        return _err(str(e), 409, current=e.run)
    except svc.ServiceError as e:
        msg = str(e)
        code = 502 if ("LLM 调用失败" in msg or "模型输出" in msg) else 400
        return _err(msg, code)
    except ValueError as e:
        return _err(str(e), 400)


@security_ai_bp.route("/overview", methods=["GET"])
@require_auth(min_role="super")
def ai_overview():
    return jsonify(svc.overview())


@security_ai_bp.route("/runs", methods=["GET"])
@require_auth(min_role="super")
def ai_runs():
    module = (request.args.get("module") or "").strip() or None
    if module and module not in svc.MODULES:
        return _err("未知模块")
    try:
        limit = max(1, min(100, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        limit = 20
    return jsonify({"runs": store.list_runs(limit=limit, module=module)})


@security_ai_bp.route("/<module>/<path:item_id>/review", methods=["GET"])
@require_auth(min_role="super")
def ai_review(module, item_id):
    if module not in svc.MODULES:
        return _err("未知模块", 404)
    if module == "static":
        data = svc.static_review(item_id)
    elif module == "credential":
        data = svc.credential_review(item_id)
    else:
        data = svc.pod_review(item_id)
    if not data:
        return _err("对象不存在", 404)
    return jsonify(data)


@security_ai_bp.route("/<module>/<path:item_id>/analyze", methods=["POST"])
@require_auth(min_role="super")
def ai_analyze(module, item_id):
    if module not in svc.MODULES:
        return _err("未知模块", 404)
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force"))

    def do():
        ai = svc.analyze(module, item_id, force=force, actor=_actor())
        audit.record("security_ai_analyze",
                     detail=f"module={module} item={item_id} force={force}",
                     actor=_actor())
        return jsonify({"ok": True, "ai": ai})
    return _handle(do)


@security_ai_bp.route("/<module>/run", methods=["POST"])
@require_auth(min_role="super")
def ai_run(module):
    if module not in svc.MODULES:
        return _err("未知模块", 404)
    body = request.get_json(silent=True) or {}
    params = {}
    for k in _RUN_PARAM_KEYS[module]:
        if k in body:
            params[k] = body[k]
    if "limit" in params:
        try:
            params["limit"] = int(params["limit"])
        except (TypeError, ValueError):
            return _err("limit 必须是整数")
    if "force" in params:
        params["force"] = bool(params["force"])
    if module == "pod" and "pods" in params and not isinstance(params["pods"], list):
        return _err("pods 必须是数组")

    def do():
        run = svc.create_run(module, params, actor=_actor())
        audit.record("security_ai_run",
                     detail=f"module={module} run={run.get('id')} params={params}",
                     actor=_actor())
        return jsonify({"ok": True, "run": run}), 202
    return _handle(do)


@security_ai_bp.route("/<module>/<path:item_id>/chat", methods=["POST"])
@require_auth(min_role="super")
def ai_chat(module, item_id):
    if module not in svc.MODULES:
        return _err("未知模块", 404)
    body = request.get_json(silent=True) or {}
    message = str(body.get("message") or "").strip()

    def do():
        out = svc.chat(module, item_id, message, actor=_actor())
        audit.record("security_ai_chat",
                     detail=f"module={module} item={item_id} len={len(message)}",
                     actor=_actor())
        return jsonify({"ok": True, **out})
    return _handle(do)


@security_ai_bp.route("/<module>/<path:item_id>/chat/<int:message_id>/apply",
                     methods=["POST"])
@require_auth(min_role="super")
def ai_chat_apply(module, item_id, message_id):
    if module not in svc.MODULES:
        return _err("未知模块", 404)

    def do():
        out = svc.apply_chat_proposal(module, item_id, message_id, actor=_actor())
        audit.record("security_ai_chat_apply",
                     detail=f"module={module} item={item_id} msg={message_id}",
                     actor=_actor())
        return jsonify(out)
    return _handle(do)


@security_ai_bp.route("/<module>/<path:item_id>/chat/<int:message_id>/dismiss",
                     methods=["POST"])
@require_auth(min_role="super")
def ai_chat_dismiss(module, item_id, message_id):
    if module not in svc.MODULES:
        return _err("未知模块", 404)
    return _handle(lambda: jsonify(
        svc.dismiss_chat_proposal(module, item_id, message_id)))
