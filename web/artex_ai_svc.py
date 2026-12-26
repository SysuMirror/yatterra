#!/usr/bin/env python3
"""ARTEX AI 工作台后台服务。

调度器 + 持久化队列 worker：
  * 定时（默认 5 分钟）同步 ARTEX 任务/findings 快照；
  * 用平台原生 LLM 对未标/变更的 findings 做 4 分类 + 细标签（core_code 等）；
  * 聚合并回写任务级标签到 ARTEX task category（不覆盖人工在 ARTEX 选的其他分类）；
  * 对 core_code findings 自动创建 GitHub issue（按 finding 去重、公开仓库脱敏）。
手动 API 只入队 run 并唤醒 worker，不在 HTTP 请求内阻塞等待 LLM/网络。
"""
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import audit
import llm
import siteconf
import artex_ai_store as store
import artex_github
import artex_repos
import artex_svc
import artex_triage as triage

log = logging.getLogger(__name__)

_WAKE = threading.Event()
_START_LOCK = threading.Lock()
_STARTED = False
_TRIAGE_LOCK = threading.Lock()
_OWNER = f"artex-ai-{os.getpid()}"


def wake():
    _WAKE.set()


# ── 设置 ────────────────────────────────────────────────────────────────────
def get_settings():
    auto = bool(getattr(siteconf, "ARTEX_AI_AUTO", True))
    d = {
        "auto_triage": auto,
        "auto_category_sync": auto,
        "auto_issue": auto,
        "interval_s": int(getattr(siteconf, "ARTEX_AI_INTERVAL_S", 300) or 300),
        "batch_size": int(getattr(siteconf, "ARTEX_AI_BATCH_SIZE", 8) or 8),
        "concurrency": int(getattr(siteconf, "ARTEX_AI_CONCURRENCY", 3) or 3),
        "tick_cap": int(getattr(siteconf, "ARTEX_AI_TICK_CAP", 60) or 60),
        "min_auto_confidence": 0.7,
        "repo_min_confidence": float(os.environ.get("YATTERRA_ARTEX_REPO_MIN_CONF", "0.65")),
    }
    for k, v in store.get_settings().items():
        if k in ("auto_triage", "auto_category_sync", "auto_issue"):
            d[k] = v not in ("0", "false", "False", "off", "no", "")
        elif k in ("interval_s", "batch_size", "concurrency", "tick_cap"):
            try:
                d[k] = int(v)
            except (TypeError, ValueError):
                pass
        elif k in ("min_auto_confidence", "repo_min_confidence"):
            try:
                d[k] = float(v)
            except (TypeError, ValueError):
                pass
    d["batch_size"] = max(1, min(20, d["batch_size"]))
    d["concurrency"] = max(1, min(8, d["concurrency"]))
    d["interval_s"] = max(30, d["interval_s"])
    d["tick_cap"] = max(1, min(500, d["tick_cap"]))
    # 自动发 Issue 永久关闭：只允许工作台草稿审核后手动发送
    d["auto_issue"] = False
    return d


def update_settings(patch):
    clean = {}
    for k, v in (patch or {}).items():
        if k == "auto_issue":
            if bool(v):
                raise ValueError("自动发 Issue 已停用，请在工作台草稿审核后手动发送")
            clean[k] = "0"
        elif k in ("auto_triage", "auto_category_sync"):
            clean[k] = "1" if bool(v) else "0"
        elif k in ("interval_s", "batch_size", "concurrency", "tick_cap"):
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} 必须是整数")
            clean[k] = str(n)
        elif k in ("min_auto_confidence", "repo_min_confidence"):
            try:
                f = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} 必须是数字")
            clean[k] = str(max(0.0, min(1.0, f)))
        else:
            raise ValueError(f"未知设置项: {k}")
    store.put_settings(clean)
    return get_settings()


def _model_name():
    try:
        conf = llm.load_conf() or {}
        return str(conf.get("model") or "")
    except Exception:
        return ""


