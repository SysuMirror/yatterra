import { useEffect, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ChevronRight, GitBranch, RefreshCw } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import { Card } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { DataTable } from '@/components/ui/DataTable'
import { Skeleton } from '@/components/ui/Skeleton'
import { Dialog } from '@/components/ui/Dialog'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { Tabs } from '@/components/ui/Tabs'
import { maintenanceApi, type MaintenanceRecord, type MaintenanceMode, type MaintenanceEvent } from '@/api/maintenance'

import { useToastStore } from '@/stores/toast'

const tabs = [
  { key: 'overview', label: '总览' },
  { key: 'incidents', label: '事件' },
  { key: 'runs', label: '运行记录' },
  { key: 'harnesses', label: '自动维护规则' },
  { key: 'budgets', label: '预算与熔断' },
  { key: 'events', label: '实时事件' },
]
const text = (v: unknown) => v === null || v === undefined || v === '' ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v)
const time = (v: unknown) => {
  if (!v) return '—'
  const d = new Date(v as string | number)
  return Number.isNaN(d.getTime()) ? text(v) : d.toLocaleString()
}
const tone = (s: unknown) => {
  const v = String(s ?? '').toLowerCase()
  if (['ok', 'healthy', 'success', 'resolved', 'active', 'auto', 'closed'].includes(v)) return 'ok' as const
  if (['failed', 'error', 'open', 'tripped', 'critical', 'paused'].includes(v)) return 'bad' as const
  if (['pending', 'running', 'warn', 'observe', 'degraded', 'suppressed'].includes(v)) return 'warn' as const
  return 'muted' as const
}
function JsonBlock({ value }: { value: unknown }) {
  return <pre className="overflow-auto max-h-80 rounded-md bg-surface-2 p-3 text-xs font-mono text-ink-2">{JSON.stringify(value, null, 2)}</pre>
}

