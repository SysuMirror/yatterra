"""Read-only, bounded platform capacity snapshots.

No raw command output or exception text leaves this module. Missing readings
are null (never fabricated zeros). The 30-second cache is single-flight.
"""
import concurrent.futures as futures
import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone

import urllib.request
import siteconf
import db_svc
import clickhouse_svc
import kafka_svc
import kb_service
import minio_svc

CACHE_TTL = 30.0
TIMEOUT = 5.0
CMD_TIMEOUT = 4.0
NS = siteconf.INFRA_NS


def _svc_name(value, fallback):
    if isinstance(value, str) and value.strip():
        return value.strip().split(".", 1)[0] or fallback
    return fallback


SERVICES = {
    "mysql": _svc_name(getattr(siteconf, "MYSQL_SERVICE", ""), "mysql"),
    "postgres": _svc_name(getattr(siteconf, "POSTGRES_SERVICE", ""), "postgres"),
    "redis": _svc_name(getattr(siteconf, "REDIS_SERVICE", ""), "redis"),
    "clickhouse": _svc_name(getattr(siteconf, "CLICKHOUSE_SERVICE", ""), "langfuse-clickhouse"),
    "kafka": _svc_name(getattr(siteconf, "KAFKA_SERVICE", ""), "kafka"),
    "qdrant": _svc_name(getattr(siteconf, "QDRANT_SERVICE", ""), "qdrant"),
    "minio": _svc_name(getattr(siteconf, "MINIO_SERVICE", ""), "minio"),
}
_lock = threading.Lock()
_cache = None
_cache_at = 0.0


def _number(value):
    """Only finite JSON numbers are accepted."""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if n == n and abs(n) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _command(*args, input=None):
    r = subprocess.run(list(args), input=input, capture_output=True, text=True,
                       timeout=CMD_TIMEOUT)
    if r.returncode:
        raise ValueError("command failed")
    return r.stdout


def _quantity(value, memory=False):
    n = _number(value)
    if n is not None:
        return n / (2 ** 30) if memory else n
    try:
        s = str(value)
        if s.endswith("m"):
            return float(s[:-1]) / 1000
        units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40,
                 "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}
        for suffix, factor in units.items():
            if s.endswith(suffix):
                n = float(s[:-len(suffix)]) * factor
                return n / (2 ** 30) if memory else n / 1000
        n = float(s)
        return n / (2 ** 30) if memory else n
    except (TypeError, ValueError):
        return None


def _sum_known(values):
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _cluster():
    pods = json.loads(_command("kubectl", "-n", NS, "get", "pods", "-o", "json"))["items"]
    deployments = json.loads(_command(
        "kubectl", "-n", NS, "get", "deploy", "-o", "json"))["items"]
    rows = {}
    try:
        top = _command("kubectl", "-n", NS, "top", "pods", "--no-headers")
    except Exception:
        top = ""
    usage = {}
    for line in top.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            usage[parts[0]] = (parts[1], parts[2])
    for p in pods:
        meta = p.get("metadata", {})
        spec = p.get("spec", {})
        status = p.get("status", {})
        name = meta.get("name", "")
        requests = [c.get("resources", {}).get("requests", {}) or {} for c in
                    spec.get("containers", [])]
        limits = [c.get("resources", {}).get("limits", {}) or {} for c in
                  spec.get("containers", [])]
        cpu, mem = usage.get(name, (None, None))
        rows[name] = {
            "node": spec.get("nodeName"), "phase": status.get("phase"),
            "ready": bool(status.get("conditions") and all(c.get("status") == "True" for c in status["conditions"] if c.get("type") == "Ready")) and bool(status.get("containerStatuses")) and all(c.get("ready") for c in status["containerStatuses"]),
            "deployment": next((d for d in SERVICES.values() if name == d or name.startswith(d + "-")), None),
            "restarts": sum((c.get("restartCount") or 0) for c in
                            status.get("containerStatuses", []) or []),
            "cpu_used_cores": _quantity(cpu), "memory_used_gib": _quantity(mem, True),
            "cpu_request_cores": _sum_known([_quantity(r.get("cpu")) for r in requests]),
            "cpu_limit_cores": _sum_known([_quantity(r.get("cpu")) for r in limits]),
            "memory_request_gib": _sum_known([_quantity(r.get("memory"), True) for r in requests]),
            "memory_limit_gib": _sum_known([_quantity(r.get("memory"), True) for r in limits]),
        }
    return rows, {d.get("metadata", {}).get("name"): d for d in deployments}


def _row_for(rows, deployment):
    selected = [r for name, r in rows.items()
                if name == deployment or name.startswith(deployment + "-")]
    if not selected:
        return None
    out = dict(selected[0])
    out["replicas"] = len(selected)
    for key in ("restarts", "cpu_used_cores", "memory_used_gib", "cpu_request_cores",
                "cpu_limit_cores", "memory_request_gib", "memory_limit_gib"):
        out[key] = _sum_known([r.get(key) for r in selected])
    return out


