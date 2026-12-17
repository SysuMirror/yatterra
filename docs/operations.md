# Operations guide

Day-2 operations: services, monitoring, backups, billing, security, FAQ.

> Related entry points: [Operations workflows](workflows.md) · [Distributed control plane](distributed/README.md) · [Distributed runbook](distributed/runbook.md) · [Configuration reference](configuration.md).
>
> Translation sync: [operations.zh.md](operations.zh.md) and [operations.hk.md](operations.hk.md) mirror this page; `workflows.md` and `distributed/*` are English-only. When changing commands, scripts or environment variables here, update both translations and their sync note.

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
# after backend changes: locked USR2 reload (new readiness before old TERM)
cd /opt/yatterra/web && sudo ../scripts/reload_web.sh "$(date -u +%Y%m%dT%H%M%SZ)"
sudo journalctl -u yatterra-web -n 50 --no-pager
curl --noproxy '*' -s http://127.0.0.1:8090/health

# after frontend changes
cd web/frontend && npm run build:stage && sudo npm run publish:spa -- --staging <output>

# unit tests
PYTHONPATH=/opt/yatterra/web python3 -m unittest discover -s /opt/yatterra/web/tests -v

# manual module invocation (always)
set -a; . web/env.sh; set +a

# re-render a group after code/manifest changes (regenerates placement,
# GPU injection, hostPaths from the authoritative record)
python3 -c "import groups; groups.apply_group(groups.load_state()['groups']['NAME'])"
```

### Web generation reloads

`scripts/reload_web.sh [release-id]` takes a host lock, validates the Gunicorn
configuration/import, writes the release marker, sends USR2 only to the systemd
supervisor MainPID, and polls the local-secret-protected `/internal/readiness` endpoint.
A small subreaper supervisor is the stable systemd MainPID. Installed Gunicorn
forks a new master that inherits the listener while the old master/worker
continue serving; the supervisor adopts the new master when the old one exits. Only the expected release plus a distinct,
stable new master and worker permits cutover: the script TERMs the old master
and waits for it to drain, leaving the new generation active. A failed new
generation has its new master terminated without restarting the service or
signalling the old generation; the previous release marker is restored.
`graceful_timeout=120` bounds old-request drain.
The listener remains available across USR2, but Socket.IO clients reconnect;
tmux/recovery preserves terminal state, while in-memory AI runs and legacy PTY
attachments do not migrate. Use `systemctl restart` only for disaster recovery.
The readiness secret and release marker are local files under `web/`
(`.readiness-secret`, mode 600, and `.release`); never expose them publicly.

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

Automated snapshots use `scripts/backup_state.py` (`make backup-now`), which
creates `yatterra-state-*.tar.gz` + `.sha256` + `SHA256SUMS` (SQLite via the
online backup API; `.env`, `.release`, top-level state, `web/*.db`, systemd
units, scripts and local nginx/frp configs included; `fleet_metrics.db`,
`.spa-staging`, `node_modules` and lock/temp files excluded). Retention is
controlled by `YATTERRA_STATE_BACKUP_KEEP_DAYS` (default 14), destination by
`YATTERRA_STATE_BACKUP_DIR`, and host config inclusion by
`YATTERRA_STATE_BACKUP_HOST_CONFIGS` (`auto` by default). The
`yatterra-state-backup.service` / `.timer` templates run daily at 02:47 with
up to 10 minutes of random delay and are installed by `deploy_roles.py install`
(timer enabled by `activate`). Validate archives with `sha256sum -c SHA256SUMS`
before restoring; full steps are in [distributed/runbook.md](distributed/runbook.md).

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

## Runtime SQLite → shared MySQL migration

The seven runtime stores (`terminal`, `fleet`, `scan`, `pwa_alerts`,
`maintenance`, `usage`, `feature`) can use the existing `platform-infra/mysql`
service. SQLite remains the default until a store is explicitly cut over;
Redis remains cache/messaging infrastructure, not durable relational storage.

Use `YATTERRA_DB_BACKEND=mysql` for all stores, or override one store with
`YATTERRA_<STORE>_BACKEND=sqlite|mysql`. `YATTERRA_MYSQL_DATABASE` optionally
selects a database (default: the platform `yatterra` database). Credentials
come from the existing `db.conf`/service discovery; never put them in unit
files or logs. Runtime tables use the `rt_` prefix.

**Cut over one store at a time.** Pre-copy large stores while they still run,
then stop every writer for that store (including web background threads).
Run the dry-run, then apply the import:

```sh
set -a; . /opt/yatterra/.env; set +a
cd /opt/yatterra/web
python3 scripts/migrate_runtime_sqlite.py fleet
python3 scripts/migrate_runtime_sqlite.py fleet --apply
python3 scripts/smoke_runtime_mysql.py   # isolated DB only; see script header
```

The importer uses SQLite's backup API (including committed WAL data), stores
a mode-0600 backup plus SHA-256 under `/opt/yatterra/backups/runtime-sqlite`,
and validates source primary keys. It is idempotent but does not delete
destination-only rows. Set the selected backend in the service environment,
restart readers before the single writer, and verify business state before
moving to the next store. Restart `yatterra-web` after all backend changes so
its in-process alert/scan/maintenance threads also reload configuration.

**Rollback:** before MySQL accepts writes, restore the SQLite backend and
restart. After MySQL accepts writes, do not simply flip back: stop writers,
export/replay all intervening inserts, updates and deletes, validate, then
restore. Keep the SQLite backups throughout the observation window.

## Shared MySQL performance baseline

- `platform-infra/mysql` uses a 512 MiB InnoDB buffer pool (requests 512 MiB,
  limit 1 GiB) and a Recreate rollout because the data directory is a
  single-Pod hostPath. Apply configuration changes through the Deployment args.
- Slow queries are recorded in `mysql.slow_log` for statements over 1 second.
  Review with `SELECT sql_text, COUNT(*), AVG(query_time), SUM(query_time),
  SUM(rows_examined), SUM(rows_sent) FROM mysql.slow_log GROUP BY sql_text
  ORDER BY SUM(query_time) DESC LIMIT 20;`. Rotate the table periodically.
- Online index additions use `ALGORITHM=INPLACE, LOCK=NONE` during normal
  operation. Runtime stores must keep corresponding indexes in their DDL so
  newly provisioned databases have the same query plans.
- Alert retention runs at most hourly by default
  (`YATTERRA_ALERT_CLEANUP_INTERVAL=3600`), independently of the 15-second
  monitoring loop. Tune retention and scan limits together.

## Shared platform service hardening and embedded capacity views

The `platform-infra` services are single-replica, hostPath-backed Deployments.
Their manifests live in `web/{db_svc,minio_svc,clickhouse_svc,kafka_svc}.py`; keep
live Deployments reconciled with those sources when applying updates. Use
`Recreate` for these workloads: two Pods must never share one hostPath data
directory. Restarts are therefore intentional short outages, performed one
service at a time.

| Service | Memory request | Memory limit | Probe ports |
| --- | ---: | ---: | --- |
| MySQL | 512Mi | 1Gi | 3306 |
| Redis | 64Mi | 512Mi | 6379 |
| PostgreSQL | 256Mi | 1Gi | 5432 |
| Qdrant | 512Mi | 2Gi | 6333 |
| MinIO | 256Mi | 2Gi | 9000 |
| Kafka | 1Gi | 2Gi | 9092 |
| ClickHouse | 4Gi | 6Gi | 8123 |

Redis is capped at 256 MiB with `noeviction`. It holds login/session keys, so
automatic eviction would log users out. Monitor used memory and headroom; do not
silently change the eviction policy. Database, Kafka and ClickHouse query
helpers read credentials from the Pod environment rather than placing passwords
in process arguments.

`GET /api/infra/platform-capacity` (permission `infra.host.view`) backs the
existing Storage (`/infra/storage`) and Databases (`/infra/databases`) pages. It reports Kubernetes requests/limits, live usage,
service-specific logical bytes, and host filesystem capacity. Logical service
bytes and physical disk usage are different measurements. Services sharing a
host mount share one capacity total; the embedded views must not add that total once
per service. Missing metrics are `null`/unknown, not zero. The collector is
cached for 30 seconds with bounded per-service timeouts and single-flight
execution. A failed service does not hide healthy services.
