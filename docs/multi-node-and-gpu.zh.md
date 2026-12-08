# 多节点集群与 GPU 自动化（简体中文）

[English](multi-node-and-gpu.zh.md) · [简体中文](multi-node-and-gpu.zh.md) · [繁體中文（香港）](multi-node-and-gpu.hk.md)

设计目标：**GPU 库存靠发现，永不手工维护。**

## 节点入群

```bash
# 干跑：探测机器、打印完整计划，什么都不改
sudo python3 web/node_join.py add-node NAME --host 10.0.0.7 --user admin --password '…' --check

# 入群
sudo python3 web/node_join.py add-node NAME --host 10.0.0.7 --user admin --password '…' \
    [--port 22] [--kind auto|cpu|gpu|unified] [--arch auto|amd64|arm64] \
    [--mounts /,/data] [--no-taint] [--server https://控制面:6443]
```

按顺序发生的事：

1. **探测** —— 经 SSH 跑 `uname -m` + `nvidia-smi -L`。发现卡时 `--kind auto` 变 `gpu`。产出计划：arch、`gpu_ids`、kind、挂载。
2. **`remote_hosts.json`** —— fleet SSH 条目（名字 = 节点名）。采样器 15 秒内开始探测；该机器立即出现在监控里。
3. **`nodes.json`** —— 节点 profile（`gpu_ids`、`ssh_host`、`disk_mounts` 等）。热加载：控制面立即用上。
4. **k3s agent 安装** —— 远端机器跑上游安装脚本，带 `--server`（从那台机器可达的控制面 API）和固定为所选名字的 `--node-name`。节点名即身份：`yatterra/node` 标签、fleet 样本和 profile 全部以它为键。
5. **等 Ready → 打标签 + 污点** —— `yatterra/node=<名字>` 用于组落位；`yatterra/dedicated=<名字>:NoSchedule`（默认，`--no-taint` 跳过）防止未钉死的 pod 落上新机器。
6. GPU 库存从此走下面的流水线 —— 没有任何手工步骤。

agent 机器要求：从平台可达的 SSH、安装所需 sudo、能出网到控制面 `:6443`、k3s 安装脚本和组镜像仓库。arch 混布没问题（arm64 agent 可用；确保镜像仓库有对应 arch）。

## 在节点上建组

```bash
sudo python3 web/node_join.py add-group my-group --node gpu-box-2 --gpus 0,1 --check
sudo python3 web/node_join.py add-group my-group --node gpu-box-2 --gpus 0,1 \
    [--cpu 8] [--mem 16] [--storage 100] [--image IMG] [--creator WHO]
```

包装 `groups.create_group` 并自动加载环境。`--node auto` 让调度器决定（agent 带污点，所以落平台节点）；`--node <名字>` 用 nodeSelector 钉死。`--gpus` 分配设备编号 —— pod 的 `NVIDIA_VISIBLE_DEVICES` = 节点库存 ∩ 该分配。

## 库存流水线

```
fleet_probe（15 s）           nvidia-smi -L：数量、型号、驱动
      ▼
fleet_metrics.db              每主机最新样本
      ▼
node_label_sync（5 分钟）
      ├─ k8s 节点标签         yatterra/gpu.count / gpu.models
      │                       （门控 GPU 组的 nodeAffinity —— Exists）
      └─ nodes.json gpu_ids   [0..N-1]，web 进程热加载
                                ▼
                groups.py manifest：NVIDIA_VISIBLE_DEVICES = 库存 ∩ 分配
```

语义刻意保守：

| 探测结果 | 标签 | `gpu_ids` |
|---|---|---|
| 在线，N > 0 张卡 | 写探测到的数量 + 型号 | `[0..N-1]` |
| 在线，0 张卡 | 移除 | `[]` |
| 离线 / 探测失败 | 不动 | 不动 |

探针死了不等于卡没了；库存只在**有正面观测**时才收窄。

实际效果：

- **加卡 / 换卡** —— 什么都不用做。5 分钟内标签和调度 profile 收敛。
- **掉卡**（Xid 79 模式：驱动解绑，`nvidia-smi` 整体失败）—— 照常 PCI remove/rescan 恢复；下一轮同步自动恢复注册。
- **数量错的 manifest 会自愈** —— 任何在库存变化前渲染的 Deployment 在下一次 `apply_group` 时被修正。

## 节点 profile 分层

完整 key 参考见 [configuration.zh.md](configuration.zh.md#节点-profile-分层)。层级：`web/nodes.py` 默认 ← `nodes.json` 数据文件（由自动化写、热加载）← `YATTERRA_NODES_JSON` 环境变量覆盖。

落位**别名**：带 `k8s_node` 的 profile 是逻辑桶不是机器 —— 比如一个 `"npu"` 落位，pod 实际调度在 amd64 机器上、在 pod 内经 SSH 到达真正的加速器。

## 统一内存节点（GB10 级）

在这类节点上，legacy `NVIDIA_VISIBLE_DEVICES=0` 注入的设备 cgroup eBPF 规则会在容器启动数秒后被 kubelet 抹掉 —— CUDA 随即死于 `cudaErrorNotPermitted`，且可能拖僵整个节点。profile 设 `unified_memory: true` 后注入切到 CDI 设备名 `nvidia.com/gpu=all`，它落在 OCI spec 里因而能存活。调度器也从 `free -m`（系统内存 == 显存池）而不是 `nvidia-smi` 估算显存。内存 `limits` 在这类节点是硬约束 —— 按「模型权重 + 激活」来定。

## 排障

| 症状 | 诊断 | 修法 |
|---|---|---|
| 启动报 `device error: N: unknown device` | pod 落在了 GPU 编号 N 不存在的节点上（manifest 早于落位/库存注册） | 重 apply 该组（带运行 env 的 `groups.apply_group`）；用 `kubectl get deploy -o yaml` 核对 nodeSelector |
| 节点 Ready 但从不承接 GPU 组 | 没有 `yatterra/gpu.count` 标签 | 查该主机的 fleet 样本；label sync 只给探测在线的主机打标签 |
| 整节点 CUDA 僵死（统一内存节点） | legacy 注入路径的 eBPF 规则被抹 | profile 迁到 `unified_memory: true`；释放 GPU 上下文后让 pod 重启 |
| 宿主上 `nvidia-smi` 整体失败 | 卡掉总线了（Xid 79） | `echo 1 > /sys/bus/pci/devices/<地址>/remove; echo 1 > /sys/bus/pci/rescan` —— 库存下一轮自动重新注册 |
| agent 装了但一直不 Ready | 出网 `:6443` 被挡，或 `--server` 指向从该节点不可达的地址 | `kubectl get node -o json` / 节点上 `journalctl -u k3s-agent` |
| 钉死节点的组 pod Pending | 有污点没配容忍，或该 arch 缺镜像 | `kubectl describe pod` |

## 内部 API

`nodes.names() / valid() / profile() / k8s_node() / placement_yaml() /
gpu_ids(node, assigned) / visible_devices() / run_on() / ensure_home()` ——
节点事实的唯一事实源；`groups.py` 和 API 层从不直接读 profile。自动化写入走 `nodes.update_profiles()`（原子 tmp+rename，root 属主）。
