"""ARTEX AI 工作台 API — /api/security/artex/ai

全部端点仅超级管理员可用（与安全巡检板一致）。写操作记审计；LLM/GitHub/ARTEX
的重活都入队后台 run，接口立即返回。
"""
import audit
import artex_ai_store as store
import artex_ai_svc as svc
import artex_github
import artex_issue_policy as policy
import artex_repo_map
import artex_repos
import artex_triage as triage

from flask import Blueprint, request, jsonify
from api._auth import require_auth, current_username

artex_ai_bp = Blueprint("api_artex_ai", __name__, url_prefix="/api/security/artex/ai")


def _actor():
    return current_username() or "unknown"


def _err(msg, code=400):
    return jsonify({"error": msg}), code


@artex_ai_bp.route("/overview", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_overview():
    return jsonify(svc.overview())


@artex_ai_bp.route("/findings", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_findings():
    try:
        page = max(1, int(request.args.get("page", 1)))
        limit = min(200, max(1, int(request.args.get("limit", 50))))
    except (TypeError, ValueError):
        page, limit = 1, 50
    filters = {
        "task": request.args.get("task") or request.args.get("task_id") or "",
        "category": request.args.get("category") or "",
        "sub_tag": request.args.get("sub_tag") or "",
        "severity": request.args.get("severity") or "",
        "status": request.args.get("status") or "",
        "source": request.args.get("source") or "",
        "issue_state": request.args.get("issue_state") or "",
        "ai_state": request.args.get("ai_state") or "",
        "repo_state": request.args.get("repo_state") or "",
        "draft_state": request.args.get("draft_state") or "",
        "q": (request.args.get("q") or "").strip(),
    }
    return jsonify(store.list_findings_view(filters, page, limit))


@artex_ai_bp.route("/findings/<fid>", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_finding_detail(fid):
    view = store.finding_view(fid)
    if not view:
        return _err("finding 不存在", 404)
    out = {"finding": view}
    try:
        out["repo_mapping"] = artex_repo_map.effective_mapping(fid)
    except Exception as e:
        out["repo_mapping"] = {"repo_key": "", "host": "", "repo": "", "mode": "auto",
                               "error": str(e), "candidates": [], "targets": []}
    return jsonify(out)


@artex_ai_bp.route("/findings/<fid>/override", methods=["PATCH"])
@require_auth(min_role="super")
def artex_ai_finding_override(fid):
    view = store.finding_view(fid)
    if not view:
        return _err("finding 不存在", 404)
    body = request.get_json(silent=True) or {}
    actor = _actor()
    if body.get("clear") or not body.get("category"):
        store.clear_override(fid)
        audit.record("artex_ai_override_clear", detail=f"finding={fid}",
                     actor=actor, module="artex_ai")
    else:
        cat = str(body.get("category") or "")
        if cat not in triage.CATEGORIES:
            return _err("非法分类")
        tags = body.get("sub_tags")
        if tags is None:
            tags = []
        if not isinstance(tags, list):
            return _err("sub_tags 必须是数组")
        tags = [str(t) for t in tags][:4]
        allowed = triage.SUBTAGS[cat]
        bad = [t for t in tags if t not in allowed]
        if bad:
            return _err(f"sub_tags 不在该分类白名单: {bad}")
        if not tags:
            tags = [next(iter(allowed))]
        reason = str(body.get("reason") or "").strip()[:500]
        store.set_override(fid, cat, tags, reason, actor)
        audit.record("artex_ai_override_set",
                     detail=f"finding={fid} category={cat} tags={','.join(tags)}",
                     actor=actor, module="artex_ai")
    svc.recompute_task_agg(view.get("task_id") or "")
    run = None
    if view.get("task_id"):
        run = store.create_run("category", {"task_id": view.get("task_id")}, actor)
        svc.wake()
    return jsonify({"ok": True, "finding": store.finding_view(fid), "run": run})


@artex_ai_bp.route("/findings/analyze", methods=["POST"])
@require_auth(min_role="super")
def artex_ai_analyze():
    body = request.get_json(silent=True) or {}
    ids = body.get("ids")
    if ids is not None:
        if not isinstance(ids, list):
            return _err("ids 必须是数组")
        ids = [str(x) for x in ids if str(x).strip()][:500]
    task_id = body.get("task_id")
    if task_id is not None:
        task_id = str(task_id).strip() or None
    force = bool(body.get("force"))
    limit = body.get("limit")
    if limit is not None:
        try:
            limit = max(1, min(500, int(limit)))
        except (TypeError, ValueError):
            return _err("limit 必须是整数")
    params = {"ids": ids or None, "task_id": task_id, "force": force,
              "limit": limit}
    run = store.create_run("triage", params, _actor())
    svc.wake()
    audit.record("artex_ai_analyze",
                 detail=f"ids={len(ids or [])} task={task_id} force={force} limit={limit}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "run": run}), 202


@artex_ai_bp.route("/findings/<fid>/issue-preview", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_issue_preview(fid):
    """兼容旧路径：返回草稿审核视图（不再直接渲染/发送）。"""
    data = policy.review_data(fid)
    if not data:
        return _err("finding 不存在", 404)
    return jsonify({"ok": True, **data})


@artex_ai_bp.route("/findings/<fid>/issue", methods=["POST"])
@require_auth(min_role="super")
def artex_ai_issue_create(fid):
    return _err("旧发送接口已停用：请在工作台生成/审核 Issue 草稿后手动发送（自动发 Issue 已关闭）", 410)


@artex_ai_bp.route("/issues/<fid>/retry", methods=["POST"])
@require_auth(min_role="super")
def artex_ai_issue_retry(fid):
    draft = store.get_draft(fid)
    if not draft:
        return _err("旧 issue 路径已停用，请使用 Issue 草稿审核发送", 410)
    try:
        res = policy.reconcile_draft(fid, actor=_actor())
    except policy.PolicyError as e:
        return _err(str(e))
    return jsonify({**res, "ok": bool(res.get("ok"))})


@artex_ai_bp.route("/runs", methods=["POST"])
@require_auth(min_role="super")
def artex_ai_runs_create():
    body = request.get_json(silent=True) or {}
    kind = str(body.get("kind") or "").strip()
    allowed = {"sync", "triage", "category", "issue", "repo_map"}
    if kind not in allowed:
        return _err(f"kind 必须是 {sorted(allowed)} 之一")
    params = {}
    if kind == "triage":
        ids = body.get("ids")
        if ids is not None:
            if not isinstance(ids, list):
                return _err("ids 必须是数组")
            params["ids"] = [str(x) for x in ids if str(x).strip()][:500]
        if body.get("task_id") is not None:
            params["task_id"] = str(body.get("task_id")).strip() or None
        params["force"] = bool(body.get("force"))
        if body.get("limit") is not None:
            try:
                params["limit"] = max(1, min(500, int(body.get("limit"))))
            except (TypeError, ValueError):
                return _err("limit 必须是整数")
    elif kind == "category":
        if body.get("task_id") is not None:
            params["task_id"] = str(body.get("task_id")).strip() or None
        params["force"] = bool(body.get("force"))
    elif kind == "issue":
        if body.get("limit") is not None:
            try:
                params["limit"] = max(1, min(100, int(body.get("limit"))))
            except (TypeError, ValueError):
                return _err("limit 必须是整数")
    elif kind == "repo_map":
        ids = body.get("ids")
        if ids is not None:
            if not isinstance(ids, list):
                return _err("ids 必须是数组")
            params["ids"] = [str(x) for x in ids if str(x).strip()][:500] or None
        if body.get("task_id") is not None:
            params["task_id"] = str(body.get("task_id")).strip() or None
        params["force"] = bool(body.get("force"))
        if body.get("limit") is not None:
            try:
                params["limit"] = max(1, min(1000, int(body.get("limit"))))
            except (TypeError, ValueError):
                return _err("limit 必须是整数")
    run = store.create_run(kind, params, _actor())
    svc.wake()
    audit.record("artex_ai_run", detail=f"kind={kind} run={run.get('id')}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "run": run}), 202


@artex_ai_bp.route("/runs/<run_id>", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_run_detail(run_id):
    run = store.get_run(run_id)
    if not run:
        return _err("run 不存在", 404)
    return jsonify(run)


@artex_ai_bp.route("/tasks", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_tasks():
    return jsonify(svc.tasks_view())


@artex_ai_bp.route("/tasks/<task_id>/repo", methods=["PUT"])
@require_auth(min_role="super")
def artex_ai_task_repo(task_id):
    if not store.get_task(task_id):
        return _err("任务不存在", 404)
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode") or "").strip()
    if mode not in ("auto", "set", "none"):
        return _err("mode 必须是 auto/set/none")
    repo = ""
    if mode == "set":
        repo = artex_repos.normalize_github_repo(body.get("repo") or "")
        if not repo:
            return _err("repo 必须是合法的 GitHub 仓库（owner/repo 或 github URL）")
    auto = artex_repos.candidates_for_task(store.get_task(task_id) or {})
    evidence = ([{"source": "manual", "repo": repo}] if repo else [])
    candidates = auto.get("candidates") or []
    store.save_task_repo(task_id, mode, repo, evidence, candidates, by=_actor())
    audit.record("artex_ai_task_repo",
                 detail=f"task={task_id} mode={mode} repo={repo}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "repo": svc.resolve_task_repo(task_id)})


@artex_ai_bp.route("/tasks/<task_id>/category-sync", methods=["POST"])
@require_auth(min_role="super")
def artex_ai_task_category_sync(task_id):
    if not store.get_task(task_id):
        return _err("任务不存在", 404)
    body = request.get_json(silent=True) or {}
    run = store.create_run("category",
                           {"task_id": task_id, "force": bool(body.get("force"))},
                           _actor())
    svc.wake()
    audit.record("artex_ai_category_sync",
                 detail=f"task={task_id} force={bool(body.get('force'))}",
                 actor=_actor(), module="artex_ai")
    return jsonify({"ok": True, "run": run}), 202


@artex_ai_bp.route("/settings", methods=["GET"])
@require_auth(min_role="super")
def artex_ai_settings_get():
    return jsonify(svc.get_settings())


@artex_ai_bp.route("/settings", methods=["PUT"])
@require_auth(min_role="super")
def artex_ai_settings_put():
    body = request.get_json(silent=True) or {}
    try:
        out = svc.update_settings(body)
    except ValueError as e:
        return _err(str(e))
    audit.record("artex_ai_settings", detail=str(sorted(body.keys())),
                 actor=_actor(), module="artex_ai")
    return jsonify(out)