def _expected_key(row, report_hash=None):
    rh = report_hash if report_hash is not None else row.get("report_hash")
    return (f"{str(row.get('list_hash') or '')[:24]}:"
            f"{str(rh or '-')[:24]}:{triage.TAXONOMY_VERSION}:{triage.PROMPT_VERSION}")


# ── 快照同步 ────────────────────────────────────────────────────────────────
def sync_snapshot(now_ts=None):
    now = now_ts or time.time()
    t = artex_svc.list_tasks()
    tasks = t.get("tasks", []) or []
    for task in tasks:
        store.upsert_task(task)
    findings = artex_svc.iter_findings()
    stats = store.upsert_findings(findings, now)
    seen = [str(f.get("finding_id") or f.get("id")) for f in findings]
    gone = store.mark_gone(seen, now)
    stale = store.reconcile_ai_keys(triage.TAXONOMY_VERSION, triage.PROMPT_VERSION)
    return {"tasks": len(tasks), "findings": len(findings), "gone": gone,
            "stale": stale, **stats}


# ── 任务标签聚合 / ARTEX 分类回写 ───────────────────────────────────────────
def recompute_task_agg(task_id):
    rows = store.findings_for_task(task_id)
    agg = triage.aggregate_task_label(rows)
    store.update_task_agg(task_id, agg["category"], agg["counts"], agg["reason"])
    return agg


def sync_task_category(task_id, force=False, actor="system"):
    task_id = str(task_id or "").strip()
    row = store.get_task(task_id)
    if not row:
        return {"ok": False, "task_id": task_id, "error": "任务不存在于本地快照"}
    agg = recompute_task_agg(task_id)
    cat = agg.get("category")
    if not cat:
        return {"ok": True, "skipped": True, "task_id": task_id, "reason": "尚无分类"}
    target_name = triage.TASK_CATEGORY_NAMES.get(cat) or f"YT · {triage.CATEGORY_LABELS.get(cat, cat)}"
    cur_id = str(row.get("category_id") or "")
    cur_name = str(row.get("category_name") or "")
    synced_id = str(row.get("synced_category_id") or "")
    if not force and cur_id and cur_name != target_name and cur_id != synced_id:
        msg = f"ARTEX 任务已有分类「{cur_name or cur_id}」，未覆盖"
        store.update_task_sync(task_id, sync_state="drift", sync_error=msg)
        return {"ok": False, "drift": True, "task_id": task_id, "error": msg}
    try:
        cats = artex_svc.list_task_categories()
        found = None
        for c in cats:
            if str(c.get("name") or "").strip().casefold() == target_name.casefold():
                found = c
                break
        if not found:
            found = artex_svc.find_or_create_task_category(target_name)
        cid = found.get("id")
        if cur_id == str(cid) and cur_name == target_name:
            store.update_task_sync(task_id, synced_name=target_name,
                                   synced_category_id=str(cid), sync_state="synced",
                                   sync_error="")
            return {"ok": True, "task_id": task_id, "category": target_name,
                    "category_id": cid, "already": True}
        resp = artex_svc.patch_task_category(task_id, cid)
        if isinstance(resp, dict) and resp:
            store.upsert_task(resp)
        store.update_task_sync(task_id, category_id=str(cid), category_name=target_name,
                               synced_name=target_name, synced_category_id=str(cid),
                               sync_state="synced", sync_error="")
        audit.record("artex_ai_task_category",
                     detail=f"task={task_id} category={target_name} force={bool(force)}",
                     actor=actor, module="artex_ai")
        return {"ok": True, "task_id": task_id, "category": target_name, "category_id": cid}
    except Exception as e:
        store.update_task_sync(task_id, sync_state="error", sync_error=str(e)[:400])
        return {"ok": False, "task_id": task_id, "error": str(e)}


