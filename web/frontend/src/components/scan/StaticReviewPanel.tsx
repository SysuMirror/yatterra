import { useEffect, useRef } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Bot, Loader2, RefreshCw, Sparkles } from 'lucide-react'
import { Drawer } from '@/components/ui/Drawer'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { AiReviewChat } from '@/components/security/AiReviewChat'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'
import {
  SEVERITY_LABEL, SEVERITY_TONE, STATUS_LABEL, verdictLabel, verdictTone,
} from '@/lib/security/ai'

function errMsg(e: any): string {
  return e?.message || e?.error || '操作失败'
}

export function StaticReviewPanel({ fingerprint, onClose }: { fingerprint: string; onClose: () => void }) {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const enc = encodeURIComponent(fingerprint)
  const autoTried = useRef(false)

  useEffect(() => { autoTried.current = false }, [fingerprint])

  const reviewQ = useQuery<any>({
    queryKey: ['security-ai-static-review', fingerprint],
    queryFn: () => api.get(`/security/ai/static/${enc}/review`),
  })
  const review = reviewQ.data
  const item = review?.item
  const ai = review?.ai

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-ai-static-review', fingerprint] })
    qc.invalidateQueries({ queryKey: ['scan-findings'] })
    qc.invalidateQueries({ queryKey: ['scan-overview'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
  }

  const analyzeMut = useMutation({
    mutationFn: (force: boolean) => api.post(
      `/security/ai/static/${enc}/analyze`, { force }, { timeoutMs: 120_000 }),
    onSuccess: () => { invalidate() },
    onError: (e: any) => { toast({ type: 'error', message: errMsg(e) }); invalidate() },
  })

  useEffect(() => {
    if (reviewQ.isSuccess && review && !review.ai && !autoTried.current && !analyzeMut.isPending) {
      autoTried.current = true
      analyzeMut.mutate(false)
    }
  }, [reviewQ.isSuccess, review?.ai, analyzeMut.isPending])

  const statusMut = useMutation({
    mutationFn: (status: string) => api.post(
      `/security/findings/${enc}/status`, { status }),
    onSuccess: (_r: any, status: string) => {
      toast({ type: 'success', message: `已标记为${STATUS_LABEL[status] || status}` })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const data = ai?.data || {}
  const steps: string[] = Array.isArray(data.verify_steps) ? data.verify_steps : []

  return (
    <Drawer open onClose={onClose} side="right"
      width="w-[min(1120px,calc(100vw-1rem))]"
      title={`静态安全检查 · ${item?.title || fingerprint.slice(0, 8)}`}>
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
                <Badge variant={SEVERITY_TONE[item.severity] || 'muted'}>
                  {SEVERITY_LABEL[item.severity] || item.severity || '—'}
                </Badge>
                <Badge variant={item.status === 'open' ? 'warn' : item.status === 'resolved' ? 'ok' : 'muted'}>
                  {STATUS_LABEL[item.status] || item.status || '待处理'}
                </Badge>
                {item.source === 'llm' && <Badge variant="accent">LLM 语义审查</Badge>}
                {item.source === 'static+llm' && <Badge variant="muted">规则 + LLM 复核</Badge>}
                {item.category && <Badge variant="muted">{item.category}</Badge>}
                <span className="text-xs text-muted font-mono">{item.check_id}</span>
                {item.scope && <span className="text-xs text-muted">范围：{item.scope === 'platform' ? '平台' : item.scope === 'host' ? '主机' : item.scope}</span>}
              </div>
              <div className="font-medium text-ink break-words">{item.title}</div>
              <div className="text-xs text-muted font-mono break-all">
                {item.file}{item.line ? `:${item.line}` : ''}
              </div>
              {item.snippet && (
                <pre className="text-xs rounded-xs bg-surface-2 p-2 overflow-x-auto whitespace-pre-wrap break-all max-h-64 overflow-y-auto">{item.snippet}</pre>
              )}
              {item.detail && <div className="text-xs text-muted whitespace-pre-wrap break-words">{item.detail}</div>}
              <div className="text-[11px] text-muted flex flex-wrap gap-x-4">
                {item.first_seen ? <span>首次：{formatDatetime(item.first_seen)}</span> : null}
                {item.last_seen ? <span>最近：{formatDatetime(item.last_seen)}</span> : null}
              </div>
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <Bot size={15} className="text-muted" />
                <span className="text-sm font-medium text-ink">AI 评估</span>
                {ai?.state === 'done' && ai.verdict && (
                  <Badge variant={verdictTone('static', ai.verdict) as any}>
                    {verdictLabel('static', ai.verdict)}
                  </Badge>
                )}
                {ai?.state === 'done' && ai.severity && (
                  <Badge variant={SEVERITY_TONE[ai.severity] || 'muted'}>
                    建议等级 {SEVERITY_LABEL[ai.severity] || ai.severity}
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
                  <RefreshCw size={12} className="animate-spin" />AI 正在分析这条发现…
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
                      <div className="text-muted mb-0.5">修复建议</div>{ai.advice}
                    </div>
                  )}
                  {steps.length > 0 && (
                    <div className="text-xs text-muted">
                      <div className="mb-0.5">验证步骤</div>
                      <ol className="list-decimal pl-4 space-y-0.5">
                        {steps.map((s, i) => <li key={i}>{s}</li>)}
                      </ol>
                    </div>
                  )}
                  <div className="flex items-center gap-2 flex-wrap text-[11px] text-muted">
                    {data.cwe && <span className="font-mono">{data.cwe}</span>}
                    {data.suggested_status && (
                      <span>建议处置：{STATUS_LABEL[data.suggested_status] || data.suggested_status}</span>
                    )}
                    {ai.model && <span className="font-mono">{ai.model}</span>}
                  </div>
                </div>
              )}
              {!ai && !analyzeMut.isPending && (
                <div className="text-xs text-muted">尚未评估，点击“开始评估”让平台 AI 复核。</div>
              )}
            </section>

            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="text-sm font-medium text-ink">处置</div>
              <div className="flex items-center gap-2 flex-wrap">
                <Button size="sm" variant="outline"
                  disabled={item.status === 'resolved' || statusMut.isPending}
                  onClick={() => statusMut.mutate('resolved')}>标记已解决</Button>
                <Button size="sm" variant="outline"
                  disabled={item.status === 'ignored' || statusMut.isPending}
                  onClick={() => statusMut.mutate('ignored')}>忽略</Button>
                <Button size="sm" variant="ghost"
                  disabled={item.status === 'open' || statusMut.isPending}
                  onClick={() => statusMut.mutate('open')}>重新打开</Button>
                <span className="text-xs text-muted">AI 仅给建议，不会自动修改状态。</span>
              </div>
            </section>
          </div>

          <AiReviewChat module="static" itemId={fingerprint} chat={review.chat || []}
            onChanged={invalidate}
            hint="问 AI 这条发现的依据、是否误报、修复方式；AI 可建议改状态（需点击应用）。" />
        </div>
      )}
    </Drawer>
  )
}
