import { lazy, Suspense, useCallback, useEffect, useRef } from 'react'
import { Routes, Route, Outlet, useNavigate, useLocation, Navigate, useSearchParams } from 'react-router'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import AuthLayout from './routes/_auth.layout'
import MainLayout from './routes/_layout'
import { api, ApiError, getCsrfToken } from './api/client'
import { useAuthStore } from './stores/auth'
import { useAuth } from './hooks/useAuth'
import { Link } from 'react-router'
import { Skeleton } from './components/ui/Skeleton'
import { setAppBadge, clearAppBadge } from './lib/badge'
import { UX_INVENTORY } from './ux/inventory'

// ── Lazy-loaded pages (code splitting) ──
const Login = lazy(() => import('./routes/login'))
const Landing = lazy(() => import('./routes/landing'))
const Reports = lazy(() => import('./routes/reports'))
const Dashboard = lazy(() => import('./routes/index'))
const PodList = lazy(() => import('./routes/pods/index'))
const PodDetail = lazy(() => import('./routes/pods/$name'))
const PodIdePage = lazy(() => import('./routes/pods/ide'))
const IdeLandingPage = lazy(() => import('./routes/ide'))
const HostPage = lazy(() => import('./routes/infra/host'))
const StoragePage = lazy(() => import('./routes/infra/storage'))
const DatabasesPage = lazy(() => import('./routes/infra/databases'))
const ProxyPage = lazy(() => import('./routes/infra/proxy'))
const HarnessPage = lazy(() => import('./routes/dev/harness'))
const McpPage = lazy(() => import('./routes/dev/mcp'))
const DevLlm = lazy(() => import('./routes/dev/llm'))
const InfraOverview = lazy(() => import('./routes/infra/index'))
const DevOverview = lazy(() => import('./routes/dev/index'))
const OpsOverview = lazy(() => import('./routes/ops/index'))
const GpuPage = lazy(() => import('./routes/infra/gpu'))
const AuditPage = lazy(() => import('./routes/ops/audit'))
const BillingPage = lazy(() => import('./routes/ops/billing'))
const BillingUserPage = lazy(() => import('./routes/billing'))
const PricingPage = lazy(() => import('./routes/ops/pricing'))
const ApprovalsPage = lazy(() => import('./routes/ops/approvals'))
const SharedPage = lazy(() => import('./routes/ops/shared'))
const ScanPage = lazy(() => import('./routes/ops/scan'))
const UsersPage = lazy(() => import('./routes/users'))
const ProfilePage = lazy(() => import('./routes/profile'))
const DocsPage = lazy(() => import('./routes/docs'))
const ThreatMapPage = lazy(() => import('./routes/threat-map'))
const NotFound = lazy(() => import('./routes/not-found'))

// ── Global AI components (eager-loaded for instant availability) ──
import { AiContextMenu } from './components/domain/AiContextMenu'

/** Page loading fallback. */
function PageLoader() {
  return <Skeleton height={300} />
}

/**
 * Single auth guard at layout level.
 * - Hydrates from sessionStorage for instant render
 * - Validates with /auth/me in background (non-blocking)
 * - Only redirects to /login if server says not logged in
 */
