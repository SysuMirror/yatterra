# 運維指南（繁體中文 · 香港用語）

[English](operations.hk.md) · [简体中文](operations.zh.md) · [繁體中文（香港）](operations.hk.md)

Day-2 運維：服務、監控、備份、計費、安全、FAQ。

> 入口：[操作流程](workflows.md) · [分散式控制面](distributed/README.md) · [分散式運行/回滾手冊](distributed/runbook.md) · [配置參考](configuration.hk.md)

## 背景服務

unit 副本喺 [`systemd/`](../systemd/README.md)；生效副本喺
`/etc/systemd/system/`。全部經 `EnvironmentFile` 載入 `<root>/.env`。

| Unit | 入口 | 職責 |
|---|---|---|
| `yatterra-web` | `web/app.py`（gunicorn，1 worker —— SocketIO 黏性） | 管理 UI + REST API + worker 內背景執行緒 |
| `yatterra-fleet-sampler` | `web/fleet_sampler.py --interval 15` | 多主機指標 → SQLite（單寫者，flock 保護） |
| `yatterra-node-label-sync` | `web/node_label_sync.py`（timer，5 min） | GPU 庫存 → 節點標籤 + `nodes.json` profile |
| `yatterra-req-estimator` | `web/req_loop.py` | 有死區嘅 EWMA request 自動定容 |
| `gpu-scheduler` | `web/gpu_loop.py` | GPU 壓力遷移 / 驅逐 |
| `sse-pressure-writer` | `web/pressure_writer.py` | 宿主主機壓力訊號檔（hostPath，root） |
| `sse-priority-kill` | `web/priority_kill.py` | 按 PRIORITY 檔驅逐 |
| `yatterra-usage-meter` | `web/usage_meter.py` | 計費樣本（1 s） |
| `yatterra-pwa-alert-monitor` / `-queue` | `web/pwa_alerts.py` | pod 當機/OOM 邊沿 → Web Push |
| `yatterra-module-reboot` | `web/module_reboot.py`（timer） | NVIDIA 內核模組落後於已裝驅動嗰陣安排安全重啟 |
| `yatterra-feat-loop` | `web/feat_loop.py` | 時序特徵（`features.db`） |
| `mihomo-guard` | `host/mihomo-guard`（timer） | 宿主主機代理看門狗（可選） |

每個 unit 互相獨立 —— 行你要嘅子集就得。

## 常用操作

```bash
# 後端改動之後（legacy 單進程：鎖 USR2 平滑重載；只喺災難復原先用 systemctl restart）
cd /srv/yatterra/web && sudo ../scripts/reload_web.sh "$(date -u +%Y%m%dT%H%M%SZ)"
# 分散式角色拓撲先執行：重啟對應 unit（api / realtime / scheduler）
# sudo systemctl restart yatterra-api
sudo journalctl -u yatterra-web -n 50 --no-pager
curl --noproxy '*' -s http://127.0.0.1:8090/health
curl --noproxy '*' -s http://127.0.0.1:8090/healthz
curl --noproxy '*' -s http://127.0.0.1:8090/readyz
curl --noproxy '*' -s http://127.0.0.1:8090/.well-known/yatterra

# 前端改動之後（類型檢查 + staging 構建/發佈）
cd web/frontend && npx tsc --noEmit
cd web/frontend && npm run build:stage && sudo npm run publish:spa -- --staging <output>

# 單元測試
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s web/tests -q   # 或 make test
PYTHONPATH=/srv/yatterra/web python3 -m unittest discover -s /srv/yatterra/web/tests -v

# 手動調模組（永遠係咁）
set -a; . web/env.sh; set +a

# 程式碼/manifest 改完之後重渲染某個組（由權威記錄重新產生落位、
# GPU 注入、hostPath）
python3 -c "import groups; groups.apply_group(groups.load_state()['groups']['NAME'])"

# 分散式/備份/控制庫腳本（詳見 workflows.md）
sudo python3 scripts/deploy_roles.py status
sudo python3 scripts/backup_state.py           # 或 make backup-now
sudo python3 scripts/provision_control_db.py   # 或 make control-db-provision
```

### Web 世代平滑重載

