import type { Report } from './reports.data'

// TR-005 records an implementation review, not a completed refactor.
// Keep claims tied to inspected paths; update status when the work lands.
export const tr005: Report = {
  id: 'tr-005',
  label: 'TR-005 / ARCHITECTURE',
  title: 'Lifecycle Boundaries for a Single-Administrator Platform',
  subtitle: 'Separating request handling, durable jobs, and infrastructure side effects in a growing Flask control plane',
  date: '2026-12',
  tags: ['architecture', 'application factory', 'durable jobs', 'repository pattern', 'authentication'],
  abstract: 'YatTerra already separates REST resources into blueprints, but its runtime remains a single process that starts background loops, invokes infrastructure synchronously, and treats JSON files as authoritative state. A review of the web and API modules identifies three boundaries that should be made explicit before further feature growth: application assembly and worker lifecycle, durable job execution, and repositories separated from provisioners. This report also records a concrete authorization defect found during the review: suspended accounts were still accepted by password, OAuth, API-token, and existing-session paths. The immediate repair rejects non-active identities at authentication and authorization boundaries; the structural work remains a staged migration rather than a completed rewrite.',
  sections: [
    {
      id: 'tr-005-current-shape', heading: '1. Current Shape and Constraints',
      subsections: [
        { title: 'What is already separated', paragraphs: [
          'The REST surface is organized into blueprints under web/api, while domain modules such as groups, deploys, users, billing_store, and agent_runs own distinct responsibilities. State-file writes use locks and atomic replacement. These are useful seams: the problem is not an absence of modules, but that module import, process startup, request execution, and infrastructure mutation are still tied together.',
          'The platform is intentionally operated by a small team. A rewrite into many independently deployed services would add network, deployment, and observability costs without proving a benefit. The target is therefore a modular runtime with explicit process boundaries, not microservices for their own sake.'
        ]},
        { title: 'Observed coupling', paragraphs: [
          'web/app.py imports operational modules for side effects and starts guards during application construction. Terminal registries and recovery services are also assembled there. Consequently, importing a handler can initialize unrelated runtime state, and a web worker cannot be started without implicitly becoming a background-worker host.',
          'Long operations remain on request threads: deployment health polling, synchronous kubectl calls, webhook scripts, and language-model tool execution. A bare daemon thread in the webhook path acknowledges work without persistence, so restarting the service can lose an accepted deployment.'
        ]}
      ]
    },
    {
      id: 'tr-005-lifecycle', heading: '2. Application Factory and Worker Lifecycle',
      subsections: [
        { title: 'Explicit assembly', paragraphs: [
          'Move Flask, Socket.IO, error-handler, and blueprint registration into an application factory. The WSGI entry point should construct the web application and nothing else. Guards, sampling loops, terminal recovery, and goal resumption should expose start and stop hooks invoked by a lifecycle manager or separate systemd units.',
          'Each background loop needs one elected owner. Multi-worker deployment must not silently start duplicate reconcilers. Where a loop is safe to run in every worker it still needs a bounded interval and shutdown event; where it mutates shared infrastructure it should have a single leader or run in its own process.'
        ]},
        { title: 'Migration without a flag day', paragraphs: [
          'Introduce the factory behind the existing app entry point, then move one loop at a time while preserving its public behavior. Verify import purity, graceful shutdown, and duplicate-start prevention with focused tests before moving the next loop. This yields testability and safer reloads before any route logic changes.'
        ]}
      ]
    },
    {
      id: 'tr-005-jobs', heading: '3. Durable Jobs and Backpressure',
      subsections: [
        { title: 'Acknowledge after durable acceptance', paragraphs: [
          'A webhook should return success only after the deployment request has been recorded in a durable job store. A worker claims the job with a lease, executes it, publishes progress, and records success, failure, or retryability. Restart recovery scans expired leases instead of relying on an in-memory thread.',
          'The first candidates are webhook deployment, Agent runs, and long infrastructure commands. The job contract should include an idempotency key, owner, timeout, cancellation state, attempt number, and structured error. A bounded queue applies backpressure rather than evicting the oldest active task.'
        ]},
        { title: 'Uniform command execution', paragraphs: [
          'Wrap kubectl and other subprocesses in a command runner that enforces timeouts, captures exit status, and emits structured diagnostics. Request handlers create jobs; workers perform side effects. This separates HTTP availability from infrastructure latency and makes cancellation and retry policy testable.'
        ]}
      ]
    },
    {
      id: 'tr-005-state', heading: '4. Repositories, Provisioners, and State Transitions',
      subsections: [
        { title: 'Separate desired state from actuation', paragraphs: [
          'A Pod repository should load and atomically update group records. A provisioner should render manifests, invoke Kubernetes, rewrite frpc and nginx configuration, and compensate on failure. API handlers depend on those interfaces rather than directly combining file reads with external writes.',
          'Model lifecycle explicitly as desired, provisioning, ready, and failed. Persist the last operation and reconciliation marker so a partially completed external change can be resumed or repaired. Regeneration remains possible from the authoritative record, but regeneration must not erase an operation that is still in flight.'
        ]},
        { title: 'Fail closed on state access', paragraphs: [
          'A timed-out state lock must not degrade into an unlocked read-modify-write. Return a retryable conflict and keep the original state intact. Likewise, malformed state should raise a diagnosable error rather than look like an empty database. These are correctness boundaries, not merely logging improvements.'
        ]}
      ]
    },
    {
      id: 'tr-005-auth', heading: '5. Authorization Correctness Before Structural Work',
      subsections: [
        { title: 'Suspended identities must lose every credential path', paragraphs: [
          'The review found that account suspension wrote status but password authentication, OAuth login, token verification, session resolution, and authorization did not consistently enforce it. The repair selects status during password authentication, filters token verification by active status, and applies a shared active-identity predicate to session resolution and permission checks. OAuth callbacks refuse to establish a session for a suspended account.',
          'This change does not revoke the underlying token secret; it makes the authorization decision depend on current account state on every authenticated request. That distinction is important: restoring an account restores access to its existing credentials unless tokens are separately rotated or revoked.'
        ]},
        { title: 'Verification and remaining work', paragraphs: [
          'Focused tests cover suspended sessions and bearer tokens, while the broader unittest suite establishes a regression baseline. Before the change, 873 tests ran with 2 failures, 21 errors, and 3 skips. After adding the authorization regression test, 874 ran with 1 failure, the same 21 errors, and 3 skips; one pre-existing terminal-policy failure also passed in the later run, indicating test-order or environment sensitivity. The remaining failures are concentrated in group-move, quarantine, runtime database, and terminal tests and were not isolated by this patch.',
          'The complete lifecycle, durable-job, and repository migration is future work. This report is an engineering review and migration rationale, not evidence that the refactor has been completed.'
        ]}
      ]
    }
  ]
}

