# Operations guide

Day-2 operations: services, monitoring, backups, billing, security, FAQ.

## Background services

Unit copies live in [`systemd/`](../systemd/README.md); the live copies are in
`/etc/systemd/system/`. All load `<root>/.env` via `EnvironmentFile`.

| Unit | Entry point | Role |
|---|---|---|
| `yatterra-web` | `web/app.py` (gunicorn, 1 worker — SocketIO stickiness) | Management UI + REST API + in-worker background threads |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | Multi-host metrics → SQLite (single writer, flock-guarded) |
| `yatterra-node-label-sync` | `web/node_label_sync.py` (timer, 5 min) | GPU inventory → node labels + `nodes.json` profiles |
| `yatterra-req-estimator` | `web/req_loop.py` | EWMA request auto-sizing with deadband |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU pressure migration / eviction |
| `sse-pressure-writer` | `web/pressure_writer.py` | Host pressure signal files (hostPath, root) |
| `sse-priority-kill` | `web/priority_kill.py` | Eviction by PRIORITY tier |
| `yatterra-usage-meter` | `web/usage_meter.py` | Billing samples (1 s) |
| `yatterra-pwa-alert-monitor` / `-queue` | `web/pwa_alerts.py` | Pod crash/OOM edges → Web Push |
| `yatterra-module-reboot` | `web/module_reboot.py` (timer) | Schedule a safe reboot when the NVIDIA module lags the installed driver |
| `yatterra-feat-loop` | `web/feat_loop.py` | Time-series features (`features.db`) |
| `mihomo-guard` | `host/mihomo-guard` (timer) | Host proxy watchdog (optional) |

Every unit is independent — run the subset you need.

## Common procedures

```bash
# after backend changes
sudo systemctl restart yatterra-web
sudo journalctl -u yatterra-web -n 50 --no-pager
curl -s http://127.0.0.1:8090/health

# after frontend changes
cd web/frontend && npm run build:stage && sudo npm run publish:spa -- --staging <output>

# unit tests
PYTHONPATH=/srv/yatterra/web python3 -m unittest discover -s /srv/yatterra/web/tests -v

# manual module invocation (always)
set -a; . web/env.sh; set +a

# re-render a group after code/manifest changes (regenerates placement,
# GPU injection, hostPaths from the authoritative record)
python3 -c "import groups; groups.apply_group(groups.load_state()['groups']['NAME'])"
```

## Monitoring

- Fleet dashboard in the web UI: per-host CPU/mem/GPU/disk/network, refreshed
  from `fleet_metrics.db` (15 s samples).
- Per-pod metrics: `kubectl top pod` via metrics-server — keep metrics-server
  healthy in `kube-system` or pod pages go blank.
- Alerts: pod crash/OOM *edge* detection (no re-spam while a pod stays down),
  pressure bursts (armed/calmed gate rather than a fixed cooldown), Web Push
  to the per-user notification center.
- AI: per-page insight summaries are background-precomputed and cached;
  podwatch maintains a per-pod project profile from code diffs every 10 min.

## Backups

| What | Where | Notes |
|---|---|---|
| Group definitions | `groups.json` | Authoritative — everything k8s-side regenerates from it |
| Node profiles | `nodes.json` | Small; also regenerable from probes for GPUs (manual keys like `mps`, `cuda_host` are not) |
| Fleet SSH inventory | `remote_hosts.json` | Contains passwords — restrict the backup |
| Group data | `YATTERRA_GROUP_DATA_ROOT` | Your rsync/restic policy |
| Databases | MySQL dumps + `fleet_metrics.db`, `usage_meter.db`, `features.db` | SQLite files: copy with the writer stopped or use `.backup` |
| Secrets | `.env`, `db_creds.json`, `minio_keys.json`, `webhook.conf` | chmod 600; never into the repo |

Disaster recovery sketch: restore `.env` + state files + data roots on a fresh
host, reinstall units, `kubectl apply` of every manifest in `manifests/`
(or just loop `groups.apply_group` over the restored `groups.json`).

## Billing (optional)

Two layers: **personal wallet** → allocations to pods → per-pod metering.
GPU time is priced by VRAM + SM occupancy; storage by usage-tree size
(refresh interval `YATTERRA_STORAGE_INTERVAL` — the tree walk is expensive,
don't lower it). Auto-suspend on exhausted balance is opt-in
(`YATTERRA_BILLING_AUTO_SUSPEND`); frozen pods serve a "resource frozen"
fallback page and can be restored via the admin accounts API. Prices can be
set to zero while keeping metering — useful for cost reporting without
charging anyone.

## Security

- Roles: super / admin / user / guest; pod-level owner/member; per-permission
  API filtering; AI tools pass the same `TOOL_PERMS` gate.
- Audit log covers privileged actions; notification history is per-user.
- The scanning workbench (`/ops/scan`) runs static checks, LLM-assisted
  review and external pentest harnesses; automated remediation has an
  off/tiered/all switch with a cooldown.
- Hardening expectations for agents: SSH key auth (passwords disabled),
  fail2ban or CrowdSec, firewalls limiting node-to-node exposure, and no
  shared root across machines.

## FAQ / troubleshooting

**Pod page metrics are blank.** metrics-server is down/unpullable. Fix the
image (mirror it) — the platform only consumes `kubectl top`.

**`RunContainerError … device error: N: unknown device`.** Stale manifest —
see [multi-node-and-gpu.md](multi-node-and-gpu.md#troubleshooting).

**Group pod lands on the wrong node.** Either the group is `auto` (taints
should keep it on the platform node — check the taint) or the manifest
predates the current code. Re-apply the group.

**Manual module run wrote hostPaths to `/srv/data/groups` instead of my data
root.** The process didn't load `.env`. Always `set -a; . web/env.sh; set +a`
first.

**Web UI up but AI features dead.** LLM provider credentials/endpoint
(`llm_providers.json` or `LLM_API_KEY`). Check `sudo journalctl -u
yatterra-web | grep -i llm`.

**A node vanished from monitoring.** Its SSH probe is failing — credentials
changed, host moved. `remote_hosts.json` entry is the source; GPU labels stay
as-is while the probe is down (by design).

**Fleet sampling stopped for everyone.** The sampler holds a flock on the DB;
a stale lock from a crashed run clears on the next cycle. If the DB itself is
corrupt, stop the sampler, `.backup` what's readable, remove and let it
recreate.