function AuthGuard({ children }: { children: React.ReactNode }) {
  const navigate = useNavigate()
  const location = useLocation()
  const { isLoggedIn, login, logout } = useAuthStore()

  const { data, error, isError, refetch } = useQuery({
    queryKey: ['auth-check'],
    queryFn: () => api.get<{ is_logged_in: boolean; user: string; user_id?: string | null; username?: string | null; display_name?: string | null; avatar_url?: string | null; display_source?: string | null; role: string; perms: string[] }>('/auth/me'),
    staleTime: 300_000,       // 5 min — don't re-check on every navigation
    refetchInterval: 120_000, // PWA 长驻后台也要能发现 session 失效
    refetchOnWindowFocus: false,
    refetchOnReconnect: true,  // only re-check on network reconnect
    retry: 1,                  // one retry absorbs a transient blip
    retryDelay: 800,
  })

  // Guards against a re-check loop when the server keeps saying "not logged in".
  const recheckRef = useRef(false)
  const queryClient = useQueryClient()
  const leaveForLogin = useCallback(() => {
    logout()
    clearAppBadge()
    // 清缓存防止假登录态复活(同 handleLogout)
    queryClient.clear()
    if (location.pathname !== '/login') navigate('/login', { replace: true })
  }, [logout, navigate, location.pathname, queryClient])

  // Badge: poll for Pods that are currently down
  const { data: badgeData } = useQuery({
    queryKey: ['badge-status'],
    queryFn: async () => {
      try {
        const pods = await api.get<{ pods: any[] }>('/pods?per_page=200').catch(() => ({ pods: [] }))
        return (pods.pods ?? []).filter((p: any) => ['Failed', 'CrashLoopBackOff', 'Error'].includes(p.status)).length
      } catch { return 0 }
    },
    staleTime: 60_000,          // 1 min
    refetchInterval: 120_000,   // poll every 2 min
    enabled: isLoggedIn,        // only when logged in
  })

  useEffect(() => {
    if (!isLoggedIn) { clearAppBadge(); return }
    const count = badgeData ?? 0
    setAppBadge(count)
  }, [badgeData, isLoggedIn])

  useEffect(() => {
    if (!data) return
    const syncFrom = (d: NonNullable<typeof data>) =>
      login(d.user, d.role || 'user', d.perms || [], { userId: d.user_id, username: d.username, displayName: d.display_name, avatarUrl: d.avatar_url, displaySource: d.display_source })

    if (data.is_logged_in) {
      // Always sync — cached localStorage perms may be stale (e.g. role
      // changed server-side); otherwise revoked perms keep rendering pages
      // that then 403 on every API call.
      recheckRef.current = false
      syncFrom(data)
      return
    }

    // Not logged in. Never destroy the cached login on a single answer: the
    // app is reachable through several public entries with independent
    // session cookies, and a response can race a cookie that was just
    // re-issued. Ask once more before believing it.
    if (!isLoggedIn) {
      leaveForLogin()
      return
    }
    // Already re-asked once and still negative (recheckRef stays set until a
    // successful login) — accept it instead of looping.
    if (recheckRef.current) {
      leaveForLogin()
      return
    }
    recheckRef.current = true
    refetch().then((r) => {
      // refetch() resolves even on failure — only a successful answer counts.
      if (r.status !== 'success') { recheckRef.current = false; return }
      const fresh = r.data
      if (fresh?.is_logged_in) syncFrom(fresh)
      else leaveForLogin()
    }).catch(() => {
      // Network problem, not a verdict — keep the cached login.
      recheckRef.current = false
    })
  }, [data, isLoggedIn, login, refetch, leaveForLogin])

  useEffect(() => {
    // Only a hard 401 while we hold no cached login sends us to /login. Any
    // other error (offline, 5xx, timeout) leaves the cached login alone.
    if (error instanceof ApiError && error.status === 401
        && !isLoggedIn && location.pathname !== '/login') {
      leaveForLogin()
    }
  }, [error, isLoggedIn, leaveForLogin, location.pathname])

  // 任意业务接口返回 401 → 立即复查 session。data-effect 里的双查逻辑
  // (再问一次才信)会处理多入口 cookie 竞态,确认失效才 logout+跳登录页。
  // 5s 防抖:并发请求同时 401 只触发一次复查;已登出后不再复查。
  useEffect(() => {
    let lastCheck = 0
    const onUnauthorized = () => {
      if (!useAuthStore.getState().isLoggedIn) return
      const now = Date.now()
      if (now - lastCheck < 5_000) return
      lastCheck = now
      refetch()
    }
    window.addEventListener('api:unauthorized', onUnauthorized)
    return () => window.removeEventListener('api:unauthorized', onUnauthorized)
  }, [refetch])

  // If we have cached auth, render immediately (no "Checking auth…" screen)
  // If no cached auth and query hasn't returned yet, show minimal loader
  if (!isLoggedIn && !data && !isError) {
    return <div className="flex items-center justify-center h-[60vh]"><Skeleton height={32} width={120} /></div>
  }

  return <>{children}</>
}

