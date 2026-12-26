#!/usr/bin/env python3
"""Watch node placement and the /data image, and repair only the safe drift.

Safe means no pod restart and no cross-node copy:

- image missing or smaller than the recorded quota → create or grow online
- image present but not mounted, and the pod is not in the middle of a move
  → mount it
- a finished move left ``source_cleanup`` → delete that leftover tree when
  the two nodes do not share a disk
- a group directory exists on a node with no matching group record (a delete
  that could not reach the node, or one that crashed) → reclaim the whole tree
  once it is old enough, guarded against a wiped/short ``groups.json``

CPU/memory limit drift is reported and left for the owner. Shrinking /data,
moving a pod, and restarting it are never done from this loop.
"""
import logging
import os
import re
import threading
import time

import audit
import siteconf

log = logging.getLogger("group_guard")

INTERVAL = int(os.environ.get("YATTERRA_GROUP_GUARD_INTERVAL", "600"))
_cache = {}
_cache_lock = threading.Lock()
_started = False
_start_lock = threading.Lock()

# --- orphan group-disk reaper --------------------------------------------- #
# A group directory whose name is not in groups.json is disk left behind by a
# delete that never finished (node unreachable, crash, endpoint down). Reclaim
# it, but only under guards, because a *wiped* groups.json would otherwise make
# every directory look orphaned — that is exactly the pg-volume-loss shape and
# must never turn into a mass delete.
ORPHAN_ENABLED = (os.environ.get("YATTERRA_ORPHAN_REAP", "1").strip().lower()
                  not in ("0", "false", "no", "off"))
# Only touch a directory that has been orphaned for at least this long, so a
# group created a moment ago (dir made before its record is saved) is safe.
ORPHAN_GRACE = int(os.environ.get("YATTERRA_ORPHAN_GRACE_S", "3600"))
# Refuse a sweep whose candidates exceed this share of the live groups.
ORPHAN_MAX_SHARE = float(os.environ.get("YATTERRA_ORPHAN_MAX_SHARE", "0.34"))
ORPHAN_MIN = int(os.environ.get("YATTERRA_ORPHAN_MIN", "4"))
# Extra never-reap names (comma separated), e.g. a hand-placed helper dir.
ORPHAN_PROTECT = {n.strip() for n in
                  os.environ.get("YATTERRA_ORPHAN_PROTECT", "").split(",") if n.strip()}
# The exact rule create_group enforces (groups.py): lowercase alnum + '-',
# <= 57 chars. Anything else under the data root is not a group directory.
_ORPHAN_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\Z")
_ORPHAN_NAME_MAX = 57



def _gi(n):
    return f"{n / (1024 ** 3):.1f}Gi"


def _live_limits(name):
    """CPU/memory limits on the live Deployment, or None when kubectl cannot say."""
    import groups
    r = groups.kubectl(
        "get", "deployment", f"group-{name}",
        "-o", "jsonpath={.spec.template.spec.containers[0].resources.limits.cpu}"
              "|{.spec.template.spec.containers[0].resources.limits.memory}",
        check=False, timeout=15)
    if r.returncode != 0 or "|" not in (r.stdout or ""):
        return None
    cpu, mem = (r.stdout or "").split("|", 1)
    if not cpu and not mem:
        return None
    return {"cpu": cpu, "mem": mem}


def _default_probe(name, node):
    import hdd_quota
    return hdd_quota.probe(name, None if node in (None, "", "auto") else node)


def _scan_node(node):
    """``(ok, {name: age_seconds})`` for dirs under GROUP_DATA_ROOT on ``node``.

    ``ok`` is False only when the node could not be read (SSH/key failure) —
    a node whose data root does not exist yet returns ``(True, {})`` so a plain
    "nothing there" never masquerades as an outage.
    """
    import nodes
    import shlex
    root = shlex.quote(str(siteconf.GROUP_DATA_ROOT).rstrip("/"))
    script = (
        'd=' + root + '; [ -d "$d" ] || exit 0; '
        'now=$(date +%s); '
        'for p in "$d"/*/; do [ -d "$p" ] || continue; '
        'n=${p%/}; n=${n##*/}; '
        'a=$(stat -c %Y "$p" 2>/dev/null || echo "$now"); '
        'echo "$n $((now-a))"; done'
    )
    ok, out = nodes.run_on(node, script, timeout=30)
    if not ok:
        return False, (out or "").strip()[:200]
    dirs = {}
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            dirs[parts[0]] = int(parts[1])
        except ValueError:
            continue
    return True, dirs


