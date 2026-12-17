# Yatterra 分布式架构蓝图

## 0. 决策摘要（统一四份审查的分歧）

| 议题 | 统一决策 | 理由 |
|---|---|---|
| 控制面权威库 | **PostgreSQL `yatterra_control`** 作为唯一事务权威 | 现有 PG 已就绪，支持 `FOR UPDATE SKIP LOCKED`、advisory lock、`jsonb`、partial unique index、outbox；比继续堆 JSON/SQLite 可靠。 |
| MySQL 定位 | **保留** `users/api_tokens/session_oauth/billing/wallet/ai_chat` 及既有 7 个 `rt_*` 中与终端/用量强相关者 | 计费幂等表与钱包事务已验证，不在本次重写；不做跨库 XA，靠 outbox + 幂等消费者最终一致。 |
| 终端 registry | **暂时保留 MySQL**，增加 `epoch` fencing 与条件续租 | `terminal_registry` 已有 `FOR UPDATE`、revision CAS、恢复锁；就地加固比迁移风险低。 |
| Redis | **非权威**：唤醒、短 TTL 缓存、限流、连接路由提示 | 当前 256MiB `noeviction`、AOF 关闭；不能承载 job 状态、唯一 lease、未确认 outbox。 |
| OAuth state / 登录限流 | OAuth state/PKCE 落 **MySQL** 一次性原子消费；登录失败计数用 Redis，Redis 不可用时 fail-closed | 不把登录关键状态放在会丢数据的 Redis。 |
| 会话 | 短期共享 `secret.key`（或同值环境 Secret）；目标改服务端不透明 session + `session_epoch` | 先让多副本互认 cookie，再获得即时吊销能力。 |
| Kafka | **可选下游分发**，不是控制面依赖 | 当前单 broker、RF=1、PLAINTEXT、无客户端库；第一阶段只做 outbox 内部消费者。 |
| 大对象 | **MinIO**：终端快照、run 产物、备份归档、release 制品 | 替代 `/var/lib/yatterra` 本地快照和散落 `.page_ai_runs` 文件。 |
| 异步任务统一模型 | 一个 `job` 引擎覆盖：op/rename/migrate/delete、deploy、quarantine、agent/page run、清理、结算 | 杜绝每个模块各自内存 dict + daemon 线程。 |
| 终端传输 | 短期 Socket.IO 兼容，但必须 **WebSocket-only + 连接 pin / sticky**；目标原生 WebSocket `/ws/terminal/<tid>` | 当前 `async_mode='threading'` 无 message queue；Socket.IO polling 跨副本必然坏。 |
| API 版本 | 冻结 `/api/*` 为兼容 v1，冻结 `/api/v1/*` 为 legacy Bearer；新契约为 **`/api/v2/*`** | `/api/v1/groups` 与 `/api/pods` 资源模型冲突，不能简单合并重定向。 |

**五条统一原则：**

1. **单写者 + fencing**：所有可写实体的同一时刻只有一个有效 owner，租约/epoch/token 单调递增，旧 owner 写入必须失败。
2. **至少一次执行 + 幂等步骤**：任务可重试，副作用必须可探测/带幂等键/带 fence 标记；不可逆步骤记录 `done` 后不重放。
3. **状态与副作用分离**：HTTP 只做鉴权、校验、事务写库、入队、读事件；长任务、PTY、宿主机命令全部移出 web 进程。
4. **事件先持久化，通知只是唤醒**：SSE/WS 事件从共享事件表按游标回放，Redis pub/sub 仅用于降低延迟。
5. **不依赖跨主机 `flock`、NFS 上 SQLite/WAL、本地 `/opt/yatterra/*.json` 作为权威状态。**

---

## 1. 目标拓扑

### 1.1 逻辑拓扑

```text
              用户 / Webhook / CLI / 外部探针
                         │
              DNS 多 A / VIP / 健康检查
                         ▼
          ┌──────── 外部入口层（至少 2 relay）────────┐
          │ relay-1 / relay-2: nginx upstream 多后端     │
          │ 证书、frps 或直连隧道、独立静态兜底页         │
          └──────────────────────┬────────────────────┘
                                 ▼
          ┌──────────── K3s LB / Ingress（跨节点）──────┐
          │ /api, /api/v2, /, /.well-known → API 副本    │
          │ /socket.io 或 /ws/terminal → Realtime 副本   │
          │ /api/.../stream → 任意 API/Stream 副本       │
          └───────────────┬─────────────────────────────┘
                          │
     ┌────────────────────┼───────────────────────┬─────────────────┐
     ▼                    ▼                       ▼                 ▼
 API Deployment      Realtime Gateway       Control Worker     Scheduler
 (无状态, N≥2)       (连接有状态, N≥2,       (N, job/run 消费;   (N, 每循环
  gthread 多 worker   每 pod 1 worker;        node_affinity)      singleton lease)
  禁止后台线程/PTY    按 terminal_id pin)
     │                    │                       │                 │
     │                    ▼                       ▼                 ▼
     │              Terminal Broker        Host Agent (每节点 1)
     │              (kubectl/SSH/tmux)     allowlist + mTLS/HMAC
     │                    │                       │
     └────────────┬───────┴───────────┬───────────┴────────────┐
                  ▼                   ▼                        ▼
    PostgreSQL yatterra_control   MySQL yatterra          MinIO
    控制面权威/任务/事件/outbox    身份/计费/终端元数据     快照/工件/备份
                  │                   │
                  └──────┬────────────┘
                         ▼
              Redis（缓存/唤醒/限流/路由提示，非权威）
              Kafka（可选 outbox 下游事件）
```

### 1.2 进程角色与硬边界

| 角色 | 必须做 | 禁止做 | 扩展方式 |
|---|---|---|---|
| **API / BFF** | Flask REST/Socket.IO 握手、鉴权、CSRF、schema 校验、事务写库、入队、SSE 读事件表、SPA/manifest 下发、webhook 验签入队 | import 时起后台线程；创建 PTY；执行 deploy/rename/migrate；持有唯一业务状态 | N 副本无状态；`gunicorn` 多 worker；`max_requests` 可开 |
| **Realtime / Terminal Gateway** | WS/Socket.IO 连接、终端 attach/observer/transport、限流、连接排空、周期再鉴权 | 普通 API 业务写；后台巡检；legacy PTY 多副本 | 每 pod 1 worker；按 `terminal_id` 连接 pin；N 副本 |
| **Control Worker / Orchestrator** | 消费 `job`：Pod 建删重启改 resize/rename/migrate、deploy、quarantine、agent/page run、清理、结算 | 同步 HTTP 请求内长等待；依赖本机 JSON/flock | N 副本；`node_affinity` 路由到节点 worker；同 group 排他 |
| **Scheduler / Daemon** | `podwatch`、`insight`、`scan_svc`、`cert_alerts`、`group_guard`、`quarantine_worker`、`terminal_recovery`、`metrics`、`resume_goals`、备份、DB sync、reconcile、outbox relay | 每个副本无差别各跑一份 | 每个循环独立 `singleton_lease` 或分片租约；可独立 Deployment |
| **Host Agent** | 宿主机白名单动作：nginx/docker reload、frpc reload、fstab/proc 配额、`mc`/`du`、`/proc`/GPU 采样、mirror sync | 任意 shell；无认证调用；跨节点代执行本机命令 | 每台相关宿主机一个；mTLS/HMAC + 动作 allowlist + 操作日志 |
| **Ops / 数据面** | LB、证书、DNS、备份归档、监控、日志、灾备演练 | 与业务控制面共用同一单点和告警通道 | 独立节点/账号/告警出口 |

