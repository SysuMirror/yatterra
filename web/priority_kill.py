#!/usr/bin/env python3
"""Priority-aware pressure eviction loop for yatterra.

Why this exists
---------------
pressure_writer publishes host pressure (cpu/gpu/mem/bw) to
/mnt/sdb/shared/pressure/pressure.json every 2s. Applications read it and
self-degrade. But when pressure is critical, the infra layer must also *stop*
low-priority work to relieve the host. This loop does that, by priority:

  - Each sseinfra group carries a PRIORITY env var (critical | normal |
    best_effort) pushed by sse-deploy at deploy time. 1 module = 1 group = 1
    pod, so the group's PRIORITY is the module's priority.
  - When a relevant pressure metric crosses HIGH, stop best_effort programs
    (the ones that declared themselves expendable). When it crosses CRIT, also
    stop normal ones. critical is never touched.
  - "Relevant": a non-GPU program ignores gpu pressure (only cpu/mem/bw can
    evict it). Bucket effect: any one relevant metric over threshold triggers.
  - GPU pressure is read per-card from pressure.json (gpu_cards) and attributed
    to the *program's own* card; v1 used the cross-card average, which diluted a
    single-card hog and could evict a neighbour sitting on an idle card.
  - Resource shares (cpu/mem) come from cgroup v2 (cgroup_stats.sample_live)
    with `kubectl top` as fallback — instantaneous, not a 1-minute lag.
  - Node-aware: pressure is a per-node signal (every node runs its own writer
    at PRESSURE_FILE). The loop reads each node's pressure.json — locally for
    the platform's own node, over ``nodes.run_on`` for a remote node (spark) —
    and evicts only deploys placed on THAT node, scored against that node's own
    cpu/mem denominators. A node whose file is missing/stale is skipped
    (fail-safe), so a single-node site behaves exactly as before.
  - Victims are scored by priority_weight * (0.1 + resource_share): a
    low-priority high-mem program is evicted before a low-priority low-mem one.
  - When all metrics return to low and stay there RECOVER_S seconds, stopped
    programs are restarted in reverse eviction order (hysteresis + cooldown).

Standalone
----------
Like gpu_loop: sys.path.insert + import deploys/scheduler/groups, runs as a root
systemd service (root so it can kubectl exec into pods). Does NOT edit core
files. Recovery shells out to supervisorctl directly (same invocation as
deploys._supctl) rather than adding a public start() to deploys.py.

State: /opt/yatterra/priority_kill_state.json (root 600, atomic).
Log:   /opt/yatterra/priority_kill.log.

Tunables (env)
--------------
PRIORITY_KILL_POLL_S (5), PRIORITY_KILL_HIGH (0.80), PRIORITY_KILL_CRIT (0.92),
PRIORITY_KILL_RECOVER_LOW (0.40), PRIORITY_KILL_GPU_MEM_HARD (0.97),
PRIORITY_KILL_RECOVER_S (30),
PRIORITY_KILL_COOLDOWN_S (60), PRIORITY_KILL_STALE_S (30),
PRIORITY_KILL_FILE (/mnt/sdb/shared/pressure/pressure.json).
"""
import json
import os
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import siteconf     # noqa: E402
import deploys      # noqa: E402
import scheduler    # noqa: E402
import groups       # noqa: E402
import logutil      # noqa: E402
import locks        # noqa: E402
import nodes        # noqa: E402

POLL_S = float(os.environ.get("PRIORITY_KILL_POLL_S", "5"))
THRESH_HIGH = float(os.environ.get("PRIORITY_KILL_HIGH", "0.80"))
THRESH_CRIT = float(os.environ.get("PRIORITY_KILL_CRIT", "0.92"))
RECOVER_LOW = float(os.environ.get("PRIORITY_KILL_RECOVER_LOW", "0.40"))
# Near-OOM VRAM guard, deliberately high: co-located GPU workloads keep a high
# permanent gpu_mem baseline (~0.7-0.93), so only genuine near-OOM VRAM forces a
# GPU eviction to the top tier. Kept symmetric with metric_low() below.
GPU_MEM_HARD = float(os.environ.get("PRIORITY_KILL_GPU_MEM_HARD", "0.97"))
RECOVER_S = float(os.environ.get("PRIORITY_KILL_RECOVER_S", "30"))
# Grace before a victim is restarted because its deploy record vanished: the
# record is briefly absent while deploys.run() rewrites it, and we must not
# drop the pending entry in that window.
RECOVER_MISSING_GRACE_S = float(
    os.environ.get("PRIORITY_KILL_RECOVER_MISSING_GRACE_S", "600"))
