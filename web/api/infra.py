"""Infrastructure API blueprint — /api/infra

Host health, remote hosts, metrics, storage (MinIO), databases, proxy mappings.
"""
import json as _json
import subprocess as _sp
from importlib import import_module
from urllib.parse import quote
from flask import Blueprint, request, jsonify, g, Response, stream_with_context
from middleware.error_handler import not_found, bad_request

import siteconf
import host_health, remote_hosts, metrics
import cgroup_stats
import kvcache
import platform_capacity
import gpu_stats
import minio_svc as minio_mod
import db_svc as db_mod
import clickhouse_svc as ch_mod
import kafka_svc as kafka_mod
import proxy_map
users = import_module("users")
import audit

from api._auth import require_auth, require_pod, current_username, current_user_obj

infra_bp = Blueprint("api_infra", __name__, url_prefix="/api/infra")


import fleet_monitor as _fleet
import time as _time
import math as _math


@infra_bp.route("/platform-capacity", methods=["GET"])
@require_auth("infra.host.view")
def infra_platform_capacity():
    """Bounded, cached read-only platform capacity snapshot."""
    return jsonify(platform_capacity.snapshot())


@infra_bp.route("/fleet", methods=["GET"])
@require_auth("infra.host.view")
def infra_fleet():
    """Cached fleet readings; never SSH in an HTTP request."""
    return jsonify(_fleet.snapshot())