**角色约束的判定标准：** 一个进程是否可直接复制，只看它是否满足“无进程内唯一状态 + 无未 fenced 副作用 + 无 import 级线程”。不满足则只能以 singleton/分片运行或拆出。

### 1.3 跨节点连接路由

| 流量 | 路由方式 | 备注 |
|---|---|---|
| 普通 REST | 任意 API 副本 | 会话/权限/幂等全部共享存储 |
| SSE `/stream` | 任意 API/Stream 副本 | 不粘性；靠 `after`/`Last-Event-ID` 游标补齐 |
| 日志流 | 专用 Stream 角色或任意副本 | 每连接子进程受控；需 since-time/游标或客户端去重 |
| Socket.IO 兼容 | **WebSocket-only + engine.io `sid` cookie sticky / 连接 pin**（禁用 IP hash） | 若未来要跨实例 emit，再启用 Redis adapter |
| 原生终端 WS | LB 按路径中的 `terminal_id` 一致性哈希到 Terminal Broker；broker 行内记录 owner/epoch | 目标形态；旧 broker 通过 Redis 控制消息被通知关闭 transport |
| 作业/任务 | 通用 worker 认领 `node_affinity IS NULL`；节点 worker 只认领本节点 | 跨节点执行通过 Host Agent/SSH，且必须有 step 幂等与 marker |
| 公网 group 流量 | 每个 group 的 `frpc`/NodePort 按其所在节点发布；relay nginx 用 `upstream` 多后端 | 消除所有流量 hairpin 回 WZ8；目前是后续阶段改造项 |

**LB/入口要求：** SSE 关闭 `proxy_buffering`，长空闲超时与 WS upgrade 显式配置；relay nginx 使用 `upstream` + `max_fails`/`fail_timeout` + `proxy_next_upstream`；兜底 `/pod-offline` 不与被代理主链共用同一故障域；`/healthz` 与 `/readyz` 分离，`/readyz` 检查 MySQL、PG、Redis、K8s API、密钥与磁盘，draining 返回 503。

### 1.4 容灾目标

| 层级 | 目标形态 | 说明 |
|---|---|---|
| 进程/副本 | API、worker、realtime、scheduler 均至少 2 副本 | 任一实例死亡客户端重连/任务租约接管 |
| 入口 | 至少 2 个 relay 或其 upstream 双后端；Cloudflare connector 双节点；内网网关双节点 + CoreDNS 多副本 | 当前 relay/内网网关/Cloudflare 全在单点 |
| k3s | 3 control-plane + embedded etcd、CoreDNS ≥2 且去 wz8 pin | 当前 k3s 单 control-plane，属 P7 人工窗口 |
| 数据层 | PG 主备/WAL 归档、MySQL 主从/binlog、Redis Sentinel、MinIO 分布式/版本化与对象锁、Qdrant/CH 明确定级 | 现有均为 wz8 hostPath 单副本；先备份与恢复能力，再做 HA |
| 备份 | 3-2-1：本地快速恢复 + 异地独立账号加密不可变副本；版本化、对象锁、密钥分离 | 当前备份与主数据同 `/dev/sdb`，且未覆盖代码/配置/MySQL/PG/k3s |
| 恢复目标 | 控制面 RPO ≤ 5 分钟（PITR/WAL 归档后）、RTO ≤ 2 小时；配置/入口 ≤ 4 小时；group 数据按优先级分级 | 首批先做到每日加密异地备份 + 月度恢复演练，替代当前未验证的定时器 |
| 故障演练 | 季度：WZ8 断电、relay 故障、leader 脑裂、证书失败、DB 恢复、异地恢复、峰值压测 | 每项输出实际 RTO/RPO 与 runbook 更新 |

---

## 2. 统一边界与一致性模型

### 2.1 四个平面的边界

| 平面 | 负责 | 权威状态 | 对外接口 | 一致性核心 |
|---|---|---|---|---|
| **控制面** | 组/部署/审批/策略/配额/节点元数据/用户配置 | PostgreSQL（组/部署/策略/调度）；MySQL（身份/计费） | REST v2 + 发现 + 管理操作 | 线性化事务 + 版本 CAS；写后读本副本直读权威 |
| **状态/任务** | 异步 job、run、事件流、outbox、幂等 | PG `job/job_step/job_event/outbox/api_idempotency`；run 表与事件表 | 入队 API、状态查询、SSE | 租约至少一次 + 幂等步骤 + fencing；事件单调游标至少一次回放 |
| **实时终端** | WS 连接、tmux attach、writer 租约、快照、恢复 | tmux 进程（会话真相源）；MySQL `terminals` + epoch；MinIO 快照 | Socket.IO 兼容 / 原生 WS | 单 writer 由 DB lease+epoch fence；observer 跨节点允许；快照最终一致 |
| **运维/Ops** | 宿主机副作用、入口、定时任务、备份、监控 | PG `singleton_lease` + 本机动作日志；独立运维配置备份 | Host Agent API；运维脚本 | 每循环选主；动作幂等 + 探测当前实际状态；告警独立于业务 DB |

**统一边界的关键点：**

- **一个任务模型**：除纯请求内只读与极短 CRUD 外，所有异步工作都是 `job`，禁止再新增模块级内存 `RUNS/JOBS` 或 daemon 线程。
- **一个事件模型**：UI 进度流一律来自追加式事件表（`job_event`/`agent_run_event`），带全局 `event_id`；outbox 不承担 UI 回放。
- **一个租约原语**：`owner + token/epoch + lease_until`，所有续租/提交/释放都带条件更新；外部副作用携带 token 或写入 marker。
- **一个幂等原语**：HTTP `Idempotency-Key`、job 的 `UNIQUE(kind, idempotency_key)`、consumer `consumer_inbox`、步骤 `job_step(job_id, step_key)`。
- **一个秘密边界**：组密码、部署 token、SSH 凭据迁入加密 secret 表/Secret；`spec`、事件、outbox、快照、日志永不出现明文密码。

### 2.2 一致性矩阵

| 域 | 一致性 | 并发控制 | 故障语义 |
|---|---|---|---|
| 组/部署/审批 CRUD | 单行/事务线性化（Read Committed + `SELECT ... FOR UPDATE` 或 revision CAS） | `version`/`revision` + `If-Match`/`expected_version`；同名/同 index 唯一约束 | 冲突 409/412；事务失败不改外部副作用 |
| 跨实体写操作（rename/migrate/delete/deploy） | 每目标唯一排他 job；状态机 + checkpoint + 补偿步骤 | partial unique index + 租约 fencing + K8s annotation | 至少一次；已做步骤可证明完成；失败走补偿或 dead 人工 |
| 任务/事件 | 事件追加单调 `event_id`；任务终态写事件同事务 | `job_event` identity 序列，SSE 按 `> after` 读取 | 读取至少一次，客户端按 id 去重；游标过期 410/resync |
| 实时终端 | writer 线性化；observer 最终一致；输出按连接 seq 有序 | MySQL lease + `attachment_epoch`；条件 renew/release/input | broker 死 → 租约过期接管；旧 epoch 拒绝；tmux 存活 |
| 快照/恢复 | 最终一致 | 对象写临时 key + 原子 copy 到正式 key；元数据事务 | 读不到时明确标记无快照，不假装恢复 |
| Host 动作 | 单节点串行或按 op key 串行 | `op_id` marker + 动作前探测实际状态 + HMAC 认证 | 崩溃后重放前先读实际状态；不确定则人工介入 |
| 计费/用量 | 预算内幂等；跨库最终一致 | `rt_usage_*` upsert 重算、`billing_charges` 主键、钱包原子加减 | 重放 tick/扣费不重复；enforcement 次数落库 |
| 通知/Webhook | 事务 outbox，最终一致 at-least-once | `event_key UNIQUE` + consumer inbox | 重复投递被消费者去重；不再 `claimed` 永不回收 |

