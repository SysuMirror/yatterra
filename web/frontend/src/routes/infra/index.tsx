import { Link } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { Server, MemoryStick, Monitor, Database, Globe, ChevronRight, Activity, HardDriveDownload, Thermometer, Cpu as CpuIcon } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { MetricCard } from '@/components/domain/MetricCard'
import { Badge } from '@/components/ui/Badge'
import { Progress } from '@/components/ui/Progress'
import { SkeletonCard } from '@/components/ui/Skeleton'
import { api } from '@/api/client'
import InfraNav from '@/components/infra/InfraNav'
import { archLabel, fleetCards } from '@/lib/fleetMachines'

export default function InfraOverview() {
  const { data: host, isLoading } = useQuery<any>({
    queryKey: ['infra-host'],
    queryFn: () => api.get('/infra/host'),
    staleTime: 10_000,
  })

  const { data: storage } = useQuery<any>({
    queryKey: ['infra-storage'],
    queryFn: () => api.get('/infra/storage').catch(() => null),
    staleTime: 30_000,
  })

  const { data: databases } = useQuery<any>({
    queryKey: ['infra-databases'],
    queryFn: () => api.get('/infra/databases').catch(() => null),
    staleTime: 30_000,
  })

  const { data: clickhouse } = useQuery<any>({
    queryKey: ['infra-clickhouse'],
    queryFn: () => api.get('/infra/clickhouse').catch(() => null),
    staleTime: 30_000,
  })

  const { data: kafka } = useQuery<any>({
    queryKey: ['infra-kafka'],
    queryFn: () => api.get('/infra/kafka').catch(() => null),
    staleTime: 30_000,
  })

  const { data: proxy } = useQuery<any>({
    queryKey: ['infra-proxy'],
    queryFn: () => api.get('/infra/proxy').catch(() => null),
    staleTime: 30_000,
  })

  const { data: usage } = useQuery<any>({
    queryKey: ['infra-usage'],
    queryFn: () => api.get('/infra/usage').catch(() => null),
    staleTime: 10_000,
  })

  const { data: fleet } = useQuery<any>({
    queryKey: ['infra-fleet'],
    queryFn: () => api.get('/infra/fleet'),
    refetchInterval: 30_000,
  })
  const machineCards = fleetCards(fleet?.hosts ?? [])
  const disks: any[] = Array.isArray(host?.disk) ? host.disk : []
  const shownDisks = disks
  const storageOk = !!storage?.status?.ready
  const databasesOk = !!(databases?.status?.mysql?.ready && databases?.status?.redis?.ready && clickhouse?.status?.ready && kafka?.status?.ready)
  const proxyOk = !!proxy?.container_running
  const diskSummary = disks.map((d) => d.error ? `${d.mount} 不可用` : `${d.mount} ${(d.used_pct ?? 0).toFixed(1)}%`).join('，')
  const proxyMappings = proxy?.mappings ?? proxy?.items ?? []
  const accelCards = machineCards.filter((card) => !card.empty)
  const utilKnown = accelCards.filter((card) => card.util != null)
  const fleetAvgUtil = utilKnown.length ? Math.round(utilKnown.reduce((sum, card) => sum + (card.util ?? 0), 0) / utilKnown.length) : 0

  // live cgroup usage (actual, not reserved) — top groups by memory
  const liveTop = (usage?.groups ?? [])
    .slice(0, 5)
    .map((g: any) => `${g.name} CPU ${g.cpu_cores}核/内存 ${g.mem_gi}Gi`)
    .join(', ')
  const liveCtx = usage
    ? `, 实时占用: CPU ${usage.used_cores}/${usage.cores}核, 内存 ${usage.used_mem_gi}/${usage.mem_total_gi}Gi` +
      (liveTop ? `（${liveTop}）` : '')
    : ''

  const hosts = (fleet?.hosts ?? [])

  // ── 集群口径: fleet 全机器 + k3s 就绪态 ──
  const k3sNodes: any[] = host?.k3s?.nodes ?? []
  const k3sReady = k3sNodes.filter((n: any) => n.ready === 'True').length
  const totalCores = hosts.reduce((s: number, h: any) => s + (h.data?.cpu?.count ?? 0), 0)
  const totalMemUsed = hosts.reduce((s: number, h: any) => s + (h.data?.memory?.used_bytes ?? 0), 0)
  const totalMem = hosts.reduce((s: number, h: any) => s + (h.data?.memory?.total_bytes ?? 0), 0)
  const fleetMemPct = totalMem ? Math.round((totalMemUsed / totalMem) * 100) : 0
  const offlineOrStale = hosts.filter((h: any) => h.status !== 'online' || h.stale).length
  // 机器名↔k3s 节点名对齐(gpu4090↔wz8 用本机 nodename; spark↔spark-b973 前缀)
  const k3sNodeFor = (h: any) => {
    const k3sName = h.id === 'local' ? String(host?.hostname ?? '').toLowerCase() : String(h.name || h.id || '').toLowerCase()
    return k3sNodes.find((n: any) => {
      const k = String(n.name ?? '').toLowerCase()
      return k === k3sName || k.startsWith(k3sName) || k3sName.startsWith(k)
    }) ?? null
  }
  // 加速器按机器分组(每行: 机器 · 块数 · 平均利用率 · 峰值温度)
  const accGroups = new Map<string, { host: any; cards: typeof accelCards }>()
  accelCards.forEach((card) => {
    const key = String(card.hostId)
    const g = accGroups.get(key) ?? { host: hosts.find((h: any) => String(h.id) === key), cards: [] as typeof accelCards }
    g.cards.push(card)
    accGroups.set(key, g)
  })
  const accRows = [...accGroups.values()].map((g) => ({
    host: g.host,
    name: g.host?.name || g.host?.id || '未知机器',
    count: g.cards.length,
    model: g.cards[0]?.name ?? '',
    avgUtil: g.cards.filter((c) => c.util != null).length
      ? Math.round(g.cards.reduce((s, c) => s + (c.util ?? 0), 0) / g.cards.filter((c) => c.util != null).length)
      : null,
    maxTemp: g.cards.reduce((m, c) => Math.max(m, c.temp ?? 0), 0) || null,
  }))

  return (
    <>
      <InfraNav />
      <PageShell
        archetype="hub-right"
        header={
          <PageHeader title="基础设施" description="集群节点、机器与加速器健康总览" doc={{ section: 'infra', item: 0, label: '基础设施文档' }}>
            <PageAiAssistant page="infra" context={host ? `基础设施概览: 主机 ${host.hostname ?? '?'}, CPU ${host.cpu?.cores ?? '?'}核, 内存 ${(host.mem?.used_pct ?? 0).toFixed(1)}%, 磁盘 ${diskSummary || '无'}, GPU ${host.nvidia?.count ?? 0}块, K3s ${host.k3s?.count ?? 0}节点, 存储桶 ${storage?.buckets?.length ?? 0}个, 代理映射 ${proxyMappings.length}条${liveCtx}` : '暂无基础设施数据'} />
          </PageHeader>
        }
        rail={
          <>
            {/* AI Insight */}
            {!isLoading && host && (
              <div data-onboarding-target="infra-insight">
                <AiInsightPanel
                  page="infra"
                  title="基础设施洞察"
                  context={`基础设施概览: 主机 ${host.hostname ?? '?'}, CPU ${host.cpu?.cores ?? '?'}核, 内存 ${(host.mem?.used_pct ?? 0).toFixed(1)}%, 磁盘 ${diskSummary || '无'}, GPU ${host.nvidia?.count ?? 0}块, K3s ${host.k3s?.count ?? 0}节点, 存储桶 ${storage?.buckets?.length ?? 0}个, 代理映射 ${proxyMappings.length}条, FRP ${host.frpc?.running ?? 0}/${host.frpc?.total ?? 0}${liveCtx}`}
                />
              </div>
            )}

            {/* 服务状态摘要 */}
            <div className="glass-card p-3">
              <p className="text-sm font-medium mb-2">服务状态</p>
              <div className="flex flex-col gap-1.5">
                <RailStatusRow to="/infra/host" label="本机" ok={!!host} value={`${k3sReady}/${k3sNodes.length} 节点就绪`} />
                <RailStatusRow to="/infra/storage" label="存储" ok={storageOk} value={`${storage?.buckets?.length ?? 0} 桶`} />
                <RailStatusRow to="/infra/databases" label="数据库" ok={databasesOk} value={`${(databases?.creds?.length ?? 0) + (clickhouse?.creds?.length ?? 0) + (kafka?.creds?.length ?? 0)} 凭证`} />
                <RailStatusRow to="/infra/proxy" label="子域名" ok={proxyOk} value={`${proxyMappings.length} 映射`} />
              </div>
            </div>

            {/* Quick actions */}
            {(!storageOk || !databasesOk || !proxyOk) && (
              <section data-onboarding-target="infra-quick" className="glass-card p-3 flex flex-col gap-1.5">
                <p className="text-sm font-medium mb-2">快捷操作</p>
                {!storageOk && <RailQuickLink icon={<HardDriveDownload size={14} />} label="初始化存储" to="/infra/storage" />}
                {!databasesOk && <RailQuickLink icon={<Database size={14} />} label="初始化数据库" to="/infra/databases" />}
                {!proxyOk && <RailQuickLink icon={<Globe size={14} />} label="添加反代映射" to="/infra/proxy" />}
              </section>
            )}

            {/* 集群总量与健康 —— fleet 全机器口径 */}
            <section data-onboarding-target="infra-stats" data-ux="ux-infra-local-fold" className="glass-card @container p-3">
              <p className="text-sm font-medium mb-2">集群</p>
              <div className="grid grid-cols-1 gap-1.5 @sm:grid-cols-2">
                {isLoading ? (
                  Array.from({ length: 4 }).map((_, i) => <SkeletonCard key={i} />)
                ) : (
                  <>
                    <MetricCard icon={<Server size={15} />} label="节点在线" value={k3sReady} suffix={`/ ${k3sNodes.length}`} color={k3sReady === k3sNodes.length && k3sNodes.length > 0 ? 'ok' : 'bad'} />
                    <MetricCard icon={<Activity size={15} />} label="总算力" value={totalCores} suffix="核" />
                    <MetricCard icon={<MemoryStick size={15} />} label="总内存" value={fleetMemPct} suffix="%" percent={fleetMemPct} />
                    <MetricCard icon={<Monitor size={15} />} label="加速器" value={accelCards.length} suffix={`块 · 均 ${fleetAvgUtil}%`} />
                  </>
                )}
              </div>
              {offlineOrStale > 0 && (
                <p className="mt-2 text-meta text-warn">{offlineOrStale} 台机器离线或采样过期</p>
              )}
            </section>
          </>
        }
        main={
          <>
            <SectionHeader title="机器" meta={`${hosts.length} 台 · ${k3sReady}/${k3sNodes.length} 在集群`}>
              {hosts.length === 0 && <p className="text-sm text-muted">还没有机器采样</p>}
              <div className="grid grid-cols-1 md:grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-3">
                {hosts.map((item: any) => {
                  const own = machineCards.filter((card) => card.hostId === item.id && !card.empty)
                  const data = item.data ?? {}
                  const diskList = Array.isArray(data.disks) ? data.disks : []
                  const node = k3sNodeFor(item)
                  const inCluster = !!node
                  const memPct = Math.round(data.memory?.usage_pct ?? 0)
                  const cpuPct = Math.round(data.cpu?.usage_pct ?? 0)
                  return (
                    <Link key={item.id} to={`/infra/host?machine=${encodeURIComponent(item.id)}`} className="glass-card p-4 hover:bg-surface-2 min-w-0">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-sm flex items-center gap-1.5 min-w-0">
                          {item.name || item.id}
                          {inCluster && node.name !== (item.name || item.id) && <span className="text-meta text-muted font-mono truncate">({node.name})</span>}
                        </span>
                        <span className="flex items-center gap-1.5">
                          {inCluster && <Badge variant={node.ready === 'True' ? 'ok' : 'bad'} dot>k3s</Badge>}
                          <Badge variant={item.status === 'online' && !item.stale ? 'ok' : 'warn'} dot>{item.status || '未知'}</Badge>
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-muted truncate">{archLabel(item.hardware?.arch)}{item.hardware?.cpu_model ? ` · ${item.hardware.cpu_model}` : ''}</p>
                      <div className="mt-2 flex items-center gap-3 text-xs">
                        <span className="flex items-center gap-1 min-w-0"><CpuIcon size={12} className="text-muted flex-shrink-0" /><span className="tnum font-mono">{data.cpu?.count ?? '—'}核</span><span className="tnum font-mono" style={{ color: cpuPct > 80 ? 'var(--bad-fg)' : cpuPct > 60 ? 'var(--warn-fg)' : undefined }}>{cpuPct}%</span></span>
                        <span className="flex items-center gap-1 min-w-0"><MemoryStick size={12} className="text-muted flex-shrink-0" /><span className="tnum font-mono" style={{ color: memPct > 90 ? 'var(--bad-fg)' : memPct > 80 ? 'var(--warn-fg)' : undefined }}>{memPct}%</span></span>
                        {own.length > 0 && <span className="flex items-center gap-1 min-w-0"><Monitor size={12} className="text-muted flex-shrink-0" /><span className="tnum font-mono">{own.length}</span></span>}
                      </div>
                      {own.length > 0 && <p className="mt-1 text-xs text-muted truncate">{own[0]?.name}{own.length > 1 ? ` ×${own.length}` : ''} · {diskList.length ? `${diskList.length} 块盘` : ''}</p>}
                    </Link>
                  )
                })}
              </div>
            </SectionHeader>

            {accRows.length > 0 && (
              <SectionHeader title="加速器" onboardingTarget="infra-gpu" meta={`${accelCards.length} 块 · 平均利用率 ${fleetAvgUtil}%`}>
                <div className="flex flex-col gap-2">
                  {accRows.map((row) => (
                    <Link
                      key={row.name}
                      to="/infra/gpu"
                      className="flex items-center gap-3 rounded-md border border-line bg-surface-2 px-3 py-2.5 hover:bg-surface-3 min-w-0 transition-colors group"
                    >
                      <Monitor size={15} className="text-muted flex-shrink-0" />
                      <span className="text-sm font-medium flex-shrink-0">{row.name}</span>
                      <span className="text-meta text-muted truncate hidden sm:inline min-w-0">{row.model}</span>
                      <span className="ml-auto flex items-center gap-3 flex-shrink-0">
                        <span className="text-xs text-muted tnum font-mono">{row.count} 块</span>
                        {row.avgUtil != null && (
                          <span className="text-sm tnum font-mono" style={{ color: row.avgUtil > 90 ? 'var(--bad-fg)' : row.avgUtil > 70 ? 'var(--warn-fg)' : undefined }}>
                            {row.avgUtil}%
                          </span>
                        )}
                        {row.maxTemp != null && row.maxTemp > 0 && (
                          <span className="text-xs tnum font-mono flex items-center gap-1" style={{ color: row.maxTemp > 88 ? 'var(--bad-fg)' : row.maxTemp > 80 ? 'var(--warn-fg)' : 'var(--muted-foreground)' }}>
                            <Thermometer size={12} />{Math.round(row.maxTemp)}°
                          </span>
                        )}
                        <ChevronRight size={14} className="text-muted/40 group-hover:text-muted transition-colors" />
                      </span>
                    </Link>
                  ))}
                </div>
              </SectionHeader>
            )}

            {/* 平台服务 */}
            <SectionHeader title="平台服务" onboardingTarget="infra-services" meta="入口">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                {/* Host */}
                <ServiceCard
                  icon={<Server size={18} className="text-ok" />}
                  title="本机"
                  to="/infra/host"
                  ok
                >
                  <p className="text-xs text-muted">{host?.kernel_os?.nodename ?? '—'}</p>
                  {shownDisks.map((d: any, i: number) => {
                    const pct = d.used_pct ?? 0
                    return (
                      <div key={`${d.mount}-${i}`} className="mt-2">
                        <div className="flex items-center justify-between text-xs mb-1">
                          <span className="text-muted font-mono truncate">{d.mount}</span>
                          <span className="tnum">{d.error ? d.error : `${Math.round(pct)}%`}</span>
                        </div>
                        {!d.error && (
                          <Progress value={pct} size="sm" color={pct > 90 ? 'bad' : pct > 70 ? 'warn' : 'ok'} />
                        )}
                      </div>
                    )
                  })}
                </ServiceCard>

                {/* Storage */}
                <ServiceCard
                  icon={<HardDriveDownload size={18} className={storage?.status?.ready ? 'text-ok' : 'text-muted'} />}
                  title="存储"
                  to="/infra/storage"
                  ok={storageOk}
                >
                  <div className="flex items-center gap-2">
                    <Badge variant={storage?.status?.ready ? 'ok' : storage?.status?.deployed ? 'warn' : 'bad'} dot>
                      {storage?.status?.deployed ? (storage?.status?.ready ? 'MinIO 运行中' : '启动中') : '未部署'}
                    </Badge>
                  </div>
                  <p className="text-xs text-muted mt-1">{storage?.buckets?.length ?? 0} 个桶</p>
                </ServiceCard>

                {/* Databases */}
                <ServiceCard
                  icon={<Database size={18} className="text-muted" />}
                  title="数据库"
                  to="/infra/databases"
                  ok={databasesOk}
                >
                  <div className="flex items-center gap-1.5 flex-wrap">
                    {['mysql', 'redis', 'qdrant', 'postgres', 'clickhouse', 'kafka'].map(svc => {
                      const info = svc === 'clickhouse' ? clickhouse?.status : svc === 'kafka' ? kafka?.status : databases?.status?.[svc]
                      return (
                        <Badge key={svc} variant={info?.ready ? 'ok' : info?.deployed ? 'warn' : 'bad'} dot className="text-[10px]">
                          {svc}
                        </Badge>
                      )
                    })}
                  </div>
                  <p className="text-xs text-muted mt-1">
                    {(databases?.creds?.length ?? 0) + (clickhouse?.creds?.length ?? 0) + (kafka?.creds?.length ?? 0)} 个凭证
                  </p>
                </ServiceCard>

                {/* Proxy */}
                <ServiceCard
                  icon={<Globe size={18} className="text-muted" />}
                  title="子域名"
                  to="/infra/proxy"
                  ok={proxyOk}
                >
                  <Badge variant={proxy?.container_running ? 'ok' : 'bad'} dot>
                    反代 {proxy?.container_running ? '运行中' : '未运行'}
                  </Badge>
                  <p className="text-xs text-muted mt-1">{proxyMappings.length} 个映射</p>
                </ServiceCard>
              </div>
            </SectionHeader>
          </>
        }
      />
    </>
  )
}

