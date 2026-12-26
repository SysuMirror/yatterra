import type { Report } from './reports.data'

// TR-005 records a partially landed refactor.  Landed: the role-separated
// runtime, the role-gated centralized start of background loops, and the
// scheduler singleton lease.  Built but library-only: the control-DB, job-queue
// and outbox base, which no request path uses, with run_worker.py still a
// skeleton.  Remaining: the JSON-to-PostgreSQL state switch, job
// producer/consumer wiring, and a worker that executes jobs.
// Keep claims tied to inspected paths; update status when further work lands.
export const tr005: Report = {
  id: 'tr-005',
  label: 'TR-005 / ARCHITECTURE',
  title: 'Lifecycle Boundaries for a Single-Administrator Platform',
  subtitle: 'Making lifecycle boundaries explicit and cutting off suspended accounts everywhere',
  tier: 'note',
  date: '2026-12',
  tags: ['architecture', 'application factory', 'durable jobs', 'repository pattern', 'authentication'],
  abstract: 'A control plane grew by hand: modules imported for side effects, background loops started on import, and JSON files holding the truth. One administrator runs it, with no SRE or SecOps team. We make three boundaries explicit — assembly apart from worker lifecycle, jobs that survive a restart, state apart from the code that provisions it — and we revoke a suspended account on every path at once. We chose a modular runtime over microservices, accepting some duplicated coordination to avoid extra network and deployment cost.',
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
        ]},
        { title: 'What has landed', paragraphs: [
          'This boundary has since landed, in a form closer to role-separated entry points than to a thread-starting factory. A single dependency-free policy module declares the process roles—api, realtime, worker, scheduler, and a legacy single-process mode—and enables background threads for the legacy and scheduler roles only. Background loops no longer start on module import; one centralized entry point starts them, gated by the role, so an api or realtime worker can no longer become an implicit background-worker host. The elected-owner requirement is met by the scheduler role through an explicit PostgreSQL singleton lease: the lease is judged by database now(), claimed by an insert-or-conflict write, fenced by owner and token, and a process that loses it exits hard so systemd restarts a clean standby.'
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
        ]},
        { title: 'Landed base and remaining wiring', paragraphs: [
          'The durable substrate for this section has been built, but it is not yet wired into any request path. A PostgreSQL control database with idempotent migrations, a leased job queue, and an outbox exist, with tenant-scoped claims and token fencing, and a cross-process advisory-lock helper serializes the loops that predate the queue. The job queue is referenced only by the outbox and by tests; no handler enqueues a job, and the worker role is a skeleton that idles until a job runner is provided. The webhook therefore still acknowledges on an in-memory thread rather than after durable acceptance, so the rule stated above—acknowledge only after durable acceptance—describes the target, not the running system.'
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
          'The report remains an engineering review and migration rationale, not evidence that the whole refactor is complete, but its status is now a split rather than all future work. Landed: the role-separated runtime, the role-gated centralized start of background loops, and the scheduler singleton lease. Landed but library-only: the control-database, job-queue, and outbox base, which no request path uses, and a worker entry point that is still a skeleton. Remaining: switching authoritative state from JSON files to PostgreSQL—no state-backend switch exists anywhere in the code; wiring producers and consumers onto the job queue so a webhook can acknowledge only after durable acceptance; and a worker that actually executes jobs rather than idling.'
        ]}
      ]
    }
  ]
}

