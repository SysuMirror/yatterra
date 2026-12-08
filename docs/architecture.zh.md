# 架构（简体中文）

[English](architecture.zh.md) · [简体中文](architecture.zh.md) · [繁體中文（香港）](architecture.hk.md)

各部分如何拼在一起。至于「怎么跑起来」，见 [install.md](install.zh.md)。

## 组件图

```
┌──────────────────────────── 平台节点 ─────────────────────────────────┐
│  yatterra-web (gunicorn, 1 worker + SocketIO)                         │
│   ├─ Flask REST API  (web/api/*.py — 每个资源一个 blueprint)          │
│   ├─ SPA            (web/frontend → 发布到 static/spa)                │
│   └─ worker 内启动的后台线程                                           │
│  fleet_sampler (15 s) ──► fleet_metrics.db ◄── req_loop · gpu_loop …  │
│  node_label_sync (5 min) ──► kubectl label + nodes.json               │
│  yatterra-web 管理: groups.json · remote_hosts.json · nodes.json      │
└──────────────┬────────────────────────────────────────────────────────┘
               │ kubectl / k3s API
     ┌─────────┴──────────┐   ┌───────────────┐   ┌───────────────────┐
     │ platform-infra 命名 │   │  agent 节点    │   │  agent 节点 (GPU)  │
     │  空间               │   │  (有污点)      │   │  (有污点)          │
     │  MySQL Redis Qdrant │   │  组 pod ……     │   │  组 pod ……         │
     │  MinIO              │   │               │   │                   │
     └────────────────────┘   └───────────────┘   └───────────────────┘
```

## 核心概念

**组（Group）** —— 租户的单位。`groups.json` 里的一条记录，持有名字、索引、
类型、配额、凭证、owner/member、可选的 GPU 分配和节点落位。`web/groups.py`
把它渲染成 Deployment manifest（`manifests/<name>.yaml`）、NodePort 服务、
frp 隧道条目和中继 nginx 配置。这条记录是权威 —— 其余一切都是派生物，
可以从它重新生成。

