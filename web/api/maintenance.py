#!/usr/bin/env python3
"""Authenticated maintenance API. Requests enqueue work; the daemon executes."""
import json
import os
import time

from flask import Blueprint, Response, g, jsonify, request

import agent_conf
import audit
import runtime_db
from api._auth import require_auth
from maintenance_planner import request_investigation
from maintenance_store import MaintenanceStore, _mysql_sql, maintenance_enabled

maintenance_bp = Blueprint("maintenance", __name__, url_prefix="/api/maintenance")
_STORE = None



def _rows(s, sql, args=()):
    if s.backend == "mysql":
        with runtime_db.connect("maintenance") as conn:
            with conn.cursor() as cur:
                cur.execute(_mysql_sql(sql), args)
                return cur.fetchall()
    return s._conn().execute(sql, args).fetchall()

def store():
    global _STORE
    if _STORE is None:
        _STORE = MaintenanceStore()
    return _STORE


def body():
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("JSON object required")
    return data


def integer_arg(name, default, minimum, maximum=None):
    raw = request.args.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} out of range")
    return value


def validate_harness(doc):
    if not isinstance(doc, dict):
        raise ValueError("harness must be an object")
    if doc.get("runner") not in ("host", "pod"):
        raise ValueError("harness runner must be host or pod")
    if not isinstance(doc.get("system_prompt"), str) or not doc["system_prompt"].strip():
        raise ValueError("harness system_prompt required")
    if not isinstance(doc.get("tools"), list) or not all(isinstance(t, str) for t in doc["tools"]):
        raise ValueError("harness tools must be a string list")
    if not isinstance(doc.get("mcp", {}), (dict, list)):
        raise ValueError("harness mcp must be an object or list")
    return doc


def actor():
    return g.api_user.get("username", "system")


def audited(action, detail=""):
    audit.record(action, detail=detail, module="maintenance")


def _incident(iid):
    incident = store().get_incident(iid)
    if not incident:
        return None, (jsonify({"error": "incident not found"}), 404)
    # A crash can leave executing/verifying rows behind without the daemon
    # having run recover() yet.  Once the lease has clearly gone stale, recover
    # that single row lazily so retry/resolve are not permanently blocked.
    if incident.get("status") in ("executing", "verifying") and not _busy(incident):
        try:
            if store().recover_incident(iid):
                incident = store().get_incident(iid) or incident
        except Exception:
            pass
    return incident, None


@maintenance_bp.errorhandler(ValueError)
def invalid_request(error):
    return jsonify({"error": str(error)}), 400


_BUSY_STALE_S = max(30.0, float(os.environ.get("YATTERRA_MAINTENANCE_BUSY_STALE_S", "1800")))


