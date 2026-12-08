# 多節點叢集與 GPU 自動化（繁體中文 · 香港用語）

[English](multi-node-and-gpu.hk.md) · [简体中文](multi-node-and-gpu.zh.md) · [繁體中文（香港）](multi-node-and-gpu.hk.md)

設計目標：**GPU 庫存靠發現，永遠唔使人手維護。**

## 節點入叢集

```bash
# 乾跑：探測部機、印出完整計劃，乜都唔改
sudo python3 web/node_join.py add-node NAME --host 10.0.0.7 --user admin --password '…' --check

# 入叢集
sudo python3 web/node_join.py add-node NAME --host 10.0.0.7 --user admin --password '…' \
    [--port 22] [--kind auto|cpu|gpu|unified] [--arch auto|amd64|arm64] \
    [--mounts /,/data] [--no-taint] [--server https://控制面:6443]
```

順序發生嘅嘢：

1. **探測** —— 經 SSH 行 `uname -m` + `nvidia-smi -L`。搵到卡嗰陣 `--kind auto` 變 `gpu`。產出計劃：arch、`gpu_ids`、kind、掛載。
2. **`remote_hosts.json`** —— fleet SSH 條目（名 = 節點名）。取樣器 15 秒之內開始探測；嗰部機即刻出現喺監察入面。
3. **`nodes.json`** —— 節點 profile（`gpu_ids`、`ssh_host`、`disk_mounts` 等等）。熱載入：控制面即刻用得。
4. **k3s agent 安裝** —— 遠端機器行上游安裝腳本，帶 `--server`（從嗰部機度搵到嘅控制面 API）同釘死做揀咗嗰個名嘅 `--node-name`。節點名就係身份：`yatterra/node` 標籤、fleet 樣本同 profile 全部都用佢做 key。
5. **等 Ready → 打標籤 + 污點** —— `yatterra/node=<名>` 用嚟組落位；`yatterra/dedicated=<名>:NoSchedule`（預設，`--no-taint` 跳過）防止未釘死嘅 pod 落上部新機。
6. GPU 庫存由呢刻開始行下面嘅流水線 —— 完全冇人手步驟。

agent 機器要求：從平台搵到嘅 SSH、安裝所需嘅 sudo、可以出網去控制面 `:6443`、k3s 安裝腳本同組鏡像倉庫。arch 混用冇問題（arm64 agent 用得；確保鏡像倉庫有對應 arch）。

## 喺節點上開組

```bash
sudo python3 web/node_join.py add-group my-group --node gpu-box-2 --gpus 0,1 --check
sudo python3 web/node_join.py add-group my-group --node gpu-box-2 --gpus 0,1 \
    [--cpu 8] [--mem 16] [--storage 100] [--image IMG] [--creator WHO]
```

包住 `groups.create_group` 並且自動載入環境。`--node auto` 交畀排程器決定（agent 帶污點，所以會落平台節點）；`--node <名>` 用 nodeSelector 釘死。`--gpus` 分配裝置編號 —— pod 嘅 `NVIDIA_VISIBLE_DEVICES` = 節點庫存 ∩ 嗰個分配。

## 庫存流水線

```
fleet_probe（15 s）           nvidia-smi -L：數量、型號、驅動
      ▼
fleet_metrics.db              每部主機最新樣本
      ▼
node_label_sync（5 分鐘）
      ├─ k8s 節點標籤         yatterra/gpu.count / gpu.models
      │                       （門控 GPU 組嘅 nodeAffinity —— Exists）
      └─ nodes.json gpu_ids   [0..N-1]，web 程序熱載入
                                ▼
                groups.py manifest：NVIDIA_VISIBLE_DEVICES = 庫存 ∩ 分配
```

語義刻意保守：

| 探測結果 | 標籤 | `gpu_ids` |
|---|---|---|
| 在線，N > 0 張卡 | 寫探測到嘅數量 + 型號 | `[0..N-1]` |
| 在線，0 張卡 | 移除 | `[]` |
| 離線 / 探測失敗 | 唔郁 | 唔郁 |

