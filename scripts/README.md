# scripts

仓库级运维脚本（部署、迁移、备份、互联/入口/证书/清理、只读审计），必须支持 `--help`
且不依赖硬编码个人路径/主机/IP/域名/凭证。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。
- 变更生产配置的脚本默认 dry-run/`--check` 输出 diff，只有显式 `--apply` 才写，并在
  写前加锁、备份、校验，失败回滚；文档列出的维护窗口步骤不得自动执行。

## 当前文件

| 脚本 | 作用 | 关键参数 |
|---|---|---|
| `backup_state.py` | 根权限状态快照（SQLite 在线备份 + integrity_check + SHA256SUMS/外部 sidecar） | 默认备份；`--dry-run` 列清单；`--verify [ARCHIVE]` 校验归档；`--config` 配置 include targets/exclude/control_db_dump；兼容 `YATTERRA_*` env |
| `deploy_roles.py` | 按 `deploy/distributed/config.json` 渲染/安装角色单元、router 配置、可选显式 units | `install` / `activate` / `rollback` / `status`；`--config`；`--render-all` 仅渲染校验；配置缺失严格失败；不自动 start 未授权服务 |
| `systemd_assets.py` | 仓库 systemd 模板/静态 unit vs `/etc/systemd/system` 的只读 diff/audit | `--check`（有漂移返回 1）、`--json`、`--repo`、`--unit-dir`、`--config`；绝不写盘/重载 |
| `relay_dns_sync.py` | 通用化内网 DNS/relay nginx 网关生成（原 `/opt/ssemarket-internal/gen.py`）+ frpc 模板渲染 | `--config`；默认 `--check` 输出 diff；`--apply` 锁+备份+`nginx -t`+reload+失败回滚；`--render-frpc` 仅 stdout |
| `cert_sync.py` | 通用化证书拉取/校验/同步（原 `sync_cert.sh`） | `--config`；默认 `--check`；`--apply` 锁+备份+校验+reload+回滚+审计/通知；`--json` |
| `ipip_link.py` | 通用化 IPIP link/路由/策略规则（原 `/usr/local/sbin/yatterra-egip.sh`） | `--config --role ROLE`；默认 `--check` 打印命令计划；`--apply` 锁+快照+校验+失败回滚 |
| `retention_cleanup.py` | SPA staging 保留最近 N、旧 backups 保留天数、自定义目录/文件规则清理 | 默认 `--check` dry-run；`--apply` 才删；`--config`/CLI 参数；`--json` |
| `migrate_group.py` | 组迁移 CLI；权重是否复制通过参数控制 | `GROUP NODE` |
| `provision_control_db.py` | 通过 kubectl 幂等创建控制库 role/database、写 `.env`、执行迁移 | 读取 `deploy/distributed/config.json` `control_db` 段 |
| `reload_web.sh` | legacy 单进程平滑重载（角色拓扑用 `systemctl restart yatterra-api` 等） | `[release-id]` |
| `web_supervisor.py` | legacy `yatterra-web` 监督进程 | — |

### 新脚本配置与选项速查

- `relay_dns_sync.py` / `cert_sync.py` / `ipip_link.py` 读取统一互联配置（示例
  `deploy/interconnect/config.example.json`，env `YATTERRA_INTERCONNECT_CONFIG` 或
  `--config`）。所有密钥用 `env:NAME`；脚本不修改生产 `/opt/frp` 或其他主机配置。
- `backup_state.py` 配置示例（JSON，`--config` 或 `YATTERRA_STATE_BACKUP_CONFIG`）：
  ```json
  {
    "include": ["state", "harnesses", "kb_uploads", "podwatch_profiles",
                 "secret_key", "readiness_secret", "release",
                 "deploy_config", "systemd_assets"],
    "exclude": ["*.example"],
    "control_db_dump": {
      "enabled": false,
      "command": ["pg_dump", "--format=custom", "--file={out}"],
      "archive_path": "control-db/yatterra_control.dump",
      "env": {"PGPASSWORD": ""},
      "allow_failure": false
    }
  }
  ```
  `include` 省略时默认包含全部 target；也可用 `YATTERRA_STATE_BACKUP_TARGETS` 逗号列表覆盖。
  `control_db_dump` 默认关闭；命令 stdout 或 `{out}` 文件以 0600 写入快照并进 SHA256SUMS。
- `retention_cleanup.py` 规则示例：`spa_staging`（`path`/`keep_releases`/可选 `keep_days`）、
  `backups`（`path`/`keep_days`/`glob`/可删对应 `.sha256` sidecar）、`rules`
  （`path`/`pattern`/`keep_days`/`type: file|dir`/`recursive`/`keep_count`）。
  `--apply` 在锁内重新扫描后删除；符号链接永不跟随/删除。
- `systemd_assets.py` 只读：不复制/不改 `/etc/systemd/system`；修改生产 unit 仍走
  `deploy_roles.py install` 或维护窗口人工步骤。
