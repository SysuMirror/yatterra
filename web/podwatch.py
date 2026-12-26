#!/usr/bin/env python3
"""Per-pod code-change watcher + project-profile maintainer.

A daemon thread periodically walks each running pod's persistent home
(hostPath: <GROUP_DATA_ROOT>/<name>/home — the web process runs as root, so it
reads it directly, no exec needed), builds a manifest of code-relevant files,
and diffs it against the previous sweep. When something changed it asks the
configured LLM (llm_conf.get_active(), i.e. whatever is selected in
开发→LLM 配置) to summarize *what changed* and to maintain a per-pod
"项目画像" (what the project inside that container does). Large changes /
first-time pods escalate to a subagent that inspects the container in place.

The rendered profile is also written to the insight cache key
"insight:pod:<name>" (via kvcache) so the Pod detail AI-insight panel shows it
instantly — that is the fix for the detail page reusing the list page's
cluster-wide insight.

Architecture mirrors insight.py / metrics.py: single daemon thread started on
import, idempotent, swallows all errors, survives worker recycling
(gunicorn workers=1 + max_requests → exactly one thread; app.py imports this
module for its side effect).

State layout (under <platform root>/podwatch/):
  state/<pod>.json     {relpath: [size, mtime, sha1]}  (previous manifest)
  profiles/<pod>.json  structured profile + recent-change ring
  profiles/<pod>.md    human-readable rendering
"""
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time

import siteconf
import runtime_config
import locks

log = logging.getLogger(__name__)

# ── tunables ───────────────────────────────────────────────────
INTERVAL = 600                 # seconds between sweeps (10 min)
INSIGHT_TTL = 3600             # per-pod insight cache TTL (> INTERVAL)
_MAX_FILE = 256 * 1024         # skip files bigger than this for hashing/reading
_MAX_FILES = 8000              # per-pod cap on tracked files
_MAX_CTX = 14000               # max chars of change context fed to the LLM
_MAX_MAP_CTX = 2200            # max chars of podcode code map fed to the LLM
_DIFF_LINES = 120              # max unified-diff lines per modified file
_HEAD_LINES = 60               # max lines shown for a new file
_BIG_CHANGE = 5                # >= this many changed files → deep-scan eligible
_DEEP_SCAN = True              # allow subagent deep scans
_DEEP_MAX_PER_CYCLE = 1        # bound subagent cost per sweep
_PROFILE_HISTORY = 20          # recent-change entries kept per pod
# 小变更 debounce：改一行就烧一次 LLM 是最大的浪费源。变更量（文件数+字节）低于
# 阈值、且距上次成功分析不足 _DEBOUNCE_S 时，本轮不调 LLM 也不写 state ——
# 下轮 diff 会把累积变更一起算，攒到静默期/超时/变更变大后一次性分析。
# 首次/强制/上次失败重试不受 debounce 影响。
_SMALL_FILES = 3               # 变更文件总数（含删除）低于此 → 小变更
_SMALL_BYTES = 2048            # 变更字节总量低于此 → 小变更
_DEBOUNCE_S = 1800             # 上次分析后该时长内的小变更全部推迟
# ── 进程巡检（kubectl exec ps 快照 + diff）─────────────────────
# 代码巡检只看文件；进程层此前完全盲区（supervisor 只管拉起，没人看里面在跑啥）。
# 每轮 sweep 在 pod 里跑一次 `ps`，与前次快照比对 comm 集合：
#   - diff 拼进 LLM context（分析发生时 LLM 能看到进程变动）；
#   - 出现**存活超过 _PROC_STABLE_S 的新进程**且距上次进程告警足够久，才单独
#     触发一次分析（短命进程/每轮重排的 pid 噪声不触发，ps 只按 CPU 排序）。
_PROC_TOP_N = 20               # ps 快照保留的行数（按 CPU 排序）
_PROC_STABLE_S = 300           # 新进程存活超过此秒数才算「稳定出现」
_PROC_ALERT_MIN_S = 1800       # 两次进程触发分析之间的最小间隔
# ── 资源卫生巡检（home 目录不规范使用检测）──────────────────────
# 纯确定性检查（du/find，不烧 LLM）：权重/大缓存/大归档塞 home、home 总量偏大。
# 结果写 prof["hygiene"] 并渲染进画像/insight；只在下次分析发生时附带给 LLM，
# 自身永不触发 LLM。
_HYG_INTERVAL = 6 * 3600       # 每个 pod 的资源卫生检查最小间隔
_HYG_HOME_GB = 20              # home 总量超过此 → 提示
_HYG_CACHE_GB = 2              # .cache 超过此 → 提示
_HYG_WEIGHT_MB = 500           # 单个权重文件超过此 → 提示
_HYG_ARCHIVE_MB = 500          # 单个 zip/tar 超过此 → 提示
_WEIGHT_EXTS = (".safetensors", ".gguf", ".pth", ".ckpt", ".pt", ".onnx",
                ".weights", ".bin", ".engine")
_HYG_TIMEOUT = 180             # du/find 超时（远程/大目录可能慢）

# ── risk → alert bridge tunables ───────────────────────────────
# When the LLM flags a change as high-risk (structured risk_level == "high")
# we push it to the pod's members through pwa_alerts' at-most-once channel
# (same SQLite claim as pod-down alerts). See _high_risk: prose keywords are
# only a fallback for replies that lack a risk_level, never an override of an
# explicit low/none verdict. Set YATTERRA_PODWATCH_RISK_ALERT=0 to disable
# without a redeploy.
RISK_ALERT = os.environ.get("YATTERRA_PODWATCH_RISK_ALERT", "1").strip().lower() not in (
    "0", "false", "no", "off", "")
_RISK_KEYWORDS = (
    "高危", "高风险", "严重", "致命", "崩溃", "数据丢失", "数据泄露", "数据损坏",
    "安全漏洞", "漏洞", "注入", "后门", "木马", "挖矿", "勒索", "提权", "越权",
    "删库", "灾难", "不可逆", "篡改", "泄露",
    "critical", "severe", "high risk", "data loss", "leak", "vulnerab",
    "backdoor", "malware", "ransom", "privilege escal",
)
_RISK_URL = "/pods/{pod}"        # deep-link target for a risk alert
_SUGGEST_URL = "/ops/approvals"  # deep-link target once a remedy is queued

# ── 每-Pod LLM 安全审查（L2 复核 + L3 语义）────────────────────
# podwatch 是平台**唯一的**每-Pod 定时 LLM 引擎，安全审查就搭它的顺风车：
# 在 profile 分析之后，对「本轮有变更 / 首次 / 被强制 / 距上次安全审查超过
# _SEC_TTL」的 Pod 发起一次安全审查——拉该 Pod 在 scan_results.db 里的 L1 静态
# 候选做 L2 复核（判真伪+校准等级→回写），并阅读变更文件做 L3 逻辑级审计
# （越权/IDOR/认证缺失/注入/SSRF/竞态…→以 llm/* 写入同一库）。这样 /ops/scan
# 板与 Pod 详情页都能看到 LLM 结论，且静态层无需自建 LLM 线程。
#   YATTERRA_PODWATCH_SEC=0        关掉安全审查
#   YATTERRA_PODWATCH_SEC_TTL      无变更时的兜底复查间隔秒（默认 24h）
#   YATTERRA_PODWATCH_SEC_MAX      每轮自动 sweep 里最多审查的 Pod 数（成本闸）
SEC_ON = os.environ.get("YATTERRA_PODWATCH_SEC", "1").strip().lower() not in (
    "0", "false", "no", "off", "")
_SEC_TTL = float(os.environ.get("YATTERRA_PODWATCH_SEC_TTL", "86400"))
_SEC_MAX_PER_CYCLE = int(os.environ.get("YATTERRA_PODWATCH_SEC_MAX", "3"))
_SEC_MAX_CTX = 6000            # 送审文件正文的字符上限
_SEC_MAX_FILES = 6             # 送审的变更/新增文件数
_SEC_CAND_LIMIT = 30           # 拉取 L1 候选的上限
_SEC_MAX_FINDINGS = 8          # LLM 每轮最多回写 8 条语义发现
_SEC_AUDIT = True

_BOT_USER = "podwatch-bot"       # synthetic actor for LLM usage / audit / perms

# Profile fields that carry no information. Some models answer the profile
# prompt with a single placeholder letter ("p"/"s"/"e"/"m"); storing those is
# worse than storing nothing — they overwrite a good profile and get rendered
# into the insight panel as "项目：p / 技术栈：s".
_PLACEHOLDER = {"", "-", "?", "n/a", "na", "none", "null", "无", "无。", "未知", "unknown", "todo"}

_ROOT = siteconf.path("podwatch")
_STATE_DIR = os.path.join(_ROOT, "state")
_PROFILE_DIR = os.path.join(_ROOT, "profiles")
# 最近一次代码变更的聚合索引：{pod: {"ts": int, "rel": str, "scan": int}}。
# 列表页要一次拿到所有 pod 的日期，逐个读 profiles/<pod>.json 太贵，故单独
# 维护一个小文件。scheduler 巡检线程与 api 的手动扫描(两个 root 进程)都会读改写，
# 因此写入用跨进程 flock(locks.try_lock)。见 _updated_put()。
_UPDATED_FILE = os.path.join(_ROOT, "updated.json")
_INSIGHT_PREFIX = "insight:pod:"     # → real key yt:insight:pod:<name>