探測器死咗唔等於張卡冇咗；庫存只喺**有正面觀測**嗰陣先會收窄。

實際效果：

- **加卡 / 換卡** —— 乜都唔使做。5 分鐘之內標籤同排程 profile 收斂。
- **跌卡**（Xid 79 模式：驅動解綁，`nvidia-smi` 整體失敗）—— 照舊 PCI remove/rescan 恢復；下一輪同步自動恢復註冊。
- **數量錯嘅 manifest 會自癒** —— 任何喺庫存變化之前 render 嘅 Deployment 喺下一次 `apply_group` 嗰陣被修正。

## 節點 profile 分層

完整 key 參考見 [configuration.hk.md](configuration.hk.md#節點-profile-分層)。層級：`web/nodes.py` 預設 ← `nodes.json` 資料檔（由自動化寫、熱載入）← `YATTERRA_NODES_JSON` 環境變數覆蓋。

落位**別名**：帶 `k8s_node` 嘅 profile 係邏輯桶唔係機器 —— 例如一個 `"npu"` 落位，pod 實際排程喺 amd64 機度、喺 pod 內經 SSH 去到真正嘅加速器。

## 統一記憶體節點（GB10 級）

喺呢類節點度，legacy `NVIDIA_VISIBLE_DEVICES=0` 注入嘅裝置 cgroup eBPF 規則會喺容器啟動幾秒之後被 kubelet 抹走 —— CUDA 隨即死喺 `cudaErrorNotPermitted`，仲可能拖僵成個節點。profile 設 `unified_memory: true` 之後注入切去 CDI 裝置名 `nvidia.com/gpu=all`，佢落喺 OCI spec 入面所以撐得住。排程器都係由 `free -m`（系統記憶體 == VRAM 池）而唔係 `nvidia-smi` 估算 VRAM。記憶體 `limits` 喺呢類節點係硬約束 —— 按「模型權重 + 激活」嚟定。

## 排障

| 症狀 | 診斷 | 修法 |
|---|---|---|
| 啟動報 `device error: N: unknown device` | pod 落咗喺 GPU 編號 N 唔存在嘅節點度（manifest 早過落位/庫存註冊） | 重 apply 嗰個組（帶運行 env 嘅 `groups.apply_group`）；用 `kubectl get deploy -o yaml` 核對 nodeSelector |
| 節點 Ready 但從來唔接 GPU 組 | 冇 `yatterra/gpu.count` 標籤 | 查嗰部主機嘅 fleet 樣本；label sync 淨係幫探測到在線嘅主機打標籤 |
| 成個節點嘅 CUDA 僵死（統一記憶體節點） | legacy 注入路徑嘅 eBPF 規則被抹 | profile 過去 `unified_memory: true`；釋放 GPU context 之後畀 pod 重啟 |
| 宿主機上 `nvidia-smi` 整體失敗 | 張卡跌咗落匯流排（Xid 79） | `echo 1 > /sys/bus/pci/devices/<地址>/remove; echo 1 > /sys/bus/pci/rescan` —— 庫存下一輪自動重新註冊 |
| agent 裝咗但一路唔 Ready | 出網 `:6443` 被擋，或者 `--server` 指住從嗰個節點搵唔到嘅地址 | `kubectl get node -o json` / 節點上 `journalctl -u k3s-agent` |
| 釘死節點嘅組 pod Pending | 有污點冇配容忍，或者嗰個 arch 冇鏡像 | `kubectl describe pod` |

## 內部 API

`nodes.names() / valid() / profile() / k8s_node() / placement_yaml() /
gpu_ids(node, assigned) / visible_devices() / run_on() / ensure_home()` ——
節點事實嘅唯一事實源；`groups.py` 同 API 層從來唔直接讀 profile。自動化寫入行 `nodes.update_profiles()`（原子 tmp+rename，root 擁有）。
