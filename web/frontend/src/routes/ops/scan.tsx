import { useState } from 'react'
import { Link } from 'react-router'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  ShieldAlert, ShieldCheck, ScanSearch, RefreshCw, Swords, Search,
  Play, Pause, Plus, GitBranch, AlertTriangle, Radar,
  Activity, HardDrive, KeyRound,
} from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import AnchorNav from '@/components/layout/AnchorNav'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { MetricCard } from '@/components/domain/MetricCard'
import { SeverityCards } from '@/components/domain/SeverityCards'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Tabs } from '@/components/ui/Tabs'
import { Select } from '@/components/ui/Select'
import { Input } from '@/components/ui/Input'
import { EmptyState } from '@/components/ui/EmptyState'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'
import { formatDatetime, formatDuration } from '@/lib/format'

const SEV_LABEL: Record<string, string> = {
  critical: '严重', high: '高危', medium: '中危', low: '低危',
}
function sevVariant(sev?: string): 'bad' | 'warn' | 'accent' | 'muted' {
  switch ((sev || '').toLowerCase()) {
    case 'critical': return 'bad'
    case 'high': return 'warn'
    case 'medium': return 'accent'
    default: return 'muted'
  }
}
function sevHint(sev: string): string {
  return SEV_LABEL[sev] || sev
}
/** 把接口字段安全地当文本渲染：ARTEX 的 findings/status/name 偶尔是对象或数组，
 *  直接塞进 JSX 会触发 React #31（Objects are not valid as a React child）。 */
function asText(v: any, fallback = ''): string {
  if (v == null) return fallback
  if (typeof v === 'string') return v || fallback
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  if (Array.isArray(v)) return v.map((x) => asText(x)).filter(Boolean).join(', ')
  if (typeof v === 'object') return asText(v.name ?? v.label ?? v.title ?? v.message ?? v.status, fallback)
  return String(v)
}
/** ARTEX 的 findings 是 {critical,high,medium,low} 计数对象，求和得总数。 */
function countOf(v: any): number | null {
  if (v == null) return null
  if (typeof v === 'number') return v
  if (Array.isArray(v)) return v.length
  if (typeof v === 'object') {
    const vals = Object.values(v).filter((x) => typeof x === 'number') as number[]
    return vals.length ? vals.reduce((a, b) => a + b, 0) : null
  }
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}