`scripts/reload_web.sh [release-id]` 只係用喺 legacy `yatterra-web` 拓撲：加宿主鎖、校驗 Gunicorn 配置/匯入、寫 release marker，只向 systemd 拉起嘅 MainPID 發 USR2，並輪詢受本地 secret 保護嘅 `/internal/readiness`。新 Gunicorn master 繼承監聽之後，舊 master/worker 繼續服務；只有預期 release 而且新舊 master/worker 狀態符合預期先 TERM 舊 master 並等佢排空。新世代失敗就終止新 master、唔發訊號畀舊世代，恢復原 release marker。`graceful_timeout=120` 限制舊請求排空。切換期間監聽唔會斷，但 Socket.IO 用戶端會重連；tmux/終端恢復保留終端狀態，記憶體入面嘅 AI run 同舊 PTY 連線唔會遷移。只喺災難復原先用 `systemctl restart`。`.readiness-secret`（0600）同 `.release` 放喺 `web/` 下面，絕對唔好公開。

## 分散式控制面同角色拓撲

- 預設仍然係單進程 legacy `yatterra-web`；可選角色拓撲拆成 `yatterra-api`、`yatterra-realtime`、`yatterra-scheduler` 同本地 router（`yatterra-router`，nginx，聽 `config.json` 嘅 `router.listen`，預設 `127.0.0.1:8090`；Socket.IO/WS 轉 realtime，其餘轉 api）。
- 安裝/切換/回滾：`scripts/deploy_roles.py install` / `activate` / `rollback`（`make deploy-install|deploy-activate|deploy-rollback`），配置嚟自 gitignored 嘅 `deploy/distributed/config.json`（模板 `config.example.json`）；`status` 睇角色、legacy 同備份 timer 狀態。
- `activate` 會停用 legacy 再啟動角色 unit 同 `yatterra-state-backup.timer`，並探測 `/healthz`；失敗會自動回滾。`rollback` 停用角色並恢復 legacy `yatterra-web`（唔會刪控制庫）。
- 控制庫：`scripts/provision_control_db.py`（`make control-db-provision`）冪等創建 PostgreSQL 角色/資料庫、補寫 `.env` 嘅 `YATTERRA_CONTROL_DB_*`（已有密碼唔輪換），再行 `control_db.py migrate`；scheduler 經 PostgreSQL `singleton_lease` 選主（standby 唔行循環）。
- 健康探針：`/health`（legacy，回 `{"health":"ok"}`）、`/healthz`（匿名存活）、`/readyz`（會話密鑰 + 可寫狀態目錄，未就緒回 503）、`/.well-known/yatterra`（匿名 role/version/capabilities）、`/internal/readiness`（本地 secret 保護，畀 reload 校驗）。
- 環境變數、部署配置欄位同健康檢查細節見 [configuration.hk.md](configuration.hk.md) 同 [workflows.md](workflows.md)。

## 監控

- Web UI 入面嘅 fleet 儀表板：每主機 CPU/記憶體/GPU/磁碟/網絡，由
  `fleet_metrics.db`（15 s 樣本）刷新。
- 每 pod 指標：經 metrics-server 嘅 `kubectl top pod` —— 保持 kube-system
  入面嘅 metrics-server 健康，唔係 pod 頁面會空白。
- 告警：pod 當機/OOM *邊沿*偵測（pod 一路宕機嗰陣唔會重複轟炸）、壓力突發
  （武裝/平靜閘門而唔係固定冷卻）、Web Push 去按用戶嘅通知中心。
- AI：每頁 insight 摘要背景預先計算並且快取；podwatch 每 10 分鐘由程式碼
  diff 維護每 pod 嘅專案畫像。

## 備份

| 內容 | 位置 | 備註 |
|---|---|---|
| 組定義 | `groups.json` | 權威 —— k8s 側嘅一切都由佢重新產生 |
| 節點 profile | `nodes.json` | 好細；GPU 部分都可以由探測重新產生（`mps`、`cuda_host` 呢啲手工 key 唔得） |
| fleet SSH 清單 | `remote_hosts.json` | 有密碼 —— 限制備份嘅存取面 |
| 組資料 | `YATTERRA_GROUP_DATA_ROOT` | 你自己嘅 rsync/restic 策略 |
| 資料庫 | MySQL dump + `fleet_metrics.db`、`usage_meter.db`、`features.db` | SQLite 檔：停寫者之後複製，或者用 `.backup` |
| 密鑰 | `.env`、`db_creds.json`、`minio_keys.json`、`webhook.conf` | chmod 600；千祈唔好入儲存庫 |

災備復原草圖：喺新主機上面恢復 `.env` + 狀態檔 + 資料根目錄，重裝 unit，
`kubectl apply` `manifests/` 入面嘅每個 manifest（或者直接對恢復咗嘅
`groups.json` 迴圈調 `groups.apply_group`）。