### 2.3 租约、fencing 与失败处理规则

- 租约默认 60–120 秒，心跳间隔 ≤ 租约/3；**所有时间取数据库 `now()`**，不信任 worker 本地时钟。
- claim 单 SQL `FOR UPDATE SKIP LOCKED` + 原子更新；heartbeat/完成/步骤写都带 `lease_owner + lease_token` 条件，0 行立即停止执行且不得报成功。
- Reaper 扫描 `status='running' AND lease_until < now()`：未耗尽 `max_attempts` 回 `retrying` 并指数退避；否则 `dead`。
- 外部副作用：K8s 对象加 `yatterra.io/op-id` 与 `yatterra.io/fence` annotation；磁盘 rename/copy 用目标存在性/文件列表/大小/checksum marker 判定；SSH 脚本先探测再执行。
- 取消协作式：写 `cancel_requested`，worker 在 step 边界检查；已开始的不可逆步骤完成并记录，再标 `cancelled`。
- DB 或锁不可用时 **fail-closed**，不回退写本地 JSON/SQLite 造成双写。

---

## 3. 数据模型

### 3.1 库与归属

| 库 | 内容 |
|---|---|
| PostgreSQL `yatterra_control` | `grp/grp_secret/grp_revision/deploy/job/job_step/job_event/outbox/api_idempotency/consumer_inbox/singleton_lease/quarantine/agent_run/agent_run_event/agent_turn/approval/proxy_mapping/gpu_allocation/deferred_deploy/node/host_credential_ref` |
| MySQL `yatterra`（保留） | 现有 users/api_tokens、billing/wallet/ai_chat；新增 `oauth_state`、目标 `user_session`；终端 `terminals/terminal_restore_locks/terminal_snapshots`（加 epoch）；`rt_usage_*`、`rt_feature_*` 等既有 store |
| MinIO | 终端 snapshot payload、deploy 日志/上下文、job artifacts、PG/MySQL/配置备份、release 制品 |
| Redis | `yt:jobs:wake`、`yt:run:*:wake`、路由提示、限流、短 TTL 缓存 |

### 3.2 核心表结构（要点）

```sql
-- PostgreSQL yatterra_control
schema_migrations(version bigint PK, applied_at timestamptz)

grp(
  name text PK CHECK (name ~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?$'),
  spec jsonb NOT NULL DEFAULT '{}',      -- 保留未知字段；不含 password/token
  generation bigint NOT NULL DEFAULT 1,
  status text NOT NULL,                  -- creating/active/updating/deleting/deleted/failed
  op_lock_owner text, op_lock_token bigint NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now()
)
grp_secret(group_name text PK REFERENCES grp ON DELETE CASCADE,
  secret_ref text, ciphertext bytea, key_version int, updated_at timestamptz)
grp_revision(group_name, generation, spec_sanitized jsonb, created_at,
  PRIMARY KEY(group_name, generation))

deploy(
  id text PK, group_name text NOT NULL REFERENCES grp(name), name text NOT NULL,
  spec jsonb NOT NULL DEFAULT '{}',      -- token/webhook_secret 用 secret_ref/密文
  desired_ref text, active_ref text, last_good_ref text,
  status text NOT NULL DEFAULT 'idle', revision bigint NOT NULL DEFAULT 1,
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(group_name, name)
)

job(
  id uuid PK DEFAULT gen_random_uuid(),
  kind text NOT NULL,                    -- group.rename/group.migrate/group.delete/deploy.run/quarantine.apply/agent.run/...
  target_type text NOT NULL, target_id text NOT NULL,
  node_affinity text,                    -- NULL=任意 worker；否则仅该节点
  idempotency_key text NOT NULL,
  exclusive boolean NOT NULL DEFAULT true,
  priority int NOT NULL DEFAULT 0,
  spec jsonb NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'queued', -- queued/running/retrying/succeeded/failed/cancelling/cancelled/dead
  attempts int NOT NULL DEFAULT 0, max_attempts int NOT NULL DEFAULT 5,
  available_at timestamptz NOT NULL DEFAULT now(),
  lease_owner text, lease_token bigint NOT NULL DEFAULT 0, lease_until timestamptz,
  heartbeat_at timestamptz, checkpoint jsonb NOT NULL DEFAULT '{}',
  cancel_requested boolean NOT NULL DEFAULT false,
  result jsonb, error text, requested_by text,
  created_at timestamptz NOT NULL DEFAULT now(),
  started_at timestamptz, finished_at timestamptz,
  UNIQUE(kind, idempotency_key)
)
CREATE INDEX job_claim_idx ON job(priority DESC, available_at)
  WHERE status IN ('queued','retrying');
CREATE UNIQUE INDEX job_exclusive_target_idx ON job(target_type, target_id)
  WHERE exclusive AND status IN ('queued','running','retrying','cancelling');

job_step(job_id uuid REFERENCES job ON DELETE CASCADE, step_key text,
  status text NOT NULL DEFAULT 'pending', attempts int NOT NULL DEFAULT 0,
  detail jsonb NOT NULL DEFAULT '{}', updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(job_id, step_key))
job_event(event_id bigint GENERATED ALWAYS AS IDENTITY PK,
  job_id uuid NOT NULL REFERENCES job ON DELETE CASCADE,
  kind text NOT NULL, payload jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now())
CREATE INDEX job_event_idx ON job_event(job_id, event_id);

quarantine(
  id uuid PK, group_name text NOT NULL REFERENCES grp(name),
  generation bigint NOT NULL, idempotency_key text NOT NULL UNIQUE,
  status text NOT NULL, policy jsonb NOT NULL,
  original_generation bigint, target_generation bigint,
  evidence jsonb NOT NULL DEFAULT '{}', error text, created_by text,
  created_at timestamptz, updated_at timestamptz,
  UNIQUE(group_name, generation)
)

agent_run(
  id text PK, mode text NOT NULL, target text NOT NULL, username text NOT NULL,
  status text NOT NULL, spec jsonb, result jsonb, error text,
  lease_owner text, lease_token bigint NOT NULL DEFAULT 0, lease_until timestamptz,
  cancel_requested boolean NOT NULL DEFAULT false,
  created_at timestamptz, started_at timestamptz, finished_at timestamptz
)
agent_run_event(event_id bigint GENERATED ALWAYS AS IDENTITY PK,
  run_id text REFERENCES agent_run ON DELETE CASCADE,
  kind text, payload jsonb, created_at timestamptz)
agent_turn(session_id text, seq int, role text, content text, created_at timestamptz,
  PRIMARY KEY(session_id, seq))

outbox(
  id bigint GENERATED ALWAYS AS IDENTITY PK,
  event_key text NOT NULL UNIQUE, topic text NOT NULL,
  aggregate_type text NOT NULL, aggregate_id text NOT NULL,
  event_type text NOT NULL, schema_version int NOT NULL DEFAULT 1,
  payload jsonb NOT NULL, created_at timestamptz, available_at timestamptz,
  lease_owner text, lease_until timestamptz, published_at timestamptz,
  attempts int NOT NULL DEFAULT 0, last_error text
)
api_idempotency(scope text, key text, request_hash text, job_id uuid,
  response_status int, response_body jsonb, expires_at timestamptz,
  PRIMARY KEY(scope, key))
consumer_inbox(consumer text, event_key text, processed_at timestamptz,
  PRIMARY KEY(consumer, event_key))
singleton_lease(name text PK, owner text, lease_token bigint, lease_until timestamptz,
  heartbeat_at timestamptz)
```

