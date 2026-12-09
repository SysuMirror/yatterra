import { useState, useRef, useMemo } from 'react'
import { Download } from 'lucide-react'
import {
  ResponsiveContainer, BarChart, Bar, XAxis, YAxis, Tooltip, Cell, CartesianGrid,
} from 'recharts'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import FilterBar from '@/components/layout/FilterBar'
import AnchorNav from '@/components/layout/AnchorNav'
import { PageAiAssistant, type PageAiAssistantHandle } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { DataTable, type Column } from '@/components/ui/DataTable'

/** 响应式列扩展(Z2 DataTable 契约): priority/hideBelow/minWidth/mobileLabel, 旧 DataTable 下为无害多余字段 */
type Col<T> = Column<T> & {
  priority?: 'primary' | 'secondary' | 'tertiary'
  hideBelow?: 'lg' | 'xl'
  minWidth?: number
  mobileLabel?: string | null
}
import { SearchBar } from '@/components/ui/SearchBar'
import { Select } from '@/components/ui/Select'
import { actionVariant, useAuditQuery } from './lib'
import { useThemeStore } from '@/stores/theme'
import { formatDatetime } from '@/lib/format'
import { piePalette, chartTooltip, axisTick, gridStroke } from '@/lib/chartColors'

/** 操作类型分布按调色板固定顺序取色；超出槽位的类型并入中性色。 */
const actionColor = (dark: boolean, i: number) =>
  piePalette(dark)[i] ?? (dark ? '#4b5563' : '#c3c2b7')

/** Actors that are subsystems rather than people (audit.record(module=...)). */
const MODULE_ACTORS = new Set(['proxy_map', 'minio_svc', 'db_svc', 'deploys', 'scheduler', 'platform', 'webhook', 'app', 'agent', 'harness', 'subagent', 'system'])

/** 审计表列(响应式预算: 桌面 750, 手机卡片 标题=操作者+操作徽标, 折叠 时间/详情) */
const auditColumns: Col<any>[] = [
  {
    key: 'time', title: '时间', sortable: true, width: '150px',
    minWidth: 150, hideBelow: 'xl', priority: 'secondary', mobileLabel: '时间',
    render: (r: any) => <span className="text-xs text-muted">{formatDatetime(r.ts || r.time)}</span>,
  },
  {
    key: 'actor', title: '操作者', sortable: true, minWidth: 200, priority: 'primary', mobileLabel: null,
    render: (r: any) => {
      const a = r.actor || r.user || '—'
      // Subsystem entries carry the module name as actor and put the
      // real operator in detail as `by=<user>`; render them distinctly.
      const isModule = MODULE_ACTORS.has(a)
      // 人类操作者显示 昵称(sse_序号)，模块名保持原样
      const shown = isModule ? a : (r.actor_label || a)
      return (
        <span className="inline-flex items-center gap-1.5">
          <span className="font-medium">{shown}</span>
          {isModule && <Badge variant="muted" className="text-[10px]">模块</Badge>}
        </span>
      )
    },
  },
  {
    key: 'action', title: '操作', minWidth: 120, priority: 'primary', mobileLabel: null,
    render: (r: any) => {
      const a = r.action || r.type
      return <Badge variant={actionVariant(a)}>{a}</Badge>
    },
  },
  {
    key: 'detail', title: '详情', minWidth: 280, priority: 'secondary', mobileLabel: '详情',
    render: (r: any) => <span className="text-muted text-xs truncate max-w-[300px] block">{r.detail || r.target || '—'}</span>,
  },
]

const LIMIT_OPTIONS = [
  { value: '50', label: '最近 50' },
  { value: '100', label: '最近 100' },
  { value: '200', label: '最近 200' },
  { value: '500', label: '最近 500' },
]

