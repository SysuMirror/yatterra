#!/usr/bin/env python3
"""「定向排查」本地状态库（SQLite）。

为安全巡检页新增的「定向排查」面板保存：一次排查（假设 + 进 Pod 只读取证 + LLM 结论 +
可编辑处置方案）、与该排查的 AI 对话、以及每条处置步骤的执行记录。

只保存结论、脱敏后的证据与命令输出（由服务层负责脱敏/截断），不存密钥明文。
并发：WAL + busy_timeout + 短事务；每个操作独立连接（与 security_ai_store 同款纪律）。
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

# 排查状态：排队 → 取证中 → 综合中 → 完成 / 失败 / 已停止
STATUSES = ("queued", "running", "synthesizing", "done", "failed", "stopped")
STEP_KINDS = ("pod", "host", "manual")


def db_path():
    return (os.environ.get("YATTERRA_SEC_PROBE_DB")
            or siteconf.path("security_probe", "state.db"))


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
CREATE TABLE IF NOT EXISTS sec_probe (
  id             TEXT PRIMARY KEY,
  pod            TEXT NOT NULL,                 -- 组名（UI 身份）
  k8s_pod        TEXT NOT NULL DEFAULT '',      -- 建单时解析的 k8s pod 名（执行前会重新解析）
  direction      TEXT NOT NULL DEFAULT '',      -- 用户填写的排查方向/怀疑
  status         TEXT NOT NULL DEFAULT 'queued',
  verdict        TEXT NOT NULL DEFAULT '',      -- confirmed|likely|uncertain|unlikely|refuted
  severity       TEXT NOT NULL DEFAULT '',
  confidence     REAL,
  summary        TEXT NOT NULL DEFAULT '',
  evidence       TEXT NOT NULL DEFAULT '[]',    -- JSON list<evidence>
  plan           TEXT NOT NULL DEFAULT '[]',    -- JSON list<step>
  plan_md        TEXT NOT NULL DEFAULT '',      -- 可选的自由文本方案（Markdown）
  lanes          TEXT NOT NULL DEFAULT '[]',    -- JSON list<lane>（取证进度快照）
  plan_rev       INTEGER NOT NULL DEFAULT 0,    -- 方案版本（对话建议的新旧判定）
  model          TEXT NOT NULL DEFAULT '',
  prompt_version TEXT NOT NULL DEFAULT '',
  error          TEXT,
  requested_by   TEXT NOT NULL DEFAULT '',
  created_at     REAL NOT NULL DEFAULT 0,
  updated_at     REAL NOT NULL DEFAULT 0,
  started_at     REAL,
  finished_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_sec_probe_created ON sec_probe(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sec_probe_pod ON sec_probe(pod, created_at DESC);

CREATE TABLE IF NOT EXISTS sec_probe_chat (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  probe_id      TEXT NOT NULL,
  role          TEXT NOT NULL,                  -- user|assistant
  content       TEXT NOT NULL DEFAULT '',
  proposed_plan TEXT,                           -- JSON list<step> | NULL
  plan_state    TEXT,                           -- open|applied|obsolete|dismissed|NULL
  base_rev      INTEGER,                        -- 提出建议时的 plan_rev
  model         TEXT,
  created_by    TEXT,
  created_at    REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sec_probe_chat ON sec_probe_chat(probe_id, id);

CREATE TABLE IF NOT EXISTS sec_probe_exec (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  probe_id    TEXT NOT NULL,
  step_idx    INTEGER NOT NULL DEFAULT 0,
  title       TEXT NOT NULL DEFAULT '',
  kind        TEXT NOT NULL DEFAULT 'pod',      -- pod|host|manual
  cmd         TEXT NOT NULL DEFAULT '',         -- 执行时快照（方案随后可被编辑）
  status      TEXT NOT NULL DEFAULT 'running',  -- running|ok|failed|denied|skipped
  layer       TEXT,                             -- 命中的安全闸层级
  ok          INTEGER,
  output      TEXT NOT NULL DEFAULT '',         -- 脱敏 + 截断
  error       TEXT,
  actor       TEXT NOT NULL DEFAULT '',
  started_at  REAL NOT NULL DEFAULT 0,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_sec_probe_exec ON sec_probe_exec(probe_id, id);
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


# ── 排查主记录 ──────────────────────────────────────────────────────────────
_UPDATE_FIELDS = {
    "status", "verdict", "severity", "confidence", "summary", "evidence",
    "plan", "plan_md", "lanes", "model", "prompt_version", "error",
    "started_at", "finished_at", "k8s_pod",
}
_JSON_FIELDS = {"evidence", "plan", "lanes"}


def _row_view(row, full=True):
    if not row:
        return None
    d = dict(row)
    for k in ("evidence", "plan", "lanes"):
        d[k] = _loads(d.get(k), [])
    if not full:
        # 列表视图不返回体量较大的字段
        for k in ("evidence", "plan", "lanes", "plan_md", "summary"):
            d.pop(k, None)
    return d


def create(pod, k8s_pod, direction, actor=""):
    _init()
    pid = uuid.uuid4().hex[:12]
    now = time.time()
    with _tx() as conn:
        conn.execute(
            """INSERT INTO sec_probe
                 (id, pod, k8s_pod, direction, status, requested_by,
                  created_at, updated_at)
               VALUES (?,?,?,?,'queued',?,?,?)""",
            (pid, str(pod), str(k8s_pod or ""), str(direction or "")[:4000],
             actor or "", now, now))
    return get(pid)


def get(probe_id, full=True):
    _init()
    with contextlib.closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM sec_probe WHERE id=?",
                           (str(probe_id),)).fetchone()
    return _row_view(row, full) if row else None


def update(probe_id, **fields):
    sets, args = [], []
    for k, v in fields.items():
        if k not in _UPDATE_FIELDS:
            continue
        if k in _JSON_FIELDS:
            v = json.dumps(v if v is not None else [], ensure_ascii=False)
        sets.append(f"{k}=?")
        args.append(v)
    if not sets:
        return get(probe_id)
    sets.append("updated_at=?")
    args.append(time.time())
    args.append(str(probe_id))
    with _tx() as conn:
        conn.execute(f"UPDATE sec_probe SET {', '.join(sets)} WHERE id=?", args)
    return get(probe_id)


def save_plan(probe_id, steps, plan_md=None):
    """整体替换方案并自增 plan_rev；返回 (plan, plan_rev)。"""
    with _tx() as conn:
        row = conn.execute("SELECT plan_rev FROM sec_probe WHERE id=?",
                           (str(probe_id),)).fetchone()
        if not row:
            return None
        rev = int(row["plan_rev"] or 0) + 1
        sets = ["plan=?", "plan_rev=?", "updated_at=?"]
        args = [json.dumps(steps if steps is not None else [], ensure_ascii=False),
                rev, time.time()]
        if plan_md is not None:
            sets.insert(1, "plan_md=?")
            args.insert(1, str(plan_md))
        args.append(str(probe_id))
        conn.execute(f"UPDATE sec_probe SET {', '.join(sets)} WHERE id=?", args)
    return steps, rev


def delete(probe_id):
    pid = str(probe_id)
    with _tx() as conn:
        conn.execute("DELETE FROM sec_probe WHERE id=?", (pid,))
        conn.execute("DELETE FROM sec_probe_chat WHERE probe_id=?", (pid,))
        conn.execute("DELETE FROM sec_probe_exec WHERE probe_id=?", (pid,))


def list_probes(limit=50, pod=None):
    _init()
    try:
        fail_stale()
    except Exception:
        pass
    limit = max(1, min(200, int(limit)))
    with contextlib.closing(_connect()) as conn:
        if pod:
            rows = conn.execute(
                "SELECT * FROM sec_probe WHERE pod=? ORDER BY created_at DESC LIMIT ?",
                (str(pod), limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sec_probe ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
    return [_row_view(r, full=False) for r in rows]


def fail_stale(max_age=1800):
    """服务重启/崩溃后遗留的 running/synthesizing 行 → failed，避免永远转圈。"""
    cutoff = time.time() - max_age
    with _tx() as conn:
        conn.execute(
            """UPDATE sec_probe
                  SET status='failed', error='任务超时或服务重启', finished_at=?,
                      updated_at=?
                WHERE status IN ('queued','running','synthesizing')
                  AND updated_at < ?""",
            (time.time(), time.time(), cutoff))


def counts():
    _init()
    out = {"total": 0, "by_status": {}, "by_verdict": {}}
    with contextlib.closing(_connect()) as conn:
        for r in conn.execute(
                "SELECT status, COUNT(*) n FROM sec_probe GROUP BY status"):
            out["by_status"][r["status"]] = r["n"]
            out["total"] += r["n"]
        for r in conn.execute(
                "SELECT verdict, COUNT(*) n FROM sec_probe WHERE verdict<>'' GROUP BY verdict"):
            out["by_verdict"][r["verdict"]] = r["n"]
    return out


# ── 对话 ────────────────────────────────────────────────────────────────────
def _chat_view(row):
    if not row:
        return None
    d = dict(row)
    d["proposed_plan"] = _loads(d.get("proposed_plan"), None)
    return d


def add_chat(probe_id, role, content, *, proposed_plan=None, plan_state=None,
             base_rev=None, model="", by="", created_at=None):
    now = created_at or time.time()
    with _tx() as conn:
        cur = conn.execute(
            """INSERT INTO sec_probe_chat
                 (probe_id, role, content, proposed_plan, plan_state, base_rev,
                  model, created_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (str(probe_id), role, str(content or "")[:8000],
             json.dumps(proposed_plan, ensure_ascii=False) if proposed_plan else None,
             plan_state, base_rev, model or "", by or "", now))
        rid = cur.lastrowid
    return get_chat(rid)


