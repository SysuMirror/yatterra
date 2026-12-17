# 操作工作流（代码优先）

本文件盘点 Yatterra 的日常手工操作，并说明哪些已经沉淀为仓库脚本、哪些仍需维护窗口人工确认。
所有脚本都从自身位置或 `YATTERRA_ROOT` 推导根目录，不依赖个人机器路径；主机差异写入 `.env`
或 `deploy/distributed/config.json`（参考 `config.example.json` / `.env.example`）。

## 已沉淀为代码/脚本

| 场景 | 入口 | 说明 |
|---|---|---|
| 角色单元渲染/安装 | `scripts/deploy_roles.py install` / `make deploy-install` | 按显式存在且校验通过的 `deploy/distributed/config.json` 渲染 role+backup 单元、显式配置的 `units`/`extra_units` 与 router 配置；配置缺失严格失败；不自动 start 未授权服务；覆盖前备份旧 unit |
| 渲染校验全部模板 | `scripts/deploy_roles.py install --render-all` | 只渲染 `systemd/**/*.template` 到内存校验无残留 `@TOKEN@`，不写盘 |
| systemd 资产漂移审计 | `scripts/systemd_assets.py --check --json` | 只读对比仓库静态 unit/drop-in + 渲染后模板与 `/etc/systemd/system`；绝不写盘/重载 |
| 切换到分布式角色拓扑 | `scripts/deploy_roles.py activate` / `make deploy-activate` | 停用 legacy，启动 api/realtime/scheduler/router 和备份 timer，并做 `/healthz` 探活；失败自动停新角色并恢复 legacy |
| 回滚到 legacy | `scripts/deploy_roles.py rollback` / `make deploy-rollback` | 停用新角色单元并恢复 `yatterra-web`（备份 timer 视窗口决定是否停止） |
| 控制库初始化/迁移 | `scripts/provision_control_db.py` / `make control-db-provision` | 通过 kubectl 幂等创建 PG role/database，写入 `.env`（已有密码不轮换），执行 `control_db.py migrate` |
| 平台状态备份 | `scripts/backup_state.py` / `make backup-now` | SQLite 在线 backup API + integrity_check；可配置 include targets（harnesses/kb uploads/podwatch profiles/secret.key/.readiness-secret/.release/deploy config/systemd assets）；可选控制库 dump 钩子；保留策略按 env/config |
| 备份清单预演 | `scripts/backup_state.py --dry-run` | 列出将纳入归档的文件清单与字节数，不创建 dest/lock/归档 |
| 备份归档校验 | `scripts/backup_state.py --verify [ARCHIVE]` | 校验外部 `.sha256`、tar 成员安全、内部 `SHA256SUMS` 逐文件哈希；省略路径取最新归档 |
| 内网 DNS / relay nginx 生成 | `scripts/relay_dns_sync.py --config ...` | 默认 `--check` 输出 nginx/CoreDNS diff；通用化原 `gen.py` 映射链；`--render-frpc` 仅 stdout；`--apply` 需锁+备份+`nginx -t`+reload+失败回滚 |
| 证书同步/检查 | `scripts/cert_sync.py --config ...` | 默认 `--check`；校验 PEM/密钥匹配/有效期；`--apply` 锁+备份+校验+reload+失败回滚+审计/通知；通用化原 `sync_cert.sh` |
| IPIP link/策略路由 | `scripts/ipip_link.py --config ... --role ROLE` | 默认 `--check` 打印命令计划；`--apply` 锁+快照+只读校验+失败回滚；通用化原 `yatterra-egip.sh` |
| 保留清理 | `scripts/retention_cleanup.py --config ...` | 默认 dry-run 统计；`--apply` 在锁内重扫后删除；支持 SPA staging 保留最近 N、旧 backups 保留天数、指定目录/文件规则；符号链接不跟随/不删除 |
| 组迁移 | `scripts/migrate_group.py GROUP NODE` | 通用 CLI，替代一次性 `_mig_*.py`；权重是否复制通过参数控制 |
| 组操作并发锁 | `web/groups.py::group_operation` | 跨进程 flock，锁文件落在 `<state-dir>/locks/` |
| 独立进程角色 | `web/run_{api,realtime,worker,scheduler}.py` | `YATTERRA_ROLE` 控制后台线程与旧 PTY 是否启用 |
| Scheduler 选主 | `web/scheduler_lease.py` + `run_scheduler.py` | PostgreSQL `singleton_lease` 60s TTL，standby 不启动循环 |
| 持久任务基础库 | `web/job_queue.py` / `web/outbox.py` / `web/migrations/control/` | PostgreSQL `SKIP LOCKED` claim、lease fencing、幂等 step、事件游标 |
| 前端类型检查/构建/发布 | `make frontend-typecheck` / `make spa-stage` / `web/frontend/scripts/publish_spa.py publish --staging PATH` | SPA 构建与发布必须走 staging |
| legacy 单进程平滑重载 | `scripts/reload_web.sh [release-id]` | 仅用于回滚后的 legacy 拓扑；角色拓扑用 `systemctl restart yatterra-api` 等 |
| 快速健康检查 | `curl -fsS http://127.0.0.1:8090/healthz`、`/readyz`、`/.well-known/yatterra` | router 入口 |

