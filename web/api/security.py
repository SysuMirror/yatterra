"""Security API blueprint — /api/security

平台安全巡检板（运维板块）后端：
  * 静态巡检：明文密钥 / 危险代码逻辑 / 集群配置（scan_svc）
  * 端到端渗透：驱动 ARTEX 自主渗透平台建任务、拉结果（artex_svc）

本蓝图**仅超级管理员(super)可用**：静态巡检结果含全平台明文密钥/危险代码，
渗透任务可对目标发起真实攻击，故整板按角色收口（@require_auth(min_role="super")），
不通过普通权限位下发。前端相应页面/入口也用 super-only 的 ops.scan.read 作标记。
"""
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Blueprint, request, jsonify

import audit
import credential_exposure
import groups
import siteconf
import scan_svc
import artex_svc

from api._auth import require_auth, current_username

log = logging.getLogger(__name__)

security_bp = Blueprint("api_security", __name__, url_prefix="/api/security")

# 全量巡检较重，串行化：同一时刻只允许一个手动 L1 巡检在跑。
# _SCAN_LOCK guards threads inside one worker; the advisory file lock below
# serializes across gunicorn workers / processes (scheduler role runs in a
# separate process too). Both are non-blocking: a busy lock returns 409.
_SCAN_LOCK = threading.Lock()


def _platform_source(path):
    """Whether *path* lives under the configured platform root."""
    try:
        verdict = siteconf.is_platform_path(path)
        if isinstance(verdict, bool):
            return verdict
    except Exception:
        pass
    try:
        roots = siteconf.platform_roots()
        if isinstance(roots, (list, tuple)) and roots:
            norm = os.path.abspath(str(path))
            return any(norm == str(r).rstrip("/") or
                       norm.startswith(str(r).rstrip("/") + os.sep)
                       for r in roots if isinstance(r, str) and r)
    except Exception:
        pass
    root = getattr(siteconf, "ROOT", "")
    if isinstance(root, str) and root:
        return os.path.abspath(str(path)).startswith(
            os.path.abspath(root).rstrip("/") + os.sep)
    legacy = getattr(siteconf, "LEGACY_ROOT", None)
    if not isinstance(legacy, str) or not legacy:
        legacy = os.path.join(os.sep, "opt", "yatterra")
    norm = os.path.abspath(str(path))
    legacy = os.path.abspath(legacy).rstrip("/")
    return norm == legacy or norm.startswith(legacy + os.sep)


_SCAN_LOCK_NAME = "scan_svc"


def _file_lock_held():
    """Probe the shared cross-process scan lock (locks.py, falling back to fcntl)."""
    try:
        import locks
        try_probe = getattr(locks, "FileLock", None)
        if try_probe is not None:
            probe = try_probe(_SCAN_LOCK_NAME, timeout=0)
            if probe.acquire():
                probe.release()
                return False
            return True
    except Exception:
        pass
    try:
        held = siteconf.file_lock_held("scan")
        return held if isinstance(held, bool) else False
    except Exception:
        return False


def _acquire_file_guard():
    """Non-blocking cross-process lock; returns a handle or None if busy.

    Prefers the shared ``web/locks.py`` helper (same lock name the scheduler
    can use) and falls back to ``fcntl`` through siteconf when that optional
    module is unavailable. Filesystem failures degrade to in-process locking
    so the existing scan flow is never blocked by lock infrastructure.
    """
    try:
        import locks
        lock_cls = getattr(locks, "FileLock", None)
        if lock_cls is not None:
            try:
                lock_obj = lock_cls(_SCAN_LOCK_NAME, timeout=0)
                if lock_obj.acquire():
                    return ("locks", lock_obj)
                return None
            except OSError:
                log.warning("scan file lock unavailable; using in-process lock only",
                            exc_info=True)
                return ("none", None)
    except Exception:
        pass
    try:
        fd = siteconf.acquire_file_lock("scan", blocking=False)
        return ("siteconf", fd)
    except BlockingIOError:
        return None
    except Exception:
        log.warning("scan file lock unavailable; using in-process lock only",
                    exc_info=True)
        return ("none", None)


def _acquire_scan_guard():
    """Acquire in-process + cross-process scan locks without blocking."""
    if not _SCAN_LOCK.acquire(blocking=False):
        return None
    try:
        file_guard = _acquire_file_guard()
    except Exception:
        _SCAN_LOCK.release()
        raise
    if file_guard is None:
        _SCAN_LOCK.release()
        return None
    return {"file_guard": file_guard}