COOLDOWN_S = float(os.environ.get("PRIORITY_KILL_COOLDOWN_S", "60"))
STALE_S = float(os.environ.get("PRIORITY_KILL_STALE_S", "30"))
PRESSURE_FILE = os.environ.get(
    "PRIORITY_KILL_FILE",
    os.path.join(siteconf.PRESSURE_DIR, "pressure.json"))

STATE_FILE = siteconf.path("priority_kill_state.json")
LOG = siteconf.path("priority_kill.log")

PRIO_WEIGHT = {"best_effort": 1.0, "normal": 0.5, "critical": 0.0}


def log(msg):
    logutil.write(LOG, f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")


# --- state --------------------------------------------------------------------

def load_state():
    if not os.path.exists(STATE_FILE):
        return {"stopped": [], "low_since": None, "cooldown": {}}
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
        d.setdefault("stopped", [])
        d.setdefault("low_since", None)
        d.setdefault("cooldown", {})
        return d
    except Exception:
        return {"stopped": [], "low_since": None, "cooldown": {}}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)
    try:
        os.chmod(STATE_FILE, 0o600)
    except OSError:
        pass


# --- host / pod resource views ------------------------------------------------

def _nodes():
    """Nodes to police (registry order). Falls back to the default node so a
    single-node site is unchanged."""
    try:
        ns = nodes.names()
        if ns:
            return ns
    except Exception:
        pass
    return [scheduler.DEFAULT_NODE]


def host_total_mem_mib(node=None):
    if node and node != scheduler.DEFAULT_NODE:
        try:
            ok, out = nodes.run_on(
                node, "free -m | awk '/^Mem:/{print $2}'", timeout=15)
            if ok:
                n = int((out or "").strip().split()[-1])
                if n > 0:
                    return n
        except Exception:
            pass
        return 1
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k.strip() == "MemTotal":
                    return int(v.split()[0]) // 1024  # KiB -> MiB
    except Exception:
        pass
    return 1


def host_total_cores(node=None):
    if node and node != scheduler.DEFAULT_NODE:
        try:
            ok, out = nodes.run_on(node, "nproc", timeout=15)
            if ok:
                n = int((out or "").strip().split()[-1])
                if n > 0:
                    return n
        except Exception:
            pass
        return 1
    n = os.cpu_count() or 1
    return n


def _parse_cpu(s):
    """'222m' -> 0.222 cores, '2' -> 2.0."""
    s = (s or "").strip()
    if not s:
        return 0.0
    if s.endswith("m"):
        try:
            return int(s[:-1]) / 1000.0
        except ValueError:
            return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _parse_mem_mib(s):
    """'5321Mi' -> 5321, '2Gi' -> 2048."""
    s = (s or "").strip()
    if not s:
        return 0.0
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 * 1024}
    for u, mul in units.items():
        if s.endswith(u):
            try:
                return int(s[:-2]) * mul
            except ValueError:
                return 0.0
    try:
        return int(s) / (1024 * 1024)  # raw bytes -> MiB
    except ValueError:
        return 0.0


def pod_usage_by_group(node=None):
    """{group: {"cpu": cores, "mem": mib}} — cgroup v2 first, kubectl top as fallback.

    ``kubectl top pod`` reports a 1-minute rate from metrics-server, so a burst
    that starts between two cycles is invisible to the victim score. cgroup v2
    exposes the raw counters the kubelet itself reads (cgroup_stats.sample_live),
    giving a real current rate. sample_live blocks ~1s (it takes two readings);
    that is fine at POLL_S=5 and keeps its own snapshot local, so the req_loop's
    sampling window is not perturbed. Any failure falls back to kubectl top.

    ``node`` selects the node whose cgroup to read: the default node reads the
    platform host's own cgroup v2; a remote node (spark) can't be read from here
    (cgroup_stats is local-only) so it falls back to the cluster-wide
    ``kubectl top`` — which already covers spark pods — and build_candidates
    filters the result down to that node.
    """
    if node and node != scheduler.DEFAULT_NODE:
        return pod_top_by_group()
    try:
        import cgroup_stats
        live = cgroup_stats.sample_live()
        if live:
            return {g: {"cpu": float(c), "mem": float(m) * 1024.0}  # GiB -> MiB
                    for g, (c, m) in live.items()}
    except Exception:
        pass
    return pod_top_by_group()


