import { useEffect, useState } from 'react'
import { useAuth } from '@/hooks/useAuth'
import { useNavigate } from 'react-router'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import { Plus, LayoutGrid, Rows3, Box, AlertTriangle, Bot, Power, RotateCw, Trash2, Check, ArrowUpDown, X } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import FilterBar from '@/components/layout/FilterBar'
import { PodCard } from '@/components/domain/PodCard'
import { PodOpProgressDialog } from '@/components/pod/PodOpProgressDialog'
import { NodeTag } from '@/components/domain/NodeTag'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { AiFormHelper } from '@/components/domain/AiFormHelper'
import { SearchBar } from '@/components/ui/SearchBar'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { SkeletonCard } from '@/components/ui/Skeleton'
import { EmptyState } from '@/components/ui/EmptyState'
import { DataTable, type Column, type SortDir } from '@/components/ui/DataTable'
import { Dialog } from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { api } from '@/api/client'
import type { PodLimits } from '@/api/pods'
import { useToastStore } from '@/stores/toast'
import { useIsDesktop, useMediaQuery } from '@/hooks/useMediaQuery'
import { formatSpec, podStatusLabel, sizeUnit, formatEpochDate } from '@/lib/format'
import { podPiles } from '@/lib/podPiles'
import { filterSortPods, isPodMine, SORT_OPTIONS } from '@/lib/podFilter'
import { cn } from '@/lib/cn'

interface Pod {
  name: string
  status: string
  cpu: string | number
  mem: string | number
  gpus: number[]
  storage: string | number
  owners: string[]
  members: string[]
  owner_labels?: string[]
  member_labels?: string[]
  /** effective role (super/admin are owners everywhere) — for permission gating */
  my_role: string
  /** explicit owners/members membership only; null when only implicit */
  my_role_explicit?: string | null
  /** what to show: explicit role, else 管理员, else 负责人 when sole owner */
  my_role_for_display?: string | null
  type: string
  reason?: string
  node?: string
  node_effective?: string
  node_actual?: string
  pinned?: boolean
  /** 活动标签（管理员按 tag 批量发额度用） */
  tag?: string | null
  /** 最后一次代码更改（epoch 秒，podwatch 维护；日志/运行时文件不计） */
  code_updated_ts?: number | null
  code_updated_rel?: string | null
}

type ViewMode = 'table' | 'cards' | 'piles'

const ROLE_LABELS: Record<string, string> = {
  owner: '负责人',
  member: '成员',
  super: '管理员',
  admin: '管理员',
}

/** 列表初始展示条数(纯前端 slice,展开全部后才看全量) */
const POD_PREVIEW = 30

