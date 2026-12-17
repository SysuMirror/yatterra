# 运维指南（简体中文）

[English](operations.zh.md) · [简体中文](operations.zh.md) · [繁體中文（香港）](operations.hk.md)

Day-2 运维：服务、监控、备份、计费、安全、FAQ。

> 入口：[操作工作流](workflows.md) · [分布式控制面](distributed/README.md) · [分布式运行/回滚手册](distributed/runbook.md) · [配置参考](configuration.zh.md)

## 后台服务

unit 副本在 [`systemd/`](../systemd/README.md)；生效副本在
`/etc/systemd/system/`。全部经 `EnvironmentFile` 加载 `<root>/.env`。

| Unit | 入口 | 职责 |
|---|---|---|
| `yatterra-web` | `web/app.py`（gunicorn，1 worker —— SocketIO 粘性） | 管理 UI + REST API + worker 内后台线程 |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | 多主机指标 → SQLite（单写者，flock 保护） |
| `yatterra-node-label-sync` | `web/node_label_sync.py`（timer，5 min） | GPU 库存 → 节点标签 + `nodes.json` profile |
| `yatterra-req-estimator` | `web/req_loop.py` | 带死区的 EWMA request 自动定容 |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU 压力迁移 / 驱逐 |
| `sse-pressure-writer` | `web/pressure_writer.py` | 宿主机压力信号文件（hostPath，root） |
| `sse-priority-kill` | `web/priority_kill.py` | 按 PRIORITY 档驱逐 |
| `yatterra-usage-meter` | `web/usage_meter.py` | 计费样本（1 s） |
| `yatterra-pwa-alert-monitor` / `-queue` | `web/pwa_alerts.py` | pod 崩溃/OOM 边沿 → Web Push |
| `yatterra-module-reboot` | `web/module_reboot.py`（timer） | NVIDIA 内核模块落后于已装驱动时安排安全重启 |
| `yatterra-feat-loop` | `web/feat_loop.py` | 时序特征（`features.db`） |
| `mihomo-guard` | `host/mihomo-guard`（timer） | 宿主机代理看门狗（可选） |

每个 unit 相互独立 —— 跑你需要的子集即可。

## 常用操作

```bash
# 后端改动之后（legacy 单进程：锁 USR2 平滑重载；仅灾难恢复才用 systemctl restart）
cd /srv/yatterra/web && sudo ../scripts/reload_web.sh "$(date -u +%Y%m%dT%H%M%SZ)"
# 分布式角色拓扑才执行：重启对应 unit（api / realtime / scheduler）
# sudo systemctl restart yatterra-api
sudo journalctl -u yatterra-web -n 50 --no-pager
curl --noproxy '*' -s http://127.0.0.1:8090/health
curl --noproxy '*' -s http://127.0.0.1:8090/healthz
curl --noproxy '*' -s http://127.0.0.1:8090/readyz
curl --noproxy '*' -s http://127.0.0.1:8090/.well-known/yatterra

# 前端改动之后（类型检查 + staging 构建/发布）
cd web/frontend && npx tsc --noEmit
cd web/frontend && npm run build:stage && sudo npm run publish:spa -- --staging <output>

# 单元测试
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s web/tests -q   # 或 make test
PYTHONPATH=/srv/yatterra/web python3 -m unittest discover -s /srv/yatterra/web/tests -v

# 手动调模块（永远如此）
set -a; . web/env.sh; set +a

# 代码/manifest 改动后重渲染某个组（从权威记录重新生成落位、
# GPU 注入、hostPath）
python3 -c "import groups; groups.apply_group(groups.load_state()['groups']['NAME'])"

# 分布式/备份/控制库脚本（详见 workflows.md）
sudo python3 scripts/deploy_roles.py status
sudo python3 scripts/backup_state.py           # 或 make backup-now
sudo python3 scripts/provision_control_db.py   # 或 make control-db-provision
```

### Web 代际平滑重载

