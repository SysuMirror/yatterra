"""Reboot a machine after its NVIDIA kernel module falls behind the installed driver.

The slot is the soonest 02:00 Asia/Shanghai that is still inside 48 hours of
the first detection and at least ``LEAD_S`` ahead, so the notice goes out
before the reboot. Each host is named in the notification centre, in web
push, and on the console banner.

At the slot the platform reboots that machine only when k3s, yatterra-web,
frpc, and tailscaled are up. A failed check moves the slot to the next 02:00
and sends a new notice. Set ``YATTERRA_MODULE_REBOOT=0`` to stop scheduling.
"""
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import siteconf

log = logging.getLogger("module_reboot")

TZ = ZoneInfo("Asia/Shanghai")
SLOT_HOUR = 2
WINDOW_S = 48 * 3600
LEAD_S = 15 * 60
GRACE_S = 20 * 60
PROBE_INTERVAL = 600
ISSUE_RETRY_S = 15 * 60

PROBE_CMD = (
    "python3 -c 'import json,subprocess\n"
    "def read(p):\n"
    "    try:\n"
    "        return open(p).read().strip()\n"
    "    except OSError:\n"
    "        return \"\"\n"
    "running=read(\"/sys/module/nvidia/version\")\n"
    "installed=\"\"\n"
    "try:\n"
    "    r=subprocess.run([\"modinfo\",\"-F\",\"version\",\"nvidia\"],capture_output=True,text=True,timeout=8)\n"
    "    if r.returncode==0:\n"
    "        lines=[ln.strip() for ln in (r.stdout or \"\").splitlines() if ln.strip()]\n"
    "        installed=lines[-1] if lines else \"\"\n"
    "except Exception:\n"
    "    installed=\"\"\n"
    "print(json.dumps({\"running\":running,\"installed\":installed}))'"
)


def enabled():
    return os.environ.get("YATTERRA_MODULE_REBOOT", "1") != "0"


def state_path():
    return os.environ.get("YATTERRA_MODULE_REBOOT_STATE", siteconf.path("module_reboots.json"))


def version_key(text):
    out = []
    for ch in str(text or "").strip():
        if ch.isdigit() or ch == ".":
            out.append(ch)
        elif out:
            break
    return "".join(out).strip(".")


def versions_differ(running, installed):
    left, right = version_key(running), version_key(installed)
    return bool(left and right and left != right)


