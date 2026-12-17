# 分布式控制面首期运行手册

## 当前拓扑（WZ8 单机角色拆分，已上线）

```
公网/frps → 127.0.0.1:8090 yatterra-router (nginx)
              ├─ /socket.io/, /ws/ → 127.0.0.1:8091 yatterra-realtime (1 worker)
              └─ 其他               → 127.0.0.1:8092 yatterra-api (2 gthread workers)
独立进程：yatterra-scheduler（PostgreSQL singleton lease，单活）
```

- 服务单元：`yatterra-api`、`yatterra-realtime`、`yatterra-scheduler`、`yatterra-router`。
- 原 `yatterra-web` 保留为 legacy 回滚单元，当前已 stop + disable，避免重复后台线程。
- `YATTERRA_SECRET_KEY` 已写入 `/opt/yatterra/.env`（与现有 `secret.key` 同值），供多实例共享 session。
- PostgreSQL 库 `yatterra_control` 已创建并执行 `0001_init.sql`；连接配置在 `.env` 的 `YATTERRA_CONTROL_DB_*`。
- Scheduler 租约表：`singleton_lease`，键 `yatterra.scheduler`，60s TTL、每 20s 续租；失去租约立即退出由 systemd 重启为 standby。

## 回滚到 legacy

```bash
sudo systemctl stop yatterra-router yatterra-realtime yatterra-api yatterra-scheduler
sudo systemctl enable --now yatterra-web
```

检查 `http://127.0.0.1:8090/health` 与 `/.well-known/yatterra`（role=legacy）。回滚不会删除 `yatterra_control` 数据库。

## 常用检查

```bash
sudo systemctl status yatterra-api yatterra-realtime yatterra-scheduler yatterra-router
curl -fsS http://127.0.0.1:8090/healthz
curl -fsS http://127.0.0.1:8090/readyz
curl -fsS http://127.0.0.1:8090/.well-known/yatterra
sudo journalctl -u yatterra-api -u yatterra-realtime -u yatterra-scheduler -n 100 --no-pager
```

## 已知边界与下一阶段

1. API 多 worker 目前仍通过 router 的 session cookie 一致性哈希保持会话粘性；`agent_runs`、`rename_jobs`、`migrate_jobs`、`op_jobs` 等尚未迁入 `job_queue`，所以单 API worker 故障时进行中的内存任务仍会丢失。下一步按蓝图 P3/P4 接 `JobQueue` 和事件表。
2. Scheduler 已支持主备选主，但各后台循环仍以整套 scheduler 为单位，未按任务分片。
3. Realtime 仍是单 worker（符合当前内存 PTY 约束）；跨节点终端需要 P5 的 attachment fencing 与连接路由。
4. 多机部署时，把 `yatterra-api` 和 `yatterra-realtime` 部署到其他节点，在统一的入口 upstream 中列多个 API 后端；`/socket.io` 需要连接粘性或按终端路由。`yatterra-scheduler` 可在多节点同时运行，由 PostgreSQL 租约保证单活。
5. 状态权威源仍以现有 JSON/SQLite/MySQL 为主；`control_db` 暂未接管 groups/deploys 写路径，避免无维护窗口直接双写造成 split-brain。
6. 备份已覆盖 `.sqlite3`、平台配置/脚本、SHA-256 清单并排除可重建的 `fleet_metrics.db`；仍需异地加密副本和恢复演练。