`scripts/reload_web.sh [release-id]` 只用于 legacy `yatterra-web` 拓扑：加宿主锁、校验 Gunicorn 配置/导入、写 release marker，只向 systemd 拉起的 MainPID 发 USR2，并轮询受本地 secret 保护的 `/internal/readiness`。新的 Gunicorn master 继承监听后，旧 master/worker 继续服务；只有预期 release 且新旧 master/worker 状态符合预期才 TERM 旧 master 并等待排空。新代失败时终止新 master 且不发信号给旧代，恢复原 release marker。`graceful_timeout=120` 限制旧请求排空。切换期间监听不断，但 Socket.IO 客户端会重连；tmux/终端恢复保留终端状态，内存中的 AI run 与旧 PTY 连接不迁移。仅灾难恢复时用 `systemctl restart`。`.readiness-secret`（0600）与 `.release` 位于 `web/` 下，绝不公开暴露。

## 分布式控制面与角色拓扑

- 默认仍是单进程 legacy `yatterra-web`；可选角色拓扑拆分为 `yatterra-api`、`yatterra-realtime`、`yatterra-scheduler` 与本地 router（`yatterra-router`，nginx，监听 `config.json` 的 `router.listen`，默认 `127.0.0.1:8090`；Socket.IO/WS 转 realtime，其余转 api）。
- 安装/切换/回滚：`scripts/deploy_roles.py install` / `activate` / `rollback`（`make deploy-install|deploy-activate|deploy-rollback`），配置来自 gitignored 的 `deploy/distributed/config.json`（模板 `config.example.json`）；`status` 查看角色、legacy 与备份 timer 状态。
- `activate` 会停用 legacy 后启动角色 unit 与 `yatterra-state-backup.timer`，并探测 `/healthz`；失败自动回滚。`rollback` 停用角色并恢复 legacy `yatterra-web`（不删除控制库）。
- 控制库：`scripts/provision_control_db.py`（`make control-db-provision`）幂等创建 PostgreSQL 角色/数据库、补写 `.env` 的 `YATTERRA_CONTROL_DB_*`（已有密码不轮换），再执行 `control_db.py migrate`；scheduler 通过 PostgreSQL `singleton_lease` 选主（standby 不运行循环）。
- 健康探针：`/health`（legacy，返回 `{"health":"ok"}`）、`/healthz`（匿名存活）、`/readyz`（会话密钥 + 可写状态目录，未就绪返回 503）、`/.well-known/yatterra`（匿名 role/version/capabilities）、`/internal/readiness`（本地 secret 保护，供 reload 校验）。
- 环境变量、部署配置字段与健康检查细节见 [configuration.zh.md](configuration.zh.md) 与 [workflows.md](workflows.md)。

## 监控

- Web UI 里的 fleet 仪表盘：每主机 CPU/内存/GPU/磁盘/网络，从
  `fleet_metrics.db`（15 s 样本）刷新。
- 每 pod 指标：经 metrics-server 的 `kubectl top pod` —— 保持 kube-system
  里的 metrics-server 健康，否则 pod 页面会空白。
- 告警：pod 崩溃/OOM *边沿*检测（pod 持续宕机期间不重复轰炸）、压力突发
  （武装/平静闸门而非固定冷却）、Web Push 到按用户的通知中心。
- AI：每页 insight 摘要后台预计算并缓存；podwatch 每 10 分钟从代码 diff
  维护每 pod 的项目画像。

## 备份

| 内容 | 位置 | 备注 |
|---|---|---|
| 组定义 | `groups.json` | 权威 —— k8s 侧的一切都从它重新生成 |
| 节点 profile | `nodes.json` | 很小；GPU 部分也可从探测重新生成（`mps`、`cuda_host` 这类手工 key 不行） |
| fleet SSH 清单 | `remote_hosts.json` | 含密码 —— 限制备份的访问面 |
| 组数据 | `YATTERRA_GROUP_DATA_ROOT` | 你自己的 rsync/restic 策略 |
| 数据库 | MySQL dump + `fleet_metrics.db`、`usage_meter.db`、`features.db` | SQLite 文件：停写者后拷贝，或用 `.backup` |
| 密钥 | `.env`、`db_creds.json`、`minio_keys.json`、`webhook.conf` | chmod 600；绝不进仓库 |

灾备恢复草图：在新主机上恢复 `.env` + 状态文件 + 数据根目录，重装 unit，
`kubectl apply` `manifests/` 里的每个 manifest（或者直接对恢复的
`groups.json` 循环调 `groups.apply_group`）。

