#!/usr/bin/env python3
"""Read-only discovery adapters. Existing detectors and autoheal stay unchanged."""
import json
import os
import re
import time
from contextlib import contextmanager

import runtime_db
import siteconf



def _open_incidents(store, source, limit):
    from maintenance_store import _mysql_sql
    sql = "SELECT id,source_key,fingerprint,resource,severity FROM maintenance_incidents WHERE source=? AND status!='resolved' LIMIT ?"
    if store.backend == "mysql":
        with runtime_db.connect("maintenance") as conn:
            with conn.cursor() as cur:
                cur.execute(_mysql_sql(sql), (source, limit))
                return cur.fetchall()
    return store._conn().execute(sql, (source, limit)).fetchall()

def _fingerprint(source, key):
    import hashlib
    return hashlib.sha256(f"{source}|{key}".encode()).hexdigest()[:32]


def _in_scope(store, observation):
    """OPS owns service availability, not customer code or security findings."""
    if observation.get("source") == "scan":
        return False  # Security findings belong to the security operations board.
    return True


def ingest_scan(store, path=None):
    """Security findings stay in the security board; OPS does not import them."""
    return 0


def ingest_observation(store, observation):
    """Generic internal-source boundary; validates and bounds untrusted input."""
    required = ("source", "source_key", "fingerprint", "category", "resource", "summary")
    if not isinstance(observation, dict) or any(not isinstance(observation.get(k), str) or not observation[k] for k in required):
        raise ValueError("invalid observation")
    if not _in_scope(store, observation):
        return None
    return store.ingest(**{k: observation[k] for k in required},
                        kind=observation.get("kind", "finding"), severity=observation.get("severity", "warning"),
                        evidence=observation.get("evidence", {}), resolved=bool(observation.get("resolved")),
                        correlation_key=observation.get("correlation_key"))


def ingest_pwa(store, path=None):
    """Import confirmed unhealthy groups and their recovery from PWA alert state."""
    import pwa_alerts
    path = path or pwa_alerts.DB_PATH
    if runtime_db.backend("pwa_alerts") == "sqlite" and not os.path.exists(path):
        return 0
    count = 0
    with _source_rows("pwa_alerts", "pod_alert_state", path) as (rows, _cols):
        for row in rows:
            group = str(row["group_name"])
            healthy = bool(row["healthy"]) and not bool(row["intentional_zero"])
            store.ingest(source="pwa", source_key=f"health:{group}", fingerprint=_fingerprint("pwa", f"health:{group}"),
                         category="service", resource=group, summary=f"group {group} health check failed",
                         severity="critical" if row["bad_streak"] >= 5 else "warning",
                         kind="recovery" if healthy else "finding",
                         evidence={"bad_streak": row["bad_streak"], "intentional_zero": row["intentional_zero"], "updated": row["updated"]},
                         resolved=healthy, correlation_key=f"service|{group}")
            count += 1
    return count


@contextmanager
def _source_rows(name, table, path):
    """Read source-store rows without assuming SQLite or creating its database."""
    import sqlite3
    if runtime_db.backend(name) == "mysql":
        with runtime_db.connect(name) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {runtime_db.table(table)} LIMIT 1000")
                rows = cur.fetchall()
        yield rows, {key for row in rows for key in row}
        return
    if not os.path.exists(path):
        yield [], set()
        return
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in tables:
            yield [], set()
            return
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if name == "scan" and not {"fingerprint", "title", "severity", "status"} <= cols:
            yield [], cols
            return
        order = " ORDER BY last_seen DESC" if name == "scan" else ""
        yield conn.execute(f"SELECT * FROM {table}{order} LIMIT 1000"), cols
    finally:
        conn.close()



# Podwatch's state/*.json files are hash manifests, not incident records.  Only
# explicit structured findings/remedies in profile documents are observations.
PODWATCH_MAX_FILES = 200
PODWATCH_MAX_BYTES = 1024 * 1024
PODWATCH_MAX_ITEMS = 200
PODWATCH_AUTO_COOLDOWN = 24 * 3600
_PODWATCH_OPEN = {"open", "active", "pending", "firing", "unresolved", "new"}
_PODWATCH_DONE = {"resolved", "fixed", "recovered", "closed", "gone", "dismissed"}
_PODWATCH_REMEDY_DONE = {"succeeded", "success", "applied", "fixed", "completed"}
_PODWATCH_REMEDY_PENDING = {"pending", "queued", "running", "executing", "retrying"}
_PODWATCH_STATUS = _PODWATCH_OPEN | _PODWATCH_DONE | _PODWATCH_REMEDY_DONE | _PODWATCH_REMEDY_PENDING


