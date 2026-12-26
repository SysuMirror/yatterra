#!/usr/bin/env python3
"""ARTEX AI 工作台本地状态库（SQLite）。

只保存**结论与元数据**：findings 快照（标题/分类/摘要等展示字段）、AI 标签、
人工覆盖、内容 hash、任务标签/ARTEX 分类同步状态、任务→仓库映射、issue 记录、
后台 run 队列、lease 与设置。原始 evidence / report 绝不落库（只在内存中用于
分类与渲染）。

并发：WAL + busy_timeout + 短事务；每个操作独立连接，不跨线程共享连接。
"""
import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid

import siteconf

_INIT_LOCK = threading.Lock()
_INIT_PATHS = set()


def db_path():
    return (os.environ.get("YATTERRA_ARTEX_AI_DB")
            or getattr(siteconf, "ARTEX_AI_DB", "")
            or siteconf.path("artex_ai", "state.db"))


def _connect():
    p = db_path()
    d = os.path.dirname(p)
    if d and not os.path.isdir(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(p, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


_SCHEMA = """
CREATE TABLE IF NOT EXISTS artex_findings (
  finding_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL DEFAULT '',
  task_name TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  vulnclass TEXT NOT NULL DEFAULT '',
  severity TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  assets TEXT NOT NULL DEFAULT '[]',
  ts TEXT NOT NULL DEFAULT '',
  list_hash TEXT NOT NULL DEFAULT '',
  report_hash TEXT,
  report_state TEXT NOT NULL DEFAULT 'unused',
  first_seen REAL NOT NULL DEFAULT 0,
  last_seen REAL NOT NULL DEFAULT 0,
  gone_at REAL,
  ai_key TEXT,
  ai_state TEXT NOT NULL DEFAULT 'new',
  ai_stage TEXT,
  ai_error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try REAL,
  ai_category TEXT,
  ai_sub_tags TEXT,
  ai_confidence REAL,
  ai_reason TEXT,
  ai_is_code_issue INTEGER,
  ai_worth_issue INTEGER,
  ai_issue_title TEXT,
  ai_issue_summary TEXT,
  ai_model TEXT,
  prompt_version TEXT,
  ai_at REAL,
  ov_category TEXT,
  ov_sub_tags TEXT,
  ov_reason TEXT,
  ov_by TEXT,
  ov_at REAL
);
CREATE INDEX IF NOT EXISTS idx_artex_findings_task ON artex_findings(task_id);
CREATE INDEX IF NOT EXISTS idx_artex_findings_ai_state ON artex_findings(ai_state);

CREATE TABLE IF NOT EXISTS artex_tasks (
  task_id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  goal TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  paused INTEGER NOT NULL DEFAULT 0,
  category_id TEXT,
  category_name TEXT NOT NULL DEFAULT '',
  agg_category TEXT,
  agg_counts TEXT,
  agg_reason TEXT,
  synced_name TEXT,
  synced_category_id TEXT,
  sync_state TEXT NOT NULL DEFAULT '',
  sync_error TEXT,
  updated_at REAL NOT NULL DEFAULT 0,
  synced_at REAL
);

CREATE TABLE IF NOT EXISTS artex_task_repos (
  task_id TEXT PRIMARY KEY,
  mode TEXT NOT NULL DEFAULT 'auto',
  repo TEXT,
  evidence TEXT,
  candidates TEXT,
  updated_by TEXT,
  updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS artex_issues (
  finding_id TEXT PRIMARY KEY,
  repo TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'queued',
  marker TEXT NOT NULL DEFAULT '',
  title TEXT,
  body TEXT,
  title_hash TEXT,
  body_hash TEXT,
  issue_number INTEGER,
  issue_url TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try REAL,
  error TEXT,
  created_at REAL NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_artex_issues_state ON artex_issues(state);

CREATE TABLE IF NOT EXISTS artex_ai_runs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  params TEXT NOT NULL DEFAULT '{}',
  actor TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  total INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  ok INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0,
  summary TEXT,
  error TEXT,
  created_at REAL NOT NULL DEFAULT 0,
  started_at REAL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_artex_runs_status ON artex_ai_runs(status);

CREATE TABLE IF NOT EXISTS artex_ai_leases (
  name TEXT PRIMARY KEY,
  owner TEXT NOT NULL DEFAULT '',
  expires_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS artex_ai_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS artex_repo_maps (
  finding_id TEXT PRIMARY KEY,
  mode TEXT NOT NULL DEFAULT 'auto',
  ov_repo_key TEXT,
  ov_reason TEXT,
  ov_by TEXT,
  ov_at REAL,
  auto_status TEXT,
  auto_repo_key TEXT,
  auto_confidence REAL,
  auto_reason TEXT,
  auto_model TEXT,
  prompt_version TEXT,
  catalog_version TEXT,
  signature TEXT,
  targets TEXT NOT NULL DEFAULT '[]',
  candidates TEXT NOT NULL DEFAULT '[]',
  auto_at REAL,
  error TEXT,
  updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS artex_repo_catalog (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  version TEXT NOT NULL,
  built_at REAL NOT NULL,
  data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artex_issue_drafts (
  finding_id TEXT PRIMARY KEY,
  version INTEGER NOT NULL DEFAULT 1,
  title TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  repo_key TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'editing',
  source_label_hash TEXT,
  source_map_sig TEXT,
  created_by TEXT,
  updated_by TEXT,
  created_at REAL NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL DEFAULT 0,
  send_repo_key TEXT,
  send_marker TEXT,
  send_issue_number INTEGER,
  send_issue_url TEXT,
  send_started_at REAL,
  send_error TEXT,
  sent_at REAL
);

CREATE TABLE IF NOT EXISTS artex_issue_revisions (
  finding_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  repo_key TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  change_summary TEXT,
  feedback_id TEXT,
  model TEXT,
  prompt_version TEXT,
  created_by TEXT,
  created_at REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (finding_id, version)
);

CREATE TABLE IF NOT EXISTS artex_issue_feedback (
  id TEXT PRIMARY KEY,
  finding_id TEXT NOT NULL,
  base_version INTEGER NOT NULL,
  comment TEXT NOT NULL,
  suggested_repo_key TEXT,
  state TEXT NOT NULL DEFAULT 'pending',
  revision_version INTEGER,
  error TEXT,
  created_by TEXT,
  created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_artex_feedback_finding ON artex_issue_feedback(finding_id, created_at);

CREATE TABLE IF NOT EXISTS artex_issue_chat (
  id TEXT PRIMARY KEY,
  finding_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  model TEXT,
  prompt_version TEXT,
  proposal TEXT,
  base_version INTEGER,
  proposal_state TEXT,
  created_by TEXT,
  created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_artex_chat_finding ON artex_issue_chat(finding_id, created_at);
"""


def _ensure():
    p = db_path()
    if p in _INIT_PATHS:
        return
    with _INIT_LOCK:
        if p in _INIT_PATHS:
            return
        conn = _connect()
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()
        _INIT_PATHS.add(p)


@contextlib.contextmanager
def _db():
    _ensure()
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row(r):
    return dict(r) if r is not None else None


def _json_loads(text, default):
    if not text:
        return default
    try:
        v = json.loads(text)
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


# ── 内容 hash ────────────────────────────────────────────────────────────────
def finding_list_hash(item):
    """列表字段的稳定指纹（不含 status/ts，避免状态变化触发重分类）。"""
    payload = {
        "id": str(item.get("finding_id") or item.get("id") or ""),
        "task_id": str(item.get("task_id") or ""),
        "name": str(item.get("name") or ""),
        "vulnclass": str(item.get("vulnclass") or ""),
        "severity": str(item.get("severity") or ""),
        "summary": str(item.get("summary") or ""),
        "evidence": str(item.get("evidence") or ""),
        "assets": item.get("assets") or [],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def _compact_assets(assets):
    out = []
    if isinstance(assets, list):
        for a in assets:
            if isinstance(a, dict):
                out.append({"type": a.get("type", ""),
                            "label": a.get("label") or a.get("url") or a.get("host") or a.get("name") or ""})
            else:
                out.append({"type": "", "label": str(a)})
    return out


def _norm_fid(v):
    return str(v if v is not None else "").strip()


# ── 设置 ─────────────────────────────────────────────────────────────────────
def get_settings():
    with _db() as c:
        return {r["key"]: r["value"] for r in c.execute("SELECT key,value FROM artex_ai_settings")}


def put_settings(values):
    now = time.time()
    with _db() as c:
        for k, v in (values or {}).items():
            c.execute(
                "INSERT INTO artex_ai_settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(k), str(v)))
    return now


# ── 任务快照 ─────────────────────────────────────────────────────────────────
def upsert_task(t):
    task_id = _norm_fid(t.get("id") if t.get("id") is not None else t.get("task_id"))
    if not task_id:
        return
    now = time.time()
    with _db() as c:
        c.execute(
            "INSERT INTO artex_tasks(task_id,name,description,goal,status,paused,"
            "category_id,category_name,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET "
            "name=excluded.name, description=excluded.description, goal=excluded.goal, "
            "status=excluded.status, paused=excluded.paused, "
            "category_id=excluded.category_id, category_name=excluded.category_name, "
            "updated_at=excluded.updated_at",
            (task_id, str(t.get("name") or ""), str(t.get("description") or ""),
             str(t.get("goal") or ""), str(t.get("status") or ""),
             1 if t.get("paused") else 0,
             (str(t["category_id"]) if t.get("category_id") is not None else None),
             str(t.get("category_name") or ""), now))


def get_task(task_id):
    with _db() as c:
        return _row(c.execute("SELECT * FROM artex_tasks WHERE task_id=?",
                              (_norm_fid(task_id),)).fetchone())


def list_tasks():
    with _db() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM artex_tasks ORDER BY CAST(task_id AS INTEGER), task_id")]


def update_task_agg(task_id, category, counts, reason):
    with _db() as c:
        c.execute(
            "UPDATE artex_tasks SET agg_category=?, agg_counts=?, agg_reason=?, updated_at=? "
            "WHERE task_id=?",
            (category, json.dumps(counts or {}, ensure_ascii=False),
             str(reason or ""), time.time(), _norm_fid(task_id)))


def update_task_sync(task_id, category_id=None, category_name=None,
                     synced_name=None, synced_category_id=None,
                     sync_state=None, sync_error=None):
    fields, args = [], []
    mapping = [
        ("category_id", category_id), ("category_name", category_name),
        ("synced_name", synced_name), ("synced_category_id", synced_category_id),
        ("sync_state", sync_state), ("sync_error", sync_error),
    ]
    for k, v in mapping:
        if v is not None:
            fields.append(f"{k}=?")
            args.append(v)
    if synced_name is not None or synced_category_id is not None or sync_state == "synced":
        fields.append("synced_at=?")
        args.append(time.time())
    if not fields:
        return
    args.append(_norm_fid(task_id))
    with _db() as c:
        c.execute(f"UPDATE artex_tasks SET {', '.join(fields)} WHERE task_id=?", args)


# ── findings 快照 ───────────────────────────────────────────────────────────
def upsert_findings(items, now_ts=None):
    """同步一批 ARTEX FindingDTO；返回 {'inserted','changed','unchanged'}。"""
    now = now_ts or time.time()
    stats = {"inserted": 0, "changed": 0, "unchanged": 0}
    with _db() as c:
        for it in items or []:
            fid = _norm_fid(it.get("finding_id") or it.get("id"))
            if not fid:
                continue
            lh = finding_list_hash(it)
            task_id = _norm_fid(it.get("task_id"))
            existing = c.execute("SELECT finding_id,list_hash,ai_state FROM artex_findings "
                                 "WHERE finding_id=?", (fid,)).fetchone()
            meta = (task_id, str(it.get("task_description") or ""), str(it.get("name") or ""),
                    str(it.get("vulnclass") or ""), str(it.get("severity") or ""),
                    str(it.get("status") or ""), str(it.get("summary") or ""),
                    json.dumps(_compact_assets(it.get("assets")), ensure_ascii=False),
                    str(it.get("ts") or ""))
            if existing is None:
                c.execute(
                    "INSERT INTO artex_findings(finding_id,task_id,task_name,name,vulnclass,"
                    "severity,status,summary,assets,ts,list_hash,first_seen,last_seen,"
                    "gone_at,ai_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,'new')",
                    (fid,) + meta + (lh, now, now))
                stats["inserted"] += 1
            else:
                changed = existing["list_hash"] != lh
                c.execute(
                    "UPDATE artex_findings SET task_id=?, task_name=?, name=?, vulnclass=?, "
                    "severity=?, status=?, summary=?, assets=?, ts=?, list_hash=?, "
                    "last_seen=?, gone_at=NULL"
                    + (", ai_state='new', ai_key=NULL, ai_error=NULL, next_try=NULL"
                       if changed else "")
                    + " WHERE finding_id=?",
                    meta + (lh, now, fid))
                stats["changed" if changed else "unchanged"] += 1
    return stats


def mark_gone(seen_ids, now_ts=None):
    """仅在全量同步成功时调用：把不在快照里的 findings 标记为已消失。"""
    seen = {_norm_fid(x) for x in seen_ids}
    now = now_ts or time.time()
    missing = []
    with _db() as c:
        for r in c.execute("SELECT finding_id FROM artex_findings WHERE gone_at IS NULL"):
            if r["finding_id"] not in seen:
                missing.append(r["finding_id"])
        for fid in missing:
            c.execute("UPDATE artex_findings SET gone_at=?, ai_state='new' WHERE finding_id=?",
                      (now, fid))
    return len(missing)


def get_finding(fid):
    with _db() as c:
        return _row(c.execute("SELECT * FROM artex_findings WHERE finding_id=?",
                              (_norm_fid(fid),)).fetchone())


def get_findings_by_ids(ids):
    ids = [_norm_fid(x) for x in ids or [] if _norm_fid(x)]
    if not ids:
        return []
    with _db() as c:
        q = ",".join("?" for _ in ids)
        return [dict(r) for r in c.execute(
            f"SELECT * FROM artex_findings WHERE finding_id IN ({q}) AND gone_at IS NULL", ids)]


def list_finding_ids(limit=500, task_id=None):
    """按 id 顺序返回未消失 findings id（force 重分析用）。"""
    args, where = [], ["gone_at IS NULL"]
    if task_id:
        where.append("task_id=?")
        args.append(_norm_fid(task_id))
    args.append(int(limit))
    with _db() as c:
        rows = c.execute(
            "SELECT finding_id FROM artex_findings WHERE " + " AND ".join(where) +
            " ORDER BY CAST(finding_id AS INTEGER) LIMIT ?", args).fetchall()
    return [r["finding_id"] for r in rows]


def pending_triage_ids(limit=60, now_ts=None, task_id=None):
    now = now_ts or time.time()
    args, where = [], ["gone_at IS NULL"]
    if task_id:
        where.append("task_id=?")
        args.append(_norm_fid(task_id))
    where.append("(ai_state='new' OR (ai_state='failed' AND (next_try IS NULL OR next_try<=?)) "
                 "OR ai_state='queued')")
    args.append(now)
    args.append(int(limit))
    with _db() as c:
        rows = c.execute(
            "SELECT finding_id FROM artex_findings WHERE " + " AND ".join(where) +
            " ORDER BY CAST(finding_id AS INTEGER) LIMIT ?", args).fetchall()
    return [r["finding_id"] for r in rows]


def reconcile_ai_keys(taxonomy_version, prompt_version):
    """按当前分类体系/prompt 版本，把结果过期的 done 行标回 new。"""
    n = 0
    with _db() as c:
        rows = c.execute(
            "SELECT finding_id,list_hash,report_hash,ai_key,ai_state FROM artex_findings "
            "WHERE gone_at IS NULL AND ai_state='done'").fetchall()
        for r in rows:
            expected = f"{r['list_hash'][:24]}:{(r['report_hash'] or '-')[:24]}:" \
                       f"{taxonomy_version}:{prompt_version}"
            if r["ai_key"] != expected:
                c.execute("UPDATE artex_findings SET ai_state='new', ai_key=NULL, "
                          "ai_error=NULL, next_try=NULL WHERE finding_id=?",
                          (r["finding_id"],))
                n += 1
    return n


def set_ai_state(fid, state, error=None, next_try=None, inc_attempt=False, stage=None):
    sets, args = ["ai_state=?"], [state]
    if error is not None or state != "failed":
        sets.append("ai_error=?")
        args.append(error)
    if next_try is not None or state != "failed":
        sets.append("next_try=?")
        args.append(next_try)
    if inc_attempt:
        sets.append("attempts=attempts+1")
    if stage is not None:
        sets.append("ai_stage=?")
        args.append(stage)
    args.append(_norm_fid(fid))
    with _db() as c:
        c.execute(f"UPDATE artex_findings SET {', '.join(sets)} WHERE finding_id=?", args)


def set_ai_result(fid, result, ai_key, model, prompt_version, report_hash=None,
                  report_state=None, now_ts=None):
    """写入 AI 分类结论（不碰人工 override）。"""
    now = now_ts or time.time()
    fields = [
        "ai_key=?", "ai_state='done'", "ai_stage=?", "ai_error=NULL", "next_try=NULL",
        "ai_category=?", "ai_sub_tags=?", "ai_confidence=?", "ai_reason=?",
        "ai_is_code_issue=?", "ai_worth_issue=?", "ai_issue_title=?",
        "ai_issue_summary=?", "ai_model=?", "prompt_version=?", "ai_at=?",
    ]
    args = [
        ai_key, (result.get("stage") or "list"), result.get("category"),
        json.dumps(result.get("sub_tags") or [], ensure_ascii=False),
        float(result.get("confidence") or 0.0), str(result.get("reason") or ""),
        1 if result.get("is_code_issue") else 0,
        1 if result.get("worth_issue") else 0,
        str(result.get("issue_title") or ""),
        str(result.get("issue_summary") or ""),
        str(model or ""), str(prompt_version or ""), now,
    ]
    if report_hash is not None:
        fields.append("report_hash=?")
        args.append(report_hash)
    if report_state is not None:
        fields.append("report_state=?")
        args.append(report_state)
    args.append(_norm_fid(fid))
    with _db() as c:
        c.execute(f"UPDATE artex_findings SET {', '.join(fields)} WHERE finding_id=?", args)


def set_report_state(fid, report_hash=None, report_state=None):
    fields, args = [], []
    if report_hash is not None:
        fields.append("report_hash=?")
        args.append(report_hash)
    if report_state is not None:
        fields.append("report_state=?")
        args.append(report_state)
    if not fields:
        return
    args.append(_norm_fid(fid))
    with _db() as c:
        c.execute(f"UPDATE artex_findings SET {', '.join(fields)} WHERE finding_id=?", args)


def set_override(fid, category, sub_tags, reason, by, now_ts=None):
    with _db() as c:
        c.execute(
            "UPDATE artex_findings SET ov_category=?, ov_sub_tags=?, ov_reason=?, ov_by=?, "
            "ov_at=? WHERE finding_id=?",
            (category, json.dumps(sub_tags or [], ensure_ascii=False),
             str(reason or ""), str(by or ""), now_ts or time.time(), _norm_fid(fid)))


def clear_override(fid):
    with _db() as c:
        c.execute(
            "UPDATE artex_findings SET ov_category=NULL, ov_sub_tags=NULL, ov_reason=NULL, "
            "ov_by=NULL, ov_at=NULL WHERE finding_id=?", (_norm_fid(fid),))


def effective_label(row):
    """生效标签：人工 override 优先于 AI。返回 (category, sub_tags, source)。"""
    if row.get("ov_category"):
        return (row["ov_category"], _json_loads(row.get("ov_sub_tags"), []), "manual")
    if row.get("ai_category"):
        return (row["ai_category"], _json_loads(row.get("ai_sub_tags"), []), "ai")
    return (None, [], "none")


def findings_for_task(task_id):
    with _db() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM artex_findings WHERE task_id=? AND gone_at IS NULL",
            (_norm_fid(task_id),))]


def _view_row(r):
    row = dict(r)
    cat, tags, src = effective_label(row)
    row["effective_category"] = cat
    row["effective_sub_tags"] = tags
    row["label_source"] = src
    row["ai_sub_tags"] = _json_loads(row.get("ai_sub_tags"), [])
    row["ov_sub_tags"] = _json_loads(row.get("ov_sub_tags"), [])
    row["assets"] = _json_loads(row.get("assets"), [])
    return row


def repo_key_parts(repo_key):
    """'gh:Owner/Repo' -> ('github.com','Owner/Repo')；gitee 同理。"""
    key = str(repo_key or "").strip()
    if not key:
        return "", ""
    if ":" in key:
        host, repo = key.split(":", 1)
        host = {"gh": "github.com", "gitee": "gitee.com"}.get(host.lower(), host.lower())
        return host, repo
    return "", key


def effective_repo_map(row):
    """由 artex_repo_maps 行计算生效仓库。返回 dict。"""
    if not row:
        return {"mode": "auto", "repo_key": "", "host": "", "repo": "",
                "source": "none", "status": "unmapped", "confidence": None,
                "reason": "", "candidates": [], "ov_reason": "", "ov_by": ""}
    mode = row.get("mode") or "auto"
    if mode == "none":
        repo_key, source, status = "", "none", "none"
    elif mode == "set":
        repo_key = row.get("ov_repo_key") or ""
        source, status = "manual", ("mapped" if repo_key else "none")
    else:
        if row.get("auto_status") == "mapped" and row.get("auto_repo_key"):
            repo_key, source, status = row.get("auto_repo_key"), "qwen", "mapped"
        else:
            repo_key, source, status = "", "none", row.get("auto_status") or "unmapped"
    host, repo = repo_key_parts(repo_key)
    return {
        "mode": mode, "repo_key": repo_key, "host": host, "repo": repo,
        "source": source, "status": status,
        "confidence": row.get("auto_confidence"), "reason": row.get("auto_reason") or "",
        "auto_status": row.get("auto_status") or "", "auto_repo_key": row.get("auto_repo_key") or "",
        "candidates": _json_loads(row.get("candidates"), []),
        "targets": _json_loads(row.get("targets"), []),
        "ov_reason": row.get("ov_reason") or "", "ov_by": row.get("ov_by") or "",
        "error": row.get("error") or "",
    }


def _enrich_repo_draft(v, raw):
    rm_row = None
    if raw.get("rm_mode") is not None:
        rm_row = {
            "mode": raw.get("rm_mode"), "ov_repo_key": raw.get("rm_ov_repo_key"),
            "ov_reason": raw.get("rm_ov_reason"), "ov_by": raw.get("rm_ov_by"),
            "auto_status": raw.get("rm_auto_status"),
            "auto_repo_key": raw.get("rm_auto_repo_key"),
            "auto_confidence": raw.get("rm_auto_confidence"),
            "auto_reason": raw.get("rm_auto_reason"),
            "candidates": raw.get("rm_candidates"), "targets": raw.get("rm_targets"),
            "error": raw.get("rm_error"),
        }
    rm = effective_repo_map(rm_row)
    v["repo_map"] = rm
    v["mapped_repo"] = rm.get("repo") or ""  # 兼容旧字段（owner/repo）
    v["repo_candidates"] = rm.get("candidates") or []
    if raw.get("d_version") is not None:
        v["draft"] = {
            "version": raw.get("d_version"), "status": raw.get("d_status") or "editing",
            "repo_key": raw.get("d_repo_key") or "", "title": raw.get("d_title") or "",
            "updated_at": raw.get("d_updated_at"),
            "send_issue_number": raw.get("d_send_issue_number"),
            "send_issue_url": raw.get("d_send_issue_url"),
            "send_repo_key": raw.get("d_send_repo_key"),
            "send_error": raw.get("d_send_error"),
        }
    else:
        v["draft"] = None
    return v


def list_findings_view(filters=None, page=1, limit=50):
    filters = filters or {}
    page = max(1, int(page or 1))
    limit = max(1, min(200, int(limit or 50)))
    where = ["f.gone_at IS NULL"]
    args = []

    def eq(col, key):
        v = filters.get(key)
        if v:
            where.append(f"{col}=?")
            args.append(str(v))

    eq("f.task_id", "task")
    eq("f.severity", "severity")
    eq("f.status", "status")
    eq("i.state", "issue_state")
    if filters.get("q"):
        like = f"%{filters['q']}%"
        where.append("(f.name LIKE ? OR f.vulnclass LIKE ? OR f.summary LIKE ? OR f.task_name LIKE ?)")
        args += [like, like, like, like]
    cat = filters.get("category")
    if cat == "unlabeled":
        where.append("COALESCE(NULLIF(f.ov_category,''), f.ai_category) IS NULL")
    elif cat:
        where.append("COALESCE(NULLIF(f.ov_category,''), f.ai_category)=?")
        args.append(str(cat))
    tag = filters.get("sub_tag")
    if tag:
        where.append("COALESCE(NULLIF(f.ov_sub_tags,''), f.ai_sub_tags) LIKE ?")
        args.append(f'%"{tag}"%')
    src = filters.get("source")
    if src == "manual":
        where.append("f.ov_category IS NOT NULL")
    elif src == "ai":
        where.append("f.ov_category IS NULL AND f.ai_category IS NOT NULL")
    elif src == "none":
        where.append("f.ov_category IS NULL AND f.ai_category IS NULL")
    state = filters.get("ai_state")
    if state:
        where.append("f.ai_state=?")
        args.append(str(state))
    issue_state = filters.get("issue_state")
    if issue_state == "none":
        where.append("i.finding_id IS NULL")
    elif issue_state:
        where.append("i.state=?")
        args.append(str(issue_state))
    eff_repo_sql = ("CASE WHEN rm.mode='none' THEN '' WHEN rm.mode='set' "
                    "THEN COALESCE(rm.ov_repo_key,'') WHEN rm.mode='auto' THEN "
                    "CASE WHEN rm.auto_status='mapped' THEN COALESCE(rm.auto_repo_key,'') "
                    "ELSE '' END ELSE '' END")
    repo_state = filters.get("repo_state")
    if repo_state == "mapped":
        where.append(f"({eff_repo_sql}) != ''")
    elif repo_state in ("unmapped", "none"):
        where.append(f"({eff_repo_sql}) = ''")
    elif repo_state == "unidentified":
        where.append("(rm.finding_id IS NULL OR rm.auto_status IS NULL OR rm.auto_status IN ('unknown','error'))")
    draft_state = filters.get("draft_state")
    if draft_state == "none":
        where.append("d.finding_id IS NULL")
    elif draft_state:
        where.append("d.status=?")
        args.append(str(draft_state))
    base = (
        "FROM artex_findings f "
        "LEFT JOIN artex_issues i ON i.finding_id=f.finding_id "
        "LEFT JOIN artex_task_repos r ON r.task_id=f.task_id "
        "LEFT JOIN artex_repo_maps rm ON rm.finding_id=f.finding_id "
        "LEFT JOIN artex_issue_drafts d ON d.finding_id=f.finding_id "
    )
    wsql = " WHERE " + " AND ".join(where)
    with _db() as c:
        total = c.execute("SELECT COUNT(*) AS n " + base + wsql, args).fetchone()["n"]
        rows = c.execute(
            "SELECT f.*, i.repo AS issue_repo, i.state AS issue_state, i.issue_number, "
            "i.issue_url, i.error AS issue_error, i.title AS issue_title_sent, "
            "r.mode AS repo_mode, r.repo AS mapped_repo, r.candidates AS repo_candidates, "
            "rm.mode AS rm_mode, rm.ov_repo_key AS rm_ov_repo_key, "
            "rm.ov_reason AS rm_ov_reason, rm.ov_by AS rm_ov_by, "
            "rm.auto_status AS rm_auto_status, rm.auto_repo_key AS rm_auto_repo_key, "
            "rm.auto_confidence AS rm_auto_confidence, rm.auto_reason AS rm_auto_reason, "
            "rm.candidates AS rm_candidates, rm.targets AS rm_targets, rm.error AS rm_error, "
            "d.version AS d_version, d.status AS d_status, d.repo_key AS d_repo_key, "
            "d.title AS d_title, d.updated_at AS d_updated_at, "
            "d.send_issue_number AS d_send_issue_number, d.send_issue_url AS d_send_issue_url, "
            "d.send_repo_key AS d_send_repo_key, d.send_error AS d_send_error "
            + base + wsql +
            " ORDER BY CASE f.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
            "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END, "
            "CAST(f.finding_id AS INTEGER) DESC LIMIT ? OFFSET ?",
            args + [limit, (page - 1) * limit]).fetchall()
    items = []
    for r in rows:
        raw = dict(r)
        v = _view_row(r)
        v["repo_mode"] = v.get("repo_mode") or "auto"
        v["repo_candidates_legacy"] = _json_loads(v.get("repo_candidates"), [])
        _enrich_repo_draft(v, raw)
        v["issue"] = None
        if v.get("issue_state"):
            v["issue"] = {
                "state": v.pop("issue_state"),
                "repo": v.pop("issue_repo") or "",
                "number": v.pop("issue_number"),
                "url": v.pop("issue_url"),
                "error": v.pop("issue_error"),
            }
        for k in list(v):
            if k.startswith("rm_") or k.startswith("d_"):
                v.pop(k, None)
        items.append(v)
    return {"items": items, "total": total, "page": page, "page_size": limit}


def finding_view(fid):
    with _db() as c:
        r = c.execute(
            "SELECT f.*, t.name AS task_name_live, t.agg_category AS task_agg_category, "
            "i.repo AS issue_repo, i.state AS issue_state, i.issue_number, i.issue_url, "
            "i.error AS issue_error, i.title AS issue_title_sent, i.attempts AS issue_attempts, "
            "rm.mode AS rm_mode, rm.ov_repo_key AS rm_ov_repo_key, "
            "rm.ov_reason AS rm_ov_reason, rm.ov_by AS rm_ov_by, "
            "rm.auto_status AS rm_auto_status, rm.auto_repo_key AS rm_auto_repo_key, "
            "rm.auto_confidence AS rm_auto_confidence, rm.auto_reason AS rm_auto_reason, "
            "rm.candidates AS rm_candidates, rm.targets AS rm_targets, rm.error AS rm_error, "
            "d.version AS d_version, d.status AS d_status, d.repo_key AS d_repo_key, "
            "d.title AS d_title, d.updated_at AS d_updated_at, "
            "d.send_issue_number AS d_send_issue_number, d.send_issue_url AS d_send_issue_url, "
            "d.send_repo_key AS d_send_repo_key, d.send_error AS d_send_error "
            "FROM artex_findings f "
            "LEFT JOIN artex_tasks t ON t.task_id=f.task_id "
            "LEFT JOIN artex_issues i ON i.finding_id=f.finding_id "
            "LEFT JOIN artex_repo_maps rm ON rm.finding_id=f.finding_id "
            "LEFT JOIN artex_issue_drafts d ON d.finding_id=f.finding_id "
            "WHERE f.finding_id=?", (_norm_fid(fid),)).fetchone()
    if r is None:
        return None
    raw = dict(r)
    v = _view_row(r)
    v["task_name_live"] = v.pop("task_name_live") or v.get("task_name") or ""
    _enrich_repo_draft(v, raw)
    if v.get("issue_state"):
        v["issue"] = {"state": v.pop("issue_state"), "repo": v.pop("issue_repo") or "",
                      "number": v.pop("issue_number"), "url": v.pop("issue_url"),
                      "error": v.pop("issue_error"),
                      "attempts": v.pop("issue_attempts") or 0,
                      "title": v.pop("issue_title_sent") or ""}
    else:
        v["issue"] = None
    for k in list(v):
        if k.startswith("rm_") or k.startswith("d_"):
            v.pop(k, None)
    return v


def core_code_unrefined(limit=30):
    """已判为核心代码但只做过列表粗判（未拉报告精判/未设 report_state）的 findings。"""
    with _db() as c:
        rows = c.execute(
            "SELECT finding_id FROM artex_findings WHERE gone_at IS NULL "
            "AND ai_state='done' "
            "AND COALESCE(NULLIF(ov_category,''), ai_category)='core_code' "
            "AND COALESCE(report_state,'unused')='unused' "
            "ORDER BY CAST(finding_id AS INTEGER) LIMIT ?", (int(limit),)).fetchall()
    return [r["finding_id"] for r in rows]


def core_code_candidates_without_issue(limit=30, min_conf=0.7):
    """核心代码类、已完成 AI 判定、尚未建过 issue 行的 findings（自动发 issue 用）。"""
    with _db() as c:
        rows = c.execute(
            "SELECT f.*, t.name AS t_name, t.description AS t_desc, t.goal AS t_goal "
            "FROM artex_findings f "
            "LEFT JOIN artex_issues i ON i.finding_id=f.finding_id "
            "LEFT JOIN artex_tasks t ON t.task_id=f.task_id "
            "WHERE f.gone_at IS NULL AND i.finding_id IS NULL AND f.ai_state='done' "
            "AND COALESCE(NULLIF(f.ov_category,''), f.ai_category)='core_code' "
            "AND f.report_state IN ('fetched','missing') "
            "AND (f.ov_category IS NOT NULL OR "
            " (f.ai_is_code_issue=1 AND f.ai_worth_issue=1 AND f.ai_confidence>=?)) "
            "ORDER BY CAST(f.finding_id AS INTEGER) LIMIT ?",
            (float(min_conf), int(limit))).fetchall()
    return [dict(r) for r in rows]


def finding_counts_by_category():
    """按生效分类统计（不含已消失）。"""
    out = {}
    with _db() as c:
        for r in c.execute(
            "SELECT COALESCE(NULLIF(ov_category,''), ai_category) AS cat, "
            "COUNT(*) AS n, SUM(CASE WHEN ov_category IS NOT NULL THEN 1 ELSE 0 END) AS manual "
            "FROM artex_findings WHERE gone_at IS NULL GROUP BY 1"):
            out[r["cat"] or "unlabeled"] = {"count": r["n"], "manual": r["manual"]}
        states = {}
        for r in c.execute("SELECT ai_state, COUNT(*) AS n FROM artex_findings "
                           "WHERE gone_at IS NULL GROUP BY ai_state"):
            states[r["ai_state"]] = r["n"]
    return out, states


# ── 任务→仓库映射 ───────────────────────────────────────────────────────────
def get_task_repo(task_id):
    with _db() as c:
        r = _row(c.execute("SELECT * FROM artex_task_repos WHERE task_id=?",
                           (_norm_fid(task_id),)).fetchone())
    if r:
        r["evidence"] = _json_loads(r.get("evidence"), [])
        r["candidates"] = _json_loads(r.get("candidates"), [])
    return r


def save_task_repo(task_id, mode, repo, evidence, candidates, by="", resolved_auto=None):
    now = time.time()
    with _db() as c:
        c.execute(
            "INSERT INTO artex_task_repos(task_id,mode,repo,evidence,candidates,updated_by,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
            "mode=excluded.mode, repo=excluded.repo, evidence=excluded.evidence, "
            "candidates=excluded.candidates, updated_by=excluded.updated_by, "
            "updated_at=excluded.updated_at",
            (_norm_fid(task_id), mode, repo or "",
             json.dumps(evidence or [], ensure_ascii=False),
             json.dumps(candidates or [], ensure_ascii=False), str(by or ""), now))


# ── issues ───────────────────────────────────────────────────────────────────
def get_issue(fid):
    with _db() as c:
        return _row(c.execute("SELECT * FROM artex_issues WHERE finding_id=?",
                              (_norm_fid(fid),)).fetchone())


def queue_issue(fid, repo, marker, title, body, now_ts=None):
    """入队/重置一条 issue 记录。已 created/unknown/submitting 的不覆盖。"""
    now = now_ts or time.time()
    with _db() as c:
        cur = c.execute("SELECT * FROM artex_issues WHERE finding_id=?",
                        (_norm_fid(fid),)).fetchone()
        if cur is not None and cur["state"] in ("created", "submitting", "unknown"):
            return dict(cur), False
        h = lambda s: hashlib.sha256((s or "").encode("utf-8")).hexdigest()
        if cur is None:
            c.execute(
                "INSERT INTO artex_issues(finding_id,repo,state,marker,title,body,"
                "title_hash,body_hash,created_at,updated_at) VALUES(?,?, 'queued', ?,?,?,?,?,?,?)",
                (_norm_fid(fid), repo, marker, title, body, h(title), h(body), now, now))
        else:
            c.execute(
                "UPDATE artex_issues SET repo=?, state='queued', marker=?, title=?, body=?, "
                "title_hash=?, body_hash=?, error=NULL, next_try=NULL, updated_at=? "
                "WHERE finding_id=?",
                (repo, marker, title, body, h(title), h(body), now, _norm_fid(fid)))
    return get_issue(fid), True


def queue_issue_raw(fid, repo, state, marker="", title="", body="", error=None):
    """内部使用：记录 blocked 等状态。"""
    now = time.time()
    h = lambda s: hashlib.sha256((s or "").encode("utf-8")).hexdigest()
    with _db() as c:
        cur = c.execute("SELECT state FROM artex_issues WHERE finding_id=?",
                        (_norm_fid(fid),)).fetchone()
        if cur is not None and cur["state"] == "created":
            return
        c.execute(
            "INSERT INTO artex_issues(finding_id,repo,state,marker,title,body,title_hash,body_hash,"
            "error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(finding_id) DO UPDATE SET repo=excluded.repo, state=excluded.state, "
            "marker=excluded.marker, title=excluded.title, body=excluded.body, "
            "title_hash=excluded.title_hash, body_hash=excluded.body_hash, "
            "error=excluded.error, updated_at=excluded.updated_at",
            (_norm_fid(fid), repo or "", state, marker, title, body, h(title), h(body),
             error, now, now))


def claim_issue(fid, now_ts=None):
    now = now_ts or time.time()
    with _db() as c:
        r = c.execute(
            "UPDATE artex_issues SET state='submitting', attempts=attempts+1, updated_at=? "
            "WHERE finding_id=? AND state IN ('queued','failed') "
            "AND (next_try IS NULL OR next_try<=?)",
            (now, _norm_fid(fid), now))
        return r.rowcount > 0


def update_issue(fid, state, number=None, url=None, error=None, next_try=None,
                 title=None, body=None, marker=None, now_ts=None):
    now = now_ts or time.time()
    sets, args = ["state=?", "updated_at=?"], [state, now]
    if number is not None:
        sets.append("issue_number=?")
        args.append(number)
    if url is not None:
        sets.append("issue_url=?")
        args.append(url)
    if error is not None or state in ("created", "queued"):
        sets.append("error=?")
        args.append(error)
    if next_try is not None or state == "created":
        sets.append("next_try=?")
        args.append(next_try)
    if title is not None:
        sets.append("title=?")
        args.append(title)
    if body is not None:
        sets.append("body=?")
        args.append(body)
    if marker is not None:
        sets.append("marker=?")
        args.append(marker)
    args.append(_norm_fid(fid))
    with _db() as c:
        c.execute(f"UPDATE artex_issues SET {', '.join(sets)} WHERE finding_id=?", args)


def issue_queue_due(now_ts=None, limit=20):
    now = now_ts or time.time()
    with _db() as c:
        rows = c.execute(
            "SELECT * FROM artex_issues WHERE state='queued' OR "
            "(state IN ('failed','unknown') AND next_try IS NOT NULL AND next_try<=?) "
            "ORDER BY CASE state WHEN 'queued' THEN 0 ELSE 1 END, updated_at LIMIT ?",
            (now, int(limit))).fetchall()
    return [dict(r) for r in rows]


def issue_counts():
    with _db() as c:
        return {r["state"]: r["n"] for r in c.execute(
            "SELECT state, COUNT(*) AS n FROM artex_issues GROUP BY state")}


# ── runs ─────────────────────────────────────────────────────────────────────
def create_run(kind, params=None, actor=""):
    rid = uuid.uuid4().hex[:12]
    now = time.time()
    with _db() as c:
        c.execute(
            "INSERT INTO artex_ai_runs(id,kind,params,actor,status,created_at) "
            "VALUES(?,?,?,?,'queued',?)",
            (rid, kind, json.dumps(params or {}, ensure_ascii=False), str(actor or ""), now))
        # 只保留最近 200 条
        c.execute("DELETE FROM artex_ai_runs WHERE id NOT IN "
                  "(SELECT id FROM artex_ai_runs ORDER BY created_at DESC LIMIT 200)")
    return get_run(rid)


def get_run(run_id):
    with _db() as c:
        r = _row(c.execute("SELECT * FROM artex_ai_runs WHERE id=?", (str(run_id),)).fetchone())
    if r:
        r["params"] = _json_loads(r.get("params"), {})
    return r


def list_runs(limit=20, active_only=False):
    sql = "SELECT * FROM artex_ai_runs"
    if active_only:
        sql += " WHERE status IN ('queued','running')"
    sql += " ORDER BY created_at DESC LIMIT ?"
    with _db() as c:
        rows = [dict(r) for r in c.execute(sql, (int(limit),))]
    for r in rows:
        r["params"] = _json_loads(r.get("params"), {})
    return rows


def update_run(run_id, **fields):
    allowed = {"status", "total", "done", "ok", "failed", "summary", "error",
               "started_at", "finished_at"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return
    args.append(str(run_id))
    with _db() as c:
        c.execute(f"UPDATE artex_ai_runs SET {', '.join(sets)} WHERE id=?", args)


def fail_stale_runs(now_ts=None):
    """服务启动时把上一次进程遗留的 running run 标为失败（避免 UI 卡在运行中）。"""
    now = now_ts or time.time()
    with _db() as c:
        cur = c.execute(
            "UPDATE artex_ai_runs SET status='failed', finished_at=?, "
            "error=COALESCE(error, '服务重启中断') WHERE status='running'", (now,))
        return cur.rowcount


def claim_next_run():
    """取出最早排队的一条 run 并原子设为 running。"""
    now = time.time()
    with _db() as c:
        r = c.execute("SELECT id FROM artex_ai_runs WHERE status='queued' "
                      "ORDER BY created_at LIMIT 1").fetchone()
        if r is None:
            return None
        rid = r["id"]
        cur = c.execute("UPDATE artex_ai_runs SET status='running', started_at=? "
                        "WHERE id=? AND status='queued'", (now, rid))
        if cur.rowcount == 0:
            return None
    return get_run(rid)


# ── leases ───────────────────────────────────────────────────────────────────
def acquire_lease(name, owner, ttl=120, now_ts=None):
    now = now_ts or time.time()
    with _db() as c:
        c.execute(
            "INSERT INTO artex_ai_leases(name,owner,expires_at) VALUES(?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at "
            "WHERE artex_ai_leases.expires_at<=? OR artex_ai_leases.owner=?",
            (str(name), str(owner), now + ttl, now, str(owner)))
        row = c.execute("SELECT owner,expires_at FROM artex_ai_leases WHERE name=?",
                        (str(name),)).fetchone()
    return bool(row and row["owner"] == str(owner) and row["expires_at"] > now)


def release_lease(name, owner):
    with _db() as c:
        c.execute("DELETE FROM artex_ai_leases WHERE name=? AND owner=?",
                  (str(name), str(owner)))


# ── Finding 级仓库映射 ───────────────────────────────────────────────────────
def get_repo_map(fid):
    with _db() as c:
        r = _row(c.execute("SELECT * FROM artex_repo_maps WHERE finding_id=?",
                           (_norm_fid(fid),)).fetchone())
    if r:
        r["targets"] = _json_loads(r.get("targets"), [])
        r["candidates"] = _json_loads(r.get("candidates"), [])
    return r


def save_repo_map_auto(fid, *, targets, candidates, auto_status,
                       auto_repo_key=None, auto_confidence=None, auto_reason=None,
                       auto_model=None, prompt_version=None, catalog_version=None,
                       signature=None, error=None, now_ts=None):
    """写入 qwen 自动识别结果（不动人工 override）。"""
    now = now_ts or time.time()
    fid = _norm_fid(fid)
    tj = json.dumps(targets or [], ensure_ascii=False)
    cj = json.dumps(candidates or [], ensure_ascii=False)
    with _db() as c:
        exists = c.execute("SELECT finding_id FROM artex_repo_maps WHERE finding_id=?",
                           (fid,)).fetchone()
        if exists is None:
            c.execute(
                "INSERT INTO artex_repo_maps(finding_id,mode,targets,candidates,auto_status,"
                "auto_repo_key,auto_confidence,auto_reason,auto_model,prompt_version,"
                "catalog_version,signature,auto_at,error,updated_at) "
                "VALUES(?, 'auto', ?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fid, tj, cj, auto_status, auto_repo_key or "", auto_confidence,
                 auto_reason or "", auto_model or "", prompt_version or "",
                 catalog_version or "", signature or "", now, error, now))
        else:
            c.execute(
                "UPDATE artex_repo_maps SET targets=?, candidates=?, auto_status=?, "
                "auto_repo_key=?, auto_confidence=?, auto_reason=?, auto_model=?, "
                "prompt_version=?, catalog_version=?, signature=?, auto_at=?, error=?, "
                "updated_at=? WHERE finding_id=?",
                (tj, cj, auto_status, auto_repo_key or "", auto_confidence,
                 auto_reason or "", auto_model or "", prompt_version or "",
                 catalog_version or "", signature or "", now, error, now, fid))


def set_repo_map_override(fid, mode, repo_key=None, reason="", by="", now_ts=None):
    mode = str(mode or "").strip()
    if mode not in ("auto", "set", "none"):
        raise ValueError("mode 必须是 auto/set/none")
    fid = _norm_fid(fid)
    now = now_ts or time.time()
    with _db() as c:
        c.execute(
            "INSERT OR IGNORE INTO artex_repo_maps(finding_id,mode,updated_at) "
            "VALUES(?, 'auto', ?)", (fid, now))
        if mode == "auto":
            c.execute(
                "UPDATE artex_repo_maps SET mode='auto', ov_repo_key=NULL, ov_reason=NULL, "
                "ov_by=NULL, ov_at=NULL, updated_at=? WHERE finding_id=?", (now, fid))
        else:
            c.execute(
                "UPDATE artex_repo_maps SET mode=?, ov_repo_key=?, ov_reason=?, ov_by=?, "
                "ov_at=?, updated_at=? WHERE finding_id=?",
                (mode, (repo_key or "") if mode == "set" else "", str(reason or ""),
                 str(by or ""), now, now, fid))
    return get_repo_map(fid)


def list_repo_maps():
    with _db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM artex_repo_maps")]
    for r in rows:
        r["targets"] = _json_loads(r.get("targets"), [])
        r["candidates"] = _json_loads(r.get("candidates"), [])
    return rows


def repo_map_stats():
    with _db() as c:
        rows = c.execute(
            "SELECT f.finding_id, rm.mode, rm.ov_repo_key, rm.auto_status, "
            "rm.auto_repo_key, rm.auto_confidence, rm.candidates, rm.targets "
            "FROM artex_findings f LEFT JOIN artex_repo_maps rm "
            "ON rm.finding_id=f.finding_id WHERE f.gone_at IS NULL").fetchall()
    mapped = unmapped = 0
    statuses = {}
    for r in rows:
        rm_row = None
        if r["mode"] is not None:
            rm_row = {"mode": r["mode"], "ov_repo_key": r["ov_repo_key"],
                      "auto_status": r["auto_status"],
                      "auto_repo_key": r["auto_repo_key"],
                      "auto_confidence": r["auto_confidence"],
                      "candidates": r["candidates"], "targets": r["targets"]}
        eff = effective_repo_map(rm_row)
        if eff.get("repo_key"):
            mapped += 1
        else:
            unmapped += 1
        st = (r["auto_status"] or "unmapped")
        statuses[st] = statuses.get(st, 0) + 1
    return {"total": len(rows), "mapped": mapped, "unmapped": unmapped,
            "statuses": statuses}


def get_repo_catalog():
    with _db() as c:
        r = _row(c.execute("SELECT * FROM artex_repo_catalog WHERE id=1").fetchone())
    if not r:
        return None
    r["data"] = _json_loads(r.get("data"), {})
    return r


def save_repo_catalog(version, data, built_at=None):
    with _db() as c:
        c.execute(
            "INSERT INTO artex_repo_catalog(id,version,built_at,data) VALUES(1,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET version=excluded.version, "
            "built_at=excluded.built_at, data=excluded.data",
            (str(version), built_at or time.time(),
             json.dumps(data or {}, ensure_ascii=False)))


# ── Issue 草稿 / 修订 / 反馈 / 对话 ─────────────────────────────────────────
class DraftConflict(Exception):
    """草稿版本/状态冲突；current 为当前草稿（可能为 None）。"""

    def __init__(self, current=None, message=""):
        super().__init__(message or "草稿已被修改或状态不允许该操作")
        self.current = current


def _draft_dto(row):
    return dict(row) if row is not None else None


def get_draft(fid):
    with _db() as c:
        return _draft_dto(_row(c.execute(
            "SELECT * FROM artex_issue_drafts WHERE finding_id=?",
            (_norm_fid(fid),)).fetchone()))


def add_revision(fid, version, title, body, repo_key, kind,
                 change_summary="", feedback_id=None, model="",
                 prompt_version="", by="", now_ts=None):
    now = now_ts or time.time()
    with _db() as c:
        c.execute(
            "INSERT OR REPLACE INTO artex_issue_revisions(finding_id,version,title,body,"
            "repo_key,kind,change_summary,feedback_id,model,prompt_version,created_by,"
            "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (_norm_fid(fid), int(version), title or "", body or "", repo_key or "",
             kind or "", change_summary or "", feedback_id, model or "",
             prompt_version or "", by or "", now))


def create_draft(fid, title, body, repo_key, source_label_hash="",
                 source_map_sig="", by="", now_ts=None):
    """幂等创建草稿（已存在则直接返回）。返回 (draft, created_bool)。"""
    fid = _norm_fid(fid)
    now = now_ts or time.time()
    with _db() as c:
        c.execute("BEGIN IMMEDIATE")
        cur = c.execute("SELECT * FROM artex_issue_drafts WHERE finding_id=?",
                        (fid,)).fetchone()
        if cur is not None:
            return dict(cur), False
        c.execute(
            "INSERT INTO artex_issue_drafts(finding_id,version,title,body,repo_key,status,"
            "source_label_hash,source_map_sig,created_by,updated_by,created_at,updated_at) "
            "VALUES(?,1,?,?,?,'editing',?,?,?,?,?,?)",
            (fid, title or "", body or "", repo_key or "", source_label_hash or "",
             source_map_sig or "", by or "", by or "", now, now))
        c.execute(
            "INSERT INTO artex_issue_revisions(finding_id,version,title,body,repo_key,kind,"
            "created_by,created_at) VALUES(?,1,?,?,?,'create',?,?)",
            (fid, title or "", body or "", repo_key or "", by or "", now))
        c.commit()
    return get_draft(fid), True


def update_draft(fid, expected_version, title, body, repo_key, kind,
                 change_summary="", feedback_id=None, model="",
                 prompt_version="", by="", now_ts=None,
                 source_label_hash=None, source_map_sig=None):
    """CAS 更新草稿并生成 revision；冲突/状态不允许抛 DraftConflict。"""
    fid = _norm_fid(fid)
    now = now_ts or time.time()
    with _db() as c:
        c.execute("BEGIN IMMEDIATE")
        cur = c.execute("SELECT * FROM artex_issue_drafts WHERE finding_id=?",
                        (fid,)).fetchone()
        if cur is None:
            raise DraftConflict(None, "草稿不存在")
        if int(cur["version"]) != int(expected_version):
            raise DraftConflict(dict(cur), "草稿版本已变化")
        if cur["status"] != "editing":
            raise DraftConflict(dict(cur), f"草稿状态为 {cur['status']}，不能修改")
        newv = int(cur["version"]) + 1
        c.execute(
            "UPDATE artex_issue_drafts SET version=?, title=?, body=?, repo_key=?, "
            "status='editing', updated_by=?, updated_at=?, send_error=NULL, "
            "source_label_hash=COALESCE(?, source_label_hash), "
            "source_map_sig=COALESCE(?, source_map_sig) WHERE finding_id=?",
            (newv, title or "", body or "", repo_key or "", by or "", now,
             source_label_hash, source_map_sig, fid))
        c.execute(
            "INSERT INTO artex_issue_revisions(finding_id,version,title,body,repo_key,kind,"
            "change_summary,feedback_id,model,prompt_version,created_by,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, newv, title or "", body or "", repo_key or "", kind or "manual_edit",
             change_summary or "", feedback_id, model or "", prompt_version or "",
             by or "", now))
        c.commit()
    return get_draft(fid)