状态快照脚本：`scripts/backup_state.py`（`make backup-now`）生成 `yatterra-state-*.tar.gz`、外部 `.sha256` 与 `SHA256SUMS`；SQLite 用在线 backup API，包含 `.env`/`.release`/顶层状态文件/`web/*.db`/systemd/脚本/本地 nginx/frp 配置，排除可重建的 `fleet_metrics.db`、`.spa-staging`、`node_modules`、`backups` 与锁/临时文件。目标目录 `YATTERRA_STATE_BACKUP_DIR`（默认 `<root>/backups/state`）、保留天数 `YATTERRA_STATE_BACKUP_KEEP_DAYS`（默认 14）、主机配置开关 `YATTERRA_STATE_BACKUP_HOST_CONFIGS`（默认 `auto`）。`yatterra-state-backup.service/.timer` 模板每日 02:47 运行（随机延迟最多 10 分钟）。恢复步骤见 [distributed/runbook.md](distributed/runbook.md)，恢复前务必用 `sha256sum -c SHA256SUMS` 校验。

## 计费（可选）

两层：**个人钱包** → 分配给 pod → 按 pod 计量。GPU 时间按显存 + SM 占用
计价；存储按用量树大小（刷新间隔 `YATTERRA_STORAGE_INTERVAL` —— 树遍历很贵，
别调低）。余额耗尽自动停机是可选项（`YATTERRA_BILLING_AUTO_SUSPEND`）；
被冻结的 pod 提供一个「资源已冻结」兜底页，可经管理端 accounts API 恢复。
价格可以设为零而保留计量 —— 适合只做成本报表、不向任何人收费。

## 安全

- 角色：super / admin / user / guest；pod 级 owner/member；按权限的 API
  过滤；AI 工具经过同一个 `TOOL_PERMS` 门。
- 审计日志覆盖特权操作；通知历史按用户隔离。
- 扫描工作台（`/ops/scan`）跑静态检查、LLM 辅助审查和外部渗透 harness；
  自动处置有 off/tiered/all 开关加冷却。
- 对 agent 的加固期望：SSH 密钥认证（禁密码）、fail2ban 或 CrowdSec、
  限制节点间暴露面的防火墙，以及机器之间不共享 root。

## FAQ / 排障

**Pod 页指标空白。** metrics-server 挂了/拉不下来。修镜像（做个镜像源）——
平台只消费 `kubectl top`。