def sync_all_task_categories(force=False, actor="system"):
    results = []
    for t in store.list_tasks():
        results.append(sync_task_category(t["task_id"], force=force, actor=actor))
    return {"tasks": len(results), "synced": sum(1 for r in results if r.get("ok")),
            "errors": [r for r in results if not r.get("ok")]}


# ── AI 分类 ─────────────────────────────────────────────────────────────────
def _fetch_details(ids, workers=4):
    out = {}

    def one(fid):
        try:
            return fid, artex_svc.finding_detail(fid), None
        except Exception as e:
            return fid, None, str(e)

    if not ids:
        return out
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(ids)))) as ex:
        for fid, detail, err in ex.map(one, ids):
            out[fid] = (detail, err)
    return out


def _case_for(row, detail):
    d = detail if isinstance(detail, dict) else {}
    task_text = " ".join(x for x in (
        d.get("task_description"), row.get("task_name"),
        row.get("task_id") and f"task {row.get('task_id')}") if x)
    return {
        "finding_id": str(row.get("finding_id")),
        "task": task_text,
        "name": d.get("name") or row.get("name") or "",
        "vulnclass": d.get("vulnclass") or row.get("vulnclass") or "",
        "severity": d.get("severity") or row.get("severity") or "",
        "summary": d.get("summary") or row.get("summary") or "",
        "evidence": d.get("evidence") or "",
        "report": d.get("report") or "",
    }


def _run_batches(cases, stage, batch_size, concurrency, user):
    """并发跑一批分类；单批失败时递归拆半。返回 (results, failures)。"""
    results, failures = {}, {}

    def run_batch(b):
        try:
            r = triage.classify_batch(b, stage=stage, user=user)
            missing = [c["finding_id"] for c in b if c["finding_id"] not in r]
            return r, {fid: "模型输出缺失或校验失败" for fid in missing}
        except Exception as e:
            if len(b) <= 1:
                return {}, {b[0]["finding_id"]: str(e)[:300]}
            mid = len(b) // 2
            r1, f1 = run_batch(b[:mid])
            r2, f2 = run_batch(b[mid:])
            r1.update(r2)
            f1.update(f2)
            return r1, f1

    if not cases:
        return results, failures
    batches = [cases[i:i + batch_size] for i in range(0, len(cases), batch_size)]
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
        futs = [ex.submit(run_batch, b) for b in batches]
        for fut in as_completed(futs):
            try:
                r, f = fut.result()
            except Exception as e:  # 理论上 run_batch 不抛
                r, f = {}, {"__batch__": str(e)}
            results.update(r)
            failures.update(f)
    failures.pop("__batch__", None)
    return results, failures


def _store_result(fid, row, res, model, report_hash=None, report_state=None):
    key = _expected_key(row, report_hash)
    store.set_ai_result(fid, res, key, model, triage.PROMPT_VERSION,
                        report_hash=report_hash, report_state=report_state)


def triage_findings(ids=None, task_id=None, force=False, limit=None,
                    actor="system", run_id=None):
    """串行化一轮分类（自动 tick 与手动分析不会同时跑）。"""
    with _TRIAGE_LOCK:
        return _triage_findings_inner(ids=ids, task_id=task_id, force=force,
                                      limit=limit, actor=actor, run_id=run_id)