后续域（P3/P6 迁入）：`approval(id, status, claim_token, result, ...)`、`proxy_mapping(group, host, port, fingerprint, ...)`、`gpu_allocation(deploy_id PK, group_name, node, gpu_id, status, generation)`、`deferred_deploy`、`node(name PK, arch, labels, profiles, generation)`、`host_action_log`。非关键读多写少展示状态（`podwatch` 画像、`req_estimate`、`forecast`、`timeline`）可先保留由 singleton 写并可从 DB 重建的派生文件，但不得作为并发写权威。

### 3.3 租约协议（核心 SQL 语义）

```sql
-- claim：一次 SQL 原子认领
WITH c AS (
  SELECT id FROM job
  WHERE status IN ('queued','retrying') AND available_at <= now()
    AND ($node::text IS NULL OR node_affinity IS NULL OR node_affinity = $node)
  ORDER BY priority DESC, available_at
  FOR UPDATE SKIP LOCKED LIMIT 1
)
UPDATE job j SET status='running', lease_owner=$worker,
  lease_token=j.lease_token+1, lease_until=now() + make_interval(secs => $ttl),
  heartbeat_at=now(), attempts=j.attempts+1, started_at=COALESCE(j.started_at, now())
FROM c WHERE j.id=c.id RETURNING j.*;

-- heartbeat / 完成 / step 写：token 不符则 0 行
UPDATE job SET lease_until=now()+make_interval(secs=>$ttl), heartbeat_at=now()
WHERE id=$id AND lease_owner=$worker AND lease_token=$token
  AND status='running' AND lease_until > now();

UPDATE job SET status=$status, result=$result, error=$error,
  finished_at=now(), lease_until=NULL
WHERE id=$id AND lease_owner=$worker AND lease_token=$token AND status='running';
```

- Reaper：`status='running' AND lease_until < now()` → `retrying`（退避）或 `dead`；自身由 `singleton_lease` 或 SQL 并发安全执行。
- 同一实体 `grp.op_lock_token` 与 `job.lease_token` 语义一致；外部动作使用同一 fence token 或 `op_id`。
- 终端：`terminals.attachment_epoch` 每次成功 `claim` 自增；`renew/release/input` 条件必须含 `connection_id + epoch + lease_until > now()`；跨节点控制频道广播 takeover/detach。

### 3.4 幂等键

| 操作 | 幂等键 |
|---|---|
| API POST（rename/delete/restart/migrate/deploy run/quarantine/agent start） | 客户端 `Idempotency-Key` + `user_id + method + path`；`api_idempotency` 与 job 同事务写；重复返回原响应并带 `Idempotent-Replayed: true`；同 key 不同体 409/422 |
| `group.rename` | `rename:<old>:<new>:<request_id>` |
| `group.delete` | `delete:<group>:<generation>` |
| `group.migrate` | `migrate:<group>:<from>:<to>:<generation>` |
| `deploy.run` | `deploy:<deploy_id>:<delivery_id 或 ref+trigger>`；同 ref 且 `active_ref` 健康则 `skipped` |
| `quarantine.apply` | `UNIQUE(group_name, generation)` + `idempotency_key UNIQUE` |
| `agent.run` | `agent_run.id`；客户端可传 `run_id`，重复请求由 idempotency 表返回 |
| 通知/webhook | `event_key = sha256(source|repo|branch|delivery|group|deploy)`；outbox 唯一 + consumer inbox |
| 步骤 | `job_step(job_id, step_key)`；先 `INSERT ... ON CONFLICT DO NOTHING` 再 `FOR UPDATE` 检查，禁止先查后插 |

### 3.5 Outbox 与事件流

- 任何状态变更在同一 PG 事务内写 `outbox`；禁止在请求线程 `finally` 或临时线程里发通知/触发 podwatch。
- Relay：`FOR UPDATE SKIP LOCKED` 取待发行 → 写 `consumer_inbox` 后执行内部消费者（通知中心、WebPush、podwatch trigger、billing 投影）或转发 Kafka → `published_at=now()`；失败退避重试；租约过期可重投，消费者按 `(consumer, event_key)` 去重。
- Kafka 仅在需要外部 fan-out 时启用：`topic=yatterra.control.events.v1`，key=aggregate_id，`acks=all` + idempotent producer；消息带 `event_key/schema_version`；Kafka 不可用不影响控制面。
- SSE 只读 `job_event`/`agent_run_event` 的全局 `event_id`，先回放 `> after` 再轮询/等待新行；保留期 14–30 天，清理本身作为 job。
- 废弃 `page_ai_runs._boot_cleanup` 式“import 时扫全表标 interrupted”；改为按 `lease_until` 过期判定孤儿。

### 3.6 状态机（目标）

```text
Job: queued → running → succeeded | failed | dead
          ↑        ├→ retrying → queued
          │        └→ cancelling → cancelled
          └──────────┘

Group 状态: creating → active ↔ updating/deleting → deleted | failed
Deploy: idle → queued → running → succeeded | rolled_back | failed
Quarantine: draft → confirm_queue → applying → active → releasing → released | failed
Agent run: queued → running → completed | failed | interrupted | cancelled
Approval: pending → approved/executing → executed | failed | rejected
```

- **Group rename 步骤**：`validate → disk_rename(old→new) → state_swap(PG 事务：grp 改名/版本/deploy 外键/outbox) → k8s_release_old → k8s_apply_new → wait_ready → route_sync → deploy_creds_relabel`；每步可重入，失败进入补偿步骤（原路 ringback）。
- **Migrate**：`plan → stop_source → copy/handoff(checkpoint) → target_verify → switch_node(事务) → start_target → verify_ready → source_cleanup(独立 job)`。
- **Delete**：`tombstone(事务 status=deleting + outbox) → delete_k8s → erase_disks(node) → route_cleanup → artifacts/creds/deploys purge → hard delete`；失败留下独立 cleanup job，不再“删记录后只写 audit 日志”。
- **Quarantine**：不再往 `groups.json` 写 `_quarantined`；渲染时按 `quarantine.status + policy` overlay 到 `grp.spec`，release 后自然消失；快照只存脱敏 `grp_revision`，不存明文密码。
- **Deploy**：`last_ref` 不得在 update 阶段就覆盖 `active_ref`；只有 health gate 通过才 CAS 更新 `active_ref` 与 `last_good_ref`；回滚失败/崩溃可判定。
- **Run 恢复**：仅在 LLM/tool-call 迭代边界 checkpoint；有副作用的工具调用记录 `(run_id, tool_call_id, state, result)` 不自动重放。

