# Multi-node clusters & GPU automation

[English](multi-node-and-gpu.md) · [简体中文](multi-node-and-gpu.zh.md) · [繁體中文（香港）](multi-node-and-gpu.hk.md)

The design goal: **GPU inventory is discovered, never hand-maintained.**

## Joining a node

```bash
# dry-run: probes the machine, prints the full plan, changes nothing
sudo python3 web/node_join.py add-node NAME --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 --check

# join
sudo python3 web/node_join.py add-node NAME --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 \
    [--port 22] [--kind auto|cpu|gpu|unified] [--arch auto|amd64|arm64] \
    [--mounts /,/data] [--no-taint] [--server https://CONTROL_PLANE:6443]
```

What happens, in order:

1. **Probe** — `uname -m` + `nvidia-smi -L` over SSH. `--kind auto` becomes
   `gpu` when cards are found. Resulting plan: arch, `gpu_ids`, kind, mounts.
2. **`remote_hosts.json`** — fleet SSH entry (name = node name). The sampler
   starts probing within 15 s; the machine immediately appears in monitoring.
3. **`nodes.json`** — node profile (`gpu_ids`, `ssh_host`, `disk_mounts`,
   …). Hot-reloaded: the control plane uses it immediately.
4. **k3s agent install** — the remote machine runs the upstream install
   script with `--server` (control-plane API reachable *from that machine*)
   and `--node-name` fixed to the chosen name. Node names are identities:
   the `yatterra/node` label, fleet samples and profiles all key on them.
5. **Wait Ready → label + taint** — `yatterra/node=<name>` places groups;
   `yatterra/dedicated=<name>:NoSchedule` (default, `--no-taint` to skip)
   keeps unpinned pods off the new machine.
6. GPU inventory then flows through the pipeline below — no manual step.

Requirements on the agent machine: SSH reachable from the platform, sudo for
the install, outbound access to the control-plane `:6443`, the k3s install
script and the group-image registry. Mixed arch is fine (arm64 agents work;
make sure the image registry carries the right arch).

## Creating groups on nodes

```bash
sudo python3 web/node_join.py add-group my-group --node gpu-box-2 --gpus 0,1 --check
sudo python3 web/node_join.py add-group my-group --node gpu-box-2 --gpus 0,1 \
    [--cpu 8] [--mem 16] [--storage 100] [--image IMG] [--creator WHO]
```

Wraps `groups.create_group` with the environment loaded. `--node auto` lets
the scheduler place the pod (platform node, since agents are tainted);
`--node <name>` pins it with a nodeSelector. `--gpus` assigns device indices —
the pod's `NVIDIA_VISIBLE_DEVICES` = node inventory ∩ that assignment.

## The inventory pipeline

```
fleet_probe (15 s)            nvidia-smi -L: count, models, driver
      ▼
fleet_metrics.db              latest sample per host
      ▼
node_label_sync (5 min)
      ├─ k8s node labels      yatterra/gpu.count / gpu.models
      │                       (gate GPU-group nodeAffinity — Exists)
      └─ nodes.json gpu_ids   [0..N-1], hot-reloaded by the web process
                                ▼
                groups.py manifest: NVIDIA_VISIBLE_DEVICES = inventory ∩ assigned
```

Semantics are deliberately conservative:

| Probe result | Labels | `gpu_ids` |
|---|---|---|
| online, N > 0 GPUs | set to probed count + models | `[0..N-1]` |
| online, 0 GPUs | removed | `[]` |
| offline / probe failed | untouched | untouched |

A dead probe is not evidence the cards are gone; inventory is only *reduced*
by positive observation.

Practical consequences:

- **Add or replace cards** — do nothing. Labels and scheduling profiles
  converge within 5 minutes.
- **Card falls off the bus** (Xid 79 pattern: driver unbinds, `nvidia-smi`
  fails entirely) — recover with the usual PCI remove/rescan dance; the next
  sync round restores the registration automatically.
- **Wrong-count manifests heal** — any Deployment rendered before an
  inventory change gets corrected on its next `apply_group`.

## Node profile layering

See [configuration.md](configuration.md#node-profile-layering) for the full
key reference. The layers: `web/nodes.py` defaults ← `nodes.json` data file
(written by automation, hot-reloaded) ← `YATTERRA_NODES_JSON` env override.

Placement **aliases**: a profile with `k8s_node` is a logical bucket, not a
machine — e.g. an `"npu"` placement whose pods actually schedule on an amd64
box and reach the real accelerators over SSH from inside the pod.

## Unified-memory nodes (GB10-class)

Legacy `NVIDIA_VISIBLE_DEVICES=0` injection on such nodes gets its
device-cgroup eBPF rules clobbered by kubelet seconds after start — CUDA
then dies with `cudaErrorNotPermitted` and can wedge the whole node. Profiles
with `unified_memory: true` switch the injection to the CDI device name
`nvidia.com/gpu=all`, which lands in the OCI spec and survives. The
scheduler also sizes VRAM from `free -m` (system RAM == VRAM pool) instead
of `nvidia-smi`. Memory `limits` are hard constraints there — size them to
hold model weights plus activations.

## Troubleshooting

| Symptom | Diagnosis | Fix |
|---|---|---|
| `device error: N: unknown device` on start | Pod landed on a node where GPU index N doesn't exist (manifest predates placement/inventory) | Re-apply the group (`groups.apply_group` with running env); verify the nodeSelector with `kubectl get deploy -o yaml` |
| Node shows Ready but never gets GPU groups | No `yatterra/gpu.count` label | Check fleet sample for that host; label sync only labels hosts it can probe online |
| Whole node's CUDA wedges (unified-memory node) | eBPF rules clobbered on the legacy injection path | Migrate the profile to `unified_memory: true`; release GPU contexts, then let pods restart |
| `nvidia-smi` fails on the host entirely | Card fell off the bus (Xid 79) | `echo 1 > /sys/bus/pci/devices/<addr>/remove; echo 1 > /sys/bus/pci/rescan` — inventory re-registers itself next round |
| Agent installed but never Ready | Outbound `:6443` blocked or `--server` points at an address unreachable from the node | `kubectl get node -o json` / agent journal: `journalctl -u k3s-agent` on the node |
| Group pod Pending on a pinned node | Taint without matching toleration, or image missing for that arch | `kubectl describe pod` |

## Internal APIs used

`nodes.names() / valid() / profile() / k8s_node() / placement_yaml() /
gpu_ids(node, assigned) / visible_devices() / run_on() / ensure_home()` —
the single source of truth for node facts; `groups.py` and the API layer never
read profiles directly. Automation writes go through `nodes.update_profiles()`
(atomic tmp+rename, root-owned).
