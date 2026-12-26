#!/usr/bin/env python3
"""安全巡检 AI 工作台本地状态库（SQLite）。

为 暴露与隔离 / Pod 巡逻与画像 / 静态安全检查 三个面板保存 AI 评估结论、
人工覆盖、AI 对话与后台批量任务。只保存结论与脱敏元数据，不存原始凭据内容。
并发：WAL + busy_timeout + 短事务；每个操作独立连接。
"""
import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid

import siteconf

_INIT_LOCK = threading.Lock()
_INIT_PATHS = set()


class ActiveRunError(RuntimeError):
    def __init__(self, run):
        self.run = run
        super().__init__("已有分析任务在运行")


def db_path():
    return (os.environ.get("YATTERRA_SECURITY_AI_DB")
            or siteconf.path("security_ai", "state.db"))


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
CREATE TABLE IF NOT EXISTS sec_ai_analysis (
  module TEXT NOT NULL,
  item_id TEXT NOT NULL,
  sig TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'new',
  verdict TEXT NOT NULL DEFAULT '',
  severity TEXT NOT NULL DEFAULT '',
  confidence REAL,
  reason TEXT NOT NULL DEFAULT '',
  advice TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}',
  model TEXT NOT NULL DEFAULT '',
  prompt_version TEXT NOT NULL DEFAULT '',
  error TEXT,
  analyzed_at REAL,
  ov_verdict TEXT,
  ov_severity TEXT,
  ov_reason TEXT,
  ov_by TEXT,
  ov_at REAL,
  updated_at REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (module, item_id)
);

