# 凭据轮换与审计手册

本文记录 Yatterra 凭据的存放位置、消费方、已完成的轮换/退役状态，以及后续高影响凭据的
一次性窗口轮换步骤。禁止在文档、日志或命令行参数中写入真实密钥。

## 凭据清单

| 凭据 | 来源/配置 | 主要消费方 | 状态 |
|---|---|---|---|
| 节点 SSH 密码 / sudo 密码 | `remote_hosts.json` | `remote_hosts.py`、`fleet_monitor.py`、节点迁移 | 已退役：远程 sse 密码已随机轮换且不落盘；`remote_hosts.json` 仅保留 `identity_file` + `sudo_nopasswd` |
| 节点 SSH 私钥 | `identity_file`（按节点配置） | fleet sampler、平台 root 进程 | 保持原 key；`/home/sse/.ssh/id_ed25519` 同时用于 GitHub，不可单方面轮换 |
| frpc 管理密码 | `/opt/frp/frpc.toml` + `.env FRPC_ADMIN_PASS` | `groups.reload_frpc`、`host_health` | 已轮换；管理面仅 `127.0.0.1:7500`，配置文件 600，移除 `web-gui` 公网映射 |
| frps 管理密码 / 客户端 token | 远端 `/opt/frp/frps.toml` + 本地/远端 frpc 配置 | WZ8 frpc、frpc-internal、spark frpc、spark frpc-comfyui | 已一起轮换；远端管理仅 `127.0.0.1:7501`，配置 600 |
| 平台 session secret | `.env YATTERRA_SECRET_KEY` + `web/secret.key` | Flask session/OAuth | 待集中窗口轮换（会使现有登录失效） |
| 控制面 PG 密码 | `.env YATTERRA_CONTROL_DB_PASSWORD` + PG role | `control_db`、scheduler lease | 待集中窗口轮换（需同步 PG role） |
| MySQL/Redis/Postgres/Qdrant/MinIO 管理员凭据 | `.env`、`db.conf`、`db_creds.json`、K8s db-creds、Pod env | 全平台与所有 Pod | 未轮换：需同步所有 Deployment/Secret 并滚动重启，必须单窗口执行 |
| 组密码/用户密码/API token/部署 webhook secret | `groups.json`、MySQL、deploys.json | 用户、Pod、webhook | 按用户/组生命周期逐个轮换，不能批量重置 |
| `credential_identity.key` | 平台根目录 | 凭据暴露扫描脱敏 | 不轮换（轮换会使历史脱敏指纹不可关联） |

## 轮换前代码鲁棒性约束（已落实）

- `remote_hosts` 优先 key；sudo 优先 `sudo_nopasswd`/`sudo -n`，不走 `echo password | sudo -S`；legacy 密码只通过 SSH 环境变量或 stdin 传递，不进本地/远端 argv。
- 远端采集 `collect()` 把 sudo 密码放 stdin，不传 base64 argv；没有密码时 `_COLLECT` 使用 `sudo -n docker inspect`。
- 远端主机采集 `all_hosts()` 并发执行（最多 8 路）并保持顺序，避免多主机串行阻塞面板。
- `remote_hosts.json`、frpc/frps 配置、`.env` 均保持 0600；凭据备份在验证后删除，不长期保留旧密钥副本。
- `deploy_roles.py activate` 失败自动回滚；配置缺失不会静默使用 example。
- API/worker 启动不执行终端表 MySQL DDL；应用配置在启动时加载，轮换 `.env` 后必须按角色重启 `yatterra-api`、`yatterra-scheduler`（以及需要新密钥的 `yatterra-realtime`）。
- `db_svc._ensure_conf` 原子写 + fsync；`groups.rewrite_frpc` 加锁原子写。

## 已完成的安全轮换记录（2026-12-18）

1. 逐台远端节点验证 `identity_file` 登录与 `sudo -n true` 成功。**必须**跑 `python3 scripts/fleet_key_check.py`（用平台同款 ssh 参数 `IdentitiesOnly+BatchMode`、`sudo -n`，不借 ssh-agent）——2026-12-18 这轮曾漏装 spark 的新 fleet 公钥，交互 ssh 因 agent 里的旧 key 仍能登录把问题掩盖了，直到删组时报 `Permission denied (publickey)` 才暴露。
2. 退役 `remote_hosts.json` 中明文 `password`/`sudo_password`，写 `sudo_nopasswd: true`，文件 0600。
3. 轮换 4 台远端节点 `sse` 登录密码（随机生成不存储），验证旧密码失败、key+sudo 正常。
4. 轮换 frpc admin 密码、frps admin 密码和 frps auth token；同步 WZ8 `frpc.toml`、`frpc-internal.toml` 及 spark 的 `frpc.toml`、`frpc-comfyui.toml`；管理面绑定 loopback，移除 `web-gui`，配置文件 600；验证 170 条本地隧道与公网健康检查恢复。
5. 清理 `/opt/frp`、远端 frps 与 spark 上的旧 `.bak` 凭据副本；清理本轮临时备份。

