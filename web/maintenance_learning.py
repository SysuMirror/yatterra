#!/usr/bin/env python3
"""Bounded, structured maintenance history (no vector store).

The learning table stores small outcome records. Aggregates are computed on read
and are suitable for planner context; raw logs and credentials never enter it.
"""
import json
import re
import uuid

import maintenance_planner
import runtime_db
from maintenance_store import MaintenanceStore

MAX_ROWS = 2000
MAX_TEXT = 1000
_SECRET = re.compile(
    r"(?i)(api[_-]?key|authorization|bearer|password|passwd|secret|token|private[_-]?key)"
    r"\s*[:=]\s*[^\s,;]+"
)



def _rows(store, sql, args=()):
    if store.backend == "mysql":
        from maintenance_store import _mysql_sql
        with runtime_db.connect("maintenance") as conn:
            with conn.cursor() as cur:
                cur.execute(_mysql_sql(sql), args)
                return cur.fetchall()
    return store._conn().execute(sql, args).fetchall()


def _record_learning(store, record_id, fingerprint, category, outcome, action, score):
    with store.tx() as c:
        c.execute("INSERT OR IGNORE INTO maintenance_learning(id,fingerprint,category,outcome,action,score,created_at) VALUES(?,?,?,?,?,?,?)",
                  (record_id, fingerprint, category, outcome, action, score, __import__("time").time()))
        if store.backend == "mysql":
            # MySQL forbids LIMIT directly in an IN subquery; derive it first.
            c.execute("DELETE FROM maintenance_learning WHERE id NOT IN (SELECT id FROM (SELECT id FROM maintenance_learning ORDER BY created_at DESC,id DESC LIMIT ?) AS recent)", (MAX_ROWS,))
        else:
            c.execute("DELETE FROM maintenance_learning WHERE id NOT IN (SELECT id FROM maintenance_learning ORDER BY created_at DESC,id DESC LIMIT ?)", (MAX_ROWS,))

def clean_text(value, limit=MAX_TEXT):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return _SECRET.sub(r"\1=[redacted]", value)[:limit]


def _clean_key(value):
    return clean_text(value, 160).strip() or "unknown"


def record_outcome(store, incident, action, *, outcome, score=0.0):
    """Append one deduplicated terminal outcome; bound total retained rows."""
    if outcome not in ("succeeded", "failed"):
        raise ValueError("invalid outcome")
    fingerprint = _clean_key(incident["fingerprint"])
    category = _clean_key(incident["category"])
    action = _clean_key(action)
    record_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{incident['id']}:{action}:{fingerprint}").hex
    score = max(0.0, min(1.0, float(score)))
    _record_learning(store, record_id, fingerprint, category, outcome, action, score)


def record_incident_outcome(store, incident_id, *, outcome, run_id=None):
    """Extract actions from a terminal incident and store one record per action."""
    incident = store.get_incident(incident_id)
    if not incident:
        raise ValueError("incident not found")
    plan = incident.get("plan") or {}
    if isinstance(plan, str):
        plan = json.loads(plan)
    if run_id:
        # Retries share an incident but have independent outcomes. Learn the
        # plan and identity belonging to this terminal run, not a later retry.
        runs = _rows(store, "SELECT request FROM maintenance_runs WHERE id=?", (run_id,))
        run = runs[0] if runs else None
        if run:
            request = json.loads(run["request"] or "{}")
            if request.get("actions"):
                plan = request
        incident = dict(incident, id=f"run:{run_id}")
    actions = [a for a in plan.get("actions", []) if a.get("op") != "health.verify"]
    if not actions:
        actions = [{"op": outcome}]
    for action in actions:
        label = action.get("op", "unknown")
        if action.get("target"):
            label += ":" + str(action["target"])
        record_outcome(store, incident, label, outcome=outcome, score=1.0 if outcome == "succeeded" else 0.0)
    return len(actions)


