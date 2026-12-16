import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, ClipboardCopy, KeyRound, LockKeyhole, RefreshCw, ShieldCheck } from 'lucide-react'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { EmptyState } from '@/components/ui/EmptyState'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { quarantineApi, quarantineStatusLabel, quarantineEffectLabel, quarantineEffectTone, type CredentialDetail, type CredentialExposure, type Quarantine, type QuarantineDraft } from '@/lib/security/quarantine'
import { formatDatetime } from '@/lib/format'

const text = (v: unknown) => v == null ? '' : typeof v === 'object' ? JSON.stringify(v, null, 2) : String(v)
const tone = (status: string) => status === 'active' ? 'ok' : status === 'failed' ? 'bad' : 'warn'
const errorText = (e: unknown) => e instanceof Error ? e.message : '请求失败'
const stateLabel: Record<string, string> = { present: '仍存在', missing: '已移除', needs_review: '待复核' }
const dispositionLabel: Record<string, string> = { acknowledged: '已知悉', false_positive: '误报', rotated: '已轮换' }

export function CredentialDrawer({ exposure, onClose }: { exposure: CredentialExposure; onClose: () => void }) {
  const qc = useQueryClient()
  const [reason, setReason] = useState('')
  const [rotationTime, setRotationTime] = useState('')
  const [rotationNote, setRotationNote] = useState('')
  const [quarantine, setQuarantine] = useState(false)
  const detail = useQuery({ queryKey: ['security-credential', exposure.exposure_id], queryFn: () => quarantineApi.credential(exposure.exposure_id) })
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['security-credentials'] })
    qc.invalidateQueries({ queryKey: ['security-credential', exposure.exposure_id] })
    qc.invalidateQueries({ queryKey: ['security-quarantines'] })
  }
  const disposition = useMutation({
    mutationFn: (value: 'acknowledged' | 'false_positive' | 'rotated') => quarantineApi.disposition(exposure.exposure_id, { disposition: value, reason: value === 'rotated' && rotationNote.trim() ? `${reason.trim()}\n${rotationNote.trim()}` : reason.trim(), expected_version: detail.data?.item.version ?? exposure.version ?? 2, ...(value === 'rotated' ? { rotated_at: new Date(rotationTime).toISOString() } : {}) }),
    onSuccess: (d: CredentialDetail) => { setReason(''); setRotationTime(''); setRotationNote(''); qc.setQueryData(['security-credential', exposure.exposure_id], d); invalidate() },
  })
  const item = detail.data?.item ?? exposure
  const copyLocations = async () => {
    const value = (detail.data?.locations ?? []).map((l) => `${l.path}${l.line ? `:${l.line}` : ''}`).join('\n')
    if (value) await navigator.clipboard.writeText(value)
  }
  return <div className="fixed inset-0 z-[100] flex justify-end bg-black/50" role="dialog" aria-modal="true" aria-label="凭据暴露详情">
    <Card padding="lg" className="h-full w-full max-w-xl overflow-y-auto space-y-5 rounded-none">
      <div className="flex items-start gap-2"><div className="min-w-0 flex-1"><h2 className="font-medium break-all">{item.title}</h2><p className="text-xs text-muted break-all mt-1">{item.credential_ref}</p></div><Button variant="ghost" onClick={onClose}>关闭</Button></div>
      <div className="flex flex-wrap gap-2"><Badge variant={item.risk === 'review' ? 'bad' : 'muted'}>{item.risk_label}</Badge><Badge variant={item.state === 'present' ? 'bad' : 'muted'}>{stateLabel[item.state] ?? item.state}</Badge><Badge variant="muted">{item.key_type}</Badge>{item.encrypted && <Badge variant="ok">已加密</Badge>}{item.disposition && <Badge variant="muted">{dispositionLabel[item.disposition] ?? item.disposition}</Badge>}{item.quarantine_id && <Badge variant={quarantineEffectTone(item.quarantine_effect ?? '')}>{quarantineEffectLabel(item.quarantine_effect ?? '')}</Badge>}</div>
      <div className="grid grid-cols-2 gap-3 text-sm"><div><div className="text-xs text-muted">组 / 范围</div>{item.group} / {item.scope_name || item.scope_kind}</div><div><div className="text-xs text-muted">首次 / 最近出现</div>{formatDatetime(item.first_seen)}<br />{formatDatetime(item.last_seen)}</div>{item.missing_since && <div><div className="text-xs text-muted">移除时间</div>{formatDatetime(item.missing_since)}</div>}</div>
      {item.advice && <p className="text-sm text-muted">{item.advice}</p>}
      <section className="space-y-2"><div className="flex items-center gap-2"><h3 className="font-medium">位置</h3><Button size="sm" variant="ghost" disabled={!detail.data?.locations.length} onClick={copyLocations}><ClipboardCopy size={14} className="mr-1" />复制位置</Button></div>
        {detail.isLoading && <p className="text-sm text-muted">加载中…</p>}{detail.error && <p className="text-sm text-bad">{errorText(detail.error)}</p>}
        {detail.data?.locations.map((l, i) => <div key={`${l.path}-${i}`} className="text-xs font-mono break-all rounded border border-line p-2">{l.path}{l.line ? `:${l.line}` : ''}{l.missing_since && <span className="block font-sans text-muted">最近移除 {formatDatetime(l.missing_since)}</span>}</div>)}
      </section>
      {detail.data && <section className="space-y-2"><h3 className="font-medium">时间线</h3>{detail.data.events.length === 0 ? <p className="text-sm text-muted">暂无事件</p> : detail.data.events.map((e, i) => <div key={e.id ?? i} className="border-l-2 border-line pl-3 text-sm"><div className="text-xs text-muted">{formatDatetime(e.ts)} · {e.kind}{e.actor ? ` · ${e.actor}` : ''}</div>{e.detail || e.reason}</div>)}</section>}
      {!quarantine ? <div className="space-y-3 border-t border-line pt-4"><label className="block text-sm">处置原因（留痕）<textarea value={reason} onChange={(e) => setReason(e.target.value)} className="mt-1 min-h-20 w-full rounded-md border border-line bg-surface-0 p-2" /></label>
        <div className="grid gap-2 sm:grid-cols-2"><label className="text-sm">轮换时间<input type="datetime-local" value={rotationTime} onChange={(e) => setRotationTime(e.target.value)} className="mt-1 min-h-[44px] w-full rounded-md border border-line bg-surface-0 p-2" /></label><label className="text-sm">轮换备注<textarea value={rotationNote} onChange={(e) => setRotationNote(e.target.value)} className="mt-1 min-h-20 w-full rounded-md border border-line bg-surface-0 p-2" /></label></div>
        <div className="flex flex-wrap gap-2"><Button variant="ghost" disabled={!reason.trim() || disposition.isPending} onClick={() => disposition.mutate('acknowledged')}>确认已知悉</Button><Button variant="ghost" disabled={!reason.trim() || disposition.isPending} onClick={() => disposition.mutate('false_positive')}>标记误报</Button><Button variant="ghost" disabled={!reason.trim() || !rotationTime || Number.isNaN(new Date(rotationTime).getTime()) || disposition.isPending} onClick={() => disposition.mutate('rotated')}>标记已轮换</Button><Button variant="ghost" onClick={() => setQuarantine(true)}><LockKeyhole size={14} className="mr-1" />创建隔离</Button></div>
        {disposition.error && <p className="text-sm text-bad">{errorText(disposition.error)}</p>}
      </div> : <QuarantineWizard exposure={item} onClose={onClose} onDone={() => setQuarantine(false)} />}
    </Card>
  </div>
}