def _triage_findings_inner(ids=None, task_id=None, force=False, limit=None,
                           actor="system", run_id=None):
    settings = get_settings()
    model = _model_name()
    if ids:
        rows = store.get_findings_by_ids(ids)
    elif force:
        lim = int(limit or settings["tick_cap"])
        rows = store.get_findings_by_ids(
            store.list_finding_ids(limit=lim, task_id=task_id))
    else:
        lim = int(limit or settings["tick_cap"])
        rows = store.get_findings_by_ids(
            store.pending_triage_ids(limit=lim, task_id=task_id))
    total = len(rows)
    if run_id:
        store.update_run(run_id, total=total, done=0)
    if not rows:
        return {"total": 0, "ok": 0, "failed": 0, "synced": 0, "sync_errors": 0}
    rows_by_id = {str(r["finding_id"]): r for r in rows}
    fids = list(rows_by_id)
    details = _fetch_details(fids)
    cases = [_case_for(rows_by_id[fid], (details.get(fid) or (None, None))[0])
             for fid in fids]
    results, failures = _run_batches(
        cases, "list", settings["batch_size"], settings["concurrency"], actor)
    if run_id:
        store.update_run(run_id, total=total, done=len(results))

    stored = {}
    for fid, res in results.items():
        row = rows_by_id.get(fid)
        if not row:
            continue
        res = dict(res)
        res["stage"] = "list"
        _store_result(fid, row, res, model)
        stored[fid] = res

    # 对 core_code 候选/低置信拟发 issue 的做报告精判
    refine_ids = [fid for fid, res in results.items()
                  if res.get("category") == "core_code"
                  or (res.get("worth_issue") and float(res.get("confidence") or 0) < 0.75)]
    refine_cases, missing_report = [], []
    for fid in refine_ids:
        detail = (details.get(fid) or (None, None))[0]
        rep = (detail or {}).get("report") if isinstance(detail, dict) else ""
        if rep and str(rep).strip():
            c = _case_for(rows_by_id[fid], detail)
            c["report"] = rep
            refine_cases.append(c)
        else:
            # detail 拿到了但没报告 → missing；detail 本身失败 → failed
            state = "missing" if isinstance(detail, dict) else "failed"
            res = results.get(fid)
            if res and fid in rows_by_id:
                _store_result(fid, rows_by_id[fid], {**res, "stage": "list"},
                              model, report_hash="", report_state=state)
            else:
                store.set_report_state(fid, report_hash="", report_state=state)
            missing_report.append(fid)
    if refine_cases:
        rres, rfail = _run_batches(
            refine_cases, "report", max(1, min(4, settings["batch_size"])),
            settings["concurrency"], actor)
        for fid, res in rres.items():
            row = rows_by_id.get(fid)
            if not row:
                continue
            detail = (details.get(fid) or (None, None))[0] or {}
            rep = detail.get("report") or ""
            rh = hashlib.sha256(rep.encode("utf-8", "replace")).hexdigest()[:24]
            res = dict(res)
            res["stage"] = "report"
            _store_result(fid, row, res, model, report_hash=rh, report_state="fetched")
            stored[fid] = res
        for fid in rfail:
            store.set_report_state(fid, report_state="failed")

    # 失败项记退避
    now = time.time()
    for fid, err in failures.items():
        row = rows_by_id.get(fid)
        if not row:
            continue
        att = int(row.get("attempts") or 0) + 1
        backoff = min(3600, 60 * (2 ** min(att, 6)))
        store.set_ai_state(fid, "failed", error=str(err)[:300],
                           next_try=now + backoff, inc_attempt=True)

    # 受影响任务的聚合与回写
    affected = {rows_by_id[fid]["task_id"] for fid in set(results) | set(failures)
                if fid in rows_by_id and rows_by_id[fid].get("task_id")}
    for tid in affected:
        recompute_task_agg(tid)
    synced, sync_errors = 0, 0
    if settings.get("auto_category_sync"):
        for tid in affected:
            r = sync_task_category(tid, actor=actor)
            if r.get("ok"):
                synced += 1
            else:
                sync_errors += 1

    if settings.get("auto_issue") and stored:
        try:
            enqueue_auto_issues(limit=min(50, max(10, len(stored))), actor=actor)
        except Exception:
            log.exception("enqueue_auto_issues failed")

    if run_id:
        store.update_run(run_id, done=total, ok=len(stored),
                         failed=len(failures))
    return {"total": total, "ok": len(stored), "failed": len(failures),
            "report_missing": len(missing_report), "synced": synced,
            "sync_errors": sync_errors}


