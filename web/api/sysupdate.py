#!/usr/bin/env python3
"""Platform self-update API — /api/system/update

Queues the self-update driver (scripts/self_update.py) as a *detached* systemd
transient unit, so reloading the api role can never kill the job that runs it,
and exposes the driver's last recorded result.

Named sysupdate (not system) so the ``from .<mod> import`` line cannot shadow a
top-level module the way the pods/audit imports famously did.
"""
import json
import os
import re
import subprocess

from flask import Blueprint, jsonify, request

import siteconf
from api._auth import require_auth

sysupdate_bp = Blueprint("sysupdate", __name__, url_prefix="/api/system")

UNIT = os.environ.get("YATTERRA_UPDATE_UNIT", "yatterra-self-update")
STATE_FILE = os.environ.get("YATTERRA_UPDATE_STATE", "/run/yatterra-self-update.json")
# driver lives next to web/ in the same checkout (CODE/scripts when split out)
DRIVER = os.path.join(os.path.dirname(os.environ.get("YATTERRA_WEB_DIR")
                                       or getattr(siteconf, "WEB_DIR", "")),
                      "scripts", "self_update.py")
_REV_RE = re.compile(r"[A-Za-z0-9._/^~-]{1,120}")


def _systemctl(*args):
    try:
        return subprocess.run(["systemctl", *args], capture_output=True,
                              text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None


def enqueue(rev=None, migrate=False, skip_gate=False):
    """Queue the self-update driver as a detached systemd unit.

    Returns (ok, payload). Shared by the API route and the push webhook.
    """
    st = _status()
    if st.get("running"):
        return False, {"error": "已有更新在进行中", "state": st}
    if not os.path.isfile(DRIVER):
        return False, {"error": "找不到更新驱动: %s" % DRIVER}

    cmd = ["systemd-run", "--unit", UNIT, "--collect",
           "--description", "yatterra self-update",
           "/usr/bin/python3", DRIVER]
    rev = str(rev or "").strip()
    if rev:
        if not _REV_RE.fullmatch(rev):
            return False, {"error": "rev 非法"}
        cmd += ["--rev", rev]
    if migrate:
        cmd.append("--migrate")
    if skip_gate:
        cmd.append("--skip-gate")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, {"error": "无法启动更新: %s" % exc}
    if proc.returncode != 0:
        return False, {"error": (proc.stderr or proc.stdout).strip()}
    return True, {"ok": True, "queued": True, "unit": UNIT,
                  "rev": rev or "(deploy branch HEAD)"}


def _status():
    state = {}
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    proc = _systemctl("is-active", UNIT)
    active = (proc.stdout.strip() if proc else "unknown")
    state["running"] = active in ("active", "activating")
    state["unit"] = UNIT
    return state


@sysupdate_bp.route("/update/status", methods=["GET"])
@require_auth(min_role="admin")
def update_status():
    return jsonify(_status())


@sysupdate_bp.route("/update", methods=["POST"])
@require_auth(min_role="super")
def update_start():
    body = request.get_json(silent=True) or {}
    ok, payload = enqueue(rev=body.get("rev"), migrate=bool(body.get("migrate")),
                          skip_gate=bool(body.get("skip_gate")))
    return jsonify(payload), (200 if ok else 409)