def _mysql():
    out = db_svc._mysql_exec(
        "SELECT COALESCE(SUM(data_length+index_length),0) "
        "FROM information_schema.tables WHERE table_schema NOT IN "
        "('information_schema','performance_schema','sys');", timeout=TIMEOUT)
    return {"logical_bytes": _number(out.strip().splitlines()[-1]) if out.strip() else None}


def _postgres():
    out = db_svc._pg_exec("SELECT COALESCE(SUM(pg_database_size(datname)),0) "
                          "FROM pg_database;", timeout=TIMEOUT)
    return {"logical_bytes": _number(out.strip().splitlines()[-1]) if out.strip() else None}


def _redis():
    info = db_svc._redis_exec("INFO", "stats", timeout=TIMEOUT)
    memory = db_svc._redis_exec("INFO", "memory", timeout=TIMEOUT)
    stats = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
    mem = dict(line.split(":", 1) for line in memory.splitlines() if ":" in line)
    hits, misses = _number(stats.get("keyspace_hits")), _number(stats.get("keyspace_misses"))
    total = hits + misses if hits is not None and misses is not None else None
    return {"memory_used_bytes": _number(mem.get("used_memory")),
            "memory_max_bytes": _number(mem.get("maxmemory")),
            "hit_rate": hits / total if total else None}


def _clickhouse():
    rows = clickhouse_svc._ch_query(
        "SELECT sum(bytes_on_disk) AS bytes FROM system.parts WHERE active", timeout=TIMEOUT)
    return {"parts_bytes": _number(rows[0].get("bytes")) if rows else None}


def _kafka():
    out = kafka_svc._kafka_exec("du", "-sb", "/var/lib/kafka/data", timeout=TIMEOUT)
    return {"log_dir_bytes": _number(out.split()[0]) if out.split() else None}


def _qdrant_url():
    svc_name = _svc_name(getattr(siteconf, "QDRANT_SERVICE", ""), "qdrant")
    svc = _command("kubectl", "-n", NS, "get", "svc", svc_name,
                   "-o", "jsonpath={.spec.clusterIP}").strip()
    port = getattr(siteconf, "QDRANT_PORT", 6333)
    return f"http://{svc}:{port}"


def _qdrant():
    url = _qdrant_url()
    key = kb_service._qdrant_api_key()
    if not key:
        try:
            with open(siteconf.path("db.conf")) as f:
                key = json.load(f).get("qdrant_api_key", "")
        except (OSError, ValueError):
            key = ""
    def get(path):
        req = urllib.request.Request(url + path, headers={"api-key": key})
        with urllib.request.urlopen(req, timeout=CMD_TIMEOUT) as resp:
            return json.load(resp)["result"]
    cols = get("/collections")["collections"]
    count = len(cols)
    points = vectors = None
    for col in cols:
        info = get("/collections/" + col["name"])
        p = _number(info.get("points_count"))
        v = _number((info.get("config", {}).get("params", {}).get("vectors", {}) or {}).get("size"))
        if p is not None:
            points = (points or 0) + p
        if v is not None:
            vectors = (vectors or 0) + v
    return {"collection_count": count, "points": points, "vectors": vectors}


DATA_PATHS = {"mysql": "/var/lib/mysql", "postgres": "/var/lib/postgresql/data",
              "redis": "/data", "qdrant": "/qdrant/storage", "minio": "/data",
              "kafka": "/var/lib/kafka/data", "clickhouse": "/var/lib/clickhouse"}


def _storage(rows):
    """Read each node/data-path once; shared filesystems are deduplicated."""
    nodes = {}
    for name, deployment in SERVICES.items():
        for key, row in rows.items():
            if row.get("node") and row.get("deployment") == deployment:
                nodes.setdefault(row["node"], {})[key] = DATA_PATHS[name]
    result, seen = [], set()
    def read_node(item):
        node, paths = item
        readings = []
        for pod, path in paths.items():
            try:
                out = _command("kubectl", "-n", NS, "exec", pod, "--",
                               "df", "-P", "-B1", path)
                line = out.splitlines()[-1].split()
                readings.append({"node": node, "device": line[0], "mountpoint": line[5],
                                 "total_bytes": _number(line[1]), "used_bytes": _number(line[2]),
                                 "available_bytes": _number(line[3])})
            except Exception:
                pass
        return readings

    with futures.ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        for readings in pool.map(read_node, nodes.items()):
            for row in readings:
                key = (row["node"], row["device"])
                if key not in seen:
                    seen.add(key)
                    result.append(row)
    return result