# ── GitHub issue ────────────────────────────────────────────────────────────
def _label_from_view(view):
    manual = view.get("label_source") == "manual"
    cat = view.get("effective_category")
    same_as_ai = (not manual) or (view.get("ai_category") == cat)
    return {
        "category": cat,
        "sub_tags": view.get("effective_sub_tags") or [],
        "confidence": 1.0 if manual else view.get("ai_confidence"),
        "reason": view.get("ov_reason") if manual else view.get("ai_reason"),
        "issue_title": (view.get("ai_issue_title") or "") if same_as_ai else "",
        "issue_summary": (view.get("ai_issue_summary") or "") if same_as_ai else "",
        "source": view.get("label_source") or "none",
    }


def _task_for_repo(task_id):
    row = store.get_task(task_id)
    if row:
        return row
    return {"task_id": task_id, "name": "", "description": "", "goal": ""}


def resolve_task_repo(task_id):
    override = store.get_task_repo(task_id)
    task = _task_for_repo(task_id)
    return artex_repos.resolve_task_repo(task, override)


def ensure_issue(fid, repo=None, custom_title=None, custom_body=None, actor="system"):
    """渲染并入队一条 issue（auto/manual 共用）。已 created/unknown/submitting 则不动。"""
    fid = str(fid)
    view = store.finding_view(fid)
    if not view:
        return {"ok": False, "state": "missing", "error": "finding 不存在"}
    existing = store.get_issue(fid)
    if existing and existing.get("state") in ("created", "submitting", "unknown"):
        return {"ok": existing["state"] == "created", "state": existing["state"],
                "repo": existing.get("repo"), "url": existing.get("issue_url"),
                "number": existing.get("issue_number"),
                "error": existing.get("error")}
    repo = artex_repos.normalize_github_repo(repo) if repo else None
    if not repo:
        res = resolve_task_repo(view.get("task_id") or "")
        repo = res.get("repo") or ""
    if not repo:
        # 不落 blocked 行：等用户补上仓库映射后，自动 tick 会重新选中并创建 issue
        return {"ok": False, "state": "unmapped", "error": "未映射 GitHub 仓库"}
    task_row = _task_for_repo(view.get("task_id") or "")
    label = _label_from_view(view)
    repo_meta = artex_github.repo_info(repo)
    rendered = artex_github.render_issue(
        view, task_row, label, repo_meta,
        custom_title=custom_title, custom_body=custom_body)
    if rendered.get("blocked"):
        err = "; ".join(rendered["blocked"])[:400]
        store.queue_issue_raw(fid, repo, "blocked", marker=rendered["marker"],
                              title=rendered.get("title") or "",
                              body=rendered.get("body") or "", error=err)
        return {"ok": False, "state": "blocked", "repo": repo, "error": err,
                "warnings": rendered.get("warnings") or []}
    row, _ = store.queue_issue(fid, repo, rendered["marker"],
                               rendered["title"], rendered["body"])
    wake()
    return {"ok": True, "state": row.get("state"), "repo": repo,
            "finding_id": fid, "warnings": rendered.get("warnings") or []}


def enqueue_auto_issues(limit=30, actor="system"):
    # 自动发 issue 已永久关闭：发送只能通过 issue 草稿审核接口手动触发
    return {"queued": 0, "skipped": "auto issue disabled (manual draft review only)"}


