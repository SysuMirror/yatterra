import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import {
  quarantineApi, quarantineStatusLabel, type CredentialExposure, type Quarantine,
  type QuarantineDraft,
} from '@/lib/security/quarantine'
import { formatDatetime } from '@/lib/format'

const text = (v: unknown) => v == null ? '' : typeof v === 'object' ? JSON.stringify(v, null, 2) : String(v)
const tone = (status: string) => status === 'active' ? 'ok' : status === 'failed' ? 'bad' : 'warn'
const errorText = (e: unknown) => e instanceof Error ? e.message : '请求失败'

export function QuarantineWizard({ exposure, onClose, onDone }: {
  exposure: CredentialExposure
  onClose?: () => void
  onDone?: () => void
}) {
  const qc = useQueryClient()
  const [reason, setReason] = useState(exposure.advice || '')
  const [draft, setDraft] = useState<QuarantineDraft | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [submitted, setSubmitted] = useState<Quarantine | null>(null)
  const idempotency = useState(() => crypto.randomUUID())[0]
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-credentials'] })
    qc.invalidateQueries({ queryKey: ['security-quarantines'] })
    qc.invalidateQueries({ queryKey: ['security-ai-overview'] })
  }
  const create = useMutation({
    mutationFn: () => quarantineApi.createDraft({
      group: exposure.group, exposure_ids: [exposure.exposure_id],
      location_ids: [exposure.location_id], reason: reason.trim(),
      idempotency_key: idempotency,
    }),
    onSuccess: setDraft,
  })
  const confirm = useMutation({
    mutationFn: () => {
      if (!draft) throw new Error('草稿尚未生成')
      return quarantineApi.confirmDraft(draft.id, {
        confirmed: true, generation: draft.generation,
        idempotency_key: crypto.randomUUID(),
        snapshot_hash: draft.preview.snapshot_hash,
      })
    },
    onSuccess: (q) => { setSubmitted(q); invalidate(); onDone?.() },
  })
  return <div className="space-y-4">
    <div className="rounded border border-line p-3 text-sm">
      <div className="font-medium mb-2">固定隔离策略</div>
      <div className="grid grid-cols-3 gap-2 text-xs">
        <span>CPU 10 millicores</span><span>GPU 禁用</span><span>拒绝出网</span>
      </div>
      <p className="text-xs text-muted mt-2">策略由服务端固定，不能在前端放宽。</p>
    </div>
    <label className="block text-sm">处置原因
      <textarea value={reason} onChange={(e) => setReason(e.target.value)} disabled={!!draft}
        className="mt-1 min-h-20 w-full rounded-md border border-line bg-surface-0 p-2" />
    </label>
    {draft && <div className="space-y-2 rounded border border-line p-3 text-sm">
      <Badge variant="muted">草稿 · generation {draft.generation}</Badge>
      <div>目标组：{draft.group}</div>
      {draft.preview.warnings.length > 0 && <div className="text-warn">{draft.preview.warnings.map((w, i) => <p key={i}>{w}</p>)}</div>}
      {draft.preview.blockers.length > 0 && <div className="text-bad">{draft.preview.blockers.map((w, i) => <p key={i}>{w}</p>)}</div>}
      <details><summary className="cursor-pointer min-h-[44px]">当前与预期策略</summary>
        <pre className="overflow-x-auto text-xs">{JSON.stringify({ current: draft.preview.current, effective: draft.preview.effective }, null, 2)}</pre>
      </details>
    </div>}
    {submitted && <div className="text-sm">
      <Badge variant={tone(submitted.status)}>{quarantineStatusLabel(submitted)}</Badge>
      <p className="text-muted mt-1">请求已提交；只有服务端验证完成后才显示“已隔离生效”。</p>
    </div>}
    {!draft && !submitted && <label className="flex items-start gap-2 text-sm">
      <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
      确认目标组与处置原因无误，提交服务端隔离预览。
    </label>}
    {draft && !submitted && <label className="flex items-start gap-2 text-sm text-warn">
      <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
      确认预览与固定策略，执行隔离。
    </label>}
    {(create.error || confirm.error) && <p className="text-sm text-bad">{errorText(create.error || confirm.error)}</p>}
    <div className="flex justify-end gap-2">
      {onClose && <Button variant="ghost" onClick={onClose}>关闭</Button>}
      {!draft && !submitted && <Button disabled={!reason.trim() || !confirmed || create.isPending} onClick={() => create.mutate()}>生成预览</Button>}
      {draft && !submitted && <Button disabled={!confirmed || !!draft.preview.blockers.length || confirm.isPending} onClick={() => confirm.mutate()}>确认隔离</Button>}
    </div>
  </div>
}