@infra_bp.route("/fleet/<host_id>/history", methods=["GET"])
@require_auth("infra.host.view")
def infra_fleet_history(host_id):
    if host_id not in {h["id"] for h in _fleet.inventory()}:
        raise not_found("Fleet host not found")
    try:
        windows = {"15m": 900, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
        window = windows[request.args.get("range", "1h")]
        until = float(request.args.get("until", _time.time()))
        if not _math.isfinite(until):
            raise ValueError("until must be finite")
        until = min(until, _time.time())
        since = float(request.args.get("since", until - window))
        limit = int(request.args.get("limit", 240))
        samples = _fleet.Store().history(host_id, since, until, limit)
    except (ValueError, KeyError, OverflowError):
        raise bad_request("Invalid history query: use finite since/until (max 7 days), range 15m/1h/6h/24h/7d, limit 2..2000")
    return jsonify({"schema_version": 1, "host": host_id, "since": since,
                    "until": until, "samples": samples})


# ── host ──────────────────────────────────────────────────────

@infra_bp.route("/host", methods=["GET"])
@require_auth("infra.host.view")
def infra_host():
    """Host health data."""
    return jsonify(host_health.host_health())


@infra_bp.route("/nodes", methods=["GET"])
@require_auth("group.view")
def infra_nodes():
    """Cluster nodes for the pod-placement picker: name, arch, GPU inventory,
    taints — from live k8s labels (source of truth) merged with the static
    node registry in nodes.py (placement options)."""
    import nodes as nodes_mod
    out = []
    try:
        r = _sp.run(["kubectl", "get", "nodes", "-o", "json"],
                    capture_output=True, text=True, timeout=15)
        items = _json.loads(r.stdout).get("items", []) if r.returncode == 0 else []
    except Exception:
        items = []
    for n in items:
        labels = n.get("metadata", {}).get("labels", {}) or {}
        out.append({
            "name": n.get("metadata", {}).get("name"),
            "arch": labels.get("yatterra/arch"),
            "gpu_count": labels.get("yatterra/gpu.count"),
            "gpu_models": labels.get("yatterra/gpu.models"),
            "ready": next((c.get("status") for c in n.get("status", {}).get("conditions", [])
                           if c.get("type") == "Ready"), None),
            "tainted": bool(n.get("spec", {}).get("taints")),
        })
    return jsonify({"nodes": out, "placement_options": ["auto"] + nodes_mod.names()})


@infra_bp.route("/gpu", methods=["GET"])
@require_auth("infra.host.view")
def infra_gpu():
    """Per-GPU stats: utilization, memory, temperature, power, assigned groups."""
    return jsonify(gpu_stats.gpu_stats())


@infra_bp.route("/maintenance", methods=["GET"])
@require_auth()
def infra_maintenance():
    """Upcoming host reboots caused by a NVIDIA kernel module update.

    Any logged-in user can read this. The console banner and the notification
    centre both come from the same state file.
    """
    import module_reboot
    return jsonify({"windows": module_reboot.public_windows()})


@infra_bp.route("/remote-hosts", methods=["GET"])
@require_auth("infra.host.view")
def infra_remote_hosts():
    """Remote hosts list."""
    return jsonify({"hosts": remote_hosts.all_hosts()})


@infra_bp.route("/metrics", methods=["GET"])
@require_auth("infra.host.view")
def infra_metrics():
    """System metrics snapshot."""
    return jsonify(metrics.metrics_snapshot())


def _parse_cpu_q(s):
    """Parse Kubernetes CPU quantities into cores (decimal SI supported)."""
    try:
        s = str(s).strip()
        for suffix, factor in (("n", 1e-9), ("u", 1e-6), ("m", 1e-3), ("k", 1e3)):
            if s.endswith(suffix):
                return float(s[:-len(suffix)]) * factor
        return float(s)
    except Exception:
        return 0.0


def _parse_mem_gi_q(s):
    """Parse Kubernetes memory quantities into Gi (binary and decimal SI)."""
    try:
        s = str(s).strip()
        units = {"Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40,
                 "K": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12}
        for suffix, bytes_per_unit in units.items():
            if s.endswith(suffix):
                return float(s[:-len(suffix)]) * bytes_per_unit / (2 ** 30)
        return float(s) / (2 ** 30)
    except Exception:
        return 0.0


@infra_bp.route("/cpu-requests", methods=["GET"])
@require_auth("infra.host.view")
def infra_cpu_requests():
    """Per-pod CPU/memory requests + limits (live from k8s) for the pie chart.

    Reads the actual running pods so in-place /resize values are reflected.
    Returns: {allocatable_cpu, allocatable_mem_gi, used_cpu, used_mem_gi,
              pods: [{name, cpu_request, cpu_limit, mem_request_gi,
                      mem_limit_gi, phase}]}
    """
    NS = siteconf.GROUP_NS
    pods_out = []
    used_cpu = 0.0
    used_mem = 0.0
    alloc_cpu = 0.0
    alloc_mem = 0.0
    try:
        r = _sp.run(["kubectl", "get", "pods", "-n", NS, "-o", "json"],
                    capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            data = _json.loads(r.stdout)
            for p in data.get("items", []):
                name = p.get("metadata", {}).get("name", "")
                phase = p.get("status", {}).get("phase", "Unknown")
                # only count scheduled/running pods toward requests
                cspec = (p.get("spec", {}).get("containers") or [{}])[0]
                res = cspec.get("resources", {}) or {}
                req = res.get("requests", {}) or {}
                lim = res.get("limits", {}) or {}
                cr = _parse_cpu_q(req.get("cpu", "0"))
                ml = _parse_cpu_q(lim.get("cpu", "0"))
                mr = _parse_mem_gi_q(req.get("memory", "0"))
                mml = _parse_mem_gi_q(lim.get("memory", "0"))
                if phase in ("Running", "Pending"):
                    used_cpu += cr
                    used_mem += mr
                pods_out.append({
                    "name": name,
                    "cpu_request": round(cr, 3),
                    "cpu_limit": round(ml, 3),
                    "mem_request_gi": round(mr, 3),
                    "mem_limit_gi": round(mml, 3),
                    "phase": phase,
                })
    except Exception:
        pass
    # node allocatable
    try:
        r = _sp.run(["kubectl", "get", "nodes", "-o", "json"],
                    capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            for n in _json.loads(r.stdout).get("items", []):
                a = n.get("status", {}).get("allocatable", {}) or {}
                alloc_cpu += _parse_cpu_q(a.get("cpu", "0"))
                alloc_mem += _parse_mem_gi_q(a.get("memory", "0"))
    except Exception:
        pass
    pods_out.sort(key=lambda x: x["cpu_request"], reverse=True)
    return jsonify({
        "allocatable_cpu": round(alloc_cpu, 2),
        "allocatable_mem_gi": round(alloc_mem, 2),
        "used_cpu": round(used_cpu, 2),
        "used_mem_gi": round(used_mem, 2),
        "pods": pods_out,
    })


@infra_bp.route("/usage", methods=["GET"])
@require_auth("infra.host.view")
def infra_usage():
    """Live per-group CPU/memory *actually in use* (cgroup v2), for the pie charts.

    Complements ``/cpu-requests`` (the EWMA *reservations* stamped into pod
    specs) with what the pods are really consuming right now: CPU cores from the
    cgroup ``usage_usec`` delta, memory as the kubelet working set
    (``memory.current`` minus reclaimable file cache).  Straight from cgroup v2,
    so unlike ``kubectl top`` there is no metrics-server lag.

    Returns: {cores, mem_total_gi, used_cores, used_mem_gi,
              groups: [{name, cpu_cores, mem_gi}]}
    """
    def _compute():
        try:
            rows = cgroup_stats.sample_live()
        except Exception:
            rows = {}
        groups_out = [
            {"name": g, "cpu_cores": round(c, 2), "mem_gi": round(m, 2)}
            for g, (c, m) in rows.items()
        ]
        groups_out.sort(key=lambda x: x["mem_gi"], reverse=True)
        alloc_cpu = alloc_mem = 0.0
        try:
            r = _sp.run(["kubectl", "get", "nodes", "-o", "json"],
                        capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                for n in _json.loads(r.stdout).get("items", []):
                    a = n.get("status", {}).get("allocatable", {}) or {}
                    alloc_cpu += _parse_cpu_q(a.get("cpu", "0"))
                    alloc_mem += _parse_mem_gi_q(a.get("memory", "0"))
        except Exception:
            pass
        return {
            "cores": round(alloc_cpu, 1),
            "mem_total_gi": round(alloc_mem, 1),
            "used_cores": round(sum(g["cpu_cores"] for g in groups_out), 2),
            "used_mem_gi": round(sum(g["mem_gi"] for g in groups_out), 2),
            "groups": groups_out,
        }
    # sample_live() blocks ~1s to measure a CPU rate; cache so the cost is
    # amortised across the page's 10s refresh rather than paid every request.
    return jsonify(kvcache.get_or_compute("infra:live-usage", _compute, ttl=8))


# ── storage (MinIO) ──────────────────────────────────────────

@infra_bp.route("/storage", methods=["GET"])
@require_auth("infra.storage.read")
def infra_storage():
    """MinIO status, buckets, and keys.

    Root credentials (conf) and per-key secrets are only included for
    users holding the write perm (infra.storage); read-only viewers
    get status/buckets/key metadata without secrets.
    """
    _uo = current_user_obj() or {}
    _can_manage = users.has_perm(_uo, "infra.storage")
    st = minio_mod.status()
    out = {"status": st, "buckets": [], "keys": minio_mod.list_keys()}
    if _can_manage:
        out["conf"] = minio_mod.conf()
    else:
        out["keys"] = [{k: v for k, v in key.items() if k != "secret"}
                       for key in out["keys"]]
    if st.get("ready"):
        try:
            out["buckets"] = minio_mod.buckets()
        except Exception as e:
            out["error"] = str(e)
    return jsonify(out)


@infra_bp.route("/storage/ensure", methods=["POST"])
@require_auth("infra.storage")
def infra_storage_ensure():
    """Deploy / ensure MinIO is running."""
    ok, msg = minio_mod.ensure()
    audit.record("api_storage_ensure", detail=f"ok={ok}", actor=current_username() or "unknown")
    if not ok:
        return jsonify({"ok": False, "message": msg}), 500
    _invalidate_storage_stats()
    return jsonify({"ok": True, "message": msg})


@infra_bp.route("/storage/buckets", methods=["POST"])
@require_auth("infra.storage")
def infra_storage_bucket_create():
    """Create a MinIO bucket."""
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        raise bad_request("Bucket name is required")
    try:
        minio_mod.make_bucket(name)
        audit.record("api_bucket_add", detail=name, actor=current_username() or "unknown")
        _invalidate_storage_stats()
        return jsonify({"ok": True}), 201
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/storage/buckets/<name>", methods=["DELETE"])
@require_auth("infra.storage")
def infra_storage_bucket_delete(name):
    """Delete a MinIO bucket."""
    force = request.args.get("force", "0") in ("1", "true", "yes")
    try:
        minio_mod.remove_bucket(name, force=force)
        audit.record("api_bucket_delete", detail=name, actor=current_username() or "unknown")
        _invalidate_storage_stats()
        return jsonify({"ok": True})
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/storage/buckets/<name>/objects", methods=["GET"])
@require_auth("infra.storage.read")
def infra_storage_objects(name):
    """List objects under a bucket prefix (non-recursive by default)."""
    prefix = request.args.get("prefix", "")
    recursive = request.args.get("recursive", "0") in ("1", "true", "yes")
    try:
        out = minio_mod.list_objects(name, prefix=prefix, recursive=recursive)
        return jsonify({"ok": True, **out})
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/storage/buckets/<name>/object", methods=["GET"])
@require_auth("infra.storage.read")
def infra_storage_object_get(name):
    """Stream a single object through the platform.

    Presigned URLs would point at the in-cluster ClusterIP, which a browser
    cannot reach, so downloads are proxied here instead.
    """
    key = request.args.get("key", "")
    if not key:
        raise bad_request("Object key is required")
    try:
        resp, stat = minio_mod.get_object(name, key)
    except Exception as e:
        raise bad_request(str(e))

    def _gen():
        try:
            for chunk in resp.stream(64 * 1024):
                yield chunk
        finally:
            try:
                resp.close()
                resp.release_conn()
            except Exception:
                pass

    filename = key.rstrip("/").rsplit("/", 1)[-1] or "download"
    disposition = "attachment" if request.args.get("download") in ("1", "true", "yes") else "inline"
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename)}",
        "Content-Length": str(stat.size),
        "Cache-Control": "private, max-age=0, no-store",
    }
    return Response(stream_with_context(_gen()),
                    mimetype=stat.content_type or "application/octet-stream",
                    headers=headers)


@infra_bp.route("/storage/buckets/<name>/object", methods=["DELETE"])
@require_auth("infra.storage")
def infra_storage_object_delete(name):
    """Delete a single object from a bucket."""
    key = request.args.get("key", "")
    if not key:
        raise bad_request("Object key is required")
    try:
        minio_mod.remove_object(name, key)
        audit.record("api_object_delete", detail=f"{name}/{key}",
                     actor=current_username() or "unknown")
        _invalidate_storage_stats()
        return jsonify({"ok": True})
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/storage/stats", methods=["GET"])
@require_auth("infra.storage.read")
def infra_storage_stats():
    """Per-bucket object count + total size, for the storage overview chart.

    定时+触发器: TTL 60s 兜底;平台内写操作即时失效缓存;pod 直传等平台外
    写入由 MinIO 事件通知(RPUSH 到 yt:minio-events)感知——读到未消费事件
    即重算。三层保证读到的永远是新鲜数据。
    """
    def _compute():
        if not minio_mod.status().get("ready"):
            return {"ready": False, "buckets": []}
        return {"ready": True, "buckets": minio_mod.bucket_stats() or []}

    # 触发臂: MinIO 对象事件(pod 直传/删除)→ Redis 列表,drain 到即失效重算
    if kvcache.drain_list("minio-events") > 0:
        kvcache.delete("infra:storage-stats")
    return jsonify(kvcache.get_or_compute("infra:storage-stats", _compute, ttl=60))


def _invalidate_storage_stats():
    """Trigger: platform-side storage writes drop the stats cache immediately."""
    kvcache.delete("infra:storage-stats")


@infra_bp.route("/storage/keys", methods=["POST"])
@require_auth("infra.storage")
def infra_storage_key_create():
    """Create a MinIO access key."""
    body = request.get_json(silent=True) or {}
    label = (body.get("label") or "").strip()
    bucket = (body.get("bucket") or "").strip()
    perm = (body.get("perm") or "readwrite").strip()
    try:
        rec = minio_mod.add_key(label, bucket, perm)
        audit.record("api_key_add", detail=f"{label} bucket={bucket} perm={perm}",
                     actor=current_username() or "unknown")
        _invalidate_storage_stats()
        return jsonify({"ok": True, "key": rec}), 201
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/storage/keys/<kid>", methods=["DELETE"])
@require_auth("infra.storage")
def infra_storage_key_delete(kid):
    """Delete a MinIO access key."""
    try:
        minio_mod.remove_key(kid)
        audit.record("api_key_delete", detail=kid, actor=current_username() or "unknown")
        _invalidate_storage_stats()
        return jsonify({"ok": True})
    except Exception as e:
        raise bad_request(str(e))


# ── databases ────────────────────────────────────────────────

@infra_bp.route("/databases", methods=["GET"])
@require_auth("infra.db.read")
def infra_databases():
    """Database status and credentials.

    Root passwords (conf/root) and per-cred secrets are only included
    for users holding the write perm (infra.db); read-only viewers
    get status + cred metadata without secrets.
    """
    _uo = current_user_obj() or {}
    _can_manage = users.has_perm(_uo, "infra.db")
    out = {"status": db_mod.status(), "creds": db_mod.list_creds()}
    if _can_manage:
        conf = db_mod.conf()
        out["conf"] = conf
        if conf:
            out["root"] = conf
    else:
        out["creds"] = [{k: v for k, v in c.items() if k != "secret"}
                        for c in out["creds"]]
    return jsonify(out)


@infra_bp.route("/databases/ensure", methods=["POST"])
@require_auth("infra.db")
def infra_databases_ensure():
    """Deploy / ensure databases are running."""
    ok, msg = db_mod.ensure()
    audit.record("api_db_ensure", detail=f"ok={ok}", actor=current_username() or "unknown")
    if not ok:
        return jsonify({"ok": False, "message": msg}), 500
    return jsonify({"ok": True, "message": msg})


@infra_bp.route("/databases/creds", methods=["POST"])
@require_auth("infra.db")
def infra_databases_cred_create():
    """Issue a database credential."""
    body = request.get_json(silent=True) or {}
    service = (body.get("service") or "").strip()
    if service not in ("mysql", "redis", "qdrant", "postgres"):
        raise bad_request("service must be mysql, redis, qdrant, or postgres")
    # Accept the frontend group name while retaining the API label field.
    label = (body.get("label") or body.get("group") or "").strip()
    try:
        rec = db_mod.add_cred(service, label)
        audit.record("api_db_cred_add", detail=f"{service} {rec.get('label', '')}",
                     actor=current_username() or "unknown")
        return jsonify({"ok": True, "cred": rec}), 201
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/databases/creds/<kid>", methods=["DELETE"])
@require_auth("infra.db")
def infra_databases_cred_delete(kid):
    """Revoke a database credential."""
    try:
        db_mod.remove_cred(kid)
        audit.record("api_db_cred_delete", detail=kid, actor=current_username() or "unknown")
        return jsonify({"ok": True})
    except Exception as e:
        raise bad_request(str(e))


# ── clickhouse ───────────────────────────────────────────────

@infra_bp.route("/clickhouse", methods=["GET"])
@require_auth("infra.db.read")
def infra_clickhouse():
    """ClickHouse status and credentials.

    Root password and per-cred secrets only for infra.db holders.
    """
    _uo = current_user_obj() or {}
    _can_manage = users.has_perm(_uo, "infra.db")
    out = {"status": ch_mod.status(), "creds": ch_mod.list_creds()}
    if _can_manage:
        out["conf"] = ch_mod.conf()
    else:
        out["creds"] = [{k: v for k, v in c.items() if k != "secret"}
                        for c in out["creds"]]
    return jsonify(out)


@infra_bp.route("/clickhouse/ensure", methods=["POST"])
@require_auth("infra.db")
def infra_clickhouse_ensure():
    """Ensure ClickHouse is running (uses existing langfuse-clickhouse pod)."""
    ok, msg = ch_mod.ensure()
    audit.record("api_ch_ensure", detail=f"ok={ok}", actor=current_username() or "unknown")
    if not ok:
        return jsonify({"ok": False, "message": msg}), 500
    return jsonify({"ok": True, "message": msg})


@infra_bp.route("/clickhouse/creds", methods=["POST"])
@require_auth("infra.db")
def infra_clickhouse_cred_create():
    """Issue a ClickHouse credential."""
    body = request.get_json(silent=True) or {}
    label = (body.get("label") or body.get("group") or "").strip()
    try:
        rec = ch_mod.add_cred("clickhouse", label)
        audit.record("api_ch_cred_add", detail=f"clickhouse {rec.get('label', '')}",
                     actor=current_username() or "unknown")
        return jsonify({"ok": True, "cred": rec}), 201
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/clickhouse/creds/<kid>", methods=["DELETE"])
@require_auth("infra.db")
def infra_clickhouse_cred_delete(kid):
    """Revoke a ClickHouse credential."""
    try:
        ch_mod.remove_cred(kid)
        audit.record("api_ch_cred_delete", detail=kid, actor=current_username() or "unknown")
        return jsonify({"ok": True})
    except Exception as e:
        raise bad_request(str(e))


# ── kafka ─────────────────────────────────────────────────────

@infra_bp.route("/kafka", methods=["GET"])
@require_auth("infra.db.read")
def infra_kafka():
    """Kafka status and credentials (topic-prefix convention, no secrets)."""
    out = {"status": kafka_mod.status(), "creds": kafka_mod.list_creds()}
    return jsonify(out)


@infra_bp.route("/kafka/ensure", methods=["POST"])
@require_auth("infra.db")
def infra_kafka_ensure():
    """Ensure Kafka is running."""
    ok, msg = kafka_mod.ensure()
    audit.record("api_kafka_ensure", detail=f"ok={ok}", actor=current_username() or "unknown")
    if not ok:
        return jsonify({"ok": False, "message": msg}), 500
    return jsonify({"ok": True, "message": msg})


@infra_bp.route("/kafka/creds", methods=["POST"])
@require_auth("infra.db")
def infra_kafka_cred_create():
    """Issue a Kafka topic-prefix credential."""
    body = request.get_json(silent=True) or {}
    label = (body.get("label") or body.get("group") or "").strip()
    try:
        rec = kafka_mod.add_cred("kafka", label)
        audit.record("api_kafka_cred_add", detail=f"kafka {rec.get('label', '')}",
                     actor=current_username() or "unknown")
        return jsonify({"ok": True, "cred": rec}), 201
    except Exception as e:
        raise bad_request(str(e))


@infra_bp.route("/kafka/creds/<kid>", methods=["DELETE"])
@require_auth("infra.db")
def infra_kafka_cred_delete(kid):
    """Revoke a Kafka topic-prefix credential."""
    try:
        kafka_mod.remove_cred(kid)
        audit.record("api_kafka_cred_delete", detail=kid, actor=current_username() or "unknown")
        return jsonify({"ok": True})
    except Exception as e:
        raise bad_request(str(e))


# ── proxy ────────────────────────────────────────────────────

def _is_proxy_admin(user):
    """Global proxy admin: super/admin role or the infra.proxy permission."""
    if not user:
        return False
    if user.get("role") in ("super", "admin"):
        return True
    try:
        return users.has_perm(user, "infra.proxy")
    except Exception:
        return False


def _user_pod_names(user):
    """Names of pods the user is owner or member of."""
    import groups as groups_mod
    users_mod = import_module("users")
    try:
        pods = groups_mod.load_state()["groups"]
    except Exception:
        return set()
    return {name for name, p in pods.items()
            if users_mod.pod_role(user, p) is not None}


@infra_bp.route("/proxy", methods=["GET"])
@require_auth()
def infra_proxy_list():
    """List proxy mappings.

    Global proxy admins (infra.proxy / super / admin) get the full status
    overview; everyone else only sees mappings bound to their own pods.
    """
    user = g.api_user
    st = proxy_map.status()
    if _is_proxy_admin(user):
        return jsonify(st)
    # Non-admins only see mappings bound to their own pods.  Do NOT return the
    # global status overview (conf_present / container_running / nginx state)
    # to them — that leaked the FRP reverse-proxy deployment state to any
    # authenticated caller (incl. guest) who lacked the infra.proxy perm.
    mine = _user_pod_names(user)
    return jsonify({"mappings": [m for m in st.get("mappings", []) if m.get("pod") in mine]})


@infra_bp.route("/proxy", methods=["POST"])
@require_auth("infra.proxy")
def infra_proxy_add():
    """Add a proxy mapping (global admin path; may assign any pod or none)."""
    body = request.get_json(silent=True) or {}
    sub = str(body.get("subdomain") or "").strip()
    port = str(body.get("port") or "").strip()
    note = str(body.get("note") or "").strip()
    pod = body.get("pod")
    pod = str(pod).strip() if pod else None
    if pod:
        import groups as groups_mod
        if pod not in groups_mod.load_state()["groups"]:
            raise bad_request(f"Pod {pod} not found")
    ok, msg = proxy_map.add(sub, port, note, pod=pod)
    if not ok:
        raise bad_request(msg)
    audit.record("api_proxy_add", detail=f"{sub}:{port} pod={pod}",
                 actor=current_username() or "unknown")
    return jsonify({"ok": True, "message": msg}), 201


@infra_bp.route("/proxy/<pid>", methods=["PUT"])
@require_auth("infra.proxy")
def infra_proxy_update(pid):
    """Update a proxy mapping (global admin path)."""
    body = request.get_json(silent=True) or {}
    # proxy_map doesn't have a native update; we remove + re-add
    mappings = proxy_map.list_mappings()
    existing = next((m for m in mappings if m.get("id") == pid), None)
    if not existing:
        raise not_found(f"Proxy mapping {pid} not found")
    # Remove old, add new
    proxy_map.remove(pid)
    sub = str(body.get("subdomain") or existing.get("subdomain") or "").strip()
    port = str(body.get("port") or existing.get("port") or "").strip()
    note = str(body.get("note") or existing.get("note") or "").strip()
    pod = body.get("pod", existing.get("pod"))
    pod = str(pod).strip() if pod else None
    ok, msg = proxy_map.add(sub, port, note, pod=pod)
    if not ok:
        # restore the removed record
        proxy_map._save(mappings)
        raise bad_request(msg)
    audit.record("api_proxy_update", detail=f"{pid}→{sub}:{port} pod={pod}",
                 actor=current_username() or "unknown")
    return jsonify({"ok": True, "message": msg})


@infra_bp.route("/proxy/<pid>", methods=["DELETE"])
@require_auth("infra.proxy")
def infra_proxy_delete(pid):
    """Delete a proxy mapping (global admin path, incl. unassigned ones)."""
    ok, msg = proxy_map.remove(pid)
    if not ok:
        raise not_found(msg or f"Proxy mapping {pid} not found")
    audit.record("api_proxy_delete", detail=pid, actor=current_username() or "unknown")
    return jsonify({"ok": True})


# ── pod-scoped proxy ─────────────────────────────────────────

@infra_bp.route("/pods/<name>/proxy", methods=["GET"])
@require_pod("member")
def pod_proxy_list(name):
    """Mappings bound to this pod + the pod's selectable service ports."""
    mappings = [m for m in proxy_map.list_mappings() if m.get("pod") == name]
    return jsonify({"mappings": mappings, "ports": proxy_map.pod_ports(g.api_pod)})


@infra_bp.route("/pods/<name>/proxy", methods=["POST"])
@require_pod("member")
def pod_proxy_add(name):
    """Add a mapping for this pod.

    Self-service: the caller supplies only a prefix; the port is derived from
    the pod's own public ports (web first, then ssh). An explicit ``port`` is
    still honoured if it is one of *this pod's* ports — a caller can never bind
    a mapping to another pod's port.
    """
    body = request.get_json(silent=True) or {}
    sub = str(body.get("subdomain") or "").strip()
    note = str(body.get("note") or "").strip()
    ports = proxy_map.pod_ports(g.api_pod)
    if not ports:
        raise bad_request("该 Pod 没有可用的公网端口")
    allowed = {p["port"] for p in ports}
    port = body.get("port")
    if port in (None, ""):
        # auto-bind: prefer the web port, fall back to the first available
        port = next((p["port"] for p in ports if p["key"] == "web_public"), ports[0]["port"])
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise bad_request("端口必须是该 Pod 的公网端口 (web/ssh)")
    if port not in allowed:
        raise bad_request("端口必须是该 Pod 的公网端口 (web/ssh)")
    ok, msg = proxy_map.add(sub, port, note, pod=name)
    if not ok:
        raise bad_request(msg)
    audit.record("api_proxy_add", detail=f"{sub}:{port} pod={name}",
                 actor=current_username() or "unknown")
    return jsonify({"ok": True, "message": msg}), 201


@infra_bp.route("/pods/<name>/proxy/<pid>", methods=["PUT"])
@require_pod("member")
def pod_proxy_update(name, pid):
    """Toggle/update a mapping of this pod (toggle enabled / edit note)."""
    body = request.get_json(silent=True) or {}
    rec = next((m for m in proxy_map.list_mappings()
                if m.get("id") == pid), None)
    if not rec or rec.get("pod") != name:
        raise not_found(f"Proxy mapping {pid} not found for pod {name}")
    if "subdomain" in body and str(body.get("subdomain")).strip().lower() != rec.get("subdomain"):
        ok, msg = proxy_map.rename(pid, str(body.get("subdomain")))
        if not ok:
            raise bad_request(msg)
        pid = str(body.get("subdomain")).strip().lower()
    if "enabled" in body and bool(body["enabled"]) != bool(rec.get("enabled", True)):
        ok, msg = proxy_map.toggle(pid)
        if not ok:
            raise bad_request(msg)
    if "note" in body and str(body.get("note")).strip() != rec.get("note"):
        ok, msg = proxy_map.set_note(pid, str(body.get("note")).strip())
        if not ok:
            raise bad_request(msg)
    audit.record("api_proxy_update", detail=f"{pid} pod={name}",
                 actor=current_username() or "unknown")
    return jsonify({"ok": True})


@infra_bp.route("/pods/<name>/proxy/<pid>", methods=["DELETE"])
@require_pod("member")
def pod_proxy_delete(name, pid):
    """Delete a mapping of this pod."""
    rec = next((m for m in proxy_map.list_mappings()
                if m.get("id") == pid), None)
    if not rec or rec.get("pod") != name:
        raise not_found(f"Proxy mapping {pid} not found for pod {name}")
    ok, msg = proxy_map.remove(pid)
    if not ok:
        raise bad_request(msg)
    audit.record("api_proxy_delete", detail=f"{pid} pod={name}",
                 actor=current_username() or "unknown")
    return jsonify({"ok": True})