## 需要维护窗口/人工确认的步骤

这些步骤涉及权威状态双写、数据切换、全局基础设施或生产配置写入；脚本只提供准备/校验/回滚，
不自动切换。**本仓库的脚本从未自动对生产执行 apply。**

1. **互联资产首次配置与切换（frpc / relay nginx / 内网 DNS / 证书 / IPIP）**：
   - 先复制 `deploy/interconnect/config.example.json` 为 gitignored 配置（0600），密钥用 `env:` 引用；
   - 逐脚本 `--check` 审阅 diff/计划，先只读核对生产现状；
   - 备份生产 `/etc/nginx`、证书、`/opt/frp` 配置与路由表；
   - 在窗口内显式 `--apply`，verify 入口/`nginx -t`/证书到期/CoreDNS 解析/ip rule+route；
   - 回滚用脚本备份（`backup_dir` 时间戳文件）或 `/etc/nginx`、`/etc/frp` 原备份 + reload；
   - frpc 管理面强制 `webServer.addr=127.0.0.1`、移除 `web-gui` 公网映射、关闭 17500/2222 暴露、
     轮换 token/密码/SSH key、内部 ClusterIP 改 Service DNS：均为独立人工审批窗口，脚本不自动改 `/opt/frp`。
2. **systemd 资产补齐与漂移修复**：
   - `systemd_assets.py --check --json` 只读审计；需要安装的附加 unit/drop-in 先写入
     `deploy/distributed/config.json` 的 `units`/`extra_units`（不要默认全量 start）；
   - `deploy_roles.py install` 前备份 `/etc/systemd/system`（脚本也会备份被覆盖文件）；
     安装后 `daemon-reload`；启动/停止服务需人工按窗口执行；
   - 回滚：停止新 unit、恢复 `.yatterra-backups` 或 `/etc/systemd/system` 备份 + `daemon-reload`。
3. **JSON/SQLite 权威状态迁入 PostgreSQL**：需要冻结写入、备份、dry-run 校验、切
   `YATTERRA_STATE_BACKEND`，并按对应版本导回滚；蓝图见 `docs/distributed/architecture-blueprint.md` 第五节 P2–P4。
4. **多机 API/Realtime 扩容**：在目标节点安装同一代码与 `.env`/配置后运行 `deploy_roles.py install`；
   入口 LB 增加 API upstream，Realtime 需连接粘性/按终端路由；scheduler 可多机待命，由 PG lease 选主。
5. **数据库/入口高可用**：PG 主备与 PITR、MySQL 主从、Redis Sentinel、MinIO 版本化/对象锁、k3s 多 control-plane、
   relay 双节点/CoreDNS 多副本，需独立窗口逐项切换。
6. **备份首次完整运行与恢复演练**：先 `backup_state.py --dry-run` 审阅清单（确认 harnesses/kb uploads/
   podwatch profiles/secret.key/.readiness-secret/.release/deploy config/systemd assets 覆盖符合预期）；
   再在窗口跑首次完整备份并用 `--verify` 校验；需要控制库 dump 时在备份配置中启用
   `control_db_dump` 钩子并先手工演练。恢复需停写、在干净目录解包、`sha256sum -c SHA256SUMS` +
   外部 `.sha256` 校验后，按 `docs/distributed/runbook.md` 逐步回填并验证。
