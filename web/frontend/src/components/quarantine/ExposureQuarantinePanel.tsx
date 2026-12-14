import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { KeyRound, LockKeyhole, RefreshCw, ShieldAlert, ShieldCheck, Unlock } from 'lucide-react'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { EmptyState } from '@/components/ui/EmptyState'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { quarantineApi, type Quarantine } from '@/lib/security/quarantine'
import { formatDatetime } from '@/lib/format'

const text = (v: unknown) => v == null ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v)
const rows = (v: any): Quarantine[] => Array.isArray(v) ? v : (v?.items || [])
const tone = (status: string) => ['released', 'succeeded', 'success'].includes(status) ? 'ok' : ['failed', 'error'].includes(status) ? 'bad' : 'warn'

interface AdviceDialogProps {
  exposure: any
  onClose: () => void
}
export function QuarantineAdviceDialog({ exposure, onClose }: AdviceDialogProps) {
  const qc = useQueryClient()
  const [target, setTarget] = useState(text(exposure.group || exposure.target || exposure.pod || ''))
  const [reason, setReason] = useState(text(exposure.reason || exposure.advice || exposure.title || exposure.check_id))
  const [cpuMinutes, setCpuMinutes] = useState(10)
  const [disableGpu, setDisableGpu] = useState(true)
  const [denyEgress, setDenyEgress] = useState(true)
  const [draft, setDraft] = useState<any>(null)
  const [confirmed, setConfirmed] = useState(false)
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-quarantines'] })
    qc.invalidateQueries({ queryKey: ['security-credentials'] })
  }
  const create = useMutation({
    mutationFn: () => quarantineApi.createDraft({ group: target.trim(), exposure_ids: [text(exposure.id || exposure.exposure_id)], reason: reason.trim(), options: { cpu_minutes: cpuMinutes, disable_gpu: disableGpu, deny_egress: denyEgress } }),
    onSuccess: (d) => { setDraft(d); setConfirmed(false) },
  })
  const update = useMutation({
    mutationFn: () => quarantineApi.updateDraft(draft.id, { group: target.trim(), reason: reason.trim(), options: { cpu_minutes: cpuMinutes, disable_gpu: disableGpu, deny_egress: denyEgress } }),
    onSuccess: (d) => { setDraft(d); setConfirmed(false) },
  })
  const confirm = useMutation({ mutationFn: () => quarantineApi.confirmDraft(draft.id, draft.generation), onSuccess: () => { invalidate(); onClose() } })
  return <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/50 p-4" role="dialog" aria-modal="true" aria-label="隔离建议">
    <Card padding="lg" className="w-full max-w-lg max-h-[90dvh] overflow-y-auto space-y-4">
      <div className="flex items-center gap-2"><ShieldAlert className="text-warn" /><h2 className="font-medium">处置凭据暴露</h2></div>
      <p className="text-xs text-muted break-all">建议已自动填写，可修改后保存。正文不会展示凭据明文。</p>
      <label className="block space-y-1"><span className="text-sm">目标 Pod / 组</span><Input value={target} onChange={(e) => { setTarget(e.target.value); setDraft(null) }} /></label>
      <label className="block space-y-1"><span className="text-sm">处置原因</span><textarea value={reason} onChange={(e) => { setReason(e.target.value); setDraft(null) }} className="min-h-20 w-full rounded-md border border-line bg-surface-0 p-2 text-sm" /></label>
      <label className="block space-y-1"><span className="text-sm">CPU 限制（分钟）</span><Input type="number" min={1} value={cpuMinutes} onChange={(e) => { setCpuMinutes(Number(e.target.value)); setDraft(null) }} /></label>
      <div className="flex gap-4 text-sm"><label className="flex items-center gap-2"><input type="checkbox" checked={disableGpu} onChange={(e) => { setDisableGpu(e.target.checked); setDraft(null) }} />禁用 GPU</label><label className="flex items-center gap-2"><input type="checkbox" checked={denyEgress} onChange={(e) => { setDenyEgress(e.target.checked); setDraft(null) }} />拒绝出网</label></div>
      {draft && <Badge variant="muted">草稿已保存 · generation {text(draft.generation)}</Badge>}
      <label className="flex items-start gap-2 text-sm text-warn"><input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />我确认目标与处置原因无误，立即执行隔离。</label>
      {(create.error || update.error || confirm.error) && <p className="text-xs text-bad">{text((create.error || update.error || confirm.error as any)?.message)}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <Button variant="ghost" onClick={onClose}>取消</Button>
        {draft ? <Button variant="ghost" disabled={update.isPending} onClick={() => update.mutate()}>保存修改</Button> : <Button disabled={!target.trim() || !reason.trim() || cpuMinutes < 1 || create.isPending} onClick={() => create.mutate()}>生成草稿</Button>}
        {draft && <Button disabled={!confirmed || confirm.isPending} onClick={() => confirm.mutate()}><LockKeyhole size={14} className="mr-1" />确认隔离</Button>}
      </div>
    </Card>
  </div>
}

