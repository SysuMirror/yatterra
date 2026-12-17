# YatTerra（繁體中文 · 香港用語）

**自架設嘅多租戶團隊/實驗室開發平台 —— 每個組喺 Kubernetes 叢集上攞到一個真實嘅 Ubuntu 容器，經 SSH/Web 中繼暴露上公網，而個叢集自己照顧自己。**

[English](../README.md) · [简体中文](README.zh.md) · [繁體中文（香港）](README.hk.md)

> 深入指南：[安裝](install.hk.md) · [配置](configuration.hk.md) · [架構](architecture.hk.md) · [多節點與 GPU 自動化](multi-node-and-gpu.hk.md) · [維運](operations.hk.md) · [操作流程](workflows.md) · [分散式控制面](distributed/README.md) · [分散式運行手冊](distributed/runbook.md)
>
> **翻譯同步說明**：安裝、配置、架構、多節點同維運指南提供繁體中文（香港用語）版；`workflows.md` 同 `distributed/*` 目前只有英文原文，以英文版為準。改英文文件、腳本入口或者環境變數嗰陣，請同步更新對應嘅 `.zh.md` / `.hk.md` 並喺度登記（最近同步：2026-12-18）。

YatTerra 行喺輕量 K3s 叢集上。每個**組**（一隊學生、一個實驗室專案、一期工作坊學員）會被開成一個隔離嘅 Ubuntu 24.04 Pod，有獨立持久儲存、SSH 存取、Web 入口、可選 GPU 直通，同埋 Git push 即部署嘅流水線。以 Flask 為核心嘅控制面提供管理介面、REST API、即時監察、內置 AI 助手，同一組背景守護程序，負責維護節點、Pod、GPU 庫存同計費 —— 幾乎零人手睇鋪。

佢專為小型異構叢集而設：一個平台節點 + 任意數量可 SSH 到達嘅 agent 節點（包括 GPU 機同統一記憶體裝置），一條命令就可以入叢集。

---

## 目錄