def process_issue_queue(limit=20):
    processed = created = failed = 0
    for row in store.issue_queue_due(limit=limit):
        fid = row["finding_id"]
        if row.get("state") == "unknown":
            found = None
            try:
                found = artex_github.find_issue_by_marker(row.get("repo") or "",
                                                          row.get("marker") or "")
            except Exception:
                log.exception("find_issue_by_marker failed")
            if found:
                store.update_issue(fid, "created", number=found.get("number"),
                                   url=found.get("url"))
                created += 1
            else:
                store.update_issue(fid, "unknown", error=row.get("error"),
                                   next_try=time.time() + 300)
            processed += 1
            continue
        if not row.get("repo"):
            store.update_issue(fid, "blocked", error="未映射 GitHub 仓库")
            processed += 1
            failed += 1
            continue
        if triage.secret_scan(row.get("title") or "") or \
                triage.secret_scan(row.get("body") or ""):
            store.update_issue(fid, "blocked", error="标题/正文含疑似敏感信息")
            processed += 1
            failed += 1
            continue
        if not store.claim_issue(fid):
            continue
        res = artex_github.create_issue(row.get("repo") or "",
                                        row.get("title") or "",
                                        row.get("body") or "")
        processed += 1
        if res.get("ok"):
            store.update_issue(fid, "created", number=res.get("number"),
                               url=res.get("url"))
            created += 1
            audit.record("artex_ai_issue_created",
                         detail=f"finding={fid} repo={row.get('repo')} "
                                f"issue={res.get('number')}",
                         actor="artex-ai", module="artex_ai")
        elif res.get("ambiguous") or (res.get("status") or 0) >= 500:
            store.update_issue(fid, "unknown",
                               error=str(res.get("error") or "创建超时/5xx")[:400],
                               next_try=time.time() + 90)
            failed += 1
        elif res.get("status") == 429 or res.get("retry_after"):
            wait = int(res.get("retry_after") or 300)
            store.update_issue(fid, "failed",
                               error=str(res.get("error") or "rate limited")[:400],
                               next_try=time.time() + max(30, wait))
            failed += 1
        else:
            store.update_issue(fid, "failed",
                               error=str(res.get("error") or "GitHub 拒绝")[:400],
                               next_try=None)
            failed += 1
    return {"processed": processed, "created": created, "failed": failed}


def issue_preview(fid, repo=None):
    view = store.finding_view(str(fid))
    if not view:
        return {"ok": False, "error": "finding 不存在"}
    norm = artex_repos.normalize_github_repo(repo) if repo else None
    resolved = resolve_task_repo(view.get("task_id") or "")
    target_repo = norm or resolved.get("repo") or ""
    label = _label_from_view(view)
    task_row = _task_for_repo(view.get("task_id") or "")
    out = {"ok": True, "finding_id": str(fid), "label": label,
           "task_id": view.get("task_id"), "repo": target_repo,
           "repo_mapping": resolved}
    if not target_repo:
        out.update({"blocked": ["未映射 GitHub 仓库"], "warnings": []})
        return out
    meta = artex_github.repo_info(target_repo)
    rendered = artex_github.render_issue(view, task_row, label, meta)
    out.update(rendered)
    out["ok"] = True
    return out


# ── run 执行 ────────────────────────────────────────────────────────────────
def _notify_run(run, res, ok=True):
    actor = (run or {}).get("actor") or ""
    if not actor or actor == "system":
        return
    try:
        import cert_alerts
        rid = run.get("id")
        kind = run.get("kind")
        title = "ARTEX AI 分析完成" if ok else "ARTEX AI 任务失败"
        body = (f"类型={kind} " + json.dumps(res or {}, ensure_ascii=False)[:200])
        cert_alerts.notify_user(
            actor, f"artex-ai-run-{rid}", "agent-done", title, body,
            url="/ops/scan?ai=1", urgency="normal" if ok else "high")
    except Exception:
        log.debug("notify run failed", exc_info=True)