---

## 4. API / WS 契约变更

### 4.1 版本与发现

- `/api/*`：冻结为兼容层（实现转调 v2 service），不破坏现有 SPA；`/api/v1/*`：原样冻结为 legacy Bearer-only；新能力开在 `/api/v2/*`，不把 `/api` 重定向到 `/api/v1`。
- `GET /.well-known/yatterra`（匿名、短缓存、不含端点/权限地图）：`api.preferred/supported/legacy`、`min_client_version`、`release.id`、`spa_version`、`instance_id`、`capabilities`（`sse_cursor:"v2"`、`idempotency:"header"`、`websocket.path`、`auth.providers`、`session_mode`）、`deprecations`（路径 + Sunset）。
- 所有响应头：`X-Yatterra-API-Version`、`X-Yatterra-Release`、`X-Request-Id`、`Idempotent-Replayed`（如命中）。
- 统一错误体（v2）：`{"error":{"code","message","details","request_id"}}`；统一 201/204/409/412/410/422 语义。旧接口保留 `{error: string|object}` 兼容。
- 统一响应头与发现接入前端：`client.ts`、`src/api/*`、`sw.ts` 不再硬编码 `/api` 与 `/`，启动拉取发现、失败回退 `/api`；`min_client_version` 触发更新提示。
- 兼容窗口 ≥90 天/2 个 SPA 发布周期；新增字段只做加法；弃用带 `Deprecation`/`Sunset` 头。

### 4.2 认证、会话与 CSRF

- 共享 `secret.key`/密钥环（`kid`）短期方案；目标服务端不透明 session（MySQL `user_session` + Redis 缓存）+ `users.session_epoch`，改密/停用/强制登出递增即时吊销。
- v2：cookie 认证的非安全方法强制校验 CSRF（token 绑定 session）；Bearer 豁免。旧 `/api` 过渡期保持 `SameSite=Lax`，但 v2 上线后服务端校验。
- OAuth：`oauth_state` 行一次性原子消费（`UPDATE ... WHERE consumed_at IS NULL RETURNING`），绑定浏览器 nonce cookie；`app.py` 真实 `/oauth/callback/*` 保留 redirect_uri 不变；删除 `api/auth.py` 重复死回调。
- `POST /api/v2/auth/logout`、session 查询；旧 `/logout` 兼容但清理服务端 session（如启用）。Bearer 仍走 MySQL `api_tokens` 联合 active 检查。

### 4.3 异步操作与任务 API

- 所有长操作 POST 返回 `202 Accepted`：`{"job_id","kind","status_url":"/api/v2/jobs/<id>","stream_url":".../stream","status":"queued"}`。
- 现有路由保持：`/api/pods/<name>/op-jobs/<jid>`、`rename-jobs`、`migrate-jobs` 及其 `/stream` 不变；内部由 PG `job` 支撑；旧 12-hex id 如过期返回 404 `JOB_EXPIRED`；`snapshot` 兼容映射（`succeeded→ok:true`、`done:false` 等）。
- 新增 `GET /api/v2/jobs/<id>`、`/api/v2/jobs/<id>/events?after=<cursor>`、`POST /api/v2/jobs/<id>/cancel`；`GET /api/v2/runs/<id>` 同理。
- Webhook：`app.py::deploy_webhook` 验签/匹配后事务写 `deploy` 变更 + `deploy.run` job + outbox，**立即 202/200 返回**；`delivery_id` 作为幂等键；同 delivery 重投返回已有 job；移除 `threading.Thread(target=deploys.run)`、110 秒请求内等待与本地 mirror sync。
- `POST /stop`：写 `cancel_requested=true` + 事件/控制消息，跨副本可取消。
- `POST /action_result`：写 `run_actions(run_id, action_id, result)`（唯一键）并唤醒 executor；run 不存在返回 404/410，**禁止静默返回 True**。

### 4.4 SSE 契约

- 事件格式保持 `id:`/`event:`/`data:`；`id` 改为不透明单调游标（`v2:<stream_id>:<event_id>` 或全局 `event_id` 整数，旧客户端原样回传兼容）。
- 请求同时支持 `Last-Event-ID` 头与 `?after=<cursor>`（手动重连必须可放 URL）；`retry:` 与心跳注释；过期/不存在的游标返回 `410 Gone`（或先 `event: resync` 带新快照游标），客户端重置而非从 0 静默重放。
- 统一事件表/流：`job_event`、`agent_run_event`；维护流保留 `maintenance.seq`；日志流增加 `sinceTime`/游标或至少客户端去重。
- 前端：`useSSE.ts` 不再 `close()` 后新建丢弃 `Last-Event-ID`；记录 `event.lastEventId`，重连拼 `?after=`；区分 4xx 永久错误与 5xx/网络错误，指数退避 + jitter；隐藏恢复保留 cursor；`LogViewer.tsx` 加去重；`AiPanel`/`GlobalAiAssistant` 流统一到公共 `useEventStream`/fetch stream。

### 4.5 终端 WS 契约

- 兼容入口：`/socket.io/`（WebSocket-only + 连接 pin/sticky）；目标入口：`/ws/terminal/<terminal_id>`（LB 按 tid 路由到 broker）。
- 消息（服务端权威字段）：
  - C→S：`attach {terminal_id, connection_id, cols, rows, mode?}`、`input {seq, data}`、`resize {cols, rows}`、`detach`、`takeover {connection_id}`、`ping`。
  - S→C：`attach_ok {terminal_id, connection_id, epoch, mode:"writer"|"observer", seq, snapshot_key?}`、`output {seq, data}`、`status {state:"readonly"|"detached"|"closed"|"recovering"}`、`error {code:"BUSY"|"STALE_EPOCH"|"UNAUTHORIZED"|"TERMINAL_GONE"}`。
- writer 判定基于 DB 租约行（活跃 writer 且 cid 不同且非 takeover → 直接只读 observer，不调用 claim）；`claim` 递增 `attachment_epoch`；`renew/release/input` 全部带 epoch 条件；旧 worker 被 takeover 后收到控制消息立即关 transport、发送 `readonly/detached`。
- 周期再鉴权/权限变更事件踢连接；每用户/每终端连接与速率上限。
- 旧 `SESSIONS`/`_TERM_TOKENS` 协议：停止接受 `?name=`/`?resume=` 或固定单例 legacy pod；确认旧客户端不再使用后删除。`PersistentTerminal.tsx` 改 `transports:['websocket']` 或接原生 WS。
- 快照：payload 写 MinIO，DB 只存 `bucket/key/sha256/size`；跨节点可读。

### 4.6 并发控制与发现

- v2 可编辑资源返回 `version`/`ETag`；PUT/PATCH/DELETE 支持 `If-Match` 或 `expected_version`，冲突 409/412 带当前版本；复用 maintenance/security/quarantine CAS 模式。
- `GET /healthz`（liveness，无重依赖）、`GET /readyz`（MySQL/PG/Redis/K8s API/secret/磁盘；drain 503）；保留 `/internal/readiness` 仅供发布本地 secret 校验。
- 任务列表/详情分页；`MAX_RUNS` 改为全局队列/DB 配额，不再每进程 64。

---

## 5. Strangler 分阶段迁移