def _busy(incident, now=None):
    """True while an executing/verifying incident is certainly still working.

    Status alone used to block forever after a crash.  A live future lease is
    authoritative; without one, a fresh ``updated_at`` keeps the busy guard,
    while an expired lease + stale row is treated as recoverable.
    """
    if incident.get("status") not in ("executing", "verifying"):
        return False
    current = time.time() if now is None else now
    try:
        lease_until = float(incident.get("lease_until") or 0)
    except (TypeError, ValueError):
        lease_until = 0.0
    if lease_until > current:
        return True
    try:
        updated_at = float(incident.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated_at = 0.0
    return bool(updated_at and current - updated_at <= _BUSY_STALE_S)


def _blocked(incident):
    if incident.get("status") == "resolved":
        return jsonify({"error": "incident already resolved"}), 409
    if _busy(incident):
        return jsonify({"error": "incident operation in progress"}), 409
    return None

@maintenance_bp.route("/overview", methods=["GET"])
@require_auth("ops.maintenance")
def overview():
    return jsonify(store().overview())


@maintenance_bp.route("/incidents", methods=["GET"])
@require_auth("ops.maintenance")
def incidents():
    status = request.args.get("status")
    try:
        limit = integer_arg("limit", 100, 1, 500)
        offset = integer_arg("offset", 0, 0)
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    return jsonify({"incidents": store().list_incidents(status=status, limit=limit, offset=offset)})


@maintenance_bp.route("/incidents/<iid>", methods=["GET"])
@require_auth("ops.maintenance")
def incident_detail(iid):
    detail = store().detail(iid)
    return (jsonify(detail), 200) if detail else (jsonify({"error": "incident not found"}), 404)


@maintenance_bp.route("/incidents/<iid>/investigate", methods=["POST"])
@require_auth("ops.maintenance")
def investigate(iid):
    incident, error = _incident(iid)
    if error:
        return error
    if incident["status"] == "resolved":
        return jsonify({"error": "incident already resolved"}), 409
    if _busy(incident):
        return jsonify({"error": "incident operation in progress"}), 409
    if store().control("mode", "observe") == "pause":
        return jsonify({"error": "maintenance paused"}), 409
    if store().claim(iid, expected_status=incident["status"]) is False:
        return jsonify({"error": "version conflict"}), 409
    try:
        rid = request_investigation(store(), iid)
    except Exception:
        store()._conn().execute("UPDATE maintenance_incidents SET lease_until=0 WHERE id=?", (iid,))
        raise
    audited("maintenance_investigate", f"incident={iid} run={rid}")
    return jsonify({"ok": True, "run_id": rid, "status": "queued"}), 202


@maintenance_bp.route("/incidents/<iid>/retry", methods=["POST"])
@require_auth("ops.maintenance")
def retry(iid):
    # Retry always re-investigates; it never replays interrupted effects.
    return investigate(iid)


@maintenance_bp.route("/incidents/<iid>/resolve", methods=["POST"])
@require_auth("ops.maintenance")
def resolve(iid):
    incident, error = _incident(iid)
    if error:
        return error
    data = body()
    blocked = _blocked(incident)
    if blocked:
        return blocked
    if not isinstance(data.get("reason"), str) or not data["reason"].strip():
        return jsonify({"error": "resolution reason required"}), 400
    with store().tx() as c:
        cur = c.execute("UPDATE maintenance_incidents SET status='resolved',diagnosis=?,resolved_at=?,updated_at=?,version=version+1,lease_until=0 WHERE id=? AND version=? AND status NOT IN ('resolved','executing','verifying')",
                        (json.dumps({"summary": "manual resolution", "reason": data["reason"][:1000], "actor": actor()}, ensure_ascii=False), time.time(), time.time(), iid, incident["version"]))
        if cur.rowcount != 1:
            return jsonify({"error": "version conflict"}), 409
        store()._event(c, "incident_updated", {"status": "resolved"}, incident_id=iid)
    audited("maintenance_resolve", f"incident={iid} reason={data['reason'][:300]}")
    return jsonify({"ok": True})


@maintenance_bp.route("/incidents/<iid>/suppress", methods=["POST"])
@require_auth("ops.maintenance")
def suppress(iid):
    incident, error = _incident(iid)
    if error:
        return error
    data = body()
    blocked = _blocked(incident)
    if blocked:
        return blocked
    raw_seconds = data.get("seconds", 86400)
    if isinstance(raw_seconds, bool):
        return jsonify({"error": "seconds must be an integer"}), 400
    try:
        seconds = int(raw_seconds)
    except (TypeError, ValueError):
        return jsonify({"error": "seconds must be an integer"}), 400
    if not 60 <= seconds <= 86400 * 7:
        return jsonify({"error": "seconds out of range"}), 400
    with store().tx() as c:
        cur = c.execute("UPDATE maintenance_incidents SET version=version+1,updated_at=? WHERE id=? AND version=? AND status NOT IN ('resolved','executing','verifying')", (time.time(), iid, incident["version"]))
        if cur.rowcount != 1:
            return jsonify({"error": "version conflict"}), 409
        c.execute("INSERT INTO maintenance_cooldowns(scope,until_ts,reason) VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET until_ts=excluded.until_ts,reason=excluded.reason",
                  (incident["resource"], time.time() + seconds, f"suppressed by {actor()}: {str(data.get('reason', ''))[:300]}"))
        store()._event(c, "cooldown_set", {"scope": incident["resource"], "seconds": seconds})
    audited("maintenance_suppress", f"incident={iid} seconds={seconds}")
    return jsonify({"ok": True})


@maintenance_bp.route("/runs", methods=["GET"])
@require_auth("ops.maintenance")
def runs():
    try:
        limit = integer_arg("limit", 100, 1, 500)
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    rows = _rows(store(), "SELECT * FROM maintenance_runs ORDER BY created_at DESC LIMIT ?", (limit,))
    result = []
    for row in rows:
        d = dict(row)
        d["request"] = json.loads(d["request"])
        d["result"] = json.loads(d["result"]) if d["result"] else None
        result.append(d)
    return jsonify({"runs": result})


@maintenance_bp.route("/harnesses", methods=["GET"])
@require_auth("ops.maintenance")
def harnesses():
    return jsonify({"harnesses": store().list_harnesses()})


def _active(name):
    s = store()
    rows = _rows(s, "SELECT revision FROM maintenance_active_harnesses WHERE name=?", (name,))
    row = rows[0] if rows else None
    if not row:
        return None
    for item in s.list_harnesses():
        if item["name"] == name and item["revision"] == row["revision"]:
            return item
    return None


def _restore_active_record(name, previous):
    """Fail closed: never leave the newly activated store revision behind."""
    if previous:
        store().activate_harness(name, previous["revision"])
    else:
        with store().tx() as c:
            c.execute("DELETE FROM maintenance_active_harnesses WHERE name=?", (name,))


def _restore_harness(name, previous):
    _restore_active_record(name, previous)
    if previous:
        agent_conf.save_harness(name, previous["content"])


@maintenance_bp.route("/harnesses/<name>/activate", methods=["POST"])
@require_auth("ops.maintenance")
def activate(name):
    data = body()
    revision = data.get("revision", 0)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        return jsonify({"error": "revision must be a positive integer"}), 400
    rows = [r for r in store().list_harnesses() if r["name"] == name and r["revision"] == revision]
    if not rows or rows[0]["status"] == "retired":
        return jsonify({"error": "revision unavailable"}), 404
    try:
        validate_harness(rows[0]["content"])
    except ValueError as error:
        audited("maintenance_harness_activate_failed", f"{name}@{revision} reason={error}")
        return jsonify({"error": str(error)}), 400
    previous = _active(name)
    try:
        # Validate first; neither the artifact nor its content is executed.
        with store().tx() as c:
            target = c.execute("SELECT status FROM maintenance_harnesses WHERE name=? AND revision=?", (name, revision)).fetchone()
            active_row = c.execute("SELECT revision FROM maintenance_active_harnesses WHERE name=?", (name,)).fetchone()
            expected = previous["revision"] if previous else None
            actual = active_row["revision"] if active_row else None
            if not target or target["status"] == "retired" or actual != expected:
                return jsonify({"error": "version conflict"}), 409
            store().activate_harness_tx(c, name, revision)
            store()._event(c, "harness_activated", {"name": name, "revision": revision})
        agent_conf.save_harness(name, rows[0]["content"])
    except Exception as activation_error:
        try:
            _restore_harness(name, previous)
        except Exception as rollback_error:
            # The store projection may have failed before the config rollback.
            # Retry the store restore independently so DB and projection cannot
            # remain split with the new revision still marked active.
            try:
                _restore_active_record(name, previous)
            except Exception:
                pass
            audited("harness_projection_diverged",
                    f"{name}@{revision} activation_error={type(activation_error).__name__} rollback_error={type(rollback_error).__name__}")
            return jsonify({"error": "activation failed; rollback failed"}), 409
        audited("maintenance_harness_activate_failed", f"{name}@{revision} reason=projection_failed rolled_back=true")
        return jsonify({"error": "activation failed; previous active restored"}), 500
    audited("maintenance_harness_activate", f"{name}@{revision}")
    return jsonify({"ok": True})


@maintenance_bp.route("/harnesses/<name>/retire", methods=["POST"])
@require_auth("ops.maintenance")
def retire(name):
    data = body()
    revision = data.get("revision")
    if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 1):
        return jsonify({"error": "revision must be a positive integer"}), 400
    active = _active(name)
    if active is None:
        return jsonify({"error": "no active harness"}), 409
    if revision is not None and revision != active["revision"]:
        return jsonify({"error": "revision is not active"}), 409
    previous_content = agent_conf.load_harness(name)
    try:
        agent_conf.delete_harness(name)
        store().retire_harness(name, active["revision"])
    except Exception:
        try:
            if previous_content is not None:
                agent_conf.save_harness(name, previous_content)
            store().activate_harness(name, active["revision"])
        except Exception as rollback_error:
            audited("maintenance_harness_retire_failed", f"{name} reason=rollback_failed error={type(rollback_error).__name__}")
            return jsonify({"error": "retire failed; rollback failed"}), 500
        audited("maintenance_harness_retire_failed", f"{name} reason=projection_failed rolled_back=true")
        return jsonify({"error": "retire failed; active restored"}), 500
    audited("maintenance_harness_retire", f"{name}@{active['revision']}")
    return jsonify({"ok": True})