## 剩余高影响凭据：一次性维护窗口清单

1. 生成新 `YATTERRA_SECRET_KEY`，同步 `.env` 与 `web/secret.key`，重启 `yatterra-api/realtime/scheduler`（用户需重新登录）。
2. 轮换控制面 PG role 密码并同步 `.env`，重启 scheduler/api。
3. 数据库/对象存储根凭据：
   - 先备份 `db.conf`、`db_creds.json`、K8s `db-creds` Secret 与相关 Deployment 清单。
   - 逐个服务 `ALTER USER` / `redis ACL SETUSER` / `Qdrant api_key` / `POSTGRES ALTER ROLE` / MinIO root secret。
   - 同步 `.env`、`db.conf`、`db_creds.json`、K8s Secret；按依赖顺序滚动重启 `db-svc`、`minio`、`qdrant`、`redis`、`postgres` 和平台角色。
   - 每步验证连接与业务健康；失败回滚旧 Secret/配置并重启。
4. SSH 私钥：`/home/sse/.ssh/id_ed25519` 与 GitHub 共用，需同步换 GitHub key 和所有 authorized_keys 才能退役；按维护窗口独立执行。

## 第二轮安全轮换（2026-12-18，ARTEX 复测修复）

1. 用户口令：轮换 `mony`、`admin`、`unisso` 弱口令；删除 ARTEX probe 账号 `uni_680345f6-...` 与 `probe6471` 组/资源；全部旧 API token 清空，`api_tokens.token_hash` 升级为 `hmac$v1$`（pepper=env `YATTERRA_TOKEN_PEPPER` 或 `web/secret.key`，旧裸 sha256 验证时升级）。
2. 会话：轮换 `.env YATTERRA_SECRET_KEY` + `web/secret.key`；`YATTERRA_SESSION_COOKIE_DOMAINS=host-only`（cookie 仍 HTTPS 下带 Secure/HttpOnly/SameSite=Lax，但不再下发父域 Domain）；`YATTERRA_OAUTH_NEW_USER_ROLE=guest`（OAuth 自动建号默认 guest）。
3. 平台根凭据：轮换 MySQL root、Redis default ACL、Postgres postgres role、Qdrant api_key、MinIO root user/password（同步 K8s `db-creds`/`minio-creds`、`.env`、`db.conf`、`minio.conf`、`db_creds.json` 中 qdrant 记录，及 rag/ssemarket-rag/tuling 引用处），并滚动重启对应 platform-infra 组件与 yatterra 角色服务；轮换 `yatterra_fleet` MySQL 口令（`.runtime-fleet.env`）；轮换 ARTEX `jwt.key` 与 postgres `artex` 角色口令（`config.json`）。
4. 主机/密钥：移除 spark/xfusion/egress 上 `fleet-root-persist` 后门公钥；轮换 `tencentcloud_ed25519`（同步 215 `/root/.ssh/authorized_keys`）、`ssedgx_tunnel`/`robodojo_tunnel`、spark `id_ed25519_gpu` 与 WZ8 `/home/sse/.ssh/id_ed25519`（host 侧授权全部改新 `id_ed25519_fleet`，`remote_hosts.json` 同步；旧 GitHub 用途 key 保留给用户自行轮换）；`k3s.yaml` 收紧 0600；停掉 spark `127.0.0.1:8899` http.server；`ssh-tunnel.service` 去掉明文口令改用 key；依赖 kubectl 的 `platform-infra-backup.service`、`ssemarket-internal-gen.service` 改 root 运行以适配 k3s.yaml 0600。
5. ops agent：`YATTERRA_AUTO_APPROVE=off`；宿主机 runner/审批拒绝 Bearer（仅交互式 session）；敏感平台配置、`.env`/`.ssh`/`groups.json`/`remote_hosts.json`/`db_creds.json`/`secret.key` 等路径与平台根 glob 硬拒绝；`/api/agents/*` 只允许交互式 session 启动 host agent。
6. 仍建议后续窗口处理：GitHub 用的 `/home/sse/.ssh/id_ed25519` 私钥同步更换 GitHub key；平台内组密码/租户凭据（groups.json、db_creds.json、minio_keys.json）按租户逐个轮换；NFS 导出（sec=sys/no_root_squash）迁移到鉴权/网络隔离；K8s Deployment 内明文 env 迁移到 Secret。