export const tr005Zh: Report = {
  ...tr005,
  label: 'TR-005 / 架構',
  title: '單管理員平臺的執行期邊界',
  subtitle: '在成長中的 Flask 控制平面分離請求處理、持久任務與基礎設施副作用',
  tags: ['架構', '應用工廠', '持久任務', '倉儲模式', '認證'],
  abstract: 'YatTerra 已將 REST 資源拆成 Blueprint，但執行期仍是單一進程：啟動背景迴圈、同步呼叫基礎設施，並以 JSON 檔案作為權威狀態。本次審閱指出三項應在功能繼續擴張前明確的邊界：應用装配與 worker 生命週期、持久任務執行，以及倉儲與基礎設施供給的分離。審閱同時發現具體權限缺陷：停用帳號仍可透過密碼、OAuth、API Token 與既有會話取得身份。立即修復在認證與授權邊界拒絕非 active 身份；結構重組仍是分階段遷移，而非已完成的重寫。',
  sections: [
    {
      id: 'tr-005-current-shape', heading: '1. 現況與限制',
      subsections: [
        { title: '已經存在的分離', paragraphs: [
          'REST 介面已按 web/api 下的 Blueprint 拆分，groups、deploys、users、billing_store、agent_runs 等領域模組各有職責；狀態檔寫入使用鎖與原子替換。這些都是可用的接縫。問題不在缺少模組，而在模組匯入、進程啟動、請求執行與基礎設施變更仍綁在一起。',
          '平臺刻意由小團隊運維。直接改寫成大量獨立服務會增加網路、部署與可觀測性成本，卻未證明收益。因此目標是邊界清楚的模組化執行期，而不是為拆而拆的微服務。'
        ]},
        { title: '觀察到的耦合', paragraphs: [
          'web/app.py 為副作用而匯入運維模組，並在應用建構階段啟動守衛；終端機登錄檔與恢復服務也在同處装配。因此匯入 handler 可能初始化無關執行期狀態，web worker 也無法避免兼任背景 worker。',
          '部署健康輪詢、同步 kubectl、webhook 腳本與模型工具執行仍占住請求執行緒。webhook 以裸 daemon 執行緒確認工作卻不持久化，重啟服務可能遺失已接受的部署。'
        ]}
      ]
    },
    {
      id: 'tr-005-lifecycle', heading: '2. 應用工廠與 Worker 生命週期',
      subsections: [
        { title: '明確装配', paragraphs: [
          '將 Flask、Socket.IO、錯誤處理與 Blueprint 註冊移入 application factory；WSGI 入口只建構 web 應用。守衛、取樣迴圈、終端恢復與目標恢復應提供 start/stop，由生命週期管理器或獨立 systemd 單元呼叫。',
          '每條背景迴圈都需明確唯一擁有者。多 worker 不得默默啟動重複 reconciler。可安全並行的迴圈仍需有限間隔與關閉事件；會修改共享基礎設施的迴圈則應單一 leader 或獨立進程。'
        ]},
        { title: '漸進遷移', paragraphs: [
          '先保留現有 app 入口，在背後引入 factory，再一次遷移一條迴圈並維持既有行為。每次遷移都驗證匯入純度、優雅關閉與重複啟動防護，再處理下一條。如此先取得可測試性與更安全的重載，無需一次改寫所有路由。'
        ]}
      ]
    },
    {
      id: 'tr-005-jobs', heading: '3. 持久任務與背壓',
      subsections: [
        { title: '持久接受後才確認', paragraphs: [
          'webhook 只有在部署請求已寫入持久 job store 後才回成功。worker 以 lease 認領任務，執行、發布進度並記錄成功、失敗或可重試狀態；重啟時掃描過期 lease，而不是依賴記憶體執行緒。',
          '首批候選為 webhook 部署、Agent run 與長時間基礎設施命令。任務契約應包含幂等鍵、擁有者、逾時、取消狀態、嘗試次數與結構化錯誤。有界佇列以背壓拒絕過載，而非淘汰最舊的活躍任務。'
        ]},
        { title: '統一命令執行', paragraphs: [
          '以 command runner 包裝 kubectl 與其他子進程，強制逾時、擷取退出碼並輸出結構化診斷。請求 handler 建立任務，worker 執行副作用，藉此把 HTTP 可用性與基礎設施延遲分開。'
        ]}
      ]
    },
    {
      id: 'tr-005-state', heading: '4. 倉儲、供給與狀態轉換',
      subsections: [
        { title: '分離期望狀態與執行', paragraphs: [
          'Pod repository 負責載入與原子更新群組記錄；provisioner 負責 render manifest、呼叫 Kubernetes、改寫 frpc 與 nginx 並在失敗時補償。API handler 不應再把檔案讀寫與外部寫入綁在同一條呼叫鏈。',
          '生命週期明確建模為 desired、provisioning、ready、failed，持久保存最後操作與協調標記，讓部分完成的外部變更可以續作或修復。記錄仍可重新生成，但生成過程不得抹除仍在進行的操作。'
        ]},
        { title: '狀態存取失敗即關閉', paragraphs: [
          '狀態鎖逾時後不得降級成無鎖讀取—修改—寫入；應回可重試衝突並保留原狀態。JSON 損毀也應產生可診斷錯誤，而不是看似空資料庫。這些是正確性邊界，不只是日誌改善。'
        ]}
      ]
    },
    {
      id: 'tr-005-auth', heading: '5. 結構工作之前的授權正確性',
      subsections: [
        { title: '停用身份必須失去所有憑據路徑', paragraphs: [
          '審閱發現停用操作會寫入 status，但密碼認證、OAuth 登入、Token 驗證、會話解析與授權並未一致執行該狀態。修復在密碼認證查詢 status、Token 驗證過濾 active 狀態，並以共用謂詞檢查會話身份與權限；OAuth callback 拒絕為停用帳號建立會話。',
          '此修復不刪除 Token secret，而是讓每次已認證請求都依當前帳號狀態重新決策。因此恢復帳號也會恢復既有憑據的存取，除非另外輪換或撤銷 Token。'
        ]},
        { title: '驗證與剩餘工作', paragraphs: [
          '專注測試涵蓋停用會話與 Bearer Token；完整 unittest 套件建立迴歸基線。修改前 873 項測試中有 2 failures、21 errors、3 skips；加入授權迴歸測試後，874 項為 1 failure、相同 21 errors、3 skips。一項既有終端政策失敗在後次執行通過，顯示測試順序或環境敏感性。其餘失敗集中於群組遷移、檢疫、執行期資料庫與終端測試，本補丁未將其隔離歸因。',
          '完整生命週期、持久任務與倉儲遷移仍是未來工作。本報告是工程審閱與遷移理由，不代表重組已經完成。'
        ]}
      ]
    }
  ]
}