export default function OpsAudit() {
  const dark = useThemeStore((s) => s.resolved) === 'dark'
  const [actor, setActor] = useState('')
  const [action, setAction] = useState('')
  const [dateRange, setDateRange] = useState('')
  const [limit, setLimit] = useState('100')

  const aiRef = useRef<PageAiAssistantHandle>(null)

  const { data, isLoading } = useAuditQuery({ actor, action, dateRange, limit })

  const items = data?.entries ?? []
  const total = data?.total ?? 0
  const visibleItems = Array.isArray(items) ? items : []

  // Compute statistics from current items
  const stats = useMemo(() => {
    const failCount = items.filter((r: any) => {
      const a = (r.action || r.type || '').toLowerCase()
      return a.includes('fail') || a.includes('error') || a.includes('delete')
    }).length
    const loginCount = items.filter((r: any) => (r.action || r.type || '').toLowerCase().includes('login')).length
    const uniqueUsers = new Set(items.map((r: any) => r.actor || r.user)).size

    // Action distribution
    const actionMap = new Map<string, number>()
    for (const r of items) {
      const a = r.action || r.type || 'unknown'
      actionMap.set(a, (actionMap.get(a) || 0) + 1)
    }
    const actionDist = Array.from(actionMap.entries())
      .sort((a, b) => b[1] - a[1])
      .slice(0, 8)
      .map(([name, count]) => ({ name, count }))

    // Hourly heatmap (today only)
    const hourBuckets = Array.from({ length: 24 }, () => 0)
    for (const r of items) {
      const ts = r.ts || r.time
      if (ts) {
        const h = new Date(ts).getHours()
        hourBuckets[h]!++
      }
    }
    const maxHour = Math.max(...hourBuckets, 1)

    return { failCount, loginCount, uniqueUsers, actionDist, hourBuckets, maxHour }
  }, [items])

  const handleSummarize = () => {
    if (!items.length) return
    const lines = items.slice(0, 80).map((r: any) => {
      const ts = formatDatetime(r.ts || r.time)
      return `[${ts}] ${r.action || r.type} (${r.actor_label || r.actor || r.user}) ${r.detail || r.target || ''}`
    })
    const prompt = `以下是平台最近的审计日志(${items.length} 条，已按时间倒序)。请总结：1) 近期主要操作和趋势 2) 是否有异常(登录失败、删除、错误) 3) 值得关注的运维建议。给出简洁中文总结，必要时可以跑 kubectl 等命令核实。\n\n${lines.join('\n')}`
    aiRef.current?.send(prompt)
  }

  const handleExportCsv = () => {
    const header = '时间,操作者,操作,详情'
    const rows = items.map((r: any) =>
      [formatDatetime(r.ts || r.time), r.actor_label || r.actor || r.user, r.action || r.type, (r.detail || r.target || '').replace(/[,\n]/g, ' ')].join(',')
    )
    const csv = [header, ...rows].join('\n')
    const blob = new Blob(['﻿' + csv], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url; a.download = `audit-${new Date().toISOString().slice(0, 10)}.csv`; a.click()
    URL.revokeObjectURL(url)
  }

  const anchorSections = [
    { id: 'audit-stats', label: '统计', count: total, tone: total > 0 ? ('ok' as const) : undefined },
    { id: 'audit-dist', label: '操作分布', count: stats.actionDist.length },
    { id: 'audit-heatmap', label: '活动热力图' },
    { id: 'audit-table', label: '明细', count: total },
  ]

  return (
    <>
      <PageShell
        archetype="report"
        header={
          <PageHeader title="审计日志" description="系统操作审计追踪" count={total > 0 ? `共 ${total} 条` : undefined} doc={{ section: 'ops', item: 0, label: '审计文档' }}>
            <div className="flex items-center gap-2">
              <Button data-ux="ux-audit-export-why" data-onboarding-target="audit-export" variant="secondary" size="sm" disabled={!items.length} title={items.length ? '下载当前筛选结果' : '当前没有可导出的记录'} onClick={handleExportCsv}><Download size={14} /> 导出</Button>
              <Button data-onboarding-target="audit-summarize" variant="secondary" size="sm" disabled={!items.length} onClick={handleSummarize}>让运维助手总结</Button>
              <PageAiAssistant page="audit" ref={aiRef} context={items.length > 0 ? `审计日志: 共 ${total} 条, 当前显示 ${items.length} 条\n最近事件:\n${items.slice(0, 15).map((r: any) => `  ${r.time ?? r.ts ?? ''} ${r.actor_label ?? r.actor ?? '?'} ${r.action ?? ''} ${r.target ?? ''}`).join('\n')}` : ''} />
            </div>
          </PageHeader>
        }
        rail={
          <>
            <div className="glass-card p-3">
              <div className="text-sm font-medium mb-2">报告元信息</div>
              <div className="space-y-1.5">
                <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">事件总数</span><span className="text-num font-mono tnum">{total}</span></div>
                <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">失败/删除</span><span className="text-num font-mono tnum">{stats.failCount}</span></div>
                <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">登录事件</span><span className="text-num font-mono tnum">{stats.loginCount}</span></div>
                <div className="flex items-baseline justify-between gap-2"><span className="text-meta text-muted">活跃用户</span><span className="text-num font-mono tnum">{stats.uniqueUsers}</span></div>
              </div>
            </div>
            <AnchorNav sections={anchorSections} />
          </>
        }
        main={
          <>
            {/* AI Insight */}
            {!isLoading && items.length > 0 && (
              <div data-onboarding-target="audit-insight" className="glass-card p-4 lg:p-5">
                <AiInsightPanel
                  page="audit"
                  title="审计日志洞察"
                  context={`审计日志: 共 ${total} 条, 当前显示 ${items.length} 条\n失败/删除: ${stats.failCount}, 登录: ${stats.loginCount}, 活跃用户: ${stats.uniqueUsers}\n操作分布: ${stats.actionDist.map(a => `${a.name}(${a.count})`).join(', ')}\n最近事件:\n${items.slice(0, 20).map((r: any) => `  ${r.time ?? r.ts ?? ''} ${r.actor_label ?? r.actor ?? '?'} ${r.action ?? ''} ${r.target ?? r.detail ?? ''}`).join('\n')}`}
                />
              </div>
            )}

            {/* Stats summary —— 吸收进 FilterBar 工具行(audit-stats target 保留) */}
            <div id="audit-stats" className="scroll-mt-20">
            <FilterBar
              onboardingTarget="audit-stats"
              stats={[
                { label: '事件总数', value: total },
                { label: '失败/删除', value: stats.failCount },
                { label: '登录事件', value: stats.loginCount },
                { label: '活跃用户', value: stats.uniqueUsers },
              ]}
            />
            </div>

            {/* Action type distribution */}
            {stats.actionDist.length > 0 && (
              <SectionHeader id="audit-dist" title="操作类型分布" onboardingTarget="audit-dist" meta={`${stats.actionDist.length} 类`}>
                <div className="h-40">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart data={stats.actionDist} layout="vertical" margin={{ top: 4, right: 16, bottom: 0, left: 80 }}>
                      <CartesianGrid stroke={gridStroke(dark)} horizontal={false} />
                      <XAxis type="number" tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} />
                      <YAxis type="category" dataKey="name" tick={{ fontSize: 11, fill: axisTick(dark) }} tickLine={false} axisLine={false} width={76} />
                      <Tooltip {...chartTooltip(dark)} />
                      <Bar dataKey="count" radius={[0, 4, 4, 0]} isAnimationActive={false}>
                        {stats.actionDist.map((_: any, i: number) => (
                          <Cell key={i} fill={actionColor(dark, i)} />
                        ))}
                      </Bar>
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              </SectionHeader>
            )}

            {/* Hourly heatmap */}
            {stats.maxHour > 0 && (
              <SectionHeader id="audit-heatmap" title="24 小时活动热力图" onboardingTarget="audit-heatmap">
                <div className="flex gap-0.5">
                  {stats.hourBuckets.map((count, h) => {
                    const intensity = count / stats.maxHour
                    const bg = intensity === 0
                      ? 'bg-surface-2'
                      : intensity > 0.75
                        ? 'bg-ink'
                        : intensity > 0.5
                          ? 'bg-ink-2'
                          : intensity > 0.25
                            ? 'bg-line-strong'
                            : 'bg-surface-3'
                    return (
                      <div
                        key={h}
                        className={`flex-1 ${bg} rounded-xs h-8 flex items-end justify-center`}
                        title={`${h}:00 — ${count} 事件`}
                      >
                        <span className="text-[8px] text-muted mb-0.5">{h}</span>
                      </div>
                    )
                  })}
                </div>
              </SectionHeader>
            )}

            {/* Filters */}
            <div className="flex min-h-[44px] min-w-0 flex-wrap items-center gap-2">
              <SearchBar onboardingTarget="audit-search" value={actor} onChange={(v) => { setActor(v) }} placeholder="搜索操作者..." className="max-w-xs" />
              <Select
                onboardingTarget="audit-action"
                value={action}
                onChange={(v) => { setAction(v) }}
                options={[
                  { value: '', label: '全部操作' },
                  { value: 'pod.create', label: '创建 Pod' },
                  { value: 'pod.delete', label: '删除 Pod' },
                  { value: 'pod.start', label: '启动 Pod' },
                  { value: 'pod.stop', label: '停止 Pod' },
                  { value: 'user.login', label: '登录' },
                  { value: 'user.create', label: '创建用户' },
                ]}
                className="w-[140px] max-w-full min-w-0"
              />
              <Select
                onboardingTarget="audit-range"
                value={dateRange}
                onChange={(v) => { setDateRange(v) }}
                options={[
                  { value: '', label: '全部时间' },
                  { value: 'today', label: '今天' },
                  { value: '7d', label: '最近 7 天' },
                ]}
                className="w-[130px] max-w-full min-w-0"
              />
              <Select
                onboardingTarget="audit-limit"
                value={limit}
                onChange={(v) => { setLimit(v) }}
                options={LIMIT_OPTIONS}
                className="w-[120px] max-w-full min-w-0"
              />
            </div>

            {/* Audit table */}
            <section id="audit-table" data-onboarding-target="audit-table" className="glass-card p-4 scroll-mt-20">
              <DataTable
                columns={auditColumns}
                {...({
                  // 手机卡片头: 操作者 + 操作徽标 拼接(列预算 E); 旧 DataTable 忽略此 prop
                  cardTitle: (r: any) => {
                    const a = r.actor || r.user || '—'
                    const shown = MODULE_ACTORS.has(a) ? a : (r.actor_label || a)
                    return (
                      <span className="inline-flex items-center gap-1.5 min-w-0">
                        <span className="truncate">{shown}</span>
                        <Badge variant={actionVariant(r.action || r.type)}>{r.action || r.type}</Badge>
                      </span>
                    )
                  },
                } as any)}
                data={visibleItems}
                keyFn={(r: any) => r.id || r.time || Math.random().toString()}
                empty={<p className="text-sm text-muted text-center py-8">暂无审计记录</p>}
              />
            </section>

            {total > 0 && (
              <div data-onboarding-target="audit-count" className="flex items-center px-1">
                <span className="text-sm text-muted">
                  共 {total} 条
                </span>
              </div>
            )}
          </>
        }
      />
    </>
  )
}