export function QuarantineWizard({ exposure, onClose, onDone }: { exposure: CredentialExposure; onClose?: () => void; onDone?: () => void }) {
  const qc = useQueryClient()
  const [reason, setReason] = useState(exposure.advice || '')
  const [draft, setDraft] = useState<QuarantineDraft | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [submitted, setSubmitted] = useState<Quarantine | null>(null)
  const idempotency = useState(() => crypto.randomUUID())[0]
  const invalidate = () => { qc.invalidateQueries({ queryKey: ['security-credentials'] }); qc.invalidateQueries({ queryKey: ['security-quarantines'] }) }
  const create = useMutation({ mutationFn: () => quarantineApi.createDraft({ group: exposure.group, exposure_ids: [exposure.exposure_id], location_ids: [exposure.location_id], reason: reason.trim(), idempotency_key: idempotency }), onSuccess: setDraft })
  const confirm = useMutation({ mutationFn: () => {
    if (!draft) throw new Error('草稿尚未生成')
    return quarantineApi.confirmDraft(draft.id, { confirmed: true, generation: draft.generation, idempotency_key: crypto.randomUUID(), snapshot_hash: draft.preview.snapshot_hash })
  }, onSuccess: (q) => { setSubmitted(q); invalidate(); onDone?.() } })
  return <div className="space-y-4">
    <div className="rounded border border-line p-3 text-sm"><div className="font-medium mb-2">固定隔离策略</div><div className="grid grid-cols-3 gap-2 text-xs"><span>CPU 10 millicores</span><span>GPU 禁用</span><span>拒绝出网</span></div><p className="text-xs text-muted mt-2">策略由服务端固定，不能在前端放宽。</p></div>
    <label className="block text-sm">处置原因<textarea value={reason} onChange={(e) => setReason(e.target.value)} disabled={!!draft} className="mt-1 min-h-20 w-full rounded-md border border-line bg-surface-0 p-2" /></label>
    {draft && <div className="space-y-2 rounded border border-line p-3 text-sm"><Badge variant="muted">草稿 · generation {draft.generation}</Badge><div>目标组：{draft.group}</div>{draft.preview.warnings.length > 0 && <div className="text-warn">{draft.preview.warnings.map((w, i) => <p key={i}>{w}</p>)}</div>}{draft.preview.blockers.length > 0 && <div className="text-bad">{draft.preview.blockers.map((w, i) => <p key={i}>{w}</p>)}</div>}<details><summary className="cursor-pointer min-h-[44px]">当前与预期策略</summary><pre className="overflow-x-auto text-xs">{JSON.stringify({ current: draft.preview.current, effective: draft.preview.effective }, null, 2)}</pre></details></div>}
    {submitted && <div className="text-sm"><Badge variant={tone(submitted.status)}>{quarantineStatusLabel(submitted)}</Badge><p className="text-muted mt-1">请求已提交；只有服务端验证完成后才显示“已隔离生效”。</p></div>}
    {!draft && !submitted && <label className="flex items-start gap-2 text-sm"><input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />确认目标组与处置原因无误，提交服务端隔离预览。</label>}
    {draft && !submitted && <label className="flex items-start gap-2 text-sm text-warn"><input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />确认预览与固定策略，执行隔离。</label>}
    {(create.error || confirm.error) && <p className="text-sm text-bad">{errorText(create.error || confirm.error)}</p>}
    <div className="flex justify-end gap-2">{onClose && <Button variant="ghost" onClick={onClose}>关闭</Button>}{!draft && !submitted && <Button disabled={!reason.trim() || !confirmed || create.isPending} onClick={() => create.mutate()}>生成预览</Button>}{draft && !submitted && <Button disabled={!confirmed || !!draft.preview.blockers.length || confirm.isPending} onClick={() => confirm.mutate()}>确认隔离</Button>}</div>
  </div>
}

