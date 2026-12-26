import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  KeyRound, LockKeyhole, RefreshCw, ShieldCheck, Sparkles, Loader2, ChevronRight,
} from 'lucide-react'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { EmptyState } from '@/components/ui/EmptyState'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { CredentialReviewPanel } from '@/components/quarantine/CredentialReviewPanel'
import { QuarantineJournal } from '@/components/quarantine/QuarantineParts'
import {
  quarantineApi, quarantineStatusLabel, quarantineEffectLabel, quarantineEffectTone,
} from '@/lib/security/quarantine'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'
import {
  DISPOSITION_LABEL, runStatusLabel, verdictLabel, verdictTone,
  type AiAssessment,
} from '@/lib/security/ai'

export { QuarantineWizard } from '@/components/quarantine/QuarantineParts'

const errorText = (e: unknown) => e instanceof Error ? e.message : '请求失败'
const stateLabel: Record<string, string> = { present: '仍存在', missing: '已移除', needs_review: '待复核' }
const dispositionLabel: Record<string, string> = { acknowledged: '已知悉', false_positive: '误报', rotated: '已轮换' }
const CRED_VERDICTS = [
  { value: 'rotate', label: '需尽快轮换' },
  { value: 'quarantine', label: '建议隔离/核对' },
  { value: 'false_positive', label: '误报/样例' },
  { value: 'expected', label: '常规/可接受' },
  { value: 'uncertain', label: '待复核' },
]