# ── 自动处置档 ─────────────────────────────────────────────────
# 过白名单(_validate_remedy)的 AI 建议命令可自动执行,不再等人工批准,只在
# 审批页留痕过目并照样跑事后核验。分级由 _REMEDY_RULES 的第 3 元决定:
#   off    : 全部只入队等人工批准(旧行为)
#   tiered : 只自动执行可逆/自愈类(rollout restart deploy / supervisorctl restart)
#   all    : 白名单命中的全部自动执行(含 delete pod / systemctl restart yatterra-*)
# 同一 pod 同一条命令在冷却期内只自动执行一次,防「每轮扫描重启一次」的循环。
_AUTO_ENV = "YATTERRA_PODWATCH_AUTO"
_AUTO_COOLDOWN_ENV = "YATTERRA_PODWATCH_AUTO_COOLDOWN"
_AUTO_COOLDOWN_DEFAULT = 7200        # 2h
_AUTO_FILE = os.path.join(_ROOT, "auto_exec.json")
_AUTO_LOCK = threading.Lock()

# Directories that are build artifacts / caches / VCS internals — never code.
# NOTE: do NOT blanket-skip dot-dirs; e.g. .octop/plugins/*/main.py is real code.
_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", "site-packages",
    ".cache", ".npm", ".nvm", ".local", ".ssh", ".vscode-server", ".codex",
    ".copilot", ".harness-browser", ".mypy_cache", ".pytest_cache",
    ".ipynb_checkpoints", "dist", "build", ".next", ".turbo",
    # Runtime churn, never code: log dirs and the browser profile/session tree
    # (ZAP's jbrofuzz logs, firefox profiles.ini / xulstore.json / session
    # checkpoints) used to be walked as if they were source.
    "log", "logs", ".mozilla",
}

# Code / config file types worth tracking.
_INCLUDE_EXT = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".swift", ".scala",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".mm", ".lua", ".sh", ".bash",
    ".zsh", ".fish", ".ps1", ".sql", ".proto", ".graphql",
    ".yaml", ".yml", ".toml", ".ini", ".conf", ".cfg", ".env", ".json",
    ".html", ".htm", ".css", ".scss", ".sass", ".less", ".md", ".rst", ".txt",
    ".dockerfile", ".mk", ".make",
}
_INCLUDE_NAMES = {
    "Dockerfile", "Makefile", "CMakeLists.txt", "requirements.txt",
    "pyproject.toml", "package.json", "go.mod", "Cargo.toml", "Procfile",
    "supervisord.conf", ".env",
}

# 「最后一次代码更改」的口径比 _tracked 更严：只认**程序源码 / 构建清单**，把
# .json/.md/.txt/.ini/.conf/.yaml 等常被程序自动写入的数据/状态/文档/生成配置
# (status.json、keys.json、contents.json、output/*.md、deploy-*.conf…)排除在外，
# 否则一个每轮重写的状态文件会让「代码更新」恒为今天。清单/画像引擎仍用 _tracked。
_CODE_TS_EXT = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".vue", ".svelte",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".swift", ".scala",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".hh", ".m", ".mm", ".lua",
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".sql", ".proto", ".graphql",
    ".html", ".htm", ".css", ".scss", ".sass", ".less", ".toml",
}
_CODE_TS_NAMES = {
    "Dockerfile", "Makefile", "CMakeLists.txt", "requirements.txt",
    "pyproject.toml", "package.json", "go.mod", "Cargo.toml", "Procfile",
}


def _code_ts_tracked(rel):
    """源码口径：rel 是否是「代码」(用于「最后一次代码更改」时间戳)。"""
    fn = rel.replace(os.sep, "/").rsplit("/", 1)[-1]
    if fn in _CODE_TS_NAMES:
        return True
    return os.path.splitext(fn)[1].lower() in _CODE_TS_EXT


# Runtime artifacts that are written continuously and carry no code — log files
# and app/browser session state that happen to have a tracked extension (.txt /
# .json / .ini). They churn on every sweep, so tracking them made a growing log
# look like a code change: the LLM summarised a one-file churn and the risk
# bridge pushed an alert on each rewrite. Matched on the path (not just the
# basename) so a name like "datareporting/state.json" is caught whole.
_RUNTIME_RE = re.compile(
    r"(?i)(?:^|/)("
    r".*[-_.]log\.txt"                    # 07.10.2026-log.txt, foo_log.txt
    r"|profiles\.ini"                     # firefox profile registry
    r"|.*[-_.]state\.json"                # sync_state.json, session-state.json
    r"|state\.json"                       # datareporting/state.json
    r"|(?:sessioncheckpoints|xulstore)\.json"
    r")$"
)

_LOCKS = {}                    # pod -> Lock (per-pod, see _pod_lock)
_LOCKS_GUARD = threading.Lock()
_started = False
_thread = None
# Deep-scan (subagent) budget, enforced only during an automatic sweep so that
# an operator-triggered manual scan is never throttled.
_sweeping = False
_deep_budget = _DEEP_MAX_PER_CYCLE
_sec_budget = _SEC_MAX_PER_CYCLE     # 每轮 sweep 的安全审查预算


def _pod_lock(pod):
    """Per-pod lock so the background sweep and an operator-triggered manual
    scan of *another* pod never block each other (the old single global lock
    serialised everything, so clicking 刷新 in the UI could wait minutes for the
    sweep's current LLM call / deep scan to finish)."""
    with _LOCKS_GUARD:
        lk = _LOCKS.get(pod)
        if lk is None:
            lk = _LOCKS[pod] = threading.Lock()
        return lk


def _deep_allowed():
    """Consume one unit of deep-scan budget. Unlimited outside a sweep."""
    global _deep_budget
    if not _sweeping:
        return True
    if _deep_budget <= 0:
        return False
    _deep_budget -= 1
    return True


def _sec_allowed():
    """Consume one unit of security-review budget. Unlimited outside a sweep
    (an operator-triggered scan is never throttled)."""
    global _sec_budget
    if not _sweeping:
        return True
    if _sec_budget <= 0:
        return False
    _sec_budget -= 1
    return True


# ── paths / state ──────────────────────────────────────────────
def _home(pod):
    """Host path of a pod's persistent home (== /home/cloud in-container)."""
    import groups
    return os.path.join(groups.GROUP_DATA_ROOT, pod, "home")


def _ensure_dirs():
    for d in (_STATE_DIR, _PROFILE_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass


def _state_file(pod):
    return os.path.join(_STATE_DIR, f"{pod}.json")


def _profile_file(pod):
    return os.path.join(_PROFILE_DIR, f"{pod}.json")


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log.warning("podwatch: write %s failed: %s", path, e)
        return False


# ── 最近代码变更聚合索引 (updated.json) ─────────────────────────
def updated_map():
    """Return {pod: {"ts": int, "rel": str, "scan": int}} for the list view.

    Missing/corrupt file → {}. Never raises (the list endpoint must not 500)."""
    d = _read_json(_UPDATED_FILE, {})
    return d if isinstance(d, dict) else {}


def updated_one(pod):
    """Return the {"ts","rel","scan"} entry for *pod*, or None."""
    e = updated_map().get(pod)
    return e if isinstance(e, dict) else None


def _updated_put(pod, ts, rel, scan=None):
    """Merge one pod's latest code-change ts into updated.json.

    Cross-process safe: the scheduler sweep and an api-process manual scan both
    read-modify-write this file, so a module lock is useless — take an flock.
    Per-pod monotonic guard: never overwrite a newer ts with an older one."""
    ts = int(ts)
    entry = {"ts": ts, "rel": rel, "scan": int(scan or time.time())}
    with locks.try_lock("podwatch_updated", timeout=2.0) as ok:
        if not ok:
            return
        m = updated_map()
        cur = m.get(pod)
        if isinstance(cur, dict) and int(cur.get("ts") or 0) >= ts:
            return                                  # a newer value already landed
        m[pod] = entry
        _write_json(_UPDATED_FILE, m)


# ── scanning ───────────────────────────────────────────────────
def _is_code(rel, fname):
    if _RUNTIME_RE.search(rel.replace(os.sep, "/")):
        return False
    if fname in _INCLUDE_NAMES:
        return True
    ext = os.path.splitext(fname)[1].lower()
    return ext in _INCLUDE_EXT


def _tracked(rel):
    """Whether *rel* belongs in the manifest — the same rule the walk applies
    (skip-dir segments + _is_code), usable on a bare path so a previously stored
    manifest can be filtered to match a tightened rule."""
    parts = rel.replace(os.sep, "/").split("/")
    if any(p in _SKIP_DIRS for p in parts[:-1]):
        return False
    return _is_code(rel, parts[-1])


def _sha1(path):
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except Exception:
        return ""


def _scan_manifest(pod, prev):
    """Walk pod home → {rel: [size, mtime, sha1]}.

    Reuses the previous sha1 when size+mtime are unchanged (steady-state sweeps
    don't re-read file contents). Never raises.
    """
    root = _home(pod)
    manifest = {}
    if not os.path.isdir(root):
        return manifest
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fn in filenames:
            if n >= _MAX_FILES:
                break
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            if not _is_code(rel, fn):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size > _MAX_FILE:
                continue
            size, mt = st.st_size, int(st.st_mtime)
            old = prev.get(rel)
            if old and old[0] == size and old[1] == mt:
                sha = old[2]
            else:
                sha = _sha1(full)
            manifest[rel] = [size, mt, sha]
            n += 1
        if n >= _MAX_FILES:
            break
    return manifest


def _diff(old, new):
    added = [k for k in new if k not in old]
    removed = [k for k in old if k not in new]
    modified = [k for k in new if k in old and new[k][2] != old[k][2]]
    return sorted(added), sorted(modified), sorted(removed)


def _small_change(added, modified, removed, manifest, prev_manifest):
    """变更量是否低于 debounce 阈值（文件数 + 字节总量）。"""
    n = len(added) + len(modified) + len(removed)
    if n >= _SMALL_FILES:
        return False
    nbytes = 0
    for rel in list(added) + list(modified):
        nbytes += (manifest.get(rel) or [0])[0]
    for rel in removed:
        nbytes += (prev_manifest.get(rel) or [0])[0]
    return nbytes < _SMALL_BYTES


# ── 进程快照 ───────────────────────────────────────────────────
def _proc_snapshot(pod):
    """One `ps` snapshot inside the pod (kubectl exec). Returns
    [{comm, pid, pcpu, pmem, etimes}] sorted by CPU, or [] on any failure
    (pod down / not scheduled / exec disabled). Never raises."""
    try:
        import groups
        kpod = groups.resolve_pod_name(pod)
        if not kpod:
            return []
        r = groups.kubectl("exec", kpod, "--", "ps", "-eo",
                           "comm,pid,pcpu,pmem,etimes", "--sort=-pcpu",
                           check=False, timeout=15)
        if r.returncode != 0:
            return []
        rows = []
        for ln in r.stdout.splitlines()[1:_PROC_TOP_N + 1]:
            parts = ln.split(None, 4)
            if len(parts) != 5:
                continue
            comm, pid, pcpu, pmem, et = parts
            if comm == "ps":            # the snapshot command itself
                continue
            try:
                rows.append({"comm": comm, "pid": int(pid), "pcpu": float(pcpu),
                             "pmem": float(pmem), "etimes": int(et)})
            except ValueError:
                continue
        return rows
    except Exception:
        return []


def _proc_step(pod, prof):
    """Snapshot processes, diff against the previous snapshot stored in the
    profile. Returns (ctx_lines, alert) — ctx_lines describe new/gone
    processes for the LLM; alert is True when a *new stable* process appeared
    and enough time passed since the last process-triggered analysis."""
    rows = _proc_snapshot(pod)
    if not rows:
        # Pod down/unreachable: keep the previous snapshot, don't churn.
        return [], False
    cur = {r["comm"] for r in rows}
    prev = set(prof.get("proc_prev") or [])
    prof["proc_prev"] = sorted(cur)
    prof["proc"] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "n": len(rows),
                    "top": [{"comm": r["comm"], "cpu": r["pcpu"],
                             "mem": r["pmem"], "s": r["etimes"]} for r in rows[:5]]}
    new_rows = [r for r in rows if r["comm"] not in prev and r["etimes"] >= _PROC_STABLE_S]
    gone = sorted(prev - cur)[:8]
    lines = []
    if new_rows:
        lines.append("进程变动（本轮新出现的存活进程）:")
        for r in new_rows[:10]:
            lines.append(f"  + {r['comm']} (pid {r['pid']}, cpu {r['pcpu']}%, "
                         f"mem {r['pmem']}%, 已运行 {r['etimes']}s)")
    if gone:
        lines.append("进程变动（上轮存在、本轮已消失）: " + ", ".join(gone))
    lines.append(f"当前 CPU 前 5 进程: " + ", ".join(
        f"{r['comm']}({r['pcpu']}%)" for r in rows[:5]))
    alert = False
    if new_rows:
        last = float(prof.get("last_proc_ts") or 0)
        if time.time() - last >= _PROC_ALERT_MIN_S:
            alert = True
            prof["last_proc_ts"] = time.time()
    return lines, alert