export default function DevHarness() {
  const [tab, setTab] = useState('overview')
  const [selected, setSelected] = useState<string | null>(null)
  const [events, setEvents] = useState<MaintenanceEvent[]>([])
  const [streamState, setStreamState] = useState('连接中')
  const toast = useToastStore(s => s.add)
  const qc = useQueryClient()
  const overview = useQuery({ queryKey: ['maintenance', 'overview'], queryFn: maintenanceApi.overview, refetchInterval: 15000 })
  const incidents = useQuery({ queryKey: ['maintenance', 'incidents'], queryFn: maintenanceApi.incidents, refetchInterval: 15000 })
  const incident = useQuery({ queryKey: ['maintenance', 'incident', selected], queryFn: () => maintenanceApi.incident(selected!), enabled: !!selected })
  const runs = useQuery({ queryKey: ['maintenance', 'runs'], queryFn: maintenanceApi.runs, refetchInterval: 15000 })
  const harnesses = useQuery({ queryKey: ['maintenance', 'harnesses'], queryFn: maintenanceApi.harnesses })
  const policy = useQuery({ queryKey: ['maintenance', 'policy'], queryFn: maintenanceApi.policy })
  const refreshAll = () => qc.invalidateQueries({ queryKey: ['maintenance'] })
  const mutate = <T,>(fn: (v: T) => Promise<unknown>, success: string) => ({
    mutationFn: fn,
    onSuccess: () => { toast({ type: 'success', message: success }); refreshAll() },
    onError: (e: Error) => toast({ type: 'error', message: e.message }),
  })
  const modeMut = useMutation(mutate((m: MaintenanceMode) => maintenanceApi.setMode(m), '模式已更新'))
  const [action, setAction] = useState<'investigate' | 'retry' | 'resolve' | 'suppress' | null>(null)
  const incidentAction = useMutation(mutate((a: 'investigate' | 'retry' | 'resolve' | 'suppress') => {
    if (a === 'resolve') return maintenanceApi.resolve(selected!, reason)
    if (a === 'suppress') return maintenanceApi.suppress(selected!, Number(seconds), reason)
    return (a === 'investigate' ? maintenanceApi.investigate : maintenanceApi.retry)(selected!)
  }, '事件操作已提交'))
  const harnessAction = useMutation(mutate(async (v: { name: string; revision?: string | number; retire?: boolean }) => v.retire ? maintenanceApi.retire(v.name, v.revision!) : maintenanceApi.activate(v.name, v.revision!), '规则操作已提交'))

  useEffect(() => {
    const controller = new AbortController()
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
    let retry = 0
    let lastSeq = 0
    const connect = async () => {
      setStreamState(retry ? `重连中（${retry}）` : '连接中')
      try {
        const res = await maintenanceApi.eventStream(controller.signal, lastSeq)
        if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`)
        retry = 0
        reader = res.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        setStreamState('已连接')
        while (!controller.signal.aborted) {
          const { done, value } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n')
          const frames = buffer.split('\n\n')
          buffer = frames.pop() ?? ''
          for (const frame of frames) {
            const data = frame.split('\n').filter(l => l.startsWith('data:')).map(l => l.slice(5).trim()).join('\n')
            if (!data) continue
            let parsed: MaintenanceEvent
            try {
              parsed = JSON.parse(data)
              const id = Number(frame.split('\n').find(l => l.startsWith('id:'))?.slice(3).trim())
              if (Number.isFinite(id)) lastSeq = id
              const event = frame.split('\n').find(l => l.startsWith('event:'))?.slice(6).trim()
              if (event) parsed = { ...parsed, event }
            } catch { parsed = { data } }
            setEvents(prev => [parsed, ...prev.filter(e => e.seq !== parsed.seq)].slice(0, 200))
          }
        }
        if (!controller.signal.aborted) throw new Error('连接已断开')
      } catch (e) {
        if (!controller.signal.aborted) {
          retry += 1
          setStreamState(`连接失败：${e instanceof Error ? e.message : '未知错误'}，重连中`)
          window.setTimeout(() => { if (!controller.signal.aborted) void connect() }, Math.min(30000, 1000 * 2 ** Math.min(retry, 5)))
        }
      }
    }
    void connect()
    return () => { controller.abort(); void reader?.cancel() }
  }, [])

  const o = overview.data ?? {}
  const mode = o.mode ?? policy.data?.mode ?? 'pause'
  const all = incidents.data ?? []
  const counts = o.incidents ?? {}
  const groupOf = (i: MaintenanceRecord) => {
    const s = String(i.status ?? 'open')
    if (['resolved', 'closed', 'suppressed'].includes(s)) return '已结束'
    if (['queued', 'investigating', 'executing', 'verifying', 'running'].includes(s)) return '处理中'
    if (['failed', 'blocked', 'approval', 'needs_review'].includes(s) || i.needs_approval) return '需人工'
    return '待处理'
  }
  const groups: { name: string; items: MaintenanceRecord[] }[] = ['待处理', '处理中', '需人工', '已结束'].map(name => ({ name, items: all.filter(i => groupOf(i) === name) }))
  const budgetUsed = o.budgets?.used ?? {}
  const running = (runs.data ?? []).filter(r => ['queued', 'running', 'investigating', 'executing', 'verifying'].includes(String(r.status)))
  const statusText = !o.enabled ? '自动维护未启用：目前只发现问题，不调用 AI。' : mode === 'pause' ? '已暂停：只持续发现问题，不调查、不修复。' : mode === 'observe' ? '观察模式：AI 正在逐个调查服务异常并给出方案，不会执行任何修改。' : '自动模式：AI 在预算、白名单和熔断保护内调查并修复。'
  const modeName = mode === 'pause' ? '暂停' : mode === 'observe' ? '观察' : '自动'
  const recent = all.slice(0, 5)
  const [reason, setReason] = useState('')
  const [seconds, setSeconds] = useState('86400')
  const [confirm, setConfirm] = useState<null | { type: 'resolve' | 'suppress'; id: string }>(null)
  const [filter, setFilter] = useState('')
  const [runFilter, setRunFilter] = useState('')
  const [ruleConfirm, setRuleConfirm] = useState<null | { type: 'activate' | 'retire'; name: string; revision: string | number }>(null)
  const [revisionChoice, setRevisionChoice] = useState<Record<string, string>>({})
  const d = incident.data ?? {}
  const item = d.incident ?? d
  const timeline = [...(d.events ?? []), ...(d.observations ?? [])].sort((a, b) => Number(a.ts ?? a.created_at ?? 0) - Number(b.ts ?? b.created_at ?? 0))
  const rules: MaintenanceRecord[][] = Object.values((harnesses.data ?? []).reduce((acc: Record<string, MaintenanceRecord[]>, h) => { (acc[text(h.name)] ??= []).push(h); return acc }, {}))
  const submitAction = () => {
    if (!confirm) return
    if (confirm.type === 'resolve') incidentAction.mutate('resolve')
    else incidentAction.mutate('suppress')
  }
  const confirmDisabled = confirm?.type === 'resolve' && !reason.trim()
  const budgetRows: [string, unknown, unknown][] = [
    ['调查运行', budgetUsed.runs, o.budgets?.limits?.daily_runs],
    ['自动变更', budgetUsed.changes, o.budgets?.limits?.daily_changes],
    ['服务重启', budgetUsed.restarts, o.budgets?.limits?.daily_restarts],
    ['模型费用', `$${Number(budgetUsed.cost ?? 0).toFixed(2)}`, `$${Number(o.budgets?.limits?.daily_cost ?? 0).toFixed(2)}`],
  ]
  return (
    <PageShell archetype="detail" header={<PageHeader title="OPS" description="AI 自动维护工作台：发现问题 → 调查 → 方案 → 受控修复 → 验证">
      <Button variant="outline" size="sm" onClick={refreshAll}><RefreshCw size={14} /> 刷新</Button>
      <PageAiAssistant page="harness" context={`OPS模式=${mode}, enabled=${o.enabled}\n${JSON.stringify(o).slice(0, 4000)}`} />
    </PageHeader>} main={
      <div className="space-y-5">
        <Tabs tabs={tabs} active={tab} onChange={id => { setTab(id); if (id !== 'incidents') setSelected(null) }} swipeable />
        {tab === 'overview' && <>
          <Card padding="md" className={!o.enabled || mode === 'pause' ? 'border-warn' : ''}>
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div><div className="flex items-center gap-2"><h2 className="text-lg font-semibold">自动维护{statusText.includes('未启用') ? '未启用' : mode === 'pause' ? '已暂停' : mode === 'observe' ? '观察中' : '运行中'}</h2><Badge variant={!o.enabled || mode === 'pause' ? 'warn' : 'ok'}>{modeName}</Badge></div><p className="mt-2 max-w-3xl text-sm text-ink-2">{statusText}</p></div>
              <div className="flex gap-2">{(['pause', 'observe', 'auto'] as const).map(m => <Button key={m} size="sm" variant={mode === m ? 'secondary' : 'outline'} disabled={modeMut.isPending || mode === m || (!o.enabled && m !== 'pause')} onClick={() => modeMut.mutate(m)}>{m === 'pause' ? '暂停' : m === 'observe' ? '观察' : '自动'}</Button>)}</div>
            </div>
          </Card>
          <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
            {[['待处理', groups[0]?.items.length], ['AI 处理中', running.length], ['需人工', groups[2]?.items.length], ['今日已解决', o.resolved_today ?? 0]].map(([label, value]) => <Card key={label} padding="md"><div className="text-xs text-muted">{label}</div><div className="mt-1 text-2xl font-semibold tnum">{text(value)}</div></Card>)}
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <Card padding="md"><h3 className="mb-3 text-sm font-semibold">现在需要关注 <span className="ml-auto text-xs text-muted">{(groups[0]?.items.length ?? 0) + (groups[2]?.items.length ?? 0)} 项</span></h3>
              {groups[0]?.items.slice(0, 4).map(i => <button key={text(i.id)} className="flex w-full items-center gap-2 border-b border-line py-3 text-left last:border-0" onClick={() => { setSelected(text(i.id)); setTab('incidents') }}><Badge variant={tone(i.severity)}>{text(i.severity)}</Badge><span className="min-w-0 flex-1 truncate text-sm">{text(i.summary ?? i.title)}</span><ChevronRight size={14} /></button>)}
              {!groups[0]?.items.length && <p className="py-6 text-sm text-muted">没有待处理事件。{groups[2]?.items.length ? `有 ${groups[2]?.items.length} 项需要人工介入。` : ''}</p>}
              <Button className="mt-3" size="sm" variant="outline" onClick={() => setTab('incidents')}>查看事件队列</Button>
            </Card>
            <Card padding="md"><h3 className="mb-3 text-sm font-semibold">AI 正在做什么 <span className="ml-auto text-xs text-muted">{running.length} 个运行</span></h3>
              {running.slice(0, 3).map(r => <div key={text(r.id)} className="border-b border-line py-3 text-sm last:border-0"><div className="flex justify-between gap-2"><span>{text(r.kind === 'investigate' ? '调查事件' : r.kind === 'remediate' ? '执行修复' : r.kind)}</span><Badge variant={tone(r.status)}>{text(r.status)}</Badge></div><p className="mt-1 text-xs text-muted">事件 {text(r.incident_id)} · {time(r.created_at)}</p></div>)}
              {!running.length && <p className="py-6 text-sm text-muted">当前没有运行中的任务。{o.enabled && mode === 'observe' ? '没有新的服务异常时，AI 会保持待命。' : ''}</p>}
              <h3 className="mb-3 mt-4 text-sm font-semibold">最近发现</h3>
              {recent.map(i => <div key={text(i.id)} className="flex items-center gap-2 py-2 text-xs"><Badge variant={tone(i.status)}>{text(i.status)}</Badge><span className="truncate">{text(i.summary)}</span></div>)}
            </Card>
          </div>
          <Card padding="md"><h3 className="mb-3 text-sm font-semibold">今日预算 <span className="ml-auto text-xs text-muted">{text(o.budgets?.period)}</span></h3>{budgetRows.map(([label, used, limit]) => <div key={String(label)} className="flex items-center justify-between border-b border-line py-2 text-sm last:border-0"><span>{label}</span><span className="tnum">{text(used ?? 0)} <span className="text-muted">/ {text(limit ?? '不限')}</span></span></div>)}</Card>
          {!!o.breakers?.length && <Card padding="md"><h3 className="mb-3 text-sm font-semibold">安全熔断</h3>{o.breakers.map((b: MaintenanceRecord, n: number) => <p key={n} className="py-2 text-sm"><Badge variant="bad">已熔断</Badge> {text(b.scope)}：{text(b.reason)}</p>)}</Card>}
        </>}
        {tab === 'incidents' && <Card padding="md"><h3 className="mb-3 text-sm font-semibold">事件队列 <span className="ml-auto text-xs text-muted">{all.length} 项</span></h3>
          <input aria-label="筛选事件" className="mb-4 h-10 w-full rounded-xs border border-line bg-transparent px-3 text-sm" placeholder="按摘要、资源或来源筛选" value={filter} onChange={e => setFilter(e.target.value)} />
          {groups.map(g => <section key={g.name} className="mb-5"><h3 className="mb-2 flex items-center gap-2 text-sm font-semibold">{g.name}<Badge variant="muted">{g.items.filter(i => `${i.summary} ${i.resource} ${i.source}`.toLowerCase().includes(filter.toLowerCase())).length}</Badge></h3>
            {g.items.filter(i => `${i.summary} ${i.resource} ${i.source}`.toLowerCase().includes(filter.toLowerCase())).map(i => <button key={text(i.id)} onClick={() => setSelected(text(i.id))} className={`flex w-full flex-wrap items-center gap-2 rounded-xs px-2 py-3 text-left hover:bg-surface-2 ${selected === text(i.id) ? 'bg-surface-2' : ''}`}><Badge variant={tone(i.status)}>{text(i.status)}</Badge><Badge variant={tone(i.severity)}>{text(i.severity)}</Badge><span className="min-w-0 flex-1 truncate text-sm">{text(i.summary ?? i.title)}</span><span className="text-xs text-muted">{text(i.resource)}</span><span className="text-xs text-muted">{time(i.created_at)}</span><ChevronRight size={14} /></button>)}
            {!g.items.length && <p className="px-2 py-3 text-xs text-muted">此分组暂无事件</p>}
          </section>)}
          {selected && <div className="mt-4 border-t border-line pt-4"><div className="mb-3 flex items-center justify-between"><h3 className="font-semibold">事件详情</h3><Button variant="ghost" size="sm" onClick={() => setSelected(null)}>关闭</Button></div>
            {incident.isLoading ? <Skeleton height={120} /> : <>
              <h2 className="text-base font-semibold">{text(item.summary ?? item.title)}</h2><div className="mt-2 flex gap-2"><Badge variant={tone(item.status)}>{text(item.status)}</Badge><Badge variant={tone(item.severity)}>{text(item.severity)}</Badge><span className="text-xs text-muted">{text(item.id)}</span></div>
              <div className="mt-4 grid gap-3 sm:grid-cols-2">{[['发生了什么', item.summary], ['影响资源', item.resource], ['发现来源', item.source], ['首次发现', time(item.created_at)], ['AI 判断', typeof item.diagnosis === 'string' ? item.diagnosis : item.diagnosis?.summary ?? item.diagnosis?.diagnosis], ['处理方案', Array.isArray(item.plan?.actions) ? item.plan.actions.map((a: MaintenanceRecord) => text(a.description ?? a.op)).join('；') : item.plan?.summary]].map(([label, value]) => <div key={String(label)} className="rounded-md bg-surface-2 p-3"><div className="text-xs text-muted">{label}</div><p className="mt-1 whitespace-pre-wrap text-sm">{text(value)}</p></div>)}</div>
              <div className="mt-4 flex flex-wrap gap-2"><Button size="sm" disabled={incidentAction.isPending || item.status === 'resolved' || mode === 'pause'} onClick={() => incidentAction.mutate('investigate')}>AI 调查</Button><Button size="sm" variant="outline" disabled={incidentAction.isPending || item.status === 'resolved' || mode === 'pause'} onClick={() => incidentAction.mutate('retry')}>重新调查</Button><Button size="sm" variant="outline" disabled={incidentAction.isPending || item.status === 'resolved'} onClick={() => { setReason(''); setConfirm({ type: 'resolve', id: selected }) }}>标记解决</Button><Button size="sm" variant="ghost" disabled={incidentAction.isPending} onClick={() => { setReason(''); setConfirm({ type: 'suppress', id: selected }) }}>暂时抑制</Button></div>
              <Timeline detail={d} />
              <details className="mt-4"><summary className="cursor-pointer text-xs text-muted">技术证据与原始数据</summary><JsonBlock value={d} /></details>
            </>}
          </div>}
        </Card>}
        {tab === 'harnesses' && <div className="grid gap-4 xl:grid-cols-2">{rules.map(rows => { const h = rows[0] ?? {}; const name = text(h.name); const active = rows.find(r => r.active || r.status === 'active' || Number(r.revision) === Number(h.active_revision)); const revision = revisionChoice[name] ?? text(active?.revision ?? h.active_revision ?? rows[0]?.revision); return <Card key={name} padding="md"><div className="flex flex-wrap items-center gap-2"><GitBranch size={16} /><h3 className="font-semibold">{name}</h3><Badge variant={tone(active?.status ?? h.status)}>{text(active?.status ?? h.status ?? '维护规则')}</Badge></div><p className="mt-2 text-sm text-ink-2">{text(h.description ?? h.purpose ?? '按固定步骤检查、处理并验证重复性运维问题。')}</p><p className="mt-1 text-xs text-muted">当前生效：r{text(active?.revision ?? h.active_revision ?? '—')} · {text(h.runner ?? h.host ?? h.pod ?? '默认执行环境')}</p>
          <HarnessTopology doc={active?.definition ?? active?.document ?? active?.harness ?? active} />
          <div className="mt-3 flex flex-wrap items-center gap-2"><select aria-label={`${name} 目标版本`} className="h-9 rounded-xs border border-line bg-surface-1 px-2 text-sm" value={revision} onChange={e => setRevisionChoice(v => ({ ...v, [name]: e.target.value }))}>{rows.map(r => <option key={text(r.revision)} value={text(r.revision)}>r{text(r.revision)}{Number(r.revision) === Number(active?.revision) ? '（当前）' : ''}</option>)}</select><Button size="sm" variant="outline" disabled={!revision || harnessAction.isPending} onClick={() => setRuleConfirm({ type: 'activate', name, revision })}>激活此版本</Button>{active && <Button size="sm" variant="ghost" disabled={harnessAction.isPending} onClick={() => setRuleConfirm({ type: 'retire', name, revision: text(active.revision) })}>退役规则</Button>}</div>
        </Card> })}{harnesses.isLoading && <Skeleton height={200} />}{!rules.length && !harnesses.isLoading && <Card padding="md"><p className="text-sm text-muted">暂无自动维护规则。AI 修复成功后会产生草稿规则，校验后在此激活。</p></Card>}</div>}
        {tab === 'runs' && <Card padding="md"><h3 className="mb-3 text-sm font-semibold">运行记录 <span className="ml-auto text-xs text-muted">{runs.data?.length ?? 0} 次</span></h3><select aria-label="运行状态筛选" className="mb-3 h-9 rounded-xs border border-line bg-surface-1 px-2 text-sm" value={runFilter} onChange={e => setRunFilter(e.target.value)}><option value="">全部状态</option>{Array.from(new Set((runs.data ?? []).map(r => String(r.status)))).map(s => <option key={s} value={s}>{s}</option>)}</select><DataTable columns={[
          { key: 'id', title: '运行', minWidth: 130, priority: 'primary', render: r => <span className="font-mono text-xs">{text(r.id)}</span> },
          { key: 'status', title: '状态', minWidth: 90, render: r => <Badge variant={tone(r.status)}>{text(r.status)}</Badge> },
          { key: 'kind', title: '阶段', minWidth: 100, render: r => text(r.kind === 'investigate' ? 'AI 调查' : r.kind === 'remediate' ? '修复验证' : r.kind) },
          { key: 'incident', title: '关联事件', minWidth: 120, render: r => text(r.incident_id) },
          { key: 'error', title: '结果', minWidth: 180, render: r => text(r.error ?? r.result?.reason ?? r.result?.status) },
          { key: 'time', title: '开始时间', minWidth: 150, priority: 'secondary', render: r => time(r.started_at ?? r.created_at) },
        ]} data={(runs.data ?? []).filter(r => !runFilter || r.status === runFilter)} keyFn={r => text(r.id)} empty={<p className="py-8 text-center text-sm text-muted">暂无运行记录</p>} /></Card>}
        {tab === 'budgets' && <><Card padding="md"><h3 className="mb-3 text-sm font-semibold">预算使用 <span className="ml-auto text-xs text-muted">{text(o.budgets?.period)}</span></h3>{budgetRows.map(([label, used, limit]) => <div key={String(label)} className="border-b border-line py-3 last:border-0"><div className="flex justify-between text-sm"><span>{label}</span><span className="tnum">{text(used ?? 0)} / {text(limit ?? '不限')}</span></div>{Number(limit) > 0 && <div className="mt-2 h-1.5 rounded-full bg-surface-3"><div className="h-full rounded-full bg-accent" style={{ width: `${Math.min(100, Number(used ?? 0) / Number(limit) * 100)}%` }} /></div>}</div>)}</Card><Card padding="md"><h3 className="mb-3 text-sm font-semibold">安全熔断 <span className="ml-auto text-xs text-muted">{o.breakers?.length ? `${o.breakers.length} 个生效` : '全部正常'}</span></h3>{o.breakers?.length ? o.breakers.map((b: MaintenanceRecord, n: number) => <div key={n} className="py-2 text-sm"><Badge variant="bad">{text(b.scope)}</Badge> {text(b.reason)} · 至 {time(Number(b.until_ts) * 1000)}</div>) : <p className="text-sm text-muted">当前没有熔断。安全类事件仍需人工处理，不会自动送 LLM。</p>}</Card><Card padding="md"><details><summary className="cursor-pointer text-sm font-medium">完整策略参数</summary><JsonBlock value={policy.data ?? {}} /></details></Card></>}
        {tab === 'events' && <Card padding="md"><div className="mb-3 flex items-center justify-between"><h3 className="mb-3 text-sm font-semibold" title="实时事件" /><div className="flex items-center gap-2"><Badge variant={tone(streamState === '已连接' ? 'ok' : 'warn')}>{streamState}</Badge><Button size="sm" variant="ghost" onClick={() => setEvents([])}>清空</Button></div></div><div className="max-h-[65vh] space-y-2 overflow-auto">{events.map((e, i) => <div key={i} className="rounded-md border border-line p-3"><div className="mb-1 flex flex-wrap gap-2 text-xs text-muted"><span className="font-mono">{text(e.seq ?? e.id)}</span><Badge variant={tone(e.kind ?? e.type ?? e.event)}>{text(e.kind ?? e.type ?? e.event)}</Badge><span>{time(Number(e.created_at ?? e.ts ?? e.timestamp ?? 0) * (e.created_at !== undefined ? 1000 : 1))}</span></div><p className="whitespace-pre-wrap text-sm">{typeof e.data === 'string' ? e.data : text((e.data as MaintenanceRecord | undefined)?.summary ?? (e.data as MaintenanceRecord | undefined)?.reason ?? (e.data as MaintenanceRecord | undefined)?.status ?? e.data)}</p><details><summary className="mt-1 cursor-pointer text-xs text-muted">详情</summary><JsonBlock value={e} /></details></div>)}{!events.length && <p className="py-10 text-center text-sm text-muted">等待事件…</p>}</div></Card>}
        <Dialog open={!!confirm} onClose={() => setConfirm(null)} title={confirm?.type === 'resolve' ? '确认事件已解决' : '暂时抑制事件'} description={confirm?.type === 'resolve' ? '请说明解决原因，此操作会关闭事件。' : '抑制期间不自动调查；到期后重新评估。'}>
          {confirm?.type === 'resolve' ? <textarea aria-label="解决原因" className="min-h-24 w-full rounded-xs border border-line bg-surface-1 p-2 text-sm" value={reason} onChange={e => setReason(e.target.value)} placeholder="例如：服务已恢复，健康检查通过" /> : <div className="space-y-3"><select aria-label="抑制时长" className="h-10 w-full rounded-xs border border-line bg-surface-1 px-2 text-sm" value={seconds} onChange={e => setSeconds(e.target.value)}><option value="3600">1 小时</option><option value="86400">1 天</option><option value="604800">7 天</option></select><textarea aria-label="抑制原因" className="min-h-20 w-full rounded-xs border border-line bg-surface-1 p-2 text-sm" value={reason} onChange={e => setReason(e.target.value)} placeholder="可选：计划维护、已知误报等" /></div>}
          <div className="mt-4 flex justify-end gap-2"><Button variant="outline" onClick={() => setConfirm(null)}>取消</Button><Button variant="danger" loading={incidentAction.isPending} disabled={confirmDisabled} onClick={submitAction}>确认</Button></div>
        </Dialog>
        <Dialog open={!!ruleConfirm} onClose={() => setRuleConfirm(null)} title={ruleConfirm?.type === 'activate' ? '激活规则版本' : '退役规则'} description={ruleConfirm?.type === 'activate' ? `将 ${ruleConfirm?.name} 的当前执行定义切换为 r${ruleConfirm?.revision}。` : `退役 ${ruleConfirm?.name} 后，该规则不再参与自动维护。历史记录保留。`}><div className="mt-4 flex justify-end gap-2"><Button variant="outline" onClick={() => setRuleConfirm(null)}>取消</Button><Button loading={harnessAction.isPending} onClick={() => { if (ruleConfirm) harnessAction.mutate({ name: ruleConfirm.name, revision: ruleConfirm.revision, retire: ruleConfirm.type === 'retire' }); setRuleConfirm(null) }}>确认</Button></div></Dialog>
      </div>
    } />
  )
}

function HarnessTopology({ doc }: { doc: unknown }) {
  const value = doc as MaintenanceRecord
  const nodes = Array.isArray(value?.nodes) ? value.nodes : Array.isArray(value?.steps) ? value.steps : []
  const edges = Array.isArray(value?.edges) ? value.edges : []
  if (!nodes.length) return null
  const id = (n: MaintenanceRecord) => String(n.id ?? n.name ?? '')
  const positions = new Map<string, { x: number; y: number }>()
  const levels = new Map<string, number>()
  const levelOf = (key: string, seen = new Set<string>()): number => {
    if (levels.has(key)) return levels.get(key)!
    if (seen.has(key)) return 0
    seen.add(key)
    const incoming = edges.filter(e => String(e.to ?? e.target) === key)
    const level = incoming.length ? 1 + Math.max(...incoming.map(e => levelOf(String(e.from ?? e.source), seen))) : 0
    levels.set(key, level)
    return level
  }
  nodes.forEach(n => { const key = id(n); const level = levelOf(key); positions.set(key, { x: 30 + level * 220, y: 30 + (positions.size % 4) * 100 }) })
  const width = Math.max(520, ...Array.from(positions.values()).map(p => p.x + 180))
  return <div className="mt-3 overflow-auto rounded-md border border-line bg-surface-2 p-3">
    <h5 className="mb-2 text-xs font-semibold text-muted">Topo 拓扑图</h5>
    <svg viewBox={`0 0 ${width} 460`} className="min-w-[520px]" role="img" aria-label="Harness 拓扑图">
      <defs><marker id="ops-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="currentColor" className="text-muted" /></marker></defs>
      {edges.map((e, i) => { const from = positions.get(String(e.from ?? e.source)); const to = positions.get(String(e.to ?? e.target)); if (!from || !to) return null; return <line key={i} x1={from.x + 160} y1={from.y + 28} x2={to.x} y2={to.y + 28} stroke="currentColor" className="text-line-strong" markerEnd="url(#ops-arrow)" /> })}
      {nodes.map((n, i) => { const p = positions.get(id(n)) ?? { x: 30, y: 30 + i * 100 }; return <g key={id(n) || i} transform={`translate(${p.x},${p.y})`}><rect width="160" height="56" rx="8" className="fill-surface-1 stroke-line-strong" /><text x="10" y="22" className="fill-ink text-xs font-medium">{String(n.label ?? n.agent ?? n.name ?? id(n)).slice(0, 20)}</text><text x="10" y="41" className="fill-muted text-[10px]">{String(n.id ?? n.name ?? '').slice(0, 24)}</text></g> })}
    </svg>
  </div>
}

function Timeline({ detail }: { detail?: MaintenanceRecord }) {
  const timeline = [...(detail?.events ?? []), ...(detail?.observations ?? [])].sort((a, b) => Number(a.ts ?? a.created_at ?? 0) - Number(b.ts ?? b.created_at ?? 0))
  if (!timeline.length) return null
  return <div className="mt-5"><h4 className="mb-3 text-sm font-semibold">处理时间线</h4><ol className="space-y-3 border-l border-line pl-4">{timeline.map((e: MaintenanceRecord, i: number) => <li key={i}><div className="flex flex-wrap items-center gap-2"><Badge variant={tone(e.status ?? e.type)}>{text(e.status ?? e.type ?? e.kind)}</Badge><span className="text-xs text-muted">{time(e.ts ?? e.created_at)}</span></div><p className="mt-1 text-sm">{text(e.message ?? e.summary ?? e.action ?? e.kind)}</p></li>)}</ol></div>
}