function QuarantineRow({ q }: { q: Quarantine }) {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const refresh = () => { qc.invalidateQueries({ queryKey: ['security-quarantines'] }); qc.invalidateQueries({ queryKey: ['security-quarantine', q.id] }) }
  const retry = useMutation({ mutationFn: () => quarantineApi.retry(q.id), onSuccess: refresh })
  const release = useMutation({ mutationFn: () => quarantineApi.release(q.id, q.generation), onSuccess: refresh })
  return <Card padding="sm" className="space-y-2">
    <button className="flex w-full flex-wrap items-center gap-2 text-left" onClick={() => setOpen(!open)}>
      <span className="font-medium">{text(q.target || q.group || q.id)}</span><Badge variant={tone(q.status)}>{text(q.status)}</Badge>
      <span className="text-xs text-muted">{text(q.reason)}</span><span className="ml-auto text-xs text-muted">gen {text(q.generation)}</span>
    </button>
    {open && <div className="space-y-3 border-t border-line pt-3 text-sm">
      <div className="flex flex-wrap gap-3 text-xs text-muted"><span>CPU {text(q.options?.cpu_minutes ?? 10)}m</span><span>GPU {q.options?.disable_gpu ? '禁用' : '允许'}</span><span>出网 {q.options?.deny_egress ? '拒绝' : '允许'}</span>{q.created_at && <span>{formatDatetime(q.created_at)}</span>}</div>
      {q.error && <p className="text-xs text-bad">{q.error}</p>}
      <div className="flex gap-2"><Button size="sm" variant="ghost" disabled={retry.isPending || q.status === 'released'} onClick={() => retry.mutate()}><RefreshCw size={13} className="mr-1" />重试</Button><Button size="sm" variant="ghost" disabled={release.isPending || q.status === 'released'} onClick={() => release.mutate()}><Unlock size={13} className="mr-1" />解除隔离</Button></div>
      {(retry.error || release.error) && <p className="text-xs text-bad">{text((retry.error || release.error as any)?.message)}</p>}
    </div>}
  </Card>
}

export function ExposureQuarantinePanel() {
  const [advice, setAdvice] = useState<any>(null)
  const [q, setQ] = useState('')
  const [status, setStatus] = useState('')
  const credentials = useQuery({ queryKey: ['security-credentials'], queryFn: quarantineApi.credentials, staleTime: 10_000 })
  const quarantines = useQuery({ queryKey: ['security-quarantines'], queryFn: quarantineApi.list, staleTime: 10_000 })
  const events: any[] = credentials.data?.items || []
  const filtered = events.filter((e) => (!status || e.status === status) && JSON.stringify(e).toLowerCase().includes(q.toLowerCase()))
  const qs = rows(quarantines.data)
  return <div className="space-y-4">
    <div className="grid gap-3 sm:grid-cols-3">
      <Card padding="sm"><div className="text-xs text-muted">暴露事件</div><div className="text-2xl tnum">{credentials.data?.summary?.total ?? events.length}</div></Card>
      <Card padding="sm"><div className="text-xs text-muted">待处置</div><div className="text-2xl tnum text-warn">{credentials.data?.summary?.open ?? events.filter((e) => !e.quarantine_id).length}</div></Card>
      <Card padding="sm"><div className="text-xs text-muted">隔离记录</div><div className="text-2xl tnum">{qs.length}</div></Card>
    </div>
    <div className="flex flex-wrap items-center gap-2"><Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="搜索 Pod、类型或位置…" className="w-64" /><Select value={status} onChange={setStatus} options={[{ value: '', label: '全部状态' }, { value: 'open', label: '待处置' }, { value: 'quarantined', label: '已隔离' }]} /><Button variant="ghost" size="sm" onClick={() => { credentials.refetch(); quarantines.refetch() }}><RefreshCw size={14} className="mr-1" />刷新</Button></div>
    <section className="space-y-2"><h2 className="font-medium flex items-center gap-2"><KeyRound size={16} />凭据暴露</h2>
      {credentials.isLoading ? <EmptyState title="加载中" /> : filtered.length === 0 ? <EmptyState icon={<ShieldCheck size={30} />} title="暂无暴露事件" description="未发现待显示的凭据暴露记录。" /> : filtered.map((e, i) => <Card key={text(e.id || i)} padding="sm" className="flex flex-wrap items-center gap-2"><Badge variant={e.severity === 'critical' ? 'bad' : 'warn'}>{text(e.severity || e.kind || 'exposure')}</Badge><span className="font-medium">{text(e.pod || e.group || e.target)}</span><span className="min-w-0 flex-1 truncate text-xs text-muted">{text(e.location || e.path || e.check_id)}</span>{e.quarantine_id && <Badge variant="ok">已隔离</Badge>}<Button size="sm" variant="ghost" onClick={() => setAdvice(e)}>处置建议</Button></Card>)}
      {credentials.error && <p className="text-sm text-bad">{text(credentials.error.message)}</p>}
    </section>
    <section className="space-y-2"><h2 className="font-medium flex items-center gap-2"><LockKeyhole size={16} />隔离状态</h2>{qs.length ? qs.map((x) => <QuarantineRow key={x.id} q={x} />) : <EmptyState title="暂无隔离记录" />}</section>
    {advice && <QuarantineAdviceDialog exposure={advice} onClose={() => setAdvice(null)} />}
  </div>
}
