# YatTerra（简体中文）

**自托管的多租户团队/实验室开发平台 —— 每个组在 Kubernetes 集群上得到一个真实的 Ubuntu 容器，经 SSH/Web 中继暴露到公网，而集群自己照顾自己。**

[English](../README.md) · [简体中文](README.zh.md) · [繁體中文（香港）](README.hk.md)

> 深入指南：[安装](install.zh.md) · [配置](configuration.zh.md) · [架构](architecture.zh.md) · [多节点与 GPU 自动化](multi-node-and-gpu.zh.md) · [运维](operations.zh.md) · [操作工作流](workflows.md) · [分布式控制面](distributed/README.md) · [分布式运行手册](distributed/runbook.md)
>
> **翻译同步说明**：安装、配置、架构、多节点与运维指南提供简体中文版；`workflows.md` 与 `distributed/*` 目前为英文原文，以英文版为准。更新英文文档、脚本入口或环境变量时，请同步更新对应的 `.zh.md` / `.hk.md` 并在此登记（最近同步：2026-12-18）。

YatTerra 跑在轻量 K3s 集群上。每个**组**（一支学生队伍、一个实验室项目、一期工作坊学员）被开成一个隔离的 Ubuntu 24.04 Pod，拥有独立持久存储、SSH 访问、Web 入口、可选 GPU 直通和 Git 推送即部署的流水线。基于 Flask 的控制面提供管理界面、REST API、实时监控、内嵌 AI 助手，以及一组后台守护进程，负责维护节点、Pod、GPU 库存和计费 —— 几乎零人工值守。

它为小型异构集群设计：一个平台节点 + 任意数量可 SSH 到达的 agent 节点（包括 GPU 机器和统一内存设备），一条命令即可入群。

---

## 目录

