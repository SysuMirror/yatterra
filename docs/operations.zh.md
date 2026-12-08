# 运维指南（简体中文）

[English](operations.zh.md) · [简体中文](operations.zh.md) · [繁體中文（香港）](operations.hk.md)

Day-2 运维：服务、监控、备份、计费、安全、FAQ。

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
# 后端改动之后
sudo systemctl restart yatterra-web
sudo journalctl -u yatterra-web -n 50 --no-pager
curl -s http://127.0.0.1:8090/health

# 前端改动之后
cd web/frontend && npm run build:stage && sudo npm run publish:spa -- --staging <output>

# 单元测试
PYTHONPATH=/srv/yatterra/web python3 -m unittest discover -s /srv/yatterra/web/tests -v

# 手动调模块（永远如此）
set -a; . web/env.sh; set +a

# 代码/manifest 改动后重渲染某个组（从权威记录重新生成落位、
# GPU 注入、hostPath）
python3 -c "import groups; groups.apply_group(groups.load_state()['groups']['NAME'])"
```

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
