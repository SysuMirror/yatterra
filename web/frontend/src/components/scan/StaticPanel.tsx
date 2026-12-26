import { useEffect, useMemo, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  ShieldCheck, RefreshCw, AlertTriangle, Search, KeyRound,
  GitBranch, Sparkles, ChevronRight, Loader2,
} from 'lucide-react'
import { SeverityCards } from '@/components/domain/SeverityCards'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Select } from '@/components/ui/Select'
import { Input } from '@/components/ui/Input'
import { EmptyState } from '@/components/ui/EmptyState'
import { StaticReviewPanel } from '@/components/scan/StaticReviewPanel'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'
import { useToastStore } from '@/stores/toast'
import { formatDatetime, formatDuration } from '@/lib/format'
import {
  SEVERITY_LABEL, SEVERITY_TONE, STATUS_LABEL, verdictLabel, verdictTone,
  runStatusLabel, type AiAssessment,
} from '@/lib/security/ai'

function asText(v: any, fallback = ''): string {
  if (v == null) return fallback
  if (typeof v === 'string') return v || fallback
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  try { return JSON.stringify(v) } catch { return fallback }
}
function errMsg(e: any): string { return e?.message || e?.error || '操作失败' }

const VERDICT_FILTERS = [
  { value: 'true_positive', label: '真实问题' },
  { value: 'false_positive', label: '误报' },
  { value: 'uncertain', label: '待复核' },
]