**`RunContainerError … device error: N: unknown device`。** 陈旧 manifest ——
见 [multi-node-and-gpu.md](multi-node-and-gpu.zh.md#排障)。

**组 pod 落到错误节点上。** 要么组是 `auto`（污点本应把它留在平台节点上 ——
查一下污点），要么 manifest 早于当前代码。重新 apply 该组。

**手动跑模块把 hostPath 写到了 `/srv/data/groups` 而不是我的数据根目录。**
进程没加载 `.env`。永远先 `set -a; . web/env.sh; set +a`。

**Web UI 活着但 AI 功能死了。** LLM provider 凭证/端点（`llm_providers.json`
或 `LLM_API_KEY`）。查 `sudo journalctl -u yatterra-web | grep -i llm`。

**一个节点从监控里消失了。** 它的 SSH 探测在失败 —— 凭证变了、主机搬了。
`remote_hosts.json` 条目是事实来源；探测挂掉期间 GPU 标签保持原样（设计如此）。

**所有人的 fleet 采样都停了。** 采样器在数据库上持有 flock；崩溃运行留下的
陈旧锁会在下一个周期清掉。如果数据库本身坏了，停采样器，`.backup` 能读出的
部分，删掉让它重建。

## 运行时 SQLite → 共享 MySQL 迁移

七个运行时库（`terminal`、`fleet`、`scan`、`pwa_alerts`、`maintenance`、`usage`、`feature`）可改用现有 `platform-infra/mysql` 服务；默认仍是 SQLite，只有显式切换的库才走 MySQL，Redis 继续做缓存/消息基础设施，不做持久关系存储。

用 `YATTERRA_DB_BACKEND=mysql` 统一切换，或用 `YATTERRA_<STORE>_BACKEND=sqlite|mysql` 单独覆盖。`YATTERRA_MYSQL_DATABASE` 可选指定数据库（默认平台 `yatterra` 库）；凭证沿用现有 `db.conf`/服务发现，绝不写进 unit 或日志。运行时表使用 `rt_` 前缀。

**一次只切一个库。** 大库先在运行中预拷，然后停掉该库的所有写者（包括 web 后台线程），先 dry-run 再 apply：

```sh
set -a; . /srv/yatterra/.env; set +a   # 换成你的平台根目录
cd /srv/yatterra/web
python3 scripts/migrate_runtime_sqlite.py fleet
python3 scripts/migrate_runtime_sqlite.py fleet --apply
python3 scripts/smoke_runtime_mysql.py   # 仅隔离库；见脚本头部
```

导入器用 SQLite backup API（含已提交 WAL 数据），在 `/srv/yatterra/backups/runtime-sqlite` 生成 0600 备份 + SHA-256，并校验源主键。它幂等但不会删除目标端独有行。切换后先重启读端再重启唯一写端，确认业务状态后再切下一个库；全部改完后重启 `yatterra-web`，让其进程内告警/扫描/维护线程也重载配置。

**回滚**：MySQL 尚未接受写入前，恢复 SQLite backend 并重启。MySQL 已接受写入后不要直接切回：先停写，导出/重放期间所有 insert/update/delete，校验后再恢复；观察窗口内保留 SQLite 备份。

## 共享 MySQL 性能基线

- `platform-infra/mysql` 固定 512 MiB InnoDB buffer pool（requests 512 MiB、limit 1 GiB），数据目录为单 Pod hostPath，故使用 Recreate 发布；配置变更走 Deployment args。
- 超过 1 秒的语句记入 `mysql.slow_log`；排查 SQL 见英文版 [operations.md](operations.md#shared-mysql-performance-baseline)，并定期轮转该表。
- 在线加索引使用 `ALGORITHM=INPLACE, LOCK=NONE`；运行时库 DDL 需保留对应索引，保证新库查询计划一致。
- 告警清理默认最多每小时一次（`YATTERRA_ALERT_CLEANUP_INTERVAL=3600`），与 15 秒监控循环解耦；保留期和扫描上限一起调整。

## 共享平台服务加固与容量视图

`platform-infra` 服务均为单副本、hostPath 支撑的 Deployment，manifest 源在 `web/{db_svc,minio_svc,clickhouse_svc,kafka_svc}.py`；更新时保持线上 Deployment 与源码一致。必须使用 `Recreate`：两个 Pod 绝不能共享同一 hostPath 数据目录，因此重启是有意的短时中断，逐个服务进行。

| 服务 | 内存 request | 内存 limit | 探针端口 |
| --- | ---: | ---: | --- |
| MySQL | 512Mi | 1Gi | 3306 |
| Redis | 64Mi | 512Mi | 6379 |
| PostgreSQL | 256Mi | 1Gi | 5432 |
| Qdrant | 512Mi | 2Gi | 6333 |
| MinIO | 256Mi | 2Gi | 9000 |
| Kafka | 1Gi | 2Gi | 9092 |
| ClickHouse | 4Gi | 6Gi | 8123 |

Redis 限制 256 MiB 且 `noeviction`：它保存登录/会话键，自动驱逐会把用户踢出登录；监控内存余量，不要静默更改驱逐策略。数据库/Kafka/ClickHouse 查询助手从 Pod 环境读取凭证，不把密码放进进程参数。

`GET /api/infra/platform-capacity`（权限 `infra.host.view`）支撑存储（`/infra/storage`）与数据库（`/infra/databases`）页，报告 K8s requests/limits、实时用量、各服务逻辑字节与宿主文件系统容量。逻辑字节与物理磁盘用量是不同指标；共享同一宿主挂载的服务只应计入一次总容量；缺失指标为 `null`/unknown 而非 0。采集器缓存 30 秒，带每服务超时上限和 single-flight；单个服务失败不会隐藏健康服务。

## 翻译同步说明

- 本页与英文版 [operations.md](operations.md) 对照维护；最近同步：2026-12-18。
- 操作工作流与分布式控制面目前仅有英文原文：[workflows.md](workflows.md)、[distributed/README.md](distributed/README.md)、[distributed/runbook.md](distributed/runbook.md)，如有差异以英文版及 `scripts/`、`systemd/` 源码为准。
- 更新英文文档、脚本入口或环境变量时，请同步更新 `operations.zh.md`、`operations.hk.md` 并更新本说明。