每阶段均以特性开关和路由/后端开关上线；**旧行为默认不变**，影子双写仅用于校验，绝不双写为权威。

### P0 止血与基线（无拓扑变化，可立即上线）

- **改动**：修 `quarantine_store` MySQL 占位符/claim 状态/快照脱敏/release 清标志；`groups.py` 把 rename/remove/restart 纳入操作锁、`operation()` 不查询即创建锁文件；`deploys.py` 外键 rekey 走锁、`last_good_ref` 校验；`page_ai_runs._boot_cleanup` 不跨进程误杀；`agent_runs` 固定 `.tmp` 改唯一临时名 + 本机锁；`approvals` 先 CAS claim；`proxy_map` 原子写；`backup_state.py` 覆盖 `.sqlite3`/`web/*.db`；清理生产冒烟残留；提交并打 tag 固化当前脏工作树基线；`app.py` 支持 `YATTERRA_SECRET_KEY` 环境注入、`/healthz`、`/readyz`；修 `useSSE` 游标。
- **独立上线/回滚**：单提交发布；回滚 revert 代码，数据修复前先备份；共享密钥保持原 `secret.key` 值。
- **测试/验收**：quarantine MySQL 单测与 PG/SQLite 路径；释放后无 `_quarantined`、无密码快照；`runtime.sqlite3`/`credential_exposure.db` 被备份；两 API 进程共享 cookie 密钥；`readyz` 在依赖断开时 503；日志流重连不重复。
- **指标**：丢失/损坏备份 0；生产测试残留 0；`groups.json.op-*` 不增长；前端流重连重复事件 0（客户端去重）；基线 release SHA 可重建。

### P1 角色化 + 认证短状态外置（同机多 worker 首个里程碑）

- **改动**：`YATTERRA_ROLE=api|realtime|worker|scheduler|legacy`；把 `app.py` 与各模块 import 级线程启动全部移出，加入独立入口；`gunicorn.conf.py` 按角色设 workers（API 2+，Realtime 1）；OAuth state 迁 MySQL `oauth_state` 原子消费；登录限流迁 Redis（不可用 fail-closed）；显式 `YATTERRA_MYSQL_*`/`REDIS_HOST`，不再依赖本机 `kubectl` 发现；`reload_web.sh` 支持角色/多 worker readiness 或先限同机滚动。
- **独立上线/回滚**：`YATTERRA_ROLE=legacy` + 单 worker 即回滚；OAuth 表切换开关回内存（窗口内可能掉登录，需短维护）。
- **测试/验收**：API 两副本无 `pod-watch`/`scan` 线程；OAuth 回调落任意副本成功；失败计数跨副本累计；杀任一 API 不影响另一副本；Scheduler 双副本每循环仅一个 owner；`/readyz` 检查依赖。
- **指标**：API 副本间登录态一致 100%；限流绕过 0；后台循环重复执行 0；API 启动线程数（除 gthread 池）0；单副本重启用户可见错误 0。

### P2 控制面底座 + Quarantine/安全暴露迁移（小型写域切 PG）

- **改动**：部署 `yatterra_control` 库/角色/DDL 迁移器（advisory lock 串行）；实现 `control_db` repository、`job` 队列、`job_event`、`outbox`、`api_idempotency`、`singleton_lease`；新增 `run_worker.py` 骨架（claim/heartbeat/reaper）；`quarantine`、`credential_exposure` 切 PG，密码/ token 入加密 secret 或脱敏；加 `YATTERRA_QUARANTINE_BACKEND=pg|legacy`。Dry-run 导入 + 行数/哈希校验后短窗口切换。
- **独立上线/回滚**：开关回 legacy + 停止新 worker；若已接受 PG 写，导出回放并恢复 SQLite 备份。
- **测试/验收**：并发 claim 无双执行；`kill -9` worker 租约过期后重领；步骤重复写入被唯一键阻止；release 清理状态；明文密码不在 DB/事件/备份；outbox 事件可重放且消费者幂等。
- **指标**：已接受 job 丢失 0；非幂等副作用重复 0；dead job 有告警；quarantine 重复应用 0；秘密扫描命中 0。

### P3 Groups/Deploys/Scheduler 迁 PG + 持久任务（核心控制面）

- **改动**：`grp/deploy` 表与事务 mutator；rename/delete/restart/migrate/resize 走 job + step + checkpoint + 补偿；SSE 读 `job_event`；webhook 入队立即返回，delivery 幂等；`deploys` 锁改 DB，health gate 后再更新 `active_ref/last_good_ref`；`gpu_alloc`/`defer_queue` 入 PG，删除三文件双写；`pwa_alerts.webhook_queue` 改 lease + 重试或 outbox；状态开关 `YATTERRA_STATE_BACKEND=json|pg`、`YATTERRA_JOBS_BACKEND=memory|pg`；PG 单向导出 `groups.json/deploys.json` 兼容旧只读工具，旧写路径 fail-closed。
- **独立上线/回滚**：需**维护窗口**（暂停写、drain 在途、USR2 旧代退出、备份、导入、切开关）；回滚先停 worker/写者，从 PG 导出或恢复备份并切回 json/memory。
- **测试/验收**：N API 并发创建/改成员/env/删除无 lost update、无重名/重复 index；同 deploy 并发 webhook 仅执行一次；rename/delete 中杀 worker 可续跑或补偿；SSE 跨副本；webhook 202。
- **指标**：lost update 0；重复 deploy 执行 0；webhook 202 p95 <500ms；job 入队到开始 p95 <5s；跨副本 SSE 续传成功 100%；状态不一致告警 0。

### P4 Agent/Page AI runs 与 SSE 契约统一

- **改动**：`agent_run/agent_run_event/agent_turn` 落 PG；`harness_runs`、`browser_assistant`、`page_ai_runs` 合并到 run 模型；executor worker 消费；SSE 从事件表回放；`action_result`/`stop` 走 DB + 控制消息；移除本地 history/session JSON 与 `.page_ai_runs/index.json` 权威；`useSSE`/`useEventStream`、`AiPanel` 统一游标；日志流去重/游标；`_LLM_SEM` 改 Redis 全局信号量或 worker 并发控制。v2 发现与响应头骨架上线，旧 `/api` 保留。
- **独立上线/回滚**：`YATTERRA_RUNS_BACKEND=pg|memory`；前端兼容新游标与旧 `Last-Event-ID`；回滚需 drain 活跃 run。
- **测试/验收**：A 副本启动 run，B 副本订阅完整回放；杀执行 worker 后 run 变 interrupted/按 checkpoint 续跑且事件不丢；跨副本 `action_result`/`stop` 生效；重连从游标补齐无重放错位；不存在 run 返回 404/410。
- **指标**：跨实例 run SSE 成功率 100%；假成功 action_result 0；孤儿 run 误标 0；重连重复数据 0（日志）；stop 生效 p95 <2s；gthread 被流占满导致健康检查失败 0。

### P5 Realtime 拆分 + 终端 fencing + 快照共享

