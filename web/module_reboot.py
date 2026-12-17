"""Reboot a machine after its NVIDIA kernel module falls behind the installed driver.

The slot is the soonest configured wall-clock slot (default 02:00
Asia/Shanghai) that is still inside the configured window (default 48 hours)
of the first detection and at least ``LEAD_S`` ahead, so the notice goes out
before the reboot. Each host is named in the notification centre, in web
push, and on the console banner.

At the slot the platform reboots that machine only when k3s, the active
YatTerra role units (or legacy yatterra-web), frpc, the health URL, the k3s
node list, and (when the tailscale provider is enabled) tailscale are healthy.
A failed check moves the slot to the next window and sends a new notice. Set
``YATTERRA_MODULE_REBOOT=0`` to stop scheduling.

Topology/config env: ``YATTERRA_ROLE`` (legacy/api/realtime/scheduler/router),
``YATTERRA_REBOOT_UNITS`` (explicit comma list), ``YATTERRA_REBOOT_HEALTH_URL``
(default ``http://127.0.0.1:8090/health``), ``YATTERRA_REBOOT_TAILSCALE_PROVIDER``
(``tailscale`` default, ``auto``, or ``none``), ``YATTERRA_REBOOT_TZ``,
``YATTERRA_REBOOT_SLOT_HOUR``, ``YATTERRA_REBOOT_WINDOW_H``,
``YATTERRA_REBOOT_LEAD_MIN``, ``YATTERRA_REBOOT_GRACE_MIN``.
"""
import json
import logging
import os
import shlex
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import locks
import siteconf

log = logging.getLogger("module_reboot")

TZ = ZoneInfo("Asia/Shanghai")
SLOT_HOUR = 2
WINDOW_S = 48 * 3600
LEAD_S = 15 * 60
GRACE_S = 20 * 60
PROBE_INTERVAL = 600
ISSUE_RETRY_S = 15 * 60
HEALTH_URL = "http://127.0.0.1:8090/health"
DEFAULT_ROLE_UNITS = {
    "legacy": ("yatterra-web",),
    "api": ("yatterra-api",),
    "realtime": ("yatterra-realtime",),
    "scheduler": ("yatterra-scheduler",),
    "router": ("yatterra-router",),
}
ROLE_UNIT_CANDIDATES = ("yatterra-api", "yatterra-realtime",
                        "yatterra-scheduler", "yatterra-router")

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


def _env_str(*names):
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and raw.strip() != "":
            return raw.strip()
    return ""


def _env_float(name, default, minimum=None):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        return float(default)
    if minimum is not None:
        value = max(float(minimum), value)
    return value


def timezone():
    name = _env_str("YATTERRA_REBOOT_TZ")
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            log.warning("invalid YATTERRA_REBOOT_TZ=%r; using %s", name, TZ)
    return TZ


def slot_hour():
    raw = os.environ.get("YATTERRA_REBOOT_SLOT_HOUR")
    if raw is None or raw.strip() == "":
        return int(SLOT_HOUR) % 24
    try:
        return int(raw) % 24
    except ValueError:
        return int(SLOT_HOUR) % 24


def _window_s():
    return _env_float("YATTERRA_REBOOT_WINDOW_H", WINDOW_S / 3600.0, 1.0) * 3600.0


def _lead_s():
    return _env_float("YATTERRA_REBOOT_LEAD_MIN", LEAD_S / 60.0, 0.0) * 60.0


def _grace_s():
    return _env_float("YATTERRA_REBOOT_GRACE_MIN", GRACE_S / 60.0, 0.0) * 60.0


def _probe_interval():
    return _env_float("YATTERRA_REBOOT_PROBE_S", PROBE_INTERVAL, 1.0)


def _issue_retry_s():
    return _env_float("YATTERRA_REBOOT_ISSUE_RETRY_S", ISSUE_RETRY_S, 0.0)


def _tz_label():
    tz = timezone()
    key = getattr(tz, "key", None) or str(tz)
    return "北京时间" if key == "Asia/Shanghai" else key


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
    return datetime.fromtimestamp(ts, timezone()).strftime("%Y-%m-%d %H:%M")


def next_slot(detected_at, now, window_s=None, lead_s=None):
    """Soonest configured slot inside the window and after the lead.

    Defaults are 02:00 Asia/Shanghai, 48 hours and 15 minutes.  When that
    window has already closed, return the next slot after the lead anyway. A
    missed window must not leave the old kernel module loaded.
    """
    window = _window_s() if window_s is None else float(window_s)
    lead = _lead_s() if lead_s is None else float(lead_s)
    tz = timezone()
    hour = slot_hour()
    earliest = now + lead
    deadline = detected_at + window
    local = datetime.fromtimestamp(now, tz)
    cursor = local.replace(hour=hour, minute=0, second=0, microsecond=0) - timedelta(days=1)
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