1. [为什么是 YatTerra](#为什么是-yatterra)
2. [功能总览](#功能总览)
3. [架构](#架构)
4. [核心概念](#核心概念)
5. [快速上手](#快速上手)
6. [多节点集群与 GPU 自动化](#多节点集群与-gpu-自动化)
7. [配置](#配置)
8. [后台服务](#后台服务)
9. [仓库结构](#仓库结构)
10. [安全模型](#安全模型)
11. [命令行工具](#命令行工具)
12. [许可](#许可)

---

## 为什么是 YatTerra

在共享硬件上给很多小团队开环境，通常意味着一张表格、一堆手写的 Docker 命令、加上在聊天群里传 root 密码。YatTerra 把这些换成：

- **每个组真正的隔离。** 组即 Kubernetes Pod，有 cgroup 限额、专用非 root 用户（`cloud`）、独立持久卷树和每组自己的凭证。
- **每台新机器一条命令。** 加节点只需一次 CLI 调用 —— 探测、注册、k3s agent 安装、标签、污点和 GPU 库存全部自动完成。GPU 调度不需要手工维护设备清单。
- **自愈的库存。** GPU 每 15 秒被 fleet 探针清点一次，每 5 分钟对账进节点标签和调度 profile。一张掉总线又经 PCI rescan 回来的卡，会被自动重新注册，无需人工。
- **不用为每台机器开防火墙口。** 只有中继机对公网；组的 SSH/Web/GUI 流量经 frp 隧道转发并反向代理。
- **会照看自己的平台。** requests 自动整定、按压力降级、按 Pod 告警、LLM 辅助巡检、用量计量与（可选的）计费都以 systemd 守护进程运行。
- **AI 内建但可选。** 带权限过滤工具集的内嵌 Agent、你自行维护的 RAG 知识库、每个 Pod 里可用的 AI 助手 —— 全部接你配置的任意 OpenAI 兼容端点。

## 功能总览

| 领域 | 你得到什么 |
|---|---|
| **组** | Ubuntu 24.04 Pod（CPU / GPU / Windows-VM / Android-VM 类型），每组 SSH + Web + GUI 入口，配额闸（CPU/内存/存储），持久 home，浏览器内 Web IDE |
| **多节点** | 平台节点 + 带污点的 agent 节点；按组落位（`auto` 或钉到某节点）；arch 混布（amd64/arm64） |
| **GPU** | 按组注入可见设备、MPS 支持、统一内存（GB10 级）特判、库存→标签→profile 全自动流水线 |
| **网络** | frp 隧道 + 公网 nginx 入口；组公网端口由组索引推导；子域名反代映射 |
| **存储** | hostPath 组目录树、shared/interop 跨节点目录（NFS）、MinIO 对象存储（平台内浏览器）、可选每组磁盘配额 |
| **监控** | 15 秒 fleet 采样（CPU/内存/GPU/磁盘/网络）进 SQLite；按 Pod 指标 API；EWMA 式 k8s requests 自动整定 |
| **韧性** | 压力信号降级、按优先级驱逐、Pod 崩溃/OOM 边沿告警、Web Push 通知、模块重启排期 |
| **部署** | Git 推送即部署进 Pod（每部署独立 webhook secret）、Pod 内 supervisord 托管进程 |
| **AI** | ReAct Agent 引擎、权限过滤工具、经策划的 RAG 知识库、按页 AI 洞察、按 Pod 助手（完成必推送） |
| **计费（可选）** | 用量计量（GPU 按显存+SM 占用）、两层钱包（个人→Pod 分配）、余额到 0 自动停机 |
| **运维** | 审计流水、4 角色权限模型 + Pod 级 owner/member、安全巡检工作台、LLM 辅助 Pod 画像 |

## 架构

```
                         ┌───────────────────────────────┐
   学生 / 管理员 ───────▶ │  中继机（公网，frp+nginx）      │  SSH :22xxx  Web :23xxx
   （浏览器 / ssh /       │  每组一条隧道                   │  GUI :24000
     git push）           └──────────────┬────────────────┘
                                        │ frp 隧道
        ┌───────────────────────────────┼───────────────────────────────┐
        │                  K3s 集群（命名空间如 "clouds"）                 │
        │                                                               │
        │  ┌─────────────────────┐      ┌──────────┐  ┌──────────────┐  │
        │  │  平台节点            │      │  agent   │  │  agent (GPU) │  │
        │  │  yatterra-web       │      │ （带污点）│  │  （带污点）   │  │
        │  │  fleet 守护进程      │      └──────────┘  └──────────────┘  │
        │  │  组 Pod …           │        组 Pod …        组 Pod …       │
        │  └─────────┬───────────┘                                     │
        │            │ platform-infra 命名空间                          │
        │     MySQL · Redis · Qdrant · MinIO（共享服务）                  │
        └───────────────────────────────────────────────────────────────┘
```

- **平台节点**跑控制面（`yatterra-web`，gunicorn + SocketIO）、全部后台守护，通常也承载组 Pod。
- **Agent 节点**是已入群的普通机器，带 `yatterra/dedicated=<node>` NoSchedule 污点 —— 只有显式钉到它们的组才会落上去。
- **中继机**是唯一公网机器，转发到每组 NodePort；Pod 离线或因欠费冻结时给出兜底页。
- **落位**：组记录 `node: auto`（调度器决定）或节点名；manifest 生成器输出对应的 `nodeSelector` + toleration。
- **GPU 可见性**是环境变量注入（`NVIDIA_VISIBLE_DEVICES`），取节点库存 profile ∩ 组被分配的 GPU 编号 —— 不用 device plugin。统一内存节点改用 CDI `nvidia.com/gpu=all` 形式，以躲过 kubelet 抹 eBPF 规则的坑。

## 核心概念

- **组（Group）**——租户单位。名字、索引（推导所有端口）、配额、凭证、owner/member、可选 GPU 分配与落位。存于 `groups.json`；由 `web/groups.py` 渲染成 Deployment manifest。
- **节点（Node）**——集群里的一台机器。调度所需事实（arch、GPU 库存、MPS、宿主 CUDA、磁盘挂载）放 **profile**：源码默认 `web/nodes.py` 叠加数据文件 `nodes.json`（root 属主，web 进程热加载）。
- **Fleet**——平台可 SSH 到达做监控的每台机器（`remote_hosts.json`）。每 15 秒被共享探针采样；平台节点自身是 `local` 样本。
- **部署（Deploy）**——接到某个组的 Git 仓库；push 触发 webhook 在 Pod 内 checkout+重启。
- **Agent / Harness**——内嵌 AI：ReAct 引擎 + 权限过滤工具集 + 按用户编排 DAG（`harnesses/`）+ 经策划的 RAG 知识库（`kb/`）。
- **钱包（Wallet）**——可选计费：个人余额、向 Pod 分配额度、按 Pod 计量、到 0 自动停机。

## 快速上手

### 前置条件

- 一台 Linux 机器（平台节点），有 root/sudo。K3s 由下面步骤安装。
- 第二台公网可达的机器做中继（任意小 VM）—— 可选但推荐；没有它，端点只在局域网可用。
- Python 3.10+、PATH 里的 `kubectl`、一个 OpenAI 兼容 LLM 端点（可选，AI 功能用）。
- Docker/containerd，用于构建组镜像。

### 1. 安装

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env     # 填真实值 —— 见「配置」
```

安装 K3s，再装平台 unit：

```bash
curl -sfL https://get.k3s.io | sh -s - --node-name <平台节点名>
# legacy 单进程：安装仓库自带的 unit（按需调路径）
sudo cp systemd/yatterra-web.service systemd/yatterra-fleet-sampler.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now yatterra-web yatterra-fleet-sampler

# 可选：分布式角色拓扑（api/realtime/scheduler/router + 备份 timer）
# cp deploy/distributed/config.example.json deploy/distributed/config.json   # 按实际主机修改路径/端口
# sudo python3 scripts/deploy_roles.py install
# sudo python3 scripts/deploy_roles.py activate   # 停用 legacy yatterra-web 并启动新角色
```

> `systemd/` 里的 unit 用占位路径 `/srv/yatterra`。保持这个路径，或把 `WorkingDirectory=`/`ExecStart=`/`EnvironmentFile=` 改成你的根目录。角色部署的路径与端口统一写在 gitignored 的 `deploy/distributed/config.json`（模板 `config.example.json`），详见 [workflows.md](workflows.md) 与 [distributed/README.md](distributed/README.md)。

### 2. 配置

所有部署相关值都放 `.env`（每个 unit 经 `EnvironmentFile` 加载）。源码默认值是通用占位符（`example.com` / `/srv/yatterra`）—— 仓库不含任何真实拓扑。必填项：MySQL/Redis/MinIO 凭证、公网主机名、数据根目录。完整带注释清单见 `.env.example`。

### 3. 建第一个组

在 Web 界面（`https://<public-host>:24000`）操作，或：

```bash
sudo python3 /srv/yatterra/web/node_join.py add-group my-first-group --node auto
```

CLI 会打印该组的 SSH/Web 公网端口和生成的密码。`kubectl -n clouds get pods` 应看到 Running。

### 4. 加第二台机器（可选）

```bash
sudo python3 /srv/yatterra/web/node_join.py add-node gpu-box-2 \
    --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 --check   # 干跑：只打印计划
sudo python3 /srv/yatterra/web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519
```

> 优先使用 SSH 密钥 + 免密 sudo；如必须用密码，只能经 `--password-stdin` 从标准输入传入，不要放在命令行参数里。

一条命令完成：SSH 探测（arch + GPU 数）→ `remote_hosts.json` 条目 → `nodes.json` profile → 远端安装 k3s agent（固定 `--node-name`）→ 等 Ready → 打 `yatterra/node` 标签 + `yatterra/dedicated` 污点。`--server` 旗标（默认 `https://<平台内网IP>:6443`）告诉 agent 控制面 API 在哪可达。

## 多节点集群与 GPU 自动化

设计目标：**GPU 库存靠发现，永不手工维护。**

```
fleet_probe（每 15s，本地或经 SSH）
      │  nvidia-smi: 数量 / 型号 / 利用率 / 显存 / 驱动
      ▼
fleet_metrics.db  ──►  node_label_sync（每 5 分钟）
                          ├─ kubectl label  yatterra/gpu.count=N  yatterra/gpu.models=…
                          └─ nodes.json      gpu_ids=[0..N-1]   （web 热加载）
                                                       │
                                                       ▼
                                  groups.py manifest: NVIDIA_VISIBLE_DEVICES = 库存 ∩ 分配
```

语义刻意保守：

- 节点在线且有卡 → 标签和 `gpu_ids` 写成探测到的事实。
- 节点在线但**零卡** → 移除标签、清空 `gpu_ids`，让调度器不再宣称已不存在的设备。
- 节点**离线 / 探测失败** → 一律不动。探针死了不等于卡没了。

实际效果：

- **加卡 / 换卡**：什么都不用做。5 分钟内标签与调度 profile 收敛到新数量。
- **掉卡**（如 Xid 79）：照常 PCI remove/rescan 恢复后，下一轮同步自动恢复注册。
- **落位保证**：钉到某节点的组永远带 `yatterra/node` 的 `nodeSelector`，manifest 不会漂到 GPU 编号不同的机器上。

节点 profile 分层：`web/nodes.py` `_PROFILES`（仓库内默认）← `nodes.json`（数据文件，root 属主，按键深合并，每次访问重读）← `YATTERRA_NODES_JSON`（环境变量覆盖，给别的站点用）。别名 profile（经 `k8s_node` 映射到真实节点的逻辑落位）可以让你提供比如 "NPU" 落位，实际调度在 amd64 机器上。

## 配置

唯一规则：**源码默认是占位符；真实值都在 `.env`。**

- `YATTERRA_DOMAIN` / `YATTERRA_PUBLIC_HOST` / `YATTERRA_PLATFORM_URL` —— 站点身份
- `YATTERRA_ROOT` / `YATTERRA_WEB_DIR` —— 平台安装位置
- `YATTERRA_GROUP_NS` / `YATTERRA_INFRA_NS` —— Kubernetes 命名空间
- `YATTERRA_GROUP_DATA_ROOT` / `YATTERRA_SHARED_ROOT` / `YATTERRA_DB_DATA_ROOT` / `YATTERRA_MINIO_DATA_ROOT` —— hostPath 数据根
- 端口方案：`YATTERRA_SSH_PUBLIC_BASE` / `YATTERRA_WEB_PUBLIC_BASE` / `YATTERRA_GUI_PORT` / `YATTERRA_SSH_NODEPORT_BASE` / `YATTERRA_WEB_NODEPORT_BASE`（组索引 *i* → 公网端口 `base+i`）
- 凭证：MySQL/Redis/Qdrant/MinIO、OAuth client secret、frp auth、webhook secret —— **没有硬编码回退**

在 systemd 之外手动跑模块须先加载 env：

```bash
set -a; . /srv/yatterra/web/env.sh; set +a
```

## 后台服务

unit 副本在 [`systemd/`](../systemd/README.md)；生效副本在 `/etc/systemd/system/`。

| unit | 入口 | 作用 |
|---|---|---|
| `yatterra-web` | `web/app.py`（gunicorn） | 管理 UI + REST API + 后台线程 |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | 多主机指标采集 → SQLite |
| `yatterra-node-label-sync`（+timer，5 分钟） | `web/node_label_sync.py` | fleet GPU 库存 → k8s 节点标签 + `nodes.json` profile |
| `yatterra-req-estimator` | `web/req_loop.py` | EWMA 估算 k8s requests |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU 压力迁移 / 驱逐 |
| `sse-pressure-writer` | `web/pressure_writer.py` | 写主机压力信号（hostPath 文件） |
| `sse-priority-kill` | `web/priority_kill.py` | 按 PRIORITY 驱逐 |
| `yatterra-usage-meter` | `web/usage_meter.py` | 计费用的用量采样 |
| `yatterra-pwa-alert-monitor` / `-queue` | `web/pwa_alerts.py` | Pod 告警 → Web Push |
| `yatterra-module-reboot`（+timer） | `web/module_reboot.py` | NVIDIA 模块落后于已装驱动时排安全重启 |

### 分布式控制面与操作工作流

- 操作工作流索引（脚本、部署/回滚、备份、节点加入、手动窗口清单）：[workflows.md](workflows.md)
- 分布式控制面与配置示例：[distributed/README.md](distributed/README.md) · [distributed/config.example.json](../deploy/distributed/config.example.json) · [分布式运行/回滚手册](distributed/runbook.md)
- 角色拓扑由 `scripts/deploy_roles.py install|activate|rollback` 管理，默认仍是单进程 `yatterra-web`（legacy）；备份 timer 与 unit 模板由该脚本安装。
- 控制库初始化/迁移与状态备份：`scripts/provision_control_db.py`、`scripts/backup_state.py`（含 `make control-db-provision` / `make backup-now`），变量见 [configuration.zh.md](configuration.zh.md)。

## 仓库结构

| 目录 | 是什么 | 深入 |
|---|---|---|
| `web/` | 控制面：Flask 应用 + 后台守护 + 前端 SPA | [web/README.md](../web/README.md) |
| `web/api/` | REST API 蓝图（按资源分文件） | [web/api/README.md](../web/api/README.md) |
| `web/frontend/` | React + Vite SPA 源码与发布脚本 | [web/frontend/README.md](../web/frontend/README.md) |
| `web/middleware/` | API 中间件（鉴权/CSRF/分页/错误） | [web/middleware/README.md](../web/middleware/README.md) |
| `web/tests/` | 后端单元测试 | [web/tests/README.md](../web/tests/README.md) |
| `harnesses/` | 每用户的 Agent 编排 DAG（运行时数据） | [harnesses/README.md](../harnesses/README.md) |
| `harnesses_public/` | 公开编排商店 | [harnesses_public/README.md](../harnesses_public/README.md) |
| `kb/` | 喂给 AI 助手的 RAG 知识库源文件 | [kb/README.md](../kb/README.md) |
| `image/` | 组容器镜像构建 | [image/README.md](../image/README.md) |
| `manifests/` | 每组的 Deployment YAML（由代码生成） | [manifests/README.md](../manifests/README.md) |
| `systemd/` | 后台守护的 systemd unit 副本 | [systemd/README.md](../systemd/README.md) |

运行时状态文件（顶层，多为 root 600，含凭证）：`groups.json`（组定义，权威）、`nodes.json`（节点 profile）、`remote_hosts.json`（fleet SSH 清单）、`agents.json`、`proxy_mappings.json`、`llm_providers.json`、`db_creds.json` / `minio_keys.json`、`audit.log`、`.env`。**这些不是文档 —— 改动即改行为。** 改前先看对应模块的 README。

## 安全模型

- **四角色** —— super / admin / user / guest —— 加 Pod 级 owner/member 关系；API 面按角色和权限过滤（`TOOL_PERMS` 用同一套权限过滤 AI Agent 的工具）。
- **凭证无默认值**：所有秘密来自 `.env` 或上述状态文件。
- **组容器非 root**（`cloud`，uid 可配），受 cgroup 限额，只看到分给自己组的 GPU。
- **公网面只有一台中继机**；每个隧道端点要求组密码；离线/冻结的 Pod 得到中性兜底页而不是悬空端口。
- **审计流水**记录每次特权操作；运维 UI 内建安全巡检工作台（静态扫描 + LLM 辅助 + 外部渗透测试 harness 集成）。

## 命令行工具

```bash
# 节点与组生命周期（tailscale 式入群）
python3 web/node_join.py add-node NAME --host H [--port 22] [--user U] [--password P] \
      [--kind auto|cpu|gpu|unified] [--mounts /,/data] [--no-taint] [--server URL] [--check]
python3 web/node_join.py add-group NAME [--node auto|<node>] [--gpus 0,1] \
      [--cpu N] [--mem NG] [--storage NG] [--image IMG] [--creator WHO] [--check]

# 面向用户的客户端
python3 web/cli.py <command>          # 见 web/cli.py --help
```

`--check` 只打印计算出的计划（含 SSH 探测结果），什么都不改 —— 在哪里跑都安全。

## 许可

**CC BY-NC-SA 4.0**（署名-非商业性使用-相同方式共享），禁止商业使用。详见 [LICENSE](../LICENSE)。

---

> 在本仓库工作的 AI Agent 请先读 [SKILL.md](../SKILL.md)。