def _podwatch_json(path, degraded=None):
    """Read one small regular JSON document; never follow symlinks or read .env.

    A missing/invalid document is not evidence that its findings disappeared.
    Report why it could not be consumed so the caller can retain incidents.
    """
    try:
        st = os.lstat(path)
        if not os.path.isfile(path) or os.path.islink(path):
            if degraded is not None:
                degraded.append("not_regular_file")
            return None
        if st.st_size > PODWATCH_MAX_BYTES:
            if degraded is not None:
                degraded.append("too_large")
            return None
        with open(path, "rb") as fh:
            raw = fh.read(PODWATCH_MAX_BYTES + 1)
        if len(raw) > PODWATCH_MAX_BYTES:
            if degraded is not None:
                degraded.append("too_large")
            return None
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            if degraded is not None:
                degraded.append("invalid_document")
        return doc
    except PermissionError:
        if degraded is not None:
            degraded.append("unreadable")
        return None
    except (OSError, ValueError, UnicodeError):
        if degraded is not None:
            degraded.append("invalid_json")
        return None


def _podwatch_degraded(store, reason, details):
    """Record scan degradation without opening or resolving an incident."""
    with store.tx() as c:
        store._event(c, "ingest_degraded", {"adapter": "podwatch", "reason": reason,
                                            "details": details})


def _podwatch_text(value):
    text = str(value)
    text = re.sub(r"(?i)(api[_-]?key|authorization|bearer|password|passwd|secret|token|private[_-]?key)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", text)
    return text[:500]


def _podwatch_auto_exec(root):
    data = _podwatch_json(os.path.join(root, "auto_exec.json"))
    if not isinstance(data, dict):
        return {}
    now = time.time()
    result = {}
    for key, ts in list(data.items())[:PODWATCH_MAX_ITEMS]:
        # These are execution timestamps, not success results. They only suppress
        # duplicate scheduling during Podwatch's own cooldown window.
        if isinstance(key, str) and type(ts) in (int, float) and now - PODWATCH_AUTO_COOLDOWN <= ts <= now:
            result[key] = float(ts)
    return result


def ingest_podwatch(store, root=None):
    """Read explicit Podwatch findings/remedies, ignoring hash manifests.

    Missing structured findings close their stable incidents on the next scan.
    A succeeded remedy resolves its finding. Recent auto-exec timestamps suppress
    new incidents but never assert success and therefore never close one.
    """
    root = root or os.environ.get("YATTERRA_PODWATCH_DIR")
    if not root:
        try:
            root = siteconf.default_install_path("podwatch")
        except Exception:
            root = os.path.join(os.environ.get("YATTERRA_ROOT") or "/srv/yatterra",
                                "podwatch")
    profile_dir = os.path.join(root, "profiles")
    if not os.path.isdir(profile_dir):
        return 0
    auto_exec = _podwatch_auto_exec(root)
    seen = set()
    degraded = []
    count = 0
    try:
        names = sorted(n for n in os.listdir(profile_dir) if n.endswith(".json"))
    except OSError:
        _podwatch_degraded(store, "unreadable_profiles", {"root": root})
        return 0
    if len(names) > PODWATCH_MAX_FILES:
        degraded.append("profiles_truncated")
    for name in names[:PODWATCH_MAX_FILES]:
        doc = _podwatch_json(os.path.join(profile_dir, name), degraded)
        if not isinstance(doc, dict):
            continue
        pod = str(doc.get("pod") or name[:-5])
        findings = doc.get("findings")
        if not isinstance(findings, list):
            degraded.append("invalid_findings")
            continue
        if len(findings) > PODWATCH_MAX_ITEMS:
            degraded.append("findings_truncated")
        remedies = {}
        raw_remedies = doc.get("remedies")
        if isinstance(raw_remedies, list):
            if len(raw_remedies) > PODWATCH_MAX_ITEMS:
                degraded.append("remedies_truncated")
            for remedy in raw_remedies[:PODWATCH_MAX_ITEMS]:
                if not isinstance(remedy, dict):
                    continue
                rid = str(remedy.get("id") or "")
                fid = str(remedy.get("finding_id") or "")
                status = str(remedy.get("status") or "").lower()
                if (rid or fid) and status in _PODWATCH_STATUS:
                    remedies.setdefault(fid or rid, []).append(remedy)
        for finding in findings[:PODWATCH_MAX_ITEMS]:
            if not isinstance(finding, dict):
                continue
            fid = str(finding.get("id") or "")
            if not fid or len(fid) > 200:
                continue
            # File paths/hashes and free-form content are never incident keys.
            if "/" in fid or "\\" in fid or fid.endswith(".env"):
                continue
            key = f"{pod}|{fid}"
            if key in seen:
                continue
            seen.add(key)
            linked = remedies.get(fid, [])
            statuses = {str(r.get("status") or "").lower() for r in linked}
            finding_status = str(finding.get("status") or "open").lower()
            resolved = finding_status in _PODWATCH_DONE or bool(statuses & _PODWATCH_REMEDY_DONE)
            executed = any(f"{pod}|{r.get('command', '')}" in auto_exec for r in linked
                           if isinstance(r.get("command"), str))
            if executed and not resolved:
                # Podwatch already acted; do not ask maintenance to act again.
                continue
            evidence = {"status": "resolved" if resolved else "open", "remedy_statuses": sorted(statuses)[:10]}
            category = str(finding.get("category") or "service").lower()
            # OPS consumes availability only. Security/code/capacity diagnostics
            # stay in their owning boards; customer application code is never read.
            if category not in {"service", "availability"}:
                continue
            summary = _podwatch_text(finding.get("summary") or finding.get("title") or f"Podwatch finding {fid}")
            store.ingest(source="podwatch", source_key=key, fingerprint=_fingerprint("podwatch", key),
                         category=category, resource=pod, summary=summary,
                         severity=str(finding.get("severity") or "warning")[:32],
                         kind="recovery" if resolved else "finding", evidence=evidence,
                         resolved=resolved, correlation_key=f"podwatch|{pod}|{fid}")
            count += 1
    # Disappearance is recovery only after a complete, trustworthy scan. A bad or
    # truncated profile may still contain the finding, so degraded scans must not
    # turn "could not read" into "cleared".
    if degraded:
        _podwatch_degraded(store, "profile_scan_incomplete", {"profiles": len(names),
                                                              "reasons": degraded})
        return count
    for row in _open_incidents(store, "podwatch", PODWATCH_MAX_ITEMS):
        key = str(row["source_key"])
        if key in seen:
            continue
        store.ingest(source="podwatch", source_key=key, fingerprint=row["fingerprint"],
                     category="service", resource=row["resource"], summary="Podwatch finding cleared",
                     severity=row["severity"], kind="recovery", resolved=True,
                     evidence={"status": "missing"}, correlation_key=f"podwatch|{key}")
        count += 1
    return count