function QuarantineJournal({ q }: { q: Quarantine }) {
  const detail = useQuery({ queryKey: ['security-quarantine', q.id], queryFn: () => quarantineApi.get(q.id), initialData: q, staleTime: 10_000 })
  const current = detail.data ?? q
  const [reason, setReason] = useState('')
  const qc = useQueryClient()
  const invalidate = () => { qc.invalidateQueries({ queryKey: ['security-quarantines'] }); qc.invalidateQueries({ queryKey: ['security-quarantine', q.id] }) }
  const retry = useMutation({ mutationFn: () => quarantineApi.retry(q.id, reason.trim()), onSuccess: invalidate })
  const release = useMutation({ mutationFn: () => quarantineApi.release(q.id, current.generation, reason.trim()), onSuccess: invalidate })
  return <Card padding="sm" className="space-y-3"><div className="flex flex-wrap items-center gap-2"><span className="font-medium">{current.group}</span><Badge variant={tone(current.status)}>{quarantineStatusLabel(current)}</Badge><span className="text-xs text-muted">gen {current.generation}</span>{current.created_at && <span className="ml-auto text-xs text-muted">{formatDatetime(current.created_at)}</span>}</div>
    <p className="text-xs text-muted">原因：{current.reason}</p>
    {detail.error && <p className="text-xs text-bad">{errorText(detail.error)}</p>}
    {current.error && <p className="text-xs text-bad">失败：{current.error}</p>}
    {current.status === 'failed' && <div className="rounded border border-bad/40 p-2 text-xs"><div className="text-bad font-medium">实际隔离状态（containment）</div><pre className="whitespace-pre-wrap break-all mt-1">{text(current.containment)}</pre></div>}
    <details><summary className="cursor-pointer text-sm min-h-[44px]">执行日志（{current.steps?.length ?? 0}）</summary><div className="space-y-2 border-l border-line pl-3">{current.steps?.map((s, i) => <div key={i} className="text-xs"><div>{s.ts ? formatDatetime(s.ts) : ''} · {s.step}</div>{s.detail && <div className="text-muted">{s.detail}</div>}</div>)}</div></details>
    <label className="block text-sm">操作原因（重试 / 解除必填）<textarea value={reason} onChange={(e) => setReason(e.target.value)} className="mt-1 min-h-16 w-full rounded-md border border-line bg-surface-0 p-2" /></label>
    <div className="flex gap-2"><Button size="sm" variant="ghost" disabled={!reason.trim() || retry.isPending || current.status === 'released'} onClick={() => retry.mutate()}>重试</Button><Button size="sm" variant="ghost" disabled={!reason.trim() || release.isPending || current.status === 'released'} onClick={() => release.mutate()}>解除隔离</Button></div>
    {(retry.error || release.error) && <p className="text-xs text-bad">{errorText(retry.error || release.error)}</p>}
  </Card>
}

