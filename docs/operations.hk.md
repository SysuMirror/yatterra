# 運維指南（繁體中文 · 香港用語）

[English](operations.hk.md) · [简体中文](operations.zh.md) · [繁體中文（香港）](operations.hk.md)

Day-2 運維：服務、監控、備份、計費、安全、FAQ。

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
# 後端改動之後
sudo systemctl restart yatterra-web
sudo journalctl -u yatterra-web -n 50 --no-pager
curl -s http://127.0.0.1:8090/health

# 前端改動之後
cd web/frontend && npm run build:stage && sudo npm run publish:spa -- --staging <output>

# 單元測試
PYTHONPATH=/srv/yatterra/web python3 -m unittest discover -s /srv/yatterra/web/tests -v

# 手動調模組（永遠係咁）
set -a; . web/env.sh; set +a

# 程式碼/manifest 改完之後重渲染某個組（由權威記錄重新產生落位、
# GPU 注入、hostPath）
python3 -c "import groups; groups.apply_group(groups.load_state()['groups']['NAME'])"
```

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
