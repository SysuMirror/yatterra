# Architecture

How the pieces fit. For "how do I run this", see [install.md](install.md).

## Component map

```
┌──────────────────────────── platform node ────────────────────────────┐
│  yatterra-web (gunicorn, 1 worker + SocketIO)                         │
│   ├─ Flask REST API  (web/api/*.py — one blueprint per resource)      │
│   ├─ SPA            (web/frontend → published to static/spa)          │
│   └─ background threads started in-worker                             │
│  fleet_sampler (15 s) ──► fleet_metrics.db ◄── req_loop · gpu_loop …  │
│  node_label_sync (5 min) ──► kubectl label + nodes.json               │
│  yatterra-web manages: groups.json · remote_hosts.json · nodes.json   │
└──────────────┬────────────────────────────────────────────────────────┘
               │ kubectl / k3s API
     ┌─────────┴──────────┐   ┌───────────────┐   ┌───────────────────┐
     │  platform-infra ns │   │  agent node   │   │  agent node (GPU) │
     │  MySQL Redis Qdrant│   │  (tainted)    │   │  (tainted)        │
     │  MinIO             │   │  group pods … │   │  group pods …     │
     └────────────────────┘   └───────────────┘   └───────────────────┘
```

## Core concepts

**Group** — the unit of tenancy. A record in `groups.json` holding name,
index, type, quotas, credentials, owners/members, optional GPU assignment and
node placement. `web/groups.py` renders it into a Deployment manifest
(`manifests/<name>.yaml`), the NodePort services, the frp tunnel entries and
the relay nginx config. The record is authoritative — everything else is
derived and can be regenerated from it.

**Node** — a machine in the cluster. Facts the scheduler needs live in a
*profile* (see [configuration.md](configuration.md#node-profile-layering)):
source defaults, overlaid by `nodes.json`, overlaid by env. Profiles resolve
two distinct things: *placement* (nodeSelector/toleration via
`nodes.placement_yaml`) and *GPU visibility*
(`nodes.gpu_ids(node, assigned) ∩ group assignment` → `NVIDIA_VISIBLE_DEVICES`).

**Fleet** — every machine the platform can SSH into for monitoring
(`remote_hosts.json`), plus the platform node itself as the `local` sample.
One shared probe (`fleet_probe.collect`) runs locally or over SSH; there is
deliberately no per-node collector code.

**Deploy** — a Git repository wired to a group. Pushes hit a webhook
(per-deploy secret, global fallback), which checks out into the pod and
restarts the process under the pod's supervisord.

**Agent / Harness** — the embedded AI: a ReAct engine (`agent.py`) with a
permission-filtered tool set, per-user orchestration DAGs (`harnesses/`), and
a curated RAG knowledge base (`kb/`, two Qdrant collections: public and ops).

**Wallet** — optional billing: personal balance → allocations to pods →
usage metering per pod (GPU priced by VRAM + SM occupancy) → auto-suspend at
zero. Each layer is independently disableable (set prices to zero, keep
metering, etc.).

## Request lifecycle (create a group)

```
CLI / UI
  → groups.create_group()          validate name, quotas, node, ports
  → nodes.ensure_home()            chown'd home dir pre-created on target node
  → hdd_quota.ensure()             optional loop-image /data volume
  → groups.apply_group()           render manifest → kubectl apply
  → state save (groups.json)       record is now authoritative
  → rewrite_frpc + reload_frpc     tunnel entries for the new ports
  → nginx_sync                     relay reverse-proxy entries
  → audit.record("create_group")
```

Every later edit (rename, resize, GPU reassignment, node move) follows the
same path: mutate the record → re-apply. Manifests are always regenerable.

## GPU inventory pipeline

```
fleet_probe (every 15 s, local or over SSH)
      │  nvidia-smi: count / models / util / VRAM / driver
      ▼
fleet_metrics.db (SQLite, single-writer via fleet_sampler flock)
      │
      ├─ monitoring UI / metrics API / gpu_stats  (read path)
      │
      └─ node_label_sync (every 5 min)
            ├─ kubectl label node  yatterra/gpu.count=N  yatterra/gpu.models=…
            │    gates GPU-group nodeAffinity (Exists) — a node with no
            │    label is never eligible for GPU groups
            └─ nodes.json  gpu_ids=[0..N-1]
                 hot-reloaded by the web process → drives
                 NVIDIA_VISIBLE_DEVICES on the next apply_group

conservative semantics:
  online + N>0   → write the probed truth
  online + N=0   → strip labels, empty gpu_ids (stop claiming dead devices)
  offline/probe-failed → touch nothing (a dead probe ≠ dead cards)
```

Why env injection instead of the device plugin: the injection form lets a
single physical GPU be shared by multiple groups (assignment ∩ inventory),
works on arm64/unified-memory appliances where the plugin path is brittle, and
on GB10-class nodes the CDI `nvidia.com/gpu=all` form survives kubelet
clobbering the legacy device-cgroup eBPF rules.

## Placement

- `node: auto` → no placement fields; the scheduler decides (taints keep
  agent nodes out unless explicitly tolerated).
- `node: <name>` → nodeSelector `yatterra/node=<k8s_node>` + matching
  toleration. Aliased placements (e.g. an "NPU" bucket that actually runs on
  an amd64 box) resolve through the profile's `k8s_node`.

This is also the fix for the classic "device error: N: unknown device"
incident: any manifest generated before a node's GPUs were inventoried (or
before the group was pinned) can float onto a machine with different GPU
numbering — re-applying the group with the current code regenerates it.

## Monitoring & resilience loops

| Loop | Cadence | Effect |
|---|---|---|
| fleet_sampler | 15 s | Host metrics → SQLite (host health, per-pod GPU, network/disk IO) |
| node_label_sync | 5 min | GPU inventory → labels + profiles |
| req_loop | ~min | EWMA of actual usage → patched k8s requests (bounded deadband) |
| gpu_loop | — | GPU pressure → migrate/evict group pods |
| pressure_writer / priority_kill | — | Host writes pressure files; pods degrade by PRIORITY tier |
| feat_loop / forecast | — | Time-series features → load forecast + deferrable queue admission |
| pwa_alerts | — | Pod crash/OOM edges → Web Push notifications |
| usage_meter | 1 s | Billing samples → usage_meter.db |
| podwatch | 10 min | Pod code diff → LLM profile maintenance + hygiene checks |

## Security model

Four roles (super / admin / user / guest) with pod-level owner/member. Every
API route is permission-gated; the AI agent's tools pass through the same
`TOOL_PERMS` filter, so the assistant can never act beyond the invoking
user's rights. Group containers run as a non-root user with cgroup limits and
see only assigned GPUs. The public surface is a single relay; audit logging
covers every privileged action, and an in-platform scanning workbench runs
static + LLM-assisted checks plus external pentest harnesses.