def ingest_platform_probes(store):
    """Probe explicitly configured platform endpoints without credentials.

    YATTERRA_MAINTENANCE_PROBES is a comma-separated resource=http(s)-url list.
    Endpoints must be safe, unauthenticated health checks; redirects are not
    followed and response bodies are never read into incident evidence.
    """
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    spec = os.environ.get("YATTERRA_MAINTENANCE_PROBES", "")
    count = 0
    for item in spec.split(","):
        if "=" not in item:
            continue
        name, url = (part.strip() for part in item.split("=", 1))
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or not url.startswith(("http://", "https://")):
            continue
        key = f"probe:{name}"
        healthy = False
        error = "unexpected status"
        try:
            request = urllib.request.Request(url, method="GET", headers={"User-Agent": "yatterra-maintenance"})
            opener = urllib.request.build_opener(NoRedirect)
            with opener.open(request, timeout=3) as response:
                healthy = 200 <= response.status < 400
                error = f"http {response.status}"
        except Exception as exc:
            error = type(exc).__name__
        store.ingest(source="platform", source_key=key, fingerprint=_fingerprint("platform", key),
                     category="availability", resource=f"platform:{name}",
                     summary=f"platform endpoint {name} unavailable: {error}",
                     severity="critical", kind="recovery" if healthy else "finding",
                     evidence={"probe": key, "error": error}, resolved=healthy,
                     correlation_key=f"platform|{name}")
        count += 1
    return count


def ingest_ingress(store):
    """Check relay listener availability, never customer application content."""
    import socket
    try:
        import proxy_map
        mappings = [m for m in proxy_map._load() if m.get("enabled")][:50]
    except Exception:
        return 0
    count = 0
    for mapping in mappings:
        name = str(mapping.get("subdomain") or "")
        port = mapping.get("port")
        if not name or type(port) is not int or not 1 <= port <= 65535:
            continue
        key = f"ingress:{name}:{port}"
        error = ""
        try:
            try:
                relay_host = siteconf.relay_probe_host()
            except Exception:
                relay_host = ""
            if not isinstance(relay_host, str) or not relay_host:
                relay_host = (os.environ.get("YATTERRA_RELAY_CONNECT_HOST")
                              or os.environ.get("YATTERRA_RELAY_HOST")
                              or os.environ.get("YATTERRA_PUBLIC_HOST")
                              or "example.com")
            with socket.create_connection((relay_host, port), timeout=1):
                pass
            healthy = True
        except OSError as exc:
            healthy, error = False, type(exc).__name__
        store.ingest(source="platform", source_key=key, fingerprint=_fingerprint("platform", key),
                     category="availability", resource=f"platform:entry:{name}",
                     summary=f"relay listener {name}:{port} unavailable" + (f": {error}" if error else ""),
                     severity="critical", kind="recovery" if healthy else "finding",
                     evidence={"listener": key, "error": error}, resolved=healthy,
                     correlation_key=f"platform|ingress|{name}|{port}")
        count += 1
    return count


def collect(store):
    """Only bounded read-only adapters; detector failures never block others."""
    results = {}
    for name, adapter in (("pwa", ingest_pwa), ("platform", ingest_platform_probes),
                          ("ingress", ingest_ingress), ("scan", ingest_scan), ("podwatch", ingest_podwatch)):
        try:
            results[name] = adapter(store)
        except Exception as exc:
            results[name + "_error"] = str(exc)[:300]
    return results
