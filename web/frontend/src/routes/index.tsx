import { useState, useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from 'react-router'
import { Cpu, HardDrive, MemoryStick, Server, Box, Users, Plus, Bot, Swords, Shield, Settings, Plug, Workflow, FolderOpen, ChevronRight, Thermometer, Zap, Monitor } from 'lucide-react'
import { cn } from '@/lib/cn'
import { StatusBanner } from '@/components/ui/StatusBanner'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import { MetricCard } from '@/components/domain/MetricCard'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { SkeletonCard } from '@/components/ui/Skeleton'
import { DataTable, type Column } from '@/components/ui/DataTable'
import { Dialog } from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import { Progress } from '@/components/ui/Progress'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiFormHelper } from '@/components/domain/AiFormHelper'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { NodeTag } from '@/components/domain/NodeTag'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'
import { useToastStore } from '@/stores/toast'
import { formatBytes, podStatusLabel } from '@/lib/format'
import { fleetCards } from '@/lib/fleetMachines'
import { consoleStatIcons, type MarkIcon } from '@/lib/hostCharts'

interface GpuInfo {
  index: number
  hostId?: string
  hostName?: string
  name: string
  util: number
  mem_used: number | null
  mem_total: number | null
  unified?: boolean
  temp: number
  power: number
  power_limit: number
  groups: string[]
}

interface PodRow {
  name: string
  type: string
  gpus: number[]
  status: string
  my_role: string | null
  /** role to show (admins' implicit ownership is not displayed) */
  my_role_for_display?: string | null
  cpu: string | number | null
  mem: string | number | null
  node?: string
  pinned?: boolean
}

interface DashboardData {
  pods: { total: number; running: number; stopped: number; failed: number }
  metrics: {
    cpu: number; mem: number; gpu: number; disk: number; diskMount: string
    cores?: number | null
    memUsed?: number | null; memTotal?: number | null
    memUsedH?: string | null; memTotalH?: string | null
    diskUsed?: number | null; diskTotal?: number | null
    diskUsedH?: string | null; diskTotalH?: string | null
  }
  k3s: { nodeCount: number; version: string } | null
  groupsCount: number
  agents: { total: number; running: number }
  mcp: { total: number; enabled: number }
  llm: { total: number }
  auditToday: number
  threat: { attacks: number; banned: number }
  gpuList: GpuInfo[]
  podList: PodRow[]
}

/** 概览 Pod 表初始展示条数(纯前端 slice,展开全部后才看全量) */
const POD_PREVIEW = 30

function statIcon(name: MarkIcon) {
  if (name === 'cpu') return <Cpu size={15} />
  if (name === 'memory') return <MemoryStick size={15} />
  return <HardDrive size={15} />
}

/** 拼出 `used/total` 上下文: 优先字节数换算 GiB/TiB, 缺数字退回 *_h 人串 */
function memCtx(m: DashboardData['metrics']): string {
  const { memUsed, memTotal, memUsedH, memTotalH } = m
  if (memUsed != null && memTotal != null && memTotal > 0) return ` · ${Math.round(memUsed / 2 ** 30)}/${Math.round(memTotal / 2 ** 30)}Gi`
  if (memUsedH && memTotalH) return ` · ${memUsedH}/${memTotalH}`
  return ''
}
function diskCtx(m: DashboardData['metrics']): string {
  const { diskUsed, diskTotal, diskUsedH, diskTotalH } = m
  if (diskUsed != null && diskTotal != null && diskTotal > 0) return ` (${(diskUsed / 2 ** 40).toFixed(1)}/${(diskTotal / 2 ** 40).toFixed(1)}T)`
  if (diskUsedH && diskTotalH) return ` (${diskUsedH}/${diskTotalH})`
  return ''
}