# ── 资源卫生检查 ────────────────────────────────────────────────
def _hygiene(root, pod=None):
    """Deterministic home-usage check, no LLM. Returns a dict
    {ts, home_mb, top:[(name,mb)], findings:[...]} or None on failure.

    home 总量优先读 usage_meter 的存储快照（全平台唯一采样源，1h 一刷；
    见 usage_store.read_storage_snapshot），拿不到（缺文件/过期/无该组）才
    自己 du 兜底。快照只有 home 总量，子目录 top/.cache 检查仅兜底路径才有。
    """
    def _run(args):
        try:
            r = subprocess.run(args, capture_output=True, text=True,
                               timeout=_HYG_TIMEOUT)
            return r.stdout if r.returncode == 0 else ""
        except Exception:
            return ""
    sizes = {}
    home_mb = None
    if pod:
        try:
            import usage_store
            snap = usage_store.read_storage_snapshot() or {}
            rec = snap.get(pod)
            if isinstance(rec, dict) and "home" in rec:
                home_mb = int(float(rec.get("home") or 0) * 1024)
        except Exception:
            home_mb = None
    if home_mb is None:
        # fallback: one du call: home total + first-level children (incl.
        # .cache). NB: plain `du root root/*` collapses children into the
        # parent total — --max-depth=1 is what actually emits one line per
        # immediate child.
        out = _run(["du", "-m", "--max-depth=1", "--", root])
        for ln in out.splitlines():
            mb, _, path = ln.partition("\t")
            try:
                sizes[os.path.relpath(path, root) or "."] = int(mb)
            except ValueError:
                continue
        if not sizes:
            return None
        home_mb = sizes.get(".", 0)
    top = sorted(((k, v) for k, v in sizes.items() if k != "."),
                 key=lambda x: -x[1])[:5]
    findings = []
    if home_mb >= _HYG_HOME_GB * 1024:
        msg = f"home 目录总量 {home_mb // 1024}GB（阈值 {_HYG_HOME_GB}GB）"
        if top:
            msg += "，大头: " + ", ".join(f"{k} {v // 1024}G" for k, v in top[:3])
        findings.append(msg)
    cache_mb = sizes.get(".cache", 0)
    if cache_mb >= _HYG_CACHE_GB * 1024:
        findings.append(f".cache {cache_mb // 1024}GB（阈值 {_HYG_CACHE_GB}GB，"
                        "建议清理或移出 home）")
    # weight files / big archives, shallow find (metadata walk only)
    fnd = _run(["find", "--", root, "-maxdepth", "3", "-type", "f", "-size",
                f"+{_HYG_WEIGHT_MB}M", "-printf", "%s\t%p\n"])
    hits = []
    for ln in fnd.splitlines():
        sz, _, p = ln.partition("\t")
        try:
            sz = int(sz)
        except ValueError:
            continue
        ext = os.path.splitext(p)[1].lower()
        rel = os.path.relpath(p, root)
        if ext in _WEIGHT_EXTS:
            hits.append((rel, sz))
        elif ext in (".zip", ".tar", ".gz", ".tgz", ".tar.gz", ".xz", ".7z") \
                and sz >= _HYG_ARCHIVE_MB * 1024 * 1024:
            findings.append(f"home 内大归档 {rel} {sz // (1024 * 1024)}MB（应放对象存储）")
    for rel, sz in sorted(hits, key=lambda x: -x[1])[:5]:
        findings.append(f"模型权重在 home: {rel} {sz // (1024 * 1024)}MB"
                        "（应放共享存储/镜像层，避免挤爆节点盘）")
    return {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "home_mb": home_mb,
            "top": top, "findings": findings}


def _hygiene_lines(prof):
    """Short lines for the LLM context / md render from the last hygiene run."""
    hyg = prof.get("hygiene")
    if not isinstance(hyg, dict) or not hyg.get("findings"):
        return []
    return ["资源卫生检查（确定性检查，非 LLM 判断）:"] + \
           [f"  ! {f}" for f in hyg["findings"][:6]]


# ── change context for the LLM ─────────────────────────────────
def _read_text(path, max_bytes=_MAX_FILE):
    try:
        if os.path.getsize(path) > max_bytes:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return None


def _unified(rel, path, max_lines=_DIFF_LINES):
    """Best-effort diff for a modified file: we only kept hashes, not old text,
    so show the current content head instead of a real diff."""
    txt = _read_text(path, 64 * 1024)
    if txt is None:
        return f"  ~ {rel} (binary or too large)"
    lines = txt.splitlines()[:_HEAD_LINES]
    body = "\n".join("    " + ln for ln in lines)
    return f"  ~ {rel}\n{body}"


def _podcode_map(pod):
    """podcode 的压缩代码地图（"" 表示尚未建索引）。只读、尽力而为，绝不抛出。"""
    try:
        import podcode
        return podcode.code_map_block(pod) or ""
    except Exception:
        return ""


def _change_context(pod, added, modified, removed, root, extra=None):
    parts = [f"本轮检测到代码变更（Pod {pod}）:",
             f"新增 {len(added)} 个, 修改 {len(modified)} 个, 删除 {len(removed)} 个"]
    # 先喂代码结构概览，让 LLM 能判断「这个项目整体在做什么」——只看一次变更
    # 往往会猜（"可能用于…"），有了真实目录树+核心文件，画像才落地。
    cmap = _podcode_map(pod)
    if cmap:
        parts.append("代码结构概览（用于判断项目整体在做什么）:")
        parts.append(cmap[:_MAX_MAP_CTX])
    for rel in added[:15]:
        parts.append(f"  + {rel}")
    for rel in removed[:15]:
        parts.append(f"  - {rel}")
    budget = _MAX_CTX
    for rel in modified[:10]:
        snippet = _unified(rel, os.path.join(root, rel))
        if len(snippet) > budget:
            break
        parts.append(snippet)
        budget -= len(snippet)
    for rel in added[:4]:
        snip = _unified(rel, os.path.join(root, rel), max_lines=30)
        if len(snip) > budget:
            break
        parts.append(snip)
        budget -= len(snip)
    # Managed deploys give a strong hint about what the pod runs.
    try:
        import deploys
        deps = deploys.list_for(pod) or []
        if deps:
            parts.append("已部署应用:")
            for d in deps[:10]:
                parts.append(f"  {d.get('name','?')} [{d.get('kind','?')}] repo={d.get('repo','')} branch={d.get('branch','')}")
    except Exception:
        pass
    if extra:
        parts += extra
    return "\n".join(parts)


