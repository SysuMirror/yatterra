"""Security API blueprint — /api/security

平台安全巡检板（运维板块）后端：
  * 静态巡检：明文密钥 / 危险代码逻辑 / 集群配置（scan_svc）
  * 端到端渗透：驱动 ARTEX 自主渗透平台建任务、拉结果（artex_svc）

本蓝图**仅超级管理员(super)可用**：静态巡检结果含全平台明文密钥/危险代码，
渗透任务可对目标发起真实攻击，故整板按角色收口（@require_auth(min_role="super")），
不通过普通权限位下发。前端相应页面/入口也用 super-only 的 ops.scan.read 作标记。
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Blueprint, request, jsonify

import audit
import groups
import scan_svc
import artex_svc

from api._auth import require_auth, current_username

log = logging.getLogger(__name__)

security_bp = Blueprint("api_security", __name__, url_prefix="/api/security")

# 全量巡检较重，串行化：同一时刻只允许一个手动 L1 巡检在跑。
_SCAN_LOCK = threading.Lock()

# 内网渗透目标：ARTEX 自身不扫，组的 web Service 端口恒为 8080（android 的
# targetPort 6080 由 kube-proxy 映射，URL 仍是 :8080 —— 见 groups.service_yaml）。
ARTEX_GROUP = "artex"
WEB_SVC_PORT = 8080
_TARGET_PROBE_TIMEOUT = 1.2  # 秒；判断 Pod 的 :8080 是否有服务在听


# ── 静态巡检 ────────────────────────────────────────────────────────────────
@security_bp.route("/overview", methods=["GET"])
@require_auth(min_role="super")
def scan_overview():
    """巡检总览：按等级计数 + 最近一次运行 + ARTEX 连通性。"""
    out = {"scan": scan_svc.summary(), "history": scan_svc.history(limit=10),
           "running": _SCAN_LOCK.locked()}
    try:
        st = artex_svc.status()
        out["artex"] = {
            "ok": st.get("ok", False), "reachable": st.get("reachable", False),
            "version": st.get("version"), "url": st.get("url"),
            "tasks": len(st.get("tasks", []) or []),
            "active": st.get("active"), "error": st.get("error"),
        }
    except Exception as e:  # artex_svc 一般返回结构体，这里兜底
        out["artex"] = {"ok": False, "error": str(e)}
    return jsonify(out)


@security_bp.route("/findings", methods=["GET"])
@require_auth(min_role="super")
def scan_findings():
    """静态巡检结果（分页 + 过滤）。"""
    try:
        limit = min(500, max(1, int(request.args.get("limit", 200))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (ValueError, TypeError):
        limit, offset = 200, 0
    return jsonify(scan_svc.list_findings(
        severity=request.args.get("severity") or None,
        check=request.args.get("check") or None,
        q=request.args.get("q") or None,
        status=request.args.get("status") or None,
        scope=request.args.get("scope") or None,
        category=request.args.get("category") or None,
        source=request.args.get("source") or None,
        confidence=request.args.get("confidence") or None,
        limit=limit, offset=offset))


@security_bp.route("/scan", methods=["POST"])
@require_auth(min_role="super")
def scan_run():
    """立即跑一遍静态巡检。

    全量 L1 一轮约需数十秒；若**同步**跑，很容易撞上公网入口 nginx 的
    proxy_read_timeout(默认 60s) 被 504。故改为后台线程执行、接口立即返回
    `{started:true}`，前端弹提示后再刷新总览看结果。加锁避免并发重复跑。
    """
    import threading
    kinds = None
    body = request.get_json(silent=True) or {}
    if isinstance(body.get("kinds"), list):
        kinds = [k for k in body["kinds"] if k in scan_svc.SCANS] or None
    actor = current_username() or "unknown"
    if not _SCAN_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "started": False, "error": "已有巡检在跑，请稍候"}), 409

    def _bg():
        try:
            res = scan_svc.run_scan(kinds=kinds, trigger=f"manual:{actor}")
            audit.record("api_scan_run",
                         detail=f"total={res.get('total')} new={res.get('new')}",
                         actor=actor)
        except Exception:
            log.exception("manual scan failed")
        finally:
            _SCAN_LOCK.release()

    threading.Thread(target=_bg, name="scan-manual", daemon=True).start()
    audit.record("api_scan_start", detail=f"kinds={kinds or 'all'}", actor=actor)
    return jsonify({"ok": True, "started": True})


@security_bp.route("/findings/<fingerprint>/status", methods=["POST"])
@require_auth(min_role="super")
def scan_finding_status(fingerprint):
    """标记某条巡检结果为 ignored/resolved/open。"""
    body = request.get_json(silent=True) or {}
    status = str(body.get("status") or "")
    try:
        scan_svc.set_status(fingerprint, status)
    except ValueError:
        return jsonify({"error": "status 只能是 open/ignored/resolved"}), 400
    audit.record("api_scan_finding_status", detail=f"{fingerprint}→{status}",
                 actor=current_username() or "unknown")
    return jsonify({"ok": True})


# ── 凭证暴露与人工确认封禁 ────────────────────────────────────────────────
def _q_error(fn):
    try:
        return fn()
    except (ValueError, KeyError) as e:
        return jsonify({"error": str(e)}), 400
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403


def _quarantine_dto(row):
    if not row:
        return None
    target = row.get("target") or {}
    return {"id": row["id"], "generation": row["generation"],
            "status": row["status"], "group": row["group_name"],
            "target": row["group_name"], "reason": target.get("_quarantine", {}).get("reason", ""),
            "options": target.get("_quarantine", {}).get("options", {}), "error": row.get("error"),
            "created_at": row.get("updated"), "original": row.get("original"),
            "target_config": target, "steps": row.get("steps", [])}


@security_bp.route("/credentials", methods=["GET"])
@require_auth(min_role="super")
def credentials():
    import credential_exposure
    import quarantine
    limit = min(1000, max(1, int(request.args.get("limit", 200))))
    scope = (request.args.get("scope") or request.args.get("group") or "").strip() or None
    items = credential_exposure.list_exposures(scope=scope, limit=limit)
    latest = {}
    for row in quarantine.list_for():
        if row["status"] not in ("released", "failed"):
            latest.setdefault(row["group_name"], row["id"])
    for row in items:
        row["id"] = row["identity"]
        row["exposure_id"] = row["identity"]
        row["group"] = row.get("scope") if str(row.get("scope", "")).startswith("group-") else None
        row["pod"] = row["group"]
        row["kind"] = "private-key"
        row["severity"] = "high"
        row["status"] = "open"
        row["title"] = "私钥暴露（内容已脱敏）"
        row["path"] = row.get("file")
        row["advice"] = "人工复核后填写封禁原因并确认；平台不自动删除文件或轮换密钥。"
        row["quarantine_id"] = latest.get(row["group"])
    return jsonify({"items": items, "summary": {"total": len(items), "open": len(items)}})


@security_bp.route("/quarantine-drafts", methods=["POST"])
@require_auth(min_role="super")
def create_quarantine_draft():
    import quarantine
    b = request.get_json(silent=True) or {}
    name = str(b.get("group") or b.get("pod") or "").strip()
    reason = str(b.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "封禁原因不能为空"}), 400
    target = {k: v for k, v in (b.get("options") or {}).items()
              if k in ("cpu_minutes", "disable_gpu", "deny_egress", "preserve_files")}
    target["reason"] = reason
    target["exposure_ids"] = [str(x) for x in (b.get("exposure_ids") or [])][:100]
    row = quarantine.create(name, target, idempotency_key=b.get("idempotency_key"),
                            actor=current_username() or "unknown",
                            reason=target.get("reason", ""), options=target)
    return jsonify(_quarantine_dto(row)), 201


@security_bp.route("/quarantine-drafts/<qid>", methods=["PATCH"])
@require_auth(min_role="super")
def update_quarantine_draft(qid):
    import quarantine
    b = request.get_json(silent=True) or {}
    old = quarantine.get(qid)
    if not old:
        return jsonify({"error": "隔离记录不存在"}), 404
    if old["status"] != "draft":
        return jsonify({"error": "只有草稿可以修改"}), 409
    target = dict(old.get("target") or {})
    target.update(b.get("options") or {})
    if "reason" in b:
        target["reason"] = str(b.get("reason") or "").strip()
    if "exposure_ids" in b:
        target["exposure_ids"] = [str(x) for x in (b.get("exposure_ids") or [])][:100]
    old_meta = dict(target.get("_quarantine") or {})
    old_meta["options"] = dict(b.get("options") or {})
    old_meta["reason"] = str(b.get("reason") or old_meta.get("reason") or "").strip()
    target["_quarantine"] = old_meta
    row = quarantine.update_draft(qid, target)
    return jsonify(_quarantine_dto(row))


@security_bp.route("/quarantine-drafts/<qid>/confirm", methods=["POST"])
@require_auth(min_role="super")
def confirm_quarantine_draft(qid):
    import quarantine
    b = request.get_json(silent=True) or {}
    if b.get("confirmed") is not True:
        return jsonify({"error": "需要明确确认封禁"}), 400
    old = quarantine.get(qid)
    if not old:
        return jsonify({"error": "隔离记录不存在"}), 404
    if int(b.get("generation", -1)) != int(old["generation"]):
        return jsonify({"error": "封禁代次已变化，请刷新后重试"}), 409
    key = str(b.get("idempotency_key") or "").strip()
    if len(key) < 8:
        return jsonify({"error": "缺少幂等键"}), 400
    if not quarantine.by_idempotency(key):
        row = quarantine.confirm(qid, idempotency_key=key, expected_generation=old["generation"])
    else:
        row = quarantine.by_idempotency(key)
        if row["id"] != qid:
            return jsonify({"error": "幂等键已用于其他封禁"}), 409
    audit.record("security_quarantine_confirm", detail=f"id={qid} generation={old['generation']}",
                 actor=current_username() or "unknown")
    return jsonify(_quarantine_dto(row)), 202


@security_bp.route("/quarantines", methods=["GET"])
@require_auth(min_role="super")
def list_quarantines():
    import quarantine
    name = (request.args.get("group") or "").strip() or None
    return jsonify({"items": [_quarantine_dto(r) for r in quarantine.list_for(name)]})


@security_bp.route("/quarantines/<qid>", methods=["GET"])
@require_auth(min_role="super")
def get_quarantine(qid):
    import quarantine
    row = quarantine.get(qid)
    if not row:
        return jsonify({"error": "隔离记录不存在"}), 404
    return jsonify(_quarantine_dto(row))


@security_bp.route("/quarantines/<qid>/retry", methods=["POST"])
@require_auth(min_role="super")
def retry_quarantine(qid):
    import quarantine
    row = quarantine.retry(qid)
    if not row:
        return jsonify({"error": "隔离记录不存在"}), 404
    return jsonify(_quarantine_dto(row)), 202


@security_bp.route("/quarantines/<qid>/release", methods=["POST"])
@require_auth(min_role="super")
def release_quarantine(qid):
    import quarantine
    b = request.get_json(silent=True) or {}
    old = quarantine.get(qid)
    if not old:
        return jsonify({"error": "隔离记录不存在"}), 404
    if int(b.get("generation", -1)) != int(old["generation"]):
        return jsonify({"error": "封禁代次已变化，请刷新后重试"}), 409
    row = quarantine.release(qid, str(b.get("reason") or ""))
    audit.record("security_quarantine_release", detail=f"id={qid} generation={old['generation']}",
                 actor=current_username() or "unknown")
    return jsonify(_quarantine_dto(row)), 202


@security_bp.route("/pods/<name>/security", methods=["GET"])
@require_auth(min_role="super")
def pod_security(name):
    import quarantine
    state = groups.load_state().get("groups", {})
    if name not in state:
        return jsonify({"error": "Pod 不存在"}), 404
    findings = scan_svc.list_findings(scope=name, limit=200)
    try:
        import podwatch
        patrol = podwatch.get_profile(name)
    except Exception:
        patrol = {}
    return jsonify({"pod": name, "findings": {"items": findings},
                    "patrol": patrol or {},
                    "quarantines": {"items": [_quarantine_dto(r) for r in quarantine.list_for(name)]}})


# ── ARTEX 端到端渗透 ────────────────────────────────────────────────────────
def _artex_guard(fn):
    """把 ArtexError 收敛成 502。"""
    try:
        return fn()
    except artex_svc.ArtexError as e:
        return jsonify({"error": str(e)}), 502


# ---- Pod → 内网 Service 渗透目标 -----------------------------------------
def _pod_web_up(cip):
    """ClusterIP:8080 是否真有 HTTP 服务在听（best-effort，绝不抛）。

    任何 HTTP 状态码（含 401/403）都算「在听」；连接被拒/超时/其它错误算「没在听」。
    """
    try:
        req = Request(f"http://{cip}:{WEB_SVC_PORT}/", method="GET")
        with urlopen(req, timeout=_TARGET_PROBE_TIMEOUT) as r:
            return 200 <= getattr(r, "status", 200) < 600
    except HTTPError as e:            # 有响应、只是状态非 2xx → 服务在
        return 200 <= e.code < 600
    except (URLError, OSError, ValueError):
        return False


def _resolve_group_target(name):
    """组名 → 内网渗透目标描述（只读）。

    用 Service ``group-<name>`` 的 **ClusterIP**（Service 生命周期内稳定，Pod 重建
    也不变），不是 podIP。返回 {ok,name,type,node,status,running,cluster_ip,internal_url}
    或 {ok:False,...,error}（组不存在 / 无 ClusterIP）。
    """
    state = groups.load_state().get("groups", {})
    rec = state.get(name)
    if not rec:
        return {"ok": False, "name": name, "error": "组不存在"}
    status = groups.pod_status(name)
    cip = groups.service_cluster_ip(name)
    base = {"name": name, "type": rec.get("type"), "node": rec.get("node"),
            "status": status, "running": status == "Running"}
    if not cip:
        base.update(ok=False, cluster_ip=None, internal_url=None,
                    error=f"Service group-{name} 未就绪（无 ClusterIP）")
        return base
    base.update(ok=True, cluster_ip=cip,
                internal_url=f"http://{cip}:{WEB_SVC_PORT}")
    return base


@security_bp.route("/artex", methods=["GET"])
@require_auth(min_role="super")
def artex_status():
    return _artex_guard(lambda: jsonify(artex_svc.status()))


@security_bp.route("/artex/tasks", methods=["GET"])
@require_auth(min_role="super")
def artex_tasks():
    return _artex_guard(lambda: jsonify(artex_svc.list_tasks()))


@security_bp.route("/artex/tasks", methods=["POST"])
@require_auth(min_role="super")
def artex_create_task():
    """建一个端到端渗透任务。body: {description, goal?, name?, category_id?}"""
    body = request.get_json(silent=True) or {}
    desc = str(body.get("description") or "").strip()
    if not desc:
        return jsonify({"error": "description 不能为空"}), 400

    def _do():
        t = artex_svc.create_task(
            desc, goal=str(body.get("goal") or ""),
            name=(str(body.get("name")).strip() or None) if body.get("name") else None,
            category_id=body.get("category_id"))
        audit.record("api_artex_task", detail=f"desc={desc[:80]}",
                     actor=current_username() or "unknown")
        return jsonify({"ok": True, "task": t})
    return _artex_guard(_do)


@security_bp.route("/artex/targets", methods=["GET"])
@require_auth(min_role="super")
def artex_targets():
    """可选的内网渗透目标 Pod 列表（含内网 URL），排除 ARTEX 自身。

    每项带 ``web_up``（:8080 是否真有服务在听）；``selectable`` 才允许发起。
    不可选者也列出，好让前端解释原因。
    """
    state = groups.load_state().get("groups", {})
    statuses = groups.all_pod_statuses()
    names = [n for n in sorted(state, key=lambda n: state[n].get("index", 0))
             if n != ARTEX_GROUP]
    # 解析每个组的 ClusterIP（kubectl），并并发探测其 :8080
    cips = {n: groups.service_cluster_ip(n) for n in names}
    probe = [n for n in names if cips.get(n)]
    up = {}
    if probe:
        with ThreadPoolExecutor(max_workers=min(16, len(probe))) as ex:
            for n, ok in zip(probe, ex.map(lambda x: _pod_web_up(cips[x]), probe)):
                up[n] = ok

    items = []
    for n in names:
        rec = state[n]
        status = statuses.get(n, "NotFound")
        cip = cips.get(n) or None
        running = status == "Running"
        web_up = bool(up.get(n))
        err = None
        if not cip:
            err = f"Service group-{n} 未就绪（无 ClusterIP）"
        elif not running:
            err = f"Pod 未运行（{status}）"
        elif not web_up:
            err = "该 Pod 的 :8080 无服务响应"
        items.append({
            "name": n, "type": rec.get("type"), "node": rec.get("node"),
            "internal": bool(rec.get("internal")),
            "status": status, "running": running,
            "cluster_ip": cip,
            "internal_url": f"http://{cip}:{WEB_SVC_PORT}" if cip else None,
            "web_up": web_up,
            "selectable": bool(cip) and running and web_up,
            "error": err,
        })
    return jsonify({"targets": items})


@security_bp.route("/artex/pod-scan", methods=["POST"])
@require_auth(min_role="super")
def artex_pod_scan():
    """对选中 Pod 的内网 Service 发起 ARTEX 渗透。body: {pod, goal?}"""
    body = request.get_json(silent=True) or {}
    pod = str(body.get("pod") or "").strip()
    if not pod:
        return jsonify({"error": "pod 不能为空"}), 400
    if pod == ARTEX_GROUP:
        return jsonify({"error": "不能对 ARTEX 自身发起渗透"}), 400

    tgt = _resolve_group_target(pod)
    if not tgt.get("ok"):
        code = 404 if tgt.get("error") == "组不存在" else 409
        return jsonify({"error": tgt.get("error")}), code
    if not tgt["running"]:
        return jsonify({"error": f"Pod {pod} 未运行（{tgt['status']}）"}), 409
    if not _pod_web_up(tgt["cluster_ip"]):
        return jsonify({"error": f"Pod {pod} 的 :{WEB_SVC_PORT} 无服务响应"}), 409

    def _do():
        res = artex_svc.create_pod_scan(
            pod, tgt["cluster_ip"], port=WEB_SVC_PORT,
            goal=str(body.get("goal") or ""),
            reason=f"pod-internal:{pod}")
        audit.record("api_artex_pod_scan",
                     detail=f"pod={pod} target={tgt['internal_url']}",
                     actor=current_username() or "unknown")
        return jsonify({"ok": True, "target": tgt["internal_url"], **res})
    return _artex_guard(_do)


@security_bp.route("/artex/tasks/<task_id>/control", methods=["POST"])
@require_auth(min_role="super")
def artex_control_task(task_id):
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "")
    if action not in ("pause", "resume"):
        return jsonify({"error": "action 只能是 pause/resume"}), 400
    def _do():
        r = artex_svc.control_task(task_id, action)
        audit.record("api_artex_control", detail=f"task={task_id} {action}",
                     actor=current_username() or "unknown")
        return jsonify({"ok": True, "result": r})
    return _artex_guard(_do)


@security_bp.route("/artex/findings", methods=["GET"])
@require_auth(min_role="super")
def artex_findings():
    """代理 ARTEX 漏洞结果（分页 + 按任务/等级/状态过滤）。"""
    try:
        page = max(1, int(request.args.get("page", 1)))
        limit = min(200, max(1, int(request.args.get("limit", 50))))
    except (ValueError, TypeError):
        page, limit = 1, 50
    return _artex_guard(lambda: jsonify(artex_svc.list_findings(
        task=request.args.get("task") or None,
        severity=request.args.get("severity") or None,
        status=request.args.get("status") or None,
        q=request.args.get("q") or None,
        page=page, limit=limit)))


@security_bp.route("/artex/stats", methods=["GET"])
@require_auth(min_role="super")
def artex_findings_stats():
    return _artex_guard(lambda: jsonify(artex_svc.findings_stats()))


# ── 巡检总览（podwatch 画像 + 进程 + 资源卫生）──────────────────────
@security_bp.route("/patrol", methods=["GET"])
@require_auth(min_role="super")
def patrol_overview():
    """每个 Pod 的巡检状态：代码画像摘要、进程概况、资源卫生发现。

    数据全部来自 podwatch 每轮 sweep 落盘的 profile JSON（后台线程维护，
    本端点只读不扫描），所以开销恒定、无 LLM。支持 ?q= 过滤 pod 名。"""
    q = (request.args.get("q") or "").strip().lower()
    import podwatch
    out = []
    try:
        import os
        for fn in sorted(os.listdir(podwatch._PROFILE_DIR)):
            if not fn.endswith(".json"):
                continue
            pod = fn[:-5]
            if q and q not in pod.lower():
                continue
            prof = podwatch.get_profile(pod)
            if not isinstance(prof, dict):
                continue
            hyg = prof.get("hygiene") if isinstance(prof.get("hygiene"), dict) else {}
            proc = prof.get("proc") if isinstance(prof.get("proc"), dict) else {}
            out.append({
                "pod": pod,
                "purpose": (prof.get("purpose") or "")[:120],
                "risk_level": prof.get("risk_level") or "",
                "risk": (prof.get("risk") or "")[:200],
                "last_scan": prof.get("last_scan") or "",
                "summary": (prof.get("last_change_summary") or "")[:160],
                # 资源卫生（确定性检查,无 LLM）
                "home_mb": hyg.get("home_mb", 0) or 0,
                "hyg_ts": hyg.get("ts") or "",
                "hygiene": (hyg.get("findings") or [])[:8],
                # 进程快照（CPU 前 5）
                "proc_ts": proc.get("ts") or "",
                "proc_top": (proc.get("top") or [])[:5],
                # 安全审查 L2/L3 计数（见 /findings 明细）
                "sec": prof.get("sec") or {},
                # 深度巡检结论（subagent 落盘后此前无消费；无则空串）
                "deep_notes": podwatch.deep_notes_text(prof, 600),
            })
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    flagged = [p for p in out if p["hygiene"]]
    out.sort(key=lambda p: -(p["home_mb"] or 0))
    return jsonify({"pods": out, "flagged": len(flagged)})