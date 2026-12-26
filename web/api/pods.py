#!/usr/bin/env python3
"""Pod API Blueprint — /api/pods

REST API for pod/group management. Token-authed, JSON in/out.
Mounted at /api/pods via Flask Blueprint.
Re-uses auth helpers (api_auth, api_pod, _actor, _body) from the api package.
"""
import os, subprocess, time, shlex, codecs, select, base64, json
from importlib import import_module
from flask import Blueprint, request, jsonify, g, Response, current_app

import siteconf
users = import_module("users")
import groups, lifecycle, audit, deploys
import nodes
import rename_jobs
import migrate_jobs
import op_jobs
import group_guard
import contract
import quota
import minio_svc as minio_mod
import db_svc as db_mod
import cpu_stats, gpu_stats, metrics

from api._auth import require_auth, require_pod, current_username as _actor_fn, current_user_obj
from api import _body

# Credential-card enrichment: the SPA CredentialCard expects host/port/user/password
# (minio: access_key/secret_key), but db_svc/minio_svc store username/secret only.
_SVC_ENDPOINT_ATTRS = {
    "mysql": ("MYSQL_SERVICE", "MYSQL_PORT", 3306),
    "redis": ("REDIS_SERVICE", "REDIS_PORT", 6379),
    "qdrant": ("QDRANT_SERVICE", "QDRANT_PORT", 6333),
    "postgres": ("POSTGRES_SERVICE", "POSTGRES_PORT", 5432),
}


def _svc_endpoint(service):
    attr, port_attr, default_port = _SVC_ENDPOINT_ATTRS.get(service, ("", "", 0))
    host = getattr(siteconf, attr, "") if attr else ""
    if not isinstance(host, str) or not host:
        ns = getattr(siteconf, "INFRA_NS", "")
        ns = ns if isinstance(ns, str) and ns else "platform-infra"
        host = f"{service}.{ns}.svc.cluster.local"
    try:
        port = int(getattr(siteconf, port_attr, default_port))
    except (TypeError, ValueError):
        port = default_port
    return host, port


def _svc_endpoints():
    return {name: _svc_endpoint(name) for name in _SVC_ENDPOINT_ATTRS}


# Kept for backward compatibility with callers that inspect the mapping.
_SVC_ENDPOINTS = _svc_endpoints()


def _db_cred_card(c):
    host, port = _svc_endpoint(c.get("service"))
    out = dict(c)
    out["host"] = host
    out["port"] = port
    out["user"] = c.get("username", "")
    out["password"] = c.get("secret", "")
    return out

def _minio_cred_card(k):
    out = dict(k)
    host = getattr(siteconf, "MINIO_SERVICE", "")
    if not isinstance(host, str) or not host:
        host = "minio.platform-infra.svc.cluster.local"
    out["host"] = host
    out["port"] = getattr(siteconf, "MINIO_PORT", 9000)
    out["secret_key"] = k.get("secret", "")
    return out


# Compatibility aliases — map old decorators to new session-aware ones
def api_auth(perm=None):
    return require_auth(perm)
def api_pod(level="member"):
    return require_pod(level)
def _actor():
    return _actor_fn() or g.api_user.get("username", "unknown")

def _parse_health_timeout(value):
    try:
        text = str(value).strip()
        if not text or not text.isdigit():
            raise ValueError
        timeout = int(text)
    except (TypeError, ValueError):
        from middleware.error_handler import bad_request
        raise bad_request("health_timeout must be an integer between 1 and 3600 seconds")
    if not 1 <= timeout <= 3600:
        from middleware.error_handler import bad_request
        raise bad_request("health_timeout must be an integer between 1 and 3600 seconds")
    return timeout

# ── P1-c flexibility contract (train only) ────────────────────
# The dep-level env dict is the single storage the whole stack reads via
# contract._sources(); these UPPER keys are how the UI opts a train deploy into
# valley-deferral / preemption.  Absent keys fall back to contract defaults
# (defer_ok=False for every kind) — so a deploy created without them is unchanged.
# Train-only flexibility-contract env keys — single source is the deploy store.
# getattr default: some tests load this file with ``deploys`` stubbed out.
_CONTRACT_KEYS = tuple(getattr(deploys, "CONTRACT_KEYS",
                               ("DEFER_OK", "PREEMPT_OK", "DEADLINE",
                                "EST_DURATION_S", "DEADLINE_KIND")))


def _contract_env(b, kind):
    """Build the dep-level contract env dict from a request body (train only)."""
    if str(kind or "").strip().lower() != "train":
        return {}
    env = {}
    for k in _CONTRACT_KEYS:
        v = b.get(k.lower())
        if v is None:
            continue
        if isinstance(v, bool):
            env[k] = "true" if v else "false"
            continue
        s = str(v).strip()
        if s:
            env[k] = s
    return env


pods_bp = Blueprint("pods", __name__, url_prefix="/api/pods")


def _deploy_edit_fields(dep, b):
    """Build a partial-update dict for an existing deploy from a request body.

    Only keys present in ``b`` are changed (presence-driven), so the legacy
    contract-only PUT (``{kind:'train', defer_ok:...}``) keeps working and does
    NOT wipe repo/branch/etc.  Returns ``(fields, error)`` where ``error`` is a
    ``(response, status)`` tuple on validation failure.
    """
    fields = {}
    source = dep.get("source") or "repo"
    for key in ("repo", "branch", "subdir", "gpu", "vram", "health"):
        if key not in b:
            continue
        if source == "local" and key in ("repo", "branch", "subdir"):
            continue
        val = (b.get(key) or "").strip()
        if key == "repo":
            ok, err = deploys.validate_repo(val)
            if not ok:
                return None, (jsonify({"error": err}), 400)
        fields[key] = val
    if source == "local" and "script" in b:
        val = (b.get("script") or "").strip()
        if val:
            ok, err = deploys.validate_script(val)
            if not ok:
                return None, (jsonify({"error": err}), 400)
            fields["script"] = val
    if "mode" in b:
        mode = (b.get("mode") or "").strip()
        if mode not in ("service", "oneshot"):
            return None, (jsonify({"error": "mode 必须为 service 或 oneshot"}), 400)
        fields["mode"] = mode
    if "kind" in b:
        kind = (b.get("kind") or "").strip()
        if kind not in ("serve", "train"):
            return None, (jsonify({"error": "kind 必须为 serve 或 train"}), 400)
        fields["kind"] = kind
    if "health_timeout" in b:
        fields["health_timeout"] = _parse_health_timeout(b.get("health_timeout"))
    if "token" in b:
        tok = b.get("token")
        if tok is None or b.get("clear_token"):
            fields["token"] = ""              # explicit clear
        elif str(tok).strip():
            fields["token"] = str(tok).strip()  # overwrite
        # blank string → keep existing token
    if "auto_deploy" in b:
        fields["auto_deploy"] = bool(b.get("auto_deploy")) and source != "local"
    # flexibility contract (train): rebuild env only when the body speaks to it,
    # so an unrelated partial edit (e.g. health only) never wipes an existing
    # train deploy's contract keys.
    kind = fields.get("kind", dep.get("kind") or "serve")
    if "kind" in b or any(k.lower() in b for k in _CONTRACT_KEYS):
        env = dict(dep.get("env") or {})
        for k in _CONTRACT_KEYS:
            env.pop(k, None)
        env.update(_contract_env(b, kind))
        fields["env"] = env
    return fields, None

