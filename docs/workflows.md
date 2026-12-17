# 操作工作流（代码优先）

本文件盘点 Yatterra 的日常手工操作，并说明哪些已经沉淀为仓库脚本、哪些仍需维护窗口人工确认。
所有脚本都从自身位置或 `YATTERRA_ROOT` 推导根目录，不依赖个人机器路径；主机差异写入 `.env`
或 `deploy/distributed/config.json`（参考 `config.example.json` / `.env.example`）。

## 已沉淀为代码/脚本

| 场景 | 入口 | 说明 |
|---|---|---|
| 角色单元渲染/安装 | `scripts/deploy_roles.py install` / `make deploy-install` | 从 `systemd/*.template` 和 `deploy/distributed/router.conf.template` 按配置渲染到 `/etc/systemd/system` 与 `<rendered_dir>/router.conf`，执行 `nginx -t` / `systemctl daemon-reload` |
| 切换到分布式角色拓扑 | `scripts/deploy_roles.py activate` / `make deploy-activate` | 停用 legacy，启动 api/realtime/scheduler/router 和备份 timer，并做 `/healthz` 探活 |
| 回滚到 legacy | `scripts/deploy_roles.py rollback` / `make deploy-rollback` | 停用新角色单元并恢复 `yatterra-web` |
| 控制库初始化/迁移 | `scripts/provision_control_db.py` / `make control-db-provision` | 通过 kubectl 幂等创建 PG role/database，写入 `.env`（已有密码不轮换），执行 `control_db.py migrate` |
| 平台状态备份 | `scripts/backup_state.py` / `make backup-now` | SQLite 使用在线 backup API + integrity_check；生成 SHA256SUMS 和外部校验文件；保留策略按 env |
| 组迁移 | `scripts/migrate_group.py GROUP NODE` | 通用 CLI，替代一次性 `_mig_*.py`；权重是否复制通过参数控制 |
| 组操作并发锁 | `web/groups.py::group_operation` | 跨进程 flock，锁文件落在 `<state-dir>/locks/` |
| 独立进程角色 | `web/run_{api,realtime,worker,scheduler}.py` | `YATTERRA_ROLE` 控制后台线程与旧 PTY 是否启用 |
| Scheduler 选主 | `web/scheduler_lease.py` + `run_scheduler.py` | PostgreSQL `singleton_lease` 60s TTL，standby 不启动循环 |
| 持久任务基础库 | `web/job_queue.py` / `web/outbox.py` / `web/migrations/control/` | PostgreSQL `SKIP LOCKED` claim、lease fencing、幂等 step、事件游标 |
| 前端类型检查/构建/发布 | `make frontend-typecheck` / `make spa-stage` / `web/frontend/scripts/publish_spa.py publish --staging PATH` | SPA 构建与发布必须走 staging |
| legacy 单进程平滑重载 | `scripts/reload_web.sh [release-id]` | 仅用于回滚后的 legacy 拓扑；角色拓扑用 `systemctl restart yatterra-api` 等 |
| 快速健康检查 | `curl -fsS http://127.0.0.1:8090/healthz`、`/readyz`、`/.well-known/yatterra` | router 入口 |

## 需要维护窗口/人工确认的步骤

这些步骤涉及权威状态双写、数据切换或全局基础设施，脚本只提供准备/校验，不自动切换：

1. **JSON/SQLite 权威状态迁入 PostgreSQL**：需要冻结写入、备份、dry-run 校验、切 `YATTERRA_STATE_BACKEND`，并按对应版本导回滚；蓝图见 `docs/distributed/architecture-blueprint.md` 第五节 P2–P4。
2. **多机 API/Realtime 扩容**：在目标节点安装同一代码与 `.env`/配置后运行 `deploy_roles.py install`；入口 LB 增加 API upstream，Realtime 需连接粘性/按终端路由；scheduler 可多机待命，由 PG lease 选主。
3. **数据库/入口高可用**：PG 主备与 PITR、MySQL 主从、Redis Sentinel、MinIO 版本化/对象锁、k3s 多 control-plane、relay 双节点/CoreDNS 多副本，需独立窗口逐项切换。
4. **备份恢复演练**：`backup_state.py` 只生成并校验归档。恢复需停写、在干净目录解包、用归档内 `sha256sum -c SHA256SUMS` 和外部 `.sha256` 校验后，按 `docs/distributed/runbook.md` 逐步回填并验证。
5. **凭证轮换**：`YATTERRA_SECRET_KEY`、组密码、部署 token、SSH/SSH key、数据库密码轮换会中断现有会话/调用方，需低峰窗口并准备双密钥过渡。
6. **生产残留清理**：测试 group、孤儿 snapshot、旧 release、旧 SQLite/JSON，必须先备份并人工复核清单。
7. **入口/证书/DNS 变更**：`nginx -t`、证书期限检查、TTL 预降、回滚配置就绪后才切换。
8. **计费 enforcement/单价/停机策略**：涉及真实扣费和停机，必须先在观察模式确认无误。

## 目录文档约定

- 每个源码/配置目录维护一个 `README.md`：说明职责、入口、配置边界和当前主要文件。
- 新增/移动文件时同步更新该目录 README；根目录 `README.md` 的目录表同步更新。
- 操作步骤优先写成 `scripts/` 下可 `--help` 的脚本或 `Makefile` target，再在本文登记；仅不可自动化的危险步骤保留人工 workflow。
- 主机相关值放 `.env`（示例 `.env.example`）或 `deploy/distributed/config.json`（模板 `config.example.json`），源码不写死节点名、个人路径、固定 IP。