/** Simple 403 page shown when a route's required permission is missing. */
function Forbidden() {
  return (
    <div data-onboarding-unavailable className="flex flex-col items-center justify-center h-[60vh] gap-3 text-center px-4">
      <div className="text-5xl font-bold text-muted">403</div>
      <div className="text-lg font-semibold">无权访问</div>
      <p className="text-sm text-muted">你没有访问此页面的权限，请联系管理员开通。</p>
      <Link
        to="/"
        className="mt-2 px-4 py-2 rounded-lg bg-accent text-white text-sm font-medium hover:opacity-90 transition-opacity"
      >
        返回首页
      </Link>
    </div>
  )
}

/**
 * Route guard: renders children only if the user has one of the required
 * permissions (super's "*" passes everything); otherwise shows a 403 page.
 * Pass no perms to allow all logged-in users.
 */
function RequirePerm({ perms, children }: { perms?: string[]; children: React.ReactNode }) {
  const { hasAnyPerm } = useAuth()
  if (perms && perms.length > 0 && !hasAnyPerm(perms)) return <Forbidden />
  return <>{children}</>
}

// ── 合并页面的旧路由 redirect(通知深链不砸:原 query 只增不减)──

/** /ops/orders → /ops/pricing?tab=orders(原 query 透传合并)。 */
function OrdersRedirect() {
  const [params] = useSearchParams()
  const merged = new URLSearchParams(params)
  merged.set('tab', 'orders')
  const qs = merged.toString()
  return <Navigate to={`/ops/pricing${qs ? `?${qs}` : ''}`} replace />
}

/** /infra/fleet → /infra/host?tab=fleet(原 query 含 machine= 透传)。 */
function FleetRedirect() {
  const [params] = useSearchParams()
  const merged = new URLSearchParams(params)
  merged.set('tab', 'fleet')
  const qs = merged.toString()
  return <Navigate to={`/infra/host${qs ? `?${qs}` : ''}`} replace />
}

/** /billing/overview → /billing(原 query 透传,如 ?group=)。 */
function BillingOverviewRedirect() {
  const [params] = useSearchParams()
  const qs = params.toString()
  return <Navigate to={`/billing${qs ? `?${qs}` : ''}`} replace />
}

