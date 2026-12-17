# interconnect — 互联/入口/DNS/证书/IPIP 资产

把原先散落在单机 `/opt/ssemarket-internal/gen.py`、`sync_cert.sh` 与
`/usr/local/sbin/yatterra-egip.sh` 的站点逻辑通用化入库。**仓库只提供配置示例、
模板与脚本；所有脚本默认 dry-run/`--check` 输出 diff，只有显式 `--apply` 才写，
且不会自动修改生产 `/opt/frp`、`/etc/nginx`、CoreDNS 或内核路由。**

## 当前文件

- `config.example.json` — 统一站点配置示例（所有主机/IP/域名/key/路径/端口/命令来自这里或 env）
- `frpc.toml.template` — frpc 配置模板（admin 强制 loopback，禁止公网管理映射）
- `nginx-internal.conf.template` — 内网 TLS 网关 nginx 配置模板（含 per-host server 模板段）
- `ipip-route.example.toml` — IPIP link + policy routing 配置示例（对应 `ipip` 段）

`config.json` 含站点密钥/拓扑，复制示例后放到 gitignored 路径（例如
`deploy/interconnect/config.json`，`chmod 600`）；脚本严格拒绝缺失配置，不会回退示例。
密钥字段一律使用 `env:VAR_NAME` 引用，不要把明文密码/token 写进配置文件或日志。

## 脚本与安全流程

### 1. 内网 DNS / nginx 网关生成 — `scripts/relay_dns_sync.py`

```bash
# 默认 dry-run：推导映射并输出 nginx / CoreDNS unified diff，不写任何文件
python3 scripts/relay_dns_sync.py --config deploy/interconnect/config.json --check

# 仅渲染 frpc 模板到 stdout 供人工审阅（绝不写入 /opt/frp）
python3 scripts/relay_dns_sync.py --config deploy/interconnect/config.json --render-frpc

# 维护窗口内显式 apply（需要权限；内部加锁/备份/nginx -t/失败回滚）
sudo python3 scripts/relay_dns_sync.py --config deploy/interconnect/config.json --apply
```

推导链（任一环缺失则该子域跳过并保持走公网，安全降级）：
relay sdpy 子域配置（子域→23xxx）→ relay host nginx（23xxx→13xxx）→
本机 `frpc.toml`（13xxx→32xxx）→ kubectl NodePort 集合（32xxx 必须存在）。

`--apply` 流程：`flock` → 备份旧 nginx 配置/ConfigMap → 原子写 → `nginx -t` →
`nginx -s reload` → 写 CoreDNS ConfigMap；任一步失败恢复备份并（nginx）回滚重载。
`privileged_prefix`（示例 `["sudo","-n"]`）与所有命令均可配置；`coredns.enabled=false`
时只处理 nginx。

### 2. 证书同步 — `scripts/cert_sync.py`

```bash
python3 scripts/cert_sync.py --config deploy/interconnect/config.json --check
sudo python3 scripts/cert_sync.py --config deploy/interconnect/config.json --apply
```

从 `cert_sync.source`（受限 ssh 命令或本地文件）取 bundle，按 `separator` 拆
fullchain/privkey，用 `openssl` 校验 PEM、证书/私钥匹配与有效期
（`min_valid_days` 过期/无效即失败，`warn_days` 内仅告警）。`--apply` 加锁、逐 target
备份、原子安装（`fullchain_mode`/`key_mode`）、执行 `validate_cmd` 与 `reload_cmd`；
失败回滚所有已改文件并尽力 reload，同时追加 `audit_log` 并调用 `notify_cmd`。

### 3. IPIP link / policy routing — `scripts/ipip_link.py`

```bash
python3 scripts/ipip_link.py --config deploy/interconnect/config.json --role node-a --check
sudo python3 scripts/ipip_link.py --config deploy/interconnect/config.json --role node-a --apply
```

按 `ipip.roles.<role>` 生成 `ip link add type ipip` / `ip link set up mtu` /
`sysctl rp_filter` / `ip rule` / `ip route replace` / `iptables -C/-I` 计划；
dry-run 只做只读探测并打印将执行的命令。`--apply` 加锁、把当前 link/rule/route/sysctl
快照保存到 `backup_dir`、执行后做只读校验，失败按逆序 undo 回滚。
`yatterra-egip.service.template` 渲染后调用本脚本的 `--apply`。

## frpc 模板与安全约束

`frpc.toml.template` 由 `relay_dns_sync.py --render-frpc` 渲染到 stdout，人工审阅后
再在维护窗口替换（脚本不会改 `/opt/frp`）：

- `webServer.addr` 必须是 loopback（`127.0.0.1`/`::1`）；渲染器遇到非 loopback 直接报错；
- 禁止任何把管理端口（默认 7500）映射到公网的 proxy（例如 `web-gui`）；渲染器拒绝
  同端口/含 `web gui` 的 proxy；
- 渲染产物含密钥，落盘必须 `0600`；token/密码通过 `env:` 引用；
- 内部 frpc 的 ClusterIP 应改为 K8s Service DNS 发现，不写死 ClusterIP。

## 上线顺序（均为维护窗口人工操作）

1. 复制 `config.example.json` 为 gitignored 配置并填站点值（密钥用 env ref）；确认
   文件权限 `0600`、模板路径/输出路径正确。
2. 运行 `relay_dns_sync.py --check` / `cert_sync.py --check` / `ipip_link.py --check`
   审阅 diff 与计划；先只读核对生产当前状态。
3. 备份生产当前配置/证书/internal frpc/路由；逐个脚本 `--apply`，按文档验证入口、
   证书到期时间、`nginx -t`、ip rule/route 与 CoreDNS 解析。
4. 回滚：脚本失败会自动回滚当前事务；人工回滚使用 `backup_dir` 中带时间戳的备份
   （或 `/etc/nginx`、`/etc/frp` 原有备份）+ `nginx -s reload` / `systemctl reload frpc`。
5. 轮换凭据/frpc token/SSH key、关闭公网管理端口（17500/2222）、删除 `web-gui` 映射
   属于独立窗口人工审批事项，不在这些脚本中自动执行。