def _deploy_exists(name):
    """True / False when ``group-<name>`` is knowably (not) deployed, None when
    kubectl cannot tell. Only a definite False clears a name for reaping — a
    failed or unreadable query must never be read as "the pod is gone"."""
    import groups
    try:
        r = groups.kubectl("get", "deployment", f"group-{name}",
                            check=False, timeout=15)
    except Exception:
        return None
    if r.returncode == 0:
        return True
    err = (getattr(r, "stderr", "") or "") + (getattr(r, "stdout", "") or "")
    if "NotFound" in err or "not found" in err.lower():
        return False
    return None


def reap_orphans(report_only=False):
    """Reclaim group directories on every node whose group no longer exists.

    Safe by construction: never runs against an empty groups.json, skips names
    that are not group names, only touches dirs older than ORPHAN_GRACE, and
    aborts a whole sweep whose candidate count is a suspicious share of the
    live groups (the wiped-state signature). Returns a report dict.
    """
    import groups
    import nodes
    out = {"reaped": [], "failed": [], "skipped": [], "unreachable": [],
           "suspect": False, "dry_run": bool(report_only)}
    if not ORPHAN_ENABLED:
        return out
    try:
        state = groups.load_state()
    except Exception as e:
        log.warning("orphan reap: load_state failed: %s", e)
        return out
    live = set((state.get("groups") or {}).keys())
    if not live:
        out["suspect"] = True
        return out
    protected = ORPHAN_PROTECT | live | {"lost+found"}
    cands = []
    for node in groups._disk_nodes():
        ok, info = _scan_node(node)
        if not ok:
            out["unreachable"].append({"node": node, "error": info})
            # An auth failure here is exactly the "rotation missed a host"
            # symptom: record it so it is not only discovered at delete time.
            if "publickey" in info or "Permission denied" in info:
                audit.record("orphan_scan_auth_failed",
                             detail=f"{node}: {info}", module="group_guard")
            continue
        for name, age in info.items():
            if (name in protected or len(name) > _ORPHAN_NAME_MAX
                    or not _ORPHAN_NAME.fullmatch(name)):
                continue
            if age < ORPHAN_GRACE:
                out["skipped"].append({"name": name, "node": node,
                                       "reason": "recent", "age_s": age})
                continue
            cands.append((name, node))
    # Belt and braces: a name with a live Deployment is not an orphan even if
    # its record is missing (a pod that outlived a wiped record). Only a
    # definite "no such deployment" clears a name to be reaped.
    keep = []
    for name, node in cands:
        exists = _deploy_exists(name)
        if exists is True:
            out["skipped"].append({"name": name, "node": node, "reason": "live-pod"})
        elif exists is None:
            out["skipped"].append({"name": name, "node": node,
                                   "reason": "kubectl-unknown"})
        else:
            keep.append((name, node))
    cands = keep
    names = {n for n, _ in cands}
    if len(names) > max(ORPHAN_MIN, int(ORPHAN_MAX_SHARE * len(live))):
        out["suspect"] = True
        audit.record("orphan_reap_suspect",
                     detail=f"候选 {len(names)} 个 / 活跃组 {len(live)} 个，"
                            "疑似状态丢失，本次不回收", module="group_guard")
        return out
    if not cands:
        return out
    import hdd_quota
    for name, node in cands:
        if report_only:
            out["reaped"].append({"name": name, "node": node})
            continue
        ok, err = nodes.run_on(node, hdd_quota.erase_script(name), timeout=180)
        if ok:
            out["reaped"].append({"name": name, "node": node})
            audit.record("orphan_disk_reaped",
                         detail=f"{name} @ {node}（组已不存在）", module="group_guard")
        else:
            out["failed"].append({"name": name, "node": node,
                                  "error": (err or "").strip()[:200]})
            audit.record("orphan_disk_reap_failed",
                         detail=f"{name} @ {node}: {(err or '').strip()[:200]}",
                         module="group_guard")
    return out



def inspect(name, refresh=False, probe=None, limits=None):
    """Describe drift for one group. Uses a short cache unless ``refresh``."""
    now = time.time()
    if not refresh:
        with _cache_lock:
            hit = _cache.get(name)
        if hit and now - hit[0] < 45:
            return hit[1]
    report = _inspect_fresh(name, probe or _default_probe, limits if limits is not None else _live_limits)
    with _cache_lock:
        _cache[name] = (now, report)
    return report