def _run_auto(run_id=None):
    settings = get_settings()
    summary = {}
    try:
        summary["sync"] = sync_snapshot()
    except Exception as e:
        summary["sync"] = {"error": str(e)}
        log.warning("artex auto sync failed: %s", e)
    if settings.get("auto_triage") and not summary["sync"].get("error"):
        try:
            summary["triage"] = triage_findings(limit=settings["tick_cap"],
                                                 actor="system", run_id=run_id)
        except Exception as e:
            summary["triage"] = {"error": str(e)}
            log.warning("artex auto triage failed: %s", e)
        try:
            backlog = store.core_code_unrefined(limit=30)
            if backlog:
                summary["refine"] = triage_findings(ids=backlog, force=True,
                                                     actor="system")
        except Exception as e:
            summary["refine"] = {"error": str(e)}
            log.warning("artex refine backlog failed: %s", e)
    if settings.get("auto_category_sync") and not summary["sync"].get("error"):
        try:
            summary["category"] = sync_all_task_categories(actor="system")
        except Exception as e:
            summary["category"] = {"error": str(e)}
    if settings.get("auto_issue"):
        try:
            summary["issue_auto"] = enqueue_auto_issues(limit=30, actor="system")
        except Exception as e:
            summary["issue_auto"] = {"error": str(e)}
    try:
        summary["issue"] = process_issue_queue(limit=20)
    except Exception as e:
        summary["issue"] = {"error": str(e)}
        log.warning("artex issue queue failed: %s", e)
    return summary


def execute_run(run):
    rid = run["id"]
    kind = run["kind"]
    params = run.get("params") or {}
    actor = run.get("actor") or "system"
    store.update_run(rid, status="running", started_at=time.time())
    try:
        if kind == "sync":
            res = sync_snapshot()
        elif kind == "triage":
            res = triage_findings(
                ids=params.get("ids"), task_id=params.get("task_id"),
                force=bool(params.get("force")), limit=params.get("limit"),
                actor=actor, run_id=rid)
        elif kind == "category":
            if params.get("task_id"):
                res = sync_task_category(params["task_id"],
                                         force=bool(params.get("force")), actor=actor)
            else:
                res = sync_all_task_categories(force=bool(params.get("force")),
                                               actor=actor)
        elif kind == "issue":
            res = process_issue_queue(limit=int(params.get("limit") or 20))
        elif kind == "repo_map":
            import artex_repo_map
            res = artex_repo_map.run_repo_map(
                ids=params.get("ids"), task_id=params.get("task_id"),
                force=bool(params.get("force")), limit=params.get("limit"),
                actor=actor, run_id=rid)
            if isinstance(res, dict):
                store.update_run(rid, total=int(res.get("total") or 0),
                                 done=int(res.get("total") or 0),
                                 ok=int(res.get("ok") or 0),
                                 failed=int(res.get("failed") or 0))
            kind = "_repo_map_done"  # 避免下方 triage 专用的进度覆盖
        elif kind == "auto":
            res = _run_auto(rid)
            if isinstance(res, dict):
                tr = res.get("triage") or {}
                store.update_run(rid, total=int(tr.get("total") or 0),
                                 done=int(tr.get("total") or 0),
                                 ok=int(tr.get("ok") or 0),
                                 failed=int(tr.get("failed") or 0))
        else:
            res = {"error": f"未知 run 类型: {kind}"}
        store.update_run(rid, status="finished", finished_at=time.time(),
                         summary=json.dumps(res, ensure_ascii=False)[:2000])
        if kind == "triage" and isinstance(res, dict):
            store.update_run(rid, total=int(res.get("total") or 0),
                             done=int(res.get("total") or 0),
                             ok=int(res.get("ok") or 0),
                             failed=int(res.get("failed") or 0))
        _notify_run(run, res, ok=True)
        return res
    except Exception as e:
        log.exception("artex ai run %s failed", rid)
        store.update_run(rid, status="failed", finished_at=time.time(),
                         error=str(e)[:500])
        _notify_run(run, {"error": str(e)}, ok=False)
        return {"error": str(e)}


# ── 后台循环 ────────────────────────────────────────────────────────────────
def _issue_loop():
    """独立处理 issue 队列，避免被长时间分类 run 阻塞（手动发 issue 即时响应）。"""
    while True:
        try:
            if store.issue_queue_due(limit=1):
                process_issue_queue(limit=10)
        except Exception:
            log.exception("artex issue loop failed")
        time.sleep(2.0)