- **改动**：MySQL `terminals` 加 `attachment_epoch`，修 claim/renew/release/input 条件；observer 判定改 DB 行；takeover 跨节点控制广播；旧 transport 主动关闭；`terminal_socket` 锁不包网络 emit、缓存本地租约减少每包 DB 查询；`terminal_snapshots` payload 迁 MinIO；`terminal_recovery` lease 续期/分片；新增 `run_realtime.py` 与 Terminal Broker；LB 路由 `/socket.io` 或原生 WS 到 Realtime；`PersistentTerminal.tsx` WebSocket-only；legacy PTY 停止接受旧协议或隔离单例 pod；`tencentcloud` 凭据按路由固定到持 key 节点。
- **独立上线/回滚**：LB 切回旧 `/socket.io` 路径；保留 legacy 单例与旧快照双读；旧提交可回退。
- **测试/验收**：跨副本 observer 只读成功；同 `connection_id` 重连无双 writer、旧 epoch 拒绝；takeover 后旧 transport 关闭并通知；杀 broker 后新 broker 接管同一 tmux；跨节点读快照；recovery sweep 不重复。
- **指标**：dual writer 0；stale epoch 拒绝 100%；重连恢复同一 tmux 成功率 100%；broker 故障接管 ≤ 租约 TTL + 10s；跨节点快照读取成功 100%；legacy PTY 流量 0 后下线。

### P6 Host Agent + 多节点 Worker + Ops 选主 + 入口/SPA 发布

- **改动**：新增 `host_agent`（每节点一个，白名单动作 + mTLS/HMAC + 审计）；`proxy_map`、`relay_nginx`、`groups.reload_frpc`、`hdd_quota`、`minio_svc`、`host_health`/`gpu_stats`、mirror sync 改走 agent；job `node_affinity` 路由；Scheduler 所有循环与现有 systemd daemon 的本地 flock 改 PG `singleton_lease`，区分 singleton/节点本地/分片任务；relay nginx 改多后端 upstream + 健康检查，第二 relay/connector；SPA 改 `releases/<id>` 整版本发布 + `current` 原子切换，所有 API 副本一致分发并保留 N-1 资产；`publish_spa.py` 适配，清理 root 属主旧 `release-*`；`maintenance_loop` 探针改 Service DNS。
- **独立上线/回滚**：Host 动作按开关回退本机直连（仅 WZ8）；LB 权重切回旧后端；SPA 指回旧 release。
- **测试/验收**：多节点 worker 认领与跨节点 host 动作落到正确宿主机；杀节点后租约接管；同一 singleton 周期任务不重复；relay 上游故障自动摘除；滚动/蓝绿发布期间 SPA `index.html`/`sw.js`/assets 同 release；旧标签页不 404。
- **指标**：singleton 重复执行 0；错节点宿主机副作用 0；入口单后端故障 502 持续 < 健康检查窗口；发布期间 API 5xx <0.5%；SPA 版本错配 0。

### P7 基础设施 HA、异地灾备、观测与旧路径退役

- **改动**：k3s 3 control-plane + etcd 快照、CoreDNS ≥2 去 pin、node-local DNS；PG 主备 + WAL 归档 PITR、MySQL 主从/binlog、Redis Sentinel、MinIO 分布式/版本化/对象锁；第二 relay + DNS 健康切换、内网网关双节点 + 证书同步；统一备份流水线（控制面 DB、运行 DB、配置/证书/ACME/私钥、release 制品、group 数据分级）+ 异地加密不可变副本；Prometheus/blackbox/node/systemd/DB 导出器、集中日志、独立告警通道；季度故障与恢复演练；完成 `/api/v1`、legacy `/api` 适配层、旧 JSON/SQLite、USR2/`web_supervisor` 退役。
- **独立上线/回滚**：基础设施切换均需**人工窗口**与快照；逐项切换，DNS TTL 提前降低；回滚依赖旧节点保留窗口。
- **测试/验收**：WZ8/relay/单节点断电演练；异地备份在干净环境完整恢复；leader 脑裂/租约接管测试；证书过期/续期失败演练；告警在业务 DB 故障时仍可达；压测峰值与自动回滚。
- **指标**：控制面 RPO ≤5min、RTO ≤2h；配置/入口 RTO ≤4h；备份最后成功时间与大小有外部死手告警；恢复演练通过率 100%；无单点（除已定级允许项）；告警送达独立于 WZ8。

---

## 6. 不能安全自动化、必须人工窗口的步骤

| 步骤 | 为什么不能安全自动化 | 窗口要求 |
|---|---|---|
| 逐域 JSON/SQLite → PG 切写（group/deploy/job/run） | 旧代码仍写本地文件；USR2 期间新旧 gunicorn 代并存；自动双写会 split-brain | 暂停写、drain 在途任务、等待旧代退出、备份 SHA、dry-run 导入、切开关、冒烟；保留导出回滚 |
| 移除/隔离 legacy PTY | 可能有未知客户端依赖 `?name=`/`?resume=`；活跃 shell 会断 | 公告 + 观察流量归零 + 保留单例窗口后删除 |
| 全局 `secret.key` 轮换/切换 | 会使现有会话失效或导致灰度期间互不认 cookie | 低峰窗口 + 双密钥环过渡 + 通知用户重新登录 |
| 组密码/部署 token/SSH 凭据加密迁移与轮换 | 涉及明文到密文、外部使用者协调；自动轮换会断已有脚本 | 维护窗口导出、加密写入、更新调用方、验证后销毁明文；泄露凭据需邮件/人工确认 |
| 生产状态清理（冒烟残留、`groups.json.op-*`、旧 SQLite、孤儿 snapshot） | 误删可能影响真实 group/审计 | 备份 + 清单人工复核 + 窗口执行 |
| 提交脏工作树并冻基线 release | 163 个脏路径、35 个未推提交涉及生产直接改动，需 owner 审核内容与秘密脱敏 | 人工审核、分离 secrets、打 tag、构建不可变 release |
| PG `max_connections`/`shared_buffers`/资源限制重启；建库建角色 | 需重启 `platform-infra` PG，影响 artex/sub2api/xiaoqiu 等现有库 | 维护窗口、先备份、错峰、逐服务重启 |
| k3s control-plane 3 副本/etcd 迁移、CoreDNS 去 pin | 控制面 quorum 与状态迁移不能在线随意变更 | 独立维护窗口、etcd 快照、逐节点加入、DNS 验证 |
| DB 主从切换/故障转移、k3s/etcd 恢复 | 有数据丢失/双主风险，需确认复制位点 | 人工决定切换，前后校验与只读保护 |
| relay/frps/nginx 流量切换、第二 relay 接入、DNS/VIP 变更、ACME/证书与私钥同步 | 入口全局影响；`gen.py` 当前测试失败不回滚；证书不足 30 天会拒装 | 低峰变更窗口、配置备份、`nginx -t`、TTL 预热、回滚命令就绪 |
| frpc admin 7500 公网暴露关闭、凭据轮换 | 断管理连接；需同步更新调用方 | 人工确认调用方后防火墙封禁 + 凭据轮换 |
| 计费 enforcement 开关/单价/自动停机策略变更 | 直接涉及扣费与停 pod，错误影响用户 | 财务/运营窗口，先 shadow/观察，准备恢复命令 |
| 删除旧 systemd timer、旧 JSON 文件、旧快照与旧 release 资产 | 需确认无 read 路径与回滚窗口已过 | 人工核对引用 + 保留冷备后执行 |

---

## 7. 文件级落点与最小首批实现

### 7.1 文件级落点