# ── LLM analysis ───────────────────────────────────────────────
_PROFILE_SYS = (
    "你是容器项目巡检助手。你会收到某个容器开发环境的**代码结构概览**"
    "（目录树 + 核心文件，用于判断这个项目整体在做什么）以及**最近发生的代码变更**。"
    "请先概括项目全貌，再说明本次变动，只输出一个 JSON 对象（不要额外文字、不要代码块围栏），字段：\n"
    '{"what_changed": "本次变动的简述", "risk": "潜在风险或空字符串", '
    '"risk_level": "none|low|medium|high", '
    '"suggested_actions": [{"cmd": "处置命令", "why": "原因"}], '
    '"profile": {"purpose": "项目整体用途（2-3 句，应描述这个项目长期在做什么，'
    '不依赖本次变更也成立）", "stack": "技术栈", '
    '"entrypoints": "入口文件/命令", "modules": "主要模块一览"}}\n'
    "risk_level 用 none/low/medium/high 描述本次变动的风险严重度。\n"
    "context 里可能附带「进程变动」（pod 内进程增减/CPU 概况）和「资源卫生检查」"
    "（权重/大缓存/大归档塞 home 等不规范使用，确定性检查结果）：请把它们纳入"
    "risk 判断（如陌生高危进程、资源挤爆风险），并在 what_changed 里提及。\n"
    "suggested_actions 仅当 risk_level 为 medium 或 high 时给出（否则必须是空数组 []），"
    "最多 2 条，每条只允许**可逆**的处置命令，且仅限以下四种形式：\n"
    "  kubectl -n <命名空间> rollout restart deploy/<名字>\n"
    "  kubectl -n <命名空间> delete pod <名字>\n"
    "  systemctl restart yatterra-<名字>.service\n"
    "  supervisorctl restart <程序名>\n"
    "命令必须是单条，且不含 ; & | $ ( ) > < 反引号 等任何字符。"
    "不确定、或没有把握就给出空数组——绝不编造命令。"
)


def _analyze(pod, ctx):
    """Ask the LLM to summarize the change + (re)build the project profile.

    Returns (summary_text, profile_dict, risk_text, risk_level, actions). Any
    of them may be empty/None on failure; risk_text and risk_level are returned
    separately so the risk→alert bridge can gate on them without re-parsing the
    composed summary, and ``actions`` is the LLM's list of *candidate* remedy
    commands (unvalidated — the caller runs them through _validate_remedy).
    """
    # per-caller 日配额(YATTERRA_LLM_DAILY_PODWATCH, 默认 0 不限): 超限降级
    # —— 跳过本轮 LLM 分析, 画像维持上一版, 下一轮 sweep 自动重试。
    try:
        import llm_usage
        _ok, _used, _limit = llm_usage.check_caller_quota("podwatch")
        if not _ok:
            log.warning("podwatch: caller quota exceeded for %s (%d/%d), skip analyze",
                        pod, _used, _limit)
            return None, None, "", "", []
        _pod_token = llm_usage.use_pod(pod)
    except Exception:
        _pod_token = None
    try:
        import llm
        content = llm.chat(
            [{"role": "user", "content": f"Pod: {pod}\n\n{ctx}"}],
            system=_PROFILE_SYS, max_tokens=2000,
            caller="podwatch", user=_BOT_USER,
        )
    except Exception as e:
        log.warning("podwatch: LLM failed for %s: %s", pod, e)
        return None, None, "", "", []
    finally:
        if _pod_token is not None:
            try:
                import llm_usage
                llm_usage.reset_pod(_pod_token)
            except Exception:
                pass
    if not content:
        return None, None, "", "", []
    data = _parse_json(content)
    if not isinstance(data, dict):
        # The reply wasn't valid JSON — usually a truncated object (a large
        # change blows past max_tokens). Salvaging what_changed/risk is still
        # useful; dumping the raw JSON blob into the insight panel is not.
        # 先剥掉 ```json 围栏: _salvage 的 "以 { [ 开头" 判定和 raw-blob 判定都
        # 依赖它, 否则一个围栏过的截断 JSON 会被原样存成画像摘要(旧 bug)。
        stripped = _strip_fence(content)
        salvaged, salvaged_risk = _salvage(stripped)
        if salvaged:
            return salvaged, None, salvaged_risk, "", []
        if stripped[:1] in "{[":
            return None, None, "", "", []   # raw/JSON-ish blob: retry next sweep
        # 非 JSON 的散文回复: 只有像正常中文摘要时才留存, 其余(非中文/乱码/
        # 答非所问)宁可返回 None 等下一轮重试, 别污染画像历史。
        if _valid_summary(content):
            return content.strip(), None, "", "", []
        return None, None, "", "", []
    prof = data.get("profile") if isinstance(data.get("profile"), dict) else {}
    what = str(data.get("what_changed", "")).strip()
    risk = str(data.get("risk", "")).strip()
    risk_level = str(data.get("risk_level", "")).strip().lower()
    if risk_level not in ("none", "low", "medium", "high"):
        risk_level = ""
    actions = _clean_actions(data.get("suggested_actions"))
    summary = what + (f"（风险：{risk}）" if risk else "")
    if not summary.strip():
        # JSON 合法但 what_changed 空 —— 用整段回复兜底, 同样要求像中文摘要。
        summary = content.strip() if _valid_summary(content) else ""
    return summary, prof, risk, risk_level, actions


def _clean_actions(raw):
    """Normalise the LLM's suggested_actions into [{"cmd","why"}] (max 2)."""
    out = []
    if not isinstance(raw, list):
        return out
    for a in raw:
        if isinstance(a, dict):
            cmd = str(a.get("cmd", "")).strip()
            why = str(a.get("why", "")).strip()
        elif isinstance(a, str):
            cmd, why = a.strip(), ""
        else:
            continue
        if cmd:
            out.append({"cmd": cmd[:200], "why": why[:300]})
        if len(out) >= _REMEDY_MAX:
            break
    return out


_CJK_RE = re.compile(r"[一-鿿]")


def _valid_summary(text):
    """整段回复能否当画像摘要留存: 非空且含中日韩汉字。

    没有汉字的多半是模型答非所问(其他语言/乱码)或纯代码块, 存进去只会
    污染画像历史; 返回 False 让调用方丢回 None、等下一轮重试。
    """
    return bool(_CJK_RE.search((text or "").strip()))


def _strip_fence(text):
    """剥掉 ```json / ``` 代码块围栏, 返回内部文本。"""
    t = (text or "").strip()
    if not t.startswith("```"):
        return t
    t = re.sub(r"^```[A-Za-z0-9_+-]*[ \t]*\r?\n?", "", t)
    t = re.sub(r"\r?\n?```\s*$", "", t)
    return t.strip()


def _salvage(text):
    """Extract what_changed/risk from a JSON-ish reply that failed to parse.

    Returns (summary, risk): the "…（风险：…）" summary (or "" when nothing
    usable is found) plus the raw risk text for the alert bridge.
    """
    import re
    text = _strip_fence(text)
    if text.lstrip()[:1] not in "{[":
        return "", ""

    def field(name):
        m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % name, text)
        return m.group(1).strip() if m else ""

    what, risk = field("what_changed"), field("risk")
    if not what:
        return "", risk
    return what + (f"（风险：{risk}）" if risk else ""), risk


def _parse_json(text):
    """Fence-stripping + substring JSON extraction, shared with the rest of the
    platform via llm_json.extract_json (see llm_json for the exact rules)."""
    import llm_json
    return llm_json.extract_json(text)


# ── risk → alert bridge ────────────────────────────────────────
# Negated risk wording ("无明确高风险迹象", "不涉及漏洞", "no critical issues")
# must not trip the keyword fallback below. Only a negator sitting right in
# front of a keyword is dropped, so a sentence like "存在数据丢失风险" survives.
_NEGATED_RISK = re.compile(
    r"(?:无|没有|不存在|不涉及|不包含|未发现|未涉及|非|并非|不会)"
    r"[^，。；！？,.;!?\n]{0,10}?"
    r"(?:高危|高风险|严重|致命|崩溃|数据丢失|数据泄露|数据损坏|安全漏洞|漏洞|注入|"
    r"后门|木马|挖矿|勒索|提权|越权|删库|灾难|不可逆|篡改|泄露)"
    r"|(?:no|not|without|free of)\s+[\w\s]{0,20}?"
    r"(?:critical|severe|high risk|data loss|leak|vulnerab|backdoor|malware|"
    r"ransom|privilege escal)",
    re.I,
)


def _high_risk(risk, summary="", risk_level=""):
    """Decide whether an analysis warrants a push alert.

    The model's structured ``risk_level`` is authoritative. An explicit
    none/low/medium is *never* overridden by scary-sounding prose — that is what
    keeps the gate from firing on benign context: "ZAP 漏洞扫描界面" (a scanner),
    "keys.json … 属于敏感凭据泄露风险" (a hypothetical), "无明确高风险迹象"
    (an explicit denial). Every one of those used to trip the old bare substring
    match and pushed a fresh alert on each sweep.

    Only when the level is missing/unknown (a truncated or older reply) do we
    fall back to a keyword gate — and then only after stripping negated wording.
    """
    if not RISK_ALERT:
        return False
    rl = str(risk_level or "").strip().lower()
    if rl in ("none", "low", "medium"):
        return False
    if rl == "high":
        return True
    for text in (risk, summary):
        t = _NEGATED_RISK.sub("", str(text or "")).lower()
        if t and any(k in t for k in _RISK_KEYWORDS):
            return True
    return False