def _worker_loop():
    try:
        interval = max(30, int(get_settings().get("interval_s") or 300))
    except Exception:
        interval = 300
    last_auto = time.time() - interval + 12  # 启动后约 12s 进入首次自动 tick
    auto_thread = None

    def _auto_job():
        try:
            run = store.create_run("auto", {}, "system")
            store.update_run(run["id"], status="running", started_at=time.time())
            execute_run({**run, "status": "running"})
        except Exception:
            log.exception("artex auto job failed")

    while True:
        try:
            while True:
                run = store.claim_next_run()
                if not run:
                    break
                execute_run(run)
            settings = get_settings()
            now = time.time()
            interval = max(30, int(settings.get("interval_s") or 300))
            auto_on = any(settings.get(k) for k in
                          ("auto_triage", "auto_category_sync", "auto_issue"))
            if auto_on and now - last_auto >= interval and \
                    (auto_thread is None or not auto_thread.is_alive()):
                last_auto = now
                auto_thread = threading.Thread(target=_auto_job, name="artex-ai-auto",
                                               daemon=True)
                auto_thread.start()
        except Exception:
            log.exception("artex ai worker error")
        _WAKE.wait(timeout=2.0)
        _WAKE.clear()


def start():
    global _STARTED
    with _START_LOCK:
        if _STARTED:
            return False
        _STARTED = True
    try:
        store.fail_stale_runs()
    except Exception:
        log.debug("fail_stale_runs failed", exc_info=True)
    threading.Thread(target=_worker_loop, name="artex-ai-worker", daemon=True).start()
    threading.Thread(target=_issue_loop, name="artex-ai-issues", daemon=True).start()
    return True


# ── 查询辅助（API 用） ──────────────────────────────────────────────────────
def overview():
    cats, states = store.finding_counts_by_category()
    tasks = store.list_tasks()
    cat_out = {c: {"count": (cats.get(c) or {}).get("count", 0),
                   "manual": (cats.get(c) or {}).get("manual", 0),
                   "label": triage.CATEGORY_LABELS[c]}
               for c in triage.CATEGORIES}
    runs = store.list_runs(limit=10)
    active = [r for r in runs if r.get("status") in ("queued", "running")]
    return {
        "categories": cat_out,
        "unlabeled": (cats.get("unlabeled") or {}).get("count", 0),
        "ai_states": states,
        "issues": store.issue_counts(),
        "tasks_total": len(tasks),
        "settings": get_settings(),
        "github": artex_github.auth_status(),
        "runs": runs,
        "active_runs": active,
        "subtitle_breakdown": triage.SUBTAG_LABELS,
        "subtags": triage.SUBTAGS,
        "category_labels": triage.CATEGORY_LABELS,
        "repo_mapping": store.repo_map_stats(),
        "auto_issue_available": False,
    }


def tasks_view():
    out = []
    for t in store.list_tasks():
        rows = store.findings_for_task(t["task_id"])
        agg = triage.aggregate_task_label(rows)
        # 若本地聚合与存储不一致，以实时为准（不在这里写库）
        repo = resolve_task_repo(t["task_id"])
        out.append({
            "task_id": t["task_id"], "name": t.get("name") or "",
            "description": t.get("description") or "", "goal": t.get("goal") or "",
            "status": t.get("status") or "", "paused": bool(t.get("paused")),
            "category_id": t.get("category_id"), "category_name": t.get("category_name") or "",
            "agg_category": agg.get("category"), "agg_counts": agg.get("counts"),
            "agg_reason": agg.get("reason"),
            "sync_state": t.get("sync_state") or "",
            "sync_error": t.get("sync_error") or "",
            "synced_name": t.get("synced_name") or "",
            "synced_category_id": t.get("synced_category_id") or "",
            "repo": {"mode": repo.get("mode"), "repo": repo.get("repo"),
                     "evidence": repo.get("evidence") or [],
                     "candidates": repo.get("candidates") or [],
                     "notes": repo.get("notes") or []},
            "findings_total": len(rows),
        })
    return {"tasks": out}