def format_local(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def next_slot(detected_at, now, window_s=WINDOW_S, lead_s=LEAD_S):
    """Soonest 02:00 Asia/Shanghai inside the 48h window and after the lead.

    When that window has already closed, return the next 02:00 after the lead
    anyway. A missed window must not leave the old kernel module loaded.
    """
    earliest = now + lead_s
    deadline = detected_at + window_s
    local = datetime.fromtimestamp(now, TZ)
    cursor = local.replace(hour=SLOT_HOUR, minute=0, second=0, microsecond=0) - timedelta(days=1)
    fallback = None
    for _ in range(6):
        ts = cursor.timestamp()
        if ts + 0.5 >= earliest:
            if fallback is None:
                fallback = ts
            if ts <= deadline + 0.5:
                return ts
        cursor += timedelta(days=1)
    return fallback


def parse_probe_output(text):
    for line in reversed(str(text or "").splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and "running" in data and "installed" in data:
            return {"running": str(data.get("running") or ""),
                    "installed": str(data.get("installed") or "")}
    return None


def machine_nodes():
    """Real machines. Placement aliases such as npu are not separate hosts."""
    import nodes
    found = []
    for name in sorted(nodes.names()):
        prof = nodes.profile(name)
        if prof.get("k8s_node") and prof.get("k8s_node") != name:
            continue
        if nodes.is_local(name) and name != nodes.DEFAULT_NODE:
            continue
        found.append(name)
    return found


def host_label(node):
    import nodes
    if node == nodes.DEFAULT_NODE:
        alias = os.environ.get("YATTERRA_LOCAL_HOST_NAME", "gpu4090")
        if alias and alias != node:
            return f"{node}（{alias}）"
    return node


def default_run(command, timeout=20):
    try:
        result = subprocess.run(["bash", "-c", command], capture_output=True,
                                text=True, timeout=timeout)
        return result.returncode == 0, (result.stdout or "") + (result.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def probe_node(node, run_on):
    ok, out = run_on(node, PROBE_CMD, timeout=25)
    parsed = parse_probe_output(out)
    if parsed:
        return parsed
    if not ok:
        return {"error": (out or "probe failed").strip()[-200:]}
    return {"error": "probe output unreadable"}


def probe_all(run_on=None):
    import nodes
    run_on = run_on or nodes.run_on
    out = {}
    for name in machine_nodes():
        try:
            out[name] = probe_node(name, run_on)
        except Exception as exc:
            log.exception("probe failed for %s", name)
            out[name] = {"error": str(exc)}
    return out


def check_platform(run=None):
    """Empty list means k3s, YatTerra, frpc, and tailscale are usable.

    frps is checked only when that unit is enabled. On this platform the
    relay runs elsewhere and the local client is frpc.
    """
    run = run or default_run
    problems = []
    for name, unit in (("k3s", "k3s"), ("yatterra-web", "yatterra-web"),
                       ("frpc", "frpc"), ("tailscaled", "tailscaled")):
        ok, _out = run(f"systemctl is-active --quiet {unit}")
        if not ok:
            problems.append(f"{name} 未在运行")
    ok, out = run("systemctl is-enabled frps")
    if ok and "enabled" in (out or ""):
        up, _out = run("systemctl is-active --quiet frps")
        if not up:
            problems.append("frps 未在运行")
    ok, out = run("timeout 15 kubectl get nodes --no-headers")
    if not ok or not (out or "").strip():
        problems.append("k3s 节点列表不可用")
    else:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] != "Ready":
                problems.append(f"k3s 节点 {parts[0]} 状态 {parts[1]}")
    ok, out = run("curl -fsS --noproxy '*' -m 5 http://127.0.0.1:8090/health")
    if not ok or "ok" not in (out or ""):
        problems.append("yatterra 健康检查失败")
    ok, out = run("timeout 8 tailscale status --json")
    backend = ""
    if ok and "{" in (out or ""):
        try:
            backend = json.loads(out[out.find("{"):]).get("BackendState") or ""
        except ValueError:
            backend = ""
    if backend != "Running":
        problems.append("tailscale 未连接")
    return problems


def load(path=None):
    path = path or state_path()
    try:
        with open(path) as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    hosts = data.get("hosts")
    if not isinstance(hosts, dict):
        data["hosts"] = {}
    return data


def save(state, path=None):
    path = path or state_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.replace(tmp, path)


def _blank(node, running, installed, now):
    return {
        "detected_at": now,
        "running": running,
        "installed": installed,
        "label": host_label(node),
        "status": "scheduled",
        "reboot_at": None,
        "announced_for": None,
        "slipped": 0,
        "reboot_issued_at": None,
    }


def reconcile(state, observations, now):
    """Update host rows from probes. Return cancel notices for cleared rows."""
    cancels = []
    hosts = state.setdefault("hosts", {})
    for node, obs in observations.items():
        if not isinstance(obs, dict) or obs.get("error"):
            continue
        running = obs.get("running") or ""
        installed = obs.get("installed") or ""
        row = hosts.get(node) if isinstance(hosts.get(node), dict) else None
        if not versions_differ(running, installed):
            if row and row.get("status") == "scheduled" and not row.get("reboot_issued_at"):
                cancels.append({
                    "type": "cancel", "host": node,
                    "label": row.get("label") or host_label(node),
                    "reboot_at": row.get("reboot_at"),
                })
            hosts.pop(node, None)
            continue
        same = (row and version_key(row.get("running")) == version_key(running)
                and version_key(row.get("installed")) == version_key(installed))
        if not same:
            row = _blank(node, running, installed, now)
            hosts[node] = row
        else:
            row["running"] = running
            row["installed"] = installed
            row["label"] = host_label(node)
        issued = row.get("reboot_issued_at")
        if issued and now - float(issued) > ISSUE_RETRY_S:
            row["reboot_issued_at"] = None
            row["status"] = "scheduled"
            row["reboot_at"] = None
            row["announced_for"] = None
            row["slipped"] = int(row.get("slipped") or 0) + 1
        if row.get("reboot_issued_at"):
            continue
        if not row.get("reboot_at"):
            row["reboot_at"] = next_slot(float(row["detected_at"]), now)
            row["status"] = "scheduled"
    return cancels


def apply_due(state, now, problems):
    """Reboot rows whose slot has arrived, or move a missed or unhealthy slot."""
    actions = []
    for node, row in (state.get("hosts") or {}).items():
        if not isinstance(row, dict) or row.get("reboot_issued_at"):
            continue
        if row.get("status") != "scheduled":
            continue
        slot = row.get("reboot_at")
        if not slot or now < float(slot):
            continue
        if problems or now - float(slot) > GRACE_S:
            row["reboot_at"] = next_slot(now, now)
            row["slipped"] = int(row.get("slipped") or 0) + 1
            row["announced_for"] = None
            row["status"] = "scheduled"
            actions.append({"type": "slip", "host": node, "problems": list(problems)})
            continue
        row["reboot_issued_at"] = now
        row["status"] = "rebooting"
        actions.append({"type": "reboot", "host": node, "reboot_at": float(slot)})
    return actions


def collect_announcements(state):
    notes = []
    for node, row in (state.get("hosts") or {}).items():
        if not isinstance(row, dict) or row.get("status") != "scheduled":
            continue
        slot = row.get("reboot_at")
        if not slot or row.get("announced_for") == slot:
            continue
        notes.append({
            "type": "slip" if int(row.get("slipped") or 0) else "schedule",
            "host": node,
            "label": row.get("label") or host_label(node),
            "reboot_at": float(slot),
            "running": row.get("running") or "",
            "installed": row.get("installed") or "",
            "slipped": int(row.get("slipped") or 0),
        })
    return notes


def mark_announced(state, notes):
    for note in notes:
        row = (state.get("hosts") or {}).get(note.get("host"))
        if isinstance(row, dict):
            row["announced_for"] = note.get("reboot_at")


def message_for(action):
    label = action.get("label") or action.get("host")
    when = action.get("reboot_at")
    when_text = format_local(when) if when else ""
    kind = action.get("type")
    if kind == "cancel":
        return (f"{label} 取消重启",
                f"{label} 的 NVIDIA 内核模块已经和已安装驱动一致，"
                f"原定北京时间 {when_text} 的重启取消。")
    if kind == "slip":
        why = "、".join(action.get("problems") or []) or "已错过本次 02:00 窗口"
        return (f"{label} 改在 {when_text} 重启",
                f"{label} 的重启改到北京时间 {when_text}。"
                f"这一次没有执行，因为{why}。")
    return (f"{label} 将在 {when_text} 重启",
            f"{label} 的 NVIDIA 内核模块是 {action.get('running')}，"
            f"已安装驱动是 {action.get('installed')}。"
            f"北京时间 {when_text} 会重启这台机器以加载新模块。"
            f"重启期间这台机器上的 Pod 会中断几分钟。")


def announce_action(action):
    import pwa_alerts
    title, body = message_for(action)
    when = int(action.get("reboot_at") or 0)
    key = f"module-reboot:{action.get('type')}:{action.get('host')}:{when}"
    return pwa_alerts.notify_everyone(key, title, body, url="/console", kind="broadcast")


def reboot_node(node):
    import nodes
    unit = f"yatterra-module-reboot-{int(time.time())}"
    command = f"systemd-run --on-active=15s --unit={unit} systemctl reboot"
    if nodes.is_local(node):
        return default_run(command, timeout=20)
    return nodes.run_on(node, command, timeout=25)


def _due_soon(state, now):
    for row in (state.get("hosts") or {}).values():
        if not isinstance(row, dict) or row.get("status") != "scheduled":
            continue
        slot = row.get("reboot_at")
        if slot and float(slot) <= now + 120:
            return True
    return False


def public_windows(state=None, now=None):
    if not enabled():
        return []
    state = state if state is not None else load()
    now = time.time() if now is None else now
    windows = []
    for node, row in sorted((state.get("hosts") or {}).items()):
        if not isinstance(row, dict) or row.get("status") != "scheduled":
            continue
        if row.get("reboot_issued_at"):
            continue
        slot = row.get("reboot_at")
        if not slot or float(slot) < now - 120:
            continue
        label = row.get("label") or node
        running = row.get("running") or ""
        installed = row.get("installed") or ""
        windows.append({
            "host": node,
            "label": label,
            "at": float(slot),
            "at_text": format_local(float(slot)),
            "timezone": "Asia/Shanghai",
            "running": running,
            "installed": installed,
            "reason": f"NVIDIA 内核模块 {running} 与已安装驱动 {installed} 不一致",
        })
    return windows


def tick(now=None, *, path=None, observations=None, run=None, run_on=None,
         announce=None, reboot=None):
    if not enabled():
        return {"skipped": "disabled"}
    now = time.time() if now is None else now
    path = path or state_path()
    state = load(path)
    cancels = []
    if observations is not None or _due_soon(state, now) or now - float(state.get("last_probe") or 0) >= PROBE_INTERVAL:
        state["last_probe"] = now
        observed = observations if observations is not None else probe_all(run_on)
        cancels = reconcile(state, observed, now)
    problems = []
    if any(isinstance(row, dict) and row.get("status") == "scheduled"
           and row.get("reboot_at") and float(row["reboot_at"]) <= now
           and not row.get("reboot_issued_at")
           for row in (state.get("hosts") or {}).values()):
        problems = check_platform(run or default_run)
        if problems:
            log.warning("module reboot postponed: %s", "；".join(problems))
    due = apply_due(state, now, problems)
    notes = collect_announcements(state)
    for note in notes:
        if note["type"] == "slip":
            matched = [item for item in due if item.get("host") == note["host"] and item["type"] == "slip"]
            if matched:
                note["problems"] = matched[0].get("problems") or []
    save(state, path)
    announce = announce or announce_action
    sent_notes = []
    for action in cancels + notes:
        try:
            ok = bool(announce(action))
        except Exception:
            log.exception("announce failed for %s", action.get("host"))
            ok = False
        if ok and action.get("type") != "cancel":
            sent_notes.append(action)
    if sent_notes:
        mark_announced(state, sent_notes)
        save(state, path)
    reboot = reboot or reboot_node
    rebooted = []
    ordered = sorted((item for item in due if item["type"] == "reboot"),
                     key=lambda item: _local_last(item["host"]))
    for item in ordered:
        try:
            ok, detail = reboot(item["host"])
        except Exception as exc:
            ok, detail = False, str(exc)
        log.info("reboot %s ok=%s %s", item["host"], ok, str(detail)[-180:])
        rebooted.append({"host": item["host"], "ok": bool(ok)})
        if not ok:
            row = (state.get("hosts") or {}).get(item["host"])
            if isinstance(row, dict):
                row["reboot_issued_at"] = None
                row["status"] = "scheduled"
            save(state, path)
    return {"announced": len(sent_notes) + sum(1 for item in cancels if item),
            "rebooted": rebooted, "problems": problems}


def _local_last(node):
    import nodes
    return 1 if nodes.is_local(node) else 0
