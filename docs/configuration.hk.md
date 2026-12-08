# 配置參考（繁體中文 · 香港用語）

[English](configuration.hk.md) · [简体中文](configuration.zh.md) · [繁體中文（香港）](configuration.hk.md)

唯一嘅規則：**源碼入面嘅預設值全部係佔位符；真實值放喺 `.env` 度。**

每個 systemd unit 經 `EnvironmentFile` 載入平台根目錄嘅 `.env`。源碼預設值係
通用佔位符（`example.com`、`/srv/yatterra`），所以儲存庫入面永遠唔會帶住真實
部署拓撲 —— 新 checkout 要喺 `.env` 填好之後先開得。有註解嘅模板係
[`.env.example`](../.env.example)。

systemd 以外嘅手動運行一定要先載入同一份檔案，唔係模組就會靜靜哋讀佔位符路徑：

```bash
set -a; . /srv/yatterra/web/env.sh; set +a
```

---

## 網站標識

| 變數 | 預設值 | 意義 |
|---|---|---|
| `YATTERRA_DOMAIN` | `example.com` | 公網父網域；子網域反向代理條目掛喺佢下面 |
| `YATTERRA_PUBLIC_HOST` | `example.com` | SSH/Web 嘅公網入口主機名（通常同 DOMAIN 一樣） |
| `YATTERRA_PUBLIC_SCHEME` | `https` | 砌公網 URL 嗰陣用嘅 scheme |
| `YATTERRA_PLATFORM_URL` | `https://example.com:24000` | 平台自己嘅公網 URL |
| `YATTERRA_ROOT` | `/srv/yatterra` | 平台根目錄（狀態檔、配置、日誌） |
| `YATTERRA_WEB_DIR` | `/srv/yatterra/web` | 控制面程式碼目錄 |

## Kubernetes

| 變數 | 預設值 | 意義 |
|---|---|---|
| `YATTERRA_GROUP_NS` | `clouds` | 放組 pod 嘅命名空間 |
| `YATTERRA_INFRA_NS` | `platform-infra` | 放共享服務嘅命名空間 |
| `YATTERRA_GROUP_IMAGE` | `docker.io/sse/cloud-ubuntu:24.04` | 每組容器鏡像 |
| `YATTERRA_GROUP_CONTAINER` | `ubuntu` | pod 內容器名 |
| `YATTERRA_CLOUD_USER` / `YATTERRA_CLOUD_UID` | `cloud` / `1000` | 組容器入面嘅非 root 用戶 |
| `YATTERRA_PASSWORD_ENV` | `CLOUD_PASSWORD` | 入口指令碼由邊個 env 變數讀組密碼 |

叢集內部服務端點（`YATTERRA_MYSQL_SERVICE` 等）預設係由 infra 命名空間
衍生出嚟嘅名，基本上唔使改。

## 資料根目錄（hostPath 卷）

| 變數 | 預設值 | 存放內容 |
|---|---|---|
| `YATTERRA_GROUP_DATA_ROOT` | `/srv/data/groups` | 每組目錄樹（`<root>/<group>/home`、`/data`……） |
| `YATTERRA_SHARED_ROOT` | `/srv/data/shared` | 跨 pod 共享目錄 |
| `YATTERRA_DB_DATA_ROOT` | `/srv/data/db` | MySQL/Redis/Qdrant 資料 |
| `YATTERRA_MINIO_DATA_ROOT` | `/srv/data/minio` | MinIO 卷 |
| `YATTERRA_HONEYPOT_DIR` | `/srv/data/honeypot` | 蜜罐產物 |
| `YATTERRA_PRESSURE_DIR` | `<shared>/pressure` | 宿主主機壓力訊號檔 |
| `YATTERRA_DISK_MOUNTS` | `/,/srv/data` | fleet 探測取樣嘅掛載點 |

> 手動行嗰陣根目錄錯咗唔會大聲報錯 —— manifest 淨係指住空嘅 hostPath。
> 永遠經 env 載入器行。

## 端口算術

組索引 *i*（建立順序）衍生出每個端口：

| 層 | 公式 | 範例（i=1） |
|---|---|---|
| 公網 SSH | `YATTERRA_SSH_PUBLIC_BASE + i`（預設 22000） | 22001 |
| 公網 Web | `YATTERRA_WEB_PUBLIC_BASE + i`（預設 23000） | 23001 |
| 平台 GUI | `YATTERRA_GUI_PORT`（預設 24000） | — |
| NodePort SSH | `YATTERRA_SSH_NODEPORT_BASE + i`（預設 31000） | 31001 |
| NodePort Web | `YATTERRA_WEB_NODEPORT_BASE + i`（預設 32000） | 32001 |

