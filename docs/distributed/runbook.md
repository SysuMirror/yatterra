# 分布式控制面运行手册

## 当前拓扑（角色拆分）

```
公网/frps → 127.0.0.1:8090 yatterra-router (nginx)
              ├─ /socket.io/, /ws/ → 127.0.0.1:8091 yatterra-realtime (1 worker)
              └─ 其他               → 127.0.0.1:8092 yatterra-api (2 gthread workers)
独立进程：yatterra-scheduler（PostgreSQL singleton lease，单活）
```

- 服务单元：`yatterra-api`、`yatterra-realtime`、`yatterra-scheduler`、`yatterra-router`。
- 原 `yatterra-web` 保留为 legacy 回滚单元，当前已 stop + disable，避免重复后台线程。
- `YATTERRA_SECRET_KEY` 应存在于 `<root>/.env`（与现有 `secret.key` 同值），供多实例共享 session；
  `deploy_roles.py activate` 会在缺失时补写（需窗口确认）。
- PostgreSQL 库 `yatterra_control` 由 `scripts/provision_control_db.py` 创建并执行 `0001_init.sql`；
  连接配置在 `.env` 的 `YATTERRA_CONTROL_DB_*`。
- Scheduler 租约表：`singleton_lease`，键 `yatterra.scheduler`，60s TTL、每 20s 续租；失去租约立即退出由 systemd 重启为 standby。

## 安装/切换/回滚（均需维护窗口人工执行）

### 配置与模板

```bash
cp deploy/distributed/config.example.json deploy/distributed/config.json
chmod 600 deploy/distributed/config.json
# 编辑实际 root/python/gunicorn/nginx/端口/rendered_dir/探针/selector/可选 units
python3 scripts/deploy_roles.py install --render-all   # 只渲染校验全部模板，不写盘
python3 scripts/systemd_assets.py --check --json       # 只读漂移审计
```

- 配置缺失（含 `--config`/`YATTERRA_DEPLOY_CONFIG` 路径不存在）严格失败，绝不回退 example。
- `deploy_roles.py install` 只安装角色 + backup 6 个单元及配置 `units`/`extra_units` 显式列出的
  unit/drop-in；渲染前备份被覆盖文件到 `<unit-dir>/.yatterra-backups/<stamp>/`；
  `install`/`activate` **不自动 start 未授权服务**。
- 新增/缺失模板已入库：billing-settle、egip、feat-loop、fleet-sampler、maintenance、
  module-reboot(.service/.timer)、node-label-sync(.service/.timer)、pwa-alert-monitor/queue、
  req-estimator、usage-meter、legacy web；缺失 drop-in 模板：fleet-sampler `mysql.conf`、
  maintenance `probes.conf`、mihomo-guard `10-selector.conf`。

### 切换与回滚

```bash
sudo python3 scripts/deploy_roles.py install
sudo python3 scripts/deploy_roles.py activate
# 回滚到 legacy
sudo python3 scripts/deploy_roles.py rollback
```

回滚说明：
- `activate` 失败时自动停新角色并（若原先活跃）恢复 `yatterra-web`；不会自动删除控制库。
- 人工回滚若需连备份 timer 一并停用，逐项执行
  `sudo systemctl disable --now yatterra-state-backup.timer`（该 timer 的启停需窗口确认）。
- 检查 `http://127.0.0.1:8090/health`（legacy）或 `/healthz` + `/readyz` + `/.well-known/yatterra`
  （角色拓扑）。
- 恢复 systemd unit：停止相关 unit → 从 `<unit-dir>/.yatterra-backups/<stamp>/` 或
  `/etc/systemd/system` 备份恢复 → `systemctl daemon-reload` → 人工启动/验证。

## 备份、校验与恢复

```bash
sudo python3 scripts/backup_state.py --dry-run        # 审阅 include targets 清单，不写盘
sudo python3 scripts/backup_state.py                  # 生成 root-only 归档 + sidecar
sudo python3 scripts/backup_state.py --verify         # 校验最新归档（或传入 ARCHIVE 路径）
```

- 默认/timer 运行：SQLite 在线 backup API + integrity_check；归档与 sidecar 均 0600。
- 可通过 `--config`/`YATTERRA_STATE_BACKUP_CONFIG` 配置 include targets：`state`、`harnesses`、
  `kb_uploads`（uploads/uploads-public）、`podwatch_profiles`、`secret_key`（`web/secret.key`）、
  `readiness_secret`（`.readiness-secret`/`web/.readiness-secret`）、`release`
  （`.release`/`web/.release`）、`deploy_config`（`deploy/distributed/config.json`、
  `deploy/interconnect/config.json`）、`systemd_assets`（含 `*.template`；生产 host 模式含
  `/etc/systemd/system` 中 yatterra/mihomo/sse-/gpu-scheduler 单元与 drop-in）。