def _release_scan_guard(guard):
    if guard:
        try:
            kind, obj = guard.get("file_guard") or (None, None)
            if kind == "locks" and obj is not None:
                obj.release()
            elif kind == "siteconf" and obj is not None:
                siteconf.release_file_lock(obj)
        except Exception:
            pass
    try:
        _SCAN_LOCK.release()
    except RuntimeError:
        pass

# 内网渗透目标：ARTEX 自身不扫，组的 web Service 端口恒为 8080（android 的
# targetPort 6080 由 kube-proxy 映射，URL 仍是 :8080 —— 见 groups.service_yaml）。
ARTEX_GROUP = "artex"
WEB_SVC_PORT = 8080
_TARGET_PROBE_TIMEOUT = 1.2  # 秒；判断 Pod 的 :8080 是否有服务在听


def _attach_ai(module, items, id_key):
    """把 security_ai_store 的评估摘要挂到列表行（ai 字段，缺失为 None）。"""
    if not items:
        return items
    try:
        import security_ai_store as ai_store
        amap = ai_store.map_for(module, [r.get(id_key) for r in items])
    except Exception:
        amap = {}
    for r in items:
        r["ai"] = amap.get(str(r.get(id_key)))
    return items


def _ai_match(ai, ai_state=None, ai_verdict=None):
    ai = ai or {}
    st = ai.get("state") or "new"
    if ai_state:
        if ai_state == "unanalyzed":
            if st != "new":
                return False
        elif st != ai_state:
            return False
    if ai_verdict and (ai.get("verdict") or "") != ai_verdict:
        return False
    return True


