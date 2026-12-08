# 架構（繁體中文 · 香港用語）

[English](architecture.hk.md) · [简体中文](architecture.zh.md) · [繁體中文（香港）](architecture.hk.md)

各部分點樣砌埋一齊。至於「點樣行起」，見 [install.md](install.hk.md)。

## 組件圖

```
┌──────────────────────────── 平台節點 ────────────────────────────────┐
│  yatterra-web (gunicorn, 1 worker + SocketIO)                         │
│   ├─ Flask REST API  (web/api/*.py — 每個資源一個 blueprint)          │
│   ├─ SPA            (web/frontend → 發佈去 static/spa)                │
│   └─ worker 內啟動嘅背景執行緒                                         │
│  fleet_sampler (15 s) ──► fleet_metrics.db ◄── req_loop · gpu_loop …  │
│  node_label_sync (5 min) ──► kubectl label + nodes.json               │
│  yatterra-web 管理: groups.json · remote_hosts.json · nodes.json      │
└──────────────┬────────────────────────────────────────────────────────┘
               │ kubectl / k3s API
     ┌─────────┴──────────┐   ┌───────────────┐   ┌───────────────────┐
     │ platform-infra 命名 │   │  agent 節點    │   │  agent 節點 (GPU)  │
     │  空間               │   │  (有污點)      │   │  (有污點)          │
     │  MySQL Redis Qdrant │   │  組 pod ……     │   │  組 pod ……         │
     │  MinIO              │   │               │   │                   │
     └────────────────────┘   └───────────────┘   └───────────────────┘
```

## 核心概念

**組（Group）** —— 租戶嘅單位。`groups.json` 入面嘅一筆記錄，持有名、索引、
類型、配額、憑證、owner/member、可選嘅 GPU 分配同節點落位。`web/groups.py`
將佢渲染成 Deployment manifest（`manifests/<name>.yaml`）、NodePort 服務、
frp 隧道條目同中繼 nginx 配置。呢筆記錄係權威 —— 其餘全部都係衍生嘢，
可以由佢重新產生。

