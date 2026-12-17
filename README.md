<div align="center">

# YatTerra

**A self-hosted multi-tenant development platform for teams, labs and classrooms —
every group gets a real Ubuntu container on Kubernetes, and the cluster takes care of itself.**

[![License: CC BY-NC-SA 4.0](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-blue)](LICENSE)
[![Kubernetes](https://img.shields.io/badge/K3s-Kubernetes%20compatible-326ce5?logo=kubernetes&logoColor=white)](https://k3s.io)
[![Python](https://img.shields.io/badge/Python-Flask%20%2B%20gunicorn-3776ab?logo=python&logoColor=white)](https://flask.palletsprojects.com)
[![React](https://img.shields.io/badge/Frontend-React%20%2B%20Vite-61dafb?logo=react&logoColor=black)](https://react.dev)
[![GPU](https://img.shields.io/badge/GPU-auto--inventoried-76b900?logo=nvidia&logoColor=white)](docs/multi-node-and-gpu.md)

[English](README.md) ·
[简体中文](docs/README.zh.md) ·
[繁體中文（香港）](docs/README.hk.md)  
*深度指南均提供中文版：[安装](docs/install.zh.md) · [配置](docs/configuration.zh.md) · [架构](docs/architecture.zh.md) · [多节点与 GPU](docs/multi-node-and-gpu.zh.md) · [运维](docs/operations.zh.md)*

</div>

---

YatTerra provisions each *group* — a student team, a lab project, a workshop cohort — as an
isolated **Ubuntu 24.04 pod** with persistent storage, SSH / Web / GUI endpoints tunneled to the
public internet, optional GPU passthrough, and a Git push-to-deploy pipeline. A Flask control
plane provides the management UI, REST API and a fleet of background daemons that keep nodes,
pods, GPU inventory, monitoring and (optional) billing in order.

It is built for **small heterogeneous clusters**: one platform node plus any number of
SSH-reachable agent machines — GPU boxes, arm64 appliances, unified-memory devices — each joined
with a **single command**. GPUs are counted by a fleet probe and reconciled into scheduling state
automatically: add, replace or recover a card and the platform converges within minutes, with no
hand-maintained device lists.

> **Status** — YatTerra runs a real multi-node, multi-tenant deployment in production at a
> university GPU cluster. It is published as a **generic framework**: all deployment-specific
> values are placeholders to be filled in [`.env`](.env.example), and no real topology ships
> with the repo. Breaking changes may occur before 1.0.

## Why YatTerra

Spinning up environments for many small teams on shared hardware usually means a spreadsheet, a
pile of hand-written Docker commands, and root passwords passed around a chat group. YatTerra
replaces that with:

- **Real isolation per group** — Kubernetes pods with cgroup limits, a dedicated non-root user
  (`cloud`), persistent volumes, and per-group credentials.
- **One command per new machine** — probe, registry, k3s agent install, labels, taints and GPU
  inventory all happen automatically. GPU scheduling needs no hand-maintained device lists.
- **Self-healing GPU inventory** — cards are counted every 15 s and reconciled every 5 min into
  node labels *and* the scheduling profiles that drive `NVIDIA_VISIBLE_DEVICES` injection.
- **One public host instead of a firewall hole per machine** — group traffic is tunneled (frp)
  and reverse-proxied through a single relay.
- **A platform that watches itself** — request auto-sizing, pressure-driven degradation,
  pod crash/OOM alerts, LLM-assisted inspection, usage metering, optional billing.
- **AI built in, but optional** — an embedded agent with permission-filtered tools, a RAG
  knowledge base you curate, per-pod assistants — wired to any OpenAI-compatible endpoint.

## Feature overview

| Area | What you get |
|---|---|
| **Groups** | Ubuntu 24.04 pods (CPU / GPU / Windows-VM / Android-VM types), per-group SSH + Web + GUI endpoints, quota gates, persistent homes, in-browser Web IDE |
| **Multi-node** | Platform node + tainted agent nodes; per-group placement (`auto` or pinned); arch-mixed (amd64/arm64) clusters |
| **GPU** | Per-group visible-device injection, MPS support, unified-memory (GB10-class) special handling, fully automatic inventory → label → profile pipeline |
| **Networking** | frp tunnels + public nginx entry; per-group public ports derived from the group index; subdomain reverse-proxy mappings |
| **Storage** | hostPath group trees, cross-node shared/interop directories (NFS), MinIO object storage with an in-platform browser, optional per-group disk quotas |
| **Monitoring** | 15 s fleet sampling (CPU/mem/GPU/disk/network) into SQLite; per-pod metrics API; EWMA-based k8s request auto-sizing |
| **Resilience** | Pressure-signal degradation, priority-based eviction, crash/OOM edge alerts, Web Push notifications, module-reboot scheduling |
| **Deploys** | Git push-to-deploy into pods (per-deploy webhook secrets), supervisord-managed processes inside each pod |
| **AI** | ReAct agent engine, permission-filtered tools, curated RAG knowledge base, per-page AI insights, per-pod assistant with completion push |
| **Billing (optional)** | Usage metering (GPU by VRAM + SM occupancy), two-layer wallet (personal → pod allocation), auto-suspend at zero balance |
| **Ops** | Audit log, 4-role permission model with pod-level owner/member, security scanning workbench, LLM-assisted pod profiling |

## Quick start

> Full walkthrough (relay setup, verification, troubleshooting): **[docs/install.md](docs/install.md)**

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env      # fill real values — see docs/configuration.md

curl -sfL https://get.k3s.io | sh -s - --node-name platform
sudo python3 scripts/deploy_roles.py install
sudo systemctl enable --now yatterra-web yatterra-fleet-sampler
# role topology (api/realtime/scheduler/router) is optional: sudo python3 scripts/deploy_roles.py activate

# first group, from the web UI (https://<public-host>:24000) or:
sudo python3 web/node_join.py add-group my-first-group --node auto

# add another machine later — one command:
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 --check
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519
```

`add-node` probes the machine over SSH (arch + GPU count), registers it in the fleet inventory
and node profiles, installs the k3s agent with a fixed node name, waits for `Ready`, then labels
and taints it. From that moment the platform treats it like any other node.

## Architecture

```
                         ┌───────────────────────────────┐
   students / admins ───▶│  relay host (public, frp+nginx)│  SSH :22xxx  Web :23xxx
        (browser, ssh,   │  one tunnel per group          │  GUI :24000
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

- The **platform node** runs the control plane (gunicorn + SocketIO) and all background daemons.
- **Agent nodes** carry a `yatterra/dedicated` NoSchedule taint — only groups pinned to them land there.
- **GPU visibility** is `NVIDIA_VISIBLE_DEVICES` env injection computed from node inventory ∩ the
  group's assigned GPU ids — not the device plugin.
- The **relay host** is the only public box; offline or frozen pods get a neutral fallback page.

Deep dive: **[docs/architecture.md](docs/architecture.md)** ·
GPU automation: **[docs/multi-node-and-gpu.md](docs/multi-node-and-gpu.md)**

## Documentation

| Guide | Contents |
|---|---|
| [Operations workflows](docs/workflows.md) | Scripts, deploy/rollback workflows and manual-window checklist |
| [Installation](docs/install.md) · [🇨🇳](docs/install.zh.md) · [🇭🇰](docs/install.hk.md) | Prerequisites, K3s + platform setup, relay configuration, verification, troubleshooting |
| [Configuration](docs/configuration.md) · [🇨🇳](docs/configuration.zh.md) · [🇭🇰](docs/configuration.hk.md) | Complete `.env` reference, port arithmetic, node profile layering |
| [Architecture](docs/architecture.md) · [🇨🇳](docs/architecture.zh.md) · [🇭🇰](docs/architecture.hk.md) | Components, data flows, core concepts, request lifecycle |
| [Multi-node & GPU automation](docs/multi-node-and-gpu.md) · [🇨🇳](docs/multi-node-and-gpu.zh.md) · [🇭🇰](docs/multi-node-and-gpu.hk.md) | Joining nodes, the inventory pipeline, placement, troubleshooting |
| [Operations](docs/operations.md) · [🇨🇳](docs/operations.zh.md) · [🇭🇰](docs/operations.hk.md) | Background services, monitoring, backups, billing, security, FAQ |

## Repository layout

| Directory | What it is | Details |
|---|---|---|
| `web/` | Control plane: Flask app + background daemons + frontend SPA | [web/README.md](web/README.md) |
| `web/api/` | REST API blueprints, one file per resource | [web/api/README.md](web/api/README.md) |
| `web/frontend/` | React + Vite SPA source and publish scripts | [web/frontend/README.md](web/frontend/README.md) |
| `web/middleware/` | API middleware (auth / CSRF / pagination / errors) | [web/middleware/README.md](web/middleware/README.md) |
| `web/tests/` | Backend unit tests | [web/tests/README.md](web/tests/README.md) |
| `harnesses/` | Per-user agent orchestration DAGs (runtime data) | [harnesses/README.md](harnesses/README.md) |
| `harnesses_public/` | Public orchestration store | [harnesses_public/README.md](harnesses_public/README.md) |
| `kb/` | RAG knowledge base sources for the AI assistant | [kb/README.md](kb/README.md) |
| `image/` | Group container image build | [image/README.md](image/README.md) |
| `manifests/` | Per-group Deployment YAML (generated) | [manifests/README.md](manifests/README.md) |
| `systemd/` | Copies of the background daemon units | [systemd/README.md](systemd/README.md) |
| `docs/` | Project guides (this table) and translated READMEs | — |

Runtime state files (top level, mostly root-owned 0600, contain credentials): `groups.json`
(group definitions — authoritative), `nodes.json` (node profiles), `remote_hosts.json` (fleet SSH
inventory), `agents.json`, `proxy_mappings.json`, `llm_providers.json`, `db_creds.json` /
`minio_keys.json`, `audit.log`, `.env`. **These are not documentation — editing them changes
behaviour.** Read the module's README first.

## Security model

- **Four roles** — super / admin / user / guest — with pod-level `owner`/`member` relations; the
  API surface is filtered per role and per permission, and `TOOL_PERMS` gates the AI agent's
  tools through the same permission system.
- **Credentials have no defaults** — everything secret comes from `.env` or the state files.
- **Group containers are non-root** (`cloud`, uid configurable), cgroup-limited, and see only the
  GPUs assigned to their group.
- **One public relay host**; every tunnel endpoint requires the group password; offline or frozen
  pods serve a neutral fallback page instead of a dangling port.
- **Audit trail** for every privileged action, plus a built-in security scanning workbench.

Details: [docs/operations.md](docs/operations.md#security).

## Roadmap

- [ ] First-boot provisioning script (`install.sh`) consolidating the K3s + systemd steps
- [ ] Multi-arch image publication (amd64 + arm64 group images)
- [ ] Group templates / marketplace (share a group blueprint across cohorts)
- [ ] REST API client SDKs generated from the blueprint docs
- [ ] Optional device-plugin mode alongside env injection

## Contributing

Bug reports and pull requests are welcome. For anything larger than a typo fix, please open an
issue first so the approach can be discussed. AI agents working on this repository should read
[SKILL.md](SKILL.md) first; module-level `README.md` / `SKILL.md` files exist for every
subsystem.

## Acknowledgements

YatTerra stands on [K3s](https://k3s.io), [Flask](https://flask.palletsprojects.com),
[React](https://react.dev), [frp](https://github.com/fatedier/frp),
[MinIO](https://min.io), [Qdrant](https://qdrant.tech) and the broader Kubernetes ecosystem.

## License

**CC BY-NC-SA 4.0** (Attribution — NonCommercial — ShareAlike). Commercial use is prohibited.
See [LICENSE](LICENSE).