export function ExposureQuarantinePanel() {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const [filters, setFilters] = useState({
    state: 'present', risk: '', disposition: '', group: '', q: '', key_type: '',
    ai_state: '', ai_verdict: '', offset: 0,
  })
  const [selected, setSelected] = useState<string | null>(null)
  const limit = 20

  const credentials = useQuery<any>({
    queryKey: ['security-credentials', filters],
    queryFn: () => {
      const p = new URLSearchParams({
        limit: String(limit), offset: String(filters.offset),
      })
      for (const [k, v] of Object.entries(filters)) {
        if (v && k !== 'offset') p.set(k, String(v))
      }
      return api.get(`/security/credentials?${p.toString()}`)
    },
    staleTime: 5_000,
    refetchInterval: 20_000,
  })
  const quarantines = useQuery<any>({
    queryKey: ['security-quarantines'],
    queryFn: () => quarantineApi.list(),
    staleTime: 10_000,
  })
  const aiOverviewQ = useQuery<any>({
    queryKey: ['security-ai-overview'],
    queryFn: () => api.get('/security/ai/overview'),
    refetchInterval: 6_000,
  })

  const update = (key: keyof typeof filters, value: string) => {
    setFilters((f) => ({ ...f, [key]: value, offset: 0 }))
  }
  const summary = credentials.data?.summary
  const coverage = credentials.data?.coverage?.latest
  const [scanning, setScanning] = useState(false)
  const scan = useMutation({
    mutationFn: quarantineApi.scanCredentials,
    onSuccess: () => {
      setScanning(true)
      toast({ type: 'success', message: '已开始后台复扫凭据' })
    },
    onError: (e: any) => toast({ type: 'error', message: errorText(e) }),
  })
  useEffect(() => {
    if (!scanning) return
    const timer = window.setInterval(() => { void credentials.refetch() }, 5000)
    const stop = window.setTimeout(() => setScanning(false), 120000)
    return () => { window.clearInterval(timer); window.clearTimeout(stop) }
  }, [scanning, credentials.refetch])

  const analyzeBatch = useMutation({
    mutationFn: () => api.post('/security/ai/credential/run', { state: 'present', limit: 50 }),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: `已入队凭据 AI 评估（run ${r?.run?.id || '—'}）` })
      qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
    },
    onError: (e: any) => toast({ type: 'error', message: errorText(e) }),
  })

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ['security-credentials'] })
    qc.invalidateQueries({ queryKey: ['security-quarantines'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
  }

  const aiMod = aiOverviewQ.data?.modules?.credential || {}
  const aiCounts = aiMod.ai || {}
  const aiVerdicts: Record<string, number> = aiCounts.verdicts || {}
  const aiStates: Record<string, number> = aiCounts.states || {}
  const activeRun = (aiOverviewQ.data?.active_runs || []).find((r: any) => r.module === 'credential')
  const lastRun = (aiOverviewQ.data?.runs || []).find((r: any) => r.module === 'credential')

  const setAiFilter = (kind: 'all' | 'verdict' | 'state', value?: string) => {
    if (kind === 'all') setFilters((f) => ({ ...f, ai_state: '', ai_verdict: '', offset: 0 }))
    else if (kind === 'verdict') setFilters((f) => ({ ...f, ai_state: '', ai_verdict: value || '', offset: 0 }))
    else setFilters((f) => ({ ...f, ai_verdict: '', ai_state: value || '', offset: 0 }))
  }

  const items: any[] = credentials.data?.items || []
  const total = credentials.data?.total || 0
  const hasNext = filters.offset + limit < total

  return (
    <div className="space-y-4">
      <Card padding="sm" className="space-y-2 border-line bg-surface-1">
        <div className="font-medium">先判断位置，再决定是否处置</div>
        <div className="grid gap-2 text-xs text-muted sm:grid-cols-3">
          <p><strong className="text-foreground">常规 SSH 密钥</strong><br />用户的 .ssh 私钥通常是正常凭据，重点核对权限和是否被复制。</p>
          <p><strong className="text-foreground">需人工复核</strong><br />源码、证书或历史记录不代表当前泄露，先复扫和核对来源。</p>
          <p><strong className="text-foreground">异常位置</strong><br />出现在预期目录之外的私钥风险更高；隔离只止损，不代表已轮换。</p>
        </div>
      </Card>

      <Card padding="sm" className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium">凭据扫描覆盖</span>
          {coverage ? (
            <Badge variant={coverage.complete && !coverage.truncated ? 'ok' : 'warn'}>
              {coverage.complete && !coverage.truncated ? '完整' : '不完整'}
            </Badge>
          ) : <Badge variant="warn">尚未复扫</Badge>}
          <div className="ml-auto flex items-center gap-2 flex-wrap">
            <Button size="sm" variant="outline" loading={analyzeBatch.isPending}
              disabled={!!activeRun}
              onClick={() => analyzeBatch.mutate()}
              title="用平台 AI 评估当前仍存在的凭据条目（只写本地建议）">
              {activeRun ? <Loader2 size={13} className="mr-1 animate-spin" /> : <Sparkles size={13} className="mr-1" />}
              AI 评估未评估
            </Button>
            <Button size="sm" variant="ghost" disabled={scanning || scan.isPending}
              onClick={() => scan.mutate()}>
              <RefreshCw size={14} className={`mr-1 ${scanning ? 'animate-spin' : ''}`} />
              {scanning ? '后台扫描中…' : '复扫凭据'}
            </Button>
          </div>
        </div>
        {coverage ? (
          <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted">
            <span>范围：{coverage.scope}</span>
            <span>最近开始：{formatDatetime(String(coverage.started_at))}</span>
            <span>已读 {coverage.files_read}/{coverage.files_visited} 个文件</span>
            <span>跳过 {coverage.skipped_files} 个</span>
          </div>
        ) : (
          <p className="text-xs text-muted">
            {summary?.historical ?? 0} 条为旧库存迁移，仅表示曾发现，不能据此判断现在仍存在。复扫后才更新存在状态。
          </p>
        )}
        {coverage?.detail && <p className="text-xs text-warn break-all">{coverage.detail}</p>}
        {scan.error && <p className="text-xs text-bad">{errorText(scan.error)}</p>}
        <div className="text-xs text-muted flex items-center gap-3 flex-wrap">
          {activeRun ? (
            <span className="text-ink inline-flex items-center gap-1">
              <Loader2 size={12} className="animate-spin" />AI 评估中 {activeRun.done}/{activeRun.total || '—'}
            </span>
          ) : lastRun ? (
            <span>上次 AI 评估：{runStatusLabel(lastRun.status)}
              {lastRun.total ? ` · ${lastRun.ok} 成功 / ${lastRun.failed} 失败` : ''}
              {lastRun.finished_at ? ` · ${formatDatetime(new Date(lastRun.finished_at * 1000).toISOString())}` : ''}
            </span>
          ) : <span>尚无 AI 评估记录</span>}
        </div>
      </Card>

      <div className="grid gap-3 grid-cols-2 lg:grid-cols-4">
        <Card padding="sm"><div className="text-xs text-muted">历史总条目</div><div className="text-2xl tnum">{summary?.total ?? '—'}</div></Card>
        <Card padding="sm"><div className="text-xs text-muted">当前仍存在</div><div className="text-2xl tnum text-warn">{summary?.present ?? '—'}</div></Card>
        <Card padding="sm"><div className="text-xs text-muted">已确认移除</div><div className="text-2xl tnum">{summary?.missing ?? '—'}</div></Card>
        <Card padding="sm"><div className="text-xs text-muted">隔离失败</div><div className="text-2xl tnum text-bad">{summary?.quarantine_failed ?? '—'}</div></Card>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Input value={filters.q} onChange={(e) => update('q', e.target.value)}
          placeholder="搜索引用、组或路径…" className="w-56" />
        <Input value={filters.group} onChange={(e) => update('group', e.target.value)}
          placeholder="组" className="w-32" />
        <Select value={filters.state} onChange={(v) => update('state', v)}
          options={[{ value: '', label: '全部存在状态' }, { value: 'present', label: '仍存在' },
            { value: 'missing', label: '已移除' }, { value: 'needs_review', label: '待复核' }]} />
        <Select value={filters.risk} onChange={(v) => update('risk', v)}
          options={[{ value: '', label: '全部风险分类' }, { value: 'review', label: '异常位置，需复核' },
            { value: 'expected', label: '常规 SSH 密钥' }]} />
        <Select value={filters.disposition} onChange={(v) => update('disposition', v)}
          options={[{ value: '', label: '全部处置' }, ...Object.entries(dispositionLabel).map(([value, label]) => ({ value, label }))]} />
        <Input value={filters.key_type} onChange={(e) => update('key_type', e.target.value)}
          placeholder="密钥类型" className="w-32" />
        <Button variant="ghost" size="sm" onClick={() => credentials.refetch()}>
          <RefreshCw size={14} className="mr-1" />刷新
        </Button>
      </div>

      <div className="flex items-center gap-1.5 flex-wrap">
        <span className="text-xs text-muted mr-1">AI 评估</span>
        <button onClick={() => setAiFilter('all')}
          className={`px-2 py-1 rounded-xs text-xs border transition-colors ${!filters.ai_state && !filters.ai_verdict ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
          全部
        </button>
        {CRED_VERDICTS.map((v) => (
          <button key={v.value} onClick={() => setAiFilter('verdict', v.value)}
            className={`px-2 py-1 rounded-xs text-xs border transition-colors inline-flex items-center gap-1 ${filters.ai_verdict === v.value ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
            {v.label}<span className="tnum opacity-70">{aiVerdicts[v.value] || 0}</span>
          </button>
        ))}
        <button onClick={() => setAiFilter('state', 'unanalyzed')}
          className={`px-2 py-1 rounded-xs text-xs border transition-colors ${filters.ai_state === 'unanalyzed' ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
          未评估
        </button>
        {!!aiStates.failed && (
          <button onClick={() => setAiFilter('state', 'failed')}
            className={`px-2 py-1 rounded-xs text-xs border transition-colors ${filters.ai_state === 'failed' ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
            评估失败 <span className="tnum opacity-70">{aiStates.failed}</span>
          </button>
        )}
      </div>

      <section className="space-y-2">
        <h2 className="font-medium flex items-center gap-2"><KeyRound size={16} />凭据暴露</h2>
        {credentials.error && <p className="text-sm text-bad">{errorText(credentials.error)}</p>}
        {credentials.isLoading ? <EmptyState title="加载中" /> : items.length === 0 ? (
          <EmptyState icon={<ShieldCheck size={30} />} title="暂无匹配的暴露记录"
            description="调整过滤条件后重试。" />
        ) : (
          <Card padding="none">
            <div className="divide-y divide-line">
              {items.map((e) => {
                const ai: AiAssessment | null = e.ai || null
                const done = ai?.state === 'done' && ai?.verdict
                return (
                  <button key={e.location_id}
                    onClick={() => setSelected(String(e.location_id))}
                    className="flex min-h-[44px] w-full items-start gap-3 p-3 text-left hover:bg-surface-2 transition-colors">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <Badge variant={e.state === 'present' ? 'bad' : 'muted'}>
                          {stateLabel[e.state] ?? e.state}
                        </Badge>
                        <span className="font-medium text-ink">{e.group || e.scope_name || '—'}</span>
                        <span className="min-w-0 truncate text-xs text-muted font-mono">
                          {e.path}{e.line ? `:${e.line}` : ''}
                        </span>
                        <Badge variant={e.risk === 'review' ? 'warn' : 'muted'}>{e.risk_label}</Badge>
                        {e.historical && <Badge variant="muted">历史</Badge>}
                        {e.disposition && (
                          <Badge variant="muted">{dispositionLabel[e.disposition] ?? e.disposition}</Badge>
                        )}
                        {e.quarantine_id && (
                          <Badge variant={quarantineEffectTone(e.quarantine_effect ?? '')}>
                            {quarantineEffectLabel(e.quarantine_effect ?? '')}
                          </Badge>
                        )}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-2">
                        {done ? (
                          <Badge variant={verdictTone('credential', ai!.verdict) as any}>
                            AI · {verdictLabel('credential', ai!.verdict)}
                            {typeof ai!.confidence === 'number' ? ` ${Math.round(ai!.confidence * 100)}%` : ''}
                          </Badge>
                        ) : ai?.state === 'failed' ? (
                          <Badge variant="bad">AI 评估失败</Badge>
                        ) : (
                          <Badge variant="muted">AI 未评估</Badge>
                        )}
                        <span className="text-xs text-muted">{e.key_type}</span>
                        {ai?.reason && done && (
                          <span className="text-xs text-muted line-clamp-1">依据：{ai.reason}</span>
                        )}
                      </div>
                    </div>
                    <ChevronRight size={16} className="text-muted shrink-0 mt-1" />
                  </button>
                )
              })}
            </div>
          </Card>
        )}
        {credentials.data && (
          <div className="flex items-center justify-between text-sm">
            <span className="text-muted">共 {total} 条</span>
            <div className="flex gap-2">
              <Button variant="ghost" size="sm"
                disabled={filters.offset === 0 || credentials.isFetching}
                onClick={() => setFilters((f) => ({ ...f, offset: Math.max(0, f.offset - limit) }))}>上一页</Button>
              <Button variant="ghost" size="sm"
                disabled={!hasNext || credentials.isFetching}
                onClick={() => setFilters((f) => ({ ...f, offset: f.offset + limit }))}>下一页</Button>
            </div>
          </div>
        )}
      </section>

      <section className="space-y-2">
        <h2 className="font-medium flex items-center gap-2">
          <LockKeyhole size={16} />隔离记录与日志
        </h2>
        {quarantines.error && <p className="text-sm text-bad">{errorText(quarantines.error)}</p>}
        {(quarantines.data?.items || []).map((q: any) => (
          <QuarantineJournal key={q.id} q={q} />
        ))}
      </section>

      {selected && (
        <CredentialReviewPanel locationId={selected} onClose={() => {
          setSelected(null)
          invalidateAll()
        }} />
      )}
    </div>
  )
}