@maintenance_bp.route("/patches/prepare", methods=["POST"])
@require_auth("ops.maintenance")
def prepare_patch():
    if g.api_user.get("role") not in ("admin", "super"):
        return jsonify({"error": "admin required"}), 403
    if os.environ.get("YATTERRA_MAINTENANCE_PATCH_PREPARE") != "1":
        return jsonify({"error": "patch preparation disabled"}), 403
    data = body()
    fields = ("artifact_id", "path", "base_hash", "content")
    if any(not isinstance(data.get(key), str) or not data[key] for key in fields):
        return jsonify({"error": "artifact_id, path, base_hash and content are required strings"}), 400
    try:
        from maintenance_actions import patch_service
        service = patch_service()
        prepared = service.prepare(data["artifact_id"], data["path"], data["base_hash"], data["content"])
    except Exception as error:
        # Never include request content or service internals in logs/responses.
        audited("maintenance_patch_prepare_failed", f"artifact={data['artifact_id'][:128]} path={data['path'][:300]} reason={type(error).__name__}")
        return jsonify({"error": "patch preparation rejected"}), 400
    audited("maintenance_patch_prepare", f"artifact={prepared.artifact_id} path={prepared.path} new_hash={prepared.new_hash}")
    return jsonify({"ok": True, "artifact_id": prepared.artifact_id, "new_hash": prepared.new_hash}), 201