1. [點解係 YatTerra](#點解係-yatterra)
2. [功能總覽](#功能總覽)
3. [架構](#架構)
4. [核心概念](#核心概念)
5. [快速上手](#快速上手)
6. [多節點叢集與 GPU 自動化](#多節點叢集與-gpu-自動化)
7. [配置](#配置)
8. [背景服務](#背景服務)
9. [儲存庫結構](#儲存庫結構)
10. [安全模型](#安全模型)
11. [命令列工具](#命令列工具)
12. [授權條款](#授權條款)

---

## 點解係 YatTerra

喺共享硬件上幫好多小團隊開環境，通常等於一張試算表、一大堆手寫 Docker 指令、加埋喺通訊軟件群組傳 root 密碼。YatTerra 用以下嘢取代呢一切：

- **每個組真正隔離。** 組就係 Kubernetes Pod，有 cgroup 限額、專用非 root 用戶（`cloud`）、獨立持久磁碟區樹，同每組自己嘅憑證。
- **每部新機一條命令。** 加節點只需一次 CLI 呼叫 —— 探測、註冊、k3s agent 安裝、標籤、污點（taint）同 GPU 庫存全部自動搞掂。GPU 排程唔需要人手維護裝置清單。
- **自癒嘅庫存。** GPU 每 15 秒被 fleet 探測器點算一次，每 5 分鐘對账入節點標籤同排程 profile。一張跌咗落匯流排又經 PCI rescan 返嚟嘅卡，會被自動重新註冊，唔使人手。
- **唔使幫每部機開防火牆窿。** 只有中繼機對公網；組嘅 SSH/Web/GUI 流量經 frp 隧道轉發並反向代理。
- **識得照顧自己嘅平台。** requests 自動調整、按壓力降級、按 Pod 警報、LLM 輔助巡檢、用量計量同（可選嘅）計費全部以 systemd 守護程序運行。
- **AI 內置但可選。** 有權限過濾工具集嘅內置 Agent、你自行維護嘅 RAG 知識庫、每個 Pod 入面都用到嘅 AI 助手 —— 全部接你配置嘅任何 OpenAI 相容端點。

## 功能總覽

| 範疇 | 你得到乜嘢 |
|---|---|
| **組** | Ubuntu 24.04 Pod（CPU / GPU / Windows-VM / Android-VM 類型），每組 SSH + Web + GUI 入口，配額閘（CPU/記憶體/儲存），持久 home，瀏覽器入面嘅 Web IDE |
| **多節點** | 平台節點 + 帶污點嘅 agent 節點；按組落位（`auto` 或者釘死喺某節點）；arch 混合（amd64/arm64） |
| **GPU** | 按組注入可見裝置、MPS 支援、統一記憶體（GB10 級）特判、庫存→標籤→profile 全自動流水線 |
| **網絡** | frp 隧道 + 公網 nginx 入口；組公網端口由組索引推導；子域名反向代理映射 |
| **儲存** | hostPath 組目錄樹、shared/interop 跨節點目錄（NFS）、MinIO 物件儲存（平台內瀏覽器）、可選每組磁碟配額 |
| **監察** | 15 秒 fleet 取樣（CPU/記憶體/GPU/磁碟/網絡）入 SQLite；按 Pod 指標 API；EWMA 式 k8s requests 自動調整 |
| **韌性** | 壓力訊號降級、按優先級驅逐、Pod 當機/OOM 邊沿警報、Web Push 通知、模組重啟排程 |
| **部署** | Git push 即部署入 Pod（每部署獨立 webhook secret）、Pod 內 supervisord 託管程序 |
| **AI** | ReAct Agent 引擎、權限過濾工具、經策劃嘅 RAG 知識庫、按頁 AI 洞察、按 Pod 助手（完成必推送） |
| **計費（可選）** | 用量計量（GPU 按 VRAM+SM 佔用）、兩層錢包（個人→Pod 分配）、餘額歸零自動停機 |
| **維運** | 審計紀錄、4 角色權限模型 + Pod 級 owner/member、安全掃描工作台、LLM 輔助 Pod 側寫 |

## 架構

```
                         ┌───────────────────────────────┐
   學生 / 管理員 ───────▶ │  中繼機（公網，frp+nginx）      │  SSH :22xxx  Web :23xxx
   （瀏覽器 / ssh /       │  每組一條隧道                   │  GUI :24000
     git push）           └──────────────┬────────────────┘
                                        │ frp 隧道
        ┌───────────────────────────────┼───────────────────────────────┐
        │                  K3s 叢集（命名空間如 "clouds"）                 │
        │                                                               │
        │  ┌─────────────────────┐      ┌──────────┐  ┌──────────────┐  │
        │  │  平台節點            │      │  agent   │  │  agent (GPU) │  │
        │  │  yatterra-web       │      │ （帶污點）│  │  （帶污點）   │  │
        │  │  fleet 守護程序      │      └──────────┘  └──────────────┘  │
        │  │  組 Pod …           │        組 Pod …        組 Pod …       │
        │  └─────────┬───────────┘                                     │
        │            │ platform-infra 命名空間                          │
        │     MySQL · Redis · Qdrant · MinIO（共享服務）                  │
        └───────────────────────────────────────────────────────────────┘
```

- **平台節點**行控制面（`yatterra-web`，gunicorn + SocketIO）、全部背景守護程序，通常都會載組 Pod。
- **Agent 節點**係已入叢集嘅普通機器，帶 `yatterra/dedicated=<node>` NoSchedule 污點 —— 只有顯式釘喺佢哋度嘅組先會落去。
- **中繼機**係唯一公網機器，轉發去每個組嘅 NodePort；Pod 離線或者因欠費凍結時出兜底頁。
- **落位**：組記錄 `node: auto`（排程器決定）或者節點名；manifest 產生器輸出對應嘅 `nodeSelector` + toleration。
- **GPU 可見性**係環境變數注入（`NVIDIA_VISIBLE_DEVICES`），取節點庫存 profile ∩ 組被分配嘅 GPU 編號 —— 唔用 device plugin。統一記憶體節點改用 CDI `nvidia.com/gpu=all` 形式，避開 kubelet 抹走 eBPF 規則嘅坑。

## 核心概念

- **組（Group）**——租戶單位。名、索引（推導所有端口）、配額、憑證、owner/member、可選 GPU 分配同落位。存喺 `groups.json`；由 `web/groups.py` 渲染成 Deployment manifest。
- **節點（Node）**——叢集入面嘅一部機器。排程要用嘅事實（arch、GPU 庫存、MPS、宿主 CUDA、磁碟掛載）放 **profile**：源碼預設 `web/nodes.py` 疊加資料檔 `nodes.json`（root 擁有，web 程序熱載入）。
- **Fleet**——平台可以 SSH 到達做監察嘅每部機器（`remote_hosts.json`）。每 15 秒被共享探測器取樣；平台節點自身係 `local` 樣本。
- **部署（Deploy）**——接去某個組嘅 Git 儲存庫；push 觸發 webhook 喺 Pod 內 checkout+重啟。
- **Agent / Harness**——內置 AI：ReAct 引擎 + 權限過濾工具集 + 按用戶編排 DAG（`harnesses/`）+ 經策劃嘅 RAG 知識庫（`kb/`）。
- **錢包（Wallet）**——可選計費：個人餘額、向 Pod 分配額度、按 Pod 計量、歸零自動停機。

## 快速上手

### 前置條件

- 一部 Linux 機（平台節點），有 root/sudo。K3s 由下面步驟安裝。
- 第二部公網可達嘅機做中繼（任何細 VM）—— 可選但建議；冇佢，端點只喺內聯網用得。
- Python 3.10+、PATH 入面嘅 `kubectl`、一個 OpenAI 相容 LLM 端點（可選，AI 功能用）。
- Docker/containerd，用嚟 build 組鏡像。

### 1. 安裝

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env     # 填真實值 —— 見「配置」
```

裝 K3s，再裝平台 unit：

```bash
curl -sfL https://get.k3s.io | sh -s - --node-name <平台節點名>
# legacy 單進程：安裝儲存庫自帶嘅 unit（按需要改路徑）
sudo cp systemd/yatterra-web.service systemd/yatterra-fleet-sampler.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now yatterra-web yatterra-fleet-sampler

# 可選：分散式角色拓撲（api/realtime/scheduler/router + 備份 timer）
# cp deploy/distributed/config.example.json deploy/distributed/config.json   # 按實際主機改路徑/端口
# sudo python3 scripts/deploy_roles.py install
# sudo python3 scripts/deploy_roles.py activate   # 停用 legacy yatterra-web 並啟動新角色
```

> `systemd/` 入面嘅 unit 用佔位路徑 `/srv/yatterra`。保持呢個路徑，或者將 `WorkingDirectory=`/`ExecStart=`/`EnvironmentFile=` 改做你嘅根目錄。角色部署嘅路徑同端口統一寫喺 gitignored 嘅 `deploy/distributed/config.json`（模板 `config.example.json`），詳見 [workflows.md](workflows.md) 同 [distributed/README.md](distributed/README.md)。

### 2. 配置

所有部署相關值都放 `.env`（每個 unit 經 `EnvironmentFile` 載入）。源碼預設值係通用佔位符（`example.com` / `/srv/yatterra`）—— 儲存庫唔含任何真實拓撲。必填：MySQL/Redis/MinIO 憑證、公網主機名、資料根目錄。完整有註解清單見 `.env.example`。

### 3. 開第一個組

喺 Web 介面（`https://<public-host>:24000`）操作，或者：

```bash
sudo python3 /srv/yatterra/web/node_join.py add-group my-first-group --node auto
```

CLI 會印出嗰個組嘅 SSH/Web 公網端口同產生嘅密碼。`kubectl -n clouds get pods` 應該見到 Running。

### 4. 加第二部機（可選）

```bash
sudo python3 /srv/yatterra/web/node_join.py add-node gpu-box-2 \
    --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 --check   # 乾跑：只印計劃
sudo python3 /srv/yatterra/web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519
```

> 優先使用 SSH 密鑰 + 免密 sudo；如果真係要用密碼，只可以經 `--password-stdin` 由標準輸入傳入，唔好放喺命令列參數。

一條命令搞掂：SSH 探測（arch + GPU 數）→ `remote_hosts.json` 條目 → `nodes.json` profile → 遠端裝 k3s agent（固定 `--node-name`）→ 等 Ready → 打 `yatterra/node` 標籤 + `yatterra/dedicated` 污點。`--server` 旗標（預設 `https://<平台內聯網IP>:6443`）話畀 agent 知控制面 API 喺邊度搵到。

## 多節點叢集與 GPU 自動化

設計目標：**GPU 庫存靠發現，永遠唔使人手維護。**

```
fleet_probe（每 15s，本地或者經 SSH）
      │  nvidia-smi: 數量 / 型號 / 使用率 / VRAM / 驅動
      ▼
fleet_metrics.db  ──►  node_label_sync（每 5 分鐘）
                          ├─ kubectl label  yatterra/gpu.count=N  yatterra/gpu.models=…
                          └─ nodes.json      gpu_ids=[0..N-1]   （web 熱載入）
                                                       │
                                                       ▼
                                  groups.py manifest: NVIDIA_VISIBLE_DEVICES = 庫存 ∩ 分配
```

語義刻意保守：

- 節點在線有卡 → 標籤同 `gpu_ids` 寫成探測到嘅事實。
- 節點在線但**零卡** → 移除標籤、清空 `gpu_ids`，令排程器唔再宣稱已經唔存在嘅裝置。
- 節點**離線 / 探測失敗** → 一律唔郁。探測器死咗唔等於張卡冇咗。

實際效果：

- **加卡 / 換卡**：乜都唔使做。5 分鐘之內標籤同排程 profile 收斂去新數量。
- **跌卡**（例如 Xid 79）：照舊 PCI remove/rescan 恢復之後，下一輪同步自動恢復註冊。
- **落位保證**：釘喺某節點嘅組永遠帶 `yatterra/node` 嘅 `nodeSelector`，manifest 唔會漂去 GPU 編號唔同嘅機器度。

節點 profile 分層：`web/nodes.py` `_PROFILES`（儲存庫內預設）← `nodes.json`（資料檔，root 擁有，逐 key 深合併，每次存取重讀）← `YATTERRA_NODES_JSON`（環境變數覆蓋，畀其他網站用）。別名 profile（經 `k8s_node` 映射去真實節點嘅邏輯落位）可以畀你提供例如 "NPU" 落位，實際排程喺 amd64 機度。

## 配置

唯一規則：**源碼預設係佔位符；真實值全部喺 `.env`。**

- `YATTERRA_DOMAIN` / `YATTERRA_PUBLIC_HOST` / `YATTERRA_PLATFORM_URL` —— 網站身份
- `YATTERRA_ROOT` / `YATTERRA_WEB_DIR` —— 平台安裝位置
- `YATTERRA_GROUP_NS` / `YATTERRA_INFRA_NS` —— Kubernetes 命名空間
- `YATTERRA_GROUP_DATA_ROOT` / `YATTERRA_SHARED_ROOT` / `YATTERRA_DB_DATA_ROOT` / `YATTERRA_MINIO_DATA_ROOT` —— hostPath 資料根
- 端口方案：`YATTERRA_SSH_PUBLIC_BASE` / `YATTERRA_WEB_PUBLIC_BASE` / `YATTERRA_GUI_PORT` / `YATTERRA_SSH_NODEPORT_BASE` / `YATTERRA_WEB_NODEPORT_BASE`（組索引 *i* → 公網端口 `base+i`）
- 憑證：MySQL/Redis/Qdrant/MinIO、OAuth client secret、frp auth、webhook secret —— **冇硬碼後備**

喺 systemd 以外手動行模組要先載入 env：

```bash
set -a; . /srv/yatterra/web/env.sh; set +a
```

## 背景服務

unit 副本喺 [`systemd/`](../systemd/README.md)；生效副本喺 `/etc/systemd/system/`。

| unit | 入口 | 作用 |
|---|---|---|
| `yatterra-web` | `web/app.py`（gunicorn） | 管理 UI + REST API + 背景執行緒 |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | 多主機指標採集 → SQLite |
| `yatterra-node-label-sync`（+timer，5 分鐘） | `web/node_label_sync.py` | fleet GPU 庫存 → k8s 節點標籤 + `nodes.json` profile |
| `yatterra-req-estimator` | `web/req_loop.py` | EWMA 估算 k8s requests |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU 壓力遷移 / 驅逐 |
| `sse-pressure-writer` | `web/pressure_writer.py` | 寫主機壓力訊號（hostPath 檔案） |
| `sse-priority-kill` | `web/priority_kill.py` | 按 PRIORITY 驅逐 |
| `yatterra-usage-meter` | `web/usage_meter.py` | 計費用嘅用量採樣 |
| `yatterra-pwa-alert-monitor` / `-queue` | `web/pwa_alerts.py` | Pod 警報 → Web Push |
| `yatterra-module-reboot`（+timer） | `web/module_reboot.py` | NVIDIA 模組落後於已裝驅動時排安全重啟 |

### 分散式控制面同操作流程

- 操作流程索引（腳本、部署/回滾、備份、節點加入、手動窗口清單）：[workflows.md](workflows.md)
- 分散式控制面同配置示例：[distributed/README.md](distributed/README.md) · [distributed/config.example.json](../deploy/distributed/config.example.json) · [分散式運行/回滾手冊](distributed/runbook.md)
- 角色拓撲由 `scripts/deploy_roles.py install|activate|rollback` 管理，預設仍然係單進程 `yatterra-web`（legacy）；備份 timer 同 unit 模板由呢個腳本安裝。
- 控制庫初始化/遷移同狀態備份：`scripts/provision_control_db.py`、`scripts/backup_state.py`（含 `make control-db-provision` / `make backup-now`），變數見 [configuration.hk.md](configuration.hk.md)。

## 儲存庫結構

| 目錄 | 係乜嘢 | 深入 |
|---|---|---|
| `web/` | 控制面：Flask 應用 + 背景守護程序 + 前端 SPA | [web/README.md](../web/README.md) |
| `web/api/` | REST API 藍圖（按資源分檔案） | [web/api/README.md](../web/api/README.md) |
| `web/frontend/` | React + Vite SPA 原始碼同發佈腳本 | [web/frontend/README.md](../web/frontend/README.md) |
| `web/middleware/` | API 中介層（鑑權/CSRF/分頁/錯誤） | [web/middleware/README.md](../web/middleware/README.md) |
| `web/tests/` | 後端單元測試 | [web/tests/README.md](../web/tests/README.md) |
| `harnesses/` | 每用戶嘅 Agent 編排 DAG（執行時資料） | [harnesses/README.md](../harnesses/README.md) |
| `harnesses_public/` | 公開編排商店 | [harnesses_public/README.md](../harnesses_public/README.md) |
| `kb/` | 餵畀 AI 助手嘅 RAG 知識庫原始檔 | [kb/README.md](../kb/README.md) |
| `image/` | 組容器鏡像 build | [image/README.md](../image/README.md) |
| `manifests/` | 每組嘅 Deployment YAML（由程式碼產生） | [manifests/README.md](../manifests/README.md) |
| `systemd/` | 背景守護程序嘅 systemd unit 副本 | [systemd/README.md](../systemd/README.md) |

執行時狀態檔案（頂層，多數 root 600，含憑證）：`groups.json`（組定義，權威）、`nodes.json`（節點 profile）、`remote_hosts.json`（fleet SSH 清單）、`agents.json`、`proxy_mappings.json`、`llm_providers.json`、`db_creds.json` / `minio_keys.json`、`audit.log`、`.env`。**呢啲唔係文件 —— 改咗即改行為。** 攞手之前先睇對應模組嘅 README。

## 安全模型

- **四角色** —— super / admin / user / guest —— 加 Pod 級 owner/member 關係；API 面按角色同權限過濾（`TOOL_PERMS` 用同一套權限過濾 AI Agent 嘅工具）。
- **憑證冇預設值**：所有秘密嚟自 `.env` 或者上述狀態檔案。
- **組容器非 root**（`cloud`，uid 可配），受 cgroup 限額，只睇到分畀自己組嘅 GPU。
- **公網面只有一部中繼機**；每條隧道端點要求組密碼；離線/凍結嘅 Pod 出中性兜底頁而唔係吊住嘅端口。
- **審計紀錄**記低每次特權操作；維運 UI 內建安全掃描工作台（靜態掃描 + LLM 輔助 + 外部滲透測試 harness 整合）。

## 命令列工具

```bash
# 節點同組生命週期（tailscale 式入叢集）
python3 web/node_join.py add-node NAME --host H [--port 22] [--user U] [--password P] \
      [--kind auto|cpu|gpu|unified] [--mounts /,/data] [--no-taint] [--server URL] [--check]
python3 web/node_join.py add-group NAME [--node auto|<node>] [--gpus 0,1] \
      [--cpu N] [--mem NG] [--storage NG] [--image IMG] [--creator WHO] [--check]

# 畀用戶用嘅用戶端
python3 web/cli.py <command>          # 見 web/cli.py --help
```

`--check` 只印出運算好嘅計劃（連 SSH 探測結果），乜都唔改 —— 喺邊度行都安全。

## 授權條款

**CC BY-NC-SA 4.0**（署名 — 非商業性 — 相同方式共享），禁止商業使用。詳見 [LICENSE](../LICENSE)。

---

> 喺呢個儲存庫工作嘅 AI Agent 請先讀 [SKILL.md](../SKILL.md)。
