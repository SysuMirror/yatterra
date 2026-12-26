import { useEffect, useRef } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Bot, HardDrive, Loader2, RefreshCw, ScanSearch, Sparkles } from 'lucide-react'
import { Drawer } from '@/components/ui/Drawer'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { AiReviewChat } from '@/components/security/AiReviewChat'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'
import {
  SEVERITY_LABEL, SEVERITY_TONE, verdictLabel, verdictTone,
  type AiAssessment,
} from '@/lib/security/ai'

function errMsg(e: any): string { return e?.message || e?.error || '操作失败' }
function asText(v: any, fb = ''): string {
  if (v == null) return fb
  if (typeof v === 'string') return v || fb
  try { return JSON.stringify(v) } catch { return fb }
}
function riskTone(level?: string): 'bad' | 'warn' | 'muted' {
  if (level === 'high') return 'bad'
  if (level === 'medium') return 'warn'
  return 'muted'
}

export function PodReviewPanel({ pod, onClose, onViewStatic }: {
  pod: string
  onClose: () => void
  onViewStatic?: (pod: string) => void
}) {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const enc = encodeURIComponent(pod)
  const autoTried = useRef(false)
  useEffect(() => { autoTried.current = false }, [pod])

  const reviewQ = useQuery<any>({
    queryKey: ['security-ai-pod-review', pod],
    queryFn: () => api.get(`/security/ai/pod/${enc}/review`),
  })
  const review = reviewQ.data
  const item = review?.item
  const prof = item?.profile || {}
  const ai: AiAssessment | null = review?.ai || null
  const aiData = ai?.data || {}

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-ai-pod-review', pod] })
    qc.invalidateQueries({ queryKey: ['patrol'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
    qc.invalidateQueries({ queryKey: ['scan-findings'] })
  }

  const analyzeMut = useMutation({
    mutationFn: (force: boolean) => api.post(
      `/security/ai/pod/${enc}/analyze`, { force }, { timeoutMs: 120_000 }),
    onSuccess: () => invalidate(),
    onError: (e: any) => { toast({ type: 'error', message: errMsg(e) }); invalidate() },
  })

  useEffect(() => {
    if (reviewQ.isSuccess && review && !review.ai && !autoTried.current && !analyzeMut.isPending) {
      autoTried.current = true
      analyzeMut.mutate(false)
    }
  }, [reviewQ.isSuccess, review?.ai, analyzeMut.isPending])

  const rescanMut = useMutation({
    mutationFn: () => api.post(`/pods/${enc}/profile/scan`, {}, { timeoutMs: 180_000 }),
    onSuccess: () => {
      toast({ type: 'success', message: `${pod} 巡检完成` })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const hygiene: string[] = Array.isArray(prof?.hygiene?.findings) ? prof.hygiene.findings : []
  const procTop: any[] = Array.isArray(prof?.proc?.top) ? prof.proc.top : []
  const changes: any[] = Array.isArray(prof?.changes) ? prof.changes : []
  const concerns: any[] = Array.isArray(aiData.concerns) ? aiData.concerns : []
  const actions: string[] = Array.isArray(aiData.suggested_actions) ? aiData.suggested_actions : []
  const findings: any[] = item?.findings || []
  const sec = prof?.sec || {}

  return (
    <Drawer open onClose={onClose} side="right"
      width="w-[min(1120px,calc(100vw-1rem))]"
      title={`Pod 巡逻与画像 · ${pod}`}>
      {reviewQ.isLoading ? (
        <div className="py-10 flex items-center gap-2 text-sm text-muted">
          <Loader2 size={14} className="animate-spin" />加载中…
        </div>
      ) : reviewQ.isError || !review ? (
        <div className="py-6 text-sm text-bad">加载失败：{errMsg(reviewQ.error)}</div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_340px] gap-4 items-start">
          <div className="space-y-4 min-w-0">
            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="font-medium text-ink">{pod}</span>
                {prof.risk_level && (
                  <Badge variant={riskTone(prof.risk_level)}>画像风险 {prof.risk_level}</Badge>
                )}
                {sec.ts && (
                  <Badge variant="muted">
                    安全审查 候选 {sec.candidates ?? 0} · 复核 {sec.verified ?? 0} · 新发现 {sec.new ?? 0}
                  </Badge>
                )}
                {prof.last_scan && (
                  <span className="text-xs text-muted ml-auto">画像更新 {formatDatetime(prof.last_scan)}</span>
                )}
              </div>
              {prof.purpose && <div className="text-sm text-ink-2">{prof.purpose}</div>}
              <div className="grid gap-1.5 text-xs text-muted sm:grid-cols-2">
                {prof.stack && <div><span className="text-muted">技术栈：</span>{asText(prof.stack)}</div>}
                {prof.entrypoints && <div><span className="text-muted">入口：</span>{asText(prof.entrypoints)}</div>}
                {prof.modules && <div className="sm:col-span-2"><span className="text-muted">主要模块：</span>{asText(prof.modules)}</div>}
              </div>
              {prof.last_change_summary && (
                <div className="text-sm text-ink-2 rounded-xs bg-surface-2 p-2">{prof.last_change_summary}</div>
              )}
              {prof.risk && (
                <div className="text-xs text-warn whitespace-pre-wrap break-words">画像风险：{asText(prof.risk)}</div>
              )}
              {prof.deep_notes && (
                <details className="text-xs">
                  <summary className="cursor-pointer text-muted">深度巡检笔记</summary>
                  <pre className="mt-1 whitespace-pre-wrap break-words rounded-xs bg-surface-2 p-2 max-h-56 overflow-y-auto">{asText(prof.deep_notes)}</pre>
                </details>
              )}
              <div className="grid gap-2 sm:grid-cols-2">
                <div className="rounded-xs border border-line p-2 text-xs">
                  <div className="text-muted flex items-center gap-1 mb-1"><HardDrive size={12} />资源卫生</div>
                  <div className="mb-1">home {Math.round((prof?.hygiene?.home_mb || 0) / 1024)}G</div>
                  {hygiene.length === 0 ? <Badge variant="ok">卫生 OK</Badge> : (
                    <div className="space-y-1">
                      {hygiene.map((h, i) => (
                        <div key={i} className="text-warn flex items-start gap-1">
                          <AlertTriangle size={11} className="mt-0.5 shrink-0" />
                          <span className="break-all">{h}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
                <div className="rounded-xs border border-line p-2 text-xs">
                  <div className="text-muted mb-1">进程（CPU 前 {procTop.length}）</div>
                  {procTop.length === 0 ? <span className="text-muted">暂无</span> : (
                    <div className="flex flex-wrap gap-x-2 gap-y-1">
                      {procTop.map((t, i) => (
                        <span key={i} className="tnum">{asText(t.comm)}({asText(t.cpu)}%)</span>
                      ))}
                    </div>
                  )}
                  {prof?.proc?.ts && <div className="text-muted mt-1">{formatDatetime(prof.proc.ts)}</div>}
                </div>
              </div>
              {changes.length > 0 && (
                <details className="text-xs">
                  <summary className="cursor-pointer text-muted">最近变更（{changes.length}）</summary>
                  <div className="mt-1.5 space-y-1">
                    {changes.slice(0, 10).map((c, i) => (
                      <div key={i} className="border-l-2 border-line pl-2">
                        <div className="text-muted">{c.ts} · +{c.added ?? 0} ~{c.modified ?? 0} -{c.removed ?? 0}</div>
                        <div className="text-ink-2 break-words">{c.summary}</div>
                      </div>
                    ))}
                  </div>
                </details>
              )}
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <Bot size={15} className="text-muted" />
                <span className="text-sm font-medium text-ink">AI 评估</span>
                {ai?.state === 'done' && ai.verdict && (
                  <Badge variant={verdictTone('pod', ai.verdict) as any}>
                    {verdictLabel('pod', ai.verdict)}
                  </Badge>
                )}
                {ai?.state === 'done' && ai.severity && (
                  <Badge variant={SEVERITY_TONE[ai.severity] || 'muted'}>
                    {SEVERITY_LABEL[ai.severity] || ai.severity}
                  </Badge>
                )}
                {typeof ai?.confidence === 'number' && ai?.state === 'done' && (
                  <span className="text-xs text-muted tnum">置信度 {Math.round((ai.confidence || 0) * 100)}%</span>
                )}
                {ai?.analyzed_at && ai?.state === 'done' && (
                  <span className="text-[11px] text-muted">
                    {formatDatetime(new Date(ai.analyzed_at * 1000).toISOString())}
                  </span>
                )}
                <Button size="sm" variant="outline" className="ml-auto"
                  loading={analyzeMut.isPending}
                  onClick={() => analyzeMut.mutate(true)}>
                  <Sparkles size={13} className="mr-1" />{ai ? '重新评估' : '开始评估'}
                </Button>
              </div>
              {analyzeMut.isPending && !ai && (
                <div className="text-xs text-muted flex items-center gap-1.5">
                  <RefreshCw size={12} className="animate-spin" />AI 正在评估 Pod 画像…
                </div>
              )}
              {ai?.state === 'failed' && (
                <div className="text-xs text-bad">评估失败：{ai.error || 'LLM 调用失败'}</div>
              )}
              {ai?.verdict && (
                <div className="space-y-2">
                  {aiData.summary && <div className="text-sm text-ink font-medium">{aiData.summary}</div>}
                  {ai.reason && <div className="text-sm text-ink-2 whitespace-pre-wrap break-words">依据：{ai.reason}</div>}
                  {ai.advice && (
                    <div className="rounded-xs bg-surface-2 p-2 text-xs text-ink-2 whitespace-pre-wrap break-words">
                      <div className="text-muted mb-0.5">总体建议</div>{ai.advice}
                    </div>
                  )}
                  {concerns.length > 0 && (
                    <div className="space-y-1.5">
                      <div className="text-xs text-muted">关注点</div>
                      {concerns.map((c, i) => (
                        <div key={i} className="rounded-xs border border-line p-2 text-xs space-y-0.5">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <Badge variant={SEVERITY_TONE[c.severity] || 'muted'}>
                              {SEVERITY_LABEL[c.severity] || c.severity}
                            </Badge>
                            <span className="font-medium text-ink">{c.title}</span>
                          </div>
                          {c.detail && <div className="text-muted break-words">{c.detail}</div>}
                          {c.suggestion && <div className="text-ink-2 break-words">建议：{c.suggestion}</div>}
                        </div>
                      ))}
                    </div>
                  )}
                  {actions.length > 0 && (
                    <div className="text-xs text-muted">
                      <div className="mb-0.5">建议动作</div>
                      <ul className="list-disc pl-4 space-y-0.5">
                        {actions.map((a, i) => <li key={i}>{a}</li>)}
                      </ul>
                    </div>
                  )}
                </div>
              )}
              {!ai && !analyzeMut.isPending && (
                <div className="text-xs text-muted">尚未评估，点击“开始评估”让平台 AI 综合画像与发现给出建议。</div>
              )}
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-sm font-medium text-ink">关联静态发现</span>
                <span className="text-xs text-muted">开放 {item?.findings_total ?? 0} 条</span>
              </div>
              {findings.length === 0 ? (
                <div className="text-xs text-muted">该 Pod 暂无开放的静态发现。</div>
              ) : (
                <div className="divide-y divide-line rounded-xs border border-line">
                  {findings.slice(0, 15).map((f) => (
                    <div key={f.fingerprint} className="p-2 text-xs flex items-start gap-2">
                      <Badge variant={SEVERITY_TONE[f.severity] || 'muted'}>
                        {SEVERITY_LABEL[f.severity] || f.severity}
                      </Badge>
                      <div className="min-w-0 flex-1">
                        <div className="text-ink break-words">{f.title}</div>
                        <div className="text-muted font-mono break-all">
                          {f.file}{f.line ? `:${f.line}` : ''}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="text-sm font-medium text-ink">动作</div>
              <div className="flex items-center gap-2 flex-wrap">
                <Button size="sm" loading={rescanMut.isPending}
                  onClick={() => rescanMut.mutate()}>
                  <ScanSearch size={13} className="mr-1" />立即巡检（含 L2/L3）
                </Button>
                {onViewStatic && (
                  <Button size="sm" variant="outline" onClick={() => onViewStatic(pod)}>
                    查看该 Pod 静态检查
                  </Button>
                )}
                <span className="text-xs text-muted">巡检为同步执行，可能耗时较久；AI 评估只写本地建议。</span>
              </div>
            </section>
          </div>

          <AiReviewChat module="pod" itemId={pod} chat={review.chat || []}
            onChanged={invalidate}
            hint="问 AI 这个 Pod 的画像、风险点和建议动作。" />
        </div>
      )}
    </Drawer>
  )
}