7. **凭证轮换**：`YATTERRA_SECRET_KEY`、组密码、部署 token、SSH/SSH key、数据库密码、frp token 轮换会中断
   现有会话/调用方，需低峰窗口并准备双密钥过渡。
8. **生产残留/保留清理**：`retention_cleanup.py --check` 先 dry-run 统计（SPA staging 最近 N 个 release、
   旧 backups 保留天数、自定义目录/文件规则）；确认清单并备份后 `--apply` 才删除；符号链接不删；
   清理审计写入配置的 `audit_log`；回滚只能关闭任务/恢复未删项，删除不可逆。
9. **入口/证书/DNS 续期**：`cert_sync.py --check` 看有效期与差异，续期/同步/`nginx -t`/reload 需窗口，
   TTL 预降与回滚备份就绪后才切换。
10. **计费 enforcement/单价/停机策略**：涉及真实扣费和停机，必须先在观察模式确认无误。

## 目录文档约定

- 每个源码/配置目录维护一个 `README.md`：说明职责、入口、配置边界和当前主要文件。
- 新增/移动文件时同步更新该目录 README；根目录 `README.md` 的目录表同步更新。
- 操作步骤优先写成 `scripts/` 下可 `--help` 的脚本或 `Makefile` target，再在本文登记；仅不可自动化的危险步骤保留人工 workflow。
- 主机相关值放 `.env`（示例 `.env.example`）或 `deploy/distributed/config.json`（模板 `config.example.json`），
  互联/入口配置模板在 `deploy/interconnect/`；源码不写死节点名、个人路径、固定 IP。

## 新节点加入标准流程

1. 在目标机准备 SSH key、passwordless sudo（`sudo -n true`）、k3s 所需端口与存储挂载。
2. 设置部署环境：
   - `YATTERRA_K3S_SERVER=https://<control-plane>:6443`（或传 `--server`；禁止回落到 kubeconfig 的 `127.0.0.1`）
   - `YATTERRA_K3S_TOKEN_FILE`（默认 `/var/lib/rancher/k3s/server/node-token`）
   - `YATTERRA_INTEROP_ROOT` / `YATTERRA_SHARED_ROOT` / `YATTERRA_GROUP_DATA_ROOT`
3. 先只读计划：

```bash
python3 web/node_join.py add-node NODE --host NODE.example --user deploy \
  --identity-file ~/.ssh/id_ed25519 --server https://CONTROL:6443 --check
```

4. 去掉 `--check` 执行；脚本会先探测 SSH/arch/GPU/`sudo -n`，再经 stdin 投递 join token（不进 argv），等待 Ready、写入/校验 label/taint、准备配置的 hostPath 根目录，最后才原子更新 `remote_hosts.json`/`nodes.json`。失败不会污染本地状态文件。
5. `remote_hosts.json` 默认存 `identity_file`，不落密码；旧密码模式可用 `--password-stdin`（绝不放命令行），确需持久化才显式 `--store-password`。
6. 节点互联（frpc/frpc admin URL、平台本地端口、interop/shared 根）通过 `.env` / `deploy/distributed/config.json`
   与 `deploy/interconnect/config.json` 配置，源码不写死。

### 仍需人工/维护窗口的节点/互联步骤

- SSH key 分发、关闭密码登录、sudoers 收口、现有明文 `remote_hosts.json` 密码轮换与迁移。
- frpc admin 仅绑定 `127.0.0.1`、关闭公网管理端口、relay nginx/CoreDNS/证书同步、IPIP 路由切换：
  脚本已通用化入库（`relay_dns_sync.py` / `cert_sync.py` / `ipip_link.py`），但 apply 必须在窗口内人工执行，
  并先备份 + `--check` + verify + 准备回滚。
- NFS/fstab 挂载、firewall、k3s agent 卸载/节点摘除、GPU 驱动/CDI/MPS 安装与 Xid 掉卡恢复。
- 现有节点迁移前的双状态根审计（`YATTERRA_ROOT` 应明确指向一个根；不要同时写 `/srv/yatterra` 与 `/opt/yatterra`）。
