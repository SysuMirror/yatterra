#!/usr/bin/env python3
"""Single-writer autonomous maintenance daemon.

Discovery is always read-only. LLM investigation is allowed in observe mode;
remediation requires YATTERRA_MAINTENANCE_ENABLED=1 and mode=auto.
"""
import argparse
import fcntl
import json
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import logutil  # noqa: E402
import siteconf  # noqa: E402
from maintenance_executor import execute_plan  # noqa: E402
from maintenance_ingest import collect, _in_scope  # noqa: E402
from maintenance_learning import learn_terminal, record_outcome, stage_harness_candidates  # noqa: E402
from maintenance_planner import investigate  # noqa: E402
from maintenance_store import MaintenanceStore  # noqa: E402

LOG = siteconf.path("maintenance_loop.log")
STOP = False


def log(message):
    logutil.write(LOG, f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")


def heartbeat(enabled):
    """Expose daemon state to the web process without sharing its environment."""
    path = siteconf.path("maintenance.status")
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"enabled": enabled, "ts": time.time()}, f)
        os.replace(tmp, path)
    except OSError as exc:
        # Discovery must continue even if the status directory is unavailable.
        log(f"heartbeat failed: {exc}")


def _learn_results(store):
    """Learn once from terminal runs and passively resolved incidents.

    Recovery marks running runs interrupted and leaves queued runs queued; this
    function deliberately ignores interrupted/queued work, so effects never
    replay and no speculative success is learned after restart.
    """
    learned = []
    rows = store._conn().execute("""SELECT r.id,r.incident_id,r.status FROM maintenance_runs r
 WHERE r.kind='remediate' AND r.status IN ('succeeded','failed')
 AND NOT EXISTS (SELECT 1 FROM maintenance_learning l WHERE l.action='run:' || r.id)
 ORDER BY r.updated_at LIMIT 100""").fetchall()
    for row in rows:
        incident = store.get_incident(row["incident_id"])
        learn_terminal(store, row["incident_id"], outcome=row["status"], run_id=row["id"])
        # Per-run dedup marker in the existing learning key space; no new table.
        record_outcome(store, {"id": "__learned__:" + row["id"], "fingerprint": incident["fingerprint"], "category": incident["category"]}, "run:" + row["id"], outcome=row["status"], score=1.0 if row["status"] == "succeeded" else 0.0)
        learned.append(row["id"])
    for row in store._conn().execute("SELECT * FROM maintenance_incidents WHERE status='resolved' AND resolved_at IS NOT NULL ORDER BY resolved_at DESC LIMIT 100").fetchall():
        marker = "__recovery__:" + row["id"]
        if store._conn().execute("SELECT 1 FROM maintenance_learning WHERE action=?", (marker,)).fetchone():
            continue
        record_outcome(store, row, marker, outcome="succeeded", score=0.5)
    return learned


