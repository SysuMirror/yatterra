"""ARTEX AI 工作台：按 finding 的仓库映射 + Issue 草稿审核/打回/对话/手动发送 API。

全部端点仅超级管理员可用；自动发 Issue 已停用，只有显式 send 才会创建 GitHub issue。
"""
import audit
import artex_issue_policy as policy
import artex_repo_map
import artex_ai_store as store
import artex_ai_svc as svc

from flask import Blueprint, request, jsonify
from api._auth import require_auth, current_username

artex_ai_review_bp = Blueprint("api_artex_ai_review", __name__,
                               url_prefix="/api/security/artex/ai")


def _actor():
    return current_username() or "unknown"


def _err(msg, code=400):
    return jsonify({"error": msg}), code


def _handle(fn):
    """统一错误映射：ValidationError→400(errors)，DraftConflict→409(current)。"""
    try:
        return fn()
    except policy.ValidationError as e:
        return jsonify({"error": str(e), "errors": e.errors}), 400
    except store.DraftConflict as e:
        return jsonify({"error": str(e), "current": e.current}), 409
    except policy.PolicyError as e:
        return jsonify({"error": str(e)}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── 仓库映射 ────────────────────────────────────────────────────────────────
@artex_ai_review_bp.route("/repo-map/run", methods=["POST"])
@require_auth(min_role="super")
def repo_map_run():
    body = request.get_json(silent=True) or {}
    ids = body.get("ids")
    if ids is not None:
        if not isinstance(ids, list):
            return _err("ids 必须是数组")
        ids = [str(x) for x in ids if str(x).strip()][:500] or None
    params = {
        "ids": ids,
        "task_id": (str(body.get("task_id")).strip() or None) if body.get("task_id") is not None else None,
        "force": bool(body.get("force")),
    }
    if body.get("limit") is not None:
        try:
            params["limit"] = max(1, min(1000, int(body.get("limit"))))
        except (TypeError, ValueError):
            return _err("limit 必须是整数")
    run = store.create_run("repo_map", params, _actor())
    svc.wake()
    audit.record("artex_ai_repo_map_run",
                 detail=f"ids={len(ids or [])} task={params['task_id']} force={params['force']}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "run": run}), 202


@artex_ai_review_bp.route("/findings/<fid>/repo-map/identify", methods=["POST"])
@require_auth(min_role="super")
def repo_map_identify(fid):
    view = store.finding_view(fid)
    if not view:
        return _err("finding 不存在", 404)
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force"))
    try:
        artex_repo_map.identify_finding_repo(view, force=force, actor=_actor())
    except Exception as e:
        return _err(f"仓库识别失败: {e}", 502)
    audit.record("artex_ai_repo_map_identify", detail=f"finding={fid} force={force}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "repo_mapping": artex_repo_map.effective_mapping(fid)})


@artex_ai_review_bp.route("/findings/<fid>/repo-map/override", methods=["PUT"])
@require_auth(min_role="super")
def repo_map_override(fid):
    if not store.finding_view(fid):
        return _err("finding 不存在", 404)
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode") or "").strip()
    if mode not in ("auto", "set", "none"):
        return _err("mode 必须是 auto/set/none")
    repo_key = ""
    if mode == "set":
        raw = body.get("repo") or body.get("repo_key")
        repo_key = policy._norm_repo_key(raw)
        if not repo_key:
            return _err("repo 必须是合法仓库（gh:owner/repo / owner/repo / GitHub URL）")
    store.set_repo_map_override(fid, mode, repo_key, str(body.get("reason") or "")[:300],
                                by=_actor())
    audit.record("artex_ai_repo_map_override",
                 detail=f"finding={fid} mode={mode} repo={repo_key}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "repo_mapping": artex_repo_map.effective_mapping(fid)})


@artex_ai_review_bp.route("/findings/<fid>/review", methods=["GET"])
@require_auth(min_role="super")
def finding_review(fid):
    data = policy.review_data(fid)
    if not data:
        return _err("finding 不存在", 404)
    return jsonify(data)


@artex_ai_review_bp.route("/findings/<fid>/artex-detail", methods=["GET"])
@require_auth(min_role="super")
def finding_artex_detail(fid):
    if not store.finding_view(fid):
        return _err("finding 不存在", 404)
    return jsonify(policy.artex_detail(fid))


# ── Issue 草稿 / 修订 / 对话 / 发送 ─────────────────────────────────────────
@artex_ai_review_bp.route("/findings/<fid>/draft", methods=["POST"])
@require_auth(min_role="super")
def draft_create(fid):
    if not store.finding_view(fid):
        return _err("finding 不存在", 404)

    def do():
        draft, created = policy.get_or_create_draft(fid, actor=_actor())
        audit.record("artex_ai_draft_create" if created else "artex_ai_draft_ensure",
                     detail=f"finding={fid} v={draft.get('version')}",
                     actor=_actor(), module="artex_ai")
        return jsonify({"ok": True, "draft": draft, "created": created})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft", methods=["PUT"])
@require_auth(min_role="super")
def draft_update(fid):
    body = request.get_json(silent=True) or {}
    if body.get("expected_version") is None:
        return _err("缺少 expected_version")
    try:
        ev = int(body.get("expected_version"))
    except (TypeError, ValueError):
        return _err("expected_version 必须是整数")

    def do():
        draft = policy.update_draft_manual(
            fid, ev, body.get("title") or "", body.get("body") or "",
            body.get("repo_key") or body.get("repo") or "", actor=_actor())
        st = artex_repo_map.effective_mapping(fid)
        return jsonify({"ok": True, "draft": draft, "repo_mapping": st})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft/reject", methods=["POST"])
@require_auth(min_role="super")
def draft_reject(fid):
    body = request.get_json(silent=True) or {}
    if body.get("expected_version") is None:
        return _err("缺少 expected_version")
    try:
        ev = int(body.get("expected_version"))
    except (TypeError, ValueError):
        return _err("expected_version 必须是整数")

    def do():
        res = policy.reject_and_revise(fid, body.get("comment") or "", ev, actor=_actor())
        return jsonify({"ok": True, **res})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft/reset", methods=["POST"])
@require_auth(min_role="super")
def draft_reset(fid):
    body = request.get_json(silent=True) or {}
    cur = store.get_draft(fid)
    if cur and body.get("expected_version") is not None:
        try:
            if int(body.get("expected_version")) != int(cur["version"]):
                return jsonify({"error": "草稿版本已变化", "current": cur}), 409
        except (TypeError, ValueError):
            return _err("expected_version 必须是整数")

    def do():
        draft, _ = policy.get_or_create_draft(fid, actor=_actor(), reset=True)
        audit.record("artex_ai_draft_reset", detail=f"finding={fid} v={draft.get('version')}",
                     actor=_actor(), module="artex_ai")
        return jsonify({"ok": True, "draft": draft})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft/chat", methods=["GET"])
@require_auth(min_role="super")
def draft_chat_history(fid):
    if not store.finding_view(fid):
        return _err("finding 不存在", 404)
    return jsonify({"messages": store.list_chat(fid, limit=200)})


@artex_ai_review_bp.route("/findings/<fid>/draft/chat", methods=["POST"])
@require_auth(min_role="super")
def draft_chat_send(fid):
    body = request.get_json(silent=True) or {}
    if not store.finding_view(fid):
        return _err("finding 不存在", 404)

    def do():
        res = policy.chat(fid, body.get("message") or "", actor=_actor())
        audit.record("artex_ai_draft_chat", detail=f"finding={fid}",
                     actor=_actor(), module="artex_ai")
        return jsonify({"ok": True, **res})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft/chat/<message_id>/apply", methods=["POST"])
@require_auth(min_role="super")
def draft_chat_apply(fid, message_id):
    body = request.get_json(silent=True) or {}
    if body.get("expected_version") is None:
        return _err("缺少 expected_version")
    try:
        ev = int(body.get("expected_version"))
    except (TypeError, ValueError):
        return _err("expected_version 必须是整数")

    def do():
        draft = policy.apply_chat_proposal(fid, message_id, ev, actor=_actor())
        return jsonify({"ok": True, "draft": draft})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft/chat/<message_id>/dismiss", methods=["POST"])
@require_auth(min_role="super")
def draft_chat_dismiss(fid, message_id):
    policy.dismiss_chat_proposal(fid, message_id)
    return jsonify({"ok": True})


@artex_ai_review_bp.route("/findings/<fid>/draft/send", methods=["POST"])
@require_auth(min_role="super")
def draft_send(fid):
    body = request.get_json(silent=True) or {}
    if body.get("expected_version") is None:
        return _err("缺少 expected_version")
    try:
        ev = int(body.get("expected_version"))
    except (TypeError, ValueError):
        return _err("expected_version 必须是整数")

    def do():
        res = policy.send_draft(fid, ev, actor=_actor())
        return jsonify({**res, "ok": bool(res.get("ok"))})
    return _handle(do)


@artex_ai_review_bp.route("/findings/<fid>/draft/reconcile", methods=["POST"])
@require_auth(min_role="super")
def draft_reconcile(fid):
    if not store.get_draft(fid):
        return _err("草稿不存在", 404)

    def do():
        res = policy.reconcile_draft(fid, actor=_actor())
        return jsonify({**res, "ok": bool(res.get("ok"))})
    return _handle(do)