def _collect(name, deployment):
    started = time.monotonic()
    result = {"logical": None}
    warning = None
    try:
        if name != "minio":
            result["logical"] = globals()["_" + name]()
    except futures.TimeoutError:
        warning = "TIMEOUT"
    except Exception:
        warning = {"mysql": "MYSQL_UNAVAILABLE", "postgres": "POSTGRES_UNAVAILABLE",
                   "redis": "REDIS_UNAVAILABLE", "clickhouse": "CLICKHOUSE_UNAVAILABLE",
                   "kafka": "KAFKA_UNAVAILABLE", "qdrant": "QDRANT_UNAVAILABLE",
                   "minio": "MINIO_UNKNOWN"}[name]
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return name, result, warning


def _refresh():
    global _cache, _cache_at
    with _lock:
        if _cache is not None and time.monotonic() - _cache_at < CACHE_TTL:
            return _cache
        warnings, services = [], {}
        try:
            rows, deployments = _cluster()
        except Exception:
            return {"schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
                    "services": {}, "host_storage": [],
                    "warnings": [{"code": "KUBERNETES_UNAVAILABLE"}]}
        for name, deployment in SERVICES.items():
            if deployment not in deployments:
                warnings.append({"code": "DEPLOYMENT_MISSING", "service": name})
                services[name] = {"pods": None, "logical": None}
        try:
            storage = _storage(rows)
        except Exception:
            storage = []
            warnings.append({"code": "STORAGE_UNAVAILABLE"})
        # Futures enforce a wall-clock bound even when helper subprocesses stall.
        # Helpers run concurrently and never share mutable response state.
        with futures.ThreadPoolExecutor(max_workers=len(SERVICES)) as pool:
            pending = {pool.submit(_collect, n, d): n for n, d in SERVICES.items() if d in deployments}
            completed = set()
            for future in concurrent_done(pending):
                completed.add(future)
                name, result, warning = future.result()
                result["pods"] = _row_for(rows, SERVICES[name])
                services[name] = result
                if warning:
                    warnings.append({"code": warning, "service": name})
            for future, name in pending.items():
                if future not in completed:
                    services[name] = {"pods": _row_for(rows, SERVICES[name]),
                                      "logical": None, "elapsed_ms": int(TIMEOUT * 1000)}
                    warnings.append({"code": "TIMEOUT", "service": name})
        # Do not let executor shutdown defeat the 5s response bound if a helper
        # ignores its subprocess timeout; those workers only touch private data.
        pool.shutdown(wait=False, cancel_futures=True)
        _cache = {"schema_version": 1,
                  "generated_at": datetime.now(timezone.utc).isoformat(),
                  "services": [_service_view(n, services[n]) for n in SERVICES if n in services],
                  "host_storage": [{"node": d["node"], "mount": d["mountpoint"],
                                    "total_bytes": d["total_bytes"], "used_bytes": d["used_bytes"],
                                    "available_bytes": d["available_bytes"]} for d in storage],
                  "warnings": sorted({w["code"] for w in warnings})}
        _cache_at = time.monotonic()
        return _cache


def _service_view(name, data):
    pods = data.get("pods") or {}
    logical = data.get("logical") or {}
    used = logical.get("logical_bytes", logical.get("parts_bytes", logical.get("log_dir_bytes")))
    error = logical.get("hit_rate") is None and name == "redis"
    return {"name": name, "status": "healthy" if pods and pods.get("ready") and pods.get("phase") == "Running" and not error else "degraded",
            "node": pods.get("node"), "error_code": None if pods and pods.get("ready") else "NOT_READY",
            "resources": {"cpu_request_cores": pods.get("cpu_request_cores"),
                          "cpu_limit_cores": pods.get("cpu_limit_cores"),
                          "memory_request_bytes": pods.get("memory_request_gib") * 1073741824 if pods.get("memory_request_gib") is not None else None,
                          "memory_limit_bytes": pods.get("memory_limit_gib") * 1073741824 if pods.get("memory_limit_gib") is not None else None},
            "live": {"cpu_cores": pods.get("cpu_used_cores"),
                     "memory_working_set_bytes": pods.get("memory_used_gib") * 1073741824 if pods.get("memory_used_gib") is not None else None},
            "logical": {"used_bytes": used, "total_bytes": logical.get("memory_max_bytes"), "detail": None}}


def concurrent_done(pending):
    """Yield futures no later than TIMEOUT from submission (processes are bounded too)."""
    waited, set_pending = set(), set(pending)
    deadline = time.monotonic() + TIMEOUT
    while set_pending:
        done, _ = futures.wait(set_pending, timeout=max(0, deadline - time.monotonic()),
                               return_when=futures.FIRST_COMPLETED)
        for f in done:
            set_pending.remove(f)
            yield f
        if not done:
            break


def snapshot():
    return _refresh()


def reset_cache_for_tests():
    global _cache, _cache_at
    with _lock:
        _cache, _cache_at = None, 0.0
