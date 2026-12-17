"""Defense status collector — CrowdSec + fail2ban on the configured relay.

The relay runs the platform's edge defenses: CrowdSec (LAPI :8081, scenarios,
Turnstile-captcha / ban decisions, nginx + firewall bouncers) and three
fail2ban jails (frp-ssh / honeypot-connect / sshd). The 攻防 page used to
only see the old honeypot feed; this module pulls the live defense state
over SSH (remote_hosts.run_remote, same channel as relay_nginx sync) with a
60s TTL cache and a stale-on-failure fallback (threat_map.py pattern).

Everything here never raises: a dead SSH link yields the last good snapshot
with ``stale: true`` instead of a 500.
"""
import json
import logging
import os
import re
import threading
import time

import remote_hosts
import siteconf

log = logging.getLogger("defense_svc")

HOST = getattr(siteconf, "DEFENSE_HOST", "") or getattr(siteconf, "RELAY_HOST_NAME", "relay")


def _defense_host():
    return os.environ.get("YATTERRA_DEFENSE_HOST", "").strip() or HOST


def _defense_jails():
    raw = os.environ.get("YATTERRA_DEFENSE_JAILS", "").strip()
    if raw:
        return [j.strip() for j in raw.split(",") if j.strip()]
    try:
        jails = siteconf.DEFENSE_JAILS
        if isinstance(jails, (list, tuple)) and jails:
            return [str(j).strip() for j in jails if str(j).strip()]
    except Exception:
        pass
    return ["frp-ssh", "honeypot-connect", "sshd"]
_TTL_S = 60
_cache_lock = threading.Lock()
_cache = {"ts": 0.0, "data": None}

# ── relay command helpers ─────────────────────────────────────────────


def _run(cmd, timeout=25):
    """Run a sudo command on the relay; None on any failure."""
    try:
        ok, out = remote_hosts.run_remote(_defense_host(), cmd, sudo=True, timeout=timeout)
        return out.strip() if ok else None
    except Exception:
        log.exception("remote run failed: %s", cmd.split()[0])
        return None


def _jload(cmd, timeout=25):
    out = _run(cmd, timeout=timeout)
    if not out:
        return None
    try:
        return json.loads(out)
    except Exception:
        log.warning("non-JSON output from %s", cmd.split()[0])
        return None


def _meta_of(alert):
    """Flatten the first event's meta list into a dict (defensive)."""
    try:
        evs = alert.get("events") or []
        if not evs:
            return {}
        return {m.get("key"): m.get("value") for m in (evs[0].get("meta") or [])}
    except Exception:
        return {}


def _scenario_name(raw):
    s = raw if isinstance(raw, str) else (raw[0] if isinstance(raw, list) and raw else "")
    return (s or "").replace("crowdsecurity/", "").replace("custom/", "")


# ── collectors ────────────────────────────────────────────────────────


def _collect_decisions():
    rows = []
    for a in _jload("cscli decisions list -o json --limit 200") or []:
        for d in a.get("decisions") or []:
            rows.append({
                "id": d.get("id"),
                "ip": d.get("value"),
                "type": d.get("type"),          # ban | captcha
                "scenario": _scenario_name(d.get("scenario")),
                "duration": d.get("duration"),  # remaining, e.g. "46m58s"
                "origin": d.get("origin"),
                "since": a.get("created_at"),
                "country": _meta_of(a).get("IsoCode"),
                "asn": _meta_of(a).get("ASNOrg"),
            })
    return rows


def _collect_alerts():
    rows = []
    for a in _jload("cscli alerts list -o json --limit 50") or []:
        meta = _meta_of(a)
        rows.append({
            "id": a.get("id") or a.get("uuid"),
            "created_at": a.get("created_at"),
            "scenario": _scenario_name(a.get("scenario")),
            "source_ip": meta.get("source_ip"),
            "country": meta.get("IsoCode"),
            "asn": meta.get("ASNOrg"),
            "service": meta.get("service"),
            "message": a.get("message"),
        })
    return rows


def _collect_bouncers():
    rows = []
    for b in _jload("cscli bouncers list -o json") or []:
        rows.append({
            "name": b.get("name"),
            "type": b.get("type"),
            "version": b.get("version"),
            "last_pull": b.get("last_pull"),
        })
    return rows


_F2B_NUM = re.compile(r"(Currently banned|Total banned|Currently failed|Total failed):\s*(\d+)")


def _collect_fail2ban():
    out = _run("fail2ban-client status")
    if not out:
        return []
    jails = []
    m = re.search(r"Jail list:\s*(.+)$", out, re.M)
    names = [j.strip() for j in (m.group(1).split(",") if m else []) if j.strip()]
    for name in names:
        st = _run(f"fail2ban-client status {name}") or ""
        nums = dict(_F2B_NUM.findall(st))
        ips_out = _run(f"fail2ban-client get {name} banip", timeout=20) or ""
        banned_ips = ips_out.split()
        jails.append({
            "jail": name,
            "banned": int(nums.get("Currently banned", 0)),
            "total_banned": int(nums.get("Total banned", 0)),
            "failed": int(nums.get("Currently failed", 0)),
            "total_failed": int(nums.get("Total failed", 0)),
            "banned_ips": banned_ips,
        })
    return jails