def mark_draft_sending(fid, expected_version, repo_key, marker, by=""):
    fid = _norm_fid(fid)
    now = time.time()
    with _db() as c:
        c.execute("BEGIN IMMEDIATE")
        cur = c.execute("SELECT * FROM artex_issue_drafts WHERE finding_id=?",
                        (fid,)).fetchone()
        if cur is None:
            raise DraftConflict(None, "草稿不存在")
        if int(cur["version"]) != int(expected_version):
            raise DraftConflict(dict(cur), "草稿版本已变化")
        if cur["status"] != "editing":
            raise DraftConflict(dict(cur), f"草稿状态为 {cur['status']}")
        c.execute(
            "UPDATE artex_issue_drafts SET status='sending', send_repo_key=?, "
            "send_marker=?, send_started_at=?, send_error=NULL, updated_by=?, "
            "updated_at=? WHERE finding_id=?",
            (repo_key, marker, now, by or "", now, fid))
        c.commit()
    return get_draft(fid)


def finish_draft_send(fid, status, *, error=None, number=None, url=None,
                      repo_key=None, marker=None, title=None, body=None,
                      by="", now_ts=None):
    """更新发送结果；status ∈ editing|sent|unknown。"""
    fid = _norm_fid(fid)
    now = now_ts or time.time()
    with _db() as c:
        sets = ["status=?", "updated_at=?", "updated_by=?"]
        args = [status, now, by or ""]
        if error is not None:
            sets += ["send_error=?"]
            args.append(str(error)[:500])
        if status == "sent":
            sets += ["sent_at=?", "send_error=NULL"]
            args.append(now)
        if number is not None:
            sets += ["send_issue_number=?"]
            args.append(number)
        if url is not None:
            sets += ["send_issue_url=?"]
            args.append(url)
        if repo_key is not None:
            sets += ["send_repo_key=?"]
            args.append(repo_key)
        if marker is not None:
            sets += ["send_marker=?"]
            args.append(marker)
        if title is not None:
            sets += ["title=?"]
            args.append(title)
        if body is not None:
            sets += ["body=?"]
            args.append(body)
        args.append(fid)
        c.execute(f"UPDATE artex_issue_drafts SET {', '.join(sets)} WHERE finding_id=?",
                  args)
    return get_draft(fid)