// ── 静态巡检 ────────────────────────────────────────────────────────────────
function StaticPanel() {
  const qc = useQueryClient()
  const { role } = useAuth()
  const canRun = role === 'super'

  const [sev, setSev] = useState('')
  const [status, setStatus] = useState('open')
  const [check, setCheck] = useState('')
  const [scope, setScope] = useState('')
  const [category, setCategory] = useState('')
  const [source, setSource] = useState('')
  const [q, setQ] = useState('')
  const [advanced, setAdvanced] = useState(false)

  const { data: overview, isLoading } = useQuery<any>({
    queryKey: ['scan-overview'],
    queryFn: () => api.get('/security/overview'),
    staleTime: 10_000,
    refetchInterval: (data: any) => (data?.running ? 4000 : false),
  })

  const findingsKey = ['scan-findings', sev, status, check, scope, category, source, q]
  const { data: findings, isFetching } = useQuery<any>({
    queryKey: findingsKey,
    queryFn: () => {
      const p = new URLSearchParams({ limit: '200', confidence: 'rule' })
      if (sev) p.set('severity', sev)
      if (status) p.set('status', status)
      if (check) p.set('check', check)
      if (scope) p.set('scope', scope)
      if (category) p.set('category', category)
      if (source) p.set('source', source)
      if (q) p.set('q', q)
      return api.get(`/security/findings?${p.toString()}`)
    },
    staleTime: 5_000,
  })

  const runScan = useMutation({
    mutationFn: () => api.post('/security/scan', {}),
    onSuccess: () => {
      // 后端已改为后台线程跑，立即返回；稍后刷新总览与结果列表。
      qc.invalidateQueries({ queryKey: ['scan-overview'] })
      setTimeout(() => {
        qc.invalidateQueries({ queryKey: ['scan-overview'] })
        qc.invalidateQueries({ queryKey: ['scan-findings'] })
      }, 12_000)
    },
  })

  // 对单个 Pod 立即跑一次 podwatch 巡检（含 L2/L3 LLM 安全审查）。
  const reviewPod = useMutation({
    mutationFn: (pod: string) => api.post(`/pods/${encodeURIComponent(pod)}/profile/scan`, {}),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['scan-findings'] })
      qc.invalidateQueries({ queryKey: ['scan-overview'] })
    },
  })

  const setFindingStatus = useMutation({
    mutationFn: ({ fp, st }: { fp: string; st: string }) =>
      api.post(`/security/findings/${encodeURIComponent(fp)}/status`, { status: st }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['scan-findings'] }),
  })

  // 备忘折叠区（合规位置密钥 + 语境降级）：只在展开时才拉
  const [showSecretFiles, setShowSecretFiles] = useState(false)
  const { data: secretFiles, isFetching: secretFetching } = useQuery<any>({
    queryKey: ['scan-secret-files'],
    queryFn: () => api.get('/security/findings?confidence=memo&limit=150&status=open'),
    enabled: showSecretFiles,
    staleTime: 30_000,
  })

  const scan = overview?.scan || {}
  const bySev = scan.by_severity || {}
  const lastRun = scan.last_run
  const checkOptions = [
    { value: '', label: '全部规则' },
    ...((scan.by_check || []) as any[]).map((c) => ({ value: c.check_id, label: `${c.check_id} (${c.n})` })),
  ]
  const scopeRows: any[] = (scan.by_scope || []) as any[]
  const scopeOptions = [
    { value: '', label: '全部 Pod / 范围' },
    ...scopeRows.map((s) => ({
      value: s.scope,
      label: `${s.scope === 'platform' ? '平台' : s.scope === 'host' ? '主机' : s.scope} (${s.total})`,
    })),
  ]
  const categoryOptions = [
    { value: '', label: '全部类目' },
    ...((scan.by_category || []) as any[]).map((c) => ({ value: c.category, label: `${c.label || c.category} (${c.n})` })),
  ]
  const sourceOptions = [
    { value: '', label: '全部来源' },
    { value: 'static', label: '静态规则' },
    { value: 'llm', label: 'LLM 审查' },
  ]

  // 类目折叠: 严重/高危所在的类目默认展开,其余默认收起(只改初始展开态,不删数据)
  const findingItems: any[] = (findings?.items || []) as any[]
  const catGroups = new Map<string, any[]>()
  for (const f of findingItems) {
    const k = f.category || '未分类'
    if (!catGroups.has(k)) catGroups.set(k, [])
    catGroups.get(k)!.push(f)
  }
  const catHasBad = (rows: any[]) => rows.some((f) => f.severity === 'critical' || f.severity === 'high')

  return (
    <div className="space-y-5">
      <SeverityCards bySev={bySev} />

      <Card padding="none" className="scroll-mt-20" >
        <div id="static-filter" className="p-4 border-b border-line scroll-mt-20">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="relative">
              <Search size={15} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-muted" />
              <Input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="搜索文件 / 片段…"
                className="pl-8 w-56"
              />
            </div>
            <Select
              value={sev}
              onChange={setSev}
              options={[
                { value: '', label: '全部等级' },
                { value: 'critical', label: '严重' },
                { value: 'high', label: '高危' },
                { value: 'medium', label: '中危' },
                { value: 'low', label: '低危' },
              ]}
              className="w-32"
            />
            <Select
              value={status}
              onChange={setStatus}
              options={[
                { value: '', label: '全部状态' },
                { value: 'open', label: '待处理' },
                { value: 'ignored', label: '已忽略' },
                { value: 'resolved', label: '已解决' },
              ]}
              className="w-32"
            />
            <Select
              value={scope}
              onChange={(v) => { setScope(v); setCheck('') }}
              options={scopeOptions}
              className="w-52"
            />
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setAdvanced((a) => !a)}
              title="按规则 / 类目 / 来源细分"
            >
              {advanced ? '收起筛选' : '更多筛选'}
            </Button>
            <div className="ml-auto flex items-center gap-2">
              {overview?.running && (
                <span className="text-xs text-muted flex items-center gap-1">
                  <RefreshCw size={13} className="animate-spin" />巡检进行中…
                </span>
              )}
              {canRun && (
                <Button
                  onClick={() => runScan.mutate()}
                  loading={runScan.isPending || !!overview?.running}
                  disabled={!!overview?.running}
                  size="sm"
                >
                  <RefreshCw size={16} className="mr-1" />立即巡检
                </Button>
              )}
            </div>
          </div>
          {advanced && (
            <div className="flex items-center gap-2 flex-wrap mt-2 pt-2 border-t border-line/60">
              <Select
                value={check}
                onChange={setCheck}
                options={checkOptions}
                className="w-56"
              />
              <Select
                value={category}
                onChange={setCategory}
                options={categoryOptions}
                className="w-36"
              />
              <Select
                value={source}
                onChange={setSource}
                options={sourceOptions}
                className="w-32"
              />
              {scope && scope !== 'platform' && scope !== 'host' && (
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={!canRun || reviewPod.isPending}
                  onClick={() => reviewPod.mutate(scope)}
                  title="对该 Pod 立即跑一次 podwatch 巡检（含 LLM 安全审查）"
                >
                  <ShieldAlert size={14} className="mr-1" />LLM 复核该 Pod
                </Button>
              )}
            </div>
          )}
          <div className="mt-2 text-xs text-muted flex items-center gap-2 flex-wrap">
            {lastRun ? (
              <>
                上次 {formatDatetime(lastRun.ts)} · 共 {lastRun.n_total} 项（新增 {lastRun.n_new}）
                {lastRun.duration_s != null && <> · {formatDuration(lastRun.duration_s)}</>}
                {lastRun.error && <span className="text-bad"> · {lastRun.error}</span>}
              </>
            ) : (
              <>{isLoading ? '加载中…' : '暂无巡检记录'}</>
            )}
            <span className="ml-auto tnum">
              {findings?.total ?? 0} 项{isFetching ? ' · 加载中' : ''}
            </span>
          </div>
          {runScan.isError && (
            <div className="mt-1 text-xs text-bad">
              巡检失败：{(runScan.error as any)?.message || '未知错误'}
            </div>
          )}
        </div>
      </Card>

      {/* ── 明细: 按类目折叠(仅 严重/高危 所在类目默认展开,其余收起;纯折叠不删数据) ── */}
      <div id="static-findings" className="scroll-mt-20 space-y-6">
        {(findings?.items || []).length === 0 ? (
          <div className="p-6">
            <EmptyState
              icon={<ShieldCheck size={32} />}
              title="没有匹配的巡检结果"
              description="当前过滤条件下没有发现明文密钥或危险代码。"
            />
          </div>
        ) : (
          <div className="flex flex-col gap-6">
            {[...catGroups.entries()].map(([cat, rows]) => (
              <SectionHeader
                key={cat}
                title={cat}
                meta={`${rows.length} 条`}
                collapsible
                defaultOpen={catHasBad(rows)}
              >
                <div className="divide-y divide-line">
                  {rows.map((f) => (
              <div key={f.fingerprint} className="p-3 flex flex-col gap-1">
                <div className="flex items-center gap-2 min-w-0 flex-wrap">
                  <Badge variant={sevVariant(f.severity)}>{sevHint(f.severity)}</Badge>
                  <span className="font-medium text-ink truncate">{f.title}</span>
                  <span className="text-xs text-muted font-mono truncate min-w-0">
                    {f.file}{f.line ? `:${f.line}` : ''}
                  </span>
                  <div className="ml-auto flex items-center gap-2 shrink-0">
                    {f.status !== 'resolved' && (
                      <Button
                        variant="ghost"
                        size="sm"
                        disabled={!canRun}
                        onClick={() => setFindingStatus.mutate({ fp: f.fingerprint, st: 'resolved' })}
                      >
                        已解决
                      </Button>
                    )}
                    {f.status !== 'ignored' && (
                      <Button
                        variant="ghost"
                        size="sm"
                        disabled={!canRun}
                        onClick={() => setFindingStatus.mutate({ fp: f.fingerprint, st: 'ignored' })}
                      >
                        忽略
                      </Button>
                    )}
                    {f.status !== 'open' && (
                      <Badge variant="muted">{f.status === 'resolved' ? '已解决' : '已忽略'}</Badge>
                    )}
                  </div>
                </div>
                {(f.snippet || f.detail || f.category || f.source === 'llm' || (f.scope && f.scope !== 'platform')) && (
                  <details className="group">
                    <summary className="text-xs text-muted cursor-pointer list-none inline-flex items-center gap-1 min-h-[44px]">
                      详情
                    </summary>
                    <div className="pb-1 space-y-1.5">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="text-xs text-muted font-mono">{f.check_id}</span>
                        {f.scope && f.scope !== 'platform' && (
                          <button
                            type="button"
                            className="text-xs text-muted hover:text-ink underline decoration-dotted"
                            onClick={() => setScope(f.scope)}
                          >
                            {f.scope === 'host' ? '主机' : f.scope}
                          </button>
                        )}
                        {f.category && <Badge variant="muted">{f.category}</Badge>}
                        {f.source === 'llm' && <Badge variant="accent">LLM 审查</Badge>}
                      </div>
                      {f.snippet && (
                        <pre className="text-xs bg-surface-2 rounded p-2 overflow-x-auto text-muted">
                          {f.snippet}
                        </pre>
                      )}
                      {f.detail && <div className="text-xs text-muted">{f.detail}</div>}
                    </div>
                  </details>
                )}
              </div>
                  ))}
                </div>
              </SectionHeader>
            ))}
          </div>
        )}
      </div>

      {/* 备忘区：密钥在合规位置(.env/.conf/*.key) + 语境复核降级(校验和用途的 md5 等)，均不算真告警 */}
      {(scan.secret_file_n ?? 0) > 0 && (
        <details id="static-memo" className="group scroll-mt-20" onToggle={(e) => setShowSecretFiles((e.target as HTMLDetailsElement).open)}>
          <summary className="cursor-pointer select-none text-sm text-muted flex items-center gap-2 w-fit">
            <KeyRound size={15} />备忘 · 合规位置与降级复核（{scan.secret_file_n}）
            <span className="text-xs text-muted/70 group-open:hidden">展开</span>
          </summary>
          <div className="mt-2 text-xs text-muted/70">
            密钥出现在 .env / .conf / .json / *.key 等密钥/配置文件里属合规存放；md5/random 等未处口令/令牌语境的同形代码经语境复核降级为备忘——均不计入真告警，硬编码进源码才进入上方列表。
          </div>
          <div className="mt-2 divide-y divide-line rounded-md border border-line">
            {secretFetching && <div className="p-3 text-xs text-muted">加载中…</div>}
            {((secretFiles?.items || []) as any[]).slice(0, 60).map((f) => (
              <div key={f.fingerprint} className="p-3 flex items-start gap-3">
                <Badge variant="muted">{sevVariant(f.severity) === 'muted' ? '备忘' : sevHint(f.severity)}</Badge>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-sm text-muted">{f.title}</span>
                    {f.scope && f.scope !== 'platform' && (
                      <button
                        type="button"
                        className="text-xs text-muted hover:text-ink underline decoration-dotted"
                        onClick={() => { setScope(f.scope); setShowSecretFiles(false) }}
                      >
                        {f.scope}
                      </button>
                    )}
                  </div>
                  <div className="text-xs text-muted/80 mt-0.5 break-all font-mono">
                    {f.file}{f.line ? `:${f.line}` : ''}
                  </div>
                </div>
              </div>
            ))}
            {(secretFiles?.total ?? 0) > 60 && (
              <div className="p-3 text-xs text-muted text-center">
                仅显示前 60 条，共 {secretFiles.total} 条（含已忽略/已解决）
              </div>
            )}
          </div>
        </details>
      )}

      {(overview?.history || []).length > 0 && (
        <details id="static-history" className="group scroll-mt-20">
          <summary className="cursor-pointer select-none text-sm text-muted flex items-center gap-2 w-fit">
            <GitBranch size={15} />运行历史（{(overview.history as any[]).length}）
            <span className="text-xs text-muted/70 group-open:hidden">展开</span>
          </summary>
          <div className="mt-2 space-y-1">
            {(overview.history as any[]).map((h) => (
              <div key={h.id} className="flex items-center gap-3 text-sm text-muted">
                <span className="tnum w-40">{formatDatetime(h.ts)}</span>
                <span>{h.trigger}</span>
                <span className="tnum">共 {h.n_total}</span>
                <span className="tnum text-ink">新增 {h.n_new}</span>
                {h.n_crit > 0 && <Badge variant="bad">严重 {h.n_crit}</Badge>}
                {h.n_high > 0 && <Badge variant="warn">高危 {h.n_high}</Badge>}
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  )
}

// ── 巡检总览（podwatch 画像 + 进程 + 资源卫生）─────────────────────────────
function PatrolPanel() {
  const qc = useQueryClient()
  const [q, setQ] = useState('')

  const { data, isLoading } = useQuery<any>({
    queryKey: ['patrol', q],
    queryFn: () => {
      const p = new URLSearchParams()
      if (q) p.set('q', q)
      return api.get(`/security/patrol?${p.toString()}`)
    },
    staleTime: 30_000,
  })

  const scanPod = useMutation({
    mutationFn: (pod: string) => api.post(`/pods/${encodeURIComponent(pod)}/profile/scan`, {}),
    onSuccess: () => {
      // 端点为同步执行，立即刷新一次，再延迟兜底刷新
      qc.invalidateQueries({ queryKey: ['patrol'] })
      setTimeout(() => qc.invalidateQueries({ queryKey: ['patrol'] }), 15_000)
    },
  })

  const pods: any[] = data?.pods || []
  const flagged = data?.flagged ?? 0
  const totalHomeGb = Math.round(pods.reduce((a: number, p: any) => a + (p.home_mb || 0), 0) / 1024)

  // 折叠默认态下的可见 Pod 数(纯前端 slice,不删数据,点「展开全部」恢复)
  const [podsExpanded, setPodsExpanded] = useState(false)
  const PODS_LIMIT = 18
  const visiblePods = podsExpanded ? pods : pods.slice(0, PODS_LIMIT)

  return (
    <div className="space-y-4">
      <div id="patrol-overview" className="grid grid-cols-3 gap-3 scroll-mt-20">
        <MetricCard size="sm" icon={<Activity size={18} />} label="巡检 Pod" value={pods.length} color="accent" />
        <MetricCard size="sm" icon={<HardDrive size={18} />} label="home 总量" value={`${totalHomeGb}G`} color={totalHomeGb > 500 ? 'bad' : 'ok'} />
        <MetricCard size="sm" icon={<AlertTriangle size={18} />} label="资源卫生告警" value={flagged} color={flagged ? 'warn' : 'ok'} />
      </div>

      <div className="flex items-center gap-2">
        <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="按 Pod 名过滤…" className="w-56" />
        <Button variant="ghost" size="sm" onClick={() => qc.invalidateQueries({ queryKey: ['patrol'] })}>
          <RefreshCw size={14} className="mr-1" />刷新
        </Button>
        <span className="ml-auto text-sm text-muted tnum">{pods.length} 个 Pod</span>
      </div>

      {isLoading ? (
        <EmptyState icon={<ScanSearch size={32} />} title="加载中" description="读取巡检画像…" />
      ) : pods.length === 0 ? (
        <EmptyState icon={<ScanSearch size={32} />} title="暂无巡检数据" description="后台巡检线程尚未建立画像,稍后自动刷新。" />
      ) : (
        <div id="patrol-pods" className="space-y-2 scroll-mt-20">
          {visiblePods.map((p: any) => (
            <Card key={p.pod} padding="none">
              <Link to={`/pods/${encodeURIComponent(p.pod)}`} className="block hover:bg-surface-2 transition-colors">
              <div className="p-4">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="font-medium text-ink">{p.pod}</span>
                  {p.risk_level && (
                    <Badge variant={p.risk_level === 'high' ? 'bad' : p.risk_level === 'medium' ? 'warn' : 'muted'}>
                      风险 {p.risk_level}
                    </Badge>
                  )}
                  {p.home_mb > 20 * 1024 && <Badge variant="warn" dot>home {Math.round(p.home_mb / 1024)}G</Badge>}
                  {p.hygiene.length === 0 && <Badge variant="ok" dot>卫生 OK</Badge>}
                  <div className="ml-auto flex items-center gap-2">
                    {p.last_scan && <span className="text-xs text-muted">{formatDatetime(p.last_scan)}</span>}
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={scanPod.isPending}
                      title="对该 Pod 立即跑一次巡检"
                      onClick={(e) => { e.preventDefault(); e.stopPropagation(); scanPod.mutate(p.pod) }}
                    >
                      <ScanSearch size={14} className="mr-1" />立即巡检
                    </Button>
                  </div>
                </div>
                {p.purpose && <div className="text-sm text-muted mt-1.5 line-clamp-2">{p.purpose}</div>}
                {p.summary && <div className="text-xs text-muted mt-1 line-clamp-1">最近: {p.summary}</div>}

                {Array.isArray(p.proc_top) && p.proc_top.length > 0 && (
                  <div className="mt-2 text-xs text-muted flex items-center gap-1.5 flex-wrap">
                    <Activity size={12} />
                    {p.proc_top.map((t: any, i: number) => (
                      <span key={i} className="tnum">
                        {asText(t.comm)}({asText(t.cpu)}%)
                      </span>
                    ))}
                    {p.proc_ts && <span className="text-muted/70">· {formatDatetime(p.proc_ts)}</span>}
                  </div>
                )}

                {p.hygiene.length > 0 && (
                  <div className="mt-2 space-y-1">
                    {p.hygiene.map((f: string, i: number) => (
                      <div key={i} className="text-xs text-warn flex items-start gap-1.5">
                        <AlertTriangle size={12} className="mt-0.5 shrink-0" />
                        <span className="break-all">{f}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
              </Link>
            </Card>
          ))}
          {!podsExpanded && pods.length > PODS_LIMIT && (
            <div className="flex items-center justify-center pt-1">
              <Button variant="ghost" size="sm" onClick={() => setPodsExpanded(true)}>
                展开全部（{pods.length} 个 Pod）
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ── ARTEX 端到端渗透 ────────────────────────────────────────────────────────
function ArtexPanel() {
  const qc = useQueryClient()
  const { role } = useAuth()
  const canRun = role === 'super'

  const [sev, setSev] = useState('')
  const [task, setTask] = useState('')
  const [page, setPage] = useState(1)
  const [desc, setDesc] = useState('')
  const [goal, setGoal] = useState('')
  const [pod, setPod] = useState('')
  const [confirm, setConfirm] = useState(false)

  const { data: status, isError: statusError } = useQuery<any>({
    queryKey: ['artex-status'],
    queryFn: () => api.get('/security/artex'),
    staleTime: 10_000,
    refetchInterval: 15_000,
  })
  const { data: stats } = useQuery<any>({
    queryKey: ['artex-stats'],
    queryFn: () => api.get('/security/artex/stats').catch(() => null),
    staleTime: 15_000,
    refetchInterval: 30_000,
  })
  const { data: tasks } = useQuery<any>({
    queryKey: ['artex-tasks'],
    queryFn: () => api.get('/security/artex/tasks').catch(() => null),
    staleTime: 10_000,
    refetchInterval: 10_000,
  })
  const { data: targets, isError: targetsError } = useQuery<any>({
    queryKey: ['artex-targets'],
    // 后端要逐个解析组 Service 的 ClusterIP + 探 :8080，冷启动可能十几秒；
    // 用默认 20s 会被 abort，导致 Pod 下拉为空（“选择不了 Pod”）。
    queryFn: () => api.get('/security/artex/targets', { timeoutMs: 60_000 }).catch(() => null),
    staleTime: 15_000,
    refetchInterval: 30_000,
  })
  const { data: findings } = useQuery<any>({
    queryKey: ['artex-findings', sev, task, page],
    queryFn: () => {
      const p = new URLSearchParams({ page: String(page), limit: '50' })
      if (sev) p.set('severity', sev)
      if (task) p.set('task', task)
      return api.get(`/security/artex/findings?${p.toString()}`)
    },
    staleTime: 10_000,
    refetchInterval: 15_000,
  })

  const createTask = useMutation({
    mutationFn: () =>
      api.post('/security/artex/tasks', { description: desc.trim(), goal: goal.trim() }),
    onSuccess: () => {
      setDesc(''); setGoal('')
      qc.invalidateQueries({ queryKey: ['artex-tasks'] })
      qc.invalidateQueries({ queryKey: ['artex-status'] })
    },
  })
  const control = useMutation({
    mutationFn: ({ id, action }: { id: string; action: string }) =>
      api.post(`/security/artex/tasks/${encodeURIComponent(id)}/control`, { action }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['artex-tasks'] }),
  })
  const podScan = useMutation({
    mutationFn: () => api.post<any>('/security/artex/pod-scan', { pod, goal: goal.trim() }),
    onSuccess: () => {
      setConfirm(false)
      qc.invalidateQueries({ queryKey: ['artex-tasks'] })
      qc.invalidateQueries({ queryKey: ['artex-status'] })
      qc.invalidateQueries({ queryKey: ['artex-targets'] })
    },
  })

  const bySev: Record<string, number> = (stats && (stats.by_severity || stats.severity || stats)) || {}
  const taskList: any[] = (tasks?.tasks || (Array.isArray(tasks) ? tasks : [])) || []
  const activeId = status?.active != null ? String(status.active) : ''
  // 带 task 过滤时 ARTEX 回裸数组（后端已归一化，这里双保险）
  const findingItems: any[] = Array.isArray(findings) ? findings : (findings?.items || [])
  const total = Array.isArray(findings) ? findings.length : (findings?.total ?? 0)
  const targetList: any[] = targets?.targets || []
  const podList: any[] = targetList.filter((t) => t.selectable)
  const sel = podList.find((t) => t.name === pod)

  return (
    <div className="space-y-5">
      <Card padding="md" className="scroll-mt-20" >
        <div id="artex-status" className="flex items-center gap-3 flex-wrap scroll-mt-20">
          <span className="flex items-center gap-2 font-medium text-ink">
            <Swords size={18} />ARTEX 自主渗透平台
          </span>
          <Badge variant={status?.ok ? 'ok' : status ? 'bad' : 'muted'} dot>
            {status?.ok ? '在线' : status?.reachable ? '异常' : status ? '不可达' : '状态未知'}
          </Badge>
          {status?.version && <span className="text-xs text-muted font-mono">v{status.version}</span>}
          {status?.url && <span className="text-xs text-muted font-mono">{status.url}</span>}
          <span className="ml-auto text-sm text-muted">
            任务 {countOf(status?.tasks) ?? taskList.length} · 活跃 {asText(status?.active, '—')}
          </span>
        </div>
        {(statusError || status == null) ? (
          <div className="mt-2 text-sm text-bad">
            无法读取 ARTEX 状态，请稍后重试。
          </div>
        ) : (!status.ok && status.error && (
          <div className="mt-2 text-sm text-bad">连接失败：{status.error}</div>
        ))}
      </Card>

      <SeverityCards bySev={bySev} />

      <Card padding="md" className="scroll-mt-20" >
        <div id="artex-launch" className="text-sm font-medium text-ink mb-3 flex items-center gap-2 scroll-mt-20">
          <Radar size={15} />发起渗透
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          <Select
            value={pod}
            onChange={(v) => { setPod(v); setConfirm(false) }}
            options={[{ value: '', label: '选择 Pod…' },
                      ...podList.map((t) => ({ value: t.name, label: `${t.name}（${t.status}）` }))]}
            className="w-64"
          />
          {sel && <span className="text-xs text-muted font-mono">{sel.internal_url}</span>}
          {targetsError ? (
            <span className="text-xs text-bad">目标列表加载失败，稍后自动重试</span>
          ) : podList.length === 0 ? (
            <span className="text-xs text-muted">暂无可选 Pod</span>
          ) : null}
          {!confirm ? (
            <Button
              size="sm"
              disabled={!canRun || !sel}
              onClick={() => setConfirm(true)}
              title="ARTEX 经集群内网直连该 Pod 的 Web 服务"
            >
              对该 Pod 发起
            </Button>
          ) : (
            <>
              <span className="text-sm text-warn">确认发起真实渗透？</span>
              <Button
                size="sm"
                variant="danger"
                loading={podScan.isPending}
                onClick={() => podScan.mutate()}
              >
                确认
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirm(false)}>取消</Button>
            </>
          )}
          {podScan.isError && (
            <span className="text-sm text-bad">{(podScan.error as any)?.message || '发起失败'}</span>
          )}
          {podScan.isSuccess && (
            <span className="text-sm text-ok">
              已创建任务 {podScan.data?.task?.id || '—'}（目标 {podScan.data?.target}）
            </span>
          )}
        </div>
        <div className="mt-4 pt-3 border-t border-line/60">
          <div className="text-xs text-muted mb-2">或对外部目标新建任务</div>
          <div className="flex items-center gap-2 flex-wrap">
            <Input
              value={desc}
              onChange={(e) => setDesc(e.target.value)}
              placeholder="目标描述，如：对 https://example.com 做端到端渗透，重点测试越权与注入"
              disabled={!canRun}
              className="flex-1 min-w-64"
            />
            <Input
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              placeholder="目标（可选）"
              disabled={!canRun}
              className="w-48"
            />
            <Button
              onClick={() => createTask.mutate()}
              disabled={!canRun || !desc.trim()}
              loading={createTask.isPending}
              size="sm"
            >
              <Plus size={14} className="mr-1" />创建任务
            </Button>
            {createTask.isError && (
              <span className="text-sm text-bad">{(createTask.error as any)?.message || '创建失败'}</span>
            )}
          </div>
          {!canRun && <div className="mt-1 text-xs text-muted">仅超级管理员可执行</div>}
        </div>
      </Card>

      <SectionHeader
        id="artex-tasks"
        title="渗透任务"
        meta={`${taskList.length} 个`}
        collapsible
        defaultOpen={taskList.length <= 8}
      >
        {taskList.length === 0 ? (
          <div className="py-2">
            <EmptyState icon={<Swords size={32} />} title="暂无任务" description="创建一个任务开始端到端渗透。" />
          </div>
        ) : (
          <div className="divide-y divide-line">
            {taskList.map((t) => {
              const st = String(t.status || '').toLowerCase()
              const isActive = String(t.id) === activeId
              const live = (st === 'running' || st === 'active' || isActive) && st !== 'paused'
              const badge: 'ok' | 'warn' | 'muted' =
                st === 'paused' ? 'warn' : live ? 'ok' : st === 'completed' ? 'muted' : 'muted'
              const label = t.paused ? '已暂停' : (asText(t.status) || (live ? '运行中' : '—'))
              return (
              <div key={t.id} className="p-4 flex items-center gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-ink truncate">{asText(t.name) || asText(t.description) || String(t.id)}</span>
                    <Badge variant={badge} dot={live}>{label}</Badge>
                    {isActive && <Badge variant="accent">当前</Badge>}
                  </div>
                  <div className="text-xs text-muted font-mono mt-0.5 truncate">
                    {t.id}
                    {t.created_at ? ` · ${formatDatetime(t.created_at)}` : ''}
                    {countOf(t.findings) != null ? ` · ${countOf(t.findings)} 项结果` : ''}
                  </div>
                </div>
                {canRun && (
                  <div className="flex items-center gap-2 shrink-0">
                    <Button
                      variant="ghost" size="sm"
                      onClick={() => control.mutate({ id: t.id, action: 'resume' })}
                      disabled={control.isPending || !t.paused}
                    >
                      <Play size={14} className="mr-1" />恢复
                    </Button>
                    <Button
                      variant="ghost" size="sm"
                      onClick={() => control.mutate({ id: t.id, action: 'pause' })}
                      disabled={control.isPending || !!t.paused}
                    >
                      <Pause size={14} className="mr-1" />暂停
                    </Button>
                  </div>
                )}
              </div>
              )
            })}
          </div>
        )}
      </SectionHeader>

      <Card padding="none" className="scroll-mt-20" >
        <div id="artex-findings" className="p-4 flex items-center gap-2 flex-wrap border-b border-line scroll-mt-20">
          <span className="text-sm font-medium text-ink">漏洞结果</span>
          <Select
            value={sev}
            onChange={(v) => { setSev(v); setPage(1) }}
            options={[
              { value: '', label: '全部等级' },
              { value: 'critical', label: '严重' },
              { value: 'high', label: '高危' },
              { value: 'medium', label: '中危' },
              { value: 'low', label: '低危' },
            ]}
            className="w-32"
          />
          <Select
            value={task}
            onChange={(v) => { setTask(v); setPage(1) }}
            options={[{ value: '', label: '全部任务' }, ...taskList.map((t) => ({ value: t.id, label: asText(t.name) || String(t.id) }))]}
            className="w-48"
          />
          <span className="ml-auto text-sm text-muted tnum">{total} 项</span>
        </div>
        {findingItems.length === 0 ? (
          <div className="p-6">
            <EmptyState icon={<ShieldCheck size={32} />} title="暂无漏洞结果" description="ARTEX 尚未在此条件下产生结果。" />
          </div>
        ) : (
          <div className="divide-y divide-line">
            {findingItems.map((f) => (
              <div key={f.id} className="p-4 flex items-start gap-3">
                <Badge variant={sevVariant(f.severity)}>{sevHint(f.severity)}</Badge>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-ink">{asText(f.vulnclass, '漏洞')}</span>
                    <span className="text-xs text-muted">{asText(f.status)}</span>
                  </div>
                  <div className="text-sm text-muted mt-0.5 break-words">{asText(f.summary)}</div>
                  {Array.isArray(f.assets) && f.assets.length > 0 && (
                    <div className="text-xs text-muted font-mono mt-1 break-all">
                      {f.assets.map((a: any) => asText(a?.url || a?.host || a?.name) || String(a)).slice(0, 4).join(', ')}
                    </div>
                  )}
                </div>
                {f.ts && <span className="text-xs text-muted shrink-0">{formatDatetime(f.ts)}</span>}
              </div>
            ))}
          </div>
        )}
        {total > 50 && (
          <div className="p-3 flex items-center justify-center gap-3 border-t border-line">
            <Button variant="ghost" size="sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
              上一页
            </Button>
            <span className="text-sm text-muted tnum">第 {page} 页</span>
            <Button
              variant="ghost" size="sm"
              disabled={page * 50 >= total}
              onClick={() => setPage((p) => p + 1)}
            >
              下一页
            </Button>
          </div>
        )}
      </Card>
    </div>
  )
}

export default function ScanPage() {
  const [tab, setTab] = useState('patrol')
  const { data: overview } = useQuery<any>({
    queryKey: ['scan-overview'],
    queryFn: () => api.get('/security/overview').catch(() => null),
    staleTime: 10_000,
  })
  const scan = overview?.scan || {}
  const s = scan.by_severity || {}
  const top = ((scan.by_check || []) as any[]).slice(0, 6)
    .map((c) => `${c.check_id}×${c.n}`).join(', ')
  const ctx = `安全巡检：明文密钥/危险代码/集群配置 共 ${scan.total ?? 0} 项 `
    + `(严重 ${s.critical ?? 0} / 高危 ${s.high ?? 0} / 中危 ${s.medium ?? 0} / 低危 ${s.low ?? 0})；`
    + `覆盖文件 ${scan.files ?? 0} 个；Top 规则：${top || '无'}；`
    + `ARTEX 渗透平台 ${overview?.artex?.ok ? '在线' : '不可达'}`
    + (countOf(overview?.artex?.tasks) != null ? `，任务 ${countOf(overview.artex.tasks)} 个` : '')
  const tabs = [
    { key: 'patrol', label: '巡检总览', icon: <Activity size={16} /> },
    { key: 'static', label: '静态巡检', icon: <ScanSearch size={16} /> },
    { key: 'artex', label: 'ARTEX 渗透', icon: <Swords size={16} /> },
  ]
  const lastRun = scan.last_run
  const anchorByTab: Record<string, { id: string; label: string; count?: number; tone?: 'ok' | 'bad' | 'warn' }[]> = {
    patrol: [
      { id: 'patrol-overview', label: '总览' },
      { id: 'patrol-pods', label: 'Pod 画像', count: countOf(scan.total) ?? undefined },
    ],
    static: [
      { id: 'static-filter', label: '筛选' },
      { id: 'static-findings', label: '明细', count: countOf(scan.total) ?? undefined, tone: (s.critical ?? 0) > 0 || (s.high ?? 0) > 0 ? 'bad' : 'ok' },
      { id: 'static-memo', label: '备忘' },
      { id: 'static-history', label: '运行历史' },
    ],
    artex: [
      { id: 'artex-status', label: '状态' },
      { id: 'artex-launch', label: '发起' },
      { id: 'artex-tasks', label: '任务' },
      { id: 'artex-findings', label: '结果' },
    ],
  }
  return (
    <PageShell
      archetype="report"
      header={
        <PageHeader
          title="安全巡检"
          description="Pod 巡检画像 / 明文密钥 / 危险代码 / ARTEX 端到端渗透"
          doc={{ section: 'ops' }}
        />
      }
      rail={
        <>
          <div className="glass-card p-3">
            <div className="text-sm font-medium mb-2">报告元信息</div>
            <div className="space-y-1.5">
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">巡检总数</span><span className="text-num font-mono tnum">{scan.total ?? '—'}</span></div>
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">严重 / 高危</span><span className="text-num font-mono tnum text-bad">{s.critical ?? 0} / {s.high ?? 0}</span></div>
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">中危 / 低危</span><span className="text-num font-mono tnum">{s.medium ?? 0} / {s.low ?? 0}</span></div>
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">覆盖文件</span><span className="text-num font-mono tnum">{scan.files ?? '—'}</span></div>
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">备忘条目</span><span className="text-num font-mono tnum">{scan.secret_file_n ?? 0}</span></div>
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">最近巡检</span><span className="text-num font-mono tnum">{lastRun ? formatDatetime(lastRun.ts) : '—'}</span></div>
              <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">ARTEX</span><span className={overview?.artex?.ok ? 'text-ok text-xs' : 'text-muted text-xs'}>{overview?.artex?.ok ? '在线' : '不可达'}</span></div>
            </div>
          </div>
          <AnchorNav sections={anchorByTab[tab] ?? []} />
        </>
      }
      main={
        <>
          <AiInsightPanel page="scan" title="安全巡检洞察" context={ctx} defaultCollapsed />
          <Tabs tabs={tabs} active={tab} onChange={setTab} swipeable />
          {tab === 'patrol' ? <PatrolPanel /> : tab === 'static' ? <StaticPanel /> : <ArtexPanel />}
          <PageAiAssistant page="scan" context={ctx} />
        </>
      }
    />
  )
}
