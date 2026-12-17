#!/usr/bin/env python3
"""Shared database service: MySQL + Redis + Qdrant + PostgreSQL (configured infra namespace).

One instance of each, shared across groups. Per-group credentials:
  - mysql : a dedicated database + user (password) scoped to that db only.  (real isolation)
  - redis : an ACL user (password) restricted to a key prefix `<prefix>:*`.   (real isolation)
  - qdrant: the shared api key + a collection-name prefix convention.          (convention only)
  - postgres: a dedicated database + role (password) owned by that role.     (real isolation)

Pods reach the configured service endpoints (see siteconf):
  mysql / redis / qdrant / postgres on <service>.<infra-ns>.svc.cluster.local.

Root creds in <platform root>/db.conf (root 600). Issued per-group creds
in <platform root>/db_creds.json (root 600).
"""
import json
import os
import secrets
import subprocess
import time

import audit

import siteconf

NS = siteconf.INFRA_NS
CONF_FILE = siteconf.path("db.conf")
CREDS_FILE = siteconf.path("db_creds.json")

DATA_ROOT = siteconf.DB_DATA_ROOT
# 数据 hostPath 在 infra 节点本机,必须钉住防止调度走(与 clickhouse/minio 同款)
INFRA_NODE = getattr(siteconf, "INFRA_NODE", "")


def _svc_name(value, fallback):
    if isinstance(value, str) and value.strip():
        return value.strip().split(".", 1)[0] or fallback
    return fallback


MYSQL_SVC = _svc_name(getattr(siteconf, "MYSQL_SERVICE", ""), "mysql")
REDIS_SVC = _svc_name(getattr(siteconf, "REDIS_SERVICE", ""), "redis")
QDRANT_SVC = _svc_name(getattr(siteconf, "QDRANT_SERVICE", ""), "qdrant")
POSTGRES_SVC = _svc_name(getattr(siteconf, "POSTGRES_SERVICE", ""), "postgres")
MYSQL_IMAGE = "mysql:8.0"
REDIS_IMAGE = "redis:7-alpine"
QDRANT_IMAGE = "qdrant/qdrant:latest"
POSTGRES_IMAGE = "postgres:16"

SERVICES = ("mysql", "redis", "qdrant", "postgres")


def _kubectl(*args, check=False, timeout=60):
    cmd = ["kubectl", "-n", NS] + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {r.stderr.strip()}")
    return r


# --- root creds (prefer env vars, fallback to db.conf) ---
def conf():
    c = {}
    if os.environ.get("MYSQL_ROOT_PASSWORD"):
        c["mysql_root_password"] = os.environ["MYSQL_ROOT_PASSWORD"]
    if os.environ.get("REDIS_PASSWORD"):
        c["redis_password"] = os.environ["REDIS_PASSWORD"]
    if os.environ.get("QDRANT_API_KEY"):
        c["qdrant_api_key"] = os.environ["QDRANT_API_KEY"]
    if os.environ.get("POSTGRES_PASSWORD"):
        c["postgres_password"] = os.environ["POSTGRES_PASSWORD"]
    # fill gaps from file
    try:
        with open(CONF_FILE) as f:
            fc = json.load(f)
        for k in ("mysql_root_password", "redis_password", "qdrant_api_key", "postgres_password"):
            c.setdefault(k, fc.get(k))
    except Exception:
        pass
    return c or None