# ── Quickstart templates (mirrored from app.py) ───────────────
_TEMPLATES = {
    "flask": {
        "name": "flask-app",
        "files": {
            "app.py": """from flask import Flask, jsonify, request
import os, logging, time

# --- 平台日志: 写到 LOG_DIR，平台自动收集展示 ---
LOG_DIR = os.environ.get('LOG_DIR', '/home/cloud/logs')
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, 'app.log'), encoding='utf-8'),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger('flask-app')

app = Flask(__name__)
start_time = time.time()

@app.route('/')
def hello():
    log.info('GET / from %s', request.remote_addr)
    # 展示平台注入的环境变量，帮助用户了解可用服务
    platform_env = {k: os.environ.get(k, '') for k in [
        'PORT', 'LOG_DIR', 'DEPLOY_ID', 'DEPLOY_NAME',
        'MINIO_ENDPOINT', 'MINIO_BUCKET',
        'MYSQL_HOST', 'MYSQL_PORT', 'MYSQL_DB',
        'REDIS_HOST', 'REDIS_PORT',
        'QDRANT_ENDPOINT',
        'CUDA_VISIBLE_DEVICES',
    ]}
    return jsonify({
        'status': 'ok',
        'uptime': round(time.time() - start_time, 1),
        'platform': {k: v for k, v in platform_env.items() if v},
    })

@app.route('/health')
def health():
    return jsonify({'health': 'ok'})

if __name__ == '__main__':
    log.info('Flask starting on port %s', os.environ.get('PORT', '8080'))
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 8080)))
""",
            "requirements.txt": "flask\n",
            "deploy.sh": """#!/bin/bash
set -e
if [ ! -d .venv ]; then python3 -m venv .venv; fi
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python app.py
""",
        },
    },
    "fastapi": {
        "name": "fastapi-app",
        "files": {
            "main.py": """from fastapi import FastAPI, Request
import os, logging, time

# --- 平台日志: 写到 LOG_DIR，平台自动收集展示 ---
LOG_DIR = os.environ.get('LOG_DIR', '/home/cloud/logs')
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, 'app.log'), encoding='utf-8'),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger('fastapi-app')

app = FastAPI()
start_time = time.time()

@app.get('/')
async def root(request: Request):
    log.info('GET / from %s', request.client.host if request.client else '?')
    platform_env = {k: os.environ.get(k, '') for k in [
        'PORT', 'LOG_DIR', 'DEPLOY_ID', 'DEPLOY_NAME',
        'MINIO_ENDPOINT', 'MINIO_BUCKET',
        'MYSQL_HOST', 'MYSQL_PORT', 'MYSQL_DB',
        'REDIS_HOST', 'REDIS_PORT',
        'QDRANT_ENDPOINT',
        'CUDA_VISIBLE_DEVICES',
    ]}
    return {
        'status': 'ok',
        'uptime': round(time.time() - start_time, 1),
        'platform': {k: v for k, v in platform_env.items() if v},
    }

@app.get('/health')
async def health():
    return {'health': 'ok'}

if __name__ == '__main__':
    import uvicorn
    log.info('FastAPI starting on port %s', os.environ.get('PORT', '8080'))
    uvicorn.run(app, host='0.0.0.0', port=int(os.environ.get('PORT', 8080)))
""",
            "requirements.txt": "fastapi\nuvicorn\n",
            "deploy.sh": """#!/bin/bash
set -e
if [ ! -d .venv ]; then python3 -m venv .venv; fi
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python main.py
""",
        },
    },
    "node": {
        "name": "node-app",
        "files": {
            "server.js": """const http = require('http');
const fs = require('fs');
const path = require('path');
const port = process.env.PORT || 8080;
const startTime = Date.now();

// --- 平台日志: 写到 LOG_DIR，平台自动收集展示 ---
const logDir = process.env.LOG_DIR || '/home/cloud/logs';
fs.mkdirSync(logDir, {recursive: true});
const logStream = fs.createWriteStream(path.join(logDir, 'app.log'), {flags: 'a'});
function log(level, msg) {
  const line = new Date().toISOString() + ' [' + level + '] ' + msg + '\\n';
  process.stdout.write(line);
  logStream.write(line);
}

const server = http.createServer((req, res) => {
  if (req.url === '/health') {
    res.writeHead(200, {'Content-Type': 'application/json'});
    res.end(JSON.stringify({health: 'ok'}));
    return;
  }
  log('INFO', req.method + ' ' + req.url + ' from ' + req.socket.remoteAddress);
  // 展示平台环境变量
  const platformKeys = [
    'PORT','LOG_DIR','DEPLOY_ID','DEPLOY_NAME',
    'MINIO_ENDPOINT','MINIO_BUCKET',
    'MYSQL_HOST','MYSQL_PORT','MYSQL_DB',
    'REDIS_HOST','REDIS_PORT',
    'QDRANT_ENDPOINT','CUDA_VISIBLE_DEVICES',
  ];
  const platform = {};
  platformKeys.forEach(k => { if (process.env[k]) platform[k] = process.env[k]; });
  res.writeHead(200, {'Content-Type': 'application/json'});
  res.end(JSON.stringify({
    status: 'ok',
    uptime: Math.round((Date.now() - startTime) / 1000 * 10) / 10,
    platform,
  }));
});
server.listen(port, '0.0.0.0', () => log('INFO', 'Server on port ' + port));
""",
            "deploy.sh": """#!/bin/bash
set -e
node server.js
""",
        },
    },
    "streamlit": {
        "name": "streamlit-app",
        "files": {
            "app.py": """import streamlit as st
import os, logging, time

# --- 平台日志: 写到 LOG_DIR，平台自动收集展示 ---
LOG_DIR = os.environ.get('LOG_DIR', '/home/cloud/logs')
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, 'app.log'), encoding='utf-8'),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger('streamlit-app')
log.info('Streamlit app starting')

st.title('Hello from ' + os.environ.get('DEPLOY_NAME', os.environ.get('GROUP_NAME', 'Pod')))
st.write('This is a Streamlit app running on sseinfra platform.')

# 展示平台环境变量
with st.expander('Platform Env', expanded=False):
    platform_keys = [
        'PORT','LOG_DIR','DEPLOY_ID','DEPLOY_NAME',
        'MINIO_ENDPOINT','MINIO_BUCKET',
        'MYSQL_HOST','MYSQL_PORT','MYSQL_DB',
        'REDIS_HOST','REDIS_PORT',
        'QDRANT_ENDPOINT','CUDA_VISIBLE_DEVICES',
    ]
    for k in platform_keys:
        v = os.environ.get(k)
        if v:
            st.code(f'{k}={v}', language='bash')

name = st.text_input('Your name')
if name:
    log.info('User input: name=%s', name)
    st.success(f'Hello, {name}!')
""",
            "requirements.txt": "streamlit\n",
            "deploy.sh": """#!/bin/bash
set -e
if [ ! -d .venv ]; then python3 -m venv .venv; fi
.venv/bin/pip install -q -r requirements.txt
.venv/bin/streamlit run app.py --server.port "${PORT:-8080}" --server.address 0.0.0.0 --server.headless true
""",
        },
    },
    "vllm": {
        "name": "vllm-serve",
        "needs_gpu": True,      # 无卡 Pod 上 vLLM 起不来，apply_template 会拒绝
        "files": {
            "deploy.sh": """#!/bin/bash
set -e
if [ ! -d .venv ]; then python3 -m venv .venv; fi
.venv/bin/pip install -q vllm

MODEL="${VLLM_MODEL:-Qwen/Qwen2.5-7B-Instruct}"
PORT="${PORT:-8080}"
LOG_DIR="${LOG_DIR:-/home/cloud/logs}"
mkdir -p "$LOG_DIR"

echo "[$(date -Iseconds)] Starting vLLM with model: $MODEL" | tee -a "$LOG_DIR/app.log"

.venv/bin/python -m vllm.entrypoints.openai.api_server \\
  --model "$MODEL" \\
  --host 0.0.0.0 \\
  --port "$PORT" \\
  --served-model-name "${VLLM_SERVED_NAME:-$(basename $MODEL)}" \\
  --trust-remote-code \\
  2>&1 | while IFS= read -r line; do
    echo "$line"
    echo "[$(date -Iseconds)] $line" >> "$LOG_DIR/app.log"
  done
""",
        },
    },
}

def _qty_gib(value):
    """mem/storage 数量字符串 → 纯数字(整数优先); 保持 None 透传。

    存储层(groups.json)仍保存 k8s 数量("16Gi"/"512Mi"/"2Ti"), API 出口统一换算成
    GiB 纯数字(整数优先, 0.5 / 16 / 2048), 单位档与后缀全交给前端。
    解析失败时原样返回(不吞错数据)。
    """
    if value is None:
        return None
    g = quota.parse_gi(value)
    if g is None:
        return value
    return int(g) if float(g).is_integer() else round(g, 1)

_SVC_LABELS = {"mysql": "MySQL", "redis": "Redis", "qdrant": "Qdrant", "minio": "MinIO"}