function RailStatusRow({ to, label, ok, value }: { to: string; label: string; ok: boolean; value: string }) {
  return (
    <Link to={to} className="flex items-center gap-2 rounded-xs px-1 py-1 hover:bg-surface-2 min-w-0">
      <span className={`w-2 h-2 rounded-full shrink-0 ${ok ? 'bg-ok' : 'bg-warn'}`} />
      <span className="text-sm shrink-0">{label}</span>
      <span className="ml-auto text-meta text-muted font-mono tnum truncate">{value}</span>
      <ChevronRight size={12} className="text-muted/40 shrink-0" />
    </Link>
  )
}

function RailQuickLink({ icon, label, to }: { icon: React.ReactNode; label: string; to: string }) {
  return (
    <Link
      data-onboarding-target={`goto-${to}`}
      to={to}
      className="flex items-center gap-3 rounded-xs px-1 py-1.5 hover:bg-surface-2 active:bg-surface-2 transition-colors group min-w-0"
    >
      <span className="text-muted shrink-0">{icon}</span>
      <span className="text-sm group-hover:text-ink transition-colors truncate">{label}</span>
      <ChevronRight size={12} className="ml-auto text-muted/40 shrink-0" />
    </Link>
  )
}

function ServiceCard({ icon, title, to, ok, children }: {
  icon: React.ReactNode
  title: string
  to: string
  ok: boolean
  children: React.ReactNode
}) {
  return (
    <Link data-onboarding-target={`goto-${to}`} to={to} className="glass-card p-4 hover:bg-surface-2 active:bg-surface-2 transition-colors group flex flex-col min-w-0">
      <div className="flex items-center gap-3 mb-3">
        {icon}
        <span className="text-sm font-semibold">{title}</span>
        <span className={`w-2 h-2 rounded-full ${ok ? 'bg-ok' : 'bg-warn'}`} />
        <ChevronRight size={14} className="ml-auto text-muted/40 group-hover:text-muted transition-colors" />
      </div>
      <div className="flex-1">{children}</div>
    </Link>
  )
}