def summary(store, fingerprint, category=None, limit=10):
    """Recent per-action success rates for exact or related history."""
    fingerprint = _clean_key(fingerprint)
    fingerprint_arg = fingerprint
    category_arg = _clean_key(category) if category is not None else None
    if category_arg is not None:
        sql, args = "SELECT fingerprint,category,outcome,action,score,created_at FROM maintenance_learning WHERE fingerprint=? AND category=? ORDER BY created_at DESC,id DESC LIMIT ?", (fingerprint_arg, category_arg)
    else:
        sql, args = "SELECT fingerprint,category,outcome,action,score,created_at FROM maintenance_learning WHERE fingerprint=? OR category=? ORDER BY created_at DESC,id DESC LIMIT ?", (fingerprint_arg, fingerprint_arg)
    rows = _rows(store, sql, (*args, min(MAX_ROWS, max(1, limit) * 50)))
    grouped = {}
    for row in rows:
        key = (row["fingerprint"], row["category"], row["action"])
        item = grouped.setdefault(key, {"fingerprint": row["fingerprint"], "category": row["category"],
                                        "action": row["action"], "attempts": 0, "successes": 0,
                                        "failures": 0, "recent": []})
        item["attempts"] += 1
        item["successes" if row["outcome"] == "succeeded" else "failures"] += 1
        item["recent"].append(row["outcome"])
    results = []
    for item in grouped.values():
        recent = item.pop("recent")
        item["success_rate"] = item["successes"] / item["attempts"]
        item["last_outcome"] = recent[0]
        item["recent_outcomes"] = recent[:5]
        item["recurrences"] = max(0, len(recent) - 1)
        item["quarantine_suggested"] = len(recent) >= 3 and all(x == "failed" for x in recent[:3])
        results.append(item)
    return sorted(results, key=lambda x: (x["fingerprint"] != fingerprint, bool(category) and x["category"] != category), reverse=True)[:limit]


def similar_history(store, incident, limit=5):
    """Planner-safe bounded reference, including related-category history."""
    exact = summary(store, incident["fingerprint"], incident["category"], limit)
    if len(exact) >= limit:
        return maintenance_planner.sanitize(exact[:limit])
    return maintenance_planner.sanitize((exact + summary(store, incident["fingerprint"], limit=limit))[:limit])


def learn_terminal(store, incident_id, *, outcome, run_id=None):
    """Record outcome and emit quarantine suggestions without deleting evidence."""
    incident = store.get_incident(incident_id)
    if not incident:
        return None
    record_incident_outcome(store, incident_id, outcome=outcome, run_id=run_id)
    history = summary(store, incident["fingerprint"], incident["category"], 10)
    flagged = [h for h in history if h["quarantine_suggested"]]
    if flagged:
        suggestion = {"incident_id": incident_id, "actions": [h["action"] for h in flagged],
                      "reason": "three consecutive failures; quarantine suggestion only"}
        with store.tx() as c:
            MaintenanceStore._event(c, "quarantine_suggested", suggestion, incident_id=incident_id)
    return {"outcome": outcome, "history": similar_history(store, incident), "quarantine_suggested": bool(flagged)}


def stage_harness_candidates(store, incident_id, plan):
    """Save low-risk learned harnesses as draft/staged, never active.

    A successful incident is only a hint. Candidates still require schema/cycle
    validation and an explicit dry-run before any human activation.
    """
    staged = []
    for action in plan.get("actions", []):
        if action.get("op") not in ("harness.create", "harness.revise"):
            continue
        doc = maintenance_planner.sanitize(action.get("harness"))
        try:
            maintenance_planner.validate_harness(doc)
        except Exception as exc:
            staged.append({"status": "rejected", "reason": str(exc)[:300]})
            continue
        name = maintenance_learning_clean_name(action["target"])
        if any(r["name"] == name for r in store.list_harnesses()):
            staged.append({"status": "skipped", "name": name, "reason": "existing harness requires explicit revision"})
            continue
        rev, digest = store.save_harness_revision(name, doc, status="draft")
        staged.append({"name": name, "revision": rev, "hash": digest, "status": "draft",
                       "validation": "schema/cycle passed", "dry_run": "required before activation",
                       "activated": False})
    return staged


def maintenance_learning_clean_name(value):
    value = _clean_key(value)
    return "learned-" + re.sub(r"[^A-Za-z0-9_.-]", "-", value)[:100]