def _inspect_fresh(name, probe, limits):
    import groups
    import nodes
    state = groups.load_state()
    g = (state.get("groups") or {}).get(name)
    if not g:
        raise ValueError(f"组 {name} 不存在")
    findings = []
    node = nodes.node_for(g) or nodes.DEFAULT_NODE
    storage = g.get("storage") or groups.DEFAULT_STORAGE
    declared = groups._qty_bytes(storage)
    disk = {"declared": storage, "declared_bytes": declared, "image_bytes": None, "mounted": None}
    is_vm = g.get("type") in ("windows", "android")
    if is_vm:
        findings.append({
            "code": "vm", "level": "info", "auto": False,
            "message": "android / windows 不使用 /data 镜像，也不能换节点。",
        })
    else:
        try:
            disk.update(probe(name, node))
        except Exception as e:
            findings.append({
                "code": "probe_failed", "level": "warn", "auto": False,
                "message": f"读不到 {node} 上的 /data 镜像: {e}",
            })
        else:
            size = disk.get("image_bytes") or 0
            if size <= 0:
                findings.append({
                    "code": "missing", "level": "warn", "auto": True,
                    "message": f"{node} 上还没有 /data 镜像，自动修复会按 {storage} 建一块。",
                })
            elif size < declared:
                findings.append({
                    "code": "short", "level": "warn", "auto": True,
                    "message": f"/data 镜像是 {_gi(size)}，记录是 {storage}。自动修复会在线扩容，不重启。",
                })
            elif size > declared:
                findings.append({
                    "code": "larger", "level": "info", "auto": False,
                    "message": f"/data 镜像（{_gi(size)}）比记录的 {storage} 大。平台不会缩小它。",
                })
            elif not disk.get("mounted"):
                findings.append({
                    "code": "unmounted", "level": "warn", "auto": True,
                    "message": f"/data 镜像在 {node} 上但没有挂载。自动修复会挂上，不重启。",
                })
    leftover = g.get("source_cleanup")
    if leftover:
        findings.append({
            "code": "source_cleanup", "level": "warn", "auto": True,
            "message": f"换节点后 {leftover} 上还留着一份目录，自动修复会再删一次。",
        })
    if not is_vm and limits is not None:
        try:
            live = limits(name) if callable(limits) else limits
        except Exception:
            live = None
        if live:
            try:
                cpu_drift = groups._cpu_milli(live.get("cpu") or 0) != groups._cpu_milli(g.get("cpu") or 0)
            except Exception:
                cpu_drift = str(live.get("cpu")) != str(g.get("cpu"))
            try:
                mem_drift = groups._qty_bytes(live.get("mem") or 0) != groups._qty_bytes(g.get("mem") or 0)
            except Exception:
                mem_drift = str(live.get("mem")) != str(g.get("mem"))
            if cpu_drift or mem_drift:
                findings.append({
                    "code": "limits_drift", "level": "warn", "auto": False,
                    "message": (f"正在跑的上限是 CPU {live.get('cpu')} / 内存 {live.get('mem')}，"
                                f"记录是 CPU {g.get('cpu')} / 内存 {g.get('mem')}。"
                                "对齐会重启 Pod，需要你确认。"),
                })
    healthy = not any(f["level"] == "warn" for f in findings)
    return {
        "name": name,
        "node": g.get("node") or "auto",
        "node_effective": node,
        "type": g.get("type"),
        "storage": disk,
        "findings": findings,
        "healthy": healthy,
        "operation": groups.operation(name),
    }


def summary(name):
    """One paragraph for the pod AI panel. Does not open SSH."""
    with _cache_lock:
        hit = _cache.get(name)
    if not hit:
        return "节点与 /data 巡检还没有结果。设置页可以立即检查；后台大约每 10 分钟查一次。"
    report = hit[1]
    if report.get("healthy"):
        return (f"节点与 /data 一致：调度 {report.get('node_effective')}，"
                f"配额 {report.get('storage', {}).get('declared')}。")
    lines = [f"节点与 /data 巡检（{report.get('node_effective')}）:"]
    for f in report.get("findings") or []:
        lines.append(f"- {f.get('message')}")
    lines.append("自动修复只做在线扩容、补挂载和删除换节点残留。不会自动换节点，也不会为了对齐 CPU 重启。")
    return "\n".join(lines)