def _ensure_conf():
    c = conf()
    keys = ("mysql_root_password", "redis_password", "qdrant_api_key", "postgres_password")
    if c and all(c.get(k) for k in keys):
        return c
    # never rotate existing creds: keep whatever is on file, fill only gaps
    fc = {}
    try:
        with open(CONF_FILE) as f:
            fc = json.load(f)
    except Exception:
        pass
    c = {
        "mysql_root_password": fc.get("mysql_root_password") or secrets.token_urlsafe(18),
        "redis_password": fc.get("redis_password") or secrets.token_urlsafe(18),
        "qdrant_api_key": fc.get("qdrant_api_key") or secrets.token_urlsafe(24),
        "postgres_password": fc.get("postgres_password") or secrets.token_urlsafe(18),
    }
    import tempfile
    os.makedirs(os.path.dirname(CONF_FILE) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".db-conf-", suffix=".tmp",
                               dir=os.path.dirname(CONF_FILE) or ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(c, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONF_FILE)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return c


# --- manifest ---
def manifest(creds):
    mrp = creds["mysql_root_password"]
    rp = creds["redis_password"]
    qk = creds["qdrant_api_key"]
    pp = creds["postgres_password"]
    return f"""apiVersion: v1
kind: Namespace
metadata:
  name: {NS}
---
apiVersion: v1
kind: Secret
metadata:
  name: db-creds
  namespace: {NS}
type: Opaque
stringData:
  MYSQL_ROOT_PASSWORD: "{mrp}"
  REDIS_PASSWORD: "{rp}"
  QDRANT_API_KEY: "{qk}"
  POSTGRES_PASSWORD: "{pp}"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {MYSQL_SVC}
  namespace: {NS}
  labels:
    app: {MYSQL_SVC}
spec:
  replicas: 1
  strategy:
    type: Recreate          # hostPath data dir is single-writer
  selector:
    matchLabels:
      app: {MYSQL_SVC}
  template:
    metadata:
      labels:
        app: {MYSQL_SVC}
    spec:
      nodeSelector:
        kubernetes.io/hostname: {INFRA_NODE}
      containers:
      - name: mysql
        image: {MYSQL_IMAGE}
        imagePullPolicy: IfNotPresent
        env:
        - name: MYSQL_ROOT_PASSWORD
          valueFrom:
            secretKeyRef:
              name: db-creds
              key: MYSQL_ROOT_PASSWORD
        resources:
          requests:
            memory: "512Mi"
          limits:
            memory: "1Gi"
        ports:
        - containerPort: 3306
        startupProbe:
          tcpSocket:
            port: 3306
          periodSeconds: 5
          timeoutSeconds: 3
          failureThreshold: 36
        livenessProbe:
          tcpSocket:
            port: 3306
          initialDelaySeconds: 0
          periodSeconds: 10
          timeoutSeconds: 5
          failureThreshold: 3
        readinessProbe:
          exec:
            command: ["sh", "-c", "mysqladmin ping -h 127.0.0.1 -uroot -p$MYSQL_ROOT_PASSWORD --silent"]
          initialDelaySeconds: 20
          periodSeconds: 10
          timeoutSeconds: 5
        volumeMounts:
        - name: data
          mountPath: /var/lib/mysql
      volumes:
      - name: data
        hostPath:
          path: {DATA_ROOT}/mysql
          type: DirectoryOrCreate
---
apiVersion: v1
kind: Service
metadata:
  name: {MYSQL_SVC}
  namespace: {NS}
spec:
  type: ClusterIP
  selector:
    app: {MYSQL_SVC}
  ports:
  - port: 3306
    targetPort: 3306
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {REDIS_SVC}
  namespace: {NS}
  labels:
    app: {REDIS_SVC}
spec:
  replicas: 1
  strategy:
    type: Recreate          # hostPath data dir is single-writer
  selector:
    matchLabels:
      app: {REDIS_SVC}
  template:
    metadata:
      labels:
        app: {REDIS_SVC}
    spec:
      nodeSelector:
        kubernetes.io/hostname: {INFRA_NODE}
      containers:
      - name: redis
        image: {REDIS_IMAGE}
        imagePullPolicy: IfNotPresent
        command: ["redis-server", "--aclfile", "/data/users.acl", "--maxmemory", "256mb", "--maxmemory-policy", "noeviction"]
        env:
        - name: REDIS_PASSWORD
          valueFrom:
            secretKeyRef:
              name: db-creds
              key: REDIS_PASSWORD
        resources:
          requests:
            memory: "64Mi"
          limits:
            memory: "512Mi"
        ports:
        - containerPort: 6379
        livenessProbe:
          tcpSocket:
            port: 6379
          initialDelaySeconds: 20
          periodSeconds: 10
          timeoutSeconds: 4
          failureThreshold: 3
        readinessProbe:
          exec:
            command: ["sh", "-c", 'REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli "$@"', "redis-cli", "ping"]
          initialDelaySeconds: 5
          periodSeconds: 10
          timeoutSeconds: 4
        volumeMounts:
        - name: data
          mountPath: /data
      volumes:
      - name: data
        hostPath:
          path: {DATA_ROOT}/redis
          type: DirectoryOrCreate
---
apiVersion: v1
kind: Service
metadata:
  name: {REDIS_SVC}
  namespace: {NS}
spec:
  type: ClusterIP
  selector:
    app: {REDIS_SVC}
  ports:
  - port: 6379
    targetPort: 6379
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {QDRANT_SVC}
  namespace: {NS}
  labels:
    app: {QDRANT_SVC}
spec:
  replicas: 1
  strategy:
    type: Recreate          # hostPath data dir is single-writer
  selector:
    matchLabels:
      app: {QDRANT_SVC}
  template:
    metadata:
      labels:
        app: {QDRANT_SVC}
    spec:
      nodeSelector:
        kubernetes.io/hostname: {INFRA_NODE}
      containers:
      - name: qdrant
        image: {QDRANT_IMAGE}
        imagePullPolicy: IfNotPresent
        env:
        - name: QDRANT__SERVICE__API_KEY
          valueFrom:
            secretKeyRef:
              name: db-creds
              key: QDRANT_API_KEY
        resources:
          requests:
            memory: "512Mi"
          limits:
            memory: "2Gi"
        ports:
        - containerPort: 6333
        - containerPort: 6334
        livenessProbe:
          tcpSocket:
            port: 6333
          initialDelaySeconds: 30
          periodSeconds: 10
          timeoutSeconds: 5
          failureThreshold: 3
        readinessProbe:
          httpGet:
            path: /healthz
            port: 6333
          initialDelaySeconds: 5
          periodSeconds: 10
          timeoutSeconds: 4
        volumeMounts:
        - name: data
          mountPath: /qdrant/storage
      volumes:
      - name: data
        hostPath:
          path: {DATA_ROOT}/qdrant
          type: DirectoryOrCreate
---
apiVersion: v1
kind: Service
metadata:
  name: {QDRANT_SVC}
  namespace: {NS}
spec:
  type: ClusterIP
  selector:
    app: {QDRANT_SVC}
  ports:
  - name: rest
    port: 6333
    targetPort: 6333
  - name: grpc
    port: 6334
    targetPort: 6334
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {POSTGRES_SVC}
  namespace: {NS}
  labels:
    app: {POSTGRES_SVC}
spec:
  replicas: 1
  strategy:
    type: Recreate          # hostPath data dir is single-writer
  selector:
    matchLabels:
      app: {POSTGRES_SVC}
  template:
    metadata:
      labels:
        app: {POSTGRES_SVC}
    spec:
      nodeSelector:
        kubernetes.io/hostname: {INFRA_NODE}
      containers:
      - name: postgres
        image: {POSTGRES_IMAGE}
        imagePullPolicy: IfNotPresent
        env:
        - name: POSTGRES_PASSWORD
          valueFrom:
            secretKeyRef:
              name: db-creds
              key: POSTGRES_PASSWORD
        - name: PGDATA
          value: /var/lib/postgresql/data/pgdata
        resources:
          requests:
            memory: "256Mi"
          limits:
            memory: "1Gi"
        ports:
        - containerPort: 5432
        livenessProbe:
          tcpSocket:
            port: 5432
          initialDelaySeconds: 60
          periodSeconds: 10
          timeoutSeconds: 5
          failureThreshold: 3
        readinessProbe:
          exec:
            command: ["sh", "-c", "pg_isready -U postgres -h 127.0.0.1"]
          initialDelaySeconds: 10
          periodSeconds: 10
          timeoutSeconds: 5
        volumeMounts:
        - name: data
          mountPath: /var/lib/postgresql/data
      volumes:
      - name: data
        hostPath:
          path: {DATA_ROOT}/postgres
          type: DirectoryOrCreate
---
apiVersion: v1
kind: Service
metadata:
  name: {POSTGRES_SVC}
  namespace: {NS}
spec:
  type: ClusterIP
  selector:
    app: {POSTGRES_SVC}
  ports:
  - port: 5432
    targetPort: 5432
"""


def apply_manifest(creds):
    m = manifest(creds)
    r = subprocess.run(["kubectl", "apply", "-f", "-"],
                       input=m, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"apply db manifest: {r.stderr.strip()}")
    return r.stdout


def _pod_phase(app):
    r = _kubectl("get", "pod", "-l", f"app={app}",
                 "-o", "jsonpath={.items[0].status.phase}")
    return r.stdout if r.returncode == 0 and r.stdout else ""


def _wait_ready(app, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _pod_phase(app) == "Running":
            # also check Ready condition
            r = _kubectl("get", "pod", "-l", f"app={app}",
                         "-o", "jsonpath={.items[0].status.containerStatuses[0].ready}")
            if r.stdout == "true":
                return True
        time.sleep(3)
    return False


def ensure():
    """Idempotent deploy of all three. Returns (ok, msg)."""
    creds = _ensure_conf()
    # pre-write the redis ACL file (default user + stored per-group users) so the
    # readiness probe (which authenticates) works from first boot.
    try:
        _redis_write_aclfile()
    except Exception as e:
        audit.record("db_ensure", detail=f"redis_aclfile_write_failed: {e}", module="db_svc")
    apply_manifest(creds)
    results = {}
    for app in SERVICES:
        results[app] = _wait_ready(app)
    ok = all(results.values())
    audit.record("db_ensure", detail=str(results), module="db_svc")
    return ok, "已部署" if ok else "已 apply 但部分 pod 未就绪(可能仍在拉镜像)"


def status():
    """Per-service {deployed, phase, ready}."""
    out = {}
    for app in SERVICES:
        phase = _pod_phase(app)
        if not phase:
            out[app] = {"deployed": False, "phase": "", "ready": False}
            continue
        r = _kubectl("get", "pod", "-l", f"app={app}",
                     "-o", "jsonpath={.items[0].status.containerStatuses[0].ready}")
        ready = phase == "Running" and r.stdout == "true"
        out[app] = {"deployed": True, "phase": phase, "ready": ready}
    return out


# --- creds store ---
def _creds_load():
    try:
        with open(CREDS_FILE) as f:
            return json.load(f)
    except Exception:
        return []


def _creds_save(creds):
    with open(CREDS_FILE, "w") as f:
        json.dump(creds, f, indent=2)
    try:
        os.chmod(CREDS_FILE, 0o600)
    except OSError:
        pass


def list_creds():
    return _creds_load()


# --- mysql helpers ---
def _mysql_exec(sql, timeout=30):
    """Run a SQL statement via the mysql CLI in the mysql pod (root, password from env)."""
    # sql goes to stdin; root password is read from the pod's env, not argv
    r = subprocess.run(
        ["kubectl", "-n", NS, "exec", "-i", f"deploy/{MYSQL_SVC}", "--",
         "sh", "-c", 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot'],
        input=sql, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"mysql exec failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


# --- postgres helpers ---
def _pg_exec(sql, timeout=30):
    """Run SQL via psql in the postgres pod (local socket, trust auth)."""
    r = subprocess.run(
        ["kubectl", "-n", NS, "exec", "-i", f"deploy/{POSTGRES_SVC}", "--",
         "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-q"],
        input=sql, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"postgres exec failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


# --- redis helpers ---
def _redis_exec(*args, timeout=20):
    # Authenticate from the pod environment; never put the secret in argv/logs.
    cmd = ["kubectl", "-n", NS, "exec", "-i", f"deploy/{REDIS_SVC}", "--",
           "sh", "-c", 'REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli "$@"',
           "redis-cli"] + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"redis exec failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def _redis_write_aclfile():
    """Declaratively write <DATA_ROOT>/redis/users.acl with default user + all
    stored redis per-group users. Redis loads this at start; we ACL LOAD it live."""
    c = _ensure_conf()
    os.makedirs(f"{DATA_ROOT}/redis", exist_ok=True)
    lines = [f"user default on >{c['redis_password']} ~* +@all"]
    for cr in _creds_load():
        if cr.get("service") == "redis":
            lines.append(
                f"user {cr['username']} on >{cr['secret']} resetkeys ~{cr['prefix']}:* +@all"
            )
    path = f"{DATA_ROOT}/redis/users.acl"
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def _redis_reload():
    """Tell a running redis to reload the aclfile (best-effort)."""
    try:
        _redis_exec("ACL", "LOAD")
    except Exception:
        pass


# --- issue / revoke per-group credentials ---
def _san(s):
    return "".join(ch for ch in s.lower() if ch.isalnum() or ch == "-")[:24] or "grp"


def add_cred(service, label):
    if service not in SERVICES:
        raise ValueError("未知服务")
    c = _ensure_conf()
    kid = secrets.token_hex(4)
    base = _san(label) if label else "grp"
    rec = {"id": kid, "service": service, "label": label or base, "created": int(time.time())}

    if service == "mysql":
        uname = "u" + secrets.token_hex(5)
        dbname = "db_" + secrets.token_hex(4)
        pw = secrets.token_urlsafe(16)
        sql = (
            f"CREATE DATABASE IF NOT EXISTS `{dbname}`; "
            f"CREATE USER IF NOT EXISTS '{uname}'@'%'; "
            f"ALTER USER '{uname}'@'%' IDENTIFIED BY '{pw}'; "
            f"GRANT ALL PRIVILEGES ON `{dbname}`.* TO '{uname}'@'%'; "
            f"FLUSH PRIVILEGES;"
        )
        _mysql_exec(sql)
        rec.update({"username": uname, "secret": pw, "database": dbname})

    elif service == "postgres":
        uname = "u" + secrets.token_hex(5)
        dbname = "db_" + secrets.token_hex(4)
        pw = secrets.token_urlsafe(16)
        sql = (
            f"CREATE ROLE \"{uname}\" LOGIN PASSWORD '{pw}'; "
            f"CREATE DATABASE \"{dbname}\" OWNER \"{uname}\";"
        )
        _pg_exec(sql)
        rec.update({"username": uname, "secret": pw, "database": dbname})

    elif service == "redis":
        uname = "u" + secrets.token_hex(5)
        pw = secrets.token_urlsafe(16)
        prefix = "g" + secrets.token_hex(4)
        rec.update({"username": uname, "secret": pw, "prefix": prefix})
        creds = _creds_load()
        creds.append(rec)
        _creds_save(creds)
        _redis_write_aclfile()
        _redis_reload()
        return rec

    elif service == "qdrant":
        prefix = "g" + secrets.token_hex(4)
        rec.update({"secret": c["qdrant_api_key"], "prefix": prefix})

    creds = _creds_load()
    creds.append(rec)
    _creds_save(creds)
    return rec


def remove_cred(kid):
    creds = _creds_load()
    rec = next((x for x in creds if x["id"] == kid), None)
    if not rec:
        raise ValueError("凭证不存在")
    svc = rec["service"]
    if svc == "mysql":
        try:
            _mysql_exec(
                f"DROP USER IF EXISTS '{rec['username']}'@'%'; "
                f"DROP DATABASE IF EXISTS `{rec['database']}`; FLUSH PRIVILEGES;"
            )
        except Exception:
            pass  # best-effort
    elif svc == "postgres":
        try:
            _pg_exec(
                f"DROP DATABASE IF EXISTS \"{rec['database']}\"; "
                f"DROP ROLE IF EXISTS \"{rec['username']}\";"
            )
        except Exception:
            pass  # best-effort
    elif svc == "redis":
        _creds_save([x for x in creds if x["id"] != kid])
        try:
            _redis_write_aclfile()
            _redis_reload()
        except Exception:
            pass
        return
    _creds_save([x for x in creds if x["id"] != kid])