def _risk_event_key(pod, risk, summary):
    """Stable dedup token: pod + a hash of the risk/what_changed text.

    Same wording → same key → delivered once (at-most-once via pwa_alerts).
    Wording that changes materially yields a new key and a fresh alert.
    """
    seed = f"{pod}|{(risk or '').strip()}|{(summary or '').strip()}"
    return "pod-risk:" + pod + ":" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def _super_users():
    """超管用户名集合(role == "super");失败返回空集,不影响主流程。

    超管对所有 pod 是 owner 但不在成员集里, 高危/卫生告警 cc 他们,
    不在该组的 Mony 也能收到。
    """
    try:
        import users
        return {u["username"] for u in users.list_users()
                if u.get("role") == "super"}
    except Exception as e:
        log.warning("podwatch: cannot list super users: %s", e)
        return set()


def _hyg_event_key(pod):
    """Hygiene dedup token: pod + UTC 日期桶。

    与 _risk_event_key 的永久 at-most-once 不同, hygiene 是周期性巡检
    (6h 一轮), 同一问题长期存在应该能每天重提醒一次 → 把日期桶拼进
    key, 实现 24h 冷却(同一自然日内只发一次)。
    """
    return f"pod-hygiene:{pod}:{int(time.time() // 86400)}"


def _notify_hygiene(pod, hyg):
    """Push hygiene findings to super admins via pwa_alerts (kind=pod-hygiene).

    只发超管(资源卫生是平台容量问题, 不是某个组的事); 复用 notify_event 的
    at-most-once 认领, event_key 带日期桶 → 24h 冷却。Never raises。
    """
    try:
        import pwa_alerts
        findings = list(hyg.get("findings") or [])
        if not findings:
            return False
        key = _hyg_event_key(pod)
        title = f"Pod「{pod}」资源卫生提醒"
        body = "资源卫生检查发现以下问题:\n" + "\n".join(
            f"- {f}" for f in findings[:6])
        home_mb = int(hyg.get("home_mb") or 0)
        if home_mb:
            body += f"\nhome 目录总量: {home_mb // 1024}GB"
        sent = pwa_alerts.notify_event(key, pod, title, body,
                                        _RISK_URL.format(pod=pod),
                                        kind="pod-hygiene",
                                        recipients=_super_users())
        if sent:
            log.info("podwatch: hygiene alert sent for %s (%s, %d findings)",
                     pod, key, len(findings))
        return bool(sent)
    except Exception as e:
        log.warning("podwatch: hygiene notify failed for %s: %s", pod, e)
        return False


def _notify_risk(pod, risk, summary, proposed=0):
    """Push a high-risk change to the pod's members via pwa_alerts.

    Reuses pwa_alerts.notify_event (SQLite claim → at-most-once) so restarts or
    overlapping scans cannot double-send. Never raises; returns True if this
    call delivered it. When ``proposed`` > 0 the alert also tells the recipient
    how many remedy suggestions are waiting, and deep-links to the approval
    queue instead of the pod page.
    """
    try:
        import pwa_alerts
        key = _risk_event_key(pod, risk, summary)
        title = f"Pod「{pod}」高风险变更提醒"
        body = summary or risk or f"Pod「{pod}」检测到潜在高风险变更。"
        url = _RISK_URL.format(pod=pod)
        if proposed:
            body = f"{body}\n\n已生成 {proposed} 条待审批处置建议，请前往审批队列确认。"
            url = _SUGGEST_URL
        sent = pwa_alerts.notify_event(key, pod, title, body, url, kind="pod-risk",
                                       extra_recipients=_super_users())
        if sent:
            log.info("podwatch: risk alert sent for %s (%s, %d suggestions)",
                     pod, key, proposed)
        return bool(sent)
    except Exception as e:
        log.warning("podwatch: risk notify failed for %s: %s", pod, e)
        return False


# ── 处置建议白名单(AI 只提可逆命令,人工审批后才执行) ────────────
# 安全核心:LLM 的建议先过"注入字符否决",再必须**完整匹配**下面某一条极窄
# 白名单(附执行位置 runner)。匹配不到一律丢弃——宁可漏报,不可乱提;命令只
# 进审批队列,绝不由 podwatch 自动执行。白名单只含**可逆**处置(重启/滚动重启
# /删 Pod),不含删数据、改配置、改权限类。
_REMEDY_MAX = 2
_REMEDY_BAD = re.compile(r"[;&|`$()<>\\\n\r]")
_REMEDY_RULES = (
    # (正则, runner, 最低自动档) —— 第 3 元 = 在哪个模式下才允许自动执行:
    #   "tiered" 表示 tiered/all 均可自动;"all" 表示只有 all 才自动。
    (r"kubectl -n [a-z0-9-]+ rollout restart deploy/[a-z0-9-]+", "host", "tiered"),
    (r"kubectl -n [a-z0-9-]+ delete pod [a-z0-9-]+", "host", "all"),
    (r"systemctl restart yatterra-[a-z0-9-]+\.service", "host", "all"),
    (r"supervisorctl restart [A-Za-z0-9_.:-]+", "pod", "tiered"),
)


def _validate_remedy(cmd, pod=""):
    """校验一条 AI 处置命令,通过返回 (runner, min_tier),否则 None。

    双重闸:先否决任何含 shell 元字符(串联/注入/替换)的串,再要求整串
    **完整匹配**某条白名单正则(re.fullmatch)。任何不确定 → 丢弃并记日志。
    min_tier 是该条命令允许自动执行所需的最低档(tiered/all)。
    """
    c = str(cmd or "").strip()
    if not c or len(c) > 200:
        return None
    if _REMEDY_BAD.search(c):
        log.info("podwatch: remedy rejected (metachars) for %s: %s", pod, c[:120])
        return None
    for pat, runner, min_tier in _REMEDY_RULES:
        if re.fullmatch(pat, c):
            return runner, min_tier
    log.info("podwatch: remedy rejected (no whitelist match) for %s: %s", pod, c[:120])
    return None


# ── 自动处置:档位 / 冷却 ──────────────────────────────────────
def _auto_mode():
    """当前自动处置档:off / tiered(默认) / all。读取时生效,无需重启。"""
    try:
        m = (os.environ.get(_AUTO_ENV) or "tiered").strip().lower()
    except Exception:
        m = "tiered"
    return m if m in ("off", "tiered", "all") else "tiered"


def _auto_cooldown():
    try:
        return max(0, int(os.environ.get(_AUTO_COOLDOWN_ENV) or _AUTO_COOLDOWN_DEFAULT))
    except Exception:
        return _AUTO_COOLDOWN_DEFAULT


def _auto_tier_allows(mode, min_tier):
    """mode 下是否允许自动执行一条 min_tier 级别的命令。"""
    if mode == "all":
        return True
    if mode == "tiered":
        return min_tier == "tiered"
    return False


def _auto_allowed(pod, cmd):
    """冷却闸:同一 pod 同一条命令在冷却期内只自动执行一次(防重启循环)。"""
    if _auto_cooldown() <= 0:
        return True
    with _AUTO_LOCK:
        st = _read_json(_AUTO_FILE, {})
    last = float(st.get(f"{pod}|{cmd}", 0) or 0)
    return (time.time() - last) >= _auto_cooldown()


def _auto_mark(pod, cmd):
    """记录一次自动执行时间戳(供冷却闸判定)。"""
    now = time.time()
    with _AUTO_LOCK:
        st = _read_json(_AUTO_FILE, {})
        st[f"{pod}|{cmd}"] = now
        # 顺带淘汰 30 天前的条目,避免文件无限增长
        cut = now - 30 * 86400
        st = {k: v for k, v in st.items() if isinstance(v, (int, float)) and v >= cut}
        _write_json(_AUTO_FILE, st)


def _auto_exec(pod, why, cmd, runner):
    """自动档:把一条**已过白名单**的处置命令登记并立即执行。返回 (ok, output)。

    走 approvals.auto_execute → agent.resume_approved,与人工批准完全同一路径,
    记录状态直接落 executed(审批页可见),成功后照样登记只读事后核验。
    """
    import approvals
    return approvals.auto_execute(
        "run", {"command": cmd}, runner,
        pod=(pod if runner == "pod" else ""),
        user={"username": _BOT_USER, "role": "admin"},
        reason=why or f"podwatch 自动处置:{pod}",
        origin="podwatch")


def _propose(pod, why, cmd, runner):
    """把一条**已校验**的处置命令登记进审批队列(不执行)。返回是否登记成功。

    复用 approvals.submit 的 actor+tool+args 去重:同一条命令不会重复入队。
    runner 必须显式给 host/pod,resume_approved 回放时才找得对执行位置。
    """
    try:
        import approvals
        approvals.submit("run", {"command": cmd}, runner, agent_def=None,
                         pod=(pod if runner == "pod" else ""), run_id="",
                         user=_BOT_USER, reason=why or f"podwatch 处置建议:{pod}",
                         origin="podwatch")
        log.info("podwatch: remedy queued for %s [%s] %s", pod, runner, cmd)
        return True
    except Exception as e:
        log.warning("podwatch: propose failed for %s: %s", pod, e)
        return False


# ── rendering ──────────────────────────────────────────────────
def _useful(v):
    """True if a profile field carries real information (see _PLACEHOLDER)."""
    if not isinstance(v, str):
        return False
    s = v.strip()
    return len(s) >= 2 and s.lower() not in _PLACEHOLDER