export function QuarantineJournal({ q }: { q: Quarantine }) {
  const detail = useQuery({
    queryKey: ['security-quarantine', q.id],
    queryFn: () => quarantineApi.get(q.id),
    initialData: q, staleTime: 10_000,
  })
  const current = detail.data ?? q
  const [reason, setReason] = useState('')
  const qc = useQueryClient()
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-quarantines'] })
    qc.invalidateQueries({ queryKey: ['security-quarantine', q.id] })
    qc.invalidateQueries({ queryKey: ['security-credentials'] })
  }
  const retry = useMutation({ mutationFn: () => quarantineApi.retry(q.id, reason.trim()), onSuccess: invalidate })
  const release = useMutation({
    mutationFn: () => quarantineApi.release(q.id, current.generation, reason.trim()),
    onSuccess: invalidate,
  })
  return <Card padding="sm" className="space-y-3">
    <div className="flex flex-wrap items-center gap-2">
      <span className="font-medium">{current.group}</span>
      <Badge variant={tone(current.status)}>{quarantineStatusLabel(current)}</Badge>
      <span className="text-xs text-muted">gen {current.generation}</span>
      {current.created_at && <span className="ml-auto text-xs text-muted">{formatDatetime(current.created_at)}</span>}
    </div>
    <p className="text-xs text-muted">原因：{current.reason}</p>
    {detail.error && <p className="text-xs text-bad">{errorText(detail.error)}</p>}
    {current.error && <p className="text-xs text-bad">失败：{current.error}</p>}
    {current.status === 'failed' && <div className="rounded border border-bad/40 p-2 text-xs">
      <div className="text-bad font-medium">实际隔离状态（containment）</div>
      <pre className="whitespace-pre-wrap break-all mt-1">{text(current.containment)}</pre>
    </div>}
    <details>
      <summary className="cursor-pointer text-sm min-h-[44px]">执行日志（{current.steps?.length ?? 0}）</summary>
      <div className="space-y-2 border-l border-line pl-3">
        {current.steps?.map((s, i) => <div key={i} className="text-xs">
          <div>{s.ts ? formatDatetime(s.ts) : ''} · {s.step}</div>
          {s.detail && <div className="text-muted">{s.detail}</div>}
        </div>)}
      </div>
    </details>
    <label className="block text-sm">操作原因（重试 / 解除必填）
      <textarea value={reason} onChange={(e) => setReason(e.target.value)}
        className="mt-1 min-h-16 w-full rounded-md border border-line bg-surface-0 p-2" />
    </label>
    <div className="flex gap-2">
      <Button size="sm" variant="ghost" disabled={!reason.trim() || retry.isPending || current.status === 'released'}
        onClick={() => retry.mutate()}>重试</Button>
      <Button size="sm" variant="ghost" disabled={!reason.trim() || release.isPending || current.status === 'released'}
        onClick={() => release.mutate()}>解除隔离</Button>
    </div>
    {(retry.error || release.error) && <p className="text-xs text-bad">{errorText(retry.error || release.error)}</p>}
  </Card>
}
