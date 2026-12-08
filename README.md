# YatTerra

**A self-hosted, multi-tenant development platform for teams and labs — every group gets a real Ubuntu container on a Kubernetes cluster, exposed to the internet through an SSH/Web relay, and the cluster takes care of itself.**

[English](README.md) · [简体中文](README.zh.md) · [繁體中文（香港）](README.hk.md)

YatTerra runs on a lightweight K3s cluster. Each *group* (a student team, a lab project, a workshop cohort) is provisioned as an isolated Ubuntu 24.04 pod with its own persistent storage, SSH access, web endpoints, optional GPU passthrough, and a Git push-to-deploy pipeline. A Flask-based control plane provides the management UI, REST API, real-time monitoring, an embedded AI assistant, and a fleet of background daemons that keep nodes, pods, GPU inventory and billing in order — with near-zero manual babysitting.

It is designed for small heterogeneous clusters: one platform node plus any number of SSH-reachable agent nodes (including GPU boxes and unified-memory appliances), joined with a single command.

---

## Table of contents

1. [Why YatTerra](#why-yatterra)
2. [Feature overview](#feature-overview)
3. [Architecture](#architecture)
4. [Core concepts](#core-concepts)
5. [Quick start](#quick-start)
6. [Multi-node clusters & GPU automation](#multi-node-clusters--gpu-automation)
7. [Configuration](#configuration)
8. [Background services](#background-services)
9. [Repository layout](#repository-layout)
10. [Security model](#security-model)
11. [Command-line tools](#command-line-tools)
12. [License](#license)

---

## Why YatTerra

Spinning up environments for many small teams on shared hardware usually means a spreadsheet, a pile of hand-written Docker commands, and root passwords passed around a chat group. YatTerra replaces that with:

- **Real isolation per group.** Each group is a Kubernetes pod with cgroup limits, a dedicated non-root user (`cloud`), its own persistent volume tree, and per-group credentials.
- **One command per new machine.** Adding a node is a single CLI invocation — probe, registry, k3s agent install, labels, taints and GPU inventory all happen automatically. GPU scheduling needs no hand-maintained device lists.
- **Self-healing inventory.** GPUs are counted by a fleet probe every 15 s and reconciled into node labels and scheduling profiles every 5 minutes. A card that falls off the bus and comes back after a PCI rescan is re-registered without human action.
- **Internet access without a firewall hole per machine.** Only the relay host is public; group SSH/Web/GUI traffic is tunneled (frp) and reverse-proxixed.
- **A platform that watches itself.** Request auto-sizing, pressure-driven degradation, per-pod alerts, LLM-assisted inspection, usage metering and (optional) billing run as systemd daemons.
- **AI built in, but optional.** An embedded agent with a permission-filtered tool set, a RAG knowledge base you curate, and an AI assistant available inside every pod — all wired to whatever OpenAI-compatible endpoint you configure.

## Feature overview

| Area | What you get |
|---|---|
| **Groups** | Ubuntu 24.04 pods (CPU / GPU / Windows-VM / Android-VM types), per-group SSH + Web + GUI endpoints, quota gates (CPU/mem/storage), persistent homes, in-browser Web IDE |
| **Multi-node** | Platform node + tainted agent nodes; per-group placement (`auto` or pinned to a node); arch-mixed (amd64/arm64) clusters |
| **GPU** | Per-group visible-device injection, MPS support, unified-memory (GB10-class) special handling, automatic inventory → label → profile pipeline |
| **Networking** | frp tunnels + public nginx entry; per-group public ports derived from the group index; subdomain reverse-proxy mappings |
| **Storage** | hostPath group trees, shared and interop directories (NFS between nodes), MinIO object storage with an in-platform browser, optional per-group disk quotas |
| **Monitoring** | 15 s fleet sampling (CPU/mem/GPU/disk/network) into SQLite; per-pod metrics API; EWMA-based k8s request auto-sizing |
| **Resilience** | Pressure-signal degradation, priority-based eviction, pod crash/OOM edge alerts, Web Push notifications, module-reboot scheduling |
| **Deploys** | Git push-to-deploy into pods (per-deploy webhook secrets), supervisord-managed processes inside each pod |
| **AI** | ReAct agent engine, permission-filtered tools, RAG over a curated knowledge base, per-page AI insights, per-pod assistant with completion push notifications |
| **Billing (optional)** | Usage metering (GPU by VRAM+SM occupancy), two-layer wallet (personal → pod allocation), auto-suspend at zero balance |
| **Ops** | Audit log, 4-role permission model with pod-level owner/member, security scanning workbench, LLM-assisted pod profiling |

## Architecture

```
                         ┌───────────────────────────────┐
   students / admins ───▶│  relay host (public, frp+nginx)│  SSH :22xxx  Web :23xxx
        (browser, ssh,   │  tunnels per group             │  GUI :24000
         git push)       └──────────────┬────────────────┘
                                        │ frp tunnels
        ┌───────────────────────────────┼───────────────────────────────┐
        │                     K3s cluster (namespace: e.g. "clouds")     │
        │                                                               │
        │  ┌─────────────────────┐      ┌──────────┐  ┌──────────────┐  │
        │  │  platform node      │      │  agent   │  │  agent (GPU) │  │
        │  │  yatterra-web       │      │  (taint) │  │  (taint)     │  │
        │  │  fleet daemons      │      └──────────┘  └──────────────┘  │
        │  │  group pods …       │        group pods …    group pods …  │
        │  └─────────┬───────────┘                                     │
        │            │ platform-infra namespace                         │
        │     MySQL · Redis · Qdrant · MinIO (shared services)          │
        └───────────────────────────────────────────────────────────────┘
```

- The **platform node** runs the control plane (`yatterra-web`, gunicorn + SocketIO), all background daemons, and usually hosts group pods too.
- **Agent nodes** are ordinary machines that joined the cluster. They carry a `yatterra/dedicated=<node>` NoSchedule taint, so only groups explicitly pinned to them land there.
- The **relay host** is the only public box. It forwards to per-group NodePorts; a fallback page is served when a pod is offline or frozen for unpaid balance.
- **Placement**: group record says `node: auto` (scheduler decides) or a node name; the manifest generator emits the matching `nodeSelector` + toleration.
- **GPU visibility** is env-injection (`NVIDIA_VISIBLE_DEVICES`) computed from the node's inventory profile ∩ the group's assigned GPU ids — not the device plugin. Unified-memory nodes get the CDI `nvidia.com/gpu=all` form instead, which survives kubelet eBPF rule clobbering.

## Core concepts

- **Group** — the unit of tenancy. Name, index (drives all port arithmetic), quotas, credentials, owners/members, optional GPU assignment and node placement. Stored in `groups.json`; rendered into a Deployment manifest by `web/groups.py`.
- **Node** — a machine in the cluster. Facts the scheduler needs (arch, GPU inventory, MPS, host CUDA, disk mounts) live in a **profile**: source-code defaults in `web/nodes.py` overlaid by the data file `nodes.json` (root-owned, hot-reloaded by the web process).
- **Fleet** — every machine the platform can SSH into for monitoring (`remote_hosts.json`). Sampled every 15 s by a shared probe; the platform node itself is the `local` sample.
- **Deploy** — a Git repository wired to a group; pushes trigger an in-pod checkout+restart via webhook.
- **Agent / Harness** — the embedded AI: a ReAct engine with a permission-filtered tool set, per-user orchestration DAGs (`harnesses/`), and a curated RAG knowledge base (`kb/`).
- **Wallet** — optional billing: personal balance, allocations to pods, metering per pod, auto-suspend at zero.

## Quick start

### Prerequisites

- One Linux box (the platform node) with root/sudo. K3s is installed by the setup below.
- A second public-reachable host for the relay (any small VM) — optional but recommended; without it, endpoints are LAN-only.
- Python 3.10+, `kubectl` on PATH, an OpenAI-compatible LLM endpoint if you want AI features (all optional — the platform runs without).
- Docker/containerd for building the group image.

### 1. Install

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env     # fill real values — see Configuration
```

Install K3s, then the platform units:

```bash
curl -sfL https://get.k3s.io | sh -s - --node-name <platform-node-name>
sudo cp systemd/yatterra-*.service systemd/*.timer /etc/systemd/system/   # adjust paths
sudo systemctl daemon-reload
sudo systemctl enable --now yatterra-web yatterra-fleet-sampler
```

> Unit files in `systemd/` use the placeholder path `/srv/yatterra`. Keep that path, or edit `WorkingDirectory=`/`ExecStart=`/`EnvironmentFile=` to your root.

### 2. Configure

Everything deployment-specific lives in `.env` (loaded by every unit via `EnvironmentFile`). Source defaults are generic placeholders (`example.com`, `/srv/yatterra`) — no real topology ships in the repo. Mandatory entries: MySQL/Redis/MinIO credentials, the public host, data roots. See `.env.example` for the annotated full list.

### 3. Create the first group

From the web UI (`https://<public-host>:24000`), or:

```bash
sudo python3 /srv/yatterra/web/node_join.py add-group my-first-group --node auto
```

The CLI prints the group's SSH/Web public ports and its generated password. `kubectl -n clouds get pods` should show it Running.

### 4. Add a second machine (optional)

```bash
sudo python3 /srv/yatterra/web/node_join.py add-node gpu-box-2 \
    --host 10.0.0.7 --user admin --password '…' --check   # dry-run: prints the plan
sudo python3 /srv/yatterra/web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --password '…'
```

One command: SSH probe (arch + GPU count) → `remote_hosts.json` entry → `nodes.json` profile → k3s agent install with a fixed `--node-name` → wait Ready → label `yatterra/node` + taint `yatterra/dedicated`. The `--server` flag (default `https://<platform-LAN-IP>:6443`) tells the agent where the control plane API is reachable.

## Multi-node clusters & GPU automation

The design goal: **GPU inventory is discovered, never hand-maintained.**

```
fleet_probe (every 15s, local or over SSH)
      │  nvidia-smi: count / models / util / VRAM / driver
      ▼
fleet_metrics.db  ──►  node_label_sync (every 5 min)
                          ├─ kubectl label  yatterra/gpu.count=N  yatterra/gpu.models=…
                          └─ nodes.json      gpu_ids=[0..N-1]   (hot-reloaded by web)
                                                       │
                                                       ▼
                                  groups.py manifest: NVIDIA_VISIBLE_DEVICES = inventory ∩ assigned
```

Semantics, deliberately conservative:

- Node online with GPUs → labels and `gpu_ids` set to the probed truth.
- Node online with **zero** GPUs → labels removed, `gpu_ids` emptied, so the scheduler stops claiming devices that no longer exist.
- Node **offline / probe failed** → nothing is touched. A dead probe is not evidence the cards are gone.

Practical consequences:

- **Add or replace cards**: nothing to do. Within 5 minutes the labels and scheduling profile converge to the new count.
- **A card falls off the bus** (e.g. Xid 79): after the usual PCI remove/rescan recovery, the next sync round restores its registration automatically.
- **Placement guarantees**: groups pinned to a node always carry a `nodeSelector` on `yatterra/node`, so a manifest never floats to a machine with different GPU numbering.

Node profiles are layered: `web/nodes.py` `_PROFILES` (in-repo defaults) ← `nodes.json` (data file, root-owned, per-key deep merge, re-read on every access) ← `YATTERRA_NODES_JSON` (env override, for other sites). Alias profiles (logical placements that map onto a real node via `k8s_node`) let you offer, e.g., an "NPU" placement that actually schedules on an amd64 box.

## Configuration

The single rule: **source defaults are placeholders; real values live in `.env`.**

- `YATTERRA_DOMAIN` / `YATTERRA_PUBLIC_HOST` / `YATTERRA_PLATFORM_URL` — site identity
- `YATTERRA_ROOT` / `YATTERRA_WEB_DIR` — platform install location
- `YATTERRA_GROUP_NS` / `YATTERRA_INFRA_NS` — Kubernetes namespaces
- `YATTERRA_GROUP_DATA_ROOT` / `YATTERRA_SHARED_ROOT` / `YATTERRA_DB_DATA_ROOT` / `YATTERRA_MINIO_DATA_ROOT` — hostPath data roots
- Port plans: `YATTERRA_SSH_PUBLIC_BASE` / `YATTERRA_WEB_PUBLIC_BASE` / `YATTERRA_GUI_PORT` / `YATTERRA_SSH_NODEPORT_BASE` / `YATTERRA_WEB_NODEPORT_BASE` (group index *i* → public port `base+i`)
- Credentials: MySQL/Redis/Qdrant/MinIO, OAuth client secrets, frp auth, webhook secrets — **no hardcoded fallbacks**

Manual runs (outside systemd) must load the env first:

```bash
set -a; . /srv/yatterra/web/env.sh; set +a
```

## Background services

Unit copies live in [`systemd/`](systemd/README.md); the live copies are in `/etc/systemd/system/`.

| Unit | Entry point | Role |
|---|---|---|
| `yatterra-web` | `web/app.py` (gunicorn) | Management UI + REST API + background threads |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | Multi-host metrics collection → SQLite |
| `yatterra-node-label-sync` (+timer, 5 min) | `web/node_label_sync.py` | Fleet GPU inventory → k8s node labels + `nodes.json` profiles |
| `yatterra-req-estimator` | `web/req_loop.py` | EWMA-based k8s request auto-sizing |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU pressure migration / eviction |
| `sse-pressure-writer` | `web/pressure_writer.py` | Host pressure signals (hostPath files) |
| `sse-priority-kill` | `web/priority_kill.py` | Priority-based eviction |
| `yatterra-usage-meter` | `web/usage_meter.py` | Usage sampling for billing |
| `yatterra-pwa-alert-monitor` / `-queue` | `web/pwa_alerts.py` | Pod alerts → Web Push |
| `yatterra-module-reboot` (+timer) | `web/module_reboot.py` | Schedules a safe reboot when the NVIDIA module lags the installed driver |

## Repository layout

| Directory | What it is | Details |
|---|---|---|
| `web/` | Control plane: Flask app + background daemons + frontend SPA | [web/README.md](web/README.md) |
| `web/api/` | REST API blueprints (one file per resource) | [web/api/README.md](web/api/README.md) |
| `web/frontend/` | React + Vite SPA source and publish scripts | [web/frontend/README.md](web/frontend/README.md) |
| `web/middleware/` | API middleware (auth / CSRF / pagination / errors) | [web/middleware/README.md](web/middleware/README.md) |
| `web/tests/` | Backend unit tests | [web/tests/README.md](web/tests/README.md) |
| `harnesses/` | Per-user agent orchestration DAGs (runtime data) | [harnesses/README.md](harnesses/README.md) |
| `harnesses_public/` | Public orchestration store | [harnesses_public/README.md](harnesses_public/README.md) |
| `kb/` | RAG knowledge base sources for the AI assistant | [kb/README.md](kb/README.md) |
| `image/` | Group container image build | [image/README.md](image/README.md) |
| `manifests/` | Per-group Deployment YAML (generated) | [manifests/README.md](manifests/README.md) |
| `systemd/` | Copies of the background daemon units | [systemd/README.md](systemd/README.md) |

Runtime state files (top level, mostly root-owned 0600, contain credentials): `groups.json` (group definitions — authoritative), `nodes.json` (node profiles), `remote_hosts.json` (fleet SSH inventory), `agents.json`, `proxy_mappings.json`, `llm_providers.json`, `db_creds.json` / `minio_keys.json`, `audit.log`, `.env`. **These are not documentation — editing them changes behaviour.** Read the module's README first.

## Security model

- **Four roles** — super / admin / user / guest — with pod-level `owner`/`member` relations; the API surface is filtered per role and per permission (`TOOL_PERMS` gates the AI agent's tools the same way).
- **Credentials have no defaults**: everything secret comes from `.env` or the state files above.
- **Group containers are non-root** (`cloud`, uid configurable), cgroup-limited, and see only the GPUs assigned to their group.
- **Public surface is one relay host**; every tunnel endpoint requires the group password; an offline/frozen pod gets a neutral fallback page instead of a dangling port.
- **Audit trail** for every privileged action; a security scanning workbench (static + LLM-assisted + external pentest harness integration) is built into the ops UI.

## Command-line tools

```bash
# node & group lifecycle (tailscale-style join)
python3 web/node_join.py add-node NAME --host H [--port 22] [--user U] [--password P] \
      [--kind auto|cpu|gpu|unified] [--mounts /,/data] [--no-taint] [--server URL] [--check]
python3 web/node_join.py add-group NAME [--node auto|<node>] [--gpus 0,1] \
      [--cpu N] [--mem NG] [--storage NG] [--image IMG] [--creator WHO] [--check]

# the user-facing client
python3 web/cli.py <command>          # see web/cli.py --help
```

`--check` prints the computed plan (including the SSH probe result) and changes nothing — safe to run anywhere.

## License

**CC BY-NC-SA 4.0** (Attribution — NonCommercial — ShareAlike). Commercial use is prohibited. See [LICENSE](LICENSE).

---

> AI agents working on this repository should read [SKILL.md](SKILL.md) first.