def deep_notes_text(prof, limit=600):
    """Render prof["deep_notes"] for consumers (画像 md / insight / patrol API).

    _deep_scan 落盘的是一段中文结论文本（≤4000 字符）；历史上写而不读，
    这里给出统一读取口。防御性兼容 list（取前 3 条）。Returns "" when
    absent / unusable, never raises.
    """
    try:
        dn = (prof or {}).get("deep_notes")
        if isinstance(dn, str):
            s = dn.strip()
        elif isinstance(dn, list):
            s = "\n".join(str(x).strip() for x in dn[:3] if str(x).strip())
        else:
            return ""
        return s[:limit]
    except Exception:
        return ""


def _render_md(prof):
    lines = [f"# 项目画像: {prof.get('pod', '?')}", ""]
    if _useful(prof.get("purpose")):
        lines.append(f"- **项目用途**: {prof['purpose']}")
    if _useful(prof.get("stack")):
        lines.append(f"- **技术栈**: {prof['stack']}")
    if _useful(prof.get("entrypoints")):
        lines.append(f"- **入口**: {prof['entrypoints']}")
    if _useful(prof.get("modules")):
        lines.append(f"- **主要模块**: {prof['modules']}")
    if prof.get("last_change_summary"):
        lines.append(f"- **最近变更**: {prof['last_change_summary']}")
    if prof.get("last_scan"):
        lines.append(f"- **画像更新**: {prof['last_scan']}")
    sec = prof.get("sec") or {}
    if sec:
        lines.append(f"- **安全审查**: {sec.get('ts', '')} — L1 候选 {sec.get('candidates', 0)}"
                     f" / 复核 {sec.get('verified', 0)} / 新发现 {sec.get('new', 0)}")
    proc = prof.get("proc") or {}
    if proc.get("top"):
        lines.append(f"- **进程概况**: {proc.get('ts', '')} — " + ", ".join(
            f"{t.get('comm')}({t.get('cpu')}%)" for t in proc["top"]))
    hyg = prof.get("hygiene") or {}
    if hyg.get("findings"):
        lines.append(f"- **资源卫生**: home {int(hyg.get('home_mb', 0)) // 1024}GB — "
                     + "; ".join(hyg["findings"][:3]))
    dn = deep_notes_text(prof)
    if dn:
        lines.append(f"- **深度巡检**: {dn}")
    hist = prof.get("changes") or []
    if hist:
        lines += ["", "## 最近变更历史", ""]
        for h in hist:
            lines.append(f"- `{h.get('ts','')}` {h.get('summary','')}"
                         f"（+{h.get('added',0)} ~{h.get('modified',0)} -{h.get('removed',0)}）")
    return "\n".join(lines)


def _insight_content(prof):
    """Short text the AI-insight panel shows for this pod.

    读法：先「这个 pod 整体在干什么」（项目全貌），再「最近改了什么」。
    旧的写法把最近一次变更顶在最前面，导致一个安静运行的重要 pod 看起来
    只剩一条流水账——详情页需要的是先看懂它是什么。
    """
    overall = []
    if _useful(prof.get("purpose")):
        overall.append(f"用途：{prof['purpose']}")
    if _useful(prof.get("stack")):
        overall.append(f"技术栈：{prof['stack']}")
    if _useful(prof.get("entrypoints")):
        overall.append(f"入口：{prof['entrypoints']}")
    if _useful(prof.get("modules")):
        overall.append(f"主要模块：{prof['modules']}")

    out = []
    if overall:
        out.append("【项目全貌】" + "；".join(overall))
    recent = prof.get("summary") or prof.get("last_change_summary")
    if _useful(recent):
        out.append(f"【最近变更】{recent}")
    sec = prof.get("sec") or {}
    if sec:
        out.append(f"【安全审查】{sec.get('ts', '')} L1 候选 {sec.get('candidates', 0)} 条，"
                   f"LLM 复核 {sec.get('verified', 0)} 条，新语义发现 {sec.get('new', 0)} 条"
                   f"（/ops/scan 查看详情）")
    proc = prof.get("proc") or {}
    if proc.get("top"):
        out.append("【进程】" + ", ".join(
            f"{t.get('comm')}({t.get('cpu')}%)" for t in proc["top"]))
    hyg = prof.get("hygiene") or {}
    if hyg.get("findings"):
        out.append(f"【资源卫生】home {int(hyg.get('home_mb', 0)) // 1024}GB — "
                   + "；".join(hyg["findings"][:3]))
    dn = deep_notes_text(prof, 400)
    if dn:
        out.append("【深度巡检】" + dn.replace("\n", " "))
    return "\n".join(out) or (prof.get("last_change_summary") or "暂无信息")


def _has_insight(prof):
    """Whether a profile has enough *usable* text for the Pod detail panel.

    Uses _useful() on the summary too, so a junk profile (e.g. a model that
    answered "x") counts as missing and gets re-analysed instead of being served.
    """
    return bool(_useful(prof.get("summary")) or _useful(prof.get("last_change_summary"))
                or _useful(prof.get("purpose")))


def _warm_insight(pod, prof):
    """(Re)write the per-pod insight cache entry the detail panel reads.

    Called on **every** sweep, not only when the profile changed: the entry has
    a TTL and podwatch only re-analyses a pod when its files change, so an idle
    pod's key would silently expire (panel goes blank again) even though its
    profile is perfectly good. Re-warming is free — no LLM call.
    """
    if not _has_insight(prof):
        return False
    try:
        import kvcache
        kvcache.set(_INSIGHT_PREFIX + pod,
                    {"content": _insight_content(prof), "ts": time.time()},
                    ttl=INSIGHT_TTL)
        return True
    except Exception:
        return False


def _priority(pod):
    """Sweep ordering key: pods with no usable per-pod insight go first.

    A full sweep over ~34 pods (each first-time pod hashes thousands of files
    and makes an LLM call) can outlast INTERVAL, so with plain alphabetical
    order the pods at the end of the list could wait many minutes for their
    first profile. Sorting by "needs work" makes the sweep close those gaps
    first, then fall back to plain order for the steady state.
    """
    prof = _read_json(_profile_file(pod), {}) or {}
    return (1 if _has_insight(prof) else 0)


# ── deep scan (subagent) ───────────────────────────────────────
def _deep_scan(pod, prev_profile):
    """Spawn a pod-runner subagent to inspect the container in place.

    Returns a short notes string, or None. Best-effort, never raises.
    """
    try:
        import agent
        import agent_conf
        import groups

        agent_def = agent_conf.get_agent("build")
        if not agent_def or agent_def.get("runner") != "pod":
            # Was a silent return: deep scans could then never happen (for every
            # pod, forever) with nothing in the log to explain why. Say so.
            log.warning(
                "podwatch: deep scan skipped for %s: agent \"build\" is %s (runner=%s), "
                "expected runner=pod", pod,
                "missing" if not agent_def else "present",
                (agent_def or {}).get("runner", "-"))
            return None
        k8s_pod = groups.resolve_pod_name(pod)
        if not k8s_pod:
            return None
        goal = (
            "巡检这个容器开发环境，弄清项目在做什么：列出 /home/cloud 下的主要代码目录与入口文件、"
            "supervisord 管理的程序（~/deploy/supervisord.conf）、监听端口与依赖。"
            "只做只读检查（grep/list_dir/读文件），不要修改任何文件。用中文输出一段简明结论。"
        )
        ctx = prev_profile.get("purpose", "") if prev_profile else ""
        ok, summary = agent._subagent_run(
            agent_def, k8s_pod, goal, ctx,
            run_id=f"podwatch:{pod}:{int(time.time())}",
            depth=0, cfg=agent_conf.load(),
            user={"username": _BOT_USER, "role": "admin"},
        )
        if ok and summary:
            summary = summary.strip()
            # Safety net: if the subagent never produced a final answer the
            # "summary" is just its last raw tool call, useless as notes.
            # (agent._parse_action now understands <tool_call>, so a model that
            # emits that format runs to completion instead of landing here.)
            head = summary[:200].lstrip()
            if head.startswith("<tool_call") or head.startswith("ACTION:"):
                return None
            if head.startswith("{") and '"tool' in head:
                return None
            return summary[:4000]
    except Exception as e:
        log.warning("podwatch: deep scan failed for %s: %s", pod, e)
    return None


# ── per-pod LLM 安全审查（L2 复核 + L3 语义）───────────────────
_SEC_SYS = (
    "你是资深应用安全审计员，为一个容器开发环境做安全审查。你会收到："
    "①该环境最近的代码变更/新增文件（截断的正文）②平台静态规则(L1)已扫出的"
    "候选问题（每条带 fingerprint 与命中片段）。请分两层处理：\n"
    "(A) L2 复核：对每条候选判断真实与否，必要时校准严重等级。\n"
    "(B) L3 语义：通读变更代码，找出静态规则漏掉的**逻辑级漏洞**——越权/IDOR、"
    "认证或授权缺失、注入(命令/SQL/模板/路径穿越)、SSRF、不安全反序列化、"
    "硬编码密钥、竞态、敏感信息泄露、危险的业务逻辑等。\n"
    "只输出一个 JSON 对象（不要代码块围栏、不要多余文字），字段：\n"
    '{"verdicts": [{"fingerprint": "原样回填", '
    '"verdict": "true_positive|false_positive|uncertain", '
    '"severity": "critical|high|medium|low", "reason": "一句话理由"}], '
    '"findings": [{"severity": "high", "category": "authz|injection|secret|ssrf|'
    'deserialization|race|logic|...", "title": "简明标题", '
    '"file": "相对 Pod home 的路径", "line": 123, '
    '"reason": "为什么是问题", "fix": "如何修", "cwe": "CWE-xxx"}]}\n'
    "verdicts 只能针对你收到的候选（fingerprint 必须原样回填，不要编造）。"
    "findings 只报你**有把握**的真实问题，宁缺毋滥，最多 8 条；没有就给空数组。"
    "若某条候选确实是误报，务必标 false_positive，避免噪声。"
)