def list_revisions(fid, limit=100):
    with _db() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM artex_issue_revisions WHERE finding_id=? "
            "ORDER BY version DESC LIMIT ?", (_norm_fid(fid), int(limit)))]


def add_feedback(fid, base_version, comment, suggested_repo_key=None,
                 by="", now_ts=None):
    fid = _norm_fid(fid)
    now = now_ts or time.time()
    fb_id = uuid.uuid4().hex[:12]
    with _db() as c:
        c.execute(
            "INSERT INTO artex_issue_feedback(id,finding_id,base_version,comment,"
            "suggested_repo_key,state,created_by,created_at) "
            "VALUES(?,?,?,?,?,'pending',?,?)",
            (fb_id, fid, int(base_version), str(comment), suggested_repo_key,
             by or "", now))
    return fb_id


def update_feedback(fb_id, state, revision_version=None, error=None):
    with _db() as c:
        c.execute(
            "UPDATE artex_issue_feedback SET state=?, revision_version=?, error=? "
            "WHERE id=?",
            (state, revision_version, (str(error)[:500] if error else None), fb_id))


def list_feedback(fid, limit=50):
    with _db() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM artex_issue_feedback WHERE finding_id=? "
            "ORDER BY created_at DESC LIMIT ?", (_norm_fid(fid), int(limit)))]