export function ExposureQuarantinePanel() {
  const [filters, setFilters] = useState({ state: 'present', risk: '', disposition: '', group: '', q: '', key_type: '', offset: 0 })
  const [selected, setSelected] = useState<CredentialExposure | null>(null)
  const limit = 20
  const credentials = useQuery({ queryKey: ['security-credentials', filters], queryFn: () => quarantineApi.credentials({ ...filters, limit }), staleTime: 10_000 })
  const quarantines = useQuery({ queryKey: ['security-quarantines'], queryFn: quarantineApi.list, staleTime: 10_000 })
  const update = (key: keyof typeof filters, value: string) => setFilters((f) => ({ ...f, [key]: value, offset: 0 }))
  const summary = credentials.data?.summary
  const coverage = credentials.data?.coverage.latest
  const [scanning, setScanning] = useState(false)
  const scan = useMutation({ mutationFn: quarantineApi.scanCredentials, onSuccess: () => setScanning(true) })
  useEffect(() => {
    if (!scanning) return
    const timer = window.setInterval(() => { void credentials.refetch() }, 5000)
    const stop = window.setTimeout(() => setScanning(false), 120000)
    return () => { window.clearInterval(timer); window.clearTimeout(stop) }
  }, [scanning, credentials.refetch])
  return <div className="space-y-4">
    <Card padding="sm" className="space-y-2 border-line bg-surface-1"><div className="font-medium">先判断位置，再决定是否处置</div><div className="grid gap-2 text-xs text-muted sm:grid-cols-3"><p><strong className="text-foreground">常规 SSH 密钥</strong><br />用户的 .ssh 私钥通常是正常凭据，重点核对权限和是否被复制。</p><p><strong className="text-foreground">需人工复核</strong><br />源码、证书或历史记录不代表当前泄露，先复扫和核对来源。</p><p><strong className="text-foreground">异常位置</strong><br />出现在预期目录之外的私钥风险更高；隔离只止损，不代表已轮换。</p></div></Card>
    <Card padding="sm" className="space-y-2"><div className="flex flex-wrap items-center gap-2"><span className="font-medium">凭据扫描覆盖</span>{coverage ? <Badge variant={coverage.complete && !coverage.truncated ? 'ok' : 'warn'}>{coverage.complete && !coverage.truncated ? '完整' : '不完整'}</Badge> : <Badge variant="warn">尚未复扫</Badge>}<Button size="sm" variant="ghost" className="ml-auto" disabled={scanning || scan.isPending} onClick={() => scan.mutate()}><RefreshCw size={14} className={`mr-1 ${scanning ? 'animate-spin' : ''}`} />{scanning ? '后台扫描中…' : '复扫凭据'}</Button></div>
      {coverage ? <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted"><span>范围：{coverage.scope}</span><span>最近开始：{formatDatetime(String(coverage.started_at))}</span><span>已读 {coverage.files_read}/{coverage.files_visited} 个文件</span><span>跳过 {coverage.skipped_files} 个</span></div> : <p className="text-xs text-muted">{summary?.historical ?? 0} 条为旧库存迁移，仅表示曾发现，不能据此判断现在仍存在。复扫后才更新存在状态。</p>}
      {coverage?.detail && <p className="text-xs text-warn break-all">{coverage.detail}</p>}{scan.error && <p className="text-xs text-bad">{errorText(scan.error)}</p>}
    </Card>
    <div className="grid gap-3 grid-cols-2 lg:grid-cols-4"><Card padding="sm"><div className="text-xs text-muted">历史总条目</div><div className="text-2xl tnum">{summary?.total ?? '—'}</div></Card><Card padding="sm"><div className="text-xs text-muted">当前仍存在</div><div className="text-2xl tnum text-warn">{summary?.present ?? '—'}</div></Card><Card padding="sm"><div className="text-xs text-muted">已确认移除</div><div className="text-2xl tnum">{summary?.missing ?? '—'}</div></Card><Card padding="sm"><div className="text-xs text-muted">隔离失败</div><div className="text-2xl tnum text-bad">{summary?.quarantine_failed ?? '—'}</div></Card></div>
    <div className="flex flex-wrap items-center gap-2"><Input value={filters.q} onChange={(e) => update('q', e.target.value)} placeholder="搜索引用、组或路径…" className="w-56" /><Input value={filters.group} onChange={(e) => update('group', e.target.value)} placeholder="组" className="w-32" /><Select value={filters.state} onChange={(v) => update('state', v)} options={[{ value: '', label: '全部存在状态' }, { value: 'present', label: '仍存在' }, { value: 'missing', label: '已移除' }, { value: 'needs_review', label: '待复核' }]} /><Select value={filters.risk} onChange={(v) => update('risk', v)} options={[{ value: '', label: '全部风险分类' }, { value: 'review', label: '异常位置，需复核' }, { value: 'expected', label: '常规 SSH 密钥' }]} /><Select value={filters.disposition} onChange={(v) => update('disposition', v)} options={[{ value: '', label: '全部处置' }, ...Object.entries(dispositionLabel).map(([value, label]) => ({ value, label }))]} /><Input value={filters.key_type} onChange={(e) => update('key_type', e.target.value)} placeholder="密钥类型" className="w-32" /><Button variant="ghost" size="sm" onClick={() => credentials.refetch()}><RefreshCw size={14} className="mr-1" />刷新</Button></div>
    <section className="space-y-2"><h2 className="font-medium flex items-center gap-2"><KeyRound size={16} />凭据暴露</h2>
      {credentials.error && <p className="text-sm text-bad">{errorText(credentials.error)}</p>}
      {credentials.isLoading ? <EmptyState title="加载中" /> : credentials.data?.items.length === 0 ? <EmptyState icon={<ShieldCheck size={30} />} title="暂无匹配的暴露记录" description="调整过滤条件后重试。" /> : <Card padding="none"><div className="divide-y divide-line">{credentials.data?.items.map((e) => <button key={e.exposure_id} onClick={() => setSelected(e)} className="flex min-h-[44px] w-full flex-wrap items-center gap-2 p-3 text-left hover:bg-surface-2"><Badge variant={e.state === 'present' ? 'bad' : 'muted'}>{stateLabel[e.state] ?? e.state}</Badge><span className="font-medium">{e.group}</span><span className="min-w-0 flex-1 truncate text-xs text-muted">{e.path}{e.line ? `:${e.line}` : ''}</span><span className="text-xs text-muted">{e.key_type}</span><Badge variant={e.risk === 'review' ? 'warn' : 'muted'}>{e.risk_label}</Badge>{e.historical && <Badge variant="muted">历史</Badge>}{e.disposition && <Badge variant="muted">{dispositionLabel[e.disposition] ?? e.disposition}</Badge>}{e.quarantine_id && <Badge variant={quarantineEffectTone(e.quarantine_effect ?? '')}>{quarantineEffectLabel(e.quarantine_effect ?? '')}</Badge>}</button>)}</div></Card>}
      {credentials.data && <div className="flex items-center justify-between text-sm"><span className="text-muted">共 {credentials.data.total} 条</span><div className="flex gap-2"><Button variant="ghost" size="sm" disabled={filters.offset === 0 || credentials.isFetching} onClick={() => setFilters((f) => ({ ...f, offset: Math.max(0, f.offset - limit) }))}>上一页</Button><Button variant="ghost" size="sm" disabled={filters.offset + limit >= credentials.data.total || credentials.isFetching} onClick={() => setFilters((f) => ({ ...f, offset: f.offset + limit }))}>下一页</Button></div></div>}
    </section>
    <section className="space-y-2"><h2 className="font-medium flex items-center gap-2"><LockKeyhole size={16} />隔离记录与日志</h2>{quarantines.error && <p className="text-sm text-bad">{errorText(quarantines.error)}</p>}{quarantines.data?.items.map((q) => <QuarantineJournal key={q.id} q={q} />)}</section>
    {selected && <CredentialDrawer exposure={selected} onClose={() => setSelected(null)} />}
  </div>
}