- 可选 `control_db_dump` 钩子：默认关闭；启用后命令 stdout 或 `{out}` 文件以 0600 写入
  `control-db/...` 并进入 `SHA256SUMS`；失败默认终止备份（`allow_failure` 可降级告警）。
- 首次完整备份与恢复演练必须在维护窗口人工确认：先 `--dry-run`，再执行并 `--verify`；
  恢复时停写、在干净目录解包、`sha256sum -c SHA256SUMS` + 外部 `.sha256` 校验后按服务逐项回填。
- 归档保留策略由 `backup_state.py` env/config 与 `retention_cleanup.py` 管理；实际 prune 需窗口。

## 互联/入口/证书/IPIP 与清理（手动窗口操作清单）

所有脚本默认 `--check`/dry-run，`--apply` 才写；先备份并确认回滚路径：

1. `relay_dns_sync.py --config <cfg> --check` → 审阅 nginx/CoreDNS diff →
   窗口内 `--apply`（锁 + 备份 + `nginx -t` + reload + 失败回滚）。
   frpc 模板用 `--render-frpc` 仅输出到 stdout 人工审阅；**不改 `/opt/frp`**。
2. `cert_sync.py --config <cfg> --check` → 确认证书/私钥/有效期 → 窗口内 `--apply`
   （锁 + 备份 + 校验 + reload + 回滚；失败写审计并触发配置的通知命令）。
3. `ipip_link.py --config <cfg> --role <role> --check` → 审阅命令计划 → 窗口内 `--apply`
   （锁 + 快照 + 只读校验 + 失败回滚）；`yatterra-egip.service` 启动时调用它。
4. `retention_cleanup.py --config <cfg>` dry-run 审阅候选（SPA staging 保留最近 N、
   backups 保留天数、自定义文件/目录规则）→ 备份后窗口内 `--apply`；`audit_log` 记录删除清单。
5. 手动且需审批的窗口项：frpc 管理面绑定 `127.0.0.1`、移除 `web-gui` 公网映射、关闭
   17500/2222、轮换 frpc token/SSH/sudo 凭据、NFS/fstab 挂载、GPU 驱动/CDI/MPS 与 Xid
   掉卡恢复、角色拓扑 `activate/rollback`、控制库迁移、证书续期、计费自动停机启用、
   生产残留清理。

## 常用检查

```bash
sudo systemctl status yatterra-api yatterra-realtime yatterra-scheduler yatterra-router
curl -fsS http://127.0.0.1:8090/healthz
curl -fsS http://127.0.0.1:8090/readyz
curl -fsS http://127.0.0.1:8090/.well-known/yatterra
sudo journalctl -u yatterra-api -u yatterra-realtime -u yatterra-scheduler -n 100 --no-pager
python3 scripts/systemd_assets.py --check --json
```

## 已知边界与下一阶段

1. API 多 worker 目前仍通过 router 的 session cookie 一致性哈希保持会话粘性；`agent_runs`、`rename_jobs`、`migrate_jobs`、`op_jobs` 等尚未迁入 `job_queue`，所以单 API worker 故障时进行中的内存任务仍会丢失。下一步按蓝图 P3/P4 接 `JobQueue` 和事件表。
2. Scheduler 已支持主备选主，但各后台循环仍以整套 scheduler 为单位，未按任务分片。
3. Realtime **每个进程**仍须 `workers=1`；可多副本水平扩展（见 `terminal-realtime-scale.md`）。
   已具备 `attachment_epoch` + Redis `lease_revoked` 广播；入口须按 `terminal_id` 一致性哈希。
4. 多机部署时，把 `yatterra-api` 和 `yatterra-realtime` 部署到其他节点，在统一的入口 upstream 中列多个 API 后端；`/socket.io` 需要连接粘性或按终端路由。`yatterra-scheduler` 可在多节点同时运行，由 PostgreSQL 租约保证单活。
5. 状态权威源仍以现有 JSON/SQLite/MySQL 为主；`control_db` 暂未接管 groups/deploys 写路径，避免无维护窗口直接双写造成 split-brain。
6. 备份已覆盖 `.sqlite3`、平台配置/脚本、可配置扩展资产与 SHA-256 清单并排除可重建的 `fleet_metrics.db`；仍需异地加密副本和恢复演练。
### Realtime 多副本（可选）

`router` 对 `/socket.io` 使用一致性哈希，例如按查询参数 `terminal_id`（前端 attach 时需带上）：

```nginx
upstream yatterra_realtime {
    hash $arg_terminal_id consistent;
    server 127.0.0.1:8091;
    server 127.0.0.1:8093;  # 第二副本
}
```

每个副本 `YATTERRA_REALTIME_INSTANCE` 必须唯一；registry 使用 MySQL + Redis。