保持公網同 NodePort 兩個範圍大細對齊 —— 組嘅數量受先耗盡嗰個範圍限制。

## 憑證（冇預設值）

用到邊個功能就要配邊項 —— 平台寧可拒絕半配置嘅密鑰，都唔替你作：

| 類別 | 變數 |
|---|---|
| 資料儲存 | `MYSQL_ROOT_PASSWORD`、`REDIS_PASSWORD`、`QDRANT_API_KEY`、`MINIO_ACCESS_KEY`、`MINIO_SECRET` |
| LLM | `LLM_API_KEY`、`EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY`、`LLM_MAX_CONCURRENCY`、`LLM_MAX_RETRIES` |
| OAuth | `SSEMARKET_OAUTH_APP_ID/_SECRET`、`UNISSO_OAUTH_CLIENT_ID/_SECRET`（加各 provider 嘅 URL/scope） |
| Webhook | `WEBHOOK_SECRET`（留空就自動產生寫入 `webhook.conf`） |
| frp admin | `FRPC_ADMIN_URL`、`FRPC_ADMIN_USER`、`FRPC_ADMIN_PASS` |
| 支付（可選） | `PAY_API_BASE`、`PAY_APP_ID`、`PAY_APP_SECRET`、`PAY_NOTIFY_URL`、`PAY_RETURN_URL` |

## 中繼 / 反向代理

| 變數 | 意義 |
|---|---|
| `YATTERRA_RELAY_HOST` | 中繼機喺 `remote_hosts.json` 入面嘅條目名 |
| `YATTERRA_NGINX_PROXY_CONF` / `YATTERRA_NGINX_PROXY_CONTAINER` | 中繼側 nginx 配置 + 要 reload 嘅容器 |
| `YATTERRA_NGINX_WEB_CONF` | 中繼側 HTTPS web 配置 |
| `YATTERRA_NGINX_SSL_CERT` / `YATTERRA_NGINX_SSL_KEY` | 中繼憑證路徑 |
| `YATTERRA_RESERVED_SUBDOMAINS` | 永遠唔分畀組嘅子網域 |

## 節點 profile 分層

節點事實（arch、GPU 庫存、MPS、宿主 CUDA、磁碟掛載）按三層解析，每個 key
取第一個命中嘅：

1. `web/nodes.py` 嘅 `_PROFILES` —— 儲存庫入面為少數已知節點形態準備嘅預設
   值；每個 profile key 喺嗰度都有文檔。
2. **`<root>/nodes.json`** —— 資料檔。root 屬主 `0600`，喺預設值之上逐 key
   深合併，**每次**存取都重新讀，所以運行中嘅 web 程序唔使重啟就執到 profile
   變更。`node_join` 同 `node_label_sync` 寫嘅就係呢度。
3. `YATTERRA_NODES_JSON` —— env-JSON 覆蓋，畀想將 profile 完全由環境注入嘅
   網站用。

`YATTERRA_NODES_JSON_PATH` 可以搬走資料檔。常用 profile key：

| Key | 類型 | 作用 |
|---|---|---|
| `arch` | `amd64`/`arm64` | 鏡像架構選擇 |
| `gpu_ids` | 清單 | 排程器可以分配嘅裝置序號（`NVIDIA_VISIBLE_DEVICES` = 庫存 ∩ 組分配） |
| `unified_memory` | 布林 | 將 GPU 注入切換做 CDI `nvidia.com/gpu=all`（GB10 級） |
| `mps` | 布林 | 掛載宿主 MPS control 目錄 |
| `cuda_host` | 路徑 | 要掛載嘅宿主 CUDA toolkit |
| `ssh_host` | 名 | 遠端命令用嘅 `remote_hosts.json` 條目 |
| `k8s_node` | 名 | 將該 profile 標記做映射去真實節點嘅*落位別名* |
| `disk_mounts` | 清單 | 該節點上 fleet 探測取樣嘅掛載點 |

## 雜項

`YATTERRA_FRPC_FILE`（frpc 配置）、`YATTERRA_FLEET_DB` / `YATTERRA_FLEET_CONFIG`
（fleet SQLite + SSH 清單路徑）、`YATTERRA_HARNESSES_DIR` /
`YATTERRA_HARNESSES_PUBLIC_DIR`、`YATTERRA_LOCAL_HOST_NAME`（平台節點喺 fleet
入面嘅名）、`YATTERRA_KB_PREFIX`（RAG 集合前綴）、`YATTERRA_STORAGE_INTERVAL`
（usage-meter du 刷新）、`YATTERRA_BILLING_AUTO_SUSPEND`（餘額為負自動停機
開關）。

計費內部機制、podwatch 自動化檔位（`YATTERRA_PODWATCH_AUTO`）同降級階梯喺
[operations.md](operations.hk.md) 有文檔。