export default function Dashboard() {
  const statMarks = consoleStatIcons()
  const toast = useToastStore((s) => s.add)
  const { hasPerm } = useAuth()
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [joinTarget, setJoinTarget] = useState<string | null>(null)
  const [joinReason, setJoinReason] = useState('')
  const [podsExpanded, setPodsExpanded] = useState(false)

  const { data, isLoading, error, refetch } = useQuery<DashboardData>({
    queryKey: ['dashboard'],
    queryFn: async () => {
      const [pods, host, fleet, agents, mcp, llm, audit, threat] = await Promise.all([
          api.get<{ pods: any[]; total: number }>('/pods?per_page=200'),
          api.get<any>('/infra/host').catch(() => null),
          api.get<any>('/infra/fleet').catch(() => null),
          api.get<any>('/agents').then(d => ({ total: (d.agents ?? d)?.length ?? 0, running: (d.agents ?? d)?.filter((a: any) => a.run_id)?.length ?? 0 })).catch(() => ({ total: 0, running: 0 })),
          hasPerm('dev.mcp')
            ? api.get<any>('/mcp').then(d => { const s = d.servers ?? d; return { total: s?.length ?? 0, enabled: s?.filter((x: any) => x.enabled !== false)?.length ?? 0 } }).catch(() => ({ total: 0, enabled: 0 }))
            : Promise.resolve({ total: 0, enabled: 0 }),
          api.get<any>('/llm/providers').then(d => ({ total: (d.providers ?? d)?.length ?? 0 })).catch(() => ({ total: 0 })),
          hasPerm('ops.audit')
            ? api.get<any>('/audit?per_page=1&since=' + new Date(new Date().setHours(0, 0, 0, 0)).toISOString()).then(d => ({ total: d.total ?? 0 })).catch(() => ({ total: 0 }))
            : Promise.resolve({ total: 0 }),
          api.get<any>('/threat-map?window=1d').then(d => ({ attacks: d?.stats?.total_attacks ?? d?.attacks?.length ?? 0, banned: d?.stats?.total_banned ?? 0 })).catch(() => ({ attacks: 0, banned: 0 })),
        ])
        const h = host as any
        const disks: any[] = Array.isArray(h?.disk) ? h.disk : []
        let peakPct = 0
        let peakMount = ''
        let peakDisk: any = null
        for (const disk of disks) {
          const pct = disk?.used_pct ?? 0
          if (pct >= peakPct) {
            peakPct = pct
            peakMount = disk?.mount ?? ''
            peakDisk = disk
          }
        }
        const podList: PodRow[] = (pods.pods ?? []).map((p: any) => ({
          name: p.name,
          type: p.type ?? '',
          gpus: p.gpus ?? [],
          status: p.status,
          my_role: p.my_role ?? null,
          my_role_for_display: p.my_role_for_display ?? p.my_role ?? null,
          cpu: p.cpu ?? null,
          mem: p.mem ?? null,
          node: p.node_actual ?? p.node_effective ?? p.node,
          pinned: p.pinned,
        }))
        return {
          pods: {
            total: pods.total,
            running: pods.pods?.filter((p: any) => p.status === 'Running').length || 0,
            stopped: pods.pods?.filter((p: any) => p.status === 'Stopped').length || 0,
            failed: pods.pods?.filter((p: any) => p.status === 'Failed').length || 0,
          },
          metrics: {
            cpu: h?.load?.load1 ?? 0,
            mem: h?.mem?.used_pct ?? 0,
            gpu: fleetCards(fleet?.hosts ?? []).filter((card) => !card.empty).length,
            disk: peakPct,
            diskMount: peakMount,
            cores: h?.load?.cores ?? null,
            memUsed: h?.mem?.used ?? null,
            memTotal: h?.mem?.total ?? null,
            memUsedH: h?.mem?.used_h ?? null,
            memTotalH: h?.mem?.total_h ?? null,
            diskUsed: peakDisk?.used ?? null,
            diskTotal: peakDisk?.total ?? null,
            diskUsedH: peakDisk?.used_h ?? null,
            diskTotalH: peakDisk?.total_h ?? null,
          },
          k3s: h?.k3s ? { nodeCount: h.k3s.count ?? (Array.isArray(h.k3s.nodes) ? h.k3s.nodes.length : 0), version: h.k3s.nodes?.[0]?.version ?? '' } : null,
          groupsCount: h?.groups_count?.count ?? 0,
          agents,
          mcp,
          llm,
          auditToday: audit.total,
          threat,
          gpuList: fleetCards(fleet?.hosts ?? []).filter((card) => !card.empty).map((card) => ({
            index: card.index ?? 0,
            hostId: card.hostId,
            hostName: card.hostName,
            name: card.name,
            util: card.util ?? 0,
            mem_used: card.memUsedMiB,
            mem_total: card.memTotalMiB,
            unified: card.unified,
            temp: card.temp ?? 0,
            power: card.power ?? 0,
            power_limit: card.powerLimit ?? 0,
            groups: [],
          })),
          podList,
        }
    },
    staleTime: 10_000,
  })

  const d = data
  const hasAlert = (d?.pods.failed ?? 0) > 0 || (d?.metrics.disk ?? 0) > 90
  const listedPods = d?.podList ?? []

  // Join pod handler
  const handleJoin = (name: string) => {
    setJoinTarget(name)
    setJoinReason('')
  }
  const podCols = useMemo(() => buildPodColumns(handleJoin), [handleJoin])

  const submitJoin = async () => {
    if (!joinTarget) return
    try {
      await api.post(`/pods/${joinTarget}/join`, { reason: joinReason })
      toast({ type: 'success', message: '已申请加入 ' + joinTarget })
      setJoinTarget(null)
      qc.invalidateQueries({ queryKey: ['dashboard'] })
    } catch (e: any) {
      toast({ type: 'error', message: e.message || '申请失败' })
    }
  }

  const aiContext = d
    ? `集群概览:\n` +
      `Pod: 总 ${d.pods.total}, 运行 ${d.pods.running}, 停止 ${d.pods.stopped}, 失败 ${d.pods.failed}\n` +
      `资源: CPU负载 ${d.metrics.cpu.toFixed(1)}, 内存 ${d.metrics.mem.toFixed(1)}%, 磁盘 ${d.metrics.disk.toFixed(1)}%, GPU ${d.metrics.gpu} 块\n` +
      `K3s: ${d.k3s ? `${d.k3s.nodeCount} 节点, ${d.k3s.version}` : '未检测'}\n` +
      `Agent: ${d.agents.total} 个 (${d.agents.running} 运行中), LLM: ${d.llm.total} 个\n` +
      (hasPerm('dev.mcp') ? `MCP: ${d.mcp.total} (${d.mcp.enabled} 启用)\n` : '') +
      (hasPerm('ops.audit') ? `今日审计: ${d.auditToday} 条, ` : '') +
      `威胁: ${d.threat.attacks} 次攻击, ${d.threat.banned} 个封禁\n` +
      (d.gpuList.length > 0 ? `GPU 详情:\n${d.gpuList.map(g => `  GPU ${g.index}: ${g.name}, 利用率 ${g.util}%, 显存 ${g.mem_used}/${g.mem_total}GB, ${g.temp}°C`).join('\n')}\n` : '') +
      (d.podList.length > 0 ? `Pod 列表:\n${d.podList.slice(0, 20).map(p => `  ${p.name} [${p.status}] CPU:${p.cpu} Mem:${p.mem} GPU:${p.gpus.join(',')}`).join('\n')}` : '')
    : ''

  return (
    <>
      <PageShell
        archetype="hub-left"
        header={(
          <>
            <PageHeader title="概览" description="集群运行状态" doc={{ section: 'quickstart', item: 0, label: '总览文档' }}>
              <PageAiAssistant page="dashboard" context={aiContext} />
            </PageHeader>
            {(error || (hasAlert && !isLoading)) && (
              <div className="mb-6 flex flex-col gap-4">
                {/* Error banner */}
                {error && (
                  <StatusBanner
                    onboardingTarget="dashboard-error"
                    actions={<Button variant="secondary" size="sm" onClick={() => refetch()}>重试</Button>}
                  >
                    概览数据加载失败：{(error as any)?.message || '网络异常'}
                  </StatusBanner>
                )}
                {/* Alert bar */}
                {hasAlert && !isLoading && (
                  <StatusBanner
                    onboardingTarget="dashboard-alert"
                    actions={(
                      <Link to="/pods?status=Failed" className="text-xs hover:underline inline-flex items-center gap-1">
                        查看详情 <ChevronRight size={12} />
                      </Link>
                    )}
                  >
                    {(d?.pods.failed ?? 0) > 0 && <span>{d!.pods.failed} 个 Pod 失败</span>}
                    {(d?.metrics.disk ?? 0) > 90 && <span>磁盘使用 {Math.round(d!.metrics.disk)}%</span>}
                  </StatusBanner>
                )}
              </div>
            )}
          </>
        )}
        rail={(
          <>
            {/* 概览数字 —— rail 2 列小格 */}
            <div data-onboarding-target="dashboard-stats" className="glass-card @container p-3">
              {isLoading ? (
                <div className="grid grid-cols-2 gap-x-4 gap-y-3 @sm:grid-cols-3 @2xl:grid-cols-5">
                  {Array.from({ length: 5 }).map((_, i) => <SkeletonCard key={i} />)}
                </div>
              ) : (
                <div className="grid grid-cols-2 gap-x-4 gap-y-3 @sm:grid-cols-3 @2xl:grid-cols-5">
                  <MetricCard icon={<Box size={15} />} label="运行 Pod" value={d?.pods.running ?? 0} suffix={`/ ${d?.pods.total ?? 0}`} percent={d?.pods.total ? (d.pods.running / d.pods.total) * 100 : undefined} />
                  <MetricCard icon={statIcon(statMarks.cpu.icon)} label={statMarks.cpu.label} value={(d?.metrics.cpu ?? 0).toFixed(2)} suffix={d?.metrics.cores ? `/ ${d.metrics.cores}核` : undefined} percent={d?.metrics.cores ? ((d?.metrics.cpu ?? 0) / d.metrics.cores) * 100 : undefined} />
                  <MetricCard icon={statIcon(statMarks.memory.icon)} label={statMarks.memory.label} value={Math.round(d?.metrics.mem ?? 0)} suffix={`%${d ? memCtx(d.metrics) : ''}`} percent={d?.metrics.mem} />
                  <MetricCard icon={statIcon(statMarks.disk.icon)} label={d?.metrics.diskMount ? `磁盘峰值 ${d.metrics.diskMount}` : statMarks.disk.label} value={Math.round(d?.metrics.disk ?? 0)} suffix={`%${d ? diskCtx(d.metrics) : ''}`} percent={d?.metrics.disk} />
                  <MetricCard icon={<Monitor size={15} />} label="加速器" value={d?.metrics.gpu ?? 0} suffix="块" percent={d?.gpuList?.length ? d.gpuList.reduce((s: number, g: any) => s + (g.util ?? 0), 0) / d.gpuList.length : undefined} />
                </div>
              )}
            </div>
            {/* 模块健康 —— 竖排 */}
            <div data-onboarding-target="dashboard-modules" className="glass-card p-3">
              <p className="text-sm font-medium mb-2">模块</p>
              <div className="flex flex-col">
                <ModuleChip
                  icon={<Server size={16} className="text-muted" />}
                  label="基础设施"
                  detail={d?.k3s?.nodeCount ? `${d.k3s.nodeCount} 节点` : '—'}
                  ok
                  to="/infra"
                />
                <ModuleChip
                  icon={<Workflow size={16} className="text-muted" />}
                  label="开发"
                  detail={hasPerm('dev.mcp')
                    ? `${d?.agents.total ?? 0} Agent · ${d?.mcp.enabled ?? 0} MCP`
                    : `${d?.agents.total ?? 0} Agent`}
                  ok={(d?.agents.total ?? 0) > 0}
                  to="/dev"
                />
                {hasPerm('ops.audit') && (
                  <ModuleChip
                    icon={<Shield size={16} className="text-muted" />}
                    label="运维"
                    detail={`今日 ${d?.auditToday ?? 0} 事件`}
                    ok
                    to="/ops"
                  />
                )}
                <ModuleChip
                  icon={<Swords size={16} className="text-muted" />}
                  label="攻防"
                  detail={`${d?.threat.attacks ?? 0} 攻击 · ${d?.threat.banned ?? 0} 封禁`}
                  ok={(d?.threat.attacks ?? 0) === 0}
                  to="/threat-map"
                />
              </div>
            </div>
            {/* 集群键值 —— font-mono 紧凑对 */}
            <div data-onboarding-target="dashboard-cluster" className="glass-card p-3">
              <p className="text-sm font-medium mb-2">集群</p>
              <dl className="flex flex-col gap-1.5">
                <RailRow label="已停止" value={<span className="tnum text-muted">{d?.pods.stopped ?? 0}</span>} />
                {(d?.pods.failed ?? 0) > 0 && (
                  <RailRow label="失败" value={<Badge variant="bad" dot>{d?.pods.failed}</Badge>} />
                )}
                <RailRow label="分组" value={
                  <span className="tnum text-ink-2 flex items-center gap-1.5">
                    <Users size={13} className="text-muted" />{d?.groupsCount ?? 0}
                  </span>
                } />
                <RailRow label="K3s 节点" value={<span className="tnum text-ink-2">{d?.k3s?.nodeCount ?? '—'}</span>} />
                <RailRow label="K3s 版本" value={
                  d?.k3s?.version
                    ? <span className="font-mono text-xs text-ink-2">{d.k3s.version}</span>
                    : <span className="text-muted text-xs">不可用</span>
                } />
              </dl>
            </div>
            {/* 快捷操作 —— 单行竖排 */}
            <div data-onboarding-target="dashboard-quick" className="grid grid-cols-1 gap-2">
              <QuickAction icon={<Plus size={16} />} label="创建 Pod" desc="新建容器开发环境" to="/pods" />
              <QuickAction icon={<Bot size={16} />} label="AI 对话" desc="与助手交互" to="/dev/harness" />
              <QuickAction icon={<Swords size={16} />} label="查看攻防" desc="实时威胁态势" to="/threat-map" />
            </div>
          </>
        )}
        main={(
          <>
            {/* AI Insight Panel */}
            {!isLoading && d && (
              <div data-onboarding-target="dashboard-insight">
                <AiInsightPanel
                  page="dashboard"
                  context={aiContext}
                  title="集群概览洞察"
                />
              </div>
            )}

            {/* GPU overview — one compact row per card; detail lives on /infra/gpu */}
            {(d?.gpuList?.length ?? 0) > 0 && (
              <SectionHeader title="加速器" meta={`${d!.gpuList.length} 块 · 全部机器`} onboardingTarget="dashboard-gpu">
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  {d!.gpuList.map(g => {
                    const memPct = g.mem_total != null && g.mem_total > 0 && g.mem_used != null ? (g.mem_used / g.mem_total) * 100 : 0
                    const utilColor = g.util > 85 ? 'bad' : g.util >= 50 ? 'warn' : 'default'
                    const memColor = memPct > 90 ? 'bad' : memPct > 70 ? 'warn' : 'accent'
                    return (
                      <Link data-ux="ux-dash-gpu-open" key={`${g.hostName}-${g.index}`} to={g.hostId ? `/infra/gpu?host=${encodeURIComponent(g.hostId)}` : '/infra/gpu'} className="block p-3 rounded-md border border-line bg-surface-2 hover:bg-surface-3 transition-colors space-y-2">
                        <div className="flex items-center justify-between">
                          <span className="text-title font-semibold">{g.hostName || '本机'} #{g.index} {g.name}</span>
                          <Badge variant={utilColor} dot>{g.util}%</Badge>
                        </div>
                        <span className="flex items-center gap-2 text-xs">
                          <Thermometer size={14} className="text-muted" />
                          <span className={cn('tnum font-mono', g.temp > 88 ? 'text-bad' : g.temp > 80 ? 'text-warn' : undefined)}>{g.temp}°C</span>
                          {g.power != null && (
                            <>
                              <Zap size={14} className="text-muted" />
                              <span className="tnum font-mono">{Math.round(g.power)}W/{g.power_limit}W</span>
                            </>
                          )}
                        </span>
                        <div className="space-y-1">
                          <div className="flex items-center justify-between text-xs">
                            <span className="text-muted">显存</span>
                            <span className="font-medium tnum">{g.mem_total == null ? (g.unified ? '统一内存' : '未上报') : `${formatBytes((g.mem_used ?? 0) * 1024 * 1024)} / ${formatBytes(g.mem_total * 1024 * 1024)}`}</span>
                          </div>
                          <Progress value={memPct} size="sm" color={memColor} />
                        </div>
                      </Link>
                    )
                  })}
                </div>
                <Link to="/infra/gpu" className="mt-4 flex items-center justify-center gap-1 text-xs font-medium text-accent-link hover:underline">
                  查看每卡利用率、显存、温度与按 Pod 归属 <ChevronRight size={13} />
                </Link>
              </SectionHeader>
            )}

            {/* Pod list */}
            {(d?.podList?.length ?? 0) > 0 && (
              <SectionHeader
                title="Pod 列表"
                meta={`${podsExpanded ? listedPods.length : Math.min(POD_PREVIEW, listedPods.length)} / ${listedPods.length} 个`}
                onboardingTarget="dashboard-pods"
                actions={listedPods.length > POD_PREVIEW && !podsExpanded && (
                  <Button variant="secondary" size="sm" onClick={() => setPodsExpanded(true)}>展开全部 {listedPods.length} 个</Button>
                )}
              >
                <DataTable
                  columns={podCols}
                  data={podsExpanded ? listedPods : listedPods.slice(0, POD_PREVIEW)}
                  keyFn={(r) => r.name}
                  onRowClick={(r) => navigate(`/pods/${r.name}`)}
                  empty={<span className="text-sm text-muted">暂无 Pod</span>}
                  mobileBreakpoint={560}
                />
              </SectionHeader>
            )}
          </>
        )}
      />

      {/* Join pod dialog */}
      <Dialog
        open={!!joinTarget}
        onClose={() => setJoinTarget(null)}
        title={`申请加入 ${joinTarget}`}
      >
        <div className="space-y-4">
          <Input
            label="理由"
            placeholder="简要说明加入理由"
            value={joinReason}
            onChange={(e) => setJoinReason((e.target as HTMLInputElement).value)}
          />
          <div className="mt-1"><AiFormHelper type="general" partial={joinReason} context={`申请加入 Pod ${joinTarget} 的理由`} onApply={(v) => setJoinReason(v)} /></div>
          <div className="flex justify-end gap-2">
            <Button variant="secondary" size="sm" onClick={() => setJoinTarget(null)}>取消</Button>
            <Button variant="primary" size="sm" onClick={submitJoin}>提交</Button>
          </div>
        </div>
      </Dialog>
    </>
  )
}

