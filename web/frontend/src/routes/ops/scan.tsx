import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  ShieldAlert, ShieldCheck, ScanSearch, RefreshCw, Swords, Search,
  Play, Pause, Plus, ExternalLink, GitBranch, AlertTriangle, Radar,
  Activity, HardDrive,
} from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { MetricCard } from '@/components/domain/MetricCard'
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
      const p = new URLSearchParams({ limit: '200' })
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
    mutationFn: (pod: string) => api.post(`/security/review/${encodeURIComponent(pod)}`, {}),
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

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <MetricCard icon={<ShieldAlert size={18} />} label="严重" value={bySev.critical ?? 0} color="bad" />
        <MetricCard icon={<AlertTriangle size={18} />} label="高危" value={bySev.high ?? 0} color="warn" />
        <MetricCard icon={<Radar size={18} />} label="中危" value={bySev.medium ?? 0} color="accent" />
        <MetricCard icon={<ShieldCheck size={18} />} label="低危" value={bySev.low ?? 0} color="ok" />
      </div>

      <Card padding="md">
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <div className="text-sm text-muted">
            {lastRun ? (
              <>
                最近一次巡检 <span className="text-ink">{formatDatetime(lastRun.ts)}</span>
                {' · '}共 {lastRun.n_total} 项（新增 {lastRun.n_new}）
                {lastRun.duration_s != null && <> · 用时 {formatDuration(lastRun.duration_s)}</>}
                {lastRun.error && <span className="text-bad"> · 错误：{lastRun.error}</span>}
              </>
            ) : (
              <>{isLoading ? '加载中…' : '暂无巡检记录，点击「立即巡检」开始'}</>
            )}
          </div>
          {canRun && (
            <div className="flex items-center gap-2">
              {overview?.running && (
                <span className="text-xs text-accent flex items-center gap-1">
                  <RefreshCw size={13} className="animate-spin" />巡检进行中…
                </span>
              )}
              <Button
                onClick={() => runScan.mutate()}
                loading={runScan.isPending || !!overview?.running}
                disabled={!!overview?.running}
                size="sm"
              >
                <RefreshCw size={16} className="mr-1" />立即巡检
              </Button>
            </div>
          )}
        </div>
        {runScan.isError && (
          <div className="mt-2 text-sm text-bad">
            巡检失败：{(runScan.error as any)?.message || '未知错误'}
          </div>
        )}
      </Card>

      <Card padding="none">
        <div className="p-4 border-b border-line">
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
            <span className="ml-auto text-sm text-muted tnum">
              {findings?.total ?? 0} 项{isFetching ? ' · 加载中' : ''}
            </span>
          </div>
          <div className="flex items-center gap-2 flex-wrap mt-2 pt-2 border-t border-line/60">
            <span className="text-[10px] uppercase tracking-wide text-muted/70">细分</span>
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
              value={scope}
              onChange={(v) => { setScope(v); setCheck('') }}
              options={scopeOptions}
              className="w-52"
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
        </div>

        {(findings?.items || []).length === 0 ? (
          <div className="p-6">
            <EmptyState
              icon={<ShieldCheck size={32} />}
              title="没有匹配的巡检结果"
              description="当前过滤条件下没有发现明文密钥或危险代码。"
            />
          </div>
        ) : (
          <div className="divide-y divide-line">
            {(findings.items as any[]).map((f) => (
              <div key={f.fingerprint} className="p-4 flex items-start gap-3">
                <Badge variant={sevVariant(f.severity)}>{sevHint(f.severity)}</Badge>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-ink">{f.title}</span>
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
                  <div className="text-sm text-muted mt-0.5 break-all font-mono">
                    {f.file}{f.line ? `:${f.line}` : ''}
                  </div>
                  {f.snippet && (
                    <pre className="mt-1.5 text-xs bg-surface-2 rounded p-2 overflow-x-auto text-muted">
                      {f.snippet}
                    </pre>
                  )}
                  {f.detail && <div className="text-xs text-muted mt-1">{f.detail}</div>}
                </div>
                <div className="flex items-center gap-2 shrink-0">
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
            ))}
          </div>
        )}
      </Card>

      {(overview?.history || []).length > 0 && (
        <Card padding="md">
          <div className="text-sm font-medium text-ink mb-2 flex items-center gap-2">
            <GitBranch size={15} />运行历史
          </div>
          <div className="space-y-1">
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
        </Card>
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
    mutationFn: (pod: string) => api.post(`/security/patrol/${encodeURIComponent(pod)}/scan`, {}),
    onSuccess: () => {
      // 后台线程跑,延迟刷新
      setTimeout(() => qc.invalidateQueries({ queryKey: ['patrol'] }), 15_000)
    },
  })

  const pods: any[] = data?.pods || []
  const flagged = data?.flagged ?? 0
  const totalHomeGb = Math.round(pods.reduce((a: number, p: any) => a + (p.home_mb || 0), 0) / 1024)

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <MetricCard icon={<Activity size={18} />} label="巡检 Pod" value={pods.length} color="accent" />
        <MetricCard icon={<HardDrive size={18} />} label="home 总量" value={`${totalHomeGb}G`} color={totalHomeGb > 500 ? 'bad' : 'ok'} />
        <MetricCard icon={<AlertTriangle size={18} />} label="资源卫生告警" value={flagged} color={flagged ? 'warn' : 'ok'} />
      </div>

      <div className="flex items-center gap-2">
        <Input value={q} onChange={(v) => setQ(v)} placeholder="按 Pod 名过滤…" className="w-56" />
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
        <div className="space-y-3">
          {pods.map((p: any) => (
            <Card key={p.pod} padding="none">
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
                    <Button variant="ghost" size="sm" disabled={scanPod.isPending} onClick={() => scanPod.mutate(p.pod)}>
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
            </Card>
          ))}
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
      <Card padding="md">
        <div className="flex items-center gap-3 flex-wrap">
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

      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <MetricCard icon={<ShieldAlert size={18} />} label="严重" value={bySev.critical ?? 0} color="bad" />
        <MetricCard icon={<AlertTriangle size={18} />} label="高危" value={bySev.high ?? 0} color="warn" />
        <MetricCard icon={<Radar size={18} />} label="中危" value={bySev.medium ?? 0} color="accent" />
        <MetricCard icon={<ShieldCheck size={18} />} label="低危" value={bySev.low ?? 0} color="ok" />
      </div>

      <Card padding="md">
        <div className="text-sm font-medium text-ink mb-3 flex items-center gap-2">
          <Radar size={15} />直接对 Pod 发起渗透（k8s 内网）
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
            <span className="text-xs text-muted">
              暂无可选 Pod（需 Pod 在运行中且 :8080 有 Web 服务）
            </span>
          ) : null}
        </div>
        {sel && (
          <div className="mt-2 text-xs text-muted">
            内部目标 <span className="font-mono text-ink">{sel.internal_url}</span>
            {' · '}类型 {sel.type || 'cpu'}{sel.node ? ` · 节点 ${sel.node}` : ''}
            {' · '}ARTEX 经集群内网直连该 Pod 的 Web 服务
          </div>
        )}
        <div className="mt-3 flex items-center gap-2 flex-wrap">
          {!confirm ? (
            <Button
              size="sm"
              disabled={!canRun || !sel}
              onClick={() => setConfirm(true)}
            >
              对该 Pod 发起渗透
            </Button>
          ) : (
            <>
              <span className="text-sm text-warn">
                确认对 {sel?.name}（{sel?.internal_url}）发起真实渗透？
              </span>
              <Button
                size="sm"
                variant="danger"
                loading={podScan.isPending}
                onClick={() => podScan.mutate()}
              >
                确认发起
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirm(false)}>取消</Button>
            </>
          )}
          {!canRun && <span className="text-xs text-muted">仅超级管理员可执行</span>}
          {podScan.isError && (
            <span className="text-sm text-bad">
              {(podScan.error as any)?.message || '发起失败'}
            </span>
          )}
          {podScan.isSuccess && (
            <span className="text-sm text-ok">
              已创建任务 {podScan.data?.task?.id || '—'}（目标 {podScan.data?.target}）
            </span>
          )}
        </div>
      </Card>

      <Card padding="md">
        <div className="text-sm font-medium text-ink mb-3 flex items-center gap-2">
          <Plus size={15} />新建渗透任务
        </div>
        <div className="space-y-2">
          <Input
            value={desc}
            onChange={(e) => setDesc(e.target.value)}
            placeholder="目标描述，如：对 https://example.com 做端到端渗透，重点测试越权与注入"
            disabled={!canRun}
          />
          <Input
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="目标（可选）：例如 获取管理员凭证 / 找出全部高危"
            disabled={!canRun}
          />
          <div className="flex items-center gap-2">
            <Button
              onClick={() => createTask.mutate()}
              disabled={!canRun || !desc.trim()}
              loading={createTask.isPending}
              size="sm"
            >
              创建任务
            </Button>
            {!canRun && <span className="text-xs text-muted">仅超级管理员可执行</span>}
            {createTask.isError && (
              <span className="text-sm text-bad">{(createTask.error as any)?.message || '创建失败'}</span>
            )}
          </div>
        </div>
      </Card>

      <Card padding="none">
        <div className="p-4 border-b border-line text-sm font-medium text-ink">渗透任务</div>
        {taskList.length === 0 ? (
          <div className="p-6">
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
      </Card>

      <Card padding="none">
        <div className="p-4 flex items-center gap-2 flex-wrap border-b border-line">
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

      <div className="text-xs text-muted flex items-center gap-1">
        <ExternalLink size={12} />
        ARTEX 平台自带 Web 界面与更细的报告；本页为运维板内的聚合视图。
      </div>
    </div>
  )
}

export default function ScanPage() {
  const [tab, setTab] = useState('static')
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
  return (
    <div>
      <PageHeader
        title="安全巡检"
        description="Pod 巡检画像 / 明文密钥 / 危险代码 / ARTEX 端到端渗透"
        doc={{ section: 'ops' }}
      />
      <AiInsightPanel page="scan" title="安全巡检洞察" context={ctx} />
      <Tabs tabs={tabs} active={tab} onChange={setTab} swipeable className="mb-5" />
      {tab === 'patrol' ? <PatrolPanel /> : tab === 'static' ? <StaticPanel /> : <ArtexPanel />}
      <PageAiAssistant page="scan" context={ctx} />
    </div>
  )
}