狀態快照腳本：`scripts/backup_state.py`（`make backup-now`）產生 `yatterra-state-*.tar.gz`、外部 `.sha256` 同 `SHA256SUMS`；SQLite 用線上 backup API，包含 `.env`/`.release`/頂層狀態檔/`web/*.db`/systemd/腳本/本地 nginx/frp 配置，排除可重建嘅 `fleet_metrics.db`、`.spa-staging`、`node_modules`、`backups` 同鎖/臨時檔。目標目錄 `YATTERRA_STATE_BACKUP_DIR`（預設 `<root>/backups/state`）、保留日數 `YATTERRA_STATE_BACKUP_KEEP_DAYS`（預設 14）、主機配置開關 `YATTERRA_STATE_BACKUP_HOST_CONFIGS`（預設 `auto`）。`yatterra-state-backup.service/.timer` 模板每日 02:47 行（隨機延遲最多 10 分鐘）。恢復步驟見 [distributed/runbook.md](distributed/runbook.md)，恢復前一定要用 `sha256sum -c SHA256SUMS` 校驗。

## 計費（可選）

兩層：**個人錢包** → 分配畀 pod → 按 pod 計量。GPU 時間按顯存 + SM 佔用
計價；儲存按用量樹大細（刷新間隔 `YATTERRA_STORAGE_INTERVAL` —— 樹走訪好貴，
唔好調低）。餘額耗盡自動停機係可選項（`YATTERRA_BILLING_AUTO_SUSPEND`）；
被凍結嘅 pod 提供一個「資源已凍結」兜底頁，可以經管理端 accounts API 恢復。
價格可以設做零而保留計量 —— 適合淨係做成本報表、唔向任何人收費。

## 安全

- 角色：super / admin / user / guest；pod 級 owner/member；按權限嘅 API
  過濾；AI 工具經同一個 `TOOL_PERMS` 閘。
- 稽核日誌涵蓋特權操作；通知歷史按用戶隔離。
- 掃描工作台（`/ops/scan`）行靜態檢查、LLM 輔助審查同外部滲透 harness；
  自動處置有 off/tiered/all 開關加冷卻。
- 對 agent 嘅加固期望：SSH 密鑰認證（停用密碼）、fail2ban 或者 CrowdSec、
  限制節點之間暴露面嘅防火牆，同埋機器之間唔共用 root。

## FAQ / 排障

**Pod 頁指標空白。** metrics-server 死咗/拉唔到。修鏡像（做個鏡像源）——
平台淨係消費 `kubectl top`。