def _collect():
    decisions = _collect_decisions()
    alerts = _collect_alerts()
    bouncers = _collect_bouncers()
    jails = _collect_fail2ban()
    if not decisions and not alerts and not bouncers and not jails:
        # All four empty = the SSH channel is dead (or cscli broke), not a
        # quiet relay — never cache this as a fresh snapshot.
        raise RuntimeError("defense collect: relay returned nothing")
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stale": False,
        "crowdsec": {"decisions": decisions, "alerts": alerts, "bouncers": bouncers},
        "fail2ban": {"jails": jails},
        "totals": {
            "ban": sum(1 for d in decisions if d.get("type") == "ban"),
            "captcha": sum(1 for d in decisions if d.get("type") == "captcha"),
            "f2b_banned": sum(j["banned"] for j in jails),
            "alerts": len(alerts),
        },
    }


def overview():
    """Cached defense snapshot; falls back to the last good one on failure."""
    now = time.time()
    with _cache_lock:
        c = _cache["data"]
        if c and now - _cache["ts"] < _TTL_S:
            return c
    try:
        data = _collect()
    except Exception:
        log.exception("defense collect failed")
        data = None
    with _cache_lock:
        if data:
            _cache["ts"] = time.time()
            _cache["data"] = data
            return data
        if c:  # stale fallback
            stale = dict(c)
            stale["stale"] = True
            return stale
        return {"generated_at": "", "stale": True,
                "crowdsec": {"decisions": [], "alerts": [], "bouncers": []},
                "fail2ban": {"jails": []},
                "totals": {"ban": 0, "captcha": 0, "f2b_banned": 0, "alerts": 0}}


_WINDOW_S = {"1h": 3600, "3h": 10800, "1d": 86400, "3d": 259200, "7d": 604800}


def _parse_ts(s):
    try:
        return time.mktime(time.strptime((s or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


def events(window="3d"):
    """Unified event stream: CrowdSec decisions + alerts, newest first."""
    data = overview()
    ws = _WINDOW_S.get(window)
    now = time.time()
    out = []
    for d in data["crowdsec"]["decisions"]:
        ts = _parse_ts(d.get("since"))
        if ws and now - ts > ws:
            continue
        out.append({"kind": "decision", "ts": d.get("since"), "ip": d.get("ip"),
                    "type": d.get("type"), "scenario": d.get("scenario"),
                    "duration": d.get("duration"), "country": d.get("country")})
    for a in data["crowdsec"]["alerts"]:
        ts = _parse_ts(a.get("created_at"))
        if ws and now - ts > ws:
            continue
        out.append({"kind": "alert", "ts": a.get("created_at"), "ip": a.get("source_ip"),
                    "type": "alert", "scenario": a.get("scenario"),
                    "duration": "", "country": a.get("country"),
                    "message": a.get("message")})
    out.sort(key=lambda e: _parse_ts(e.get("ts")), reverse=True)
    return {"window": window, "stale": data.get("stale"), "events": out}


def unban(ip):
    """Lift a CrowdSec decision and any fail2ban ban for this IP. Returns (ok, msg)."""
    if not re.match(r"^[0-9a-fA-F.:]+$", ip or ""):
        return False, "非法 IP"
    msgs = []
    ok = True
    out = _run(f"cscli decisions delete --ip {ip}", timeout=20)
    if out is None:
        ok = False
        msgs.append("cscli 失败")
    else:
        msgs.append(f"cscli: {out.splitlines()[-1] if out else 'done'}")
    for jail in _defense_jails():
        _run(f"fail2ban-client set {jail} unbanip {ip}", timeout=15)
    return ok, "; ".join(msgs)


_DUR = re.compile(r"^[0-9]+[smhd]$")


def ban(ip, duration="4h"):
    """Manually add a CrowdSec ban decision for this IP. Returns (ok, msg)."""
    if not re.match(r"^[0-9a-fA-F.:]+$", ip or ""):
        return False, "非法 IP"
    if not _DUR.match(duration or ""):
        return False, "非法时长"
    out = _run(f"cscli decisions add --ip {ip} --duration {duration} "
               f"--type ban --reason yatterra-manual", timeout=20)
    if out is None:
        return False, "cscli 失败"
    return True, f"已封禁 {duration}: {out.splitlines()[-1] if out else 'done'}"


# ── notification poller (hooked into pwa_alerts.monitor_once) ─────────


def run_checks():
    """Notify admins about new captcha decisions (人机验证拦截).

    Only captcha decisions are pushed — ban decisions are dominated by
    constant SSH brute-force noise (hundreds/day) and would flood the
    notification center. Dedup via alert_event PK on the decision id.
    Returns the number of alerts claimed this pass; never raises.
    """
    total = 0
    try:
        decisions = [d for d in _collect_decisions() if d.get("type") == "captcha"]
        if not decisions:
            return 0
        import host_alerts
        import pwa_alerts
        from api.push import send_to_users
        admins = host_alerts._admins()
        if not admins:
            return 0
        pwa_alerts.init_db()
        for d in decisions:
            event_key = f"defense-captcha:{d['id']}:{d['ip']}"
            title = "人机验证拦截"
            body = (f"IP {d['ip']}({d.get('country') or '?'}) 触发 {d.get('scenario')}, "
                    f"已要求 Turnstile 人机验证, 剩余 {d.get('duration')}")
            if not pwa_alerts._claim_alert(event_key, "defense-captcha", "platform",
                                           {"title": title, "body": body, "url": "/threat-map"},
                                           admins):
                continue
            send_to_users(admins, {"title": title, "body": body, "url": "/threat-map",
                                   "type": "defense-captcha", "event_key": event_key,
                                   "urgency": "normal"})
            total += 1
    except Exception:
        log.exception("defense alert checks failed")
    return total