export default function App() {
  // Hydrate auth from sessionStorage on first render
  const hydrate = useAuthStore((s) => s.hydrate)
  useEffect(() => { hydrate() }, [hydrate])

  // Prefetch CSRF token in parallel (don't wait for first mutation)
  useEffect(() => { getCsrfToken().catch(() => {}) }, [])

  return (
    <Suspense fallback={<PageLoader />}>
      <span hidden data-ux-shipped={UX_INVENTORY.length} />
      <Routes>
        {/* Auth routes (no sidebar) */}
        <Route element={<AuthLayout />}>
          <Route path="/" element={<Landing />} />
          <Route path="/login" element={<Login />} />
          <Route path="/reports" element={<Reports />} />
        </Route>

        {/* Main app routes — single AuthGuard at layout level */}
        <Route element={<MainLayout />}>
          <Route element={<AuthGuard><Suspense fallback={<PageLoader />}><Outlet /></Suspense></AuthGuard>}>
            <Route path="/console" element={<RequirePerm perms={['group.view']}><Dashboard /></RequirePerm>} />
            <Route path="/pods" element={<RequirePerm perms={['group.view']}><PodList /></RequirePerm>} />
            <Route path="/pods/:name" element={<RequirePerm perms={['group.view']}><PodDetail /></RequirePerm>} />
            <Route path="/pods/:name/ide" element={<RequirePerm perms={['group.view']}><PodIdePage /></RequirePerm>} />
            <Route path="/ide" element={<RequirePerm perms={['group.view']}><IdeLandingPage /></RequirePerm>} />
            <Route path="/infra" element={<RequirePerm perms={['infra.host.view', 'infra.storage', 'infra.db', 'infra.scheduler', 'infra.proxy']}><InfraOverview /></RequirePerm>} />
            <Route path="/infra/host" element={<RequirePerm perms={['infra.host.view']}><HostPage /></RequirePerm>} />
            <Route path="/infra/gpu" element={<RequirePerm perms={['infra.host.view']}><GpuPage /></RequirePerm>} />
            <Route path="/infra/fleet" element={<RequirePerm perms={['infra.host.view']}><FleetRedirect /></RequirePerm>} />
            <Route path="/infra/storage" element={<RequirePerm perms={['infra.storage']}><StoragePage /></RequirePerm>} />
            <Route path="/infra/databases" element={<RequirePerm perms={['infra.db']}><DatabasesPage /></RequirePerm>} />
            <Route path="/infra/proxy" element={<RequirePerm perms={['infra.proxy']}><ProxyPage /></RequirePerm>} />
            <Route path="/dev" element={<RequirePerm perms={['dev.harness', 'dev.mcp', 'dev.agent', 'dev.llm']}><DevOverview /></RequirePerm>} />
            <Route path="/dev/harness" element={<RequirePerm perms={['dev.harness']}><HarnessPage /></RequirePerm>} />
            <Route path="/dev/mcp" element={<RequirePerm perms={['dev.mcp']}><McpPage /></RequirePerm>} />
            <Route path="/dev/llm" element={<RequirePerm perms={['dev.llm']}><DevLlm /></RequirePerm>} />
            <Route path="/ops" element={<RequirePerm perms={['ops.audit', 'ops.shared.read', 'ops.shared.write']}><OpsOverview /></RequirePerm>} />
            <Route path="/ops/audit" element={<RequirePerm perms={['ops.audit']}><AuditPage /></RequirePerm>} />
            <Route path="/ops/billing" element={<RequirePerm perms={['ops.audit']}><BillingPage /></RequirePerm>} />
            <Route path="/ops/pricing" element={<RequirePerm perms={['billing.price', 'billing.account']}><PricingPage /></RequirePerm>} />
            <Route path="/ops/orders" element={<RequirePerm perms={['billing.price', 'billing.account']}><OrdersRedirect /></RequirePerm>} />
            <Route path="/billing" element={<RequirePerm perms={['billing.pay']}><BillingUserPage /></RequirePerm>} />
            <Route path="/billing/overview" element={<RequirePerm perms={['billing.pay', 'billing.price', 'billing.account']}><BillingOverviewRedirect /></RequirePerm>} />
            <Route path="/ops/approvals" element={<RequirePerm perms={['admin.users']}><ApprovalsPage /></RequirePerm>} />
            <Route path="/ops/shared" element={<RequirePerm perms={['ops.shared.read', 'ops.shared.write']}><SharedPage /></RequirePerm>} />
            <Route path="/ops/scan" element={<RequirePerm perms={['ops.scan.read']}><ScanPage /></RequirePerm>} />
            <Route path="/users" element={<RequirePerm perms={['admin.users']}><UsersPage /></RequirePerm>} />
            <Route path="/profile" element={<ProfilePage />} />
            <Route path="/docs" element={<DocsPage />} />
            <Route path="/threat-map" element={<RequirePerm perms={['ops.threat']}><ThreatMapPage /></RequirePerm>} />
            <Route path="*" element={<NotFound />} />
          </Route>
        </Route>
      </Routes>

      {/* Global AI context menu — right-click on selected text */}
      <AiContextMenu />
    </Suspense>
  )
}


