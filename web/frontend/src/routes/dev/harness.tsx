import { useEffect, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Activity, Bot, CheckCircle2, ChevronDown, ChevronRight, CirclePause, Clock3, Gauge, GitBranch, Package, Play, Plus, RefreshCw, Settings, ShieldAlert, Square, Trash2 } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import { Card } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { DataTable } from '@/components/ui/DataTable'
import { Skeleton } from '@/components/ui/Skeleton'
import { Dialog } from '@/components/ui/Dialog'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { Tabs } from '@/components/ui/Tabs'
import { maintenanceApi, type MaintenanceRecord, type MaintenanceMode, type MaintenanceEvent } from '@/api/maintenance'

import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'

const tabs = [
  { key: 'overview', label: '总览' },
  { key: 'incidents', label: '事件' },
  { key: 'runs', label: '运行记录' },
  { key: 'harnesses', label: 'Harness 版本' },
  { key: 'budgets', label: '预算与熔断' },
  { key: 'events', label: '实时事件' },
  { key: 'legacy', label: '旧版 DAG 查看器' },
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
    const fns = { investigate: maintenanceApi.investigate, retry: maintenanceApi.retry, resolve: maintenanceApi.resolve, suppress: maintenanceApi.suppress }
    return fns[a](selected!)
  }, '事件操作已提交'))
  const harnessAction = useMutation(mutate(async (v: { name: string; revision?: string | number }) => v.revision !== undefined ? maintenanceApi.activate(v.name, v.revision) : maintenanceApi.retire(v.name), 'Harness 操作已提交'))

  useEffect(() => {
    const controller = new AbortController()
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
    let connected = false
    const connect = async () => {
      setStreamState('连接中')
      try {
        const res = await maintenanceApi.eventStream(controller.signal)
        if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`)
        if (connected) { await res.body.cancel(); return }
        connected = true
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
            try { parsed = JSON.parse(data) } catch { parsed = { data } }
            setEvents(prev => [parsed, ...prev].slice(0, 200))
          }
        }
        if (!controller.signal.aborted) setStreamState('已断开，重连中')
      } catch (e) {
        if (!controller.signal.aborted) setStreamState(`连接失败：${e instanceof Error ? e.message : '未知错误'}`)
      }
    }
    void connect()
    const timer = window.setInterval(() => { if (!controller.signal.aborted) setStreamState('重连中') }, 30000)
    return () => { controller.abort(); window.clearInterval(timer); void reader?.cancel() }
  }, [])

  const o = overview.data ?? {}
  const mode = o.mode ?? policy.data?.mode ?? 'pause'
  const list = (v: unknown, key: string): MaintenanceRecord[] => Array.isArray(v) ? v : (v as any)?.[key] ?? []
  const counts = o.incidents ?? o.counts ?? o.stats ?? {}
  const activeIncidents = typeof counts.active === 'number' ? counts.active : Object.entries(counts)
    .filter(([status]) => !['resolved', 'suppressed'].includes(status))
    .reduce((sum, [, n]) => sum + (typeof n === 'number' ? n : 0), 0)
  const budgetUsed = o.budgets?.used ?? {}
  const runningRuns = (runs.data ?? []).filter(r => ['queued', 'running', 'investigating', 'executing', 'verifying'].includes(String(r.status))).length
  const cards = [
    { label: '当前模式', value: mode, icon: ShieldAlert },
    { label: '活跃事件', value: activeIncidents, icon: Activity },
    { label: '运行中', value: runningRuns, icon: RefreshCw },
    { label: '今日预算用量', value: `$${Number(budgetUsed.cost ?? 0).toFixed(2)} / $${Number(o.budgets?.limits?.daily_cost ?? 0).toFixed(2)}`, icon: Gauge },
  ]
  return (
    <PageShell archetype="detail" header={<PageHeader title="OPS" description="AI 自主维护控制台：事件、运行、版本与安全边界">
      <Button variant="outline" size="sm" onClick={refreshAll}><RefreshCw size={14} /> 刷新</Button>
      <PageAiAssistant page="harness" context={`OPS模式=${mode}\n${JSON.stringify(o).slice(0, 4000)}`} />
    </PageHeader>} main={
      <div className="space-y-5">
        <Tabs tabs={tabs} active={tab} onChange={id => { setTab(id); if (id !== 'incidents') setSelected(null) }} swipeable />
        {tab === 'legacy' ? <LegacyDevHarness /> : <>
        {(tab === 'overview' || tab === 'budgets') && <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {cards.map(c => <Card key={c.label} padding="md"><div className="flex items-center gap-2 text-xs text-muted"><c.icon size={14} />{c.label}</div><div className="mt-2 text-2xl font-semibold tnum">{text(c.value)}</div></Card>)}
        </div>}
        {tab === 'overview' && <Card padding="md"><div className="flex flex-wrap items-center justify-between gap-3">
          <div><h3 className="text-sm font-semibold">自治模式</h3><p className="mt-1 text-xs text-muted">暂停：不执行动作；观察：只调查；自动：在预算与白名单内执行。</p></div>
          <div className="flex flex-wrap gap-2">{(['pause', 'observe', 'auto'] as const).map(m => <Button key={m} size="sm" variant={mode === m ? 'secondary' : 'outline'} disabled={modeMut.isPending || mode === m} onClick={() => modeMut.mutate(m)}>{m === 'pause' ? '暂停' : m === 'observe' ? '观察' : '自动'}</Button>)}</div>
        </div></Card>}
        {tab === 'overview' && <Card padding="md"><SectionHeader title="运行概览" meta={`更新于 ${time(Date.now())}`}>自动刷新</SectionHeader>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <div className="rounded-md border border-line p-4">
              <h4 className="mb-3 text-sm font-semibold">事件状态</h4>
              <div className="space-y-2">{Object.entries(counts).length ? Object.entries(counts).map(([status, n]) => <div key={status} className="flex items-center justify-between text-sm"><Badge variant={tone(status)}>{text(status)}</Badge><span className="tnum font-medium">{text(n)}</span></div>) : <p className="text-sm text-muted">暂无事件</p>}</div>
              <p className="mt-3 text-xs text-muted">今日已解决：{text(o.resolved_today ?? 0)}</p>
            </div>
            <div className="rounded-md border border-line p-4">
              <h4 className="mb-3 text-sm font-semibold">预算使用</h4>
              <div className="space-y-2">{[
                ['调查运行', budgetUsed.runs, o.budgets?.limits?.daily_runs],
                ['自动变更', budgetUsed.changes, o.budgets?.limits?.daily_changes],
                ['服务重启', budgetUsed.restarts, o.budgets?.limits?.daily_restarts],
                ['模型费用', `$${Number(budgetUsed.cost ?? 0).toFixed(2)}`, `$${Number(o.budgets?.limits?.daily_cost ?? 0).toFixed(2)}`],
              ].map(([label, used, limit]) => <div key={String(label)} className="flex items-center justify-between gap-3 text-sm"><span className="text-muted">{label}</span><span className="tnum">{text(used ?? 0)} <span className="text-muted">/ {text(limit ?? '—')}</span></span></div>)}</div>
              <p className="mt-3 text-xs text-muted">预算日：{text(o.budgets?.period)}</p>
            </div>
            <div className="rounded-md border border-line p-4 lg:col-span-2">
              <div className="mb-3 flex items-center justify-between"><h4 className="text-sm font-semibold">熔断器</h4><Badge variant={Array.isArray(o.breakers) && o.breakers.length ? 'bad' : 'ok'}>{Array.isArray(o.breakers) && o.breakers.length ? `${o.breakers.length} 个生效中` : '全部正常'}</Badge></div>
              {Array.isArray(o.breakers) && o.breakers.length ? <div className="space-y-2">{o.breakers.map((b: MaintenanceRecord, i: number) => <div key={i} className="flex flex-wrap justify-between gap-2 rounded-md bg-surface-2 p-3 text-sm"><span>{text(b.scope)}</span><span className="text-muted">{text(b.reason)} · 至 {time(b.until_ts ? b.until_ts * 1000 : undefined)}</span></div>)}</div> : <p className="text-sm text-muted">当前没有熔断，自动维护在启用后可按预算执行。</p>}
            </div>
          </div>
        </Card>}
        {tab === 'incidents' && <Card padding="md">
          <SectionHeader title="事件列表" meta={`${incidents.data?.length ?? 0} 条`}>查看</SectionHeader>
          {incidents.isLoading ? <Skeleton height={160} /> : <div className="divide-y divide-line">
            {(incidents.data ?? []).map(item => { const id = text(item.id ?? item.incident_id); return <button key={id} type="button" onClick={() => setSelected(id)} className="flex w-full flex-wrap items-center gap-2 py-3 text-left hover:bg-surface-2 rounded-xs px-2">
              <Badge variant={tone(item.status ?? item.severity)}>{text(item.status ?? item.severity)}</Badge><span className="font-medium text-sm">{text(item.title ?? item.summary ?? id)}</span><span className="text-xs text-muted">{text(item.source ?? item.pod ?? item.target)}</span><span className="ml-auto text-xs text-muted">{time(item.created_at ?? item.ts)}</span><ChevronRight size={14} />
            </button> })}
            {!incidents.data?.length && <p className="py-8 text-center text-sm text-muted">暂无事件</p>}
          </div>}
          {selected && <div className="mt-4 border-t border-line pt-4">
            <div className="mb-3 flex items-center justify-between gap-2"><h3 className="font-semibold text-sm">事件详情 · {selected}</h3><Button variant="ghost" size="sm" onClick={() => setSelected(null)}>关闭</Button></div>
            {incident.isLoading ? <Skeleton height={100} /> : <JsonBlock value={incident.data ?? {}} />}
            <div className="mt-3 flex flex-wrap gap-2">
              <Button size="sm" variant="outline" disabled={incidentAction.isPending} onClick={() => maintenanceApi.investigate(selected).then(() => { toast({ type: 'success', message: '已提交调查' }); refreshAll() }).catch((e: Error) => toast({ type: 'error', message: e.message }))}>调查</Button>
              <Button size="sm" variant="outline" disabled={incidentAction.isPending} onClick={() => maintenanceApi.retry(selected).then(() => { toast({ type: 'success', message: '已提交重试' }); refreshAll() }).catch((e: Error) => toast({ type: 'error', message: e.message }))}>重试</Button>
              <Button size="sm" variant="outline" disabled={incidentAction.isPending} onClick={() => maintenanceApi.resolve(selected).then(() => { toast({ type: 'success', message: '已标记解决' }); refreshAll() }).catch((e: Error) => toast({ type: 'error', message: e.message }))}>标记解决</Button>
              <Button size="sm" variant="ghost" disabled={incidentAction.isPending} onClick={() => maintenanceApi.suppress(selected).then(() => { toast({ type: 'success', message: '已抑制事件' }); refreshAll() }).catch((e: Error) => toast({ type: 'error', message: e.message }))}>抑制</Button>
            </div>
            <Timeline detail={incident.data} />
          </div>}
        </Card>}
        {tab === 'runs' && <Card padding="md"><SectionHeader title="运行记录">查看</SectionHeader>{runs.isLoading ? <Skeleton height={160} /> : <DataTable columns={[
          { key: 'id', title: '运行', minWidth: 140, priority: 'primary', render: r => <span className="font-mono text-xs">{text(r.id ?? r.run_id)}</span> },
          { key: 'status', title: '状态', minWidth: 80, render: r => <Badge variant={tone(r.status)}>{text(r.status)}</Badge> },
          { key: 'harness', title: 'Harness', minWidth: 120, render: r => text(r.harness ?? r.harness_name) },
          { key: 'incident', title: '事件', minWidth: 100, render: r => text(r.incident_id) },
          { key: 'time', title: '开始时间', minWidth: 150, priority: 'secondary', render: r => time(r.started_at ?? r.created_at) },
        ]} data={list(runs.data, 'runs')} keyFn={(r) => text(r.id ?? r.run_id)} empty={<p className="py-8 text-center text-sm text-muted">暂无运行记录</p>} />}</Card>}
        {tab === 'harnesses' && <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">{(harnesses.data ?? []).map((h, i) => { const name = text(h.name ?? h.harness); const revisions = list(h.revisions, 'revisions'); return <Card key={name + i} padding="md">
          <div className="flex flex-wrap items-center gap-2"><GitBranch size={16} /><h3 className="font-semibold text-sm">{name}</h3><Badge variant={tone(h.status ?? h.state)}>{text(h.status ?? h.state)}</Badge></div>
          <p className="mt-2 text-xs text-muted">当前版本：{text(h.active_revision ?? h.revision ?? h.current_revision)}</p>
          <div className="mt-3 space-y-2">{revisions.map((r, ri) => <div key={ri} className="rounded-md bg-surface-2 p-2"><div className="flex flex-wrap items-center gap-2"><Badge variant="muted">r{text(r.revision ?? r.id)}</Badge><span className="text-xs text-muted">{time(r.created_at)}</span><Button size="sm" variant="outline" disabled={harnessAction.isPending} onClick={() => harnessAction.mutate({ name, revision: r.revision ?? r.id })}>激活</Button></div><HarnessTopology doc={r.definition ?? r.document ?? r.doc ?? r.harness ?? r} /></div>)}</div>
          {h.active_revision !== undefined && <Input aria-label={`${name} 目标版本`} placeholder="目标版本号" defaultValue="" onBlur={e => { if (e.target.value) e.target.dataset.revision = e.target.value }} />}
          <div className="mt-3 flex flex-wrap gap-2"><Button size="sm" variant="outline" disabled={harnessAction.isPending || h.active_revision === undefined} onClick={e => { const input = e.currentTarget.parentElement?.parentElement?.querySelector('input'); harnessAction.mutate({ name, revision: input?.value ?? h.active_revision }) }}>激活指定版本</Button><Button size="sm" variant="ghost" disabled={harnessAction.isPending} onClick={() => harnessAction.mutate({ name })}>退役</Button></div>
        </Card>})}{harnesses.isLoading && <Skeleton height={200} />}{!harnesses.data?.length && !harnesses.isLoading && <p className="text-sm text-muted">暂无 Harness</p>}</div>}
        {tab === 'budgets' && <Card padding="md"><SectionHeader title="策略、预算与熔断器">只读</SectionHeader><JsonBlock value={policy.data ?? {}} /></Card>}
        {tab === 'events' && <Card padding="md"><div className="mb-3 flex items-center justify-between"><SectionHeader title="实时事件流">SSE</SectionHeader><div className="flex items-center gap-2"><Badge variant={tone(streamState === '已连接' ? 'ok' : 'warn')}>{streamState}</Badge><Button size="sm" variant="ghost" onClick={() => setEvents([])}>清空</Button></div></div>
          <div className="max-h-[65vh] space-y-2 overflow-auto">{events.map((e, i) => <div key={i} className="rounded-md border border-line p-3"><div className="mb-1 flex flex-wrap gap-2 text-xs text-muted"><span className="font-mono">{text(e.id)}</span><Badge variant={tone(e.type ?? e.event ?? e.level)}>{text(e.type ?? e.event ?? e.level)}</Badge><span>{time(e.ts ?? e.timestamp ?? e.time)}</span></div><pre className="whitespace-pre-wrap break-words text-xs font-mono">{typeof e.data === 'string' ? e.data : JSON.stringify(e, null, 2)}</pre></div>)}{!events.length && <p className="py-10 text-center text-sm text-muted">等待事件…</p>}</div>
        </Card>}
        </>}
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
  const timeline = Array.isArray(detail?.timeline) ? detail.timeline : Array.isArray(detail?.events) ? detail.events : []
  if (!timeline.length) return null
  return <div className="mt-5"><h4 className="mb-3 text-sm font-semibold">事件时间线</h4><ol className="space-y-3 border-l border-line pl-4">{timeline.map((e: MaintenanceRecord, i: number) => <li key={i}><div className="flex flex-wrap items-center gap-2"><Badge variant={tone(e.status ?? e.type)}>{text(e.status ?? e.type ?? e.action)}</Badge><span className="text-xs text-muted">{time(e.ts ?? e.created_at ?? e.timestamp)}</span></div><p className="mt-1 text-sm">{text(e.message ?? e.summary ?? e.action)}</p></li>)}</ol></div>
}

function LegacyDevHarness() {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()

  const [expandedHarness, setExpandedHarness] = useState<string | null>(null)
  const [newSessionOpen, setNewSessionOpen] = useState(false)
  const [sessionMode, setSessionMode] = useState('agent')
  const [sessionsOpen, setSessionsOpen] = useState(false)
  const [deleteSessionTarget, setDeleteSessionTarget] = useState<string | null>(null)
  const [deleteHarnessTarget, setDeleteHarnessTarget] = useState<string | null>(null)
  const [harnessFind, setHarnessFind] = useState('')

  const { data: agents, isLoading } = useQuery<any[]>({
    queryKey: ['agents'],
    queryFn: () => api.get<any>('/agents').then(d => d.agents ?? d),
  })

  const { data: harnesses } = useQuery<string[]>({
    queryKey: ['harnesses'],
    queryFn: () => fetch('/harness/list', { credentials: 'same-origin' }).then(r => r.json()).then(d => d.names ?? d),
  })

  const { data: sessions } = useQuery<any[]>({
    queryKey: ['agent-sessions'],
    queryFn: () => api.get('/agents/sessions'),
  })

  const { data: harnessDetail } = useQuery<any>({
    queryKey: ['harness-detail', expandedHarness],
    queryFn: () => fetch(`/harness/def?name=${expandedHarness}`, { credentials: 'same-origin' }).then(r => r.json()),
    enabled: !!expandedHarness,
  })

  const { data: storeHarnesses } = useQuery<any[]>({
    queryKey: ['harness-store'],
    queryFn: () => fetch('/harness/store', { credentials: 'same-origin' }).then(r => r.json()).then(d => d.published ?? d),
  })

  const runMut = useMutation({
    mutationFn: (data: any) => api.post('/agents/run', data),
    onSuccess: () => toast({ type: 'success', message: 'Agent 运行中' }),
    onError: (e: any) => toast({ type: 'error', message: e?.message || '运行失败' }),
  })

  const stopMut = useMutation({
    mutationFn: (run_id: string) => api.post('/agents/stop', { run_id }),
    onSuccess: () => { toast({ type: 'success', message: '已停止' }); qc.invalidateQueries({ queryKey: ['agents'] }) },
    onError: () => toast({ type: 'error', message: '停止失败' }),
  })

  const newSessionMut = useMutation({
    mutationFn: (mode: string) => api.post('/agents/session/new', { mode }),
    onSuccess: () => { toast({ type: 'success', message: '会话已创建' }); qc.invalidateQueries({ queryKey: ['agent-sessions'] }); setNewSessionOpen(false) },
    onError: () => toast({ type: 'error', message: '创建失败' }),
  })

  const loadSessionMut = useMutation({
    mutationFn: (id: string) => api.get(`/agents/session/load?id=${id}`),
    onSuccess: () => toast({ type: 'success', message: '会话已加载' }),
    onError: () => toast({ type: 'error', message: '加载失败' }),
  })

  const deleteSessionMut = useMutation({
    mutationFn: (id: string) => api.post('/agents/session/delete', { id }),
    onSuccess: () => { toast({ type: 'success', message: '会话已删除' }); setDeleteSessionTarget(null); qc.invalidateQueries({ queryKey: ['agent-sessions'] }) },
    onError: () => toast({ type: 'error', message: '删除失败' }),
  })

  const runHarnessMut = useMutation({
    mutationFn: (name: string) => api.post(`/harnesses/${name}/run`),
    onSuccess: () => toast({ type: 'success', message: '编排已启动' }),
    onError: () => toast({ type: 'error', message: '启动失败' }),
  })

  const deleteHarnessMut = useMutation({
    mutationFn: (name: string) => fetch(`/harness/delete?name=${name}`, { credentials: 'same-origin', method: 'POST' }).then(r => r.json()),
    onSuccess: () => { toast({ type: 'success', message: '编排已删除' }); setDeleteHarnessTarget(null); qc.invalidateQueries({ queryKey: ['harnesses'] }); setExpandedHarness(null) },
    onError: () => toast({ type: 'error', message: '删除失败' }),
  })

  const harnessQuery = harnessFind.trim().toLowerCase()
  const nameHit = (name: unknown) => String(name ?? '').toLowerCase().includes(harnessQuery)
  const shownHarnessNames = (harnesses ?? []).filter((name: string) => !harnessQuery || nameHit(name))
  const storeSource = storeHarnesses ?? []
  const shownStore = storeSource.filter((item: any) => !harnessQuery || nameHit(typeof item === 'string' ? item : item?.name))

  const importStoreMut = useMutation({
    mutationFn: (name: string) => api.post('/harnesses/import', { name }),
    onSuccess: () => { toast({ type: 'success', message: '已导入' }); qc.invalidateQueries({ queryKey: ['harnesses'] }) },
    onError: () => toast({ type: 'error', message: '导入失败' }),
  })

  return (
    <PageShell
      archetype="detail"
      header={
        <PageHeader title="Agent 编排" description="多 Agent 工作流编排与调试" doc={{ section: 'dev', item: 1, label: '编排文档' }}>
          <PageAiAssistant page="harness" context={`Agent 编排: ${agents?.length ?? 0} 个 Agent, ${harnesses?.length ?? 0} 个编排, ${sessions?.length ?? 0} 个会话\nAgents:\n${(agents ?? []).slice(0, 10).map((a: any) => `  ${a.name ?? a.id} [${a.run_id ? '运行中' : '空闲'}]`).join('\n')}`} />
        </PageHeader>
      }
      rail={
        <div className="flex min-w-0 flex-col gap-6">
          {/* AI Insight */}
          {!isLoading && (
            <div data-onboarding-target="harness-insight" className="min-w-0">
            <AiInsightPanel
              page="harness"
              title="编排洞察"
              context={`Agent 编排: ${agents?.length ?? 0} 个 Agent (${(agents ?? []).filter((a: any) => a.run_id).length} 运行中), ${harnesses?.length ?? 0} 个编排, ${sessions?.length ?? 0} 个会话, 商店 ${storeHarnesses?.length ?? 0} 个\nAgents:\n${(agents ?? []).slice(0, 10).map((a: any) => `  ${a.name ?? a.id} [${a.runner ?? 'host'}] ${a.run_id ? '运行中' : '空闲'}`).join('\n')}\n编排:\n${(harnesses ?? []).slice(0, 10).map((h: any) => `  ${typeof h === 'string' ? h : h.name}`).join('\n')}`}
            />
            </div>
          )}

          {/* 筛选 + 新建会话 —— 右栏快速操作 */}
          <Card padding="sm">
            <div className="flex flex-col gap-3">
              <input
                data-ux="ux-harness-find"
                value={harnessFind}
                onChange={(e) => setHarnessFind(e.target.value)}
                placeholder="筛选编排名称"
                aria-label="筛选编排"
                className="h-9 w-full rounded-xs border border-line-strong bg-transparent px-2.5 text-sm"
              />
              <Button data-onboarding-target="harness-session" size="sm" variant="outline" onClick={() => setNewSessionOpen(true)}>
                <Plus size={14} /> 新建会话
              </Button>
            </div>
          </Card>
        </div>
      }
      main={
        <>
      {/* Agents + Sessions */}
      <SectionHeader title="Agent 列表" onboardingTarget="harness-agents" meta={`${agents?.length ?? 0} 个`}>
        {isLoading ? <Skeleton height={100} /> : (
          <DataTable
            columns={[
              { key: 'name', title: '名称', sortable: true, minWidth: 200, priority: 'primary', render: (r: any) => (
                <div className="flex items-center gap-2">
                  <span className="text-lg">{r.icon || '🤖'}</span>
                  <div>
                    <span className="font-medium">{r.label || r.name || r.id}</span>
                    <span className="text-xs text-muted ml-2">{r.id}</span>
                  </div>
                </div>
              )},
              { key: 'runner', title: '环境', minWidth: 100, priority: 'secondary', render: (r: any) => <Badge variant={r.runner === 'pod' ? 'accent' : 'muted'}>{r.runner === 'pod' ? 'Pod 内' : '主机'}</Badge> },
              { key: 'action', title: '', width: '120px', minWidth: 120, render: (r: any) => (
                <div className="flex items-center gap-1">
                  <Button variant="ghost" size="sm" onClick={() => runMut.mutate({ agent: r.id })}>
                    <Play size={13} /> 运行
                  </Button>
                  {r.run_id && (
                    <Button variant="ghost" size="sm" onClick={() => stopMut.mutate(r.run_id)}>
                      <Square size={14} />
                    </Button>
                  )}
                </div>
              )},
            ]}
            data={agents ?? []}
            keyFn={(r: any) => r.id || r.name}
            empty={
              <div className="flex flex-col items-center gap-2 py-8">
                <Bot size={28} className="text-muted/40" />
                <p className="text-sm text-muted">暂无 Agent</p>
              </div>
            }
          />
        )}

        {/* Sessions — collapsible section */}
        <div className="border-t border-line mt-4 pt-4">
          <div className="flex items-center justify-between mb-4">
            <button
              className="flex items-center gap-2 text-sm font-semibold rounded-xs px-2 py-1 hover:bg-surface-2 transition-colors"
              data-onboarding-target="harness-sessions"
              onClick={() => setSessionsOpen(!sessionsOpen)}
            >
              {sessionsOpen ? <ChevronDown size={16} className="text-muted" /> : <ChevronRight size={16} className="text-muted" />}
              Agent 会话
              <Badge variant="muted">{sessions?.length ?? 0} 个</Badge>
            </button>
          </div>
          {sessionsOpen && (
            sessions && sessions.length > 0 ? (
              <DataTable
                columns={[
                  { key: 'session_id', title: '会话', minWidth: 160, priority: 'secondary', render: (r: any) => <span className="font-mono text-xs max-w-[200px] truncate inline-block" title={r.session_id || r.id}>{r.session_id || r.id}</span> },
                  { key: 'mode', title: '模式', minWidth: 90, priority: 'secondary', render: (r: any) => <Badge variant="muted">{r.mode || 'agent'}</Badge> },
                  { key: 'created', title: '时间', minWidth: 140, priority: 'secondary', render: (r: any) => <span className="text-xs text-muted">{r.created_at || r.created || '-'}</span> },
                  { key: 'actions', title: '', width: '120px', minWidth: 120, render: (r: any) => (
                    <div className="flex items-center gap-1">
                      <Button variant="ghost" size="sm" onClick={() => loadSessionMut.mutate(r.session_id || r.id)}>加载</Button>
                      <Button variant="ghost" size="sm" aria-label="删除会话" onClick={() => setDeleteSessionTarget(r.session_id || r.id)}><Trash2 size={14} /></Button>
                    </div>
                  )},
                ]}
                data={sessions}
                keyFn={(r: any) => r.session_id || r.id}
                empty={
                  <div className="flex flex-col items-center gap-2 py-8">
                    <Bot size={28} className="text-muted/40" />
                    <p className="text-sm text-muted">暂无会话</p>
                  </div>
                }
              />
            ) : (
              <div className="flex flex-col items-center gap-2 py-8">
                <Bot size={28} className="text-muted/40" />
                <p className="text-sm text-muted">暂无会话</p>
              </div>
            )
          )}
        </div>
      </SectionHeader>

      {/* Harnesses */}
      <SectionHeader title="编排流程" onboardingTarget="harness-list" meta={`${shownHarnessNames.length}/${harnesses?.length ?? 0} 个`}>
        <DataTable
          columns={[
            { key: 'name', title: '名称', sortable: true, minWidth: 200, priority: 'primary', render: (r: any) => (
              <button
                className="flex items-center gap-2 font-medium text-sm text-muted hover:opacity-80 underline-offset-2 hover:underline transition-colors"
                onClick={() => setExpandedHarness(expandedHarness === r ? null : r)}
              >
                {expandedHarness === r ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                {r}
              </button>
            )},
            { key: 'status', title: '状态', minWidth: 80, priority: 'primary', mobileLabel: null, render: (r: any) => <Badge variant="muted">{(typeof r === 'string' ? undefined : r?.status) ?? '-'}</Badge> },
            { key: 'actions', title: '', width: '100px', minWidth: 100, render: (r: any) => (
              <div className="flex items-center gap-1">
                <Button variant="ghost" size="sm" onClick={() => runHarnessMut.mutate(r)}>
                  <Play size={14} /> 运行
                </Button>
              </div>
            )},
          ]}
          data={shownHarnessNames}
          keyFn={(r: any) => r}
          empty={
            <div className="flex flex-col items-center gap-2 py-8">
              <Settings size={28} className="text-muted/40" />
              <p className="text-sm text-muted">{harnessQuery ? '无匹配编排' : '暂无编排'}</p>
            </div>
          }
        />

        {/* Harness Detail */}
        {expandedHarness && (
          <div data-onboarding-target="harness-detail" className="mt-4 border-t border-line pt-4">
            <div className="flex items-center justify-between mb-2">
              <h4 className="text-title font-semibold">{expandedHarness}</h4>
              <div className="flex items-center gap-2">
                <Button variant="ghost" size="sm" onClick={() => runHarnessMut.mutate(expandedHarness)}>
                  <Play size={14} /> 运行
                </Button>
                <Button variant="ghost" size="sm" aria-label="删除编排" onClick={() => setDeleteHarnessTarget(expandedHarness)}>
                  <Trash2 size={14} />
                </Button>
              </div>
            </div>
            {harnessDetail ? (
              <>
                <h5 className="text-xs font-semibold text-muted mb-2">定义</h5>
                <HarnessTopology doc={harnessDetail} />
                <pre className="text-xs font-mono bg-[#1d1d1f] text-[#f5f5f7] rounded-md p-4 overflow-auto max-h-64">
                  {typeof harnessDetail === 'string' ? harnessDetail : JSON.stringify(harnessDetail, null, 2)}
                </pre>
              </>
            ) : (
              <Skeleton height={80} />
            )}
          </div>
        )}
      </SectionHeader>

      {/* Harness Store */}
      <SectionHeader title="编排商店" onboardingTarget="harness-store" meta={`${shownStore.length} 个`}>
        {shownStore.length > 0 ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {shownStore.map((item: any) => (
              <Card key={item.name} padding="md">
                <div className="flex flex-col gap-2">
                  <div className="flex items-center gap-2">
                    <Package size={14} className="text-muted" />
                    <span className="font-medium text-sm">{item.name}</span>
                  </div>
                  {item.description && <p className="text-xs text-muted">{item.description}</p>}
                  <Button data-onboarding-target="harness-import" size="sm" variant="secondary" onClick={() => importStoreMut.mutate(item.name)}>
                    <Plus size={14} /> 导入
                  </Button>
                </div>
              </Card>
            ))}
          </div>
        ) : (
          <div className="flex flex-col items-center gap-2 py-8">
            <Package size={28} className="text-muted/40" />
            <p className="text-sm text-muted">{storeSource.length ? '无匹配编排' : '暂无可用编排'}</p>
          </div>
        )}
      </SectionHeader>

      {/* Delete session confirm */}
      <ConfirmDialog
        open={!!deleteSessionTarget}
        onClose={() => setDeleteSessionTarget(null)}
        onConfirm={() => deleteSessionTarget && deleteSessionMut.mutate(deleteSessionTarget)}
        loading={deleteSessionMut.isPending}
        title="删除 Agent 会话"
        description="会话历史将永久丢失，该操作不可撤销。"
      />

      {/* Delete harness confirm */}
      <ConfirmDialog
        open={!!deleteHarnessTarget}
        onClose={() => setDeleteHarnessTarget(null)}
        onConfirm={() => deleteHarnessTarget && deleteHarnessMut.mutate(deleteHarnessTarget)}
        loading={deleteHarnessMut.isPending}
        title={`删除编排 ${deleteHarnessTarget ?? ''}`}
        description="编排定义将被永久删除，该操作不可撤销。"
      />

      {/* New Session Dialog */}
      <Dialog open={newSessionOpen} onClose={() => setNewSessionOpen(false)} title="新建会话">
        <div className="space-y-4">
          <Select
            label="模式"
            value={sessionMode}
            onChange={setSessionMode}
            options={[
              { value: 'agent', label: 'Agent' },
              { value: 'harness', label: 'Harness' },
            ]}
          />
          <div className="flex items-center justify-end gap-2">
            <Button variant="ghost" onClick={() => setNewSessionOpen(false)}>取消</Button>
            <Button onClick={() => newSessionMut.mutate(sessionMode)}>确认</Button>
          </div>
        </div>
      </Dialog>
        </>
      }
    />
  )
}