# ── 静态巡检 ────────────────────────────────────────────────────────────────
@security_bp.route("/overview", methods=["GET"])
@require_auth(min_role="super")
def scan_overview():
    """巡检总览：按等级计数 + 最近一次运行 + ARTEX 连通性。"""
    out = {"scan": scan_svc.summary(), "history": scan_svc.history(limit=10),
           "running": _SCAN_LOCK.locked() or _file_lock_held()}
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
    """静态巡检结果（分页 + 过滤；可附带/筛选 AI 评估）。"""
    try:
        limit = min(500, max(1, int(request.args.get("limit", 200))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (ValueError, TypeError):
        limit, offset = 200, 0
    kwargs = dict(
        severity=request.args.get("severity") or None,
        check=request.args.get("check") or None,
        q=request.args.get("q") or None,
        status=request.args.get("status") or None,
        scope=request.args.get("scope") or request.args.get("pod") or None,
        category=request.args.get("category") or None,
        source=request.args.get("source") or None,
        confidence=request.args.get("confidence") or None,
    )
    ai_state = (request.args.get("ai_state") or "").strip() or None
    ai_verdict = (request.args.get("ai_verdict") or "").strip() or None
    if not ai_state and not ai_verdict:
        res = scan_svc.list_findings(**kwargs, limit=limit, offset=offset)
        _attach_ai("static", res.get("items") or [], "fingerprint")
        return jsonify(res)
    # AI 结果在独立 SQLite 库，跨库无法 JOIN：取有界全集后过滤再分页
    allres = scan_svc.list_findings(**kwargs, limit=5000, offset=0)
    items = _attach_ai("static", allres.get("items") or [], "fingerprint")
    filtered = [r for r in items
                if _ai_match(r.get("ai"), ai_state, ai_verdict)]
    return jsonify({"items": filtered[offset:offset + limit],
                    "total": len(filtered), "limit": limit, "offset": offset})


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
    guard = _acquire_scan_guard()
    if guard is None:
        return jsonify({"ok": False, "started": False, "error": "已有巡检在跑，请稍候"}), 409

    def _bg():
        try:
            # The guard already holds the same cross-process scan_svc lock;
            # calling run_scan() here would try to acquire it a second time
            # and skip every manual scan.
            res = scan_svc._run_scan_locked(kinds=kinds, trigger=f"manual:{actor}")
            audit.record("api_scan_run",
                         detail=f"total={res.get('total')} new={res.get('new')}",
                         actor=actor)
        except Exception:
            log.exception("manual scan failed")
        finally:
            _release_scan_guard(guard)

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
    import quarantine
    return quarantine.dto(row)


def _quarantine_error(fn):
    try:
        return fn()
    except (ValueError, KeyError) as e:
        return jsonify({"error": str(e)}), 400
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403


_CREDENTIAL_DISPOSITIONS = {"open", "acknowledged", "false_positive", "rotated"}


def _credential_scope(row):
    scope = str(row.get("scope") or "platform")
    if scope == "platform":
        return "platform", ""
    if scope.startswith("external:"):
        return "external", scope
    return "pod", scope


def _credential_dto(row, quarantine_rows=()):
    """Public location projection. Only metadata and redacted events leave here."""
    scope_kind, group = _credential_scope(row)
    kind = str(row.get("key_type") or "private")
    path = str(row.get("file") or "")
    source = _platform_source(path)
    certificate = kind.startswith("certificate")
    review = source or certificate
    present = bool(row.get("present"))
    disposition = str(row.get("disposition") or row.get("location_disposition") or "open")
    state = ("needs_review" if row.get("historical") else
             "present" if present else "missing")
    severity = "info" if certificate else "medium" if review else "high"
    title = ("证书材料（需复核）" if certificate else
             "平台源码匹配（需复核）" if source else
             "私钥暴露（内容已脱敏）")
    advice = ("确认是否为检测器源码或证书样例；证书不等于可盗用私钥。" if review else
              "人工复核并按位置处置；隔离不等于密钥已轮换，平台不会自动删除或轮换。")
    events = row.get("events") or []
    missing = [e.get("created_at") for e in events
               if e.get("event_type") == "missing" and e.get("created_at")]
    qrow = None
    for candidate in quarantine_rows:
        evidence = candidate.get("evidence") or {}
        if (row.get("location_id") in (evidence.get("location_ids") or []) or
                row.get("fingerprint") in (evidence.get("exposure_ids") or [])):
            qrow = candidate
            break
    qdto = _quarantine_dto(qrow) if qrow else None
    effect = "none"
    if qdto and qdto["status"] == "active" and qdto["containment"]["safe"]:
        effect = "active"
    elif qdto and qdto["status"] not in ("draft", "released"):
        effect = "pending" if qdto["containment"]["pending"] else "failed"
    # Location is context, not proof of compromise. SSH agents legitimately keep
    # private keys under .ssh; public samples and platform source are not leaks.
    basename = os.path.basename(path)
    public_material = (basename.endswith(".pub") or
                       basename.endswith((".pem", ".crt", ".cer")) and
                       not credential_exposure._key_file(basename))
    source_literal = _platform_source(path)
    expected_ssh = scope_kind == "pod" and "/.ssh/" in path and not source_literal
    suspicious_location = not review and not expected_ssh
    risk = "context" if review or public_material else "expected" if expected_ssh else "review"
    risk_label = ("需人工复核" if review else "公开/证书材料" if public_material else
                  "常规 SSH 密钥" if expected_ssh else "异常位置，需复核")
    return {
        "credential_id": row.get("fingerprint"),
        "credential_ref": row.get("fingerprint"),
        "location_id": row.get("location_id"),
        "version": row.get("version", 1),
        "group": group or None,
        "scope": row.get("scope"),
        "scope_kind": scope_kind,
        "scope_name": group or row.get("scope"),
        "path": path,
        "line": row.get("line") or 0,
        "key_type": kind,
        "encrypted": bool(row.get("encrypted")),
        "state": state,
        "present": present,
        "disposition": disposition,
        "first_seen": row.get("first_seen") or 0,
        "last_seen": row.get("last_seen") or 0,
        "missing_since": min(missing) if missing else None,
        "severity": severity,
        "risk": risk,
        "risk_label": risk_label,
        "title": title,
        "advice": advice,
        "historical": bool(row.get("historical")),
        "quarantine_id": qdto["id"] if qdto else None,
        "quarantine_effect": effect,
        "containment": qdto["containment"] if qdto else "none",
    }


@security_bp.route("/credentials", methods=["GET"])
@require_auth(min_role="super")
def credentials():
    import credential_exposure
    import quarantine
    try:
        limit = min(200, max(1, int(request.args.get("limit", 50))))
        offset = max(0, int(request.args.get("offset", 0)))
        state = request.args.get("state", "")
        if state not in ("", "present", "missing", "needs_review"):
            return jsonify({"error": "无效存在状态"}), 400
        filters = {
            "scope": (request.args.get("scope") or request.args.get("group") or "").strip() or None,
            "present": {"present": 1, "missing": 0}.get(state),
            "state": state or None,
            "disposition": (request.args.get("disposition") or "").strip() or None,
            "historical": None,
            "q": (request.args.get("q") or "").strip() or None,
            "key_type": (request.args.get("key_type") or "").strip() or None,
            "fingerprint": (request.args.get("fingerprint") or "").strip() or None,
            "credential_ref": (request.args.get("credential_ref") or "").strip() or None,
            "risk": (request.args.get("risk") or "").strip() or None,
        }
        if filters["risk"] not in (None, "expected", "review"):
            return jsonify({"error": "无效风险分类"}), 400
        if filters["disposition"] not in (None, *_CREDENTIAL_DISPOSITIONS):
            return jsonify({"error": "无效处置状态"}), 400
        qrows = quarantine.list_for()
        ai_state = (request.args.get("ai_state") or "").strip() or None
        ai_verdict = (request.args.get("ai_verdict") or "").strip() or None
        if ai_state or ai_verdict:
            all_rows, off = [], 0
            while off < 5000:
                page = credential_exposure.list_locations(
                    **filters, limit=1000, offset=off)
                all_rows.extend(page)
                if len(page) < 1000:
                    break
                off += 1000
            all_items = _attach_ai(
                "credential", [_credential_dto(row, qrows) for row in all_rows],
                "location_id")
            filtered = [it for it in all_items
                        if _ai_match(it.get("ai"), ai_state, ai_verdict)]
            items = filtered[offset:offset + limit]
            total = len(filtered)
        else:
            rows = credential_exposure.list_locations(
                **filters, limit=limit, offset=offset)
            total = credential_exposure.count_locations(**filters)
            items = _attach_ai(
                "credential", [_credential_dto(row, qrows) for row in rows],
                "location_id")
        summary = credential_exposure.summary_locations()
        active_ids, failed_ids = set(), set()
        for qrow in qrows:
            evidence = qrow.get("evidence") or {}
            ids = set(evidence.get("location_ids") or []) | set(evidence.get("exposure_ids") or [])
            if qrow.get("status") == "active" and ids:
                active_ids.update(ids)
            elif qrow.get("status") == "failed" and ids:
                failed_ids.update(ids)
        summary["quarantined"] = credential_exposure.count_locations(location_ids=sorted(active_ids))
        summary["quarantine_failed"] = credential_exposure.count_locations(location_ids=sorted(failed_ids))
        coverage_rows = credential_exposure.list_coverage(limit=20)
        for coverage in coverage_rows:
            coverage["complete"] = bool(coverage.get("complete"))
            coverage["truncated"] = bool(coverage.get("truncated"))
        return jsonify({"items": items, "summary": summary,
                        "coverage": {"latest": coverage_rows[0] if coverage_rows else None,
                                     "items": coverage_rows},
                        "total": total, "limit": limit, "offset": offset})
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    except (TypeError, ValueError):
        return jsonify({"error": "无效分页或筛选参数"}), 400


@security_bp.route("/credentials/<location_id>", methods=["GET"])
@require_auth(min_role="super")
def credential_detail(location_id):
    import credential_exposure
    import quarantine
    row = credential_exposure.location_detail(location_id)
    if not row:
        return jsonify({"error": "凭据位置不存在"}), 404
    qrows = quarantine.list_for()
    item = _credential_dto(row, qrows)
    _attach_ai("credential", [item], "location_id")
    linked = []
    for qrow in qrows:
        qdto = _quarantine_dto(qrow)
        evidence = qdto.get("evidence") or {}
        if location_id in (evidence.get("location_ids") or []) or item["credential_id"] in (evidence.get("exposure_ids") or []):
            linked.append(qdto)
    events = [{"id": e.get("id"), "kind": e.get("event_type"),
               "disposition": e.get("disposition"), "scan_id": e.get("scan_id"),
               "ts": e.get("created_at"), "detail": e.get("detail")}
              for e in row.get("events") or []]
    locations = [_credential_dto(loc, qrows) for loc in row.get("same_fingerprint_locations") or []]
    coverage = row.get("latest_coverage") or []
    return jsonify({"item": item, "locations": locations, "events": events,
                    "evidence": {"quarantines": linked}, "coverage": coverage[0] if coverage else None})


@security_bp.route("/credentials/<location_id>/disposition", methods=["POST"])
@require_auth(min_role="super")
def credential_disposition(location_id):
    import credential_exposure
    import quarantine
    import audit
    b = request.get_json(silent=True) or {}
    disposition = str(b.get("disposition") or "")
    reason = str(b.get("reason") or "").strip()
    if disposition not in _CREDENTIAL_DISPOSITIONS:
        return jsonify({"error": "无效处置状态"}), 400
    if not reason:
        return jsonify({"error": "处置原因不能为空"}), 400
    if disposition == "rotated":
        value = b.get("rotated_at")
        try:
            from datetime import datetime, timezone
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if value <= 0:
                    raise ValueError
                datetime.fromtimestamp(value, timezone.utc)
            elif isinstance(value, str) and value.strip():
                datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            else:
                raise ValueError
        except (ValueError, TypeError, OverflowError, OSError):
            return jsonify({"error": "轮换时间必须是有效的 ISO-8601 时间或 epoch 秒"}), 400
    version = b.get("expected_version")
    if not isinstance(version, int):
        return jsonify({"error": "缺少有效版本号，请刷新后重试"}), 400
    actor = current_username() or "unknown"
    detail = f"reason={reason[:300]}"
    if b.get("rotated_at"):
        detail += f"; rotated_at={str(b['rotated_at'])[:80]}"
    try:
        credential_exposure.set_disposition(
            location_id, disposition, actor=actor, detail=detail,
            expected_version=version)
    except KeyError:
        return jsonify({"error": "凭据位置不存在"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    audit.record("security_credential_disposition",
                 detail=f"location={location_id} disposition={disposition} version={version}",
                 actor=actor)
    row = credential_exposure.location_detail(location_id)
    return jsonify({"item": _credential_dto(row, quarantine.list_for())})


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
    row = quarantine.create(name, target, idempotency_key=b.get("idempotency_key"),
                            actor=current_username() or "unknown", reason=reason,
                            options=target, exposure_ids=b.get("exposure_ids"),
                            location_ids=b.get("location_ids"))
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
    row = quarantine.update_draft(qid, target, reason=b.get("reason"),
                                  exposure_ids=b.get("exposure_ids"))
    return jsonify(_quarantine_dto(row))


@security_bp.route("/quarantine-drafts/preview", methods=["POST"])
@require_auth(min_role="super")
def preview_quarantine_draft():
    import quarantine
    b = request.get_json(silent=True) or {}
    name = str(b.get("group") or b.get("pod") or "").strip()
    return jsonify(quarantine.preview(name, b.get("options") or {},
                                      evidence=quarantine.evidence_snapshot(
                                          name, b.get("exposure_ids"), b.get("location_ids"))))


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
    row = _quarantine_error(lambda: quarantine.confirm(
        qid, idempotency_key=key, expected_generation=old["generation"],
        snapshot_hash=b.get("snapshot_hash")))
    if isinstance(row, tuple): return row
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
    b = request.get_json(silent=True) or {}
    reason = str(b.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "重试原因不能为空"}), 400
    row = _quarantine_error(lambda: quarantine.retry(qid, reason))
    if isinstance(row, tuple): return row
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
    reason = str(b.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "解除原因不能为空"}), 400
    row = _quarantine_error(lambda: quarantine.release(
        qid, reason, expected_generation=old["generation"]))
    if isinstance(row, tuple): return row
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
    if isinstance(findings, dict):
        finding_items = findings.get("items", [])
    else:
        finding_items = findings
    try:
        import podwatch
        patrol = podwatch.get_profile(name)
    except Exception:
        patrol = {}
    return jsonify({"pod": name, "findings": {"items": finding_items},
                    "patrol": patrol or {},
                    "quarantine": quarantine.pod_security(name),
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
    _attach_ai("pod", out, "pod")
    ai_state = (request.args.get("ai_state") or "").strip() or None
    ai_verdict = (request.args.get("ai_verdict") or "").strip() or None
    if ai_state or ai_verdict:
        out = [p for p in out if _ai_match(p.get("ai"), ai_state, ai_verdict)]
    flagged = [p for p in out if p["hygiene"]]
    out.sort(key=lambda p: -(p["home_mb"] or 0))
    return jsonify({"pods": out, "flagged": len(flagged)})