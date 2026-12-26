import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  ScanSearch, RefreshCw, Activity, HardDrive, AlertTriangle, Sparkles,
  Loader2, ChevronRight, ShieldCheck,
} from 'lucide-react'
import { MetricCard } from '@/components/domain/MetricCard'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { EmptyState } from '@/components/ui/EmptyState'
import { PodReviewPanel } from '@/components/scan/PodReviewPanel'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'
import {
  VERDICT_LABEL, verdictLabel, verdictTone, runStatusLabel,
  type AiAssessment,
} from '@/lib/security/ai'

function asText(v: any, fallback = ''): string {
  if (v == null) return fallback
  if (typeof v === 'string') return v || fallback
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  try { return JSON.stringify(v) } catch { return fallback }
}
function errMsg(e: any): string { return e?.message || e?.error || '操作失败' }

const POD_VERDICTS = ['healthy', 'watch', 'needs_action', 'critical']

export function PatrolPanel({ onViewStatic }: { onViewStatic?: (pod: string) => void }) {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const [q, setQ] = useState('')
  const [aiState, setAiState] = useState('')
  const [aiVerdict, setAiVerdict] = useState('')
  const [selectedPod, setSelectedPod] = useState<string | null>(null)
  const [podsExpanded, setPodsExpanded] = useState(false)
  const PODS_LIMIT = 18

  const { data, isLoading, error } = useQuery<any>({
    queryKey: ['patrol', q],
    queryFn: () => {
      const p = new URLSearchParams()
      if (q) p.set('q', q)
      return api.get(`/security/patrol?${p.toString()}`)
    },
    staleTime: 15_000,
    refetchInterval: 20_000,
  })
  const aiOverviewQ = useQuery<any>({
    queryKey: ['security-ai-overview'],
    queryFn: () => api.get('/security/ai/overview'),
    refetchInterval: 6_000,
  })

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['patrol'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
    qc.invalidateQueries({ queryKey: ['security-ai-pod-review'] })
    qc.invalidateQueries({ queryKey: ['scan-findings'] })
  }

  const scanPod = useMutation({
    mutationFn: (pod: string) => api.post(
      `/pods/${encodeURIComponent(pod)}/profile/scan`, {}, { timeoutMs: 180_000 }),
    onSuccess: (_r: any, pod: string) => {
      toast({ type: 'success', message: `${pod} 巡检完成` })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const analyzeBatch = useMutation({
    mutationFn: () => api.post('/security/ai/pod/run', { limit: 100 }),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: `已入队 Pod AI 评估（run ${r?.run?.id || '—'}）` })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const allPods: any[] = data?.pods || []
  const hygiene = (p: any): string[] => Array.isArray(p.hygiene) ? p.hygiene : []
  const matchesAi = (p: any): boolean => {
    const ai: AiAssessment | null = p.ai || null
    if (aiState === 'unanalyzed') return !ai || !ai.state || ai.state === 'new'
    if (aiState === 'failed') return ai?.state === 'failed'
    if (aiVerdict) return ai?.state === 'done' && ai.verdict === aiVerdict
    return true
  }
  const pods = allPods.filter(matchesAi)
  const visiblePods = podsExpanded ? pods : pods.slice(0, PODS_LIMIT)
  const flagged = allPods.filter((p: any) => hygiene(p).length > 0).length
  const totalHomeGb = Math.round(allPods.reduce((a: number, p: any) => a + (p.home_mb || 0), 0) / 1024)

  const aiMod = aiOverviewQ.data?.modules?.pod || {}
  const aiCounts = aiMod.ai || {}
  const aiVerdicts: Record<string, number> = aiCounts.verdicts || {}
  const aiStates: Record<string, number> = aiCounts.states || {}
  const activeRun = (aiOverviewQ.data?.active_runs || []).find((r: any) => r.module === 'pod')
  const lastRun = (aiOverviewQ.data?.runs || []).find((r: any) => r.module === 'pod')

  const setAiFilter = (kind: 'all' | 'verdict' | 'state', value?: string) => {
    if (kind === 'all') { setAiState(''); setAiVerdict('') }
    else if (kind === 'verdict') { setAiState(''); setAiVerdict(value || '') }
    else { setAiVerdict(''); setAiState(value || '') }
  }

  return (
    <div className="space-y-4">
      <div id="patrol-overview" className="grid grid-cols-2 lg:grid-cols-4 gap-3 scroll-mt-20">
        <MetricCard size="sm" icon={<Activity size={15} />} label="巡检 Pod" value={allPods.length} color="accent" />
        <MetricCard size="sm" icon={<HardDrive size={15} />} label="home 总量" value={`${totalHomeGb}G`} color={totalHomeGb > 500 ? 'bad' : 'ok'} />
        <MetricCard size="sm" icon={<AlertTriangle size={15} />} label="资源卫生告警" value={flagged} color={flagged ? 'warn' : 'ok'} />
        <MetricCard size="sm" icon={<ShieldCheck size={15} />} label="AI 需关注/处置"
          value={(aiVerdicts.watch || 0) + (aiVerdicts.needs_action || 0) + (aiVerdicts.critical || 0)}
          color={((aiVerdicts.needs_action || 0) + (aiVerdicts.critical || 0)) ? 'bad' : (aiVerdicts.watch ? 'warn' : 'ok')} />
      </div>

      <Card padding="sm" className="space-y-2.5">
        <div className="flex items-center gap-2 flex-wrap">
          <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="按 Pod 名过滤…" className="w-52" />
          <Button variant="ghost" size="sm" onClick={() => invalidate()}>
            <RefreshCw size={14} className="mr-1" />刷新
          </Button>
          <Button size="sm" variant="outline" loading={analyzeBatch.isPending}
            disabled={!!activeRun}
            onClick={() => analyzeBatch.mutate()}
            title="用平台 AI 评估尚未评估/已变更的 Pod 画像（只写本地建议）">
            {activeRun ? <Loader2 size={13} className="mr-1 animate-spin" /> : <Sparkles size={13} className="mr-1" />}
            AI 评估未评估
          </Button>
          <span className="ml-auto text-sm text-muted tnum">{pods.length} / {allPods.length} 个 Pod</span>
        </div>
        <div className="flex items-center gap-1.5 flex-wrap">
          <span className="text-xs text-muted mr-1">AI 评估</span>
          <button onClick={() => setAiFilter('all')}
            className={`px-2 py-1 rounded-xs text-xs border transition-colors ${!aiState && !aiVerdict ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
            全部
          </button>
          {POD_VERDICTS.map((v) => (
            <button key={v} onClick={() => setAiFilter('verdict', v)}
              className={`px-2 py-1 rounded-xs text-xs border transition-colors inline-flex items-center gap-1 ${aiVerdict === v ? 'border-accent/60 bg-surface-2 text-ink' : 'border-line text-muted hover:text-ink'}`}>
              {VERDICT_LABEL.pod[v] || v}
              <span className="tnum opacity-70">{aiVerdicts[v] || 0}</span>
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

      {error && <p className="text-sm text-bad">{errMsg(error)}</p>}
      {isLoading ? (
        <EmptyState icon={<ScanSearch size={32} />} title="加载中" description="读取巡检画像…" />
      ) : pods.length === 0 ? (
        <EmptyState icon={<ScanSearch size={32} />} title={allPods.length ? '没有匹配的 Pod' : '暂无巡检数据'}
          description={allPods.length ? '调整 AI 评估或搜索筛选条件。' : '后台巡检线程尚未建立画像,稍后自动刷新。'} />
      ) : (
        <div id="patrol-pods" className="space-y-2 scroll-mt-20">
          {visiblePods.map((p: any) => {
            const ai: AiAssessment | null = p.ai || null
            const done = ai?.state === 'done' && ai?.verdict
            return (
              <Card key={p.pod} padding="none">
                <div className="flex items-start gap-2 p-4 hover:bg-surface-2 transition-colors">
                  <button className="min-w-0 flex-1 text-left" onClick={() => setSelectedPod(p.pod)}>
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-medium text-ink">{p.pod}</span>
                      {p.risk_level && (
                        <Badge variant={p.risk_level === 'high' ? 'bad' : p.risk_level === 'medium' ? 'warn' : 'muted'}>
                          画像风险 {p.risk_level}
                        </Badge>
                      )}
                      {done ? (
                        <Badge variant={verdictTone('pod', ai!.verdict) as any}>
                          AI · {verdictLabel('pod', ai!.verdict)}
                          {typeof ai!.confidence === 'number' ? ` ${Math.round(ai!.confidence * 100)}%` : ''}
                        </Badge>
                      ) : ai?.state === 'failed' ? (
                        <Badge variant="bad">AI 评估失败</Badge>
                      ) : (
                        <Badge variant="muted">AI 未评估</Badge>
                      )}
                      {p.home_mb > 20 * 1024 && <Badge variant="warn" dot>home {Math.round(p.home_mb / 1024)}G</Badge>}
                      {hygiene(p).length === 0 && <Badge variant="ok" dot>卫生 OK</Badge>}
                      {p.sec?.new > 0 && <Badge variant="warn">L3 新发现 {p.sec.new}</Badge>}
                    </div>
                    {p.purpose && <div className="text-sm text-muted mt-1.5 line-clamp-2">{p.purpose}</div>}
                    {p.summary && <div className="text-xs text-muted mt-1 line-clamp-1">最近: {p.summary}</div>}
                    {ai?.reason && done && (
                      <div className="text-xs text-muted mt-1 line-clamp-1">AI 依据：{ai.reason}</div>
                    )}
                    {Array.isArray(p.proc_top) && p.proc_top.length > 0 && (
                      <div className="mt-2 text-xs text-muted flex items-center gap-1.5 flex-wrap">
                        <Activity size={12} />
                        {p.proc_top.map((t: any, i: number) => (
                          <span key={i} className="tnum">{asText(t.comm)}({asText(t.cpu)}%)</span>
                        ))}
                        {p.proc_ts && <span className="text-muted/70">· {formatDatetime(p.proc_ts)}</span>}
                      </div>
                    )}
                    {hygiene(p).length > 0 && (
                      <div className="mt-2 space-y-1">
                        {hygiene(p).map((f: string, i: number) => (
                          <div key={i} className="text-xs text-warn flex items-start gap-1.5">
                            <AlertTriangle size={12} className="mt-0.5 shrink-0" />
                            <span className="break-all">{f}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </button>
                  <div className="flex flex-col items-end gap-1.5 shrink-0">
                    {p.last_scan && <span className="text-xs text-muted">{formatDatetime(p.last_scan)}</span>}
                    <Button variant="ghost" size="sm"
                      disabled={scanPod.isPending}
                      title="对该 Pod 立即跑一次巡检（含 L2/L3 LLM 审查）"
                      onClick={() => scanPod.mutate(p.pod)}>
                      <ScanSearch size={14} className="mr-1" />立即巡检
                    </Button>
                    {onViewStatic && (
                      <Button variant="ghost" size="sm"
                        onClick={() => onViewStatic(p.pod)}>
                        静态检查
                      </Button>
                    )}
                    <Button variant="ghost" size="sm" onClick={() => setSelectedPod(p.pod)}>
                      详情<ChevronRight size={13} className="ml-0.5" />
                    </Button>
                  </div>
                </div>
              </Card>
            )
          })}
          {!podsExpanded && pods.length > PODS_LIMIT && (
            <div className="flex items-center justify-center pt-1">
              <Button variant="ghost" size="sm" onClick={() => setPodsExpanded(true)}>
                展开全部（{pods.length} 个 Pod）
              </Button>
            </div>
          )}
        </div>
      )}

      {selectedPod && (
        <PodReviewPanel pod={selectedPod} onClose={() => setSelectedPod(null)}
          onViewStatic={onViewStatic} />
      )}
    </div>
  )
}