def get_chat(message_id):
    _init()
    with contextlib.closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM sec_probe_chat WHERE id=?",
                           (int(message_id),)).fetchone()
    return _chat_view(row) if row else None


def list_chat(probe_id, limit=80):
    _init()
    limit = max(1, min(200, int(limit)))
    with contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            """SELECT * FROM (
                 SELECT * FROM sec_probe_chat WHERE probe_id=?
                  ORDER BY id DESC LIMIT ?
               ) ORDER BY id ASC""",
            (str(probe_id), limit)).fetchall()
    return [_chat_view(r) for r in rows]


def update_chat_plan_state(message_id, state):
    with _tx() as conn:
        conn.execute("UPDATE sec_probe_chat SET plan_state=? WHERE id=?",
                     (state, int(message_id)))


# ── 执行记录 ────────────────────────────────────────────────────────────────
def add_exec(probe_id, step_idx, title, kind, cmd, *, status="running",
             layer=None, actor="", started_at=None):
    now = started_at or time.time()
    with _tx() as conn:
        cur = conn.execute(
            """INSERT INTO sec_probe_exec
                 (probe_id, step_idx, title, kind, cmd, status, layer, actor, started_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (str(probe_id), int(step_idx), str(title or "")[:300], str(kind or "pod"),
             str(cmd or "")[:4000], status, layer, actor or "", now))
        rid = cur.lastrowid
    return get_exec(rid)


def get_exec(exec_id):
    _init()
    with contextlib.closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM sec_probe_exec WHERE id=?",
                           (int(exec_id),)).fetchone()
    return dict(row) if row else None


_EXEC_FIELDS = {"status", "ok", "output", "error", "layer", "finished_at", "cmd"}


def update_exec(exec_id, **fields):
    sets, args = [], []
    for k, v in fields.items():
        if k not in _EXEC_FIELDS:
            continue
        sets.append(f"{k}=?")
        args.append(v)
    if not sets:
        return get_exec(exec_id)
    args.append(int(exec_id))
    with _tx() as conn:
        conn.execute(f"UPDATE sec_probe_exec SET {', '.join(sets)} WHERE id=?", args)
    return get_exec(exec_id)


def list_exec(probe_id, limit=200):
    _init()
    limit = max(1, min(500, int(limit)))
    with contextlib.closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM sec_probe_exec WHERE probe_id=? ORDER BY id ASC LIMIT ?",
            (str(probe_id), limit)).fetchall()
    return [dict(r) for r in rows]
