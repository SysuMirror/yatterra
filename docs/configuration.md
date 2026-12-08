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
| `YATTERRA_SHARED_ROOT` | `/srv/data/shared` | Cross-pod shared directory |
| `YATTERRA_DB_DATA_ROOT` | `/srv/data/db` | MySQL/Redis/Qdrant data |
| `YATTERRA_MINIO_DATA_ROOT` | `/srv/data/minio` | MinIO volumes |
| `YATTERRA_HONEYPOT_DIR` | `/srv/data/honeypot` | Honeypot artifacts |
| `YATTERRA_PRESSURE_DIR` | `<shared>/pressure` | Host-pressure signal files |
| `YATTERRA_DISK_MOUNTS` | `/,/srv/data` | Mounts the fleet probe samples |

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

## Misc

`YATTERRA_FRPC_FILE` (frpc config), `YATTERRA_FLEET_DB` / `YATTERRA_FLEET_CONFIG`
(fleet SQLite + SSH inventory paths), `YATTERRA_HARNESSES_DIR` /
`YATTERRA_HARNESSES_PUBLIC_DIR`, `YATTERRA_LOCAL_HOST_NAME` (fleet name of the
platform node), `YATTERRA_KB_PREFIX` (RAG collection prefix),
`YATTERRA_STORAGE_INTERVAL` (usage-meter du refresh), `YATTERRA_BILLING_AUTO_SUSPEND`
(auto-suspend on negative balance toggle).

Billing internals, podwatch automation levels (`YATTERRA_PODWATCH_AUTO`) and the
degradation ladder are documented in [operations.md](operations.md).
