# Configuration reference

The single rule: **source defaults are placeholders; real values live in `.env`.**

Every systemd unit loads the platform root's `.env` via `EnvironmentFile`. Source
defaults are generic placeholders (`example.com`, `/srv/yatterra`) so that no real
deployment topology ever ships in the repo — a fresh checkout boots only after
`.env` is filled. The annotated template is [`.env.example`](../.env.example).

Manual runs outside systemd must load the same file first, or modules silently
read placeholder paths:

```bash
set -a; . /srv/yatterra/web/env.sh; set +a
```

---

## Site identity

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_DOMAIN` | `example.com` | Public parent domain; subdomain reverse-proxy entries hang under it |
| `YATTERRA_PUBLIC_HOST` | `example.com` | Public entry hostname for SSH/Web (usually same as DOMAIN) |
| `YATTERRA_PUBLIC_SCHEME` | `https` | Scheme used when composing public URLs |
| `YATTERRA_PLATFORM_URL` | `https://example.com:24000` | The platform's own public URL |
| `YATTERRA_ROOT` | `/srv/yatterra` | Platform root (state files, config, logs) |
| `YATTERRA_WEB_DIR` | `/srv/yatterra/web` | Control-plane code directory |

## Kubernetes

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_GROUP_NS` | `clouds` | Namespace holding group pods |
| `YATTERRA_INFRA_NS` | `platform-infra` | Namespace holding shared services |
| `YATTERRA_GROUP_IMAGE` | `docker.io/sse/cloud-ubuntu:24.04` | Per-group container image |
| `YATTERRA_GROUP_CONTAINER` | `ubuntu` | Container name inside the pod |
| `YATTERRA_CLOUD_USER` / `YATTERRA_CLOUD_UID` | `cloud` / `1000` | Non-root user inside group containers |
| `YATTERRA_PASSWORD_ENV` | `CLOUD_PASSWORD` | Env var name the entry script reads the group password from |

Cluster-internal service endpoints (`YATTERRA_MYSQL_SERVICE` etc.) default to
names derived from the infra namespace and rarely need changing.

## Data roots (hostPath volumes)

| Variable | Default | Holds |
|---|---|---|
| `YATTERRA_GROUP_DATA_ROOT` | `/srv/data/groups` | Per-group trees (`<root>/<group>/home`, `/data`, …) |
| `YATTERRA_INTEROP_ROOT` | `<root>/interop` | Cross-node read-write sync disk mounted at `/interop` in every group pod (same path on every node: local dir on the platform node, NFS mount on remote nodes) |
| `YATTERRA_SHARED_ROOT` | `/srv/data/shared` | Cross-pod shared directory |
| `YATTERRA_DB_DATA_ROOT` | `/srv/data/db` | MySQL/Redis/Qdrant data |
| `YATTERRA_MINIO_DATA_ROOT` | `/srv/data/minio` | MinIO volumes |
| `YATTERRA_HONEYPOT_DIR` | `/srv/data/honeypot` | Honeypot artifacts |
| `YATTERRA_PRESSURE_DIR` | `<shared>/pressure` | Host-pressure signal files |
| `YATTERRA_DISK_MOUNTS` | `/,/srv/data` | Mounts the fleet probe samples |
| `YATTERRA_GROUP_ROOT` | `<root>/groups` | Root walked by the source scanner for per-group code (`.env.example` example `/srv/data/groups`; set it to your group tree) |
| `YATTERRA_WINVM_ROOT` | `<root>/winvm` | Windows-VM group disk hostPath (`.env.example` example `/srv/data/yatterra-win`) |
| `YATTERRA_ANDROID_ROOT` | `<root>/android` | Android-VM group disk hostPath (`.env.example` example `/srv/data/yatterra-android`) |

Additional runtime state paths (SQLite stores and service state; useful when
backing up or relocating a deployment):

| Variable | Default | Holds |
|---|---|---|
| `YATTERRA_STATE_DIR` | `<root>` | Writable state directory probed by `/readyz` |
| `YATTERRA_NODES_JSON_PATH` | `<root>/nodes.json` | Node profile data file (layer 2 below) |
| `YATTERRA_FLEET_DB` | `<root>/web/fleet_metrics.db` | Fleet sampler metrics SQLite |
| `YATTERRA_FLEET_CONFIG` | `<root>/remote_hosts.json` | Fleet SSH inventory |
| `YATTERRA_MAINTENANCE_DB` | `<root>/maintenance.db` | Maintenance store SQLite |
| `YATTERRA_PWA_ALERT_DB` | `<root>/web/pwa_alerts.db` | Pod alert state SQLite |
| `YATTERRA_USAGE_DB` | `<root>/usage_meter.db` | Billing usage SQLite |
| `YATTERRA_FEATURE_DB` | `<root>/features.db` | Time-series feature store SQLite |
| `YATTERRA_TERMINAL_SESSIONS_DB` | `<root>/terminal_sessions.db` | Terminal registry SQLite |
| `YATTERRA_PODWATCH_DIR` | `/opt/yatterra/podwatch` (source fallback — set `<root>/podwatch` for custom roots) | Podwatch profile/state working directory |
| `YATTERRA_TENCENT_HOST` | empty | Optional jump host for remote tmux terminal sessions |

> Wrong roots on a manual run don't fail loudly — manifests just point at empty
> hostPaths. Always run through the env loader.

## Port arithmetic

Group index *i* (creation order) derives every port:

| Layer | Formula | Example (i=1) |
|---|---|---|
| Public SSH | `YATTERRA_SSH_PUBLIC_BASE + i` (default 22000) | 22001 |
| Public Web | `YATTERRA_WEB_PUBLIC_BASE + i` (default 23000) | 23001 |
| Platform GUI | `YATTERRA_GUI_PORT` (default 24000) | — |
| NodePort SSH | `YATTERRA_SSH_NODEPORT_BASE + i` (default 31000) | 31001 |
| NodePort Web | `YATTERRA_WEB_NODEPORT_BASE + i` (default 32000) | 32001 |

Keep the public and NodePort ranges aligned in size — groups are capped by
whichever range exhausts first.

## Credentials (no defaults)

Mandatory where the feature is used — the platform refuses half-configured
secrets rather than inventing them:

| Group | Variables |
|---|---|
| Datastores | `MYSQL_ROOT_PASSWORD`, `REDIS_PASSWORD`, `QDRANT_API_KEY`, `MINIO_ACCESS_KEY`, `MINIO_SECRET` |
| LLM | `LLM_API_KEY`, `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY`, `LLM_MAX_CONCURRENCY`, `LLM_MAX_RETRIES` |
| OAuth | `SSEMARKET_OAUTH_APP_ID/_SECRET`, `UNISSO_OAUTH_CLIENT_ID/_SECRET` (+ per-provider URLs/scope) |
| Webhooks | `WEBHOOK_SECRET` (auto-generated into `webhook.conf` if left empty) |
| frp admin | `FRPC_ADMIN_URL`, `FRPC_ADMIN_USER`, `FRPC_ADMIN_PASS` |
| Payments (optional) | `PAY_API_BASE`, `PAY_APP_ID`, `PAY_APP_SECRET`, `PAY_NOTIFY_URL`, `PAY_RETURN_URL` |

## Relay / reverse proxy

| Variable | Meaning |
|---|---|
| `YATTERRA_RELAY_HOST` | Name of the relay's entry in `remote_hosts.json` |
| `YATTERRA_NGINX_PROXY_CONF` / `YATTERRA_NGINX_PROXY_CONTAINER` | Relay-side nginx config + container to reload |
| `YATTERRA_NGINX_WEB_CONF` | Relay-side HTTPS web config |
| `YATTERRA_NGINX_SSL_CERT` / `YATTERRA_NGINX_SSL_KEY` | Relay certificate paths |
| `YATTERRA_RESERVED_SUBDOMAINS` | Subdomains never allocated to groups |

## Node profile layering

Node facts (arch, GPU inventory, MPS, host CUDA, disk mounts) resolve in three
layers, first match wins per key:

1. `web/nodes.py` `_PROFILES` — in-repo defaults for a handful of known node
   shapes; every profile key documented there.
2. **`<root>/nodes.json`** — the data file. Root-owned `0600`, per-key deep
   merge over the defaults, re-read on **every** access, so the running web
   process picks up profile changes without a restart. This is where
   `node_join` and `node_label_sync` write.
3. `YATTERRA_NODES_JSON` — an env-JSON override, for sites that want profiles
   fully injected from the environment.

`YATTERRA_NODES_JSON_PATH` relocates the data file. Useful profile keys:

| Key | Type | Effect |
|---|---|---|
| `arch` | `amd64`/`arm64` | Image arch selection |
| `gpu_ids` | list | Device indices the scheduler may assign (`NVIDIA_VISIBLE_DEVICES` = inventory ∩ group assignment) |
| `unified_memory` | bool | Switches GPU injection to CDI `nvidia.com/gpu=all` (GB10-class) |
| `mps` | bool | Mount the host MPS control dirs |
| `cuda_host` | path | Host CUDA toolkit to mount |
| `ssh_host` | name | `remote_hosts.json` entry used for remote commands |
| `k8s_node` | name | Marks the profile as a *placement alias* mapping onto a real node |
| `disk_mounts` | list | Mounts the fleet probe samples on that node |

## Distributed control plane (roles, scheduler lease)

The role-separated topology is optional; `YATTERRA_ROLE=legacy` keeps the
single-process `yatterra-web` unit. `scripts/deploy_roles.py install` renders
`systemd/*.template` and `deploy/distributed/router.conf.template` from a
site-local `deploy/distributed/config.json` (copy `config.example.json`;
gitignored), then `activate` switches from legacy and `rollback` restores it.
See [workflows.md](workflows.md) and [distributed/README.md](distributed/README.md).

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_ROLE` | `legacy` | Process role: `legacy`, `api`, `realtime`, `worker` or `scheduler` |
| `YATTERRA_BG_THREADS` | role-derived | `1`/`0` (or true/false) override for background/scheduler threads; without it only `legacy` and `scheduler` enable them |
| `YATTERRA_SECRET_KEY` | empty (reads `<root>/web/secret.key`) | Shared session-signing secret for multi-worker / multi-node APIs; `deploy_roles.py activate` appends it to `.env` from `secret.key` when absent |
| `YATTERRA_GUNICORN_WORKERS` | `2` (api), `1` (realtime) | API worker count; `realtime` may use `>1` with Redis PTY broker (see below) |
| `YATTERRA_GUNICORN_MAX_REQUESTS` | `0` (api) | Worker recycling for api; `0` disables; unit template sets `5000` from `config.json` `api.max_requests` |
| `YATTERRA_GUNICORN_CONTROL_SOCKET` | `/run/yatterra-gunicorn-<role>.ctl` | Per-role gunicorn control socket |
| `YATTERRA_REALTIME_HOST` / `YATTERRA_REALTIME_PORT` | `127.0.0.1` / `8090` | Bind address/port for the realtime role |
| `YATTERRA_WORKER_IDLE_S` | `5` | Idle poll interval for `worker` role |
| `YATTERRA_SCHEDULER_LEASE` | `auto` | `auto`/`1`/`0`; auto enables PostgreSQL singleton lease when the control DB is configured; standby scheduler does not run loops |
| `YATTERRA_SCHEDULER_LEASE_SECONDS` | `60` | Scheduler lease TTL in seconds |
| `YATTERRA_DEPLOY_CONFIG` | `<repo>/deploy/distributed/config.json` | Override path to the role deployment config |

`deploy/distributed/config.json` fields: `root`, `python`, `gunicorn`, `nginx`,
`kubeconfig`, `env_file`, `rendered_dir`, `router.{listen,api_bind,realtime_bind,pid_file,log_dir}`,
`api.{workers,max_requests}`, and `control_db.{namespace,deploy,service,role,database}`.

### Persistent terminals (multi-process)

**单副本多 worker**：`realtime` 可设 `YATTERRA_GUNICORN_WORKERS>1`（需可达 Redis）。
PTY 由 `terminal_broker` 在单 worker 上持有；其它 worker 通过 pub/sub RPC 委派
`attach`/`input`/…。浏览器默认走原生 **`/ws/terminal/<id>`**（不依赖 Socket.IO
跨 worker 粘性）；若仍用 Socket.IO，需 Flask-SocketIO `message_queue`（`kvcache.socketio_redis_url()`，默认 Redis db 1）。

**多副本**仍建议每副本 `workers=1` + nginx 按 `terminal_id` 哈希；或与单机密钥
多 worker 二选一为主路径。

`legacy` 必须保持 **one** gunicorn worker。`scheduler` 与 `realtime` 同机共享 pod exec
限额与 inspect 磁盘缓存（`fcntl` — 勿放 NFS）。

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_TERMINAL_INSPECT_COALESCE_S` | `1` | In-process + on-disk inspect cache TTL (seconds) |
| `YATTERRA_TERMINAL_INSPECT_SHARED` | `1` | `0` disables cross-process inspect cache |
| `YATTERRA_TERMINAL_INSPECT_CACHE_DIR` | `/var/lib/yatterra/terminal-inspect-cache` | Inspect result cache directory |
| `YATTERRA_TERMINAL_POD_EXEC_SHARED` | `1` | `0` uses in-process pod exec budget only |
| `YATTERRA_TERMINAL_POD_EXEC_MAX` | `3` | Max concurrent kubectl execs per pod name |
| `YATTERRA_TERMINAL_POD_EXEC_GAP_MS` | `250` | Minimum spacing between exec starts (ms) |
| `YATTERRA_TERMINAL_POD_EXEC_SLOT_S` | `45` | Lease for each in-flight exec slot (crash recovery) |
| `YATTERRA_TERMINAL_POD_EXEC_DIR` | `/var/lib/yatterra/terminal-exec-budget` | File-backed exec budget state |

| `YATTERRA_TERMINAL_SNAPSHOT_OBJECT_STORE` | `local` | `local`, `minio`, or `dual` (local + MinIO) |
| `YATTERRA_TERMINAL_SNAPSHOT_MINIO_BUCKET` | `yatterra-terminal-snapshots` | MinIO bucket for snapshot payloads |
| `YATTERRA_TERMINAL_BROKER_CHECK` | `1` | `0` disables wrong-node attach guard |
| `YATTERRA_TERMINAL_CONTROL_CHANNEL` | `1` | Redis lease/handoff pub/sub |
| `YATTERRA_TERMINAL_MULTI_WORKER` | auto | `1`/`0` force Redis PTY broker + RPC (auto when `realtime` and `YATTERRA_GUNICORN_WORKERS>1`) |
| `YATTERRA_SOCKETIO_REDIS_DB` | `1` | Redis DB for Socket.IO `message_queue` (kvcache keys use db 0) |
| `YATTERRA_WORKER_ID` | set in `post_fork` | Gunicorn worker id for PTY ownership |

Frontend: `VITE_TERMINAL_TRANSPORT=native` (default) or `socketio`.

多 worker 时 Redis 还登记 `terminal:conn:<sid>`（浏览器所在 worker），PTY owner 经 `client_emit` / `disconnect` RPC 回传事件并收尾。

Do not enable gunicorn `max_requests` worker recycling on `realtime` or `legacy`
—it kills active terminal sessions.

## Control database (PostgreSQL)

Used for shared role state (scheduler `singleton_lease`, job queue/outbox and
migrations under `web/migrations/control/`). Provision with
`scripts/provision_control_db.py` / `make control-db-provision`; it writes the
`YATTERRA_CONTROL_DB_*` block into `.env` only when absent and never rotates an
existing password.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | empty | Full libpq DSN; takes precedence over `YATTERRA_CONTROL_DB_*` |
| `YATTERRA_CONTROL_DB_HOST` | required | PostgreSQL host (e.g. the in-cluster service DNS name) |
| `YATTERRA_CONTROL_DB_PORT` | `5432` (written by provisioning; optional in DSN) | PostgreSQL port |
| `YATTERRA_CONTROL_DB_DBNAME` | required (`_NAME` / `_DB` aliases accepted) | Database name |
| `YATTERRA_CONTROL_DB_USER` | required | Role/user |
| `YATTERRA_CONTROL_DB_PASSWORD` | required when auth needs it | Password (mode-0600 `.env`; generated once by provisioning if absent) |
| `YATTERRA_CONTROL_DB_SSLMODE` | `disable` (written by provisioning; optional in DSN) | libpq `sslmode` |
| `YATTERRA_CONTROL_DB_CONNECT_TIMEOUT` / `_APPLICATION_NAME` / `_OPTIONS` | empty | Optional extra libpq conninfo parameters |
| `YATTERRA_PG_NAMESPACE` / `YATTERRA_PG_DEPLOY` / `YATTERRA_PG_SERVICE` | `platform-infra` / `postgres` / `postgres` (from `config.json` `control_db` or CLI flags) | Kubernetes location used by `provision_control_db.py` |
| `YATTERRA_PG_ROLE` / `YATTERRA_PG_DATABASE` | `yatterra_control` / `yatterra_control` | Role/database names created by provisioning |

## Node join and interconnect

`web/node_join.py add-node` is configuration-driven; prefer SSH key auth and
passwordless sudo. Passwords, if used, are read from stdin (`--password-stdin`)
and join tokens are streamed over stdin — never argv. Run `--check` first to
print the plan without changing local or remote state.

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_ENV_FILE` | `<repo>/.env` | Env file loaded by `node_join.py` before reading settings |
| `YATTERRA_NODE_SSH_USER` | current user or `--user` | Default SSH user for `node_join.py` / `node_install.py` |
| `YATTERRA_K3S_SERVER` | kubeconfig non-loopback server (or `--server`) | k3s API URL reachable from the new node; loopback addresses are rejected |
| `YATTERRA_K3S_TOKEN_FILE` | `/var/lib/rancher/k3s/server/node-token` | File read locally for the k3s join token |
| `YATTERRA_NODE_READY_TIMEOUT` | `300` | Seconds to wait for the joined node to become Ready |
| `YATTERRA_INTEROP_ROOT` / `YATTERRA_SHARED_ROOT` / `YATTERRA_GROUP_DATA_ROOT` | see data roots | HostPath roots checked/prepared on agent nodes |
| `YATTERRA_PLATFORM_LOCAL_PORT` | `8090` | Platform local loopback port used by the role router / tunnel wiring |
| `YATTERRA_DEFAULT_NODE` | empty | Default placement node for records without an explicit node; source default is empty, set your platform node in `.env` |
| `YATTERRA_INFRA_NODE` | empty | Node pinned for shared infrastructure Deployments (hostPath data); source default is empty, set the target node in `.env` |
| `YATTERRA_NODES_JSON_PATH` | `<root>/nodes.json` | Data file updated by `node_join.py` / `node_label_sync.py` |
| `YATTERRA_NODES_JSON` | empty | Env-JSON profile override (highest layer; see node profile layering) |

## Backup

`scripts/backup_state.py` (`make backup-now`) creates `yatterra-state-*.tar.gz`
plus an external `.sha256` sidecar and a `SHA256SUMS` manifest. SQLite files
are snapshotted via the online backup API; `.env`, `.release`, top-level state
files, `web/*.db`, systemd units, scripts and local nginx/frp configs are
included. `fleet_metrics.db` (rebuildable telemetry), `.spa-staging`,
`node_modules`, `backups` and lock/temp files are excluded. Restore steps are
in [distributed/runbook.md](distributed/runbook.md); always validate with
`sha256sum -c SHA256SUMS`.

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_STATE_BACKUP_DIR` | `<root>/backups/state` | Archive destination (created mode 0700; flock via `.backup.lock`) |
| `YATTERRA_STATE_BACKUP_KEEP_DAYS` | `14` | Days to retain old archives before pruning (`0` prunes all previous archives; negative values are rejected) |
| `YATTERRA_STATE_BACKUP_HOST_CONFIGS` | `auto` | Include host `/etc/nginx`, `/etc/frp` and `/opt/frp` configs: `1/true/yes/on` always, `0/false/no/off` never, `auto` only when `YATTERRA_ROOT` is the default root |

The `yatterra-state-backup.service` / `.timer` templates (installed by
`deploy_roles.py install`; timer enabled by `activate`) run once daily at
02:47 with up to 10 minutes of random delay. The service is a oneshot running
as root with `EnvironmentFile=-<root>/.env`.

## Health checks and readiness

| Endpoint | Purpose | Response |
|---|---|---|
| `/health` | Legacy liveness check (used by `deploy_roles.py rollback`) | `{"health":"ok"}` |
| `/healthz` | Anonymous liveness only; no dependency probing | `{"ok":true,"release":"<release-id>"}` (`no-store`) |
| `/readyz` | Readiness: usable session secret + writable state directory | `{"ready":bool,"release":"...","checks":{"secret":bool,"state_dir":bool}}`; HTTP 503 when not ready |
| `/.well-known/yatterra` | Anonymous discovery document | `{"role":"...","version":"...","capabilities":{...}}` |
| `/internal/readiness` | Local generation readiness used by `scripts/reload_web.sh` | Requires `Authorization: Bearer <secret>`; returns `ready`, `worker_pid`, `master_pid`, `release_id`; 401 otherwise |

| Variable | Default | Meaning |
|---|---|---|
| `YATTERRA_READINESS_SECRET_FILE` | `/opt/yatterra/web/.readiness-secret` (source fallback; place under your root) | Local-only bearer secret file for `/internal/readiness`; missing file fails closed |
| `YATTERRA_RELEASE_FILE` | `/opt/yatterra/web/.release` (source fallback; place under your root) | Release marker read by `/healthz`, `/readyz` and `/internal/readiness` (`unknown` if absent) |
| `YATTERRA_READINESS_RELEASE_FILE` | alias of `YATTERRA_RELEASE_FILE` | Alternate name accepted for the release marker path |
| `YATTERRA_STATE_DIR` | `<root>` | Directory `/readyz` probes with a temporary mode-0600 file |
| `YATTERRA_VERSION` | `1.0.0` | Version string reported by `/.well-known/yatterra` |
| `YATTERRA_SECRET_KEY` | empty (reads `<root>/web/secret.key`) | Session signing secret; `/readyz` reports `secret` available when set or when the key file exists |

## Misc

`YATTERRA_FRPC_FILE` (frpc config), `YATTERRA_HARNESSES_DIR` /
`YATTERRA_HARNESSES_PUBLIC_DIR`, `YATTERRA_LOCAL_HOST_NAME` (fleet name of the
platform node), `YATTERRA_KB_PREFIX` (RAG collection prefix),
`YATTERRA_STORAGE_INTERVAL` (usage-meter du refresh), `YATTERRA_BILLING_AUTO_SUSPEND`
(auto-suspend on negative balance toggle).

Billing internals, podwatch automation levels (`YATTERRA_PODWATCH_AUTO`) and the
degradation ladder are documented in [operations.md](operations.md).