| 领域 | 主要文件 |
|---|---|
| 进程/入口 | `/opt/yatterra/web/app.py`、`/opt/yatterra/web/gunicorn.conf.py`、`/opt/yatterra/scripts/web_supervisor.py`、`/opt/yatterra/scripts/reload_web.sh`；新增 `/opt/yatterra/web/run_api.py`、`run_realtime.py`、`run_worker.py`、`run_scheduler.py`、`runtime_config.py`；`/opt/yatterra/systemd/` 与线上 units |
| 认证/会话 | `/opt/yatterra/web/oauth2_login.py`、`/opt/yatterra/web/api/auth.py`、`/opt/yatterra/web/users.py`、`/opt/yatterra/web/app.py`（load_secret_key/cookie/OAuth 回调）、新增 `session_store.py`；MySQL `oauth_state`/`session` 迁移 |
| 控制 DB/任务/outbox | 新增 `/opt/yatterra/web/control_db.py`、`/opt/yatterra/web/migrations/control/*.sql`、`job_queue.py`、`outbox.py`、`job_runner.py`、`scheduler_runner.py`、`host_agent.py`；复用 `/opt/yatterra/web/db_svc.py` 运维 PG |
| 组/部署/调度 | `/opt/yatterra/web/groups.py`、`deploys.py`、`scheduler.py`、`defer_queue.py`、`proxy_map.py`、`nodes.py`、`approvals.py`、`pwa_alerts.py`、`lifecycle.py` |
| Quarantine/安全 | `/opt/yatterra/web/quarantine_store.py`、`quarantine_worker.py`、`quarantine.py`、`runtime_db.py`、`credential_exposure.py`、`scripts/migrate_runtime_sqlite.py` |
| 任务/run/SSE API | `/opt/yatterra/web/op_jobs.py`、`rename_jobs.py`、`migrate_jobs.py`、`agent_runs.py`、`harness_runs.py`、`page_ai_runs.py`、`browser_assistant.py`、`llm.py`、`api/pods.py`、`api/agents.py`、`api/ai.py`、`api/security.py`、`api/maintenance.py`、`api/__init__.py` |
| 实时终端 | `/opt/yatterra/web/terminal_socket.py`、`terminal_registry.py`、`terminal_recovery.py`、`terminal_snapshots.py`、`tmux_terminal.py`、`minio_svc.py`；前端 `/opt/yatterra/web/frontend/src/components/terminal/PersistentTerminal.tsx` |
| 前端口径/流 | `/opt/yatterra/web/frontend/src/hooks/useSSE.ts`、`src/api/client.ts`、`src/api/*.ts`、`src/sw.ts`、`src/components/LogViewer.tsx`、`AiPanel.tsx`、`GlobalAiAssistant.tsx`、`publish_spa.py`（`/opt/yatterra/web/frontend/scripts/publish_spa.py`） |
| 运维/入口/备份 | `/opt/yatterra/web/relay_nginx.py`、`host_health.py`、`gpu_stats.py`、`hdd_quota.py`（如存在）、`/opt/yatterra/scripts/backup_state.py`、`/opt/ssemarket-internal/gen.py`、`sync_cert.sh`、`/opt/ssemarket-internal` 备份脚本、`/etc/nginx`/`/opt/frp`/systemd timers、`platform-infra` 部署清单；新增统一观测/备份/恢复脚本 |
| 文档/契约 | `/opt/yatterra/web/api/README.md`、`api/SKILL.md`（清除不存在 `v1.py`）、OpenAPI/JSON Schema、`docs/operations.md` 更新 |

### 7.2 最小首批实现（Batch-0，建议 1–2 个迭代，不含状态切写）

按依赖顺序：

1. **共享配置与健康/发现骨架**
   - `app.py`：`YATTERRA_SECRET_KEY`/`YATTERRA_ROLE` 读取、`GET /healthz`、`GET /readyz`、响应头 `X-Yatterra-Release`/`X-Request-Id`、`GET /.well-known/yatterra` 最小能力字段。
   - `gunicorn.conf.py`：workers 由 `YATTERRA_GUNICORN_WORKERS` 控制，默认仍 1；预检注释更新。
   - `users.py::_discover_mysql_host`、`kvcache._get_redis` 支持显式 env，不再硬依赖本机 `kubectl`。
2. **角色化与去后台线程**
   - 新增 `run_api.py`/`run_realtime.py`/`run_worker.py`/`run_scheduler.py`（初期 scheduler 可运行现有循环但加占位选举）；将 `cert_alerts`、`scan_svc`、`quarantine_worker`、`group_guard`、`podwatch`、`metrics`、`insight`、`terminal_recovery`、`ide_agent.resume_goals` 的启动从 import 移到 scheduler 入口；去掉 `_autostart_ok` 的“命令行含 gunicorn 即启动”。
   - 删除 `app.py` 未使用 `_LOGIN_FAILS` 重复字典。
3. **认证短状态共享**
   - `oauth2_login.py` + 新增 MySQL `oauth_state` 迁移：state/PKCE 一次性原子消费；`app.py` 回调切用；删除 `api/auth.py` 重复死回调或复用。
   - `api/auth.py` 登录失败计数迁 Redis（TTL、真实客户端 IP 解析）；Redis 不可用 fail-closed。
4. **P0 止血修复**
   - `quarantine_store.py`：`?`→适配层/`%s`、状态限制、lease 心跳与 step fence、脱敏；`quarantine_worker` release 清 `_quarantined` 或改 overlay；补测试。
   - `groups.py`：rename/remove/restart 获取操作锁；`operation()` 只读不创建锁文件或集中锁目录。
   - `deploys.py`：`_rekey_deploys`/`_purge_group_artifacts` 走 `_state_lock`；`skip_if_same_ref` 以健康 + `last_good_ref` 为准。
   - `page_ai_runs.py`：删除 import 期全表 `_boot_cleanup`，改租约/owner 判定。
   - `agent_runs.py`：history/session 唯一 tmp 名 + 本机 `flock`。
   - `approvals.py`：CAS claim 后执行；`proxy_map.py` 原子写。
   - `scripts/backup_state.py`：覆盖 `.sqlite3`、`web/*.db`、systemd/scripts/nginx/frp 配置，并加 SHA-256 清单；先跑一次人工验证备份；清理生产的 `quarantine-smoke-*` 与测试锁残留（人工确认后）。
5. **前端流修复**
   - `useSSE.ts` 保留/回传 `lastEventId`，手动重连拼 `?after=`，区分 4xx/5xx；`LogViewer.tsx` 去重；为 `?after=` 协议同步服务端读取兼容（现有 `after` 参数保留）。
6. **底座雏形（只建不切）**
   - 新增 `control_db.py` + `migrations/control/0001_init.sql`（`schema_migrations/grp/deploy/job/job_step/job_event/outbox/api_idempotency/consumer_inbox/singleton_lease`）+ 幂等迁移器；`run_worker.py` 支持 claim/heartbeat/reaper 最小实现及单测；特性开关默认关闭，不接任何生产写路径。
   - 增加 CI：PG 临时库跑 claim 并发、lease 过期、幂等冲突测试；quarantine MySQL/PG 测试；备份恢复 smoke。

**Batch-0 明确不做：** 不切 `groups.json`/`deploys.json` 权威；不启多节点；不改 Host 副作用；不启 Kafka；不删除 legacy PTY；不改计费结构。这样首批可在一台机器上独立灰度、随时回退，并直接解锁 P1 的同机多 worker 与后续 P2/P3 的状态切写。