export default function PodList() {
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [nodeFilter, setNodeFilter] = useState('')
  const [typeFilter, setTypeFilter] = useState('')
  const [roleFilter, setRoleFilter] = useState('')  // '' | mine | owner | member
  const [sortKey, setSortKey] = useState<string | null>(null)
  const [sortDir, setSortDir] = useState<SortDir>(null)
  const [createOpen, setCreateOpen] = useState(false)
  const [podsExpanded, setPodsExpanded] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<Pod | null>(null)
  // 后台删除/重启任务(带进度弹窗)。start/stop 仍是瞬时同步接口。
  const [opJob, setOpJob] = useState<{ jobId: string | null; kind: 'delete' | 'restart'; name: string } | null>(null)
  const navigate = useNavigate()
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const isDesktop = useIsDesktop()
  // Hide spec column below 900px; hide owner below 640px
  const showSpec = useMediaQuery('(min-width: 900px)')
  const showOwner = useMediaQuery('(min-width: 640px)')
  // Dense table on desktop by default; single-column cards on phones
  const [view, setView] = useState<ViewMode>(isDesktop ? 'table' : 'cards')

  const { data, isLoading } = useQuery<{ pods: Pod[]; total: number }>({
    // 搜索/筛选全在客户端做（支持模糊与多条件），故查询键不含它们 —— 换条件不重新拉取
    queryKey: ['pods'],
    queryFn: () => {
      // fetch the whole list: 摘要条、筛选与模糊搜索都要覆盖全量,而非只有第一页
      return api.get(`/pods?per_page=500`)
    },
    staleTime: 5_000,
    placeholderData: keepPreviousData,
  })

  const rawPods = data?.pods ?? []

  // 实跑读数（cgroup v2 实际占用,非预约规格）—— 与 /infra 概览共用端点,失败静默
  const { hasPerm } = useAuth()
  const { data: usageData } = useQuery<any>({
    queryKey: ['infra-usage'],
    queryFn: () => api.get('/infra/usage').catch(() => null),
    enabled: hasPerm('infra.host.view'),
    staleTime: 10_000,
  })
  const liveByGroup = new Map<string, { cpu_cores?: number; mem_gi?: number }>(
    ((usageData?.groups ?? []) as any[]).map((g) => [g.name as string, g]),
  )
  // 「我的」 = pods this user really participates in.  Admins see every pod but
  // their implicit ownership isn't a membership, so it must not be counted.
  const isMine = isPodMine

  // 筛选下拉的可选项从 pod 集合动态推导（只列出实际存在的节点/类型）
  const nodeChoices = Array.from(
    new Set(rawPods.map((p) => p.node_effective ?? p.node).filter(Boolean) as string[]),
  ).sort()
  const hasGpu = rawPods.some((p) => (p.gpus?.length ?? 0) > 0)

  // 筛选(状态/节点/类型/角色) + 模糊搜索 + 排序,全部在客户端完成 —— 输入即时响应,无网络往返
  const visiblePods = filterSortPods(rawPods, {
    search, status: statusFilter, node: nodeFilter, type: typeFilter, role: roleFilter, sortKey, sortDir,
  })

  const filtersActive =
    !!search || !!statusFilter || !!nodeFilter || !!typeFilter || !!roleFilter || !!sortKey
  const clearFilters = () => {
    setSearch(''); setStatusFilter(''); setNodeFilter(''); setTypeFilter(''); setRoleFilter('')
    setSortKey(null); setSortDir(null)
  }

  const refresh = () => qc.invalidateQueries({ queryKey: ['pods'] })

  const act = (pod: Pod, action: 'start' | 'stop' | 'restart', label: string) => {
    // 重启要等新 Pod Ready，“完成”比“已触发”更有意义 → 走后台任务+进度弹窗
    if (action === 'restart') {
      return api.post<{ job_id?: string }>(`/pods/${pod.name}/restart`)
        .then((d) => setOpJob({ jobId: d?.job_id ?? null, kind: 'restart', name: pod.name }))
        .catch((e: any) => toast({ type: 'error', message: e?.message || `${label}失败` }))
    }
    return api.post(`/pods/${pod.name}/${action}`)
      .then(() => { toast({ type: 'success', message: `${pod.name} ${label}` }); refresh() })
      .catch((e: any) => toast({ type: 'error', message: e?.message || `${label}失败` }))
  }

  const confirmDelete = async () => {
    if (!deleteTarget) return
    const name = deleteTarget.name
    try {
      const d = await api.post<{ job_id?: string }>(`/pods/${name}/delete`)
      setDeleteTarget(null)
      setOpJob({ jobId: d?.job_id ?? null, kind: 'delete', name })
    } catch (e: any) {
      toast({ type: 'error', message: e?.message || '删除失败' })
    }
  }

  const columns: Column<Pod>[] = [
    {
      key: 'status',
      title: '状态',
      width: '90px',
      minWidth: 90,
      sortable: true,
      priority: 'primary',
      mobileLabel: null,
      render: (p) => <Badge variant={
        p.status === 'Running' ? 'ok' : p.status === 'Failed' ? 'bad'
        : p.status === 'Pending' ? 'warn' : 'muted'
      } dot>{podStatusLabel(p.status)}</Badge>,
      // NotFound → 未注册: badge 走 muted, label 见 POD_STATUS_LABELS
    },
    {
      key: 'name',
      title: '名称',
      width: 'minmax(120px, 2fr)',
      minWidth: 180,
      sortable: true,
      priority: 'primary',
      render: (p) => (
        <span className="font-mono text-[13px] font-medium text-ink" title={p.name}>{p.name}</span>
      ),
    },
    {
      key: 'node',
      title: '节点',
      width: '80px',
      minWidth: 80,
      sortable: true,
      priority: 'primary',
      render: (p) => <NodeTag node={p.node_effective ?? p.node} actual={p.node_actual} pinned={p.pinned} />,
    },
    {
      key: 'code_updated_ts',
      title: '代码更新',
      width: '110px',
      minWidth: 110,
      sortable: true,
      hideBelow: 'xl',
      priority: 'secondary',
      render: (p) => (
        <span
          className="text-xs text-muted tnum"
          title={p.code_updated_rel ? `最近变更：${p.code_updated_rel}` : undefined}
        >
          {formatEpochDate(p.code_updated_ts)}
        </span>
      ),
    },

    ...(showSpec ? [{
      key: 'cpu',
      title: '规格',
      width: 'minmax(100px, 1.2fr)',
      minWidth: 110,
      sortable: true,
      priority: 'primary' as const,
      render: (p: Pod) => {
        const live = liveByGroup.get(p.name)
        return (
          <span className="block text-xs tnum whitespace-nowrap leading-snug">
            <span className="text-ink-2">{formatSpec(p.cpu, p.mem, p.gpus?.length ?? 0, p.storage)}</span>
            {live && (live.cpu_cores != null || live.mem_gi != null) && (
              <span className="block text-muted">
                实跑 {live.cpu_cores != null ? `${live.cpu_cores}C` : '—'}{live.mem_gi != null ? `·${live.mem_gi}Gi` : ''}
              </span>
            )}
          </span>
        )
      },
    }] : []),
    ...(showOwner ? [{
      key: 'owners',
      title: '负责人',
      width: 'minmax(80px, 1fr)',
      minWidth: 120,
      sortable: true,
      hideBelow: 'xl' as const,
      priority: 'secondary' as const,
      render: (p: Pod) => (
        <span className="text-xs text-ink-2 truncate block max-w-[160px]" title={(p.owner_labels ?? p.owners)?.join('、')}>
          {(p.owner_labels ?? p.owners)?.join('、') || '—'}
          {p.members?.length > 1 ? ` +${p.members.length - 1}` : ''}
        </span>
      ),
    }] : []),
    {
      key: 'my_role',
      title: '角色',
      width: '80px',
      minWidth: 80,
      hideBelow: 'lg',
      priority: 'secondary',
      render: (p) => {
        const r = p.my_role_for_display ?? p.my_role
        return (
          <span className={cn(
            'inline-flex items-center px-2 py-0.5 rounded-xs text-xs font-medium',
            r === 'owner' ? 'bg-ok-bg text-ok' :
            r === 'admin' || r === 'super' ? 'bg-surface-3 text-ink' :
            'bg-surface-2 text-muted',
          )}>
            {r ? (ROLE_LABELS[r] ?? r) : '—'}
          </span>
        )
      },
    },
    {
      key: '_actions',
      title: '',
      width: '140px',
      minWidth: 140,
      render: (p) => (
        <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
          <ActionBtn
            icon={p.status === 'Running' ? <Power size={13} /> : <Power size={13} className="text-ok" />}
            label={p.status === 'Running' ? '停止' : '启动'}
            variant={p.status === 'Running' ? 'ghost' : 'start'}
            onClick={() => act(p, p.status === 'Running' ? 'stop' : 'start', p.status === 'Running' ? '停止中' : '启动中')}
          />
          <ActionBtn
            icon={<RotateCw size={13} />}
            label="重启"
            variant="ghost"
            onClick={() => act(p, 'restart', '重启中')}
          />
          <ActionBtn
            icon={<Trash2 size={13} />}
            label="删除"
            variant="danger"
            onClick={() => setDeleteTarget(p)}
          />
        </div>
      ),
    },
  ]

  return (
    <>
      <PageShell
        archetype="list"
        header={(
          <PageHeader title="Pod" count={data?.total} description="容器开发环境" doc={{ section: 'pods', item: 0, label: 'Pod 文档' }}>
            <div className="flex items-center gap-2">
              {isDesktop && (
                <div data-onboarding-target="pods-view-toggle" className="flex items-center rounded-xs border border-line overflow-hidden">
                  <ViewBtn active={view === 'table'} onClick={() => setView('table')} label="列表" icon={<Rows3 size={14} />} />
                  <ViewBtn active={view === 'cards'} onClick={() => setView('cards')} label="卡片" icon={<LayoutGrid size={14} />} />
                  <ViewBtn active={view === 'piles'} onClick={() => setView('piles')} label="按状态" icon={<Box size={14} />} />
                </div>
              )}
              <PageAiAssistant page="pod" context={rawPods.length > 0 ? `Pod 总数: ${rawPods.length}\n${rawPods.slice(0, 30).map(p => `  ${p.name} [${p.status}] CPU:${p.cpu} Mem:${sizeUnit(p.mem)?.n ?? p.mem}${sizeUnit(p.mem)?.unit ?? ''} GPU:${p.gpus.join(',')} 类型:${p.type}`).join('\n')}` : '暂无 Pod'} />
              <Button data-onboarding-target="pods-create" onClick={() => setCreateOpen(true)}>
                <Plus size={16} /> 创建 Pod
              </Button>
            </div>
          </PageHeader>
        )}
        main={(
          <>
            {/* 工具行:统计 chips + 搜索/筛选 */}
            {!isLoading && data && (
              <FilterBar
                onboardingTarget="pods-stats"
                stats={[
                  { label: '运行', value: rawPods.filter(p => p.status === 'Running').length },
                  { label: '已停止', value: rawPods.filter(p => p.status === 'Stopped').length },
                  { label: '失败', value: rawPods.filter(p => p.status === 'Failed').length },
                  { label: '我的', value: rawPods.filter(isMine).length },
                  ...(filtersActive ? [{ label: '筛选出', value: visiblePods.length }] : []),
                ]}
              >
                <div data-onboarding-target="pods-filters" className="flex min-w-0 flex-wrap items-center gap-2">
                  <SearchBar
                    onboardingTarget="pods-search"
                    value={search}
                    onChange={setSearch}
                    placeholder="搜索名称 / 节点 / 负责人（支持模糊）"
                    className="flex-1 min-w-0 max-w-xs"
                  />
                  <Select
                    onboardingTarget="pods-status"
                    value={statusFilter}
                    onChange={setStatusFilter}
                    options={[
                      { value: '', label: '全部状态' },
                      { value: 'Running', label: '运行中' },
                      { value: 'Stopped', label: '已停止' },
                      { value: 'Pending', label: '等待中' },
                      { value: 'Failed', label: '失败' },
                    ]}
                    className="w-[124px]"
                  />
                  <Select
                    value={roleFilter}
                    onChange={setRoleFilter}
                    options={[
                      { value: '', label: '全部角色' },
                      { value: 'mine', label: '我参与的' },
                      { value: 'owner', label: '我是负责人' },
                      { value: 'member', label: '我是成员' },
                    ]}
                    className="w-[124px]"
                  />
                  {nodeChoices.length > 1 && (
                    <Select
                      value={nodeFilter}
                      onChange={setNodeFilter}
                      options={[{ value: '', label: '全部节点' }, ...nodeChoices.map((n) => ({ value: n, label: n }))]}
                      className="w-[124px]"
                    />
                  )}
                  {hasGpu && (
                    <Select
                      value={typeFilter}
                      onChange={setTypeFilter}
                      options={[
                        { value: '', label: '全部类型' },
                        { value: 'cpu', label: 'CPU' },
                        { value: 'gpu', label: 'GPU' },
                      ]}
                      className="w-[112px]"
                    />
                  )}
                  <div className="flex items-center gap-1">
                    <Select
                      onboardingTarget="pods-sort"
                      value={sortKey ?? ''}
                      onChange={(v) => { setSortKey(v || null); setSortDir(v ? 'asc' : null) }}
                      options={SORT_OPTIONS}
                      className="w-[124px]"
                    />
                    {sortKey && (
                      <button
                        type="button"
                        title={sortDir === 'asc' ? '升序（点击切换降序）' : '降序（点击切换升序）'}
                        aria-label="切换排序方向"
                        onClick={() => setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'))}
                        className="h-9 w-9 flex-shrink-0 inline-flex items-center justify-center rounded-xs border border-line text-muted hover:text-ink hover:bg-surface-2 transition-colors"
                      >
                        <ArrowUpDown size={14} className={cn(sortDir === 'desc' && 'rotate-180')} />
                      </button>
                    )}
                  </div>
                  {filtersActive && (
                    <button
                      type="button"
                      onClick={clearFilters}
                      className="h-9 px-2.5 inline-flex items-center gap-1 rounded-xs border border-line text-xs text-muted hover:text-ink hover:bg-surface-2 transition-colors"
                    >
                      <X size={13} /> 清空
                    </button>
                  )}
                </div>
              </FilterBar>
            )}

            {/* AI diagnostic hint for failed pods — 只在未筛出失败列表时提示，避免与筛选结果重复 */}
            {!isLoading && statusFilter !== 'Failed' && rawPods.some(p => p.status === 'Failed') && (
              <div data-onboarding-target="pods-failed-hint" className="flex items-center gap-2 px-4 py-2.5 rounded-md border border-line bg-surface-2 text-sm">
                <Bot size={15} className="text-muted" />
                <span className="text-ink-2">有 Pod 失败，</span>
                <button
                  className="text-accent-link font-medium hover:underline"
                  onClick={() => setStatusFilter('Failed')}
                >
                  查看失败 Pod → AI 诊断
                </button>
              </div>
            )}

            {/* AI Insight */}
            {!isLoading && rawPods.length > 0 && (
              <div data-onboarding-target="pods-insight">
              <AiInsightPanel
                page="pod"
                title="Pod 集群洞察"
                context={`Pod 总数: ${rawPods.length}, 运行 ${rawPods.filter(p => p.status === 'Running').length}, 停止 ${rawPods.filter(p => p.status === 'Stopped').length}, 失败 ${rawPods.filter(p => p.status === 'Failed').length}\n${rawPods.slice(0, 25).map(p => `  ${p.name} [${p.status}] CPU:${p.cpu} Mem:${sizeUnit(p.mem)?.n ?? p.mem}${sizeUnit(p.mem)?.unit ?? ''} GPU:${p.gpus?.join(',')} 类型:${p.type} 负责人:${p.owners?.join(',') ?? '?'}`).join('\n')}`}
              />
              </div>
            )}

            {/* Content */}
            {isLoading ? (
              <div className="grid grid-cols-[repeat(auto-fill,minmax(260px,1fr))] gap-4">
                {Array.from({ length: 6 }).map((_, i) => <SkeletonCard key={i} />)}
              </div>
            ) : visiblePods.length === 0 ? (
              <EmptyState
                icon={<Plus size={24} />}
                title="暂无 Pod"
                description={filtersActive ? '没有匹配的环境，试试调整筛选条件' : '创建一个 Pod 开始开发'}
                action={<Button onClick={() => setCreateOpen(true)}><Plus size={16} /> 创建 Pod</Button>}
              />
            ) : view === 'piles' ? (
              <div data-ux="ux-pods-piles" className="flex flex-col gap-6">
                {podPiles(visiblePods).map(({ status, pods: group }) => {
                  // 异常态(失败/等待)默认展开,常态收起
                  const abnormal = status === 'Failed' || status === 'Pending'
                  return (
                    <SectionHeader
                      key={status}
                      title={podStatusLabel(status)}
                      meta={`${group.length} 个`}
                      collapsible
                      defaultOpen={abnormal}
                      className="p-4"
                    >
                      <div className="grid grid-cols-[repeat(auto-fill,minmax(220px,1fr))] gap-2">
                        {group.map((pod) => (
                          <button key={pod.name} type="button" className="rounded-md border border-line px-3 py-2 text-left text-sm hover:bg-surface-2 transition-colors" onClick={() => navigate(`/pods/${pod.name}`)}>
                            <span className="font-mono">{pod.name}</span>
                            <span className="mt-1 block text-xs text-muted">
                              {pod.pinned ? '📍' : '💨'} {pod.node_actual ?? pod.node_effective ?? pod.node ?? ''}
                            </span>
                            {pod.code_updated_ts ? (
                              <span className="mt-0.5 block text-[11px] text-muted tnum" title={pod.code_updated_rel ? `最近变更：${pod.code_updated_rel}` : undefined}>
                                代码更新 {formatEpochDate(pod.code_updated_ts)}
                              </span>
                            ) : null}
                          </button>
                        ))}
                      </div>
                    </SectionHeader>
                  )
                })}
              </div>
            ) : view === 'table' ? (
              <div data-onboarding-state={rawPods.length > 0 ? 'pods-created' : undefined} className="glass-card p-4">
                <DataTable
                  columns={columns}
                  data={podsExpanded ? visiblePods : visiblePods.slice(0, POD_PREVIEW)}
                  keyFn={(p) => p.name}
                  onRowClick={(p) => navigate(`/pods/${p.name}`)}
                  sortKey={sortKey}
                  sortDir={sortDir}
                  onSortChange={(k, d) => { setSortKey(k); setSortDir(d) }}
                  manualSort
                />
                {visiblePods.length > POD_PREVIEW && !podsExpanded && (
                  <div className="mt-3 flex justify-center">
                    <Button variant="secondary" size="sm" onClick={() => setPodsExpanded(true)}>
                      展开全部 {visiblePods.length} 个
                    </Button>
                  </div>
                )}
              </div>
            ) : (
              /* auto-fill + minmax: cards wrap to a new column instead of being
                 crushed — never narrower than 260px, never stretched past 1fr */
              <div data-onboarding-state={rawPods.length > 0 ? 'pods-created' : undefined} className="grid grid-cols-[repeat(auto-fill,minmax(260px,1fr))] gap-4">
                {visiblePods.map((pod) => (
                  <PodCard
                    key={pod.name}
                    name={pod.name}
                    status={pod.status}
                    cpu={typeof pod.cpu === 'string' ? parseInt(pod.cpu) || 0 : pod.cpu}
                    mem={typeof pod.mem === 'string' ? parseInt(pod.mem) || 0 : pod.mem}
                    gpus={pod.gpus?.length ?? 0}
                    storage={typeof pod.storage === 'string' ? parseInt(pod.storage) || 0 : pod.storage}
                    owner={(pod.owner_labels ?? pod.owners)?.join('、') || ''}
                    members={pod.members?.length}
                    role={pod.my_role_for_display ?? pod.my_role ?? undefined}
                    node={pod.node_effective ?? pod.node}
                    actualNode={pod.node_actual}
                    pinned={pod.pinned}
                    updatedTs={pod.code_updated_ts}
                    reason={pod.reason}
                    onClick={() => navigate(`/pods/${pod.name}`)}
                    onStart={() => act(pod, 'start', '启动中')}
                    onStop={() => act(pod, 'stop', '停止中')}
                    onRestart={() => act(pod, 'restart', '重启中')}
                    onDelete={() => setDeleteTarget(pod)}
                  />
                ))}
              </div>
            )}
          </>
        )}
      />

      <CreatePodDialog open={createOpen} onClose={() => setCreateOpen(false)} />
      {opJob && (
        <PodOpProgressDialog
          kind={opJob.kind}
          open={!!opJob.jobId}
          onClose={() => { setOpJob(null); refresh() }}
          jobId={opJob.jobId}
          podName={opJob.name}
          onDone={() => { setOpJob(null); refresh() }}
        />
      )}
      <Dialog
        open={!!deleteTarget}
        onClose={() => setDeleteTarget(null)}
        title="删除 Pod"
        description={`确定删除 ${deleteTarget?.name ?? ''}？该操作不可撤销，环境内数据将丢失。`}
        width="max-w-sm"
      >
        <div className="flex justify-end gap-2 pt-2">
          <Button variant="secondary" onClick={() => setDeleteTarget(null)}>取消</Button>
          <Button variant="danger" onClick={confirmDelete}>确认删除</Button>
        </div>
      </Dialog>
    </>
  )
}

function ViewBtn({ active, onClick, label, icon }: { active: boolean; onClick: () => void; label: string; icon: React.ReactNode }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={cn(
        'flex items-center gap-1.5 px-3 h-9 text-xs font-medium transition-colors duration-100',
        active ? 'bg-surface-3 text-ink' : 'text-muted hover:text-ink',
      )}
    >
      {icon}{label}
    </button>
  )
}