export const tr005Zh: Report = {
  ...tr005,
  label: 'TR-005 / 架構',
  title: '單管理員平臺的執行期邊界',
  subtitle: '明確劃出生命週期邊界，並在所有路徑擋下停用帳號',
  tier: 'note',
  tags: ['架構', '應用工廠', '持久任務', '倉儲模式', '認證'],
  abstract: '一個控制平面是手工長出來的：模組為了副作用而被匯入、背景迴圈在匯入時就啟動、JSON 檔案被當成真相。它只由一位管理員運維，沒有這類系統平常需要的 SRE 或 SecOps 團隊。我們把三條邊界講明白——装配與 worker 生命週期分開、任務能撐過重啟、狀態與改動外部狀態的程式分開——並同時在所有路徑撤銷停用帳號。我們選擇模組化執行期而非微服務，接受一些重複的協調，換取更少的網路與部署成本。',
  sections: [
    {
      id: 'tr-005-current-shape', heading: '1. 現況與限制',
      subsections: [
        { title: '已經存在的分離', paragraphs: [
          '有些接縫其實已經可用。REST 介面已按 web/api 下的 Blueprint 拆分，groups、deploys、users、billing_store、agent_runs 等領域模組各有職責；狀態檔寫入則使用鎖與原子替換。真正的問題不在缺少模組，而在於模組匯入、進程啟動、請求執行與基礎設施變更仍綁在一起。',
          '這個平臺刻意由小團隊運維。若直接改寫成大量獨立服務，會增加網路、部署與可觀測性成本，卻未證明收益。因此目標是邊界清楚的模組化執行期，而不是為拆而拆的微服務。'
        ]},
        { title: '觀察到的耦合', paragraphs: [
          'web/app.py 為了副作用而匯入運維模組，並在建構應用時就啟動守衛；終端機登錄檔與恢復服務也在同一處装配。於是，匯入一個 handler 就可能初始化無關的執行期狀態，web worker 也無法避免兼任背景 worker。',
          '長時間操作仍占住請求執行緒：部署健康輪詢、同步 kubectl、webhook 腳本，以及模型工具執行。更麻煩的是，webhook 用裸 daemon 執行緒確認工作，卻不做持久化；這樣一來，重啟服務就可能遺失已接受的部署。'
        ]}
      ]
    },
    {
      id: 'tr-005-lifecycle', heading: '2. 應用工廠與 Worker 生命週期',
      subsections: [
        { title: '明確装配', paragraphs: [
          '把 Flask、Socket.IO、錯誤處理與 Blueprint 註冊移入 application factory；WSGI 入口則只負責建構 web 應用。至於守衛、取樣迴圈、終端恢復與目標恢復，都應提供 start/stop，交由生命週期管理器或獨立 systemd 單元呼叫。',
          '每條背景迴圈都需要一個明確的唯一擁有者。多 worker 部署時，不得默默啟動重複的 reconciler。若某條迴圈可安全地在每個 worker 執行，仍需有界間隔與關閉事件；但若它會修改共享基礎設施，就應由單一 leader 執行，或放進獨立進程。'
        ]},
        { title: '漸進遷移', paragraphs: [
          '先保留現有的 app 入口，在其背後引入 factory，再一次遷移一條迴圈，並維持既有行為。每遷移一條，就驗證其匯入純度、優雅關閉與重複啟動防護，通過後再處理下一條。這樣可在任何路由邏輯改動之前，先取得可測試性與更安全的重載。'
        ]},
        { title: '已經落地', paragraphs: [
          '這條邊界後來已經落地，形態更接近按角色分離的入口，而不是啟動執行緒的工廠。一個無相依的單一政策模組宣告各行程角色，包括 api、realtime、worker、scheduler，以及一個 legacy 的單行程模式；它僅為 legacy 與 scheduler 角色啟用背景執行緒。於是，背景迴圈不再於模組匯入時啟動。一個集中入口按角色門控來啟動它們，api 或 realtime worker 也就不再能悄悄兼任背景 worker。唯一擁有者的要求，則由 scheduler 角色以一條顯式的 PostgreSQL 單例租約滿足：租約以資料庫 now() 判租、以 insert-or-conflict 寫入搶佔、以 owner 與 token 圍欄；失去租約的行程會硬性退出，讓 systemd 重啟一個乾淨的備用行程。'
        ]}
      ]
    },
    {
      id: 'tr-005-jobs', heading: '3. 持久任務與背壓',
      subsections: [
        { title: '持久接受後才確認', paragraphs: [
          'webhook 只有在部署請求已寫入持久 job store 之後，才回應成功。接著由 worker 以 lease 認領任務：執行、發布進度，並記錄成功、失敗或可重試狀態。重啟時的恢復則掃描過期 lease，而不是依賴記憶體執行緒。',
          '首批候選是 webhook 部署、Agent run 與長時間的基礎設施命令。任務契約應包含冪等鍵、擁有者、逾時、取消狀態、嘗試次數與結構化錯誤。有界佇列以背壓拒絕過載，而不是淘汰最舊的活躍任務。'
        ]},
        { title: '統一命令執行', paragraphs: [
          '用 command runner 包裝 kubectl 與其他子進程，強制逾時、擷取退出碼，並輸出結構化診斷。請求 handler 負責建立任務，worker 則執行副作用；如此便能讓 HTTP 可用性與基礎設施延遲脫鉤。'
        ]},
        { title: '已落地的基座與尚未接線的部分', paragraphs: [
          '本節所需的持久基座已經建成，但尚未接入任何請求路徑。一個帶冪等遷移的 PostgreSQL 控制資料庫、一個帶租約的任務佇列，以及一個 outbox 都已存在，具備租戶範圍的認領與 token 圍欄；此外，一個跨進程的諮詢鎖輔助件序列化了早於佇列的那些迴圈。然而，任務佇列僅被 outbox 與測試引用：沒有任何 handler 入列任務，而 worker 角色只是一個空殼，在提供 job runner 之前只是空轉。因此，webhook 仍在記憶體執行緒上確認，而不是在持久接受之後。換言之，上述規則「僅在持久接受後才確認」描述的是目標，而非運行中的系統。'
        ]}
      ]
    },
    {
      id: 'tr-005-state', heading: '4. 倉儲、供給與狀態轉換',
      subsections: [
        { title: '分離期望狀態與執行', paragraphs: [
          '職責要分開：Pod repository 負責載入與原子更新群組記錄；provisioner 負責 render manifest、呼叫 Kubernetes、改寫 frpc 與 nginx，並在失敗時補償。至於 API handler，則應依賴這些介面，而不是把檔案讀寫與外部寫入綁在同一條呼叫鏈上。',
          '生命週期要明確建模為 desired、provisioning、ready、failed 四態，並持久保存最後操作與協調標記，讓部分完成的外部變更可以續作或修復。記錄仍可重新生成，但生成過程不得抹除仍在進行的操作。'
        ]},
        { title: '狀態存取失敗即關閉', paragraphs: [
          '狀態鎖逾時後，不得降級成無鎖的讀取—修改—寫入；應回傳可重試的衝突，並保留原狀態。同樣地，JSON 損毀時應產生可診斷的錯誤，而不是看起來像一個空資料庫。這些都是正確性邊界，不只是日誌改善。'
        ]}
      ]
    },
    {
      id: 'tr-005-auth', heading: '5. 結構工作之前的授權正確性',
      subsections: [
        { title: '停用身份必須失去所有憑據路徑', paragraphs: [
          '審閱發現，停用操作雖然會寫入 status，但密碼認證、OAuth 登入、Token 驗證、會話解析與授權，並未一致地執行這個狀態。修復因此多管齊下：密碼認證時查詢 status，Token 驗證時過濾 active 狀態，並以共用謂詞檢查會話身份與權限。OAuth callback 也拒絕為停用帳號建立會話。',
          '這項修復並不刪除 Token secret，而是讓每次已認證的請求都依當前帳號狀態重新決策。因此，恢復帳號也會連帶恢復既有憑據的存取；除非另外輪換或撤銷 Token。'
        ]},
        { title: '驗證與剩餘工作', paragraphs: [
          '專注測試涵蓋停用會話與 Bearer Token；完整的 unittest 套件則建立迴歸基線。修改前，873 項測試中有 2 failures、21 errors、3 skips；加入授權迴歸測試後，874 項為 1 failure、相同 21 errors、3 skips。其中一項既有終端政策失敗在後次執行中通過，顯示測試順序或環境的敏感性。其餘失敗集中於群組遷移、檢疫、執行期資料庫與終端測試，本補丁並未將其隔離歸因。',
          '本報告仍是工程審閱與遷移理由，不代表整體重組已經完成；但它的狀態如今是一份「已落地／剩餘」的二分，而不是全屬未來工作。已落地的有：角色分離的執行期、按角色門控的迴圈集中啟動，以及 scheduler 單例租約。已落地但僅為函式庫的有：控制資料庫、任務佇列與 outbox 基座，尚無任何請求路徑使用它們，且 worker 入口仍是空殼。剩餘的有三項：其一，把權威狀態由 JSON 檔切換到 PostgreSQL，而全倉程式碼中不存在任何狀態後端開關；其二，將生產者與消費者接上任務佇列，使 webhook 僅在持久接受後才回成功；其三，一個真正執行任務而非空轉的 worker。'
        ]}
      ]
    }
  ]
}
