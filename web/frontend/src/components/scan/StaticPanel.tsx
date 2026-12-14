import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ShieldAlert, ShieldCheck, ScanSearch, RefreshCw, AlertTriangle, Activity, Search, KeyRound, GitBranch, Swords, Radar, Plus, Play, Pause } from 'lucide-react'
import SectionHeader from '@/components/layout/SectionHeader'
import { MetricCard } from '@/components/domain/MetricCard'
import { SeverityCards } from '@/components/domain/SeverityCards'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Select } from '@/components/ui/Select'
import { Input } from '@/components/ui/Input'
import { EmptyState } from '@/components/ui/EmptyState'
import { Link } from 'react-router'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'
import { formatDatetime, formatDuration } from '@/lib/format'
const SEV_LABEL: Record<string, string> = { critical: '严重', high: '高危', medium: '中危', low: '低危' }
function sevVariant(sev?: string): 'bad' | 'warn' | 'accent' | 'muted' {
  switch ((sev || '').toLowerCase()) { case 'critical': return 'bad'; case 'high': return 'warn'; case 'medium': return 'accent'; default: return 'muted' }
}
function sevHint(sev: string): string { return SEV_LABEL[sev] || sev }
function countOf(v: any): number | null {
  if (typeof v === 'number') return v
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}
function asText(v: any, fallback = ''): string {
  if (v == null) return fallback
  if (typeof v === 'string') return v || fallback
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  try { return JSON.stringify(v) } catch { return fallback }
}
export function StaticPanel({ podName }: { podName?: string }) {
  const qc = useQueryClient()
  const { role } = useAuth()
  const canRun = role === 'super'

  const [sev, setSev] = useState('')
  const [status, setStatus] = useState('open')
  const [check, setCheck] = useState('')
  const [scope, setScope] = useState(podName ? 'pod' : '')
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

  const findingsKey = ['scan-findings', podName, sev, status, check, scope, category, source, q]
  const { data: findings, isFetching } = useQuery<any>({
    queryKey: findingsKey,
    queryFn: () => {
      const p = new URLSearchParams({ limit: '200', confidence: 'rule' })
      if (sev) p.set('severity', sev)
      if (status) p.set('status', status)
      if (check) p.set('check', check)
      if (scope) p.set('scope', scope)
      if (podName) p.set('pod', podName)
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
    queryKey: ['scan-secret-files', podName, status],
    queryFn: () => {
      const p = new URLSearchParams({ confidence: 'memo', limit: '150', status: status || 'all' })
      if (podName) p.set('pod', podName)
      return api.get(`/security/findings?${p.toString()}`)
    },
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
      {!podName && <SeverityCards bySev={bySev} />}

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
              onChange={(v) => { if (!podName) { setScope(v); setCheck('') } }}
              options={podName ? [{ value: 'pod', label: `Pod · ${podName}` }] : scopeOptions}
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
