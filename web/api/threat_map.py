"""Threat Map API blueprint — /api/threat-map

Honeypot threat visualization data (requires ops.threat — all real users,
not guests; matches the frontend 攻防 page gating).
"""
import time, os, json
from flask import Blueprint, request, jsonify

import siteconf
import audit
import defense_svc

from api._auth import require_auth, current_username

threat_map_bp = Blueprint("api_threat_map", __name__, url_prefix="/api/threat-map")

# In-memory cache: window -> {ts, data}
_threat_cache = {}

# CrowdSec scenario -> honeypot feed pattern (ThreatGlobe PATTERNS keys)
_SCENARIO_PATTERN = [
    ("ssh", "brute-force"),
    ("http-crawl", "multi-scan"),
    ("http-bf", "brute-force"),
    ("http-probing", "recon"),
    ("http-sensitive", "recon"),
    ("http-backdoor", "suspicious"),
    ("http-wordpress", "suspicious"),
]


def _pattern_for(scenario):
    s = (scenario or "").lower()
    for frag, pat in _SCENARIO_PATTERN:
        if frag in s:
            return pat
    return "suspicious"


def _merge_defense(data):
    """Overlay live defense state (CrowdSec + fail2ban) onto the honeypot feed.

    Without this the feed's own response/banned flags are the only signal, so
    IPs that CrowdSec/fail2ban actually blocked still show as 活跃/monitor —
    the page reads as "风控无效". After the merge:
      - feed attacks whose IP is currently defended get response=ban/captcha
        and banned=true;
      - defended IPs the honeypot never saw (relay sshd brute-force, crawl
        captcha …) are appended as rows so every active defense is visible.
    Never raises; a dead relay link just leaves the feed untouched.
    """
    try:
        d = defense_svc.overview()
        if d.get("stale") and not d.get("totals"):
            return
        defended = {}          # ip -> (type, scenario, since, country, duration, source)
        for dec in d["crowdsec"]["decisions"]:
            if dec.get("ip"):
                defended[dec["ip"]] = (dec.get("type") or "ban", dec.get("scenario"),
                                       dec.get("since"), dec.get("country"),
                                       dec.get("duration"), "CrowdSec")
        for jail in d["fail2ban"]["jails"]:
            for ip in jail.get("banned_ips") or []:
                defended.setdefault(ip, ("ban", f"fail2ban:{jail['jail']}", None, None,
                                         None, jail["jail"]))
        if not defended:
            return
        attacks = data.setdefault("attacks", [])
        seen = {a.get("ip") for a in attacks}
        added = 0
        for a in attacks:
            hit = defended.get(a.get("ip"))
            if hit:
                a["response"] = hit[0]
                a["banned"] = True
                a["source"] = hit[5]
                a["duration"] = hit[4]
        for ip, (typ, scenario, since, country, duration, source) in defended.items():
            if ip in seen:
                continue
            attacks.append({
                "ip": ip, "city": "", "country": country or "",
                "count": 1, "pattern": _pattern_for(scenario),
                "proxy": "CrowdSec" if not (scenario or "").startswith("fail2ban:")
                         else scenario.split(":", 1)[1],
                "response": typ, "ts": since or "",
                "banned": True, "lat": 0, "lon": 0,
                "source": source, "duration": duration,
            })
            added += 1
        stats = data.setdefault("stats", {})
        stats["total_banned"] = sum(1 for a in attacks if a.get("banned"))
        stats["total_attacks"] = int(stats.get("total_attacks") or 0) + added
    except Exception:
        pass


@threat_map_bp.route("", methods=["GET"])
@require_auth("ops.threat")
def threat_map_data():
    """Get threat map data.

    Query params:
      window - time window: 1h, 3h, 1d, 3d, 7d, all (default: 3d)
    """
    w = request.args.get("window", "3d")
    if w not in ("1h", "3h", "1d", "3d", "7d", "all"):
        w = "3d"

    now = time.time()
    c = _threat_cache.get(w)
    if c and now - c["ts"] < 5 and c["data"]:
        return jsonify(c["data"])

    path = os.path.join(siteconf.HONEYPOT_DIR, f"feed_{w}.json")
    try:
        with open(path) as f:
            data = json.load(f)
        _merge_defense(data)
        _threat_cache[w] = {"ts": now, "data": data}
        return jsonify(data)
    except Exception:
        return jsonify({
            "updated": "",
            "target": {},
            "attacks": [],
            "normal": [],
            "stats": {
                "total_attacks": 0,
                "total_normal": 0,
                "total_banned": 0,
                "total_conns": 0,
            },
        })


# ── 实时防护 (CrowdSec + fail2ban on the relay) ────────────────────────


@threat_map_bp.route("/defense/overview", methods=["GET"])
@require_auth("ops.threat")
def defense_overview():
    """Live defense snapshot: CrowdSec decisions/alerts/bouncers + fail2ban jails."""
    return jsonify(defense_svc.overview())


@threat_map_bp.route("/defense/events", methods=["GET"])
@require_auth("ops.threat")
def defense_events():
    """Unified decision+alert event stream, newest first."""
    w = request.args.get("window", "3d")
    if w not in ("1h", "3h", "1d", "3d", "7d"):
        w = "3d"
    return jsonify(defense_svc.events(w))


@threat_map_bp.route("/defense/unban", methods=["POST"])
@require_auth("ops.threat")
def defense_unban():
    """Lift a CrowdSec/fail2ban ban for an IP (audit-logged)."""
    ip = (request.get_json(silent=True) or {}).get("ip", "")
    ok, msg = defense_svc.unban(ip)
    if ok:
        audit.record("api_defense_unban", detail=f"ip={ip} {msg}", actor=current_username())
    return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)


@threat_map_bp.route("/defense/ban", methods=["POST"])
@require_auth("ops.threat")
def defense_ban():
    """Manually add a CrowdSec ban for an IP (audit-logged)."""
    body = request.get_json(silent=True) or {}
    ip = body.get("ip", "")
    ok, msg = defense_svc.ban(ip, body.get("duration", "4h"))
    if ok:
        audit.record("api_defense_ban", detail=f"ip={ip} {msg}", actor=current_username())
    return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)