def tick(store):
    enabled = os.environ.get("YATTERRA_MAINTENANCE_ENABLED", "0") == "1"
    heartbeat(enabled)
    results = collect(store)
    log(f"discovery: {json.dumps(results, ensure_ascii=False)}")
    if not enabled:
        log("disabled: discovery only")
        return
    mode = store.control("mode", "observe")
    if mode == "pause":
        log("paused: discovery only")
        return
    _learn_results(store)
    # Only the daemon may claim queued investigations. No request-thread work.
    runs = store._conn().execute("SELECT id,incident_id FROM maintenance_runs WHERE status='queued' AND kind='investigate' ORDER BY created_at LIMIT 5").fetchall()
    manually_queued = {row["incident_id"] for row in runs}
    for row in runs:
        incident = store.get_incident(row["incident_id"])
        if not incident or not _in_scope(store, incident) or not store.claim(incident["id"], expected_status=incident["status"]):
            continue
        try:
            if not store.start_run(row["id"]):
                continue
            investigate(store, incident["id"], run_id=row["id"])
        except Exception as exc:
            log(f"investigation {incident['id']} failed: {exc}")
        finally:
            store._conn().execute("UPDATE maintenance_incidents SET lease_until=0 WHERE id=?", (incident["id"],))
    if mode != "auto":
        # Observe investigates new service incidents, but never executes. A
        # successful investigation moves open -> planned, preventing repeat LLM
        # billing. Failed/security incidents remain manual.
        try:
            limit = max(1, min(5, int(os.environ.get("YATTERRA_MAINTENANCE_OBSERVE_BATCH", "1"))))
        except ValueError:
            limit = 1
        candidates = store._conn().execute(
            "SELECT id FROM maintenance_incidents i WHERE status='open' "
            "AND category!='security' AND lease_until<=? "
            "AND NOT EXISTS (SELECT 1 FROM maintenance_cooldowns c "
            "WHERE c.scope=i.resource AND c.until_ts>?) ORDER BY created_at LIMIT ?",
            (time.time(), time.time(), limit),
        ).fetchall()
        for candidate in candidates:
            if candidate["id"] in manually_queued:
                continue
            incident = store.get_incident(candidate["id"])
            if not incident or not _in_scope(store, incident):
                continue
            if not store.claim(incident["id"], expected_status=incident["status"]):
                continue
            rid = None
            try:
                rid = store.create_run(incident["id"], "investigate", "investigating")
                log(f"observe investigation {incident['id']} started")
                investigate(store, incident["id"], run_id=rid)
            except Exception as exc:
                log(f"observe investigation {incident['id']} failed: {exc}")
            finally:
                store._conn().execute("UPDATE maintenance_incidents SET lease_until=0 WHERE id=?", (incident["id"],))
        if not candidates:
            log("observe: no eligible open service incidents")
        return
    # Deliberately narrow: one oldest actionable incident per tick.
    rows = store._conn().execute("SELECT * FROM maintenance_incidents WHERE status IN ('open','planned','failed') AND category!='security' AND lease_until<=? ORDER BY created_at LIMIT 10", (time.time(),)).fetchall()
    for row in rows:
        incident = store.get_incident(row["id"])
        if not incident or not _in_scope(store, incident):
            continue
        ok, reason = store.guard(incident["resource"], incident["id"])
        if not ok:
            continue
        try:
            _, plan = investigate(store, incident["id"])
            # Harness learning is not remediation: never pass create/revise to
            # the executor (which can activate revisions). Only drafts result.
            harness_actions = [a for a in plan["actions"] if a.get("op", "").startswith("harness.")]
            safe_plan = dict(plan)
            safe_plan["actions"] = [a for a in plan["actions"] if a not in harness_actions]
            if safe_plan["actions"]:
                result = execute_plan(store, incident["id"], safe_plan)
            else:
                # Harness-only plans are terminal too: persist the same run and
                # incident transitions as execution so the next tick cannot
                # pay to investigate an apparently actionable incident again.
                current = store.get_incident(incident["id"])
                rid = store.create_run(incident["id"], "remediate", "executing", request=plan)
                if not store.start_run(rid):
                    continue
                if not store.update_incident(incident["id"], current["version"], status="executing"):
                    store.finish_run(rid, "failed", error="incident state changed")
                    continue
                store.finish_run(rid, "succeeded", result={"effects": [], "verifications": [], "harness_only": True})
                store.update_incident(incident["id"], current["version"] + 1, status="resolved")
                store._conn().execute("UPDATE maintenance_incidents SET resolved_at=? WHERE id=?", (time.time(), incident["id"]))
                store._event(store._conn(), "incident_resolved", {"harness_only": True}, incident_id=incident["id"], run_id=rid)
                result = {"status": "resolved", "run_id": rid, "verifications": []}
                store._event(store._conn(), "harness_learning_staged", {"reason": "harness-only plan is not remediation"}, incident_id=incident["id"], run_id=rid)
            if result.get("status") in ("resolved", "failed"):
                _learn_results(store)
            if result.get("status") == "resolved":
                # Candidates remain drafts until schema validation and an
                # explicit dry-run; this loop never activates harnesses.
                candidates = stage_harness_candidates(store, incident["id"], plan)
                if candidates:
                    store._event(store._conn(), "harness_learning_staged", {"candidates": candidates}, incident_id=incident["id"])
            log(f"remediation {incident['id']}: {result.get('status')} {result.get('reason', result.get('error', ''))}")
        except Exception as exc:
            log(f"incident {incident['id']} failed: {exc}")
        break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    lock_path = siteconf.path("maintenance.lock")
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("maintenance daemon already running", file=sys.stderr)
            return 1
        store = MaintenanceStore()
        store.recover()
        def stop(_sig, _frame):
            global STOP
            STOP = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        while not STOP:
            started = time.monotonic()
            try:
                tick(store)
            except Exception as exc:
                log(f"tick failed: {exc!r}")
            if args.once:
                break
            time.sleep(max(1, args.interval - (time.monotonic() - started)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