export function StaticPanel({ podName, onClearPod }: { podName?: string; onClearPod?: () => void }) {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const { role } = useAuth()
  const canRun = role === 'super'

  const [sev, setSev] = useState('')
  const [status, setStatus] = useState('open')
  const [check, setCheck] = useState('')
  const [scope, setScope] = useState(podName || '')
  const [category, setCategory] = useState('')
  const [source, setSource] = useState('')
  const [q, setQ] = useState('')
  const [advanced, setAdvanced] = useState(false)
  const [aiState, setAiState] = useState('')
  const [aiVerdict, setAiVerdict] = useState('')
  const [page, setPage] = useState(1)
  const [selectedFp, setSelectedFp] = useState<string | null>(null)
  const limit = 50

  useEffect(() => { setScope(podName || ''); setPage(1) }, [podName])
  useEffect(() => { setPage(1) }, [q, sev, status, check, scope, category, source, aiState, aiVerdict])

  const { data: overview, isLoading } = useQuery<any>({
    queryKey: ['scan-overview'],
    queryFn: () => api.get('/security/overview'),
    staleTime: 5_000,
    refetchInterval: 10_000,
  })
  const aiOverviewQ = useQuery<any>({
    queryKey: ['security-ai-overview'],
    queryFn: () => api.get('/security/ai/overview'),
    refetchInterval: 6_000,
  })

  const findingsQ = useQuery<any>({
    queryKey: ['scan-findings', podName, sev, status, check, scope, category, source, q, aiState, aiVerdict, page],
    queryFn: () => {
      const p = new URLSearchParams({
        limit: String(limit), offset: String((page - 1) * limit), confidence: 'rule',
      })
      if (sev) p.set('severity', sev)
      if (status) p.set('status', status)
      if (check) p.set('check', check)
      if (scope) p.set('scope', scope)
      if (category) p.set('category', category)
      if (source) p.set('source', source)
      if (q) p.set('q', q)
      if (aiState) p.set('ai_state', aiState)
      if (aiVerdict) p.set('ai_verdict', aiVerdict)
      return api.get(`/security/findings?${p.toString()}`)
    },
    staleTime: 3_000,
  })

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['scan-findings'] })
    qc.invalidateQueries({ queryKey: ['scan-overview'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
  }

  const runScan = useMutation({
    mutationFn: () => api.post('/security/scan', {}),
    onSuccess: () => {
      toast({ type: 'success', message: '已开始后台静态巡检' })
      qc.invalidateQueries({ queryKey: ['scan-overview'] })
      setTimeout(() => invalidate(), 12_000)
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const analyzeBatch = useMutation({
    mutationFn: () => api.post('/security/ai/static/run', {
      status: status || 'open',
      severity: sev || undefined,
      scope: scope || undefined,
      limit: 30,
    }),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: `已入队 AI 分析（run ${r?.run?.id || '—'}）` })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const reviewPod = useMutation({
    mutationFn: (pod: string) => api.post(`/pods/${encodeURIComponent(pod)}/profile/scan`, {}, { timeoutMs: 180_000 }),
    onSuccess: () => {
      toast({ type: 'success', message: '该 Pod 巡检完成' })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const [showSecretFiles, setShowSecretFiles] = useState(false)
  const { data: secretFiles, isFetching: secretFetching } = useQuery<any>({
    queryKey: ['scan-secret-files', podName, status],
    queryFn: () => {
      const p = new URLSearchParams({ confidence: 'memo', limit: '150', status: status || 'all' })
      if (scope) p.set('scope', scope)
      return api.get(`/security/findings?${p.toString()}`)
    },
    enabled: showSecretFiles,
    staleTime: 30_000,
  })

  const scan = overview?.scan || {}
  const bySev = scan.by_severity || {}
  const lastRun = scan.last_run
  const checkOptions = useMemo(() => [
    { value: '', label: '全部规则' },
    ...((scan.by_check || []) as any[]).map((c) => ({ value: c.check_id, label: `${c.check_id} (${c.n})` })),
  ], [scan.by_check])
  const scopeOptions = useMemo(() => {
    const rows: any[] = (scan.by_scope || []) as any[]
    return [
      { value: '', label: '全部 Pod / 范围' },
      ...rows.map((s) => ({
        value: s.scope,
        label: `${s.scope === 'platform' ? '平台' : s.scope === 'host' ? '主机' : s.scope} (${s.total})`,
      })),
    ]
  }, [scan.by_scope])
  const categoryOptions = useMemo(() => [
    { value: '', label: '全部类目' },
    ...((scan.by_category || []) as any[]).map((c) => ({ value: c.category, label: `${c.label || c.category} (${c.n})` })),
  ], [scan.by_category])
  const sourceOptions = [
    { value: '', label: '全部来源' },
    { value: 'static', label: '静态规则' },
    { value: 'llm', label: 'LLM 审查' },
  ]

  const aiMod = aiOverviewQ.data?.modules?.static || {}
  const aiCounts = aiMod.ai || {}
  const aiVerdicts: Record<string, number> = aiCounts.verdicts || {}
  const aiStates: Record<string, number> = aiCounts.states || {}
  const activeRun = (aiOverviewQ.data?.active_runs || []).find((r: any) => r.module === 'static')
  const lastAiRun = (aiOverviewQ.data?.runs || []).find((r: any) => r.module === 'static')

  const items: any[] = findingsQ.data?.items || []
  const total = findingsQ.data?.total || 0
  const pages = Math.max(1, Math.ceil(total / limit))

  const setAiFilter = (kind: 'all' | 'verdict' | 'state', value?: string) => {
    if (kind === 'all') { setAiState(''); setAiVerdict('') }
    else if (kind === 'verdict') { setAiState(''); setAiVerdict(value || '') }
    else { setAiVerdict(''); setAiState(value || '') }
  }

  return (
    <div className="space-y-4">
      {podName && (
        <div className="flex items-center gap-2 flex-wrap rounded-md border border-line bg-surface-2 px-3 py-2 text-sm">
          <Badge variant="accent">Pod 过滤 · {podName}</Badge>
          {onClearPod && <Button size="sm" variant="ghost" onClick={onClearPod}>查看全部范围</Button>}
        </div>
      )}

      {!podName && <SeverityCards bySev={bySev} />}

      <Card padding="none">
        <div className="p-4 border-b border-line space-y-3">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="relative">
              <Search size={15} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-muted" />
              <Input value={q} onChange={(e) => setQ(e.target.value)}
                placeholder="搜索文件 / 片段…" className="pl-8 w-56" />
            </div>
            <Select value={sev} onChange={setSev} className="w-28"
              options={[{ value: '', label: '全部等级' },
                { value: 'critical', label: '严重' }, { value: 'high', label: '高危' },
                { value: 'medium', label: '中危' }, { value: 'low', label: '低危' }]} />
            <Select value={status} onChange={setStatus} className="w-28"
              options={[{ value: '', label: '全部状态' }, { value: 'open', label: '待处理' },
                { value: 'ignored', label: '已忽略' }, { value: 'resolved', label: '已解决' }]} />
            {!podName && (
              <Select value={scope} onChange={(v) => { setScope(v); setCheck('') }}
                options={scopeOptions} className="w-48" />
            )}
            <Button variant="ghost" size="sm" onClick={() => setAdvanced((a) => !a)}>
              {advanced ? '收起筛选' : '更多筛选'}
            </Button>
            <div className="ml-auto flex items-center gap-2 flex-wrap">
              {overview?.running && (
                <span className="text-xs text-muted flex items-center gap-1">
                  <RefreshCw size={13} className="animate-spin" />巡检进行中…
                </span>
              )}
              <Button size="sm" variant="ghost" onClick={() => findingsQ.refetch()} loading={findingsQ.isFetching}>
                <RefreshCw size={14} />
              </Button>
              <Button size="sm" variant="outline" loading={analyzeBatch.isPending}
                disabled={!!activeRun}
                onClick={() => analyzeBatch.mutate()}
                title="用平台 AI 评估最多 30 条未评估/已变更的发现（只写本地建议）">
                {activeRun ? <Loader2 size={13} className="mr-1 animate-spin" /> : <Sparkles size={13} className="mr-1" />}
                AI 分析待处理
              </Button>
              {canRun && (
                <Button size="sm" loading={runScan.isPending || !!overview?.running}
                  disabled={!!overview?.running} onClick={() => runScan.mutate()}>
                  <RefreshCw size={14} className="mr-1" />立即巡检
                </Button>
              )}
            </div>
          </div>

          {advanced && (
            <div className="flex items-center gap-2 flex-wrap pt-2 border-t border-line/60">
              <Select value={check} onChange={setCheck} options={checkOptions} className="w-56" />
              <Select value={category} onChange={setCategory} options={categoryOptions} className="w-36" />
              <Select value={source} onChange={setSource} options={sourceOptions} className="w-32" />
              {scope && scope !== 'platform' && scope !== 'host' && (
                <Button variant="ghost" size="sm" disabled={!canRun || reviewPod.isPending}
                  onClick={() => reviewPod.mutate(scope)}
                  title="对该 Pod 立即跑一次 podwatch 巡检（含 LLM 安全审查）">
                  <AlertTriangle size={14} className="mr-1" />LLM 复核该 Pod
                </Button>
              )}
            </div>
          )}

          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="text-xs text-muted mr-1">AI 评估</span>
            <button onClick={() => setAiFilter('all')}
              className={`px-2 py-1 rounded-xs text-xs border transition-colors ${!aiState && !aiVerdict ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
              全部
            </button>
            {VERDICT_FILTERS.map((v) => (
              <button key={v.value} onClick={() => setAiFilter('verdict', v.value)}
                className={`px-2 py-1 rounded-xs text-xs border transition-colors inline-flex items-center gap-1 ${aiVerdict === v.value ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
                {v.label}
                <span className="tnum opacity-70">{aiVerdicts[v.value] || 0}</span>
              </button>
            ))}
            <button onClick={() => setAiFilter('state', 'unanalyzed')}
              className={`px-2 py-1 rounded-xs text-xs border transition-colors ${aiState === 'unanalyzed' ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
              未评估
            </button>
            {!!aiStates.failed && (
              <button onClick={() => setAiFilter('state', 'failed')}
                className={`px-2 py-1 rounded-xs text-xs border transition-colors ${aiState === 'failed' ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
                评估失败 <span className="tnum opacity-70">{aiStates.failed}</span>
              </button>
            )}
          </div>

          <div className="mt-1 text-xs text-muted flex items-center gap-2 flex-wrap">
            {lastRun ? (
              <>
                上次巡检 {formatDatetime(lastRun.ts)} · 共 {lastRun.n_total} 项（新增 {lastRun.n_new}）
                {lastRun.duration_s != null && <> · {formatDuration(lastRun.duration_s)}</>}
                {lastRun.error && <span className="text-bad"> · {lastRun.error}</span>}
              </>
            ) : (
              <>{isLoading ? '加载中…' : '暂无巡检记录'}</>
            )}
            {activeRun ? (
              <span className="text-ink inline-flex items-center gap-1">
                <Loader2 size={12} className="animate-spin" />AI 分析中 {activeRun.done}/{activeRun.total || '—'}
              </span>
            ) : lastAiRun ? (
              <span>上次 AI 分析：{runStatusLabel(lastAiRun.status)}
                {lastAiRun.total ? ` · ${lastAiRun.ok} 成功 / ${lastAiRun.failed} 失败` : ''}
              </span>
            ) : null}
            <span className="ml-auto tnum">{total} 项{findingsQ.isFetching ? ' · 加载中' : ''}</span>
          </div>
          {runScan.isError && (
            <div className="text-xs text-bad">巡检失败：{errMsg(runScan.error)}</div>
          )}
        </div>

        {findingsQ.isError ? (
          <div className="p-4 text-sm text-bad">加载失败：{errMsg(findingsQ.error)}</div>
        ) : items.length === 0 ? (
          <div className="p-6">
            <EmptyState icon={<ShieldCheck size={32} />} title="没有匹配的巡检结果"
              description="当前过滤条件下没有发现明文密钥或危险代码。" />
          </div>
        ) : (
          <div className="divide-y divide-line">
            {items.map((f) => {
              const ai: AiAssessment | null = f.ai || null
              const done = ai?.state === 'done' && ai?.verdict
              return (
                <button key={f.fingerprint} onClick={() => setSelectedFp(f.fingerprint)}
                  className="w-full text-left p-3 flex items-start gap-3 hover:bg-surface-2 transition-colors">
                  <Badge variant={SEVERITY_TONE[f.severity] || 'muted'}>
                    {SEVERITY_LABEL[f.severity] || f.severity}
                  </Badge>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-medium text-ink break-words">{asText(f.title)}</span>
                      {f.source === 'llm' && <Badge variant="accent">LLM</Badge>}
                      {f.status !== 'open' && (
                        <Badge variant={f.status === 'resolved' ? 'ok' : 'muted'}>
                          {STATUS_LABEL[f.status] || f.status}
                        </Badge>
                      )}
                    </div>
                    <div className="text-xs text-muted font-mono break-all mt-0.5">
                      {f.file}{f.line ? `:${f.line}` : ''}
                    </div>
                    <div className="mt-1 flex items-center gap-2 flex-wrap">
                      {done ? (
                        <Badge variant={verdictTone('static', ai!.verdict) as any}>
                          AI · {verdictLabel('static', ai!.verdict)}
                          {typeof ai!.confidence === 'number' ? ` ${Math.round(ai!.confidence * 100)}%` : ''}
                        </Badge>
                      ) : ai?.state === 'failed' ? (
                        <Badge variant="bad">AI 评估失败</Badge>
                      ) : (
                        <Badge variant="muted">AI 未评估</Badge>
                      )}
                      {f.category && <Badge variant="muted">{f.category}</Badge>}
                      <span className="text-[11px] text-muted font-mono">{f.check_id}</span>
                      {f.scope && f.scope !== 'platform' && (
                        <span className="text-[11px] text-muted">{f.scope}</span>
                      )}
                    </div>
                    {ai?.reason && done && (
                      <div className="text-xs text-muted mt-1 line-clamp-1">依据：{ai.reason}</div>
                    )}
                  </div>
                  <ChevronRight size={16} className="text-muted shrink-0 mt-1" />
                </button>
              )
            })}
          </div>
        )}

        {total > limit && (
          <div className="p-3 flex items-center justify-center gap-3 border-t border-line">
            <Button variant="ghost" size="sm" disabled={page <= 1 || findingsQ.isFetching}
              onClick={() => setPage((p) => Math.max(1, p - 1))}>上一页</Button>
            <span className="text-sm text-muted tnum">第 {page} / {pages} 页</span>
            <Button variant="ghost" size="sm" disabled={page >= pages || findingsQ.isFetching}
              onClick={() => setPage((p) => p + 1)}>下一页</Button>
          </div>
        )}
      </Card>

      <details id="static-memo" className="group scroll-mt-20"
        onToggle={(e) => setShowSecretFiles((e.target as HTMLDetailsElement).open)}>
        <summary className="cursor-pointer select-none text-sm text-muted flex items-center gap-2 w-fit">
          <KeyRound size={15} />备忘 · 合规位置与降级复核（{scan.secret_file_n ?? 0}）
          <span className="text-xs text-muted/70 group-open:hidden">展开</span>
        </summary>
        <div className="mt-2 text-xs text-muted/70">
          密钥出现在 .env / .conf / .json / *.key 等密钥/配置文件里属合规存放；md5/random 等未处口令/令牌语境的同形代码经语境复核降级为备忘——均不计入真告警，硬编码进源码才进入上方列表。
        </div>
        <div className="mt-2 divide-y divide-line rounded-md border border-line">
          {secretFetching && <div className="p-3 text-xs text-muted">加载中…</div>}
          {((secretFiles?.items || []) as any[]).slice(0, 60).map((f) => (
            <div key={f.fingerprint} className="p-3 flex items-start gap-3">
              <Badge variant="muted">备忘</Badge>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-sm text-muted">{f.title}</span>
                  {f.scope && f.scope !== 'platform' && (
                    <button type="button"
                      className="text-xs text-muted hover:text-ink underline decoration-dotted"
                      onClick={() => { setScope(f.scope); setShowSecretFiles(false) }}>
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

      {selectedFp && (
        <StaticReviewPanel fingerprint={selectedFp} onClose={() => setSelectedFp(null)} />
      )}
    </div>
  )
}