def _sec_due(pod, prof, changed, force, first_time):
    """是否该对本 Pod 做安全审查：跟变更走 + TTL 兜底。"""
    if not SEC_ON:
        return False
    if force or changed or first_time or prof.get("needs_analysis"):
        return True
    last = prof.get("sec_ts")
    try:
        last = float(last)
    except (TypeError, ValueError):
        last = 0.0
    return (time.time() - last) > _SEC_TTL


def _security_context(pod, added, modified, root):
    """送审正文：变更/新增文件内容（截断）。返回 (text, n_files)。"""
    parts = [f"Pod {pod} 的变更文件正文（截断）:"]
    budget = _SEC_MAX_CTX
    n = 0
    for rel in (list(added) + list(modified)):
        if n >= _SEC_MAX_FILES or budget <= 0:
            break
        p = os.path.join(root, rel)
        txt = _read_text(p, 96 * 1024)
        if txt is None:
            continue
        if len(txt) > budget:
            txt = txt[:budget]
        parts.append(f"\n----- {rel} -----\n{txt}")
        budget -= len(txt)
        n += 1
    return "\n".join(parts), n


def _security_review(pod, added, modified, root, prof):
    """对单个 Pod 跑一次 LLM 安全审查（L2 复核 + L3 语义），结果回写 scan_results.db。

    返回 {candidates, verified, new, model}；任何失败都返回 None，绝不抛出。
    """
    try:
        import scan_svc
    except Exception as e:
        log.warning("podwatch: scan_svc unavailable for security review %s: %s", pod, e)
        return None
    cands = []
    try:
        cands = scan_svc.candidates_for_scope(pod, limit=_SEC_CAND_LIMIT)
    except Exception as e:
        log.warning("podwatch: candidates_for_scope(%s) failed: %s", pod, e)
    ctx, n_files = _security_context(pod, added, modified, root)
    import redaction
    ctx = redaction.redact(ctx, _SEC_MAX_CTX * 2)
    if not cands and n_files == 0:
        return {"candidates": 0, "verified": 0, "new": 0, "model": "", "empty": True}

    lines = [ctx]
    if cands:
        lines.append("\nL1 静态候选（请复核，fingerprint 原样回填）:")
        for c in cands:
            lines.append(
                f"- fp={c['fingerprint']} [{c['severity']}] {c['check_id']} "
                f"{c['title']} @ {os.path.relpath(c['file'], root) if root in c['file'] else c['file']}"
                f":{c['line']} | {redaction.redact(str(c['snippet'])[:160], 160)}")
    user = "\n".join(lines)

    try:
        import llm
        content = llm.chat([{"role": "user", "content": user}],
                           system=_SEC_SYS, max_tokens=2500,
                           caller="podwatch", user=_BOT_USER)
    except Exception as e:
        log.warning("podwatch: security LLM failed for %s: %s", pod, e)
        return None
    if not content:
        return None
    data = _parse_json(content)
    if not isinstance(data, dict):
        return {"candidates": len(cands), "verified": 0, "new": 0,
                "model": "", "bad_json": True}

    try:
        import llm_conf
        model = (llm_conf.get_active() or {}).get("model", "")
    except Exception:
        model = ""

    verified = 0
    fps = {c["fingerprint"] for c in cands}
    for v in (data.get("verdicts") or []):
        if not isinstance(v, dict):
            continue
        fp = str(v.get("fingerprint") or "").strip()
        if fp not in fps:
            continue
        sev = str(v.get("severity") or "").strip().lower()
        if sev not in ("critical", "high", "medium", "low"):
            sev = None
        try:
            if scan_svc.apply_llm_verdict(fp, v.get("verdict"), sev,
                                          str(v.get("reason") or ""), model):
                verified += 1
        except Exception as e:
            log.warning("podwatch: apply_llm_verdict(%s) failed: %s", fp, e)

    new = 0
    findings = [f for f in (data.get("findings") or []) if isinstance(f, dict)][:_SEC_MAX_FINDINGS]
    if findings:
        try:
            new = scan_svc.ingest_llm_findings(pod, findings, model)
        except Exception as e:
            log.warning("podwatch: ingest_llm_findings(%s) failed: %s", pod, e)

    return {"candidates": len(cands), "verified": verified, "new": new, "model": model}


# ── per-pod pipeline ───────────────────────────────────────────
def scan_one(pod, force=False):
    """Scan one pod, diff, and (on change / force) update its profile.

    Returns a result dict, or None if the pod has no home dir. Never raises.
    """
    with _pod_lock(pod):
        try:
            return _scan_one_locked(pod, force)
        except Exception as e:
            log.warning("podwatch: scan_one(%s) failed: %s", pod, e)
            return None


