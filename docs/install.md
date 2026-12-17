# Installation guide

[English](install.md) · [简体中文](install.zh.md) · [繁體中文（香港）](install.hk.md)

End-to-end walkthrough for a production YatTerra deployment. The reference
topology is one **platform node**, one **relay host** (public), and any number
of **agent nodes** — but you can start with just the platform node and add the
rest later; every part degrades gracefully.

- Configuration reference: [configuration.md](configuration.md)
- After install: [operations.md](operations.md)

---

## 1. Prerequisites

### Platform node

| Requirement | Notes |
|---|---|
| OS | Any modern Linux that runs K3s (Ubuntu 22.04/24.04 tested) |
| Access | root or passwordless sudo |
| Python | 3.10+ (`python3 --version`) |
| Container runtime | K3s bundles containerd; Docker only needed for *building* the group image |
| `kubectl` | on PATH (the K3s installer provides it via `/usr/local/bin/kubectl`) |
| Outbound | GitHub + a container registry (or your mirror) for images |

### Relay host (optional but recommended)

- Any small public VM. It runs `frps` and an nginx reverse proxy; it does **not** run YatTerra.
- Open inbound TCP on the port ranges you plan to expose (see port arithmetic in
  [configuration.md](configuration.md#port-arithmetic)).
- Without a relay, all group endpoints stay LAN-only — everything else works.

### Optional

- An OpenAI-compatible LLM endpoint (for AI features — platform runs fine without)
- GPU machines with the NVIDIA driver + `nvidia-container-toolkit` installed
  (YatTerra injects `NVIDIA_VISIBLE_DEVICES`; it does not install drivers)

## 2. Install the platform

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env
```

`/srv/yatterra` is the path baked into the repo's systemd units. Using a
different root is fine — edit `WorkingDirectory=` / `ExecStart=` /
`EnvironmentFile=` in every unit you install.

### 2.1 Kubernetes (K3s)

```bash
curl -sfL https://get.k3s.io | sh -s - --node-name platform
mkdir -p ~/.kube && sudo cat /etc/rancher/k3s/k3s.yaml > ~/.kube/config  # as your admin user
kubectl get nodes    # should show `platform` Ready
```

Notes:

- `--node-name` matters: YatTerra matches nodes by name via the
  `yatterra/node` label. Pick a stable hostname.
- Disable the bundled Traefik/ServiceLB if you run your own ingress — the
  reference deployment exposes group NodePorts directly through the relay and
  runs no ingress inside the cluster:
  `curl -sfL | sh -s - --node-name platform --disable=traefik,servicelb`
- The platform expects to find kube access via `KUBECONFIG` or the default
  `/etc/rancher/k3s/k3s.yaml` (all shipped units set the latter).

### 2.2 Infrastructure services (namespace `platform-infra`)

The control plane expects MySQL, Redis, Qdrant and MinIO reachable in-cluster.
Deploy them into the namespace named by `YATTERRA_INFRA_NS` however you prefer
(Helm, manifests, docker-compose with a NodePort…). The only hard requirements:

- credentials match `.env` (see [configuration.md](configuration.md)),
- service names resolve from the `YATTERRA_GROUP_NS` namespace,
- data lives under `YATTERRA_DB_DATA_ROOT` / `YATTERRA_MINIO_DATA_ROOT`
  (hostPath) if you use the shipped layout.

### 2.3 Platform systemd units

```bash
sudo cp systemd/yatterra-*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now \
    yatterra-web yatterra-fleet-sampler \
    yatterra-node-label-sync.timer yatterra-req-estimator
```

Minimum viable set is `yatterra-web` + `yatterra-fleet-sampler`. Add the rest
as you need them — every unit is independent and documented in
[operations.md](operations.md#background-services).

### 2.4 Group image

Build and push the per-group container image:

```bash
cd image && sudo ./build.sh   # see image/README.md for variables
```

Set the resulting reference in `YATTERRA_GROUP_IMAGE`. Mirror it to a registry
reachable by *every* agent node — agent kubelets pull it on schedule.

### 2.5 Relay (optional)

On the relay host, run `frps` and an nginx reverse proxy that forwards:

- `<public>:24000` → platform web (tunneled)
- `<public>:22000+i` → group *i* SSH, `<public>:23000+i` → group *i* Web

The platform node runs `frpc` and rewrites the tunnel config itself whenever
groups change (`groups.py::rewrite_frpc`). Point `FRPC_ADMIN_*` and the
`YATTERRA_RELAY_HOST` / nginx entries in `.env` at your relay. See
`systemd/README.md` and the frp documentation for the server side.

## 3. Verify

```bash
# control plane
curl -s http://127.0.0.1:8090/health          # {"status": "ok"}
sudo journalctl -u yatterra-web -n 50 --no-pager

# cluster
kubectl -n clouds get pods                   # empty is fine
kubectl -n platform-infra get pods           # MySQL/Redis/Qdrant/MinIO Running

# sampling (after ~1 min)
sqlite3 web/fleet_metrics.db 'select host, ts, status from fleet_samples order by ts desc limit 5;'
```

## 4. Create the first group

From the web UI (`https://<public-host>:24000`) or:

```bash
sudo python3 web/node_join.py add-group my-first-group --node auto
```

Output includes the group's public ports and its generated password. Then:

```bash
kubectl -n clouds get pods                   # my-first-group Running
ssh cloud@<relay-host> -p 22001              # the group's SSH endpoint
```

## 5. Add an agent node

```bash
# dry-run first — probes the machine, prints the plan, changes nothing
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 --check

# join
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519
```

What the command does, in order:

1. SSH probe — `uname -m` and `nvidia-smi -L` → arch + GPU count (kind `auto`
   becomes `gpu` when cards are found).
2. Appends a `remote_hosts.json` entry — the fleet sampler picks the host up
   within 15 s.
3. Writes a profile into `nodes.json` — the control plane hot-reloads it.
4. Installs the k3s agent on the remote machine with a fixed `--node-name`
   (uses the platform's node token; `--server` tells the agent where the API
   listens — default `https://<platform LAN IP>:6443`).
5. Waits for `Ready`, then labels `yatterra/node=<name>` and taints
   `yatterra/dedicated=<name>:NoSchedule`.
6. From then on, GPU inventory is maintained automatically — see
   [multi-node-and-gpu.md](multi-node-and-gpu.md).

Requirements on the agent machine: outbound access to the platform's `6443`,
the k3s install script, and the image registry.

## 6. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `yatterra-web` fails, config looks empty | Units read `.env`; manual runs don't | `set -a; . web/env.sh; set +a` before manual invocations; never bypass `.env` in units |
| Group pod `Pending` forever | NodePort clash or missing image on the node | `kubectl describe pod`; check the image exists on agent registries |
| Group pod `RunContainerError: device error: N: unknown device` | Manifest generated before the node's GPU inventory was registered | Re-apply: `groups.apply_group()` with the running process env; the fix converges after the 5-min label sync |
| `nvidia-container-cli` fine but CUDA dies inside the pod on a unified-memory node | kubelet clobbers legacy device-cgroup eBPF rules | Profile the node as `unified` — injection switches to the CDI `nvidia.com/gpu=all` form |
| Fleet shows host offline | SSH probe failing | `ssh <user>@<host>` from the platform node; check `remote_hosts.json` credentials |
| metrics page empty | metrics-server not running in kube-system | Deploy/repair metrics-server; the platform only consumes `kubectl top` |

More in [operations.md](operations.md#faq).