@maintenance_bp.route("/policy", methods=["GET"])
@require_auth("ops.maintenance")
def policy():
    s = store()
    return jsonify({"budgets": s.budgets(), "breakers": [dict(r) for r in _rows(s, "SELECT * FROM maintenance_breakers WHERE until_ts>?", (time.time(),))],
                    "enabled": maintenance_enabled(),
                    "catalog": ["pod.restart", "pod.recreate", "supervisor.restart", "health.verify", "harness.create", "harness.revise", "harness.retire"]})


@maintenance_bp.route("/control", methods=["POST"])
@require_auth("ops.maintenance")
def control():
    mode = body().get("mode")
    if mode not in ("pause", "observe", "auto"):
        return jsonify({"error": "invalid mode"}), 400
    if mode == "auto" and not maintenance_enabled():
        return jsonify({"error": "automation disabled by environment"}), 409
    store().set_control("mode", mode, actor=actor())
    audited("maintenance_mode", mode)
    return jsonify({"ok": True, "mode": mode})


@maintenance_bp.route("/breakers/<scope>/reset", methods=["POST"])
@require_auth("ops.maintenance")
def reset_breaker(scope):
    if scope != "global" and g.api_user.get("role") not in ("admin", "super"):
        return jsonify({"error": "admin required"}), 403
    store().reset_breaker(scope, actor=actor())
    audited("maintenance_breaker_reset", scope)
    return jsonify({"ok": True})


@maintenance_bp.route("/events/stream", methods=["GET"])
@require_auth("ops.maintenance")
def stream():
    try:
        after = integer_arg("after", 0, 0)
    except ValueError as error:
        return jsonify({"error": str(error)}), 400

    def generate():
        last = after
        while True:
            events = store().events(after=last, limit=200)
            if events:
                last = events[-1]["seq"]
                for event in events:
                    yield f"id: {event['seq']}\nevent: {event['kind']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            else:
                yield ": keepalive\n\n"
                time.sleep(10)

    return Response(generate(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