**`RunContainerError … device error: N: unknown device`。** 陳舊 manifest ——
見 [multi-node-and-gpu.md](multi-node-and-gpu.hk.md#排障)。

**組 pod 落錯節點。** 一係個組係 `auto`（污點本應將佢留喺平台節點度 ——
查下個污點），一係 manifest 早過目前程式碼。重新 apply 個組。

**手動行模組將 hostPath 寫咗去 `/srv/data/groups` 而唔係我嘅資料根目錄。**
程序冇載入 `.env`。永遠先 `set -a; . web/env.sh; set +a`。

**Web UI 生猛但 AI 功能死咗。** LLM provider 憑證/端點（`llm_providers.json`
或者 `LLM_API_KEY`）。查 `sudo journalctl -u yatterra-web | grep -i llm`。

**一個節點喺監控入面消失咗。** 佢嘅 SSH 探測緊失敗 —— 憑證變咗、主機搬咗。
`remote_hosts.json` 條目係事實來源；探測瓜咗期間 GPU 標籤照舊（設計如此）。

**所有人嘅 fleet 取樣都停晒。** 取樣器喺資料庫度揸住 flock；崩潰運行留低嘅
陳舊鎖會喺下一個週期清走。如果資料庫本身壞咗，停取樣器，`.backup` 讀得到
嘅部分，刪走佢等佢重建。

## 執行時 SQLite → 共享 MySQL 遷移

七個執行時庫（`terminal`、`fleet`、`scan`、`pwa_alerts`、`maintenance`、`usage`、`feature`）可以用返現有 `platform-infra/mysql` 服務；預設仍然係 SQLite，只有明確切換嘅庫先行 MySQL，Redis 繼續做快取/訊息基礎設施，唔做持久關聯儲存。

用 `YATTERRA_DB_BACKEND=mysql` 一次過切換，或者用 `YATTERRA_<STORE>_BACKEND=sqlite|mysql` 單獨覆蓋。`YATTERRA_MYSQL_DATABASE` 可以指定資料庫（預設平台 `yatterra` 庫）；憑證沿用現有 `db.conf`/服務發現，絕對唔好寫入 unit 或日誌。執行時表用 `rt_` 前綴。

**一次只切一個庫。** 大庫先喺運行中預拷，然後停晒該庫所有寫者（包括 web 背景執行緒），先 dry-run 再 apply：

```sh
set -a; . /srv/yatterra/.env; set +a   # 換成你嘅平台根目錄
cd /srv/yatterra/web
python3 scripts/migrate_runtime_sqlite.py fleet
python3 scripts/migrate_runtime_sqlite.py fleet --apply
python3 scripts/smoke_runtime_mysql.py   # 只喺隔離庫；見腳本頭部
```

匯入器用 SQLite backup API（包括已提交 WAL 資料），喺 `/srv/yatterra/backups/runtime-sqlite` 產生 0600 備份 + SHA-256，並校驗來源主鍵。佢冪等但唔會刪目標端獨有行。切換後先重啟讀端再重啟唯一寫端，確認業務狀態後再切下一個庫；全部改完後重啟 `yatterra-web`，畀佢進程內告警/掃描/維護執行緒都重載配置。

**回滾**：MySQL 未接受寫入前，恢復 SQLite backend 並重啟。MySQL 已接受寫入後唔好直接切返：先停寫，匯出/重放期間所有 insert/update/delete，校驗後再恢復；觀察窗口內保留 SQLite 備份。

## 共享 MySQL 效能基線

- `platform-infra/mysql` 固定 512 MiB InnoDB buffer pool（requests 512 MiB、limit 1 GiB），資料目錄係單 Pod hostPath，所以用 Recreate 發佈；配置變更走 Deployment args。
- 超過 1 秒嘅語句會記入 `mysql.slow_log`；排查 SQL 見英文版 [operations.md](operations.md#shared-mysql-performance-baseline)，並定期輪轉該表。
- 線上加索引用 `ALGORITHM=INPLACE, LOCK=NONE`；執行時庫 DDL 要保留對應索引，保證新庫查詢計劃一致。
- 告警清理預設最多每小時一次（`YATTERRA_ALERT_CLEANUP_INTERVAL=3600`），同 15 秒監控循環解耦；保留期同掃描上限一齊調整。

## 共享平台服務加固同容量檢視

`platform-infra` 服務都係單副本、hostPath 支撐嘅 Deployment，manifest 源喺 `web/{db_svc,minio_svc,clickhouse_svc,kafka_svc}.py`；更新時保持線上 Deployment 同原始碼一致。一定要用 `Recreate`：兩個 Pod 絕對唔可以共用同一個 hostPath 資料目錄，所以重啟係有意嘅短暫中斷，逐個服務做。

| 服務 | 記憶體 request | 記憶體 limit | 探針埠 |
| --- | ---: | ---: | --- |
| MySQL | 512Mi | 1Gi | 3306 |
| Redis | 64Mi | 512Mi | 6379 |
| PostgreSQL | 256Mi | 1Gi | 5432 |
| Qdrant | 512Mi | 2Gi | 6333 |
| MinIO | 256Mi | 2Gi | 9000 |
| Kafka | 1Gi | 2Gi | 9092 |
| ClickHouse | 4Gi | 6Gi | 8123 |

Redis 限制 256 MiB 而且 `noeviction`：佢存登入/會話鍵，自動驅逐會踢用戶出登入；監控記憶體餘量，唔好靜靜改驅逐策略。資料庫/Kafka/ClickHouse 查詢助手由 Pod 環境讀憑證，唔會將密碼放入進程參數。

`GET /api/infra/platform-capacity`（權限 `infra.host.view`）支撐儲存（`/infra/storage`）同資料庫（`/infra/databases`）頁，報告 K8s requests/limits、即時用量、各服務邏輯位元組同宿主檔案系統容量。邏輯位元組同實體磁碟用量係唔同指標；共享同一宿主掛載嘅服務只應計一次總容量；缺失指標係 `null`/unknown 而唔係 0。採集器快取 30 秒，帶每服務逾時上限同 single-flight；單個服務失敗唔會隱藏健康服務。

## 翻譯同步說明

- 本頁同英文版 [operations.md](operations.md) 對照維護；最近同步：2026-12-18。
- 操作流程同分散式控制面目前只有英文原文：[workflows.md](workflows.md)、[distributed/README.md](distributed/README.md)、[distributed/runbook.md](distributed/runbook.md)，如有差異以英文版同 `scripts/`、`systemd/` 原始碼為準。
- 更新英文文件、腳本入口或者環境變數嗰陣，請同步更新 `operations.zh.md`、`operations.hk.md` 並更新本說明。
