# 安裝指南（繁體中文 · 香港用語）

[English](install.hk.md) · [简体中文](install.zh.md) · [繁體中文（香港）](install.hk.md)

生產環境部署 YatTerra 嘅端到端 walkthrough。參考拓撲係一個**平台節點**、一部**中繼機**（公網）同任意數量嘅 **agent 節點** —— 不過你可以淨係裝平台節點先，其餘遲啲先加；每個部分都可以優雅降級。

- 配置參考：[配置參考](configuration.hk.md)
- 裝完之後：[運維指南](operations.hk.md)
- 最新流程與分散式入口：[操作流程](workflows.md) · [分散式控制面](distributed/README.md) · [分散式運行/回滾手冊](distributed/runbook.md)

---

## 1. 前置條件

### 平台節點

| 要求 | 說明 |
|---|---|
| 作業系統 | 任何行到 K3s 嘅現代 Linux（已測試 Ubuntu 22.04/24.04） |
| 權限 | root 或者免密碼 sudo |
| Python | 3.10+（`python3 --version`） |
| 容器執行時 | K3s 自帶 containerd；Docker 淨係**build**組鏡像嗰陣先要 |
| `kubectl` | 喺 PATH 上面（K3s 安裝器經 `/usr/local/bin/kubectl` 提供） |
| 對外網絡 | GitHub + 一個容器鏡像倉庫（或者你嘅鏡像源） |

### 中繼機（可選但建議）