CREATE TABLE IF NOT EXISTS sec_ai_chat (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  module TEXT NOT NULL,
  item_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  proposal TEXT,
  proposal_state TEXT,
  base_ref TEXT,
  model TEXT,
  created_by TEXT,
  created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sec_ai_chat_item ON sec_ai_chat(module, item_id, id);

CREATE TABLE IF NOT EXISTS sec_ai_runs (
  id TEXT PRIMARY KEY,
  module TEXT NOT NULL,
  params TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',
  total INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  ok INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0,
  summary TEXT,
  error TEXT,
  requested_by TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL DEFAULT 0,
  started_at REAL,
  finished_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sec_ai_runs_active
  ON sec_ai_runs(module) WHERE status IN ('queued', 'running');
"""


def _init():
    p = db_path()
    if p in _INIT_PATHS:
        return
    with _INIT_LOCK:
        if p in _INIT_PATHS:
            return
        d = os.path.dirname(p)
        if d and not os.path.isdir(d):
            os.makedirs(d, mode=0o700, exist_ok=True)
        with contextlib.closing(_connect()) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()
        _INIT_PATHS.add(p)


@contextlib.contextmanager
def _tx():
    _init()
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _loads(s, fallback):
    if s in (None, ""):
        return fallback
    try:
        return json.loads(s)
    except Exception:
        return fallback


def _analysis_view(row, with_data=False):
    if not row:
        return None
    d = dict(row)
    data = _loads(d.pop("data", None), {})
    ov = d.get("ov_verdict") or ""
    ai_v = d.get("verdict") or ""
    d["ai_verdict"] = ai_v or None
    d["ai_severity"] = d.get("severity") or None
    d["verdict"] = ov or ai_v or None
    d["severity"] = (d.get("ov_severity") or d.get("severity") or None) if ov else (d.get("severity") or None)
    d["reason"] = (d.get("ov_reason") if ov and d.get("ov_reason") else d.get("reason")) or ""
    d["override"] = bool(ov)
    if with_data:
        d["data"] = data if isinstance(data, dict) else {}
    else:
        d.pop("data", None)
    return d


def get_analysis(module, item_id, with_data=True):
    _init()
    with contextlib.closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM sec_ai_analysis WHERE module=? AND item_id=?",
            (module, str(item_id))).fetchone()
    return _analysis_view(row, with_data=with_data) if row else None


def map_for(module, item_ids=None):
    """item_id → 分析摘要（列表徽章用，不含 data）。"""
    _init()
    with contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM sec_ai_analysis WHERE module=?", (module,)).fetchall()
    out = {}
    ids = None if item_ids is None else {str(x) for x in item_ids}
    for row in rows:
        item_id = row["item_id"]
        if ids is not None and item_id not in ids:
            continue
        v = _analysis_view(row, with_data=False)
        if v is None:
            continue
        v.pop("ov_reason", None)
        out[item_id] = v
    return out


def save_analysis(module, item_id, *, sig, verdict, severity, confidence, reason,
                  advice, data=None, model="", prompt_version="", analyzed_at=None):
    now = analyzed_at or time.time()
    with _tx() as conn:
        conn.execute(
            """INSERT INTO sec_ai_analysis
                 (module, item_id, sig, state, verdict, severity, confidence, reason,
                  advice, data, model, prompt_version, error, analyzed_at, updated_at)
               VALUES (?,?,?,'done',?,?,?,?,?,?,?,?,NULL,?,?)
               ON CONFLICT(module, item_id) DO UPDATE SET
                 sig=excluded.sig, state='done', verdict=excluded.verdict,
                 severity=excluded.severity, confidence=excluded.confidence,
                 reason=excluded.reason, advice=excluded.advice, data=excluded.data,
                 model=excluded.model, prompt_version=excluded.prompt_version,
                 error=NULL, analyzed_at=excluded.analyzed_at,
                 updated_at=excluded.updated_at""",
            (module, str(item_id), sig or "", verdict or "", severity or "",
             confidence, reason or "", advice or "",
             json.dumps(data or {}, ensure_ascii=False)[:12000], model or "",
             prompt_version or "", now, now))


def save_failure(module, item_id, *, sig, error, model=""):
    now = time.time()
    with _tx() as conn:
        conn.execute(
            """INSERT INTO sec_ai_analysis
                 (module, item_id, sig, state, model, error, updated_at)
               VALUES (?,?,?,'failed',?,?,?)
               ON CONFLICT(module, item_id) DO UPDATE SET
                 sig=excluded.sig, state='failed', model=excluded.model,
                 error=excluded.error, updated_at=excluded.updated_at""",
            (module, str(item_id), sig or "", model or "", str(error)[:600], now))


def set_override(module, item_id, verdict, reason, by="", severity=None):
    now = time.time()
    with _tx() as conn:
        cur = conn.execute(
            """UPDATE sec_ai_analysis
                  SET ov_verdict=?, ov_severity=?, ov_reason=?, ov_by=?, ov_at=?,
                      updated_at=?
                WHERE module=? AND item_id=?""",
            (verdict or "", severity or None, str(reason or "")[:500], by or "",
             now, now, module, str(item_id)))
        if cur.rowcount == 0:
            conn.execute(
                """INSERT INTO sec_ai_analysis
                     (module, item_id, state, ov_verdict, ov_severity, ov_reason,
                      ov_by, ov_at, updated_at)
                   VALUES (?,?,'done',?,?,?,?,?,?)""",
                (module, str(item_id), verdict or "", severity or None,
                 str(reason or "")[:500], by or "", now, now))


def clear_override(module, item_id):
    now = time.time()
    with _tx() as conn:
        conn.execute(
            """UPDATE sec_ai_analysis
                  SET ov_verdict=NULL, ov_severity=NULL, ov_reason=NULL,
                      ov_by=NULL, ov_at=NULL, updated_at=?
                WHERE module=? AND item_id=?""",
            (now, module, str(item_id)))


def counts(module):
    _init()
    with contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT state, verdict, ov_verdict, error FROM sec_ai_analysis WHERE module=?",
            (module,)).fetchall()
    states, verdicts = {}, {}
    overrides = 0
    for r in rows:
        st = r["state"] or "new"
        states[st] = states.get(st, 0) + 1
        v = r["ov_verdict"] or r["verdict"] or ""
        if v:
            verdicts[v] = verdicts.get(v, 0) + 1
        if r["ov_verdict"]:
            overrides += 1
    return {"total": len(rows), "states": states, "verdicts": verdicts,
            "overrides": overrides}


# ── AI 对话 ─────────────────────────────────────────────────────────────────
def _chat_view(row, with_proposal=True):
    if not row:
        return None
    d = dict(row)
    d["proposal"] = _loads(d.get("proposal"), None) if with_proposal else None
    return d


def add_chat(module, item_id, role, content, *, proposal=None, base_ref=None,
             model="", by="", proposal_state=None, created_at=None):
    now = created_at or time.time()
    with _tx() as conn:
        cur = conn.execute(
            """INSERT INTO sec_ai_chat
                 (module, item_id, role, content, proposal, proposal_state, base_ref,
                  model, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (module, str(item_id), role, str(content or "")[:8000],
             json.dumps(proposal, ensure_ascii=False) if proposal else None,
             proposal_state, None if base_ref is None else str(base_ref),
             model or "", by or "", now))
        rid = cur.lastrowid
    return get_chat(rid)


def get_chat(message_id):
    _init()
    with contextlib.closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM sec_ai_chat WHERE id=?", (int(message_id),)).fetchone()
    return _chat_view(row) if row else None


def list_chat(module, item_id, limit=80):
    _init()
    limit = max(1, min(200, int(limit)))
    with contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            """SELECT * FROM (
                 SELECT * FROM sec_ai_chat
                  WHERE module=? AND item_id=?
                  ORDER BY id DESC LIMIT ?
               ) ORDER BY id ASC""",
            (module, str(item_id), limit)).fetchall()
    return [_chat_view(r) for r in rows]


def update_chat_proposal_state(message_id, state):
    with _tx() as conn:
        conn.execute("UPDATE sec_ai_chat SET proposal_state=? WHERE id=?",
                     (state, int(message_id)))


# ── 批量 run ────────────────────────────────────────────────────────────────
def _run_view(row):
    if not row:
        return None
    d = dict(row)
    d["params"] = _loads(d.get("params"), {})
    d["summary"] = _loads(d.get("summary"), None)
    return d


def active_run(module=None):
    _init()
    with contextlib.closing(_connect()) as conn:
        if module:
            row = conn.execute(
                "SELECT * FROM sec_ai_runs WHERE module=? AND status IN ('queued','running') "
                "ORDER BY created_at DESC LIMIT 1", (module,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM sec_ai_runs WHERE status IN ('queued','running') "
                "ORDER BY created_at DESC LIMIT 1").fetchone()
    return _run_view(row) if row else None


def create_run(module, params, actor=""):
    """新建 queued run；同模块已有未结束 run 时抛 ActiveRunError。"""
    _init()
    rid = uuid.uuid4().hex[:12]
    now = time.time()
    try:
        with _tx() as conn:
            conn.execute(
                """INSERT INTO sec_ai_runs
                     (id, module, params, status, requested_by, created_at, updated_at)
                   VALUES (?,?,?,'queued',?,?,?)""",
                (rid, module, json.dumps(params or {}, ensure_ascii=False),
                 actor or "", now, now))
    except sqlite3.IntegrityError:
        raise ActiveRunError(active_run(module))
    return get_run(rid)


def get_run(run_id):
    _init()
    with contextlib.closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM sec_ai_runs WHERE id=?", (run_id,)).fetchone()
    return _run_view(row) if row else None


def update_run(run_id, **fields):
    allowed = {"status", "total", "done", "ok", "failed", "summary", "error",
               "started_at", "finished_at"}
    sets, args = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "summary" and v is not None and not isinstance(v, str):
            v = json.dumps(v, ensure_ascii=False)[:4000]
        sets.append(f"{k}=?")
        args.append(v)
    sets.append("updated_at=?")
    args.append(time.time())
    args.append(run_id)
    with _tx() as conn:
        conn.execute(f"UPDATE sec_ai_runs SET {', '.join(sets)} WHERE id=?", args)


def fail_stale_runs(max_age=600):
    cutoff = time.time() - max_age
    with _tx() as conn:
        conn.execute(
            """UPDATE sec_ai_runs
                  SET status='failed', error='任务超时或服务重启',
                      finished_at=?, updated_at=?
                WHERE status IN ('queued','running') AND updated_at < ?""",
            (time.time(), time.time(), cutoff))


def list_runs(limit=20, module=None):
    _init()
    try:
        fail_stale_runs()
    except Exception:
        pass
    limit = max(1, min(100, int(limit)))
    with contextlib.closing(_connect()) as conn:
        if module:
            rows = conn.execute(
                "SELECT * FROM sec_ai_runs WHERE module=? ORDER BY created_at DESC LIMIT ?",
                (module, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sec_ai_runs ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
    return [_run_view(r) for r in rows]