def pod_top_by_group():
    """Return {group_name: {"cpu": cores, "mem": mib}} via `kubectl top pod`.
    Pods are matched to groups by name prefix group-<name>- (group names contain
    dashes, so prefix-match against known groups, not split)."""
    out = {}
    try:
        r = subprocess.run(
            ["kubectl", "-n", groups.NS, "top", "pod", "--no-headers"],
            capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return out
        # known group names for prefix matching
        try:
            known = list(groups.load_state().get("groups", {}).keys())
        except Exception:
            known = []
        known_sorted = sorted(known, key=len, reverse=True)  # longest first
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            pod, cpu, mem = parts[0], parts[1], parts[2]
            gname = None
            for g in known_sorted:
                if pod.startswith(f"group-{g}-"):
                    gname = g
                    break
            if not gname:
                continue
            out[gname] = {"cpu": _parse_cpu(cpu), "mem": _parse_mem_mib(mem)}
    except Exception:
        pass
    return out


def gpu_total_mem(node=None):
    """Return {gpu_index: total_vram_mib} from scheduler.sample(node)."""
    out = {}
    for g in scheduler.sample(node):
        out[g["index"]] = g["vram_used"] + g["vram_free"]
    return out


# --- pressure -----------------------------------------------------------------

def read_pressure(node=None):
    """Return a node's pressure dict, or None if missing/stale.

    Pressure is per-node (each node runs its own writer at PRESSURE_FILE): the
    platform's own node reads the local file, a remote node (spark) is read over
    ``nodes.run_on`` at the same path. Any parse failure / staleness → None
    (fail-safe: that node is simply skipped this cycle).
    """
    raw = None
    try:
        if node and node != scheduler.DEFAULT_NODE:
            ok, out = nodes.run_on(node, f"cat {PRESSURE_FILE}", timeout=15)
            raw = out if ok else None
        else:
            with open(PRESSURE_FILE) as f:
                raw = f.read()
    except Exception:
        raw = None
    if not raw:
        return None
    # the remote command may interleave a banner/warning; take the JSON object.
    i, j = raw.find("{"), raw.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        p = json.loads(raw[i:j + 1])
    except Exception:
        return None
    ts = p.get("ts")
    if ts is None or time.time() - float(ts) > STALE_S:
        return None
    return p


def group_priority(group):
    """Read PRIORITY env from the group's state (default normal)."""
    try:
        g = groups.load_state().get("groups", {}).get(group, {})
        return (g.get("env") or {}).get("PRIORITY", "normal") or "normal"
    except Exception:
        return "normal"


def is_gpu_program(rec):
    kind = (rec.get("kind") or "serve").lower()
    if kind == "train":
        return True
    if rec.get("gpu") in ("", None, "None"):
        return False
    # stale-booked card: a CPU/NPU/Windows pod can never see a GPU, yet older
    # alloc records carry gpu=<idx> for such groups. A saturated card it cannot
    # use must not evict it (unisso/zap/sysudate were cycled this way, 2026-12).
    try:
        import scheduler
        return scheduler.group_has_gpu(rec.get("group"))
    except Exception:
        return True


def relevant_metrics(rec):
    m = {"cpu", "mem", "bw"}
    if is_gpu_program(rec):
        m.add("gpu")
    return m


def gpu_card(p, gpu_idx):
    """Per-card dict from p['gpu_cards'] for gpu_idx, or None if unavailable."""
    cards = p.get("gpu_cards")
    if not isinstance(cards, list) or gpu_idx is None:
        return None
    for c in cards:
        if isinstance(c, dict) and str(c.get("index")) == str(gpu_idx):
            return c
    return None


def gpu_signal(p, rec=None):
    """(util, vram_frac) for a GPU program, attributed to *its own* card.

    v1 read the host-wide cross-card average, so a single saturated card was
    diluted by its idle siblings (a genuine one-card hog read as ~0.33 and never
    tripped the tier) and a program on an idle card could be evicted for a
    neighbour's load. When the deploy's card index is known and present in the
    pressure file we use that card; otherwise fall back to the host max
    (``gpu_max``) and finally to the v1 average. Never raises.
    """
    def _f(x):
        return float(x) if isinstance(x, (int, float)) else None
    idx = rec.get("gpu") if isinstance(rec, dict) else None
    card = gpu_card(p, idx)
    if card is not None:
        util, vram = _f(card.get("util")), _f(card.get("mem"))
        if util is not None or vram is not None:
            return (util, vram)
    util = _f(p.get("gpu_max"))
    if util is None:
        util = _f(p.get("gpu"))
    return (util, _f(p.get("gpu_mem")))


def pressure_value(metric, p, rec=None):
    if metric == "gpu":
        # SM utilisation of the program's own card drives the tier, but genuine
        # near-OOM VRAM on that card (>= GPU_MEM_HARD) escalates to the top tier
        # regardless of SM. The normal co-located gpu_mem baseline (~0.93) is
        # intentionally ignored so it cannot evict on its own; this mirrors
        # metric_low()'s symmetric gate.
        util, vram = gpu_signal(p, rec)
        if (vram or 0) >= GPU_MEM_HARD:
            return 1.0
        return util if util is not None else 0.0
    v = p.get(metric)
    return v if isinstance(v, (int, float)) else 0.0


# --- one cycle ----------------------------------------------------------------

def build_candidates(p, top, gpu_tot, st, node=None):
    """Return list of candidate dicts for running deploys on ``node`` with their
    pressure tier and score. Only non-critical, currently-running, not-in-cooldown.

    ``p``/``top``/``gpu_tot`` must describe the SAME node (its own pressure
    file, its own resource denominators). The node scoping is enforced by
    ``scheduler.all_deploys(node)`` so a host-local pressure signal can never
    evict a deploy placed on a different node.
    """
    node = node or scheduler.DEFAULT_NODE
    host_mem = host_total_mem_mib(node) or 1
    host_cores = host_total_cores(node) or 1
    now = time.time()
    cands = []
    for did, rec in scheduler.all_deploys(node).items():
        try:
            if rec.get("status") != "running":
                continue
            group = rec.get("group")
            if not group:
                continue
            prio = group_priority(group)
            if prio not in PRIO_WEIGHT or prio == "critical":
                continue
            # skip if in cooldown
            if did in st.get("cooldown", {}) and now < st["cooldown"][did]:
                continue
            # skip if already in stopped list
            if any(s["deploy_id"] == did for s in st.get("stopped", [])):
                continue
            rel = relevant_metrics(rec)
            vals = {m: pressure_value(m, p, rec) for m in rel}
            maxval = max(vals.values()) if vals else 0.0
            if maxval >= THRESH_CRIT:
                tier = 2
            elif maxval >= THRESH_HIGH:
                tier = 1
            else:
                continue  # not pressured
            # tier 1 only best_effort; tier 2 also normal
            if tier == 1 and prio != "best_effort":
                continue
            # score: priority_weight * (0.1 + usage)
            usage = 0.0
            for m, v in vals.items():
                if v < THRESH_HIGH:
                    continue  # only count pressured metrics
                if m == "gpu":
                    vram = rec.get("vram")
                    gidx = rec.get("gpu")
                    tot = gpu_tot.get(gidx) if isinstance(gidx, int) else None
                    if vram and tot:
                        share = float(vram) / float(tot)
                    else:
                        share = 1.0
                elif m == "mem":
                    share = top.get(group, {}).get("mem", 0.0) / host_mem
                elif m == "cpu":
                    share = top.get(group, {}).get("cpu", 0.0) / host_cores
                else:  # bw
                    share = 1.0
                usage = max(usage, share)
            score = PRIO_WEIGHT[prio] * (0.1 + usage)
            hit = [m for m, v in vals.items() if v >= THRESH_HIGH]
            cands.append({
                "deploy_id": did, "group": group, "priority": prio,
                "tier": tier, "score": round(score, 4),
                "maxval": round(maxval, 3), "hit": hit,
                "kind": rec.get("kind"), "gpu": rec.get("gpu"),
                "vram": rec.get("vram"), "node": node,
            })
        except Exception as e:
            log(f"candidate skip {did}: {e!r}")
    return cands


def supervisorctl_start(group, dep_id):
    """Restart a stopped supervised program. Shells out the same way as
    deploys._supctl (su -l cloud -c '~/.local/bin/supervisorctl ...') without
    touching core. Returns (rc, out+err)."""
    pod = deploys.resolve_pod(group)
    if not pod:
        return 1, "no pod"
    inner = (f"~/.local/bin/supervisorctl -c ~/deploy/supervisord.conf "
             f"start deploy-{dep_id}")
    try:
        r = subprocess.run(
            ["kubectl", "-n", groups.NS, "exec", "-i", pod,
             "--", "su", "-l", "cloud", "-c", inner],
            capture_output=True, text=True, timeout=30)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 1, repr(e)


def is_program_running(group, dep_id):
    """supervisorctl status deploy-<id> -> state token (RUNNING/STOPPED/...)."""
    pod = deploys.resolve_pod(group)
    if not pod:
        return False
    inner = (f"~/.local/bin/supervisorctl -c ~/deploy/supervisord.conf "
             f"status deploy-{dep_id}")
    try:
        r = subprocess.run(
            ["kubectl", "-n", groups.NS, "exec", "-i", pod,
             "--", "su", "-l", "cloud", "-c", inner],
            capture_output=True, text=True, timeout=15)
        return r.returncode == 0 and "RUNNING" in (r.stdout or "")
    except Exception:
        return False


def _evict_notify(group, name, c, msg, churn=False):
    """驱逐推送 (at-most-once per event_key). 被驱逐的组毫不知情是 2026-12-09
    unisso 事故的放大器: SSO 断了半小时才发现。收件人=组成员+超管。"""
    try:
        import pwa_alerts
        supers = set()
        try:
            import users
            supers = {u.get("username") for u in users.list_users()
                      if u.get("role") in ("super", "admin")}
        except Exception:
            pass
        title = ("驱逐熔断：%s 已反复被压力驱逐，本次起不再驱逐" % name) if churn else (
            "压力驱逐：%s 已被停止" % name)
        body = ("组 %s 的部署 %s 因节点压力被驱逐并停止。\n"
                "指标: %s (tier=%s, score=%s)\n节点: %s\n%s\n"
                "压力缓解后约 %d 秒会自动恢复；若反复出现请联系管理员。"
                % (group, name, ",".join(c.get("hit") or []), c.get("tier"),
                   c.get("score"), c.get("node"), msg, int(RECOVER_S)))
        pwa_alerts.notify_event(
            "pkill-evict-%s-%s-%s" % (group, c["deploy_id"], int(time.time())),
            group, title, body, url="/", kind="pkill-evict",
            extra={"urgency": "high" if churn else "normal"},
            extra_recipients=supers or None)
    except Exception:
        log("evict notify failed (non-fatal): %s" % traceback.format_exc(limit=2))


CHURN_WINDOW_S = float(os.environ.get("PRIORITY_KILL_CHURN_WINDOW_S", "3600"))
CHURN_MAX = int(os.environ.get("PRIORITY_KILL_CHURN_MAX", "3"))


def _churn_count(st, did):
    """该 deploy 在 CHURN_WINDOW_S 内被驱逐的次数(含 stopped 列表条目)。"""
    now = time.time()
    ts = [t for t in st.get("evict_ts", {}).get(did, [])
          if now - t < CHURN_WINDOW_S]
    return len(ts)


def do_evict(cands, st, dry):
    """Pick victims by tier (highest tier first, then score desc), stop them."""
    # quota per tier
    quota = {2: 2, 1: 1}
    # order: tier desc, score desc
    cands.sort(key=lambda c: (-c["tier"], -c["score"]))
    stopped_now = []
    used = {1: 0, 2: 0}
    for c in cands:
        if used[c["tier"]] >= quota[c["tier"]]:
            continue
        used[c["tier"]] += 1
        group, did = c["group"], c["deploy_id"]
        # 抖动熔断: 1h 内已驱逐 >= CHURN_MAX 次 → 不再驱逐(防 evict↔recover
        # 循环把服务打挂, 2026-12-09 unisso 每 2-20 分钟被误驱逐的教训)
        if _churn_count(st, did) >= CHURN_MAX:
            log(f"churn-break {group}/{did}: {_churn_count(st, did)} evictions "
                f"in {int(CHURN_WINDOW_S)}s, holding off")
            _evict_notify(group, (deploys.get(group, did) or {}).get("name", did),
                          c, "已熔断：短时间内反复驱逐，疑似归因异常", churn=True)
            continue
        dep = deploys.get(group, did)
        if not dep:
            log(f"evict skip {group}/{did}: deploy record gone")
            continue
        if dry:
            log(f"[DRY] would stop {group}/{dep['name']} prio={c['priority']} "
                f"tier={c['tier']} score={c['score']} hit={c['hit']}")
            stopped_now.append(c)
            continue
        try:
            # P1-c: prefer deferring a delayable train (park -> valley-gated
            # re-admission) over killing it.  Off unless DEFER_OK=true.
            try:
                import defer_queue
                if defer_queue.should_defer(group, dep):
                    defer_queue.enqueue(group, dep, by="evict")
                    deploys.park(group, dep)
                    log(f"defer {group}/{dep['name']} prio={c['priority']} "
                        f"tier={c['tier']} score={c['score']} (evict -> 可延迟队列)")
                    continue        # queue owns it now; not a do_recover victim
            except Exception:
                pass
            ok, msg = deploys.stop(group, dep)
            log(f"evict {group}/{dep['name']} prio={c['priority']} "
                f"tier={c['tier']} score={c['score']} hit={c['hit']} ok={ok} "
                f"({msg})")
            if ok:
                stopped_now.append(c)
                st.setdefault("evict_ts", {}).setdefault(did, []).append(time.time())
                _evict_notify(group, dep["name"], c, msg)
        except Exception as e:
            log(f"evict error {group}/{did}: {e!r}\n{traceback.format_exc()}")
    for c in stopped_now:
        st.setdefault("stopped", []).append({
            "deploy_id": c["deploy_id"], "group": c["group"],
            "name": c.get("kind", ""), "ts": time.time(),
            "score": c["score"], "metrics": c["hit"],
            "tier": c["tier"], "gpu": c.get("gpu"),
            "node": c.get("node") or scheduler.DEFAULT_NODE,
        })
    return len(stopped_now)


def metric_low(p, m, rec=None):
    """Is metric m relaxed below RECOVER_LOW?

    For 'gpu' we gate on SM utilisation only, NOT the permanent gpu_mem
    baseline: a host running any co-resident GPU workload sits at a high
    gpu_mem baseline (0.7+), so folding gpu_mem into the gate would pin it shut
    forever. But the gate must stay SYMMETRIC with pressure_value(): if we ever
    evicted on genuine near-OOM VRAM (vram >= GPU_MEM_HARD), we must not recover
    until that VRAM actually drops back below GPU_MEM_HARD. So 'gpu' is relaxed
    only when SM < RECOVER_LOW AND vram < GPU_MEM_HARD. Both readings come from
    the same card the victim was evicted on (via ``rec``; host-wide when None).
    """
    if m == "gpu":
        util, vram = gpu_signal(p, rec)
        if util is None:
            return True  # missing SM can't block recovery
        if (vram or 0) >= GPU_MEM_HARD:
            return False  # still near-OOM: symmetric with pressure_value()
        return util < RECOVER_LOW
    v = p.get(m)
    if not isinstance(v, (int, float)):
        return True  # missing metric can't block recovery
    return v < RECOVER_LOW


def victim_metrics_low(p, entry):
    """True when every metric this victim was evicted for is relaxed.

    The victim's own card (``entry['gpu']``, recorded at eviction time) is passed
    through so the gpu gate is measured on the same card it was evicted on.
    """
    ms = entry.get("metrics") or ["cpu", "mem", "bw"]
    rec = {"gpu": entry.get("gpu")} if entry.get("gpu") not in (None, "") else None
    return all(metric_low(p, m, rec) for m in ms)


def all_metrics_low(p):
    """Host-wide relaxation check (used only for logging/back-compat)."""
    return all(metric_low(p, m) for m in ("cpu", "gpu", "mem", "bw"))


def do_recover(p, st, dry, node=None):
    """Restart this node's stopped programs once the metrics *they were evicted
    for* are relaxed and have stayed relaxed for RECOVER_S.

    Per-victim hysteresis (low_since stored on each entry) rather than a single
    host-wide gate: a victim stopped for 'bw' must not be held hostage by
    unrelated gpu/mem pressure, and vice versa. ``p`` is this node's pressure
    file and only victims recorded on the same node are considered (entries
    written before the node field existed count as the default node).
    """
    node = node or scheduler.DEFAULT_NODE
    now = time.time()
    stopped = st.get("stopped", [])
    mine = [e for e in stopped
            if (e.get("node") or scheduler.DEFAULT_NODE) == node]
    if not mine:
        return 0

    # host-wide view, for the log line only
    st["low_since"] = st.get("low_since") or (now if all_metrics_low(p) else None)
    if not all_metrics_low(p):
        st["low_since"] = None

    recovered = 0
    for entry in reversed(mine):
        group, did = entry["group"], entry["deploy_id"]
        try:
            if not victim_metrics_low(p, entry):
                entry.pop("low_since", None)
                continue
            if entry.get("low_since") is None:
                entry["low_since"] = now
                continue
            if now - entry["low_since"] < RECOVER_S:
                continue
            dep = deploys.get(group, did)
            if not dep:
                # Record briefly absent while deploys.run() rewrites it — only
                # give up once it has been missing well past that window.
                if now - float(entry.get("ts") or now) > RECOVER_MISSING_GRACE_S:
                    log(f"recover skip {group}/{did}: record gone")
                    entry["_drop"] = True
                continue
            if is_program_running(group, did):
                log(f"recover skip {group}/{dep['name']}: already running")
                entry["_drop"] = True
                recovered += 1
                continue
            if dry:
                log(f"[DRY] would start {group}/{dep['name']} "
                    f"(metrics={entry.get('metrics')})")
                recovered += 1
                continue
            # P1-c: hold a delayable train's restart until a valley (off unless
            # DEFER_OK=true; non-deferrable victims are byte-for-byte unchanged).
            try:
                import defer_queue, timeline
                if defer_queue.should_defer(group, dep) and not timeline.is_valley(now):
                    continue
            except Exception:
                pass
            rc, msg = supervisorctl_start(group, did)
            log(f"recover start {group}/{dep['name']} "
                f"metrics={entry.get('metrics')} rc={rc} ({msg})")
            if rc == 0:
                entry["_drop"] = True
                recovered += 1
                st.setdefault("cooldown", {})[did] = now + COOLDOWN_S
        except Exception as e:
            log(f"recover error {group}/{did}: {e!r}")

    # drop entries we recovered / that no longer exist; keep the rest pending
    remaining = []
    for entry in stopped:
        if entry.pop("_drop", False):
            continue
        remaining.append(entry)
    st["stopped"] = remaining
    return recovered


def cycle(dry=False):
    st = load_state()
    dirty = False
    for node in _nodes():
        p = read_pressure(node)
        if p is None:
            continue  # no signal for this node, fail-safe
        top = pod_usage_by_group(node)
        gpu_tot = gpu_total_mem(node)
        cands = build_candidates(p, top, gpu_tot, st, node)
        if cands:
            tiers = sorted(set(c["tier"] for c in cands), reverse=True)
            log(f"[{node}] pressured candidates: {len(cands)} tiers={tiers}")
        n_evict = do_evict(cands, st, dry)
        n_recov = do_recover(p, st, dry, node)
        if n_evict or n_recov or cands:
            dirty = True
    # Persist whenever there is pending recovery bookkeeping: do_recover updates
    # per-entry low_since every cycle, and those timestamps must survive the
    # reload in the next cycle or the hysteresis timer never advances.
    if dirty or st.get("stopped"):
        save_state(st)


def main():
    import sys
    dry = "--once" in sys.argv[1:] or "--dry" in sys.argv[1:]
    once = "--once" in sys.argv[1:]
    with locks.try_lock("priority_kill") as acquired:
        if not acquired:
            log("priority_kill already running elsewhere; exiting")
            return
        log(f"priority_kill start (poll={POLL_S}s high={THRESH_HIGH} "
            f"crit={THRESH_CRIT} recover_low={RECOVER_LOW} recover_s={RECOVER_S}"
            f"{' DRY' if dry else ''})")
        while True:
            try:
                cycle(dry)
            except Exception as e:
                log(f"loop error: {e!r}\n{traceback.format_exc()}")
            if once:
                break
            time.sleep(POLL_S)


if __name__ == "__main__":
    main()
