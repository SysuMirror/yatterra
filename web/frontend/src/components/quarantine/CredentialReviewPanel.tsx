import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Bot, ClipboardCopy, Loader2, LockKeyhole, RefreshCw, Sparkles,
} from 'lucide-react'
import { Drawer } from '@/components/ui/Drawer'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { AiReviewChat } from '@/components/security/AiReviewChat'
import { QuarantineWizard } from '@/components/quarantine/QuarantineParts'
import {
  quarantineApi, quarantineEffectLabel, quarantineEffectTone,
} from '@/lib/security/quarantine'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'
import {
  DISPOSITION_LABEL, DISPOSITION_TONE, SEVERITY_LABEL, SEVERITY_TONE,
  verdictLabel, verdictTone, type AiAssessment,
} from '@/lib/security/ai'

const stateLabel: Record<string, string> = { present: '仍存在', missing: '已移除', needs_review: '待复核' }
function errMsg(e: any): string { return e?.message || e?.error || '操作失败' }

export function CredentialReviewPanel({ locationId, onClose }: {
  locationId: string
  onClose: () => void
}) {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const enc = encodeURIComponent(locationId)
  const autoTried = useRef(false)
  useEffect(() => { autoTried.current = false }, [locationId])

  const [reason, setReason] = useState('')
  const [rotationTime, setRotationTime] = useState('')
  const [rotationNote, setRotationNote] = useState('')
  const [quarantine, setQuarantine] = useState(false)

  const reviewQ = useQuery<any>({
    queryKey: ['security-ai-credential-review', locationId],
    queryFn: () => api.get(`/security/ai/credential/${enc}/review`),
  })
  const review = reviewQ.data
  const item = review?.item
  const ai: AiAssessment | null = review?.ai || null
  const aiData = ai?.data || {}

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-ai-credential-review', locationId] })
    qc.invalidateQueries({ queryKey: ['security-credentials'] })
    qc.invalidateQueries({ queryKey: ['security-quarantines'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
  }

  const analyzeMut = useMutation({
    mutationFn: (force: boolean) => api.post(
      `/security/ai/credential/${enc}/analyze`, { force }, { timeoutMs: 120_000 }),
    onSuccess: () => invalidate(),
    onError: (e: any) => { toast({ type: 'error', message: errMsg(e) }); invalidate() },
  })

  useEffect(() => {
    if (reviewQ.isSuccess && review && !review.ai && !autoTried.current && !analyzeMut.isPending) {
      autoTried.current = true
      analyzeMut.mutate(false)
    }
  }, [reviewQ.isSuccess, review?.ai, analyzeMut.isPending])

  const disposition = useMutation({
    mutationFn: (value: 'acknowledged' | 'false_positive' | 'rotated') => quarantineApi.disposition(locationId, {
      disposition: value,
      reason: value === 'rotated' && rotationNote.trim() ? `${reason.trim()}\n${rotationNote.trim()}` : reason.trim(),
      expected_version: item?.version ?? 2,
      ...(value === 'rotated' ? { rotated_at: new Date(rotationTime).toISOString() } : {}),
    }),
    onSuccess: (_d: any, value: 'acknowledged' | 'false_positive' | 'rotated') => {
      toast({ type: 'success', message: `已标记为${DISPOSITION_LABEL[value] || value}` })
      setReason(''); setRotationTime(''); setRotationNote('')
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const locations: any[] = item ? [item, ...(review?.locations || [])] : []
  const copyLocations = async () => {
    const value = locations.map((l: any) => `${l.path}${l.line ? `:${l.line}` : ''}`).join('\n')
    if (value) await navigator.clipboard.writeText(value)
  }
  const events: any[] = review?.events || []
  const riskFactors: string[] = Array.isArray(aiData.risk_factors) ? aiData.risk_factors : []
  const nextSteps: string[] = Array.isArray(aiData.next_steps) ? aiData.next_steps : []
  const exposureForWizard = item ? {
    ...item,
    exposure_id: item.exposure_id || item.credential_id,
  } : null

  return (
    <Drawer open onClose={onClose} side="right"
      width="w-[min(1120px,calc(100vw-1rem))]"
      title={`暴露与隔离 · ${item?.title || locationId.slice(0, 10)}`}>
      {reviewQ.isLoading ? (
        <div className="py-10 flex items-center gap-2 text-sm text-muted">
          <Loader2 size={14} className="animate-spin" />加载中…
        </div>
      ) : reviewQ.isError || !review || !item ? (
        <div className="py-6 text-sm text-bad">加载失败：{errMsg(reviewQ.error)}</div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_340px] gap-4 items-start">
          <div className="space-y-4 min-w-0">
            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="font-medium text-ink break-all">{item.title}</div>
              <div className="text-xs text-muted font-mono break-all">{item.credential_ref}</div>
              <div className="flex flex-wrap gap-1.5">
                <Badge variant={item.risk === 'review' ? 'bad' : 'muted'}>{item.risk_label}</Badge>
                <Badge variant={item.state === 'present' ? 'bad' : 'muted'}>
                  {stateLabel[item.state] ?? item.state}
                </Badge>
                <Badge variant="muted">{item.key_type}</Badge>
                {item.encrypted && <Badge variant="ok">已加密</Badge>}
                {item.disposition && (
                  <Badge variant={DISPOSITION_TONE[item.disposition] || 'muted'}>
                    {DISPOSITION_LABEL[item.disposition] ?? item.disposition}
                  </Badge>
                )}
                {item.quarantine_id && (
                  <Badge variant={quarantineEffectTone(item.quarantine_effect ?? '')}>
                    {quarantineEffectLabel(item.quarantine_effect ?? '')}
                  </Badge>
                )}
              </div>
              <div className="grid grid-cols-2 gap-3 text-sm">
                <div>
                  <div className="text-xs text-muted">组 / 范围</div>
                  {item.group || '—'} / {item.scope_name || item.scope_kind}
                </div>
                <div>
                  <div className="text-xs text-muted">首次 / 最近出现</div>
                  {formatDatetime(item.first_seen)}<br />{formatDatetime(item.last_seen)}
                </div>
                {item.missing_since && (
                  <div>
                    <div className="text-xs text-muted">移除时间</div>
                    {formatDatetime(item.missing_since)}
                  </div>
                )}
              </div>
              {item.advice && <p className="text-sm text-muted">{item.advice}</p>}
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <Bot size={15} className="text-muted" />
                <span className="text-sm font-medium text-ink">AI 评估</span>
                {ai?.state === 'done' && ai.verdict && (
                  <Badge variant={verdictTone('credential', ai.verdict) as any}>
                    {verdictLabel('credential', ai.verdict)}
                  </Badge>
                )}
                {ai?.state === 'done' && ai.severity && (
                  <Badge variant={SEVERITY_TONE[ai.severity] || 'muted'}>
                    风险 {SEVERITY_LABEL[ai.severity] || ai.severity}
                  </Badge>
                )}
                {typeof ai?.confidence === 'number' && ai?.state === 'done' && (
                  <span className="text-xs text-muted tnum">置信度 {Math.round((ai.confidence || 0) * 100)}%</span>
                )}
                {aiData.quarantine_recommended && (
                  <Badge variant="warn">建议隔离</Badge>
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
                  <RefreshCw size={12} className="animate-spin" />AI 正在评估该凭据暴露条目…
                </div>
              )}
              {ai?.state === 'failed' && (
                <div className="text-xs text-bad">评估失败：{ai.error || 'LLM 调用失败'}</div>
              )}
              {ai?.verdict && (
                <div className="space-y-2">
                  {ai.reason && <div className="text-sm text-ink-2 whitespace-pre-wrap break-words">依据：{ai.reason}</div>}
                  {ai.advice && (
                    <div className="rounded-xs bg-surface-2 p-2 text-xs text-ink-2 whitespace-pre-wrap break-words">
                      <div className="text-muted mb-0.5">下一步建议</div>{ai.advice}
                    </div>
                  )}
                  {riskFactors.length > 0 && (
                    <div className="text-xs text-muted">
                      <div className="mb-0.5">风险因素</div>
                      <ul className="list-disc pl-4 space-y-0.5">
                        {riskFactors.map((s, i) => <li key={i}>{s}</li>)}
                      </ul>
                    </div>
                  )}
                  {nextSteps.length > 0 && (
                    <div className="text-xs text-muted">
                      <div className="mb-0.5">建议步骤</div>
                      <ol className="list-decimal pl-4 space-y-0.5">
                        {nextSteps.map((s, i) => <li key={i}>{s}</li>)}
                      </ol>
                    </div>
                  )}
                  <div className="flex items-center gap-2 flex-wrap text-[11px] text-muted">
                    {aiData.suggested_disposition && (
                      <span>建议处置：{DISPOSITION_LABEL[aiData.suggested_disposition] || aiData.suggested_disposition}</span>
                    )}
                    {ai.model && <span className="font-mono">{ai.model}</span>}
                  </div>
                </div>
              )}
              {!ai && !analyzeMut.isPending && (
                <div className="text-xs text-muted">尚未评估，点击“开始评估”让平台 AI 基于脱敏元数据给出建议。</div>
              )}
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2">
                <h3 className="text-sm font-medium text-ink">位置</h3>
                <Button size="sm" variant="ghost" disabled={!locations.length} onClick={copyLocations}>
                  <ClipboardCopy size={13} className="mr-1" />复制位置
                </Button>
              </div>
              {locations.map((l, i) => (
                <div key={`${l.location_id}-${i}`} className="text-xs font-mono break-all rounded border border-line p-2">
                  {l.scope_name || l.group || l.scope_kind} · {l.path}{l.line ? `:${l.line}` : ''}
                  <span className="block font-sans text-muted">{stateLabel[l.state] || l.state}</span>
                </div>
              ))}
            </section>

            {events.length > 0 && (
              <section className="rounded-md border border-line p-4 space-y-2">
                <h3 className="text-sm font-medium text-ink">时间线</h3>
                {events.map((e, i) => (
                  <div key={e.id ?? i} className="border-l-2 border-line pl-3 text-sm">
                    <div className="text-xs text-muted">
                      {formatDatetime(e.ts)} · {e.kind}{e.actor ? ` · ${e.actor}` : ''}
                    </div>
                    {e.detail || e.reason}
                  </div>
                ))}
              </section>
            )}

            <section className="rounded-md border border-line p-4 space-y-3">
              <div className="text-sm font-medium text-ink">处置与隔离</div>
              {!quarantine ? (
                <>
                  <div className="space-y-3">
                    <div className="flex items-center gap-2">
                      <label className="block text-sm flex-1">处置原因（留痕）
                        <textarea value={reason} onChange={(e) => setReason(e.target.value)}
                          className="mt-1 min-h-20 w-full rounded-md border border-line bg-surface-0 p-2" />
                      </label>
                      {ai?.advice && (
                        <Button size="sm" variant="ghost" onClick={() => setReason(ai.advice || '')}
                          title="把 AI 建议填入处置原因（需确认）">采用 AI 建议</Button>
                      )}
                    </div>
                    <div className="grid gap-2 sm:grid-cols-2">
                      <label className="text-sm">轮换时间
                        <input type="datetime-local" value={rotationTime}
                          onChange={(e) => setRotationTime(e.target.value)}
                          className="mt-1 min-h-[44px] w-full rounded-md border border-line bg-surface-0 p-2" />
                      </label>
                      <label className="text-sm">轮换备注
                        <textarea value={rotationNote} onChange={(e) => setRotationNote(e.target.value)}
                          className="mt-1 min-h-20 w-full rounded-md border border-line bg-surface-0 p-2" />
                      </label>
                    </div>
                    <div className="flex flex-wrap gap-2">
                      <Button variant="ghost" disabled={!reason.trim() || disposition.isPending}
                        onClick={() => disposition.mutate('acknowledged')}>确认已知悉</Button>
                      <Button variant="ghost" disabled={!reason.trim() || disposition.isPending}
                        onClick={() => disposition.mutate('false_positive')}>标记误报</Button>
                      <Button variant="ghost"
                        disabled={!reason.trim() || !rotationTime || Number.isNaN(new Date(rotationTime).getTime()) || disposition.isPending}
                        onClick={() => disposition.mutate('rotated')}>标记已轮换</Button>
                      <Button variant="ghost" onClick={() => setQuarantine(true)}>
                        <LockKeyhole size={14} className="mr-1" />创建隔离
                      </Button>
                    </div>
                    {disposition.error && <p className="text-sm text-bad">{errMsg(disposition.error)}</p>}
                  </div>
                </>
              ) : exposureForWizard && (
                <QuarantineWizard exposure={exposureForWizard as any}
                  onClose={() => setQuarantine(false)}
                  onDone={() => setQuarantine(false)} />
              )}
            </section>
          </div>

          <AiReviewChat module="credential" itemId={locationId} chat={review.chat || []}
            onChanged={invalidate}
            hint="问 AI 这条凭据暴露的判断依据、是否误报或如何处置；AI 可建议处置动作（需点击应用）。" />
        </div>
      )}
    </Drawer>
  )
}
