# systemd/ — 后台守护 unit 副本与模板

平台 systemd 服务的仓库副本与**模板**，方便版本管理与对照。

## ⚠️ 仓库不是生效位置

生效的是 `/etc/systemd/system/`。改这里**不会**改变服务行为；不要手工编辑渲染结果。

```bash
# 生效位置（只读查看）
ls /etc/systemd/system/yatterra* /etc/systemd/system/sse-* /etc/systemd/system/gpu-scheduler* /etc/systemd/system/mihomo*
systemctl cat yatterra-api
```

## 模板 vs 静态副本

- `*.service.template` / `*.timer.template` / `*.conf.template`（含 `*.service.d/` 下
  drop-in 模板）：**唯一可渲染源**。由 `scripts/deploy_roles.py` 按
  `deploy/distributed/config.json`（示例 `config.example.json`）渲染，所有
  根路径/用户/端口/探针/selector 都是 `@TOKEN@`；示例配置必须能渲染全部模板且不残留
  `@TOKEN@`。
  - `deploy_roles.py install` 只安装角色 + state-backup 6 个单元，以及配置里
    `units`/`extra_units` **显式列出**的 unit/drop-in；`install`/`activate` 不自动
    start 未授权服务。
  - `deploy_roles.py install --render-all` 只渲染校验全部模板（不写盘）。
  - 覆盖已有 unit 前会备份到 `<unit-dir>/.yatterra-backups/<stamp>/`（可用
    `unit_backup_dir` 配置）。
- 无 `.template` 后缀的静态文件（如 `gpu-scheduler.service`、`mihomo-guard.service`、
  `sse-pressure-writer.service` 等）：历史参考副本，含部署路径占位；不在
  `deploy_roles.py` 自动安装清单内。需要上生产时按站点配置渲染/人工审核。
- 只读漂移审计：`python3 scripts/systemd_assets.py --check --json`
  对比仓库静态文件 + 渲染后模板 与 `/etc/systemd/system`；**绝不写盘/重载**。

## 模板清单（现已入库）

角色/备份（原有）：
`yatterra-api.service.template`、`yatterra-realtime.service.template`、
`yatterra-scheduler.service.template`、`yatterra-router.service.template`、
`yatterra-state-backup.service.template`、`yatterra-state-backup.timer.template`。

本批补齐（生产已存在但原仓库缺失）：
`yatterra-billing-settle.service.template`、`yatterra-egip.service.template`、
`yatterra-feat-loop.service.template`、`yatterra-fleet-sampler.service.template`、
`yatterra-maintenance.service.template`、`yatterra-module-reboot.service.template`、
`yatterra-module-reboot.timer.template`、`yatterra-node-label-sync.service.template`、
`yatterra-node-label-sync.timer.template`、`yatterra-pwa-alert-monitor.service.template`、
`yatterra-pwa-alert-queue.service.template`、`yatterra-req-estimator.service.template`、
`yatterra-usage-meter.service.template`、`yatterra-web.service.template`（legacy）。

缺失 drop-in 模板：
- `yatterra-fleet-sampler.service.d/mysql.conf.template` → `@FLEET_ENV_FILE@`
- `yatterra-maintenance.service.d/probes.conf.template` → `@MAINTENANCE_PROBES@`
  （探针地址配置化，禁止写死 ClusterIP）
- `mihomo-guard.service.d/10-selector.conf.template` → `@MIHOMO_SELECTOR@`

另提供 `yatterra-web.service.d/llm-concurrency.conf.template`（`@LLM_MAX_CONCURRENCY@` /
`@LLM_MAX_RETRIES@`）。旧的静态 `systemd/yatterra-web.service.d/llm-concurrency.conf`
仍被根 `.gitignore` 的 `*.conf` 规则忽略；该规则需在允许改 `.gitignore` 的单独改动中放行
`*.service.d/*.conf`，本批不修改 `.gitignore`。

## 静态参考服务清单

| unit | 入口 | 作用 |
|---|---|---|
| `yatterra-web` | `web/app.py`（gunicorn） | 管理 GUI + REST API + 后台线程（legacy） |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | 多主机指标采集 → SQLite |
| `yatterra-req-estimator` | `web/req_loop.py` | EWMA 估算 k8s requests |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU 压力迁移 / 驱逐 |
| `sse-pressure-writer` | `web/pressure_writer.py` | 写主机压力信号（root） |
| `sse-priority-kill` | `web/priority_kill.py` | 按 PRIORITY 驱逐（root） |
| `yatterra-pwa-alert-monitor` | `web/pwa_alerts.py` | Pod 告警 → PWA 推送 |
| `yatterra-pwa-alert-queue` | `web/pwa_alerts.py` | 推送队列 worker |
| `mihomo-guard` | `host/mihomo-guard`（+ `.timer` 每 2min） | 宿主 mihomo 代理看门狗 |
| `yatterra-node-label-sync` | `web/node_label_sync.py`（+ `.timer` 每 5min） | GPU 库存 → 节点标签 |
| `yatterra-feat-loop` | `web/feat_loop.py` | 时序特征底座采样 |
| `yatterra-usage-meter` | `web/usage_meter.py` | 计费用量采样 |
| `yatterra-module-reboot` | `web/module_reboot.py`（+ `.timer` 每 1min） | NVIDIA 模块升级重启调度 |
| `yatterra-billing-settle` | `web/billing_settle.py --interval 3600` | 计费结算守护 |
| `yatterra-maintenance` | `web/maintenance_loop.py` | AI 自动维护循环 |
| `yatterra-egip` | `scripts/ipip_link.py --apply` | IPIP link + policy routing |

## 环境变量

所有 unit 通过 `EnvironmentFile` 读 `<平台根目录>/.env`（部分模板可选 `-` 前缀）。
真实部署的域名/路径/探针/selector 必须写在 `.env` 或 `deploy/distributed/config.json`
中；不要直接修改渲染产物。覆盖单变量优先用配置或 drop-in 模板，不要手改生产 unit：

```bash
sudo systemctl edit yatterra-api       # 生成 /etc/systemd/system/yatterra-api.service.d/override.conf
```

细节见 [SKILL.md](SKILL.md)；手动维护窗口步骤见 `docs/workflows.md` 与
`docs/distributed/runbook.md`。