- 任何細型公網 VM。佢行 `frps` 同一個 nginx 反向代理；佢**唔**行 YatTerra。
- 喺你計劃暴露嘅端口範圍開入站 TCP（見 [配置參考](configuration.hk.md#端口算術)）。
| 冇中繼機嘅話，所有組端點只喺內聯網用得 —— 其餘一切照常。

### 可選

- 一個 OpenAI 相容 LLM 端點（AI 功能用 —— 冇佢平台都完全行到）
- 裝好 NVIDIA 驅動 + `nvidia-container-toolkit` 嘅 GPU 機
  （YatTerra 注入 `NVIDIA_VISIBLE_DEVICES`；佢唔負責裝驅動）

## 2. 安裝平台

```bash
git clone https://github.com/SysuMirror/yatterra.git /srv/yatterra
cd /srv/yatterra
cp .env.example .env && chmod 600 .env
```

`/srv/yatterra` 係儲存庫 systemd unit 寫死嘅路徑。用第二個根目錄都得 —— 改你裝嘅每個 unit 嘅 `WorkingDirectory=` / `ExecStart=` / `EnvironmentFile=` 就得。

### 2.1 Kubernetes（K3s）

```bash
curl -sfL https://get.k3s.io | sh -s - --node-name platform
mkdir -p ~/.kube && sudo cat /etc/rancher/k3s/k3s.yaml > ~/.kube/config  # 用你嘅管理員帳戶
kubectl get nodes    # 應該顯示 `platform` Ready
```

注意：

- `--node-name` 好緊要：YatTerra 經 `yatterra/node` 標籤按名配對節點。揀一個穩定嘅主機名。
- 如果你自己起 ingress，可以停用 K3s 自帶嘅 Traefik/ServiceLB —— 參考部署直接經中繼暴露組 NodePort，叢集入面唔行 ingress：
  `curl -sfL | sh -s - --node-name platform --disable=traefik,servicelb`
- 平台期望經 `KUBECONFIG` 或者預設嘅 `/etc/rancher/k3s/k3s.yaml` 攞到 kube 存取（所有自帶 unit 都設咗後者）。

### 2.2 基礎設施服務（命名空間 `platform-infra`）

控制面期望 MySQL、Redis、Qdrant 同 MinIO 喺叢集內可達。用你鍾意嘅任何方式部署去 `YATTERRA_INFRA_NS` 命名空間（Helm、manifest、帶 NodePort 嘅 docker-compose……）。硬性要求淨係得：

- 憑證同 `.env` 吻合（見 [配置參考](configuration.hk.md)），
- Service 名可以喺 `YATTERRA_GROUP_NS` 命名空間解析到，
- 如果用自帶佈局，資料放喺 `YATTERRA_DB_DATA_ROOT` / `YATTERRA_MINIO_DATA_ROOT`（hostPath）之下。

### 2.3 平台 systemd unit

單進程 legacy 部署：複製需要嘅儲存庫 unit（unit 入面預設路徑係 `/srv/yatterra`，換根目錄要同步改 `WorkingDirectory=`/`ExecStart=`/`EnvironmentFile=`）：

```bash
sudo cp systemd/yatterra-web.service systemd/yatterra-fleet-sampler.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now yatterra-web yatterra-fleet-sampler
```

最小可用集係 `yatterra-web` + `yatterra-fleet-sampler`。其餘 unit（`yatterra-node-label-sync.timer`、`yatterra-req-estimator` 等）按需要先複製啟用 —— 每個 unit 互相獨立，全部喺 [運維指南](operations.hk.md#背景服務) 有文檔。

如果想用分散式角色拓撲（`yatterra-api` / `yatterra-realtime` / `yatterra-scheduler` / `yatterra-router` + 狀態備份 timer），先準備 gitignored 嘅主機配置，再用腳本渲染安裝：

```bash
cp deploy/distributed/config.example.json deploy/distributed/config.json
# 按實際主機改 root / python / gunicorn / nginx / kubeconfig / 端口 / rendered_dir
sudo python3 scripts/deploy_roles.py install
sudo python3 scripts/deploy_roles.py activate    # 停用 legacy、啟動角色並探測 /healthz
# 回滾：sudo python3 scripts/deploy_roles.py rollback
```

控制庫初始化同即刻備份（詳見 [workflows.md](workflows.md) 同 [configuration.hk.md](configuration.hk.md)）：

```bash
sudo python3 scripts/provision_control_db.py   # 冪等建立 PostgreSQL 角色/庫並執行控制表遷移
sudo python3 scripts/backup_state.py           # 產生狀態快照 + SHA256SUMS（或 make backup-now）
```

### 2.4 組鏡像

build 同 push 每組容器鏡像：

```bash
cd image && sudo ./build.sh   # 變數見 image/README.md
```

將結果填入 `YATTERRA_GROUP_IMAGE`。鏡像要 push 去**每部** agent 節度都拉到嘅倉庫 —— agent 嘅 kubelet 排程嗰陣會拉佢。

### 2.5 中繼機（可選）

喺中繼機上行 `frps` 同一個 nginx 反向代理，轉發：

- `<公網>:24000` → 平台 web（經隧道）
- `<公網>:22000+i` → 組 *i* SSH，`<公網>:23000+i` → 組 *i* Web

平台節點行 `frpc`，組有變嗰陣自己重寫隧道配置（`groups.py::rewrite_frpc`）。將 `.env` 入面嘅 `FRPC_ADMIN_*` 同 `YATTERRA_RELAY_HOST` / nginx 相關項目指去你嘅中繼。伺服器端配置見 `systemd/README.md` 同 frp 文檔。

## 3. 驗證

```bash
# 控制面（legacy 睇 yatterra-web；角色拓撲睇 yatterra-api / yatterra-realtime 等）
curl --noproxy '*' -s http://127.0.0.1:8090/health          # {"health":"ok"}
curl --noproxy '*' -s http://127.0.0.1:8090/healthz
curl --noproxy '*' -s http://127.0.0.1:8090/readyz
curl --noproxy '*' -s http://127.0.0.1:8090/.well-known/yatterra
sudo journalctl -u yatterra-web -n 50 --no-pager

# 叢集
kubectl -n clouds get pods                   # 空嘅都正常
kubectl -n platform-infra get pods           # MySQL/Redis/Qdrant/MinIO Running

# 取樣（大約 1 分鐘之後）
sqlite3 web/fleet_metrics.db 'select host, ts, status from fleet_samples order by ts desc limit 5;'
```

## 4. 開第一個組

喺 Web 介面（`https://<公網主機>:24000`）操作，或者：

```bash
sudo python3 web/node_join.py add-group my-first-group --node auto
```

輸出包含嗰個組嘅公網端口同產生嘅密碼。然之後：

```bash
kubectl -n clouds get pods                   # my-first-group Running
ssh cloud@<中繼機> -p 22001              # 嗰個組嘅 SSH 端點
```

## 5. 加一部 agent 節點

```bash
# 先乾跑 —— 探測部機、印出計劃，乜都唔改
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519 --check

# 入叢集
sudo python3 web/node_join.py add-node gpu-box-2 --host 10.0.0.7 --user admin --identity-file ~/.ssh/id_ed25519
```

優先使用 SSH 密鑰 + 免密 sudo；如果真係要用密碼，只可以經 `--password-stdin` 由標準輸入傳入（絕對唔好放喺命令列參數）。`--server` 或 `YATTERRA_K3S_SERVER` 一定要係新節點去到嘅 API 地址，唔可以係回環地址。

呢條命令順序做嘅嘢：

1. SSH 探測 —— `uname -m` + `nvidia-smi -L` → arch + GPU 數（搵到卡嗰陣 `auto` kind 變 `gpu`）。
2. 加 `remote_hosts.json` 條目 —— fleet 取樣器 15 秒之內開始探測嗰部主機。
3. 寫入 `nodes.json` profile —— 控制面熱載入。
4. 喺遠端機器度裝 k3s agent，`--node-name` 釘死做揀咗嘅名（用平台嘅 node token；`--server` 話畀 agent 知 API 喺邊 —— 預設 `https://<平台內聯網IP>:6443`）。
5. 等 `Ready`，然之後打 `yatterra/node=<名>` 標籤同 `yatterra/dedicated=<名>:NoSchedule` 污點。
6. 由呢刻開始 GPU 庫存自動維護 —— 見 [multi-node-and-gpu.hk.md](multi-node-and-gpu.hk.md)。

agent 機器上嘅要求：可以出網去平台嘅 `6443`、k3s 安裝腳本同鏡像倉庫。

## 6. 排障

| 症狀 | 可能原因 | 修法 |
|---|---|---|
| `yatterra-web` 起唔到、配置好似空嘅 | unit 讀 `.env`；手動行唔讀 | 手動叫之前先 `set -a; . web/env.sh; set +a`；unit 入面千祈唔好繞過 `.env` |
| 組 pod 一路 `Pending` | NodePort 撞車或者節點度冇鏡像 | `kubectl describe pod`；查鏡像喺 agent 側倉庫存唔存在 |
| 組 pod `RunContainerError: device error: N: unknown device` | manifest 喺嗰個節點 GPU 庫存註冊之前產生 | 重 apply：帶運行程序 env 叫 `groups.apply_group()`；5 分鐘標籤同步之後收斂 |
| 統一記憶體節點上 `nvidia-container-cli` 正常但 pod 入面 CUDA 死 | kubelet 抹走 legacy 裝置 cgroup 嘅 eBPF 規則 | 將嗰個節點 profile 設做 `unified` —— 注入切換做 CDI `nvidia.com/gpu=all` 形式 |
| fleet 顯示主機離線 | SSH 探測失敗 | 從平台節點 `ssh <user>@<host>`；查 `remote_hosts.json` 憑證 |
| metrics 頁空白 | kube-system 入面 metrics-server 冇行 | 部署/修復 metrics-server；平台只係消費 `kubectl top` |

更多見 [運維指南](operations.hk.md#faq--排障)。

## 7. 相關入口同翻譯同步

- 最新操作流程（角色部署/回滾、控制庫、備份、節點加入、手動窗口清單）：[workflows.md](workflows.md)
- 分散式控制面配置同運行手冊：[distributed/README.md](distributed/README.md) · [distributed/runbook.md](distributed/runbook.md) · 配置模板 [distributed/config.example.json](../deploy/distributed/config.example.json)
- 配置變數參考：[configuration.hk.md](configuration.hk.md)（分散式角色、控制庫、節點加入、備份、健康檢查同主機路徑變數都喺嗰頁）；運維：[operations.hk.md](operations.hk.md)
- **翻譯同步說明**：本頁同英文版 [install.md](install.md) 對照維護；`workflows.md` 同 `distributed/*` 目前只有英文原文，以英文原版同腳本原始碼為準。更新英文文件、腳本入口或者環境變數嗰陣，請同步更新本頁同 `install.zh.md` 並喺度登記（最近同步：2026-12-18）。