def configured_role():
    return (os.environ.get("YATTERRA_ROLE") or "").strip().lower()


def configured_platform_units():
    """Explicit unit list override (``YATTERRA_REBOOT_UNITS``/``..._WATCHED_UNITS``)."""
    raw = _env_str("YATTERRA_REBOOT_UNITS", "YATTERRA_WATCHED_UNITS")
    if not raw:
        return ()
    return tuple(dict.fromkeys(u.strip() for u in raw.split(",") if u.strip()))


def configured_health_url():
    """Health/readiness URL; ``none``/``off`` disables the check."""
    raw = _env_str("YATTERRA_REBOOT_HEALTH_URL", "YATTERRA_HEALTH_URL",
                   "YATTERRA_READYZ_URL")
    if not raw:
        return HEALTH_URL
    if raw.lower() in ("0", "off", "none", "false", "disabled"):
        return ""
    return raw


def tailscale_provider():
    """Tailscale check provider: ``tailscale`` (default), ``auto`` or ``none``."""
    for name in ("YATTERRA_REBOOT_TAILSCALE_PROVIDER",
                 "YATTERRA_TAILSCALE_PROVIDER"):
        raw = _env_str(name)
        if not raw:
            continue
        val = raw.lower()
        if val in ("none", "off", "0", "false", "no", "disabled", "skip"):
            return "none"
        return val
    for name in ("YATTERRA_REBOOT_CHECK_TAILSCALE", "YATTERRA_REBOOT_TAILSCALE",
                 "YATTERRA_MODULE_REBOOT_TAILSCALE", "YATTERRA_REBOOT_SKIP_TAILSCALE"):
        raw = _env_str(name)
        if raw and raw.lower() in ("0", "false", "no", "off", "disabled", "none", "skip"):
            return "none"
    return "tailscale"


def _unit_enabled_run(run, unit):
    ok, out = run(f"systemctl is-enabled {unit}")
    word = (out or "").strip().splitlines()[-1].strip() if (out or "").strip() else ""
    return bool(ok and word in ("enabled", "enabled-runtime", "static",
                                "indirect", "linked", "alias"))


def _unit_selected(run, unit):
    ok, _out = run(f"systemctl is-active --quiet {unit}")
    if ok:
        return True
    return _unit_enabled_run(run, unit)


def platform_units(run=None):
    """Effective YatTerra role units that must be up before a reboot.

    Resolution order: explicit ``YATTERRA_REBOOT_UNITS`` override →
    ``YATTERRA_ROLE`` topology (legacy/api/realtime/scheduler/router) →
    auto-discovery of active/enabled role units → legacy ``yatterra-web``.
    """
    override = configured_platform_units()
    if override:
        return override
    role = configured_role()
    if role in DEFAULT_ROLE_UNITS:
        return DEFAULT_ROLE_UNITS[role]
    run = run or default_run
    selected = [unit for unit in ROLE_UNIT_CANDIDATES if _unit_selected(run, unit)]
    if selected:
        return tuple(selected)
    return ("yatterra-web",)


def health_response_ok(ok, out):
    """Accept legacy ``/health`` and readiness ``/readyz`` JSON payloads."""
    if not ok:
        return False
    text = out or ""
    if "{" in text and "}" in text:
        try:
            data = json.loads(text[text.find("{"): text.rfind("}") + 1])
        except ValueError:
            data = None
        if isinstance(data, dict):
            if data.get("health") == "ok" or data.get("ok") is True \
                    or data.get("ready") is True:
                return True
    lowered = text.lower()
    if "ok" in lowered:
        return True
    return '"ready": true' in lowered or '"ready":true' in lowered


