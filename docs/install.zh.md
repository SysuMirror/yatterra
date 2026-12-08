# 安装指南（简体中文）

[English](install.md) · [简体中文](install.zh.md) · [繁體中文（香港）](install.hk.md)

生产部署 YatTerra 的端到端 walkthrough。参考拓扑是一个**平台节点**、一个**中继机**（公网）和任意数量的 **agent 节点** —— 但你可以先只装平台节点，其余的以后再加；每个部分都可以优雅降级。

- 配置参考：[configuration.md](configuration.md)
- 装完之后：[operations.md](operations.md)

---

## 1. 前置条件

### 平台节点

| 要求 | 说明 |
|---|---|
| 操作系统 | 任何能跑 K3s 的现代 Linux（已测试 Ubuntu 22.04/24.04） |
| 权限 | root 或免密 sudo |
| Python | 3.10+（`python3 --version`） |
| 容器运行时 | K3s 自带 containerd；Docker 只在**构建**组镜像时需要 |
| `kubectl` | 在 PATH 上（K3s 安装器经 `/usr/local/bin/kubectl` 提供） |
| 出网 | GitHub + 一个容器镜像仓库（或你的镜像源） |

### 中继机（可选但推荐）

- 任意小型公网 VM。它跑 `frps` 和一个 nginx 反向代理；它**不**跑 YatTerra。
- 在你计划暴露的端口范围上开入站 TCP（见 [configuration.md](configuration.md#端口算术)）。
- 没有中继机时，所有组端点只在局域网可用 —— 其余一切照常。

### 可选

- 一个 OpenAI 兼容 LLM 端点（AI 功能用 —— 没有它平台也完全能跑）
- 装好 NVIDIA 驱动 + `nvidia-container-toolkit` 的 GPU 机器
  （YatTerra 注入 `NVIDIA_VISIBLE_DEVICES`；它不负责装驱动）

## 2. 安装平台

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env
```

`/srv/yatterra` 是仓库 systemd unit 里写死的路径。用别的根目录也行 —— 把你安装的每个 unit 的 `WorkingDirectory=` / `ExecStart=` / `EnvironmentFile=` 改掉即可。

### 2.1 Kubernetes（K3s）

```bash
curl -sfL https://get.k3s.io | sh -s - --node-name platform
mkdir -p ~/.kube && sudo cat /etc/rancher/k3s/k3s.yaml > ~/.kube/config  # 用你的管理员用户
kubectl get nodes    # 应显示 `platform` Ready
```

注意：

- `--node-name` 很重要：YatTerra 经 `yatterra/node` 标签按名字匹配节点。挑一个稳定的主机名。
- 如果你自建 ingress，可以禁用 K3s 自带的 Traefik/ServiceLB —— 参考部署直接经中继暴露组 NodePort，集群内不跑 ingress：
  `curl -sfL | sh -s - --node-name platform --disable=traefik,servicelb`
- 平台期望经 `KUBECONFIG` 或默认的 `/etc/rancher/k3s/k3s.yaml` 拿到 kube 访问（所有自带 unit 都设了后者）。

### 2.2 基础设施服务（命名空间 `platform-infra`）

控制面期望 MySQL、Redis、Qdrant 和 MinIO 在集群内可达。用你喜欢的任何方式部署到 `YATTERRA_INFRA_NS` 命名空间（Helm、manifest、带 NodePort 的 docker-compose……）。硬性要求只有：

- 凭证与 `.env` 匹配（见 [configuration.md](configuration.md)），
- Service 名能从 `YATTERRA_GROUP_NS` 命名空间解析，
- 若用自带布局，数据放 `YATTERRA_DB_DATA_ROOT` / `YATTERRA_MINIO_DATA_ROOT`（hostPath）之下。

### 2.3 平台 systemd unit

```bash
sudo cp systemd/yatterra-*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now \
    yatterra-web yatterra-fleet-sampler \
    yatterra-node-label-sync.timer yatterra-req-estimator
```

最小可用集是 `yatterra-web` + `yatterra-fleet-sampler`。其余按需加 —— 每个 unit 相互独立，都在 [operations.md](operations.md#后台服务) 有文档。

### 2.4 组镜像

构建并推送每组容器镜像：

```bash
cd image && sudo ./build.sh   # 变量见 image/README.md
```

把结果填进 `YATTERRA_GROUP_IMAGE`。镜像须推到**每个** agent 节点都能拉取的仓库 —— agent 的 kubelet 会在调度时拉它。

### 2.5 中继机（可选）

在中继机上跑 `frps` 和一个 nginx 反向代理，转发：

- `<公网>:24000` → 平台 web（经隧道）
- `<公网>:22000+i` → 组 *i* SSH，`<公网>:23000+i` → 组 *i* Web

平台节点跑 `frpc`，并在组变化时自己重写隧道配置（`groups.py::rewrite_frpc`）。把 `.env` 里的 `FRPC_ADMIN_*` 和 `YATTERRA_RELAY_HOST` / nginx 相关项指向你的中继。服务端配置见 `systemd/README.md` 和 frp 文档。

## 3. 验证

```bash
# 控制面
curl -s http://127.0.0.1:8090/health          # {"status": "ok"}
sudo journalctl -u yatterra-web -n 50 --no-pager

# 集群
kubectl -n clouds get pods                   # 空的也正常
kubectl -n platform-infra get pods           # MySQL/Redis/Qdrant/MinIO Running

# 采样（约 1 分钟后）
sqlite3 web/fleet_metrics.db 'select host, ts, status from fleet_samples order by ts desc limit 5;'
```

## 4. 建第一个组

在 Web 界面（`https://<公网主机>:24000`）操作，或：

```bash
sudo python3 web/node_join.py add-group my-first-group --node auto
```

输出包含该组的公网端口和生成的密码。然后：

```bash
kubectl -n clouds get pods                   # my-first-group Running
ssh cloud@<中继机> -p 22001              # 该组的 SSH 端点
```

## 5. 加一个 agent 节点

```bash
# 先干跑 —— 探测机器、打印计划，什么都不改
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --password '…' --check

# 入群
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --password '…'
```

这条命令按顺序做的事：

1. SSH 探测 —— `uname -m` + `nvidia-smi -L` → arch + GPU 数（发现卡时 `auto` kind 变 `gpu`）。
2. 追加 `remote_hosts.json` 条目 —— fleet 采样器 15 秒内开始探测该主机。
3. 往 `nodes.json` 写 profile —— 控制面热加载。
4. 在远端机器上装 k3s agent，`--node-name` 固定为选定的名字（用平台的 node token；`--server` 告诉 agent API 在哪 —— 默认 `https://<平台内网IP>:6443`）。
5. 等 `Ready`，然后打 `yatterra/node=<名字>` 标签和 `yatterra/dedicated=<名字>:NoSchedule` 污点。
6. 从此 GPU 库存自动维护 —— 见 [multi-node-and-gpu.zh.md](multi-node-and-gpu.zh.md)。

agent 机器上的要求：能出网到平台的 `6443`、k3s 安装脚本和镜像仓库。

## 6. 排障

| 症状 | 可能原因 | 修法 |
|---|---|---|
| `yatterra-web` 起不来、配置像空的 | unit 读 `.env`；手动跑不读 | 手动调用前先 `set -a; . web/env.sh; set +a`；unit 里绝不绕过 `.env` |
| 组 pod 一直 `Pending` | NodePort 撞车或节点上缺镜像 | `kubectl describe pod`；检查镜像在 agent 侧仓库存在 |
| 组 pod `RunContainerError: device error: N: unknown device` | manifest 生成早于该节点 GPU 库存注册 | 重 apply：带运行进程 env 调 `groups.apply_group()`；5 分钟标签同步后收敛 |
| 统一内存节点上 `nvidia-container-cli` 正常但 pod 里 CUDA 死 | kubelet 抹掉 legacy 设备 cgroup 的 eBPF 规则 | 把该节点 profile 设为 `unified` —— 注入切换为 CDI `nvidia.com/gpu=all` 形式 |
| fleet 显示主机离线 | SSH 探测失败 | 从平台节点 `ssh <user>@<host>`；检查 `remote_hosts.json` 凭证 |
| metrics 页空白 | kube-system 里 metrics-server 没跑 | 部署/修复 metrics-server；平台只消费 `kubectl top` |

更多见 [operations.md](operations.md#faq)。
