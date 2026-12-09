import { useState } from 'react'
import { StatusBanner } from '@/components/ui/Banner'
import { Link } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { ShieldCheck, ShieldQuestion, FolderOpen, Swords, ChevronRight, Bot, MemoryStick, HardDrive, Cpu, Server, Hash, MessageSquareText, PenLine, DollarSign } from 'lucide-react'
import { cn } from '@/lib/cn'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { Badge } from '@/components/ui/Badge'
import { Input } from '@/components/ui/Input'
import { Progress } from '@/components/ui/Progress'
import { Button } from '@/components/ui/Button'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'
import { formatDatetime } from '@/lib/format'
import { actionVariant, useAuditQuery, useThreatSummary } from './lib'

export default function OpsOverview() {
  const { role } = useAuth()
  const canApprove = role === 'admin' || role === 'super'

  const { data: audit, isLoading: auditLoading, error: auditError, refetch: refetchAudit } =
    useAuditQuery({ perPage: 5, dateRange: 'today' })

  // 与 /threat-map 页默认口径统一（3d）
  const { data: threat } = useThreatSummary()

  const { data: shared } = useQuery<any>({
    queryKey: ['shared-root'],
    queryFn: () => api.get('/shared?path=/').catch(() => null),
    staleTime: 30_000,
  })

  // Service status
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

  // LLM usage
  const { data: llmUsage } = useQuery<any>({
    queryKey: ['llm-usage-summary'],
    queryFn: () => api.get('/llm/usage/summary').catch(() => null),
    staleTime: 30_000,
  })

  const auditEntries = audit?.entries ?? []
  const auditTotal = audit?.total ?? 0
  const [auditFind, setAuditFind] = useState('')
  const auditQuery = auditFind.trim().toLowerCase()
  const shownAudit = auditEntries.filter((entry: any) => {
    if (!auditQuery) return true
    return [entry.actor, entry.actor_label, entry.user, entry.action, entry.type, entry.detail, entry.target]
      .some((value) => String(value ?? '').toLowerCase().includes(auditQuery))
  })
  const sharedFiles = shared?.entries ?? (Array.isArray(shared) ? shared : [])

  // System health
  const { data: host } = useQuery<any>({
    queryKey: ['infra-host'],
    queryFn: () => api.get('/infra/host'),
    staleTime: 10_000,
  })

  const k3sReady = host?.k3s?.nodes?.every((n: any) => n.ready) ?? false
  const disks: any[] = Array.isArray(host?.disk) ? host.disk : []
  const shownDisks = disks
  const diskSummary = disks.map((d) => d.error ? `${d.mount} 不可用` : `${d.mount} ${(d.used_pct ?? 0).toFixed(1)}%`).join('，')

  return (
    <PageShell
      archetype="hub-right"
      header={
        <>
          <PageHeader title="运维" description="审计、共享与安全概览" doc={{ section: 'ops', item: 0, label: '运维文档' }}>
            <PageAiAssistant page="ops" context={`运维概览: 今日审计 ${audit?.total ?? 0} 条, 威胁攻击 ${threat?.stats?.total_attacks ?? 0} 次, 封禁 ${threat?.stats?.total_banned ?? 0} 个, K3s ${k3sReady ? '正常' : '异常'}, 磁盘 ${diskSummary || '无'}`} />
          </PageHeader>

          {/* Error state */}
          {auditError && (
            <StatusBanner className="mb-6" actions={<Button variant="secondary" size="sm" onClick={() => refetchAudit()}>重试</Button>}>
              运维数据加载失败：{(auditError as any)?.message || '网络异常'}
            </StatusBanner>
          )}
        </>
      }
      rail={
        <>
          {/* AI Insight */}
          {!auditLoading && (
            <div data-onboarding-target="ops-insight" className="glass-card p-3">
              <AiInsightPanel
                page="ops"
                title="运维概览洞察"
                defaultCollapsed
                context={`运维概览: 今日审计 ${(audit?.total ?? 0)} 条, 威胁 ${threat?.attacks ?? 0} 次攻击/${threat?.banned ?? 0} 封禁, 主机负载 ${host?.load?.load1 ?? '?'}\n最近审计:\n${(audit?.entries ?? []).slice(0, 10).map((r: any) => `  ${r.time ?? r.ts ?? ''} ${r.actor ?? '?'} ${r.action ?? ''}`).join('\n')}`}
              />
            </div>
          )}

          {/* LLM usage summary */}
          {llmUsage && (
            <div data-onboarding-target="ops-llm" className="glass-card p-3">
              <div className="text-sm font-medium mb-2 flex items-center gap-2">
                <Bot size={14} className="text-muted" />
                LLM 用量
                <Link to="/dev/llm" className="ml-auto text-xs text-accent-link hover:underline flex items-center gap-1">
                  详情 <ChevronRight size={12} />
                </Link>
              </div>
              <dl className="space-y-1.5">
                <RailRow icon={<Hash size={14} className="text-muted" />} label="总 Token" value={(llmUsage.total_tokens ?? 0).toLocaleString()} />
                <RailRow icon={<MessageSquareText size={14} className="text-muted" />} label="Prompt" value={(llmUsage.prompt_tokens ?? 0).toLocaleString()} />
                <RailRow icon={<PenLine size={14} className="text-muted" />} label="Completion" value={(llmUsage.completion_tokens ?? 0).toLocaleString()} />
                <RailRow icon={<DollarSign size={14} className="text-muted" />} label="总费用" value={`¥${(llmUsage.total_cost ?? 0).toFixed(2)}`} />
              </dl>
            </div>
          )}

          {/* Quick actions (纯 perm 过滤链接 hub; data-ux 属性保留) */}
          <section data-onboarding-target="ops-stats" className="glass-card p-3 flex flex-col gap-2">
            <div className="text-sm font-medium mb-0.5">快捷操作</div>
            {canApprove && (
              <QuickAction icon={<ShieldQuestion size={16} />} label="审批队列" desc="待处理申请" to="/ops/approvals" />
            )}
            <QuickAction icon={<ShieldCheck size={16} />} label="查看审计" desc="操作留痕" to="/ops/audit" />
            <QuickAction icon={<FolderOpen size={16} />} label="浏览共享" desc="共享盘文件" to="/ops/shared" />
            <QuickAction icon={<Swords size={16} />} label="攻防地图" desc="实时威胁" to="/threat-map" />
          </section>
        </>
      }
      main={
        <>
          {/* System health + services */}
          <SectionHeader
            title="系统与服务"
            onboardingTarget="ops-health"
            actions={
              <Link data-ux="ux-ops-host-link" to="/infra/host" className="inline-flex items-center gap-1 text-xs text-accent-link hover:underline">
                查看详情 <ChevronRight size={12} />
              </Link>
            }
          >
            {host && (
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 text-sm mb-4">
                <div>
                  <p className="text-xs text-muted mb-1 flex items-center gap-1.5"><Server size={14} className="text-muted" />K3s 集群</p>
                  <Badge variant={k3sReady ? 'ok' : 'bad'} dot>{k3sReady ? '正常' : '异常'}</Badge>
                  {(host.k3s?.count ?? (host.k3s?.nodes?.length ?? 0)) > 0 && host.k3s?.nodes?.[0]?.version && (
                    <p className="text-meta text-muted mt-1 tnum font-mono">{host.k3s.count ?? host.k3s.nodes.length} 节点 · {host.k3s.nodes[0].version}</p>
                  )}
                </div>
                <div>
                  <p className="text-xs text-muted mb-1 flex items-center gap-1.5"><MemoryStick size={14} className="text-muted" />内存</p>
                  <div className="flex items-center gap-1">
                    <Progress value={host.mem?.used_pct ?? 0} size="sm" color={host.mem?.used_pct > 90 ? 'bad' : host.mem?.used_pct > 70 ? 'warn' : 'ok'} />
                    <span className="tnum text-xs">{Math.round(host.mem?.used_pct ?? 0)}%</span>
                  </div>
                  <p className="text-meta text-muted mt-1 tnum font-mono">
                    {host.mem?.used != null && host.mem?.total != null
                      ? `${Math.round(host.mem.used / 2 ** 30)}/${Math.round(host.mem.total / 2 ** 30)}Gi`
                      : (host.mem?.used_h && host.mem?.total_h ? `${host.mem.used_h}/${host.mem.total_h}` : '')}
                  </p>
                </div>
                <div>
                  <div className="mb-1 flex items-center justify-between gap-2">
                    <p className="text-xs text-muted flex items-center gap-1.5"><HardDrive size={14} className="text-muted" />磁盘</p>
                  </div>
                  <div className="space-y-1.5">
                    {shownDisks.map((d: any, i: number) => {
                      const pct = d.used_pct ?? 0
                      const sub = d.used != null && d.total != null
                        ? `${(d.used / 2 ** 40).toFixed(1)}/${(d.total / 2 ** 40).toFixed(1)}T`
                        : (d.used_h && d.total_h ? `${d.used_h}/${d.total_h}` : '')
                      return (
                        <div key={`${d.mount}-${i}`}>
                          <div className="flex items-center justify-between text-[10px] text-muted mb-0.5">
                            <span className="font-mono truncate">{d.mount}</span>
                            <span className="tnum">{d.error ? d.error : `${Math.round(pct)}%${sub ? ` · ${sub}` : ''}`}</span>
                          </div>
                          {!d.error && (
                            <Progress value={pct} size="sm" color={pct > 90 ? 'bad' : pct > 70 ? 'warn' : 'ok'} />
                          )}
                        </div>
                      )
                    })}
                  </div>
                </div>
                <div>
                  <p className="text-xs text-muted mb-1 flex items-center gap-1.5"><Cpu size={14} className="text-muted" />负载</p>
                  <p className={cn('font-medium tnum font-mono', (host.load?.load1 ?? 0) > 4 ? 'text-bad' : (host.load?.load1 ?? 0) > 2 ? 'text-warn' : undefined)}>
                    {host.load?.load1?.toFixed(2) ?? '—'}{host.load?.cores ? ` / ${host.load.cores}核` : ''}
                  </p>
                </div>
              </div>
            )}
            <div data-onboarding-target="ops-services" className="grid grid-cols-2 sm:grid-cols-4 gap-3 border-t border-line/60 pt-4">
              <ServiceBadge name="MinIO" ready={storage?.status?.ready} deployed={storage?.status?.deployed} />
              <ServiceBadge name="MySQL" ready={databases?.status?.mysql?.ready} deployed={databases?.status?.mysql?.deployed} />
              <ServiceBadge name="Redis" ready={databases?.status?.redis?.ready} deployed={databases?.status?.redis?.deployed} />
              <ServiceBadge name="Qdrant" ready={databases?.status?.qdrant?.ready} deployed={databases?.status?.qdrant?.deployed} />
            </div>
          </SectionHeader>

          {/* Recent audit */}
          <SectionHeader
            title="最近审计"
            onboardingTarget="ops-recent-audit"
            meta={`今日 ${auditTotal} 条`}
            actions={
              <Link to="/ops/audit" className="text-xs text-accent-link hover:underline flex items-center gap-1">
                查看全部 <ChevronRight size={12} />
              </Link>
            }
          >
            <div className="mb-3">
              <div className="w-full max-w-xs">
                <Input
                  data-ux="ux-ops-audit-find"
                  value={auditFind}
                  onChange={(e) => setAuditFind(e.target.value)}
                  placeholder="操作者、动作或详情"
                  aria-label="筛选审计"
                  className="h-9 py-1.5 text-xs"
                />
              </div>
            </div>
            {shownAudit.length > 0 ? (
              <div className="space-y-2">
                {shownAudit.map((entry: any, i: number) => (
                  <div key={i} className="flex items-center gap-3 p-2.5 rounded-md hover:bg-surface-2 transition-colors">
                    <span className="text-xs text-muted tnum w-[140px] flex-shrink-0">
                      {formatDatetime(entry.ts || entry.time)}
                    </span>
                    <span className="text-sm font-medium flex-1 min-w-0 truncate">{entry.actor_label || entry.actor || entry.user}</span>
                    <Badge variant={actionVariant(entry.action || entry.type)} className="text-[10px]">
                      {entry.action || entry.type}
                    </Badge>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-sm text-muted py-4 text-center">{auditEntries.length ? '无匹配审计' : '今日暂无审计事件'}</p>
            )}
          </SectionHeader>
        </>
      }
    />
  )
}

function RailRow({ icon, label, value }: { icon?: React.ReactNode; label: string; value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2">
      <dt className="text-meta text-muted flex items-center gap-1.5">
        {icon}
        {label}
      </dt>
      <dd className="text-num font-mono tnum">{value}</dd>
    </div>
  )
}

function ServiceBadge({ name, ready, deployed }: { name: string; ready?: boolean; deployed?: boolean }) {
  return (
    <div className="flex items-center gap-2 p-2 rounded-md bg-surface-2">
      <Badge variant={ready ? 'ok' : deployed ? 'warn' : 'bad'} dot className="text-[10px]">
        {name}
      </Badge>
      <span className="text-xs text-muted">
        {ready ? '运行中' : deployed ? '启动中' : '未部署'}
      </span>
    </div>
  )
}

function QuickAction({ icon, label, desc, to }: { icon: React.ReactNode; label: string; desc?: string; to: string }) {
  return (
    <Link
      data-onboarding-target={`goto-${to}`}
      to={to}
      className="flex items-center gap-3 rounded-md px-2 py-2 text-sm font-medium text-ink hover:bg-surface-2 active:bg-surface-2 transition-colors group"
    >
      <span className="text-muted flex-shrink-0">{icon}</span>
      <span className="min-w-0 flex-1">
        <span className="block truncate group-hover:text-ink">{label}</span>
        {desc && <span className="block text-meta text-muted truncate font-normal">{desc}</span>}
      </span>
      <ChevronRight size={14} className="ml-auto text-muted/40 group-hover:text-muted transition-colors flex-shrink-0" />
    </Link>
  )
}