def check_platform(run=None):
    """Empty list means k3s, YatTerra role unit(s), frpc, health and tailscale
    are usable.

    The legacy hard-coded ``yatterra-web`` requirement is gone: under the role
    topology that unit is intentionally inactive.  ``frps`` is checked only
    when enabled; the tailscale provider can be disabled for hosts without it.
    """
    run = run or default_run
    problems = []
    ok, _out = run("systemctl is-active --quiet k3s")
    if not ok:
        problems.append("k3s 未在运行")
    for unit in platform_units(run):
        ok, _out = run(f"systemctl is-active --quiet {unit}")
        if not ok:
            problems.append(f"{unit} 未在运行")
    ok, _out = run("systemctl is-active --quiet frpc")
    if not ok:
        problems.append("frpc 未在运行")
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
    url = configured_health_url()
    if url:
        ok, out = run(f"curl -fsS --noproxy '*' -m 5 {shlex.quote(url)}")
        if not health_response_ok(ok, out):
            problems.append("yatterra 健康检查失败")
    provider = tailscale_provider()
    if provider != "none":
        check_ts = True
        if provider == "auto":
            # Auto provider: skip on hosts where tailscaled is not installed.
            ok_active, _ = run("systemctl is-active --quiet tailscaled")
            check_ts = ok_active or _unit_enabled_run(run, "tailscaled")
        if check_ts:
            ok, _out = run("systemctl is-active --quiet tailscaled")
            if not ok:
                problems.append("tailscaled 未在运行")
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
        if issued and now - float(issued) > _issue_retry_s():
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
        if problems or now - float(slot) > _grace_s():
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
    tz_label = _tz_label()
    kind = action.get("type")
    if kind == "cancel":
        return (f"{label} 取消重启",
                f"{label} 的 NVIDIA 内核模块已经和已安装驱动一致，"
                f"原定{tz_label} {when_text} 的重启取消。")
    if kind == "slip":
        why = "、".join(action.get("problems") or []) or "已错过本次维护窗口"
        return (f"{label} 改在 {when_text} 重启",
                f"{label} 的重启改到{tz_label} {when_text}。"
                f"这一次没有执行，因为{why}。")
    return (f"{label} 将在 {when_text} 重启",
            f"{label} 的 NVIDIA 内核模块是 {action.get('running')}，"
            f"已安装驱动是 {action.get('installed')}。"
            f"{tz_label} {when_text} 会重启这台机器以加载新模块。"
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
            "timezone": getattr(timezone(), "key", None) or str(timezone()),
            "running": running,
            "installed": installed,
            "reason": f"NVIDIA 内核模块 {running} 与已安装驱动 {installed} 不一致",
        })
    return windows


def _audit(action, detail):
    try:
        import audit
        audit.record("module_reboot_" + str(action),
                     detail=json.dumps(detail, ensure_ascii=False, default=str)[:1000],
                     actor="module_reboot")
    except Exception:
        pass


def tick(now=None, *, path=None, observations=None, run=None, run_on=None,
         announce=None, reboot=None, dry_run=False):
    if not enabled():
        return {"skipped": "disabled"}
    with locks.try_lock("module_reboot") as acquired:
        if not acquired:
            log.info("module_reboot: another tick is running; skipping")
            return {"skipped": "locked"}
        return _tick_locked(now=now, path=path, observations=observations,
                            run=run, run_on=run_on, announce=announce,
                            reboot=reboot, dry_run=dry_run)


def _tick_locked(now=None, *, path=None, observations=None, run=None, run_on=None,
                 announce=None, reboot=None, dry_run=False):
    now = time.time() if now is None else now
    path = path or state_path()
    state = load(path)
    cancels = []
    if observations is not None or _due_soon(state, now) or now - float(state.get("last_probe") or 0) >= _probe_interval():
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
    if dry_run:
        planned_announce = cancels + notes
        planned_reboot = [item for item in due if item["type"] == "reboot"]
        _audit("dry_run", {"problems": problems,
                           "would_announce": [a.get("type") for a in planned_announce],
                           "would_reboot": [item["host"] for item in planned_reboot]})
        return {"dry_run": True, "announced": 0, "rebooted": [],
                "problems": problems,
                "would_announce": planned_announce,
                "would_reboot": planned_reboot,
                "actions": due}
    save(state, path)
    for item in due:
        if item.get("type") == "slip":
            _audit("slip", {"host": item.get("host"),
                            "problems": item.get("problems") or []})
    announce = announce or announce_action
    sent_notes = []
    for action in cancels + notes:
        try:
            ok = bool(announce(action))
        except Exception:
            log.exception("announce failed for %s", action.get("host"))
            ok = False
        if ok:
            if action.get("type") == "cancel":
                _audit("cancel", {"host": action.get("host"),
                                  "reboot_at": action.get("reboot_at")})
            else:
                sent_notes.append(action)
                _audit(action.get("type") or "schedule",
                       {"host": action.get("host"),
                        "reboot_at": action.get("reboot_at")})
        else:
            _audit("announce_failed", {"host": action.get("host"),
                                       "type": action.get("type")})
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
        _audit("reboot", {"host": item["host"], "reboot_at": item.get("reboot_at"),
                          "ok": bool(ok), "detail": str(detail)[-200:]})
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


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="NVIDIA module reboot coordinator")
    parser.add_argument("--dry-run", action="store_true",
                        help="evaluate and report actions without saving/announcing/rebooting")
    parser.add_argument("--check-platform", action="store_true",
                        help="print platform readiness gate problems and exit")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    if args.check_platform:
        problems = check_platform()
        out = {"problems": problems,
               "units": list(platform_units()),
               "health_url": configured_health_url(),
               "tailscale_provider": tailscale_provider(),
               "timezone": getattr(timezone(), "key", None) or str(timezone()),
               "slot_hour": slot_hour()}
        print(json.dumps(out, ensure_ascii=False))
        return 0 if not problems else 1
    result = tick(dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