/** Proper UI action button with icon + label, color-coded by variant. */
function ActionBtn({ icon, label, variant, onClick }: {
  icon: React.ReactNode
  label: string
  variant: 'ghost' | 'start' | 'danger'
  onClick: () => void
}) {
  return (
    <button
      type="button"
      title={label}
      onClick={onClick}
      className={cn(
        'inline-flex items-center gap-1 px-2 h-7 rounded-xs text-[11px] font-semibold transition-colors duration-100',
        variant === 'danger'
          ? 'text-muted hover:text-bad hover:bg-bad-bg'
          : variant === 'start'
          ? 'text-ok hover:bg-ok-bg'
          : 'text-muted hover:text-ink hover:bg-surface-2',
      )}
    >
      {icon}
      <span className="hidden sm:inline">{label}</span>
    </button>
  )
}

/** Fixed resource presets per pod type (matches backend groups.py defaults). */
const POD_TYPES = {
  cpu: { label: 'CPU', cpu: 2, mem: 4, hint: '2 核 / 4 GB' },
  gpu: { label: 'GPU', cpu: 4, mem: 16, hint: '4 核 / 16 GB' },
} as const

type PodType = keyof typeof POD_TYPES

function CreatePodDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [name, setName] = useState('')
  const [type, setType] = useState<PodType>('cpu')
  const [selectedGpus, setSelectedGpus] = useState<number[]>([])
  const [cpu, setCpu] = useState(String(POD_TYPES.cpu.cpu))
  const [mem, setMem] = useState(String(POD_TYPES.cpu.mem))
  const [storage, setStorage] = useState('5')
  const [node, setNode] = useState('auto')
  const [tag, setTag] = useState('')
  const [loading, setLoading] = useState(false)
  const toast = useToastStore((s) => s.add)
  const navigate = useNavigate()

  // Only fetch the GPU list once the dialog is opened (and only for GPU type).
  const { data: gpuData } = useQuery<any>({
    queryKey: ['infra-gpu'],
    queryFn: () => api.get('/infra/gpu'),
    enabled: open && type === 'gpu' && node === 'auto',
    staleTime: 10_000,
  })
  const gpuList: any[] = gpuData?.gpus ?? []

  // Cluster nodes for placement (auto / wz8 / spark …). Fetched on open.
  const { data: nodesData } = useQuery<any>({
    queryKey: ['infra-nodes'],
    queryFn: () => api.get('/infra/nodes'),
    enabled: open,
    staleTime: 60_000,
  })
  const nodeOptions: string[] = nodesData?.placement_options ?? ['auto']
  const nodeInfos: any[] = nodesData?.nodes ?? []
  // GPU choices for an explicitly picked node come from the node's labels
  // (the /infra/gpu list only covers the node the platform runs on).
  const pickedNode = nodeInfos.find((n) => n.name === node)
  const nodeGpuList: any[] = node !== 'auto' && pickedNode
    ? Array.from({ length: +(pickedNode.gpu_count || 0) }, (_, i) => ({
        index: i,
        name: (pickedNode.gpu_models || '').replace(/-/g, ' '),
        groups: [],
      }))
    : []
  const gpuChoices = node === 'auto' ? gpuList : nodeGpuList

  // 活动资源上限（仅 UniSSO 用户受约束）——用它对表单设上限、隐藏 GPU。
  const { data: limits } = useQuery<PodLimits>({
    queryKey: ['pod-limits'],
    queryFn: () => api.get('/pods/limits'),
    enabled: open,
    staleTime: 60_000,
  })
  const scoped = !!limits?.scoped
  const caps = limits?.caps
  const gpuAllowed = !scoped || !!caps?.gpu_allowed

  // 受约束时把已填规格夹到上限、强制回 CPU 类型（默认内存 4GB 也要压到 2Gi）。
  useEffect(() => {
    if (!scoped || !caps) return
    setType('cpu')
    setSelectedGpus([])
    setCpu((v) => String(Math.min(+v || caps.cpu, caps.cpu)))
    setMem((v) => String(Math.min(+v || caps.mem_gib, caps.mem_gib)))
    setStorage((v) => String(Math.min(+v || caps.storage_gib, caps.storage_gib)))
  }, [scoped, caps?.cpu, caps?.mem_gib, caps?.storage_gib])  // eslint-disable-line react-hooks/exhaustive-deps

  const switchType = (t: PodType) => {
    if (t === 'gpu' && !gpuAllowed) return
    setType(t)
    // Reset cpu/mem to the preset of the new type (user can still edit after).
    setCpu(String(POD_TYPES[t].cpu))
    setMem(String(POD_TYPES[t].mem))
    if (t === 'cpu') setSelectedGpus([])
  }
  const switchNode = (n: string) => {
    setNode(n)
    // GPU indices are per-node inventories — drop stale picks on switch.
    setSelectedGpus([])
  }
  const toggleGpu = (idx: number) =>
    setSelectedGpus((prev) => (prev.includes(idx) ? prev.filter((i) => i !== idx) : [...prev, idx].sort((a, b) => a - b)))

  const spec = POD_TYPES[type]
  const canCreate = !!name.trim() && (type === 'cpu' || selectedGpus.length > 0)

  const handleCreate = async () => {
    setLoading(true)
    try {
      const payload = {
        name,
        cpu: +cpu || spec.cpu,
        mem: +mem || spec.mem,
        gpus: type === 'gpu' ? selectedGpus.join(',') : 0,
        storage: +storage || 5,
        node,
        tag: tag.trim() || undefined,
      }
      const res = await api.post<{ name?: string }>('/pods', payload)
      const finalName = res?.name || name
      toast({ type: 'success', message: `Pod ${finalName} 创建成功` })
      onClose()
      navigate(`/pods/${finalName}`)
    } catch (err: any) {
      toast({ type: 'error', message: err.message || '创建失败' })
    } finally {
      setLoading(false)
    }
  }

  return (
    <Dialog open={open} onClose={onClose} title="创建 Pod" description="配置新的容器开发环境" width="max-w-md">
      <div className="space-y-4">
        {scoped && caps && (
          <div className="flex items-start gap-2 px-3 py-2 rounded-md bg-warn-bg border border-line text-[12px] text-warn">
            <AlertTriangle size={14} className="mt-0.5 flex-shrink-0" />
            <span>
              活动资源上限：CPU ≤ {caps.cpu} 核 / 内存 ≤ {caps.mem} / 存储 ≤ {caps.storage}
              {!caps.gpu_allowed && ' / 禁止 GPU'}。超出会被拒绝或夹取。
            </span>
          </div>
        )}
        <div>
          <Input label="名称" value={name} onChange={(e) => setName(e.target.value)} placeholder="my-pod" hint="小写字母、数字、连字符；大写自动转小写，下划线自动转连字符" />
          <div className="mt-1"><AiFormHelper type="pod" partial={name} onApply={setName} /></div>
        </div>

        {/* 类型：CPU / GPU */}
        <div>
          <label className="block text-xs font-semibold text-ink-2 mb-1.5">类型</label>
          <div className="grid grid-cols-2 gap-1.5">
            {(Object.keys(POD_TYPES) as PodType[])
              .filter((t) => gpuAllowed || t !== 'gpu')
              .map((t) => (
              <button
                key={t}
                type="button"
                onClick={() => switchType(t)}
                className={cn(
                  'px-3 py-2.5 rounded-md text-sm text-left border transition-all duration-100',
                  type === t
                    ? 'border-accent bg-accent-light text-accent-link font-semibold'
                    : 'border-line bg-surface-2 text-ink-2 hover:bg-surface-3',
                )}
              >
                <span className="block">{POD_TYPES[t].label}</span>
                <span className="block text-[11px] font-normal text-muted mt-0.5">{POD_TYPES[t].hint}</span>
              </button>
            ))}
          </div>
        </div>

        {/* 节点落位：auto = 调度器自选（默认 wz8）；其余为显式指定节点 */}
        {nodeOptions.length > 1 && (
          <div>
            <label className="block text-xs font-semibold text-ink-2 mb-1.5">
              节点 <span className="font-normal text-muted">（auto = 调度器自选）</span>
            </label>
            <div className="grid grid-cols-2 gap-1.5">
              {nodeOptions.map((n) => {
                const info = nodeInfos.find((x) => x.name === n)
                return (
                  <button
                    key={n}
                    type="button"
                    onClick={() => switchNode(n)}
                    className={cn(
                      'px-3 py-2 rounded-md text-sm text-left border transition-all duration-100',
                      node === n
                        ? 'border-accent bg-accent-light text-accent-link font-semibold'
                        : 'border-line bg-surface-2 text-ink-2 hover:bg-surface-3',
                    )}
                  >
                    <span className="block">{n === 'auto' ? 'auto（自动）' : n}</span>
                    {info && (
                      <span className="block text-[11px] font-normal text-muted mt-0.5">
                        {info.arch} · {info.gpu_models?.replace(/-/g, ' ') || '无 GPU 标签'}
                        {info.ready === 'True' ? '' : ' · 未就绪'}
                      </span>
                    )}
                  </button>
                )
              })}
            </div>
          </div>
        )}

        {/* GPU 选择（多选） */}
        {type === 'gpu' && (
          <div>
            <label className="block text-xs font-semibold text-ink-2 mb-1.5">
              GPU 选择 <span className="font-normal text-muted">（可多选）</span>
            </label>
            {gpuChoices.length === 0 ? (
              <p className="text-xs text-muted">未检测到可用 GPU</p>
            ) : (
              <div className="grid grid-cols-1 gap-2">
                {gpuChoices.map((gpu: any) => {
                  const idx = gpu.index as number
                  const on = selectedGpus.includes(idx)
                  const users: string[] = gpu.groups ?? []
                  return (
                    <button
                      key={idx}
                      type="button"
                      onClick={() => toggleGpu(idx)}
                      className={cn(
                        'flex items-center gap-3 px-3 py-2 rounded-md text-sm text-left border transition-all duration-100',
                        on
                          ? 'border-accent bg-accent-light text-accent-link'
                          : 'border-line bg-surface-2 text-ink-2 hover:bg-surface-3',
                      )}
                    >
                      <span className={cn(
                        'w-4 h-4 rounded-xs border flex items-center justify-center flex-shrink-0',
                        on ? 'bg-accent border-accent text-white' : 'border-line-strong',
                      )}>
                        {on && <Check size={12} strokeWidth={3} />}
                      </span>
                      <span className="flex-1 min-w-0">
                        <span className="font-medium">GPU #{idx}</span>
                        <span className="text-muted ml-1.5 text-xs">{gpu.name}</span>
                      </span>
                      <span className="text-[11px] text-muted flex-shrink-0">
                        {users.length > 0 ? `占用 ${users.length}` : '空闲'}
                      </span>
                    </button>
                  )
                })}
              </div>
            )}
          </div>
        )}

        {/* 规格（可编辑，按类型预填）+ 存储 */}
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <Input label="CPU (核)" type="number" value={cpu} max={scoped ? caps?.cpu : undefined}
                 onChange={(e) => setCpu(e.target.value)} />
          <Input label="内存 (GB)" type="number" value={mem} max={scoped ? caps?.mem_gib : undefined}
                 onChange={(e) => setMem(e.target.value)} />
          <Input label="存储 (GB)" type="number" value={storage} max={scoped ? caps?.storage_gib : undefined}
                 onChange={(e) => setStorage(e.target.value)} />
        </div>

        {/* 活动标签（可选）：管理员可按 tag 批量给这批 Pod 发额度 */}
        <div>
          <Input label="标签（可选）" value={tag} onChange={(e) => setTag(e.target.value)}
                 placeholder="活动X" hint="用于活动分组；可稍后在 Pod 设置里修改。管理员可按标签批量发放额度。" />
        </div>

        <p data-ux="ux-pods-quota" className="text-xs text-muted">
          {scoped ? `这次最多 CPU ${caps?.cpu ?? '—'} 核、内存 ${caps?.mem_gib ?? '—'} GB、存储 ${caps?.storage_gib ?? '—'} GB。` : '规格可以按这个环境实际需要填写，创建后仍能在设置里改。'}
        </p>
        <div className="flex justify-end gap-2 pt-2">
          <Button variant="secondary" onClick={onClose}>取消</Button>
          <Button onClick={handleCreate} loading={loading} disabled={!canCreate}>创建</Button>
        </div>
      </div>
    </Dialog>
  )
}