**节点（Node）** —— 集群里的一台机器。调度器需要的事实放在 *profile* 里
（见 [configuration.md](configuration.zh.md#节点-profile-分层)）：源码默认值，
上面叠 `nodes.json`，再叠 env。profile 解析两件不同的事：*落位*
（经 `nodes.placement_yaml` 的 nodeSelector/toleration）和 *GPU 可见性*
（`nodes.gpu_ids(node, assigned) ∩ 组分配` → `NVIDIA_VISIBLE_DEVICES`）。

**Fleet** —— 平台能 SSH 进去做监控的每一台机器（`remote_hosts.json`），
外加平台节点自身作为 `local` 样本。一个共享探测（`fleet_probe.collect`）
本地或经 SSH 运行；刻意没有每节点各自的采集器代码。

**部署（Deploy）** —— 绑到某个组的 Git 仓库。push 命中 webhook（每部署
独立 secret，全局兜底），它 checkout 进 pod 并在 pod 的 supervisord 下重启
进程。

**Agent / Harness** —— 内嵌的 AI：一个带权限过滤工具集的 ReAct 引擎
（`agent.py`）、按用户编排的 DAG（`harnesses/`），以及一个精选的 RAG 知识库
（`kb/`，两个 Qdrant 集合：public 和 ops）。

**钱包（Wallet）** —— 可选计费：个人余额 → 分配给 pod → 按 pod 用量计量
（GPU 按显存 + SM 占用计价）→ 余额归零自动停机。每一层都可独立停用
（价格设零、保留计量等等）。

## 请求生命周期（建一个组）

```
CLI / UI
  → groups.create_group()          校验名字、配额、节点、端口
  → nodes.ensure_home()            目标节点上预建好 chown 过的 home 目录
  → hdd_quota.ensure()             可选的 loop-image /data 卷
  → groups.apply_group()           渲染 manifest → kubectl apply
  → 状态保存 (groups.json)         记录从此成为权威
  → rewrite_frpc + reload_frpc     为新端口重写隧道条目
  → nginx_sync                     中继反向代理条目
  → audit.record("create_group")
```

之后的每次编辑（改名、调容、GPU 重分配、挪节点）都走同一条路：改记录 →
重新 apply。manifest 永远可以重新生成。

## GPU 库存管线

```
fleet_probe (每 15 s，本地或经 SSH)
      │  nvidia-smi: 数量 / 型号 / 利用率 / 显存 / 驱动
      ▼
fleet_metrics.db (SQLite，经 fleet_sampler flock 单写者)
      │
      ├─ 监控 UI / metrics API / gpu_stats  (读路径)
      │
      └─ node_label_sync (每 5 min)
            ├─ kubectl label node  yatterra/gpu.count=N  yatterra/gpu.models=…
            │    门控 GPU 组的 nodeAffinity (Exists) —— 没有该
            │    标签的节点永远不会被 GPU 组选中
            └─ nodes.json  gpu_ids=[0..N-1]
                 web 进程热加载 → 下一次 apply_group 时驱动
                 NVIDIA_VISIBLE_DEVICES

保守语义:
  在线 + N>0    → 写探测到的真实值
  在线 + N=0    → 剥掉标签、清空 gpu_ids（不再认领死设备）
  离线/探测失败 → 什么都不动（探测死了 ≠ 卡死了）
```

为什么用 env 注入而不是 device plugin：注入形式让一块物理 GPU 可以被多个
组共享（分配 ∩ 库存），在 plugin 路径脆弱的 arm64/统一内存设备上也能工作，
而且在 GB10 级节点上，CDI `nvidia.com/gpu=all` 形式能在 kubelet 抹掉 legacy
device-cgroup eBPF 规则后存活。

## 落位

- `node: auto` → 不设落位字段；调度器自己决定（污点会把 agent 节点挡在外面，
  除非显式容忍）。
- `node: <名字>` → nodeSelector `yatterra/node=<k8s_node>` + 匹配的
  toleration。别名落位（例如实际跑在 amd64 机器上的「NPU」桶）经 profile 的
  `k8s_node` 解析。

这也是经典「device error: N: unknown device」事故的修法：任何在该节点 GPU
入库之前（或组被钉住之前）生成的 manifest，都可能漂到 GPU 编号不同的机器上
—— 用当前代码重新 apply 该组即可重新生成。

## 监控与韧性循环

| 循环 | 节奏 | 作用 |
|---|---|---|
| fleet_sampler | 15 s | 主机指标 → SQLite（主机健康、每 pod GPU、网络/磁盘 IO） |
| node_label_sync | 5 min | GPU 库存 → 标签 + profile |
| req_loop | ~分钟级 | 实际用量的 EWMA → 补丁式 k8s requests（带界死区） |
| gpu_loop | — | GPU 压力 → 迁移/驱逐组 pod |
| pressure_writer / priority_kill | — | 宿主机写压力文件；pod 按 PRIORITY 档降级 |
| feat_loop / forecast | — | 时序特征 → 负荷预测 + 可延迟队列准入 |
| pwa_alerts | — | pod 崩溃/OOM 边沿 → Web Push 通知 |
| usage_meter | 1 s | 计费样本 → usage_meter.db |
| podwatch | 10 min | pod 代码 diff → LLM 维护 profile + 卫生检查 |

## 安全模型

四个角色（super / admin / user / guest）加 pod 级 owner/member。每条 API
路由都有权限门；AI agent 的工具经过同一个 `TOOL_PERMS` 过滤器，因此助手永远
无法越出调用用户的权限。组容器以非 root 用户运行、带 cgroup 限制，且只能
看到分配给它的 GPU。公网面只有一个中继；审计日志覆盖每一个特权操作，
平台内还有一个跑静态 + LLM 辅助检查外加外部渗透 harness 的扫描工作台。