/** Module health chip — clickable link to module summary page */
function ModuleChip({ icon, label, detail, ok, to }: { icon: React.ReactNode; label: string; detail: string; ok: boolean; to: string }) {
  return (
    <Link
      data-onboarding-target={`goto-${to}`}
      to={to}
      className="flex items-center gap-3 p-3 rounded-md hover:bg-surface-2 active:bg-surface-3 transition-colors group"
    >
      <div className="flex-shrink-0">{icon}</div>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium">{label}</span>
          <span className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${ok ? 'bg-muted' : 'bg-warn'}`} />
        </div>
        <p className="text-xs text-muted truncate">{detail}</p>
      </div>
      <ChevronRight size={14} className="opacity-50 group-hover:opacity-100 transition-opacity flex-shrink-0 text-muted" />
    </Link>
  )
}

/** Quick action card */
function QuickAction({ icon, label, desc, to }: { icon: React.ReactNode; label: string; desc: string; to: string }) {
  return (
    <Link
      data-onboarding-target={`goto-${to}`}
      to={to}
      className="glass-card p-3 flex items-center gap-3 hover:bg-surface-2 active:bg-surface-3 transition-colors group"
    >
      <div className="w-8 h-8 rounded-md bg-surface-2 flex items-center justify-center text-muted flex-shrink-0">
        {icon}
      </div>
      <div className="min-w-0">
        <span className="text-title font-semibold group-hover:text-ink transition-colors">{label}</span>
        <p className="text-xs text-muted">{desc}</p>
      </div>
      <ChevronRight size={14} className="ml-auto opacity-50 group-hover:opacity-100 transition-opacity flex-shrink-0 text-muted" />
    </Link>
  )
}

function RailRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 min-w-0">
      <dt className="text-meta text-muted shrink-0">{label}</dt>
      <dd className="text-sm font-mono tnum min-w-0 truncate">{value}</dd>
    </div>
  )
}

/** Pod table columns (join handler passed in — no window hack) */
function buildPodColumns(onJoin: (name: string) => void): Column<PodRow>[] {
  return [
  {
    key: 'name',
    title: 'Pod 名',
    sortable: true,
    minWidth: 180,
    priority: 'primary',
    render: (r: PodRow) => <span className="font-medium font-mono text-xs tnum">{r.name}</span>,
  },
  {
    key: 'type',
    title: '类型',
    width: '80px',
    minWidth: 80,
    hideBelow: 'xl',
    priority: 'secondary',
    render: (r: PodRow) => r.type ? <Badge variant="default">{r.type}</Badge> : <span className="text-muted">—</span>,
  },
  {
    key: 'node',
    title: '节点',
    width: '80px',
    minWidth: 80,
    priority: 'primary',
    render: (r: PodRow) => <NodeTag node={r.node} pinned={r.pinned} />,
  },
  {
    key: 'gpus',
    title: 'GPU',
    width: '80px',
    minWidth: 80,
    priority: 'primary',
    render: (r: PodRow) => r.gpus.length > 0 ? <span className="tnum">{r.gpus.join(', ')}</span> : <span className="text-muted">—</span>,
  },
  {
    key: 'status',
    title: '状态',
    sortable: true,
    width: '100px',
    minWidth: 100,
    priority: 'primary',
    mobileLabel: null,
    render: (r: PodRow) => {
      const v = r.status === 'Running' ? 'ok' : r.status === 'Failed' || r.status === 'Error' || r.status === 'CrashLoopBackOff' ? 'bad' : 'warn'
      return <Badge variant={v} dot>{podStatusLabel(r.status)}</Badge>
    },
  },
  {
    key: 'my_role',
    title: '角色',
    width: '90px',
    minWidth: 90,
    hideBelow: 'lg',
    priority: 'secondary',
    render: (r: PodRow) => {
      const role = r.my_role_for_display ?? r.my_role
      if (role === 'owner') return <Badge variant="ok">Owner</Badge>
      if (role === 'member') return <Badge variant="default">Member</Badge>
      if (role === 'super' || role === 'admin') return <Badge variant="default">Admin</Badge>
      return <span className="text-muted text-xs">—</span>
    },
  },
  {
    key: 'cpu',
    title: '资源',
    width: '100px',
    minWidth: 100,
    priority: 'primary',
    render: (r: PodRow) => <span className="font-mono tnum text-xs">{r.cpu ?? '—'} / {r.mem ?? '—'}</span>,
  },
  {
    key: 'action',
    title: '',
    width: '80px',
    minWidth: 80,
    render: (r: PodRow) => {
      if (r.my_role_for_display ?? r.my_role) return <Link to={`/pods/${r.name}`} className="text-xs text-accent-link hover:underline">详情</Link>
      return (
        <Button
          variant="ghost"
          size="sm"
          onClick={(e) => { e.stopPropagation(); onJoin(r.name) }}
        >
          申请加入
        </Button>
      )
    },
  },
  ]
}