def repair(name, probe=None, limits=None):
    """Run the safe fixes. Returns ``{"actions": [...], "report": ...}``."""
    import groups
    import nodes
    if groups.operation(name):
        raise RuntimeError(f"{name} 正在{groups.operation(name)}，自动修复先让开")
    with groups.group_operation(name, "自动修复"):
        report = _inspect_fresh(name, probe or _default_probe, limits if limits is not None else _live_limits)
        actions = []
        state = groups.load_state()
        g = state["groups"].get(name)
        if not g:
            raise ValueError(f"组 {name} 不存在")
        codes = {f["code"] for f in report["findings"] if f.get("auto")}
        if codes & {"missing", "short", "unmounted"} and g.get("type") not in ("windows", "android"):
            import hdd_quota
            node = nodes.node_for(g)
            status, _detail = hdd_quota.grow(name, g.get("storage") or groups.DEFAULT_STORAGE,
                                             None if node == "auto" else node)
            actions.append({"code": status, "message": f"/data {status}（{g.get('storage')}）"})
        if "source_cleanup" in codes:
            src = g.get("source_cleanup")
            dst = nodes.node_for(g)
            if src and not nodes.shares_group_storage(src, dst):
                import hdd_quota
                ok, out = nodes.run_on(src, hdd_quota.erase_script(name), timeout=180)
                if not ok:
                    actions.append({"code": "source_cleanup_failed",
                                    "message": f"仍删不掉 {src} 上的目录: {(out or '')[:200]}"})
                else:
                    g.pop("source_cleanup", None)
                    groups.save_state(state)
                    actions.append({"code": "source_cleanup", "message": f"已删除 {src} 上的残留目录"})
            elif src:
                g.pop("source_cleanup", None)
                groups.save_state(state)
                actions.append({"code": "source_cleanup", "message": "源和目标是同一份磁盘，已去掉残留标记"})
        fresh = _inspect_fresh(name, probe or _default_probe, limits if limits is not None else _live_limits)
        with _cache_lock:
            _cache[name] = (time.time(), fresh)
        if actions:
            audit.record("group_guard_repair",
                         detail=f"{name} " + "; ".join(a["message"] for a in actions),
                         module="group_guard")
        return {"actions": actions, "report": fresh}


def align_limits(name):
    """Rewrite the Deployment from recorded CPU/memory and restart the pod."""
    import groups
    with groups.group_operation(name, "对齐资源上限"):
        state = groups.load_state()
        g = state["groups"].get(name)
        if not g:
            raise ValueError(f"组 {name} 不存在")
        groups.apply_group(g)
        groups.kubectl("rollout", "restart", f"deployment/group-{name}")
        audit.record("group_guard_align",
                     detail=f"{name} cpu={g.get('cpu')} mem={g.get('mem')}",
                     module="group_guard")
    return {"restarted": True, "message": "已按记录的 CPU / 内存重启，上限会对齐"}


def _notify(name, key, title, body):
    try:
        import pwa_alerts
        pwa_alerts.notify_event(
            f"guard:{name}:{key}", name, title, body,
            url=f"/pods/{name}?tab=settings", kind="group-guard")
    except Exception:
        log.exception("guard notify failed for %s", name)


def tick():
    """One pass over every group. Never raises."""
    import groups
    try:
        state = groups.load_state()
    except Exception:
        log.exception("guard load_state failed")
        return
    for name in list((state.get("groups") or {})):
        if groups.operation(name):
            continue
        try:
            report = inspect(name, refresh=True)
        except Exception:
            log.exception("guard inspect %s failed", name)
            continue
        autos = [f for f in report.get("findings") or [] if f.get("auto")]
        if not autos:
            continue
        try:
            result = repair(name)
        except RuntimeError as e:
            if "正在" in str(e):
                continue
            log.exception("guard repair %s failed", name)
            _notify(name, f"fail:{time.strftime('%Y%m%d')}", "自动修复没有做成", f"{name}：{e}")
            continue
        except Exception as e:
            log.exception("guard repair %s failed", name)
            _notify(name, f"fail:{time.strftime('%Y%m%d')}", "自动修复没有做成", f"{name}：{e}")
            continue
        done = [a for a in result.get("actions") or [] if not str(a.get("code", "")).endswith("failed")]
        if done:
            stamp = ",".join(a["code"] + a["message"] for a in done)[:80]
            _notify(name, stamp, "已自动修好 Pod 的磁盘",
                    f"{name}：" + "；".join(a["message"] for a in done))
    try:
        reap_orphans()
    except Exception:
        log.exception("orphan reap failed")


def _loop():
    time.sleep(120)
    while True:
        try:
            tick()
        except Exception:
            log.exception("group_guard iteration failed")
        time.sleep(INTERVAL)


def start():
    """Start the daemon once. Importing this module does not start it."""
    global _started
    if _started or os.environ.get("YATTERRA_GROUP_GUARD") == "0":
        return
    with _start_lock:
        if _started:
            return
        threading.Thread(target=_loop, name="group-guard", daemon=True).start()
        _started = True
        log.info("group_guard thread started (interval=%ss)", INTERVAL)
