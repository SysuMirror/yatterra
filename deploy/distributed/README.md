# distributed

分布式角色部署的配置示例、router 模板与说明。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `config.example.json` — 主机配置模板（占位/示例值）
- `config.json` — 真实主机配置（gitignored，禁止提交；仓库中不应存在敏感值）
- `router.conf.template` — router nginx 模板

## 用法

```bash
cp deploy/distributed/config.example.json deploy/distributed/config.json
chmod 600 deploy/distributed/config.json
# 按实际主机修改 root/python/gunicorn/nginx/端口/render 目录/service 用户
sudo python3 scripts/deploy_roles.py install
sudo python3 scripts/deploy_roles.py activate
```

配置缺失时 `deploy_roles.py` 严格失败（`--config` / `YATTERRA_DEPLOY_CONFIG` 指向不存在的路径也会失败），不会静默回退到 example。

### 配置字段要点

- 基础字段：`root`（必填）、`python`、`gunicorn`、`nginx`、`kubeconfig`、`env_file`、`rendered_dir`。
- 角色端口：`router.listen/api_bind/realtime_bind`、`router.pid_file/log_dir`、`api.workers/max_requests`。
- `control_db`：`scripts/provision_control_db.py` 读取它创建/迁移控制库。
- `units` / `extra_units`：显式追加安装的 unit 或 drop-in 名（例如
  `"yatterra-billing-settle.service"`、`"yatterra-maintenance.service.d/probes.conf"`）。
  `install` 默认只安装角色 + state-backup 的 6 个单元；只有这里显式列出的才会额外渲染/安装，
  且 `install`/`activate` 都不会自动 start 未授权服务。
- 新模板渲染 token（`deploy_roles.py render_context` 提供默认值）：
  - `fleet_sampler.*` → `@FLEET_USER@/@FLEET_GROUP@/@FLEET_ENV_FILE@/@FLEET_DB@/@FLEET_INTERVAL@`
  - `billing_settle.interval` → `@BILLING_INTERVAL@`
  - `maintenance.*` → `@MAINTENANCE_PROBES@/@MAINTENANCE_ENABLED@/@MAINTENANCE_MODE@/@MAINTENANCE_INTERVAL@`
  - `feat_loop.interval` / `usage_meter.interval`
  - `mihomo.selector` → drop-in `MIHOMO_SELECTOR`
  - `ipip.config` / `ipip.role` → `yatterra-egip.service`
  - `service_user` / `service_group` → 需要特权/运行用户的单元
- 全部模板可用 `python3 scripts/deploy_roles.py install --render-all` 只渲染校验（不写盘）。
- 与已安装 `/etc/systemd/system` 的只读漂移审计：
  `python3 scripts/systemd_assets.py --check --json`。
- 互联/入口/DNS/证书/IPIP 的站点配置在 `deploy/interconnect/`（见其 README），
  `deploy_roles.py` 不直接修改 `/opt/frp` 或生产 nginx。