def add_chat_message(fid, role, content, model="", prompt_version="",
                     proposal=None, base_version=None, proposal_state=None,
                     by="", now_ts=None):
    fid = _norm_fid(fid)
    now = now_ts or time.time()
    mid = uuid.uuid4().hex[:12]
    pj = json.dumps(proposal, ensure_ascii=False) if proposal else None
    with _db() as c:
        c.execute(
            "INSERT INTO artex_issue_chat(id,finding_id,role,content,model,"
            "prompt_version,proposal,base_version,proposal_state,created_by,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (mid, fid, role, str(content or ""), model or "", prompt_version or "",
             pj, base_version, proposal_state, by or "", now))
    return get_chat_message(mid)


def _chat_dto(row):
    r = dict(row) if row is not None else None
    if r is not None:
        r["proposal"] = _json_loads(r.get("proposal"), {}) if r.get("proposal") else None
    return r


def get_chat_message(mid):
    with _db() as c:
        r = _row(c.execute("SELECT * FROM artex_issue_chat WHERE id=?", (str(mid),)).fetchone())
    return _chat_dto(r)


def list_chat(fid, limit=100):
    with _db() as c:
        rows = c.execute(
            "SELECT * FROM artex_issue_chat WHERE finding_id=? "
            "ORDER BY created_at ASC, id ASC LIMIT ?", (_norm_fid(fid), int(limit))).fetchall()
    return [_chat_dto(r) for r in rows]


def update_chat_proposal_state(mid, state):
    with _db() as c:
        c.execute("UPDATE artex_issue_chat SET proposal_state=? WHERE id=?", (state, str(mid)))


def obsolete_chat_proposals(fid, except_id=None):
    """草稿变更后，把旧版本上的 open proposal 标为 obsolete。"""
    with _db() as c:
        if except_id:
            c.execute("UPDATE artex_issue_chat SET proposal_state='obsolete' "
                      "WHERE finding_id=? AND proposal_state='open' AND id!=?",
                      (_norm_fid(fid), str(except_id)))
        else:
            c.execute("UPDATE artex_issue_chat SET proposal_state='obsolete' "
                      "WHERE finding_id=? AND proposal_state='open'", (_norm_fid(fid),))