**節點（Node）** —— 叢集入面嘅一部機。排程器要嘅事實放喺 *profile* 度
（見 [configuration.md](configuration.hk.md#節點-profile-分層)）：源碼預設值，
上面疊 `nodes.json`，再疊 env。profile 解析兩樣唔同嘅嘢：*落位*
（經 `nodes.placement_yaml` 嘅 nodeSelector/toleration）同 *GPU 可見性*
（`nodes.gpu_ids(node, assigned) ∩ 組分配` → `NVIDIA_VISIBLE_DEVICES`）。

**Fleet** —— 平台 SSH 入得到去做監控嘅每一部機（`remote_hosts.json`），
仲有平台節點自己做 `local` 樣本。一個共用探測（`fleet_probe.collect`）
本地或者經 SSH 行；刻意冇每節點各自嘅採集器程式碼。

**部署（Deploy）** —— 綁住某個組嘅 Git 儲存庫。push 會命中 webhook（每部署
獨立 secret，全域兜底），佢 checkout 入 pod 並且喺 pod 嘅 supervisord 下面
重啟程序。

**Agent / Harness** —— 內嵌嘅 AI：一個帶權限過濾工具集嘅 ReAct 引擎
（`agent.py`）、按用戶編排嘅 DAG（`harnesses/`），同一個精選嘅 RAG 知識庫
（`kb/`，兩個 Qdrant 集合：public 同 ops）。

**錢包（Wallet）** —— 可選計費：個人餘額 → 分配畀 pod → 按 pod 用量計量
（GPU 按顯存 + SM 佔用計價）→ 餘額歸零自動停機。每一層都可以獨立停用
（價格設零、保留計量等等）。

## 請求生命週期（開一個組）

```
CLI / UI
  → groups.create_group()          校驗名、配額、節點、端口
  → nodes.ensure_home()            目標節點上預先建好 chown 過嘅 home 目錄
  → hdd_quota.ensure()             可選嘅 loop-image /data 卷
  → groups.apply_group()           渲染 manifest → kubectl apply
  → 狀態儲存 (groups.json)         記錄由呢刻起係權威
  → rewrite_frpc + reload_frpc     為新端口重寫隧道條目
  → nginx_sync                     中繼反向代理條目
  → audit.record("create_group")
```

之後每次編輯（改名、調容、GPU 重新分配、搬節點）都行同一條路：改記錄 →
重新 apply。manifest 永遠可以重新產生。

## GPU 庫存管線

```
fleet_probe (每 15 s，本地或者經 SSH)
      │  nvidia-smi: 數量 / 型號 / 使用率 / 顯存 / 驅動
      ▼
fleet_metrics.db (SQLite，經 fleet_sampler flock 單寫者)
      │
      ├─ 監控 UI / metrics API / gpu_stats  (讀取路徑)
      │
      └─ node_label_sync (每 5 min)
            ├─ kubectl label node  yatterra/gpu.count=N  yatterra/gpu.models=…
            │    門控 GPU 組嘅 nodeAffinity (Exists) —— 冇
            │    該標籤嘅節點永遠唔會被 GPU 組選中
            └─ nodes.json  gpu_ids=[0..N-1]
                 web 程序熱載入 → 下一次 apply_group 嗰陣驅動
                 NVIDIA_VISIBLE_DEVICES

保守語義:
  線上 + N>0    → 寫探測到嘅真實值
  線上 + N=0    → 剝走標籤、清空 gpu_ids（唔再認領死裝置）
  離線/探測失敗 → 乜都唔郁（探測死咗 ≠ 卡死咗）
```

點解用 env 注入而唔用 device plugin：注入形式令一塊實體 GPU 可以畀多個
組共用（分配 ∩ 庫存），喺 plugin 路徑好脆嘅 arm64/統一記憶體裝置上面都行到，
而且喺 GB10 級節點度，CDI `nvidia.com/gpu=all` 形式喺 kubelet 抹走 legacy
device-cgroup eBPF 規則之後仲生存到。

## 落位

- `node: auto` → 唔設落位欄位；排程器自己話事（污點會將 agent 節點擋喺出面，
  除非明確容忍）。
- `node: <名>` → nodeSelector `yatterra/node=<k8s_node>` + 吻合嘅
  toleration。別名落位（例如實際行喺 amd64 機上面嘅「NPU」桶）經 profile 嘅
  `k8s_node` 解析。

呢個亦係經典「device error: N: unknown device」事故嘅修法：任何喺嗰個節點
GPU 入庫之前（或者組釘住之前）產生嘅 manifest，都可能漂去 GPU 編號唔同嘅機
度 —— 用目前程式碼重新 apply 個組就可以重新產生。

## 監控同韌性循環

| 循環 | 節奏 | 作用 |
|---|---|---|
| fleet_sampler | 15 s | 主機指標 → SQLite（主機健康、每 pod GPU、網絡/磁碟 IO） |
| node_label_sync | 5 min | GPU 庫存 → 標籤 + profile |
| req_loop | ~分鐘級 | 實際用量嘅 EWMA → 補丁式 k8s requests（有界死區） |
| gpu_loop | — | GPU 壓力 → 遷移/驅逐組 pod |
| pressure_writer / priority_kill | — | 宿主主機寫壓力檔；pod 按 PRIORITY 檔降級 |
| feat_loop / forecast | — | 時序特徵 → 負荷預測 + 可延遲佇列准入 |
| pwa_alerts | — | pod 當機/OOM 邊沿 → Web Push 通知 |
| usage_meter | 1 s | 計費樣本 → usage_meter.db |
| podwatch | 10 min | pod 程式碼 diff → LLM 維護 profile + 衞生檢查 |

## 安全模型

四個角色（super / admin / user / guest）加 pod 級 owner/member。每條 API
路由都有權限門；AI agent 嘅工具經同一個 `TOOL_PERMS` 過濾器，所以助手永遠
冇得越出調動用戶嘅權限。組容器以非 root 用戶行、帶 cgroup 限制，而且淨係
睇到分畀佢嘅 GPU。公網面淨係得一個中繼；稽核日誌涵蓋每一個特權操作，
平台入面仲有一個行靜態 + LLM 輔助檢查加埋外部滲透 harness 嘅掃描工作台。