# ═══════════════════════════════════════════════════════════════
#  GET /api/pods  — list pods (search / status filter / pagination)
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/", methods=["GET"])
@api_auth()
def list_pods():
    u = g.api_user
    search = (request.args.get("search") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        page = 1
    try:
        per_page = min(500, max(1, int(request.args.get("per_page", 50))))
    except (ValueError, TypeError):
        per_page = 50

    state = groups.load_state()
    # 最近一次代码变更(由 podwatch 维护)聚合索引：一次读取，避免逐 pod 读画像文件。
    import podwatch
    _upd = podwatch.updated_map()
    all_pods = []
    for pname, pod in state["groups"].items():
        role = users.pod_role(u, pod)
        if role is None and u.get("role") not in ("super", "admin"):
            continue
        st = groups.pod_status(pname)
        if search and search not in pname.lower():
            continue
        if status_filter and status_filter != st:
            continue
        owners = pod.get("owners", [])
        members = pod.get("members", [])
        labels = users.user_labels(list(owners) + list(members))
        all_pods.append({
            "name": pname,
            "type": pod.get("type"),
            "gpus": pod.get("gpus", []),
            "cpu": pod.get("cpu"),
            "mem": _qty_gib(pod.get("mem")),
            "storage": _qty_gib(pod.get("storage")),
            "node": pod.get("node", "auto"),
            "tag": pod.get("tag"),
            # effective placement (auto resolved to the default node) — the
            # frontend shows this as the pod's location badge
            "node_effective": nodes.node_for(pod) or nodes.DEFAULT_NODE,
            # real k8s node the pod currently runs on (live, batch-cached);
            # differs from node_effective when auto-scheduled elsewhere
            "node_actual": groups.actual_node(pname),
            # pinned = manifest carries a nodeSelector (not auto-scheduled)
            "pinned": bool(pod.get("node")) and pod.get("node") != "auto",
            "status": st,
            "owners": owners,
            "members": members,
            "pending": pod.get("pending", []),
            "owner_labels": [labels.get(o, o) for o in owners],
            "member_labels": [labels.get(m, m) for m in members],
            # ``my_role`` is the *effective* role used for permission gating
            # (super/admin are owners everywhere); the two extras are what the
            # UI shows, so implicit admin ownership is not displayed.
            "my_role": role,
            "my_role_explicit": users.pod_role_explicit(u, pod),
            "my_role_for_display": users.pod_display_role(u, pod),
            # 最后一次代码更改(podwatch 巡检得出；日志/运行时文件不计)
            "code_updated_ts": (_upd.get(pname) or {}).get("ts"),
            "code_updated_rel": (_upd.get(pname) or {}).get("rel"),
        })

    total = len(all_pods)
    start = (page - 1) * per_page
    return jsonify({
        "pods": all_pods[start:start + per_page],
        "total": total,
        "page": page,
        "per_page": per_page,
    })


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods  — create pod
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/", methods=["POST"])
@api_auth("group.create")
def create_pod():
    b = _body()
    gpus = None
    if b.get("gpus"):
        gpus = [int(x) for x in str(b["gpus"]).split(",") if x.strip()]
    # 活动资源上限：UniSSO 用户超限直接拒绝（返回可读的中文提示）。
    try:
        quota.validate_create(g.api_user, cpu=b.get("cpu"), mem=b.get("mem"),
                              storage=b.get("storage"), gpus=gpus or None)
    except quota.QuotaError as e:
        return jsonify({"error": str(e)}), 400
    try:
        pod = groups.create_group(
            b.get("name", ""), gpus=gpus or None,
            cpu=b.get("cpu"), mem=b.get("mem"),
            storage=b.get("storage"), creator=_actor(),
            node=b.get("node") or "auto", tag=b.get("tag"))
        audit.record("api_create_pod", detail=pod["name"], actor=_actor())
        return jsonify({"ok": True, "name": pod["name"]}), 201
    except quota.QuotaError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        current_app.logger.warning("create_pod failed: %s", e, exc_info=True)
        return jsonify({"error": "创建 Pod 失败，请检查名称是否合法或已存在"}), 400


# ═══════════════════════════════════════════════════════════════
#  GET /api/pods/limits  — 活动资源上限（供创建表单做约束）
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/limits", methods=["GET"])
@api_auth()
def pod_limits():
    return jsonify(quota.limits(g.api_user))


@pods_bp.route("/<name>/quarantine", methods=["GET"])
@api_pod("member")
def get_pod_quarantine(name):
    import quarantine
    row = quarantine.member_status(name)
    reason = ""
    since = None
    item = dict(row, reason=reason, since=since) if row.get("quarantined") else None
    return jsonify({"quarantined": bool(row.get("quarantined")),
                    "status": row.get("status", "none"),
                    "reason": reason, "since": since,
                    "generation": row.get("generation", 0),
                    "items": [item] if item else []})


# ═══════════════════════════════════════════════════════════════
#  GET /api/pods/<name>  — pod detail (status, role, creds, env, deps)
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>", methods=["GET"])
@api_pod("member")
def get_pod(name):
    pod = g.api_pod
    u = g.api_user
    import podwatch as _podwatch
    st = groups.pod_status(name)
    role = users.pod_role(u, pod)
    lc = lifecycle.group_state(name)
    _gn = name.lower()
    grp_db = [_db_cred_card(c) for c in db_mod.list_creds() if (c.get("label") or "").lower() == _gn]
    grp_mk = [_minio_cred_card(k) for k in minio_mod.list_keys() if (k.get("label") or "").lower() == _gn]
    env = pod.get("env", {})
    deps = deploys.list_for(name)
    import quarantine
    quarantine_info = quarantine.member_status(name)
    _owners = pod.get("owners", [])
    _members = pod.get("members", [])
    _labels = users.user_labels(list(_owners) + list(_members)
                                + [pod.get("creator", "")])
    return jsonify({
        "name": name,
        "quarantine": quarantine_info,
        # connection info (was on the old SSR detail page, lost in SPA rewrite)
        "ssh": {
            "host": siteconf.PUBLIC_HOST,
            "port": pod.get("ssh_public"),
            "user": "cloud",
            "password": pod.get("password"),
        },
        "web_url": (siteconf.public_url(pod['web_public'])
                    if pod.get("web_public") else None),
        "type": pod.get("type"),
        "gpus": pod.get("gpus", []),
        "cpu": pod.get("cpu"),
        "mem": _qty_gib(pod.get("mem")),
        "storage": _qty_gib(pod.get("storage")),
        "node": pod.get("node", "auto"),
        "node_effective": nodes.node_for(pod) or nodes.DEFAULT_NODE,
        "node_actual": groups.actual_node(name),
        "pinned": bool(pod.get("node")) and pod.get("node") != "auto",
        "tag": pod.get("tag"),
        "status": st,
        "owners": _owners,
        "members": _members,
        "pending": pod.get("pending", []),
        "labels": _labels,
        "creator": pod.get("creator", ""),
        "creator_label": _labels.get(pod.get("creator", ""), pod.get("creator", "")),
        "my_role": role,
        "my_role_explicit": users.pod_role_explicit(u, pod),
        "my_role_for_display": users.pod_display_role(u, pod),
        "password": pod.get("password", ""),
        "ssh_public": pod.get("ssh_public", 0),
        "web_public": pod.get("web_public", 0),
        "env": env,
        "internal_ports": groups.normalize_internal_ports(pod),
        "internal_host": f"{groups.internal_service_name(name)}.{groups.NS}.svc.cluster.local",
        "lifecycle": lc,
        # 最后一次代码更改(podwatch 维护)：{"ts","rel"}，无则 null
        "code_updated": _podwatch.updated_one(name),
        "credentials": {"databases": grp_db, "minio": grp_mk},
        "deploys": [{"id": d["id"], "name": d.get("name"), "repo": d.get("repo"),
                     "branch": d.get("branch", ""), "kind": d.get("kind", "serve"),
                     "state": deploys.status(name, d["id"]).get("state")}
                    for d in deps],
    })


# ═══════════════════════════════════════════════════════════════
#  DELETE /api/pods/<name>  — delete pod
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>", methods=["DELETE"])
@api_pod("owner")
def delete_pod(name):
    try:
        groups.remove_group(name)
        audit.record("api_delete_pod", detail=name, actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  Lifecycle: start / stop / restart
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/start", methods=["POST"])
@api_pod("owner")
def start_pod(name):
    res = lifecycle.start_group(name)
    audit.record("api_start_pod", detail=name, actor=_actor())
    return jsonify(res)


@pods_bp.route("/<name>/stop", methods=["POST"])
@api_pod("owner")
def stop_pod(name):
    res = lifecycle.stop_group(name)
    audit.record("api_stop_pod", detail=name, actor=_actor())
    return jsonify(res)


@pods_bp.route("/<name>/restart", methods=["POST"])
@api_pod("owner")
def restart_pod(name):
    """Start a background restart. Follow ``/op-jobs/<id>/stream`` for steps."""
    try:
        job = op_jobs.start_restart(name, username=_actor_fn())
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    audit.record("api_restart_pod", detail=name, actor=_actor())
    return jsonify({"ok": True, "job_id": job.id, "name": job.name})


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/delete  — start a background delete
#  The synchronous DELETE /<name> stays for token/script callers; the SPA
#  uses this one so it can follow progress on the SSE stream below.
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/delete", methods=["POST"])
@api_pod("owner")
def delete_pod_job(name):
    try:
        job = op_jobs.start_delete(name, username=_actor_fn())
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    audit.record("api_delete_pod", detail=name, actor=_actor())
    return jsonify({"ok": True, "job_id": job.id, "name": job.name})


def _op_job_or_404(jid):
    """Fetch an op job, enforcing that the caller started it (or is staff)."""
    job = op_jobs.get(jid)
    if not job:
        return None, (jsonify({"error": {"code": "NOT_FOUND",
                                         "message": "任务不存在或已过期"}}), 404)
    u = current_user_obj() or {}
    if u.get("role") not in ("admin", "super") and job.username != u.get("username"):
        return None, (jsonify({"error": {"code": "FORBIDDEN",
                                         "message": "无权查看该任务"}}), 403)
    return job, None


@pods_bp.route("/op-jobs/<jid>", methods=["GET"])
@require_auth()
def op_job_status(jid):
    job, err = _op_job_or_404(jid)
    if err:
        return err
    return jsonify({"ok": True, **op_jobs.snapshot(jid)})


@pods_bp.route("/op-jobs/<jid>/stream", methods=["GET"])
@require_auth()
def op_job_stream(jid):
    job, err = _op_job_or_404(jid)
    if err:
        return err
    try:
        after = int(request.headers.get("Last-Event-ID") or 0)
    except ValueError:
        after = 0
    resp = Response(op_jobs.sse(jid, after=after), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/rename  — new slug, same index and public ports
#  body: {"name": "<new>"}
#
#  The rename itself (unmount/move/rollout/frpc) is slow, so it runs as a
#  background job and the caller follows it on the SSE stream below.
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/rename", methods=["POST"])
@api_pod("owner")
def rename_pod(name):
    new = (_body().get("name") or "").strip()
    try:
        job = rename_jobs.start(name, new, username=_actor_fn())
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    audit.record("api_rename_pod", detail=f"{name}->{job.new}", actor=_actor())
    return jsonify({"ok": True, "job_id": job.id, "old": job.old,
                    "name": job.new, "node": job.node})


def _rename_job_or_404(jid):
    """Fetch a rename job, enforcing that the caller started it (or is staff)."""
    job = rename_jobs.get(jid)
    if not job:
        return None, (jsonify({"error": {"code": "NOT_FOUND",
                                         "message": "改名任务不存在或已过期"}}), 404)
    u = current_user_obj() or {}
    if u.get("role") not in ("admin", "super") and job.username != u.get("username"):
        return None, (jsonify({"error": {"code": "FORBIDDEN",
                                         "message": "无权查看该改名任务"}}), 403)
    return job, None


@pods_bp.route("/rename-jobs/<jid>", methods=["GET"])
@require_auth()
def rename_job_status(jid):
    job, err = _rename_job_or_404(jid)
    if err:
        return err
    snap = rename_jobs.snapshot(jid)
    return jsonify({"ok": True, **snap})


@pods_bp.route("/rename-jobs/<jid>/stream", methods=["GET"])
@require_auth()
def rename_job_stream(jid):
    job, err = _rename_job_or_404(jid)
    if err:
        return err
    try:
        after = int(request.headers.get("Last-Event-ID") or 0)
    except ValueError:
        after = 0

    resp = Response(rename_jobs.sse(jid, after=after), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ═══════════════════════════════════════════════════════════════
#  GET /api/pods/<name>/migrate-mode?node=xfusion
#  POST /api/pods/<name>/migrate  — move pod to another node (LAN)
#  body: {"node": "<node-name>", "exclude_weights": true}
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/migrate-mode", methods=["GET"])
@api_pod("owner")
def migrate_pod_mode(name):
    node = request.args.get("node", "")
    try:
        return jsonify({"ok": True, "mode": groups.migrate_mode(name, node)})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/migrate", methods=["POST"])
@api_pod("owner")
def migrate_pod(name):
    """Start a background move. Follow ``/migrate-jobs/<id>/stream`` for steps."""
    b = _body()
    node = b.get("node")
    exclude_weights = b.get("exclude_weights", True)
    try:
        job = migrate_jobs.start(name, node, exclude_weights=exclude_weights,
                                 username=_actor())
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    audit.record("api_migrate_pod", detail=f"{name}->{job.node}", actor=_actor())
    return jsonify({"ok": True, "job_id": job.id, "node": job.node})


def _migrate_job_or_404(jid):
    job = migrate_jobs.get(jid)
    if not job:
        return None, (jsonify({"error": {"code": "NOT_FOUND",
                                         "message": "换节点任务不存在或已过期"}}), 404)
    u = current_user_obj() or {}
    if u.get("role") not in ("admin", "super") and job.username != u.get("username"):
        return None, (jsonify({"error": {"code": "FORBIDDEN",
                                         "message": "无权查看该换节点任务"}}), 403)
    return job, None


@pods_bp.route("/migrate-jobs/<jid>", methods=["GET"])
@require_auth()
def migrate_job_status(jid):
    job, err = _migrate_job_or_404(jid)
    if err:
        return err
    return jsonify({"ok": True, **migrate_jobs.snapshot(jid)})


@pods_bp.route("/migrate-jobs/<jid>/stream", methods=["GET"])
@require_auth()
def migrate_job_stream(jid):
    job, err = _migrate_job_or_404(jid)
    if err:
        return err
    try:
        after = int(request.headers.get("Last-Event-ID") or 0)
    except ValueError:
        after = 0
    resp = Response(migrate_jobs.sse(jid, after=after), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@pods_bp.route("/<name>/placement", methods=["GET"])
@api_pod("member")
def pod_placement(name):
    """Node, /data image, and anything the guard can repair by itself."""
    try:
        return jsonify({"ok": True, **group_guard.inspect(name, refresh=True)})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/placement-repair", methods=["POST"])
@api_pod("owner")
def pod_placement_repair(name):
    try:
        result = group_guard.repair(name)
        audit.record("api_placement_repair", detail=name, actor=_actor())
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/placement-align", methods=["POST"])
@api_pod("owner")
def pod_placement_align(name):
    """Restart so the live CPU/memory limits match the recorded ones."""
    try:
        result = group_guard.align_limits(name)
        audit.record("api_placement_align", detail=name, actor=_actor())
        return jsonify({"ok": True, **result})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/resize  — resize pod resources
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/resize", methods=["POST"])
@api_pod("owner")
def resize_pod(name):
    b = _body()
    cpu = b.get("cpu")
    mem = b.get("mem")
    storage = b.get("storage")
    # 活动资源上限：UniSSO 用户超限的维度夹取到上限（而非报错）。
    cpu, mem, storage, clamped = quota.clamp_resize(g.api_user, cpu, mem, storage)
    try:
        grp, info = groups.resize_group(name, cpu, mem, storage=storage)
        audit.record("api_resize_pod",
                     detail=f"{name} cpu={cpu} mem={mem} storage={storage}"
                            + (f" clamped={clamped}" if clamped else "")
                            + f" {info.get('message', '')}",
                     actor=_actor())
        message = info.get("message") or "资源配置已更新"
        if clamped:
            message += f"（已按活动上限夹取: {', '.join(clamped)}）"
        return jsonify({"ok": True, "cpu": grp["cpu"], "mem": grp["mem"],
                        "storage": grp.get("storage"), "clamped": clamped,
                        "restarted": info.get("restarted", False),
                        "storage_action": info.get("storage_action"),
                        "message": message})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/tag  — set/clear the activity tag
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/tag", methods=["POST"])
@api_pod("owner")
def set_pod_tag(name):
    b = _body()
    try:
        tag = groups.set_tag(name, b.get("tag"), actor=_actor())
        audit.record("api_pod_tag", detail=f"{name} tag={tag}", actor=_actor())
        return jsonify({"ok": True, "tag": tag})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/reset-pw  — reset password
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/reset-pw", methods=["POST"])
@api_pod("owner")
def reset_pw(name):
    try:
        g = groups.reset_password(name)
        audit.record("api_reset_password", detail=name, actor=_actor())
        return jsonify({"ok": True, "password": g.get("password")})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/join  — request to join pod
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/join", methods=["POST"])
@api_auth()
def join_pod(name):
    """Any authenticated user can apply to join."""
    b = _body()
    state = groups.load_state()
    pod = state["groups"].get(name)
    if not pod:
        return jsonify({"error": f"Pod {name} 不存在"}), 404
    try:
        groups.apply_to_pod(name, _actor(), b.get("reason", ""))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  Metrics
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/metrics", methods=["GET"])
@api_pod("member")
def get_metrics(name):
    pod = g.api_pod
    result = {"cpu": "", "mem": "", "gpus": []}
    # CPU/mem usage plus percent vs the group's resource limits
    # (the monitor cards read cpu_percent / mem_used / mem_total / mem_percent).
    try:
        per = cpu_stats._per_group()
        lim_mc = metrics._parse_cpu_millicores(str(pod.get("cpu") or "")) if pod.get("cpu") else None
        lim_mm = metrics._parse_mem_mib(str(pod.get("mem") or "")) if pod.get("mem") else None
        for p in per:
            if p["name"] == name:
                result["cpu"] = p["cpu"]
                result["mem"] = p["mem"]
                mc = metrics._parse_cpu_millicores(p["cpu"]) if p.get("cpu") else None
                mm = metrics._parse_mem_mib(p["mem"]) if p.get("mem") else None
                if mc is not None and lim_mc:
                    result["cpu_percent"] = round(min(mc / lim_mc * 100.0, 999.0), 1)
                if mm is not None:
                    result["mem_used"] = mm
                if lim_mm:
                    result["mem_total"] = lim_mm
                    if mm is not None:
                        result["mem_percent"] = round(min(mm / lim_mm * 100.0, 999.0), 1)
                break
    except Exception:
        pass
    try:
        gpus = pod.get("gpus") or []
        if gpus:
            gs = gpu_stats.gpu_stats()
            own = gpu_stats.per_pod_usage().get(name, {})
            for gi in gs.get("gpus") or []:
                if gi.get("index") in gpus:
                    result["gpus"].append({
                        "index": gi["index"],
                        "name": gi.get("name", ""),
                        "util": gi.get("util", 0),
                        "mem_used": gi.get("mem_used", 0),
                        "mem_total": gi.get("mem_total", 0),
                        # this pod's own processes on this card
                        "own_mem_used": own.get(gi["index"], 0),
                        "temp": gi.get("temp", 0),
                        "power": gi.get("power", 0),
                    })
    except Exception:
        pass
    try:
        lc = lifecycle.group_state(name)
        result["phase"] = lc.get("phase", "Unknown")
        result["replicas"] = lc.get("replicas", 0)
        result["readyReplicas"] = lc.get("readyReplicas", 0)
    except Exception:
        result["phase"] = "Unknown"
    return jsonify(result)


@pods_bp.route("/<name>/metrics/history", methods=["GET"])
@api_pod("member")
def get_metrics_history(name):
    pod = g.api_pod
    try:
        snap = metrics.metrics_snapshot()
        grp = snap.get("groups", {}).get(name, {})
        # history charts plot a 0-100% axis: convert raw millicores / MiB
        # to percent of the group's resource limits.
        lim_mc = metrics._parse_cpu_millicores(str(pod.get("cpu") or "")) if pod.get("cpu") else None
        lim_mm = metrics._parse_mem_mib(str(pod.get("mem") or "")) if pod.get("mem") else None
        cpu = grp.get("cpu", [])
        mem = grp.get("mem", [])
        if lim_mc:
            cpu = [round(min(c / lim_mc * 100.0, 999.0), 1) for c in cpu]
        if lim_mm:
            mem = [round(min(m / lim_mm * 100.0, 999.0), 1) for m in mem]
        gpu_series = metrics.group_gpu_history(pod.get("gpus"))
        return jsonify({
            "cpu": cpu,
            "mem": mem,
            "gpu_util": gpu_series.get("gpu_util", []),
            "gpu_mem": gpu_series.get("gpu_mem", []),
            "samples": snap.get("samples", 0),
        })
    except Exception as e:
        current_app.logger.warning("metrics history for %s failed: %s", name, e)
        return jsonify({"error": "获取指标历史失败"}), 502


# ═══════════════════════════════════════════════════════════════
#  GET /api/pods/<name>/events  — k8s events
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/events", methods=["GET"])
@api_pod("member")
def get_events(name):
    events = lifecycle.group_events(name)
    return jsonify({"events": events})


# ═══════════════════════════════════════════════════════════════
#  Container logs (text + SSE stream)
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/logs", methods=["GET"])
@api_pod("member")
def get_logs(name):
    try:
        tail = int(request.args.get("tail", "300"))
    except (ValueError, TypeError):
        tail = 300
    lg = lifecycle.group_logs(name, tail)
    if lg.get("ok"):
        return Response(lg.get("logs", ""), mimetype="text/plain")
    return jsonify({"error": lg.get("error", "读取失败")}), 500


def _iter_log_process(args, heartbeat=10.0, poll_interval=0.5):
    proc = None
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        fd = proc.stdout.fileno(); dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""; last = time.monotonic()
        while True:
            ready, _, _ = select.select([fd], [], [], poll_interval)
            if ready:
                chunk = os.read(fd, 4096)
                if chunk:
                    pending += dec.decode(chunk); lines = pending.split("\n"); pending = lines.pop()
                    for line in lines: yield "data: " + line.rstrip("\r") + "\n\n"
                    last = time.monotonic()
                else:
                    pending += dec.decode(b"", final=True)
                    if pending: yield "data: " + pending.rstrip("\r") + "\n\n"
                    yield "data: (日志流结束)\n\n"; return
            if time.monotonic()-last >= heartbeat:
                yield ": keepalive\n\n"; last=time.monotonic()
            if proc.poll() is not None: return
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=2)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=2)
            if proc.stdout is not None: proc.stdout.close()


@pods_bp.route("/<name>/logs/stream", methods=["GET"])
@api_pod("member")
def stream_logs(name):
    pod = deploys.resolve_pod(name)
    if not pod:
        return jsonify({"error": "Pod 未运行"}), 404

    def _stream():
        args = ["kubectl", "-n", groups.NS, "logs", "-f", "--tail=100", pod]
        yield from _iter_log_process(args)

    resp = Response(_stream(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ═══════════════════════════════════════════════════════════════
#  App logs (list / read / SSE stream)
# ═══════════════════════════════════════════════════════════════
_APP_LOG_SCRIPT = r"""import json, pathlib, sys
base = pathlib.Path('/home/cloud/logs')
mode = sys.argv[1]
if mode == 'list':
    files = [] if not base.exists() else [
        {'name': path.name, 'size': path.stat().st_size, 'mtime': path.stat().st_mtime,
         'symlink': path.is_symlink(), 'source': str(path)}
        for path in sorted(base.iterdir(), key=lambda item: item.name)
        if path.name.endswith('.log') and path.is_file()]
    print(json.dumps({'files': files}, ensure_ascii=False))
    raise SystemExit(0)
if mode != 'read' or len(sys.argv) != 4:
    print('invalid log request', file=sys.stderr); raise SystemExit(2)
name = sys.argv[2]
try: tail = int(sys.argv[3])
except ValueError:
    print('tail must be an integer', file=sys.stderr); raise SystemExit(2)
if not name or pathlib.PurePosixPath(name).name != name or not name.endswith('.log'):
    print('invalid log filename', file=sys.stderr); raise SystemExit(2)
path = base / name
if not path.is_file():
    print('log file not found', file=sys.stderr); raise SystemExit(3)
from collections import deque
with path.open('r', encoding='utf-8', errors='replace', newline='') as handle:
    lines = deque(handle, maxlen=tail)
sys.stdout.write(''.join(lines))
"""

def _run_app_log_command(name, mode, filename=None, tail=None):
    encoded = base64.b64encode(_APP_LOG_SCRIPT.encode()).decode()
    command = "python3 -c " + shlex.quote("import base64,sys; code=base64.b64decode(sys.argv.pop(1)); exec(compile(code, 'app_logs', 'exec'), {})")
    command += " " + shlex.quote(encoded) + " " + shlex.quote(mode)
    if filename is not None: command += " " + shlex.quote(filename) + " " + shlex.quote(str(tail))
    return deploys._exec(name, command, timeout=15)

@pods_bp.route("/<name>/app-logs", methods=["GET"])
@api_pod("member")
def get_app_logs(name):
    if not deploys.resolve_pod(name): return jsonify({"error": "Pod 未运行"}), 404
    filename = request.args.get("file", "")
    if filename:
        try: tail_n = int(request.args.get("tail", "200"))
        except (ValueError, TypeError): return jsonify({"error": "tail 必须是 1 到 2000 的整数"}), 400
        if not 1 <= tail_n <= 2000: return jsonify({"error": "tail 必须是 1 到 2000 的整数"}), 400
        if ".." in filename or "/" in filename or "\\" in filename or not filename.endswith(".log"):
            return jsonify({"error": "非法文件名"}), 400
        try: rc, out, err = _run_app_log_command(name, "read", filename, tail_n)
        except Exception as exc: return jsonify({"error": str(exc)}), 500
        if rc != 0: return jsonify({"error": (err or out).strip() or "读取日志失败"}), (404 if rc == 3 else 502)
        return Response(out, mimetype="text/plain")
    try: rc, out, err = _run_app_log_command(name, "list")
    except Exception as exc: return jsonify({"error": str(exc)}), 500
    if rc != 0: return jsonify({"error": (err or out).strip() or "列出日志失败"}), 502
    try: return jsonify(json.loads(out))
    except (TypeError, ValueError): return jsonify({"error": "日志列表响应无效"}), 502


@pods_bp.route("/<name>/app-logs/stream", methods=["GET"])
@api_pod("member")
def stream_app_logs(name):
    filename = request.args.get("file", "").strip()
    if not filename or ".." in filename or "/" in filename or not filename.endswith(".log"):
        return jsonify({"error": "非法文件名"}), 400
    pod = deploys.resolve_pod(name)
    if not pod:
        return jsonify({"error": "Pod 未运行"}), 404

    def _stream():
        cmd = f"tail -n 100 -f /home/cloud/logs/{shlex.quote(filename)} 2>/dev/null"
        args = ["kubectl", "-n", groups.NS, "exec", "-i", pod, "--", "su", "-l", "cloud", "-c", cmd]
        yield from _iter_log_process(args)

    resp = Response(_stream(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ═══════════════════════════════════════════════════════════════
#  File browser: list / content / create / delete / save
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/files", methods=["GET"])
@api_pod("member")
def list_files(name):
    path = request.args.get("path", "/home/cloud")
    return jsonify(deploys.browse(name, path))


_TEXT_MAX = 262144  # 文本读取上限:超过即截断并禁止在线保存


def _looks_binary(raw):
    """字节层面判断是否二进制。容忍少量坏字节(混合文件),别把 GBK 文本误判。"""
    sample = raw[:8192]
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    try:
        sample.decode("utf-8")
        return False
    except UnicodeDecodeError:
        text = sample.decode("utf-8", errors="replace")
        return text.count("�") > max(4, len(text) * 0.05)


@pods_bp.route("/<name>/files/content", methods=["GET"])
@api_pod("member")
def get_file_content(name):
    path = request.args.get("path", "")
    if not path:
        return jsonify({"error": "缺少 path"}), 400
    norm = os.path.normpath(path)
    allowed = any(norm == pre.rstrip("/") or norm.startswith(pre)
                  for pre in ("/home/cloud/", "/shared/"))
    if not allowed:
        return jsonify({"error": "仅允许读取 /home/cloud/ 或 /shared/"}), 403
    try:
        rc, out, err = deploys._exec(
            name, f"stat -c %s {shlex.quote(norm)} 2>/dev/null", timeout=10)
        try:
            fsize = int((out or "").strip())
        except (ValueError, AttributeError):
            fsize = -1
        if fsize < 0:
            return jsonify({"error": "文件不存在或不可读"}), 404
        # 二进制安全:经 base64 取回。直接 head 原始字节会被 kubectl exec 的
        # text 模式按 UTF-8 严格解码,遇到图片/PDF 就抛 UnicodeDecodeError。
        rc, out, err = deploys._exec(
            name, f"head -c {_TEXT_MAX} {shlex.quote(norm)} 2>/dev/null | base64 -w0",
            timeout=20)
        try:
            raw = base64.b64decode((out or "").strip() or b"")
        except Exception:
            return jsonify({"error": "读取失败"}), 500
        # 截断标记:前端据此强制只读,防止把截断内容保存回去毁掉文件剩余部分
        truncated = (fsize > _TEXT_MAX) if fsize >= 0 else (len(raw) >= _TEXT_MAX)
        is_binary = _looks_binary(raw)
        # 文本按 UTF-8 尽力解码(坏字节替换),保证接口对任何文件都不 500
        content = raw.decode("utf-8", errors="replace")
        return jsonify({"ok": True, "content": content, "binary": is_binary,
                        "path": norm, "truncated": truncated, "size": fsize})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@pods_bp.route("/<name>/files/create", methods=["POST"])
@api_pod("owner")
def create_file(name):
    b = _body()
    path = b.get("path", "")
    ftype = b.get("type", "file")
    if not path:
        return jsonify({"error": "缺少 path"}), 400
    norm = os.path.normpath(path)
    if not any(norm.startswith(pre) for pre in ("/home/cloud/", "/shared/")):
        return jsonify({"error": "仅允许在 /home/cloud/ 或 /shared/ 下创建"}), 403
    try:
        if ftype == "folder":
            rc, out, err = deploys._exec(name, f"mkdir -p {shlex.quote(norm)}",
                                         timeout=10)
        else:
            rc, out, err = deploys._exec(name, f"touch {shlex.quote(norm)}",
                                         timeout=10)
        if rc != 0:
            return jsonify({"error": (err or out or "创建失败").strip()}), 500
        return jsonify({"ok": True, "path": norm})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@pods_bp.route("/<name>/files", methods=["DELETE"])
@api_pod("owner")
def delete_file(name):
    """Delete a file/dir. ?path=/home/cloud/foo"""
    path = request.args.get("path", "")
    if not path:
        return jsonify({"error": "缺少 path"}), 400
    norm = os.path.normpath(path)
    if norm in ("/home/cloud", "/home/cloud/", "/shared", "/shared/"):
        return jsonify({"error": "不能删除根目录"}), 400
    if not any(norm.startswith(pre) for pre in ("/home/cloud/", "/shared/")):
        return jsonify({"error": "仅允许删除 /home/cloud/ 或 /shared/ 下的文件"}), 403
    try:
        deploys._rm(name, norm)
        return jsonify({"ok": True, "path": norm})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@pods_bp.route("/<name>/files/move", methods=["POST"])
@api_pod("owner")
def move_file(name):
    """Rename/move a file or dir via `mv`(内容完整保留)。
    Body: {path, new_path}"""
    b = _body()
    path = b.get("path", "")
    new_path = b.get("new_path", "")
    if not path or not new_path:
        return jsonify({"error": "缺少 path 或 new_path"}), 400
    norm = os.path.normpath(path)
    new_norm = os.path.normpath(new_path)
    roots = ("/home/cloud/", "/shared/")
    if not any(norm.startswith(p) for p in roots) or \
       not any(new_norm.startswith(p) for p in roots):
        return jsonify({"error": "仅允许在 /home/cloud/ 或 /shared/ 下移动"}), 403
    if norm in ("/home/cloud", "/shared"):
        return jsonify({"error": "不能移动根目录"}), 400
    if new_norm == norm or new_norm.startswith(norm + "/"):
        return jsonify({"error": "不能移动到自身或其子目录"}), 400
    try:
        # mv 对已存在目标会静默覆盖,先探测拒绝,避免误覆盖丢数据
        rc, _, _ = deploys._exec(
            name, f"test -e {shlex.quote(new_norm)}", timeout=10)
        if rc == 0:
            return jsonify({"error": f"目标已存在: {new_norm}"}), 409
        rc, out, err = deploys._exec(
            name, f"mv {shlex.quote(norm)} {shlex.quote(new_norm)}",
            timeout=30)
        if rc != 0:
            return jsonify({"error": (err or out or "移动失败").strip()}), 500
        return jsonify({"ok": True, "path": norm, "new_path": new_norm})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@pods_bp.route("/<name>/files/save", methods=["PUT"])
@api_pod("owner")
def save_file(name):
    b = _body()
    path = b.get("path", "")
    content = b.get("content", "")
    if not path:
        return jsonify({"error": "缺少 path"}), 400
    norm = os.path.normpath(path)
    if not any(norm.startswith(pre) for pre in ("/home/cloud/", "/shared/")):
        return jsonify({"error": "仅允许保存到 /home/cloud/ 或 /shared/"}), 403
    try:
        deploys._write_file(name, norm, content)
        return jsonify({"ok": True, "path": norm})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


_UPLOAD_MAX = 256 * 1024 * 1024  # 单文件上限 256MB,与 download 对称


@pods_bp.route("/<name>/files/upload", methods=["POST"])
@api_pod("owner")
def upload_files(name):
    """上传文件/文件夹到 Pod。

    multipart form: path=目标目录, files=多文件(可重复),
    paths=与 files 顺序对应的相对路径(文件夹上传时带子目录,缺省用文件名)。
    仅允许写入 /home/cloud/ 或 /shared/(与 create/save 同一白名单),
    且要求目标目录真实存在且对 cloud 可写 —— 只在可写的地方才能上传。
    内容经 base64 走 kubectl exec stdin 落盘,二进制安全。"""
    target = request.form.get("path", "")
    norm = os.path.normpath(target or "/home/cloud")
    if not any(norm == pre.rstrip("/") or norm.startswith(pre)
               for pre in ("/home/cloud/", "/shared/")):
        return jsonify({"error": "仅允许上传到 /home/cloud/ 或 /shared/ 下"}), 403
    files = request.files.getlist("files")
    rels = request.form.getlist("paths")
    if not files:
        return jsonify({"error": "没有收到文件"}), 400
    try:
        # 目标目录必须存在且可写,不可写直接拒绝
        rc, _, _ = deploys._exec(
            name, f"test -d {shlex.quote(norm)} && test -w {shlex.quote(norm)}",
            timeout=10)
        if rc != 0:
            return jsonify({"error": f"目录不存在或不可写: {norm}"}), 403
        saved, skipped = [], []
        for i, f in enumerate(files):
            rel = rels[i] if i < len(rels) and rels[i] else (f.filename or "")
            # 清洗相对路径:统一分隔符,去盘符/前导斜杠,拒绝 .. 穿越与空段
            rel = rel.replace("\\", "/")
            parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
            if not parts:
                skipped.append({"name": f.filename or "(未命名)", "reason": "非法文件名"})
                continue
            rel = "/".join(parts)
            data = f.read()
            if len(data) > _UPLOAD_MAX:
                skipped.append({"name": rel, "reason": f"超过 {_UPLOAD_MAX // (1024*1024)}MB 上限"})
                continue
            dest = os.path.join(norm, rel)
            parent = os.path.dirname(dest)
            rc, out, err = deploys._exec(
                name, f"mkdir -p {shlex.quote(parent)}", timeout=15)
            if rc != 0:
                skipped.append({"name": rel, "reason": (err or out or "创建目录失败").strip()})
                continue
            b64 = base64.b64encode(data).decode("ascii")
            rc, out, err = deploys._exec(
                name, f"base64 -d > {shlex.quote(dest)}",
                input_text=b64, timeout=300)
            if rc != 0:
                skipped.append({"name": rel, "reason": (err or out or "写入失败").strip()})
                continue
            saved.append(dest)
        return jsonify({"ok": True, "path": norm, "saved": saved, "skipped": skipped})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════
#  Preview: raw file bytes + pod-local port proxy
# ═══════════════════════════════════════════════════════════════
_RAW_MAX = 32 * 1024 * 1024  # 预览文件上限 32MB(超大 pdf/视频请下载后看)

_MIME_BY_EXT = {
    # 图片
    "pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "svg": "image/svg+xml", "bmp": "image/bmp", "ico": "image/x-icon",
    "avif": "image/avif", "tif": "image/tiff", "tiff": "image/tiff",
    # 音视频
    "mp4": "video/mp4", "webm": "video/webm", "ogv": "video/ogg",
    "mov": "video/quicktime", "m4v": "video/x-m4v", "mkv": "video/x-matroska",
    "avi": "video/x-msvideo",
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg",
    "oga": "audio/ogg", "opus": "audio/ogg", "flac": "audio/flac",
    "m4a": "audio/mp4", "aac": "audio/aac", "weba": "audio/webm",
    # 文本 / 代码
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
    "txt": "text/plain; charset=utf-8", "md": "text/markdown; charset=utf-8",
    "markdown": "text/markdown; charset=utf-8",
    "css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8",
    "mjs": "text/javascript; charset=utf-8", "cjs": "text/javascript; charset=utf-8",
    "jsx": "text/javascript; charset=utf-8", "ts": "text/plain; charset=utf-8",
    "tsx": "text/plain; charset=utf-8", "json": "application/json; charset=utf-8",
    "xml": "application/xml; charset=utf-8", "yaml": "text/plain; charset=utf-8",
    "yml": "text/plain; charset=utf-8", "toml": "text/plain; charset=utf-8",
    "ini": "text/plain; charset=utf-8", "conf": "text/plain; charset=utf-8",
    "csv": "text/csv; charset=utf-8", "sh": "text/plain; charset=utf-8",
    "py": "text/plain; charset=utf-8", "go": "text/plain; charset=utf-8",
    "rs": "text/plain; charset=utf-8", "java": "text/plain; charset=utf-8",
    "c": "text/plain; charset=utf-8", "h": "text/plain; charset=utf-8",
    "cpp": "text/plain; charset=utf-8", "log": "text/plain; charset=utf-8",
}


def _pod_runtime_name(name):
    """Resolve the running pod object name for a group (None if not found)."""
    r = groups.kubectl("get", "pod", "-l", f"app=group-{name}",
                       "-o", "jsonpath={.items[0].metadata.name}", check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return r.stdout.strip()


@pods_bp.route("/<name>/files/raw", methods=["GET"])
@api_pod("member")
def get_file_raw(name):
    """原始字节预览:pdf/图片/HTML 等由浏览器原生渲染,IDE 预览面板用。

    与 files/content 同一套路径白名单(/home/cloud/ 与 /shared/),经
    kubectl exec base64 取回,上限 _RAW_MAX。"""
    path = request.args.get("path", "")
    if not path:
        return jsonify({"error": "缺少 path"}), 400
    norm = os.path.normpath(path)
    if not any(norm == pre.rstrip("/") or norm.startswith(pre)
               for pre in ("/home/cloud/", "/shared/")):
        return jsonify({"error": "仅允许读取 /home/cloud/ 或 /shared/"}), 403
    ext = norm.rsplit(".", 1)[-1].lower() if "." in os.path.basename(norm) else ""
    mime = _MIME_BY_EXT.get(ext, "application/octet-stream")
    try:
        # 先 stat 拿大小:超限直接拒绝,不把几十 MB 的 base64 拉回控制面
        rc, out, err = deploys._exec(
            name, f"stat -c %s {shlex.quote(norm)} 2>/dev/null", timeout=10)
        if rc != 0 or not out.strip():
            return jsonify({"error": "文件不存在或不可读"}), 404
        if int(out.strip()) > _RAW_MAX:
            return jsonify({"error": f"文件超过 {_RAW_MAX // (1024*1024)}MB,不支持在线预览"}), 413
        rc, out, err = deploys._exec(
            name, f"base64 -w0 {shlex.quote(norm)} 2>/dev/null", timeout=60)
        if rc != 0 or not out.strip():
            return jsonify({"error": (err or "读取失败").strip()}), 500
        data = base64.b64decode(out.strip())
        # mimetype 参数带 "; charset=..." 时 Flask 会再追加一个 charset,
        # 重复了 —— 拆开:基础类型给 mimetype,完整串直接写 header
        resp = Response(data, mimetype=mime.split(";")[0].strip())
        if ";" in mime:
            resp.headers["Content-Type"] = mime
        # 同源 iframe/img 直接用;下载时给个像样的文件名
        from urllib.parse import quote as _uquote
        resp.headers["Content-Disposition"] = \
            f"inline; filename*=UTF-8''{_uquote(os.path.basename(norm))}"
        # 内容随文件变化:预览刷新即生效,不吃浏览器缓存
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@pods_bp.route("/<name>/files/download", methods=["GET"])
@api_pod("member")
def download_file(name):
    """下载:单文件原样返回;目录打成 tar.gz 返回(attachment)。

    与 files/raw 同一套路径白名单,同样经 kubectl exec base64 取回 ——
    控制面要先把整个 payload 读进内存,所以设了硬上限:
    单文件 256MB;目录按未压缩大小 du 预检 1GB(压缩后实际更小)。
    超限请走 MinIO(§5)或 rsync,别用浏览器拖。"""
    path = request.args.get("path", "")
    if not path:
        return jsonify({"error": "缺少 path"}), 400
    norm = os.path.normpath(path)
    if norm in ("/home/cloud", "/home/cloud/", "/shared", "/shared/"):
        return jsonify({"error": "不能下载整个根目录,请进入子目录"}), 400
    if not any(norm == pre.rstrip("/") or norm.startswith(pre)
               for pre in ("/home/cloud/", "/shared/")):
        return jsonify({"error": "仅允许下载 /home/cloud/ 或 /shared/ 下的内容"}), 403
    from urllib.parse import quote as _uquote
    try:
        # 判断类型 + 预检大小
        rc, out, err = deploys._exec(
            name,
            f"if [ -d {shlex.quote(norm)} ]; then echo dir; du -sk {shlex.quote(norm)}; "
            f"elif [ -f {shlex.quote(norm)} ]; then echo file; stat -c %s {shlex.quote(norm)}; "
            f"else echo missing; fi", timeout=15)
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        if not lines or lines[0] == "missing":
            return jsonify({"error": "路径不存在或不可读"}), 404
        is_dir = lines[0] == "dir"
        if is_dir:
            try:
                size_k = int(lines[1].split()[0]) if len(lines) > 1 else 0
            except (ValueError, IndexError):
                size_k = 0
            if size_k > 1024 * 1024:  # 1GB 未压缩
                return jsonify({"error": "目录超过 1GB,不支持打包下载,请用 MinIO 归档"}), 413
            parent = os.path.dirname(norm) or "/"
            base = os.path.basename(norm)
            fname = f"{base}.tar.gz"
            cmd = (f"tar czf - -C {shlex.quote(parent)} {shlex.quote(base)} "
                   "2>/dev/null | base64 -w0")
            timeout = 300
        else:
            try:
                fsize = int(lines[1]) if len(lines) > 1 else 0
            except (ValueError, IndexError):
                fsize = 0
            if fsize > 256 * 1024 * 1024:
                return jsonify({"error": "文件超过 256MB,不支持浏览器下载,请用 MinIO"}), 413
            fname = os.path.basename(norm)
            cmd = f"base64 -w0 {shlex.quote(norm)} 2>/dev/null"
            timeout = 120
        rc, out, err = deploys._exec(name, cmd, timeout=timeout)
        if rc != 0 or not out.strip():
            return jsonify({"error": (err or "读取失败").strip()}), 500
        data = base64.b64decode(out.strip())
        resp = Response(data, mimetype="application/octet-stream")
        resp.headers["Content-Disposition"] = \
            f"attachment; filename*=UTF-8''{_uquote(fname)}"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@pods_bp.route("/<name>/proxy/<int:port>/", defaults={"path": ""})
@pods_bp.route("/<name>/proxy/<int:port>/<path:path>")
@api_pod("member")
def proxy_pod_port(name, port, path):
    """Pod 本地端口只读代理(IDE 内置浏览器用):GET http://<podIP>:<port>/<path>。

    只允许 member 及以上访问、只做 GET/HEAD、只打到该 pod 自己的 IP ——
    不会成为任意内网跳板。响应体上限 16MB,超限截断(网页预览够用)。"""
    if not (1 <= port <= 65535):
        return jsonify({"error": "端口非法"}), 400
    if groups.pod_status(name) != "Running":
        return jsonify({"error": "Pod 未运行"}), 400
    pod = _pod_runtime_name(name)
    if not pod:
        return jsonify({"error": "找不到 Pod"}), 404
    r = groups.kubectl("get", "pod", pod, "-o",
                       "jsonpath={.status.podIP}", check=False)
    ip = r.stdout.strip() if r.returncode == 0 else ""
    if not ip:
        return jsonify({"error": "无法获取 Pod IP"}), 500
    import urllib.request
    import urllib.error
    qs = request.query_string.decode("latin-1", errors="replace")
    url = f"http://{ip}:{port}/{path}" + (f"?{qs}" if qs else "")
    try:
        req = urllib.request.Request(url, method=request.method)
        # 透传常规浏览器头,后端按 Accept/User-Agent 产出的页面更接近真实
        for h in ("Accept", "Accept-Language", "User-Agent"):
            v = request.headers.get(h)
            if v:
                req.add_header(h, v)
        with urllib.request.urlopen(req, timeout=20) as upstream:
            body = upstream.read(16 * 1024 * 1024 + 1)
            ctype = upstream.headers.get("Content-Type", "application/octet-stream")
            status = upstream.status
        if len(body) > 16 * 1024 * 1024:
            return jsonify({"error": "响应超过 16MB,已中止"}), 502
        resp = Response(body, status=status, mimetype=ctype.split(";")[0].strip() or None)
        if ";" in ctype:
            resp.headers["Content-Type"] = ctype  # 保留 charset
        resp.headers["Cache-Control"] = "no-cache"
        # X-Frame-Options 同源放行,内置浏览器是同源 iframe
        resp.headers.pop("X-Frame-Options", None)
        return resp
    except urllib.error.HTTPError as e:
        # 4xx/5xx 也要把上游内容带回去(iframe 里能看到应用自己的报错页)
        try:
            body = e.read(4 * 1024 * 1024)
        except Exception:
            body = b""
        return Response(body, status=e.code,
                        mimetype=(e.headers.get("Content-Type") or "text/plain").split(";")[0])
    except Exception as e:
        return jsonify({"error": f"连接 pod 端口失败: {e}"}), 502


# ═══════════════════════════════════════════════════════════════
#  POST /api/pods/<name>/apply-template  — quickstart template
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/apply-template", methods=["POST"])
@api_pod("member")
def apply_template(name):
    b = _body()
    tpl_id = b.get("template", "")
    tpl = _TEMPLATES.get(tpl_id)
    if not tpl:
        return jsonify({"error": "未知模板: " + tpl_id}), 400
    if groups.pod_status(name) != "Running":
        return jsonify({"error": "Pod 未运行"}), 400
    if tpl.get("needs_gpu") and not deploys.pod_supports_gpu(name):
        # 无卡 Pod 跑 vLLM 只会反复 OOM/报 CUDA 不可用。
        return jsonify({"error": "该模板需要 GPU，但本 Pod 未分配显卡"}), 400

    tpl_name = tpl["name"]
    # Re-run if deploy already exists
    existing = [d for d in deploys.list_for(name) if d.get("name") == tpl_name]
    if existing:
        ok, msg = deploys.run_bounded(name, existing[0])
        return jsonify({"ok": ok, "msg": msg or "已重新部署",
                        "deploy_id": existing[0]["id"]})

    # Write template files into the pod
    try:
        deploys._exec(name, f"mkdir -p /home/cloud/{tpl_name}", timeout=10)
        for fname, content in tpl["files"].items():
            deploys._write_file(name, f"/home/cloud/{tpl_name}/{fname}", content)
        if "deploy.sh" in tpl["files"]:
            deploys._exec(name, f"chmod +x /home/cloud/{tpl_name}/deploy.sh",
                          timeout=10)
    except Exception as e:
        return jsonify({"error": f"写文件失败: {e}"}), 500

    # Create local-script deploy and auto-run
    try:
        spec = {
            "name": tpl_name,
            "source": "local",
            "script": f"/home/cloud/{tpl_name}/deploy.sh",
            "repo": "", "branch": "", "subdir": "", "token": "",
            "mode": "service", "kind": "serve", "gpu": "", "vram": "",
            "auto_deploy": False, "health": "/health", "health_timeout": 60,
        }
        dep = deploys.add(name, spec)
        ok, msg = deploys.run_bounded(name, dep)
        audit.record("api_template_apply",
                     detail=f"{name}/{tpl_name} ok={ok}", actor=_actor())
        return jsonify({"ok": ok, "msg": msg, "deploy_id": dep["id"]})
    except Exception as e:
        return jsonify({"error": f"创建部署失败: {e}"}), 500


# ═══════════════════════════════════════════════════════════════
#  Credentials: list / apply / revoke
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/credentials", methods=["GET"])
@api_pod("member")
def list_credentials(name):
    _gn = name.lower()
    grp_db = [_db_cred_card(c) for c in db_mod.list_creds()
              if (c.get("label") or "").lower() == _gn]
    grp_mk = [_minio_cred_card(k) for k in minio_mod.list_keys()
              if (k.get("label") or "").lower() == _gn]
    return jsonify({"databases": grp_db, "minio": grp_mk})


@pods_bp.route("/<name>/credentials/apply", methods=["POST"])
@api_pod("owner")
def apply_credential(name):
    b = _body()
    service = (b.get("service") or "").strip()
    if service not in _SVC_LABELS:
        return jsonify({"error": "未知服务"}), 400
    _gn = name.lower()
    try:
        if service == "minio":
            if any((k.get("label") or "").lower() == _gn
                   for k in minio_mod.list_keys()):
                return jsonify({"error": "本组已有 MinIO 密钥(每种最多一个),请先撤销"}), 400
            bucket = (b.get("bucket") or "").strip() or name
            perm = (b.get("perm") or "readwrite").strip()
            try:
                minio_mod.make_bucket(bucket)
            except Exception:
                pass  # bucket already exists
            minio_mod.add_key(name, bucket, perm)
            audit.record("api_pod_cred_apply",
                         detail=f"minio {name} bucket={bucket} perm={perm}",
                         actor=_actor())
            return jsonify({"ok": True, "service": "minio", "bucket": bucket})
        else:
            if any((c.get("label") or "").lower() == _gn and c.get("service") == service
                   for c in db_mod.list_creds()):
                return jsonify({"error": f"本组已有 {_SVC_LABELS[service]} 凭证(每种最多一个),请先撤销"}), 400
            db_mod.add_cred(service, name)
            audit.record("api_pod_cred_apply",
                         detail=f"{service} {name}", actor=_actor())
            return jsonify({"ok": True, "service": service})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/credentials/<kid>", methods=["DELETE"])
@api_pod("owner")
def revoke_credential(name, kid):
    """Revoke a credential. ?kind=db|minio"""
    kind = request.args.get("kind", "db").strip()
    _gn = name.lower()
    try:
        if kind == "minio":
            rec = next((k for k in minio_mod.list_keys() if k.get("id") == kid), None)
            if not rec or (rec.get("label") or "").lower() != _gn:
                return jsonify({"error": "密钥不存在或不属于本组"}), 404
            minio_mod.remove_key(kid)
            audit.record("api_pod_cred_revoke",
                         detail=f"minio {kid}", actor=_actor())
        else:
            rec = next((c for c in db_mod.list_creds() if c.get("id") == kid), None)
            if not rec or (rec.get("label") or "").lower() != _gn:
                return jsonify({"error": "凭证不存在或不属于本组"}), 404
            db_mod.remove_cred(kid)
            audit.record("api_pod_cred_revoke",
                         detail=f"{rec.get('service')} {kid}", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  Environment variables: list / set / delete
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/env", methods=["GET"])
@api_pod("member")
def list_env(name):
    pod = g.api_pod
    return jsonify({"env": pod.get("env", {})})


# ═══════════════════════════════════════════════════════════════
#  Internal (cluster-only) service ports
#  Declared on the group's Service with no nodePort, so only Pods inside the
#  cluster can reach them. Editing does NOT restart the Pod.
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/internal-ports", methods=["GET"])
@api_pod("member")
def list_internal_ports(name):
    pod = g.api_pod
    return jsonify({"ports": groups.normalize_internal_ports(pod)})


@pods_bp.route("/<name>/internal-ports", methods=["POST"])
@api_pod("owner")
def set_internal_ports(name):
    b = _body()
    ports = b.get("ports")
    if ports is None:
        return jsonify({"error": "缺少 ports"}), 400
    if isinstance(ports, str):
        ports = [x for x in ports.replace(",", " ").split() if x.strip()]
    try:
        clean = groups.set_internal_ports(name, ports)
        audit.record("api_internal_ports_set",
                     detail=f"{name} ports={','.join(map(str, clean))}",
                     actor=_actor())
        return jsonify({"ok": True, "ports": clean})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/env", methods=["POST"])
@api_pod("owner")
def set_env(name):
    b = _body()
    key = b.get("key", "")
    value = b.get("value", "")
    if not key:
        return jsonify({"error": "缺少 key"}), 400
    try:
        groups.set_env(name, key, value)
        audit.record("api_env_set", detail=f"{name} {key}=***", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/env/<key>", methods=["DELETE"])
@api_pod("owner")
def delete_env(name, key):
    try:
        groups.delete_env(name, key)
        audit.record("api_env_delete", detail=f"{name} {key}", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  Members: list / invite / approve / remove
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/members/candidates", methods=["GET"])
@api_pod("owner")
def member_candidates(name):
    """Owner-only username discovery for invitations or promotions."""
    prefix = request.args.get("q", "").strip()
    if len(prefix) > 64:
        return jsonify({"error": "搜索词最多 64 个字符"}), 400
    mode = request.args.get("mode", "invite")
    if mode not in {"invite", "owner"}:
        return jsonify({"error": "invalid mode"}), 400
    if not prefix:
        return jsonify({"items": []})
    try:
        limit = min(max(int(request.args.get("limit", 10)), 1), 20)
    except (TypeError, ValueError):
        limit = 10
    pod = g.api_pod
    excluded = set(pod.get("owners", []))
    if mode == "invite":
        excluded.update(pod.get("members", []))
        excluded.update(p.get("username", "") for p in pod.get("pending", []) if isinstance(p, dict))
    return jsonify({"items": users.search_users_prefix(prefix, limit=limit, excluded=excluded)})


@pods_bp.route("/<name>/members", methods=["GET"])
@api_pod("member")
def list_members(name):
    pod = g.api_pod
    owners = pod.get("owners", [])
    members = pod.get("members", [])
    pending = pod.get("pending", [])
    pend_users = [p.get("username", "") for p in pending if isinstance(p, dict)]
    labels = users.user_labels(list(owners) + list(members) + pend_users)
    return jsonify({
        "owners": owners,
        "members": members,
        "pending": pending,
        # username -> "昵称(sse_1158)" for every principal above
        "labels": labels,
    })


@pods_bp.route("/<name>/members/invite", methods=["POST"])
@api_pod("owner")
def invite_member(name):
    b = _body()
    username = b.get("username", "")
    if not username:
        return jsonify({"error": "缺少 username"}), 400
    try:
        groups.invite_member(name, username)
        audit.record("api_member_invite",
                     detail=f"{name} {username}", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/members/approve", methods=["POST"])
@api_pod("owner")
def approve_member(name):
    b = _body()
    username = (b.get("username", "") or "").strip()
    approved = b.get("approved", False)
    if not username:
        return jsonify({"error": "缺少 username"}), 400
    try:
        groups.approve_pending(name, username, approved)
        audit.record("api_member_approve",
                     detail=f"{name} {username} approved={approved}",
                     actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/members/<username>", methods=["DELETE"])
@api_pod("owner")
def remove_member(name, username):
    try:
        groups.remove_member(name, username)
        audit.record("api_member_remove",
                     detail=f"{name} {username}", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  Owners: add / remove
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/owners/add", methods=["POST"])
@api_pod("owner")
def add_owner(name):
    b = _body()
    username = b.get("username", "")
    if not username:
        return jsonify({"error": "缺少 username"}), 400
    try:
        groups.add_owner(name, username)
        audit.record("api_owner_add",
                     detail=f"{name} {username}", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@pods_bp.route("/<name>/owners/<username>", methods=["DELETE"])
@api_pod("owner")
def remove_owner(name, username):
    try:
        groups.remove_owner(name, username)
        audit.record("api_owner_remove",
                     detail=f"{name} {username}", actor=_actor())
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ═══════════════════════════════════════════════════════════════
#  Deploys: list / add / delete / run / stop / status / logs / stream / browse
# ═══════════════════════════════════════════════════════════════
@pods_bp.route("/<name>/deploys", methods=["GET"])
@api_pod("member")
def list_deploys(name):
    out = []
    for d in deploys.list_for(name):
        st = deploys.status(name, d["id"])
        out.append({
            "id": d["id"], "name": d.get("name"), "repo": d.get("repo"),
            "branch": d.get("branch", ""), "kind": d.get("kind", "serve"),
            "source": d.get("source", "repo"), "script": d.get("script", ""),
            "subdir": d.get("subdir", ""), "mode": d.get("mode", "service"),
            "gpu": d.get("gpu", ""), "vram": d.get("vram", ""),
            "health": d.get("health", ""), "health_timeout": d.get("health_timeout", ""),
            "state": st.get("state"), "auto_deploy": d.get("auto_deploy", False),
            "last_ref": (d.get("last_ref") or "")[:12],
            "has_token": bool(d.get("token")),
            "has_webhook_secret": bool(d.get("webhook_secret")),
            "contract": contract.contract_for(name, d),
        })
    # Whether this Pod owns cards at all: without them the UI hides the
    # inference/training class and the GPU pin (both are no-ops on a CPU pod).
    return jsonify({"deploys": out,
                    "gpu_capable": deploys.pod_supports_gpu(name),
                    "gpus": deploys.group_gpu_ids(name)})


@pods_bp.route("/<name>/deploys/<did>", methods=["PATCH", "PUT"])
@api_pod("owner")
def update_deploy(name, did):
    """Edit an existing deploy.  Editable: repo, branch, subdir, token, mode,
    kind, gpu, vram, health, health_timeout, auto_deploy, plus the train
    flexibility contract (kind/defer_ok/preempt_ok/deadline/deadline_kind/
    est_duration_s).  Only keys present in the body are changed."""
    b = _body()
    dep = deploys.get(name, did)
    if not dep:
        return jsonify({"error": "部署不存在"}), 404
    fields, err = _deploy_edit_fields(dep, b)
    if err:
        return err
    if not fields:
        return jsonify({"error": "没有可更新的字段"}), 400
    normalized = deploys.gpu_fields_normalized(name, fields)
    deploys.update(name, did, **fields)
    # Enabling auto_deploy on a deploy with no secret yet → mint one.
    if fields.get("auto_deploy") and not (dep.get("webhook_secret") or ""):
        deploys.rotate_webhook_secret(name, did)
    audit.record("api_deploy_update",
                 detail=f"{name}/{dep.get('name')} id={did}", actor=_actor())
    return jsonify({"ok": True,
                    "contract": contract.contract_for(name, deploys.get(name, did)),
                    "gpu_capable": deploys.pod_supports_gpu(name),
                    "gpu_normalized": normalized})


@pods_bp.route("/<name>/defer-queue", methods=["GET"])
@api_pod("member")
def defer_queue_view(name):
    """Read-only view of the P1-c defer queue scoped to this pod's group."""
    try:
        import defer_queue
        snap = defer_queue.snapshot()
    except Exception:
        return jsonify({"error": "延迟队列不可用"}), 503
    items = [it for it in snap.get("pending", []) if it.get("group") == name]
    free = None
    try:
        import forecast
        free = forecast.free_mib(name)
    except Exception:
        pass
    return jsonify({"counters": snap.get("counters", {}), "items": items,
                    "free_mib": free, "generated_ts": snap.get("generated_ts")})


@pods_bp.route("/<name>/deploys/probe", methods=["POST"])
@api_pod("owner")
def probe_deploy_repo(name):
    """Pre-flight check for the deploy form: is the repo reachable, is the
    token valid, does the branch exist.  Returns the remote branch list so
    the UI can offer a picker instead of free-text."""
    b = _body()
    r = deploys.probe_repo(name, (b.get("repo") or "").strip(),
                           (b.get("token") or "").strip(),
                           (b.get("branch") or "").strip())
    return jsonify(r)


@pods_bp.route("/<name>/deploys", methods=["POST"])
@api_pod("owner")
def add_deploy(name):
    b = _body()
    source = (b.get("source") or "repo").strip()
    repo = (b.get("repo") or "").strip()
    script = (b.get("script") or "").strip()
    nm = (b.get("name") or "").strip()

    if source == "local":
        ok, err = deploys.validate_script(script)
        if not ok:
            return jsonify({"error": err}), 400
        if not nm:
            return jsonify({"error": "本地部署需填写名称"}), 400
        repo = ""
    else:
        ok, err = deploys.validate_repo(repo)
        if not ok:
            return jsonify({"error": err}), 400
        if not nm:
            from urllib.parse import urlparse
            path = urlparse(repo).path.rstrip("/")
            nm = path.rsplit("/", 1)[-1].replace(".git", "") or "deploy"

    spec = {
        "name": nm, "source": source, "script": script, "repo": repo,
        "branch": (b.get("branch") or "").strip() if source != "local" else "",
        "subdir": (b.get("subdir") or "").strip() if source != "local" else "",
        "token": (b.get("token") or "").strip() if source != "local" else "",
        "mode": (b.get("mode") or "service").strip(),
        "kind": (b.get("kind") or "serve").strip(),
        "gpu": (b.get("gpu") or "").strip(),
        "vram": (b.get("vram") or "").strip(),
        "auto_deploy": bool(b.get("auto_deploy", False)) and source != "local",
        "health": (b.get("health") or "").strip(),
        "health_timeout": _parse_health_timeout(b.get("health_timeout", "60")),
    }
    spec["env"] = _contract_env(b, spec["kind"])
    # CPU pod: the store neutralises kind/gpu/vram/contract — tell the caller so
    # the UI can explain why its 推理/训练 or 绑卡 choice didn't stick.
    normalized = deploys.gpu_fields_normalized(name, spec)
    d = deploys.add(name, spec)
    audit.record("api_deploy_add",
                 detail=f"{name}/{d['name']} id={d['id']}", actor=_actor())
    return jsonify({"ok": True, "id": d["id"], "name": d["name"],
                    "gpu_capable": deploys.pod_supports_gpu(name),
                    "gpu_normalized": normalized}), 201


@pods_bp.route("/<name>/deploys", methods=["DELETE"])
@api_pod("owner")
def delete_deploy(name):
    """Delete a deploy. ?id=<deploy_id>"""
    did = request.args.get("id", "")
    if not did:
        return jsonify({"error": "缺少 id 参数"}), 400
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    deploys.delete(name, d)
    audit.record("api_deploy_delete", detail=f"{name}/{did}", actor=_actor())
    return jsonify({"ok": True})


@pods_bp.route("/<name>/deploys/<did>/run", methods=["POST"])
@api_pod("owner")
def run_deploy(name, did):
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    ok, msg = deploys.run_bounded(name, d)
    audit.record("api_deploy_run",
                 detail=f"{name}/{did} ok={ok}", actor=_actor())
    return jsonify({"ok": ok, "msg": msg})


@pods_bp.route("/<name>/deploys/<did>/stop", methods=["POST"])
@api_pod("owner")
def stop_deploy(name, did):
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    deploys.stop(name, d)
    audit.record("api_deploy_stop", detail=f"{name}/{did}", actor=_actor())
    return jsonify({"ok": True})


@pods_bp.route("/<name>/deploys/<did>/webhook", methods=["GET"])
@api_pod("owner")
def get_deploy_webhook(name, did):
    """Per-deploy webhook config: callback URL + this deploy's own secret.

    Only the per-deploy secret is returned here — never the platform-wide one.
    """
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    src = deploys.webhook_source_for_repo(d.get("repo"))
    url = f"{request.host_url.rstrip('/')}/deploy/webhook"
    if src:
        url += f"?source={src}"
    return jsonify({
        "auto_deploy": bool(d.get("auto_deploy")),
        "source": src, "repo": d.get("repo") or "", "branch": d.get("branch") or "",
        "url": url, "secret": d.get("webhook_secret") or "",
    })


@pods_bp.route("/<name>/deploys/<did>/webhook/rotate", methods=["POST"])
@api_pod("owner")
def rotate_deploy_webhook(name, did):
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    secret = deploys.rotate_webhook_secret(name, did)
    audit.record("api_deploy_webhook_rotate", detail=f"{name}/{did}", actor=_actor())
    return jsonify({"ok": True, "secret": secret})


@pods_bp.route("/<name>/deploys/<did>/status", methods=["GET"])
@api_pod("member")
def get_deploy_status(name, did):
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    st = deploys.status(name, did)
    st.update(name=d.get("name"), auto_deploy=d.get("auto_deploy", False),
              last_ref=(d.get("last_ref") or "")[:12])
    return jsonify(st)


@pods_bp.route("/<name>/deploys/<did>/logs", methods=["GET"])
@api_pod("member")
def get_deploy_logs(name, did):
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404
    try:
        lines = int(request.args.get("lines", "200"))
    except (ValueError, TypeError):
        lines = 200
    return jsonify({"logs": deploys.logs(name, d, lines=lines)})


@pods_bp.route("/<name>/deploys/<did>/logs/stream", methods=["GET"])
@api_pod("member")
def stream_deploy_logs(name, did):
    d = deploys.get(name, did)
    if not d:
        return jsonify({"error": "部署不存在"}), 404

    def _stream():
        for chunk in deploys.stream_logs(name, d):
            yield chunk

    return Response(_stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


@pods_bp.route("/<name>/deploys/browse", methods=["GET"])
@api_pod("member")
def browse_deploy_files(name):
    """File browser for deploy script picker. ?path=..."""
    path = request.args.get("path", "/home/cloud")
    return jsonify(deploys.browse(name, path))


# ── project profile (maintained by podwatch) ───────────────────
@pods_bp.route("/<name>/profile", methods=["GET"])
@api_pod("member")
def get_pod_profile(name):
    """Return the podwatch-maintained project profile + recent changes."""
    try:
        import podwatch
        prof = podwatch.get_profile(name)
    except Exception:
        prof = None
    return jsonify({"profile": prof, "changes": (prof or {}).get("changes", [])})


@pods_bp.route("/<name>/profile/scan", methods=["POST"])
@api_pod("member")
def scan_pod_profile(name):
    """Force an immediate scan of this pod's home (synchronous)."""
    try:
        import podwatch
        result = podwatch.scan_one(name, force=True)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if result is None:
        return jsonify({"error": "该 Pod 没有可扫描的持久目录"}), 404
    try:
        import podwatch
        prof = podwatch.get_profile(name)
    except Exception:
        prof = None
    return jsonify({"result": result, "profile": prof})