def _scan_one_locked(pod, force):
    root = _home(pod)
    if not os.path.isdir(root):
        return None
    _ensure_dirs()

    # NOTE: "first time" is the *absence of the state file*, not an empty
    # manifest — a pod whose home holds no tracked code files stores "{}"
    # forever, and testing truthiness would re-analyse it on every sweep.
    prev_state = _read_json(_state_file(pod), None)
    prev_manifest = prev_state if isinstance(prev_state, dict) else {}
    # Drop now-ignored runtime paths from the *previous* manifest too, so the
    # first sweep after tightening the filter doesn't see a burst of "removed"
    # files (they were tracked under the old rules) and fire a spurious change.
    prev_manifest = {k: v for k, v in prev_manifest.items() if _tracked(k)}
    manifest = _scan_manifest(pod, prev_manifest)
    added, modified, removed = _diff(prev_manifest, manifest)
    changed = bool(added or modified or removed)
    first_time = prev_state is None

    # Piggyback the per-pod code index (podcode) on this diff — it re-indexes
    # only the changed files. Called on every scan (incl. the no-change fast
    # path below) so a pod that predates podcode still gets a first build here.
    # Never let it break the podwatch sweep.
    try:
        import podcode
        podcode.on_scan(pod, manifest, added, modified, removed)
    except Exception as e:
        log.warning("podwatch: podcode hook for %s failed: %s", pod, e)

    prev_prof = _read_json(_profile_file(pod), None)
    prof = prev_prof if isinstance(prev_prof, dict) else {"pod": pod, "changes": []}
    prof["pod"] = pod

    # 「最后一次代码更改」时间戳：只认**源码**文件的真实内容变更(_diff 的
    # modified 是 sha 比对，touch 不算)，并用 _code_ts_tracked() 排除会被程序
    # 自动重写的数据/状态/文档类文件(status.json、keys.json、output/*.md…)。
    # 用变更文件自身在盘上的 mtime(而非本次巡检墙钟)，单调不减地累积：首次
    # (字段缺失)从整份清单回填(否则重启后老 pod 永远是空)，此后只增不减，删除
    # 最新文件也不回退。写 updated.json 供列表页一次读取。
    _cand = [(manifest[r][1], r) for r in (added + modified)
             if r in manifest and _code_ts_tracked(r)]
    if prof.get("code_ts") is None:
        _cand += [(v[1], r) for r, v in manifest.items() if _code_ts_tracked(r)]
    if _cand:
        _ts, _rel = max(_cand)
        if _ts > int(prof.get("code_ts") or 0):
            prof["code_ts"] = int(_ts)
            prof["code_rel"] = _rel
            _updated_put(pod, _ts, _rel)

    # 进程快照（每轮一次 kubectl exec ps，失败静默）；资源卫生（6h 一轮，
    # 纯 du/find）。两者都只往 context 里拼信息、写进画像；进程的「新稳定
    # 进程」可以单独触发一次分析（有 30min 限频），资源卫生永不触发。
    try:
        proc_lines, proc_alert = _proc_step(pod, prof)
    except Exception:
        proc_lines, proc_alert = [], False
    try:
        if time.time() - float(prof.get("hyg_ts") or 0) >= _HYG_INTERVAL:
            hyg = _hygiene(root, pod)
            if hyg is not None:
                prof["hyg_ts"] = time.time()
                prof["hygiene"] = hyg
                if hyg.get("findings"):
                    _notify_hygiene(pod, hyg)
    except Exception:
        pass
    hyg_lines = _hygiene_lines(prof)
    extra = proc_lines + hyg_lines

    # 小变更 debounce（见顶部 tunables 注释）：本轮推迟 → 不写 state（变更留给
    # 下轮累积）、不调 LLM、不做安全审查；画像/insight 照常保温。
    if (changed and not force and not first_time and prev_prof is not None
            and not prof.get("needs_analysis")
            and not proc_alert
            and _small_change(added, modified, removed, manifest, prev_manifest)
            and (time.time() - float(prof.get("last_analysis_ts") or 0)) < _DEBOUNCE_S):
        _write_json(_profile_file(pod), prof)   # keep proc/hygiene fields fresh
        _warm_insight(pod, prof)
        return {"pod": pod, "changed": True, "deferred": True,
                "added": added, "modified": modified, "removed": removed}

    # We owe an analysis if this pod has never been looked at, has no profile
    # yet, its files changed, we're forced, or a previous attempt failed (the
    # LLM was down). Without the "no profile yet" clause a pod whose home holds
    # no tracked code files would never get a profile at all — and therefore
    # never a per-pod insight.
    #
    # Plus a one-shot "grounded" pass: a pod profiled *before* podcode existed
    # has a purpose guessed from a lone diff ("可能用于…"). Once its code map
    # is available, re-analyse once so the 全貌 reflects the real structure.
    has_map = bool(_podcode_map(pod))
    need = (first_time or prev_prof is None or changed or force
            or bool(prof.pop("needs_analysis", False))
            or proc_alert
            or (has_map and manifest and not prof.get("overview_grounded")))
    if not need:
        _write_json(_state_file(pod), manifest)
        # Persist the profile too: proc/hygiene fields refresh on every sweep
        # even when no analysis is owed (see _proc_step/_hygiene above).
        _write_json(_profile_file(pod), prof)
        # Keep the detail page's insight alive even when nothing changed.
        warm = _warm_insight(pod, prof)
        return {"pod": pod, "changed": False, "warm": warm}

    ctx = _change_context(pod, added, modified, removed, root, extra=extra)
    summary, new_prof, risk, risk_level, actions = _analyze(pod, ctx)
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    if new_prof:
        # Only merge fields that actually say something: a model that answers
        # the profile prompt with single letters must not clobber a good
        # profile (or seed a junk one — cf. the "p"/"s"/"e"/"m" case).
        for k in ("purpose", "stack", "entrypoints", "modules"):
            if _useful(new_prof.get(k)):
                prof[k] = new_prof[k].strip()

    analysis_ok = bool(summary or new_prof)
    if analysis_ok:
        # debounce 的锚点：小变更从「上次成功分析」起计时推迟。
        prof["last_analysis_ts"] = time.time()
    if not analysis_ok:
        # LLM unavailable — remember to try again next sweep.
        prof["needs_analysis"] = True
    elif has_map:
        # This analysis saw the code map, so the profile's 全貌 is grounded;
        # don't trigger the one-shot re-analysis again.
        prof["overview_grounded"] = True

    if summary:
        prof["summary"] = summary
        prof["last_change_summary"] = summary
        prof["last_scan"] = now
        prof["changes"] = ([{"ts": now, "summary": summary,
                             "added": len(added), "modified": len(modified),
                             "removed": len(removed)}] + (prof.get("changes") or []))[:_PROFILE_HISTORY]

    # Keep the latest LLM risk verdict on the profile (surfaced by the insight
    # panel); a fresh analysis with no risk clears a stale one.
    if analysis_ok:
        if risk:
            prof["risk"] = risk
        else:
            prof.pop("risk", None)
        if risk_level:
            prof["risk_level"] = risk_level
        else:
            prof.pop("risk_level", None)

    # Deep scan: a brand-new pod with actual code, or a large change (only when
    # the LLM worked). An empty home is skipped — nothing to inspect.
    deep_done = False
    if (analysis_ok and _DEEP_SCAN
            and (force or (first_time and manifest)
                 or (len(added) + len(modified)) >= _BIG_CHANGE)
            and _deep_allowed()):
        notes = _deep_scan(pod, prof)
        if notes:
            prof["deep_notes"] = notes
            deep_done = True

    # 安全审查（L2 复核 + L3 语义）：跟变更走 + TTL 兜底，每轮 sweep 有成本闸。
    # 复用本轮 context；结果写回 scan_results.db（/ops/scan 板与 Pod 详情页都能看）。
    sec = None
    if _sec_due(pod, prof, changed, force, first_time) and _sec_allowed():
        sec = _security_review(pod, added, modified, root, prof)
        if sec is not None:
            prof["sec_ts"] = time.time()
            prof["sec"] = {"ts": now, "candidates": sec.get("candidates", 0),
                           "verified": sec.get("verified", 0), "new": sec.get("new", 0),
                           "model": sec.get("model", "")}

    _write_json(_state_file(pod), manifest)
    _write_json(_profile_file(pod), prof)
    try:
        with open(os.path.join(_PROFILE_DIR, f"{pod}.md"), "w", encoding="utf-8") as f:
            f.write(_render_md(prof))
    except OSError:
        pass

    # Warm the insight cache the Pod detail panel reads.
    _warm_insight(pod, prof)

    # 感知 → 建议 → (自动执行 | 审批)：LLM 给出处置建议时，逐条过白名单后，
    # 达到自动档且未在冷却期的直接执行；否则登记进审批队列等人批准。
    # 判定高风险时再经 pwa_alerts 的 at-most-once 通道推给成员。
    proposed = 0
    auto_done = 0
    if analysis_ok and actions:
        mode = _auto_mode()
        for act in actions[:_REMEDY_MAX]:
            cmd = str(act.get("cmd", "")).strip()
            why = str(act.get("why", "")).strip()
            v = _validate_remedy(cmd, pod)
            if not v:
                continue
            runner, min_tier = v
            if _auto_tier_allows(mode, min_tier) and _auto_allowed(pod, cmd):
                ok, out = _auto_exec(pod, why, cmd, runner)
                log.info("podwatch: auto-exec %s for %s [%s] ok=%s %s",
                         cmd, pod, runner, ok, str(out)[:200])
                if ok:
                    _auto_mark(pod, cmd)
                    auto_done += 1
                    continue
                # 自动执行失败 → 退回入队,等人工处理
            if _propose(pod, why, cmd, runner):
                proposed += 1

    risk_alerted = False
    risk_high = _high_risk(risk, summary, risk_level)
    if analysis_ok and risk_high:
        risk_alerted = _notify_risk(pod, risk, summary, proposed)

    sec_note = ""
    if sec:
        sec_note = (f" sec(c={sec.get('candidates', 0)},v={sec.get('verified', 0)},"
                    f"n={sec.get('new', 0)})")

    try:
        import audit
        audit.record("podwatch_scan",
                     detail=f"{pod} +{len(added)} ~{len(modified)} -{len(removed)}"
                            f"{' proc' if proc_alert else ''}"
                            f"{' hyg' if hyg_lines else ''}"
                            f"{' deep' if deep_done else ''}"
                            f"{' risk-alert' if risk_alerted else ''}"
                            f"{f' propose={proposed}' if proposed else ''}"
                            f"{f' auto={auto_done}' if auto_done else ''}"
                            f"{sec_note}"
                            f"{'' if analysis_ok else ' (LLM 不可用,待重试)'}",
                     module="podwatch")
    except Exception:
        pass

    return {"pod": pod, "changed": changed or force, "added": added,
            "modified": modified, "removed": removed, "summary": summary,
            "deep": deep_done, "pending": not analysis_ok, "risk": risk,
            "risk_level": risk_level, "risk_alert": risk_alerted,
            "proposed": proposed, "auto": auto_done, "sec": sec}


def scan_all():
    """Scan every running pod. Returns the list of result dicts."""
    global _sweeping, _deep_budget, _sec_budget
    import groups
    statuses = groups.all_pod_statuses()
    running = [n for n, s in statuses.items() if s == "Running"]
    # Pods without a usable insight first, so a slow sweep closes the gaps
    # instead of leaving the tail of the (alphabetical) list unprofiled.
    running.sort(key=_priority)
    _sweeping = True
    _deep_budget = _DEEP_MAX_PER_CYCLE
    _sec_budget = _SEC_MAX_PER_CYCLE
    out = []
    t0 = time.time()
    try:
        for pod in running:
            out.append(scan_one(pod))
            time.sleep(1)
        # 清理 updated.json 里已删除 pod 的僵尸条目(保持文件有界)。按**全部**
        # pod 名(含已停止)判断，否则停止的 pod 会在列表里丢掉日期。
        try:
            known = set(statuses)
            stale = [p for p in updated_map() if p not in known]
            if stale:
                with locks.try_lock("podwatch_updated", timeout=2.0) as ok:
                    if ok:
                        cur = updated_map()
                        for p in stale:
                            cur.pop(p, None)
                        _write_json(_UPDATED_FILE, cur)
        except Exception:
            pass
    finally:
        _sweeping = False
    done = sum(1 for r in out if r and r.get("changed"))
    log.info("podwatch: sweep done in %.0fs (%d pods, %d changed, %d deferred, %d warmed, %d pending)",
             time.time() - t0, len(out), done,
             sum(1 for r in out if r and r.get("deferred")),
             sum(1 for r in out if r and r.get("warm")),
             sum(1 for r in out if r and r.get("pending")))
    return out


# ── public read API ────────────────────────────────────────────
def get_profile(pod):
    """Return the maintained profile dict for *pod*, or None."""
    p = _read_json(_profile_file(pod), None)
    return p if isinstance(p, dict) else None


def get_changes(pod):
    """Return the recent-change ring for *pod* (list, newest first)."""
    p = get_profile(pod) or {}
    return p.get("changes") or []


# ── background thread ──────────────────────────────────────────
def _loop():
    """Sweep forever. Note a full sweep can take longer than INTERVAL while pods
    are still being profiled for the first time (file hashing + one LLM call
    each), so the loop simply continues — it never runs two sweeps at once."""
    while True:
        try:
            scan_all()
        except Exception:
            pass
        try:
            time.sleep(INTERVAL)
        except Exception:
            break


def _autostart_ok():
    """后台线程是否应在当前角色启动(由 runtime_config 统一裁决)。

    守护进程/多 worker 场景应使用 worker/api 等角色, 避免每-Pod LLM 巡检
    在多个进程里各跑一份。YATTERRA_BG_THREADS=0/1 仍可强制关/开。
    """
    return runtime_config.background_threads_enabled()


def _start_thread():
    global _started, _thread
    if _started or not _autostart_ok():
        return
    try:
        t = threading.Thread(target=_loop, name="podwatch", daemon=True)
        t.start()
        _thread = t
        _started = True
        log.info("podwatch: started (interval=%ds)", INTERVAL)
    except Exception as e:
        log.warning("podwatch: failed to start thread: %s", e)


# Auto-start on import (same pattern as insight.py / metrics.py)
_start_thread()
