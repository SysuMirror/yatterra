import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ResponsiveContainer, BarChart, Bar, XAxis, YAxis, Tooltip, Legend, CartesianGrid } from 'recharts'
import { Cpu, Download, Gauge, HardDrive, MemoryStick, Receipt, Zap } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { MetricCard } from '@/components/domain/MetricCard'
import { Card } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { DataTable } from '@/components/ui/DataTable'
import { SkeletonCard } from '@/components/ui/Skeleton'
import { billingApi, type BillingRange, type BillingBucket } from '@/api/billing'
import { useThemeStore } from '@/stores/theme'
import { chartTooltip, axisTick, gridStroke, seriesColor } from '@/lib/chartColors'

const RANGES: { key: BillingRange; label: string }[] = [
  { key: '24h', label: '24 小时' },
  { key: '7d', label: '7 天' },
  { key: '30d', label: '30 天' },
]
const BUCKETS: { key: BillingBucket; label: string }[] = [
  { key: 'hour', label: '按小时' },
  { key: 'day', label: '按天' },
]
const BILLING_RANGE_KEY = 'ux-ops-billing-range'

function storedBillingRange(): BillingRange {
  try {
    const saved = sessionStorage.getItem(BILLING_RANGE_KEY)
    if (saved && RANGES.some((r) => r.key === saved)) return saved as BillingRange
  } catch {
    /* ignore */
  }
  return '7d'
}

function bucketLabel(ts: number, bucket: string): string {
  const d = new Date(ts * 1000)
  if (bucket === 'day') return `${d.getMonth() + 1}/${d.getDate()}`
  return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}h`
}

/** 平台计费总览 —— 按组核时/卡时账单（管理员）。 */
export default function OpsBilling() {
  const dark = useThemeStore((s) => s.resolved) === 'dark'
  const [range, setRange] = useState<BillingRange>(storedBillingRange)
  const [bucket, setBucket] = useState<BillingBucket>('day')
  const chooseRange = (key: BillingRange) => {
    setRange(key)
    try { sessionStorage.setItem(BILLING_RANGE_KEY, key) } catch { /* ignore */ }
  }

  const { data, isLoading } = useQuery({
    queryKey: ['billing-summary', range, bucket],
    queryFn: () => billingApi.summary(range, bucket),
    staleTime: 60_000,
    retry: false,
  })

  const t = data?.totals
  const series = (data?.series ?? []).map((r) => ({ ...r, label: bucketLabel(r.bucket_start, bucket) }))
  const chartSeries = series
  const perGroup = data?.per_group ?? []

  // 给 AI 助手的页面上下文摘要（顶部浪费核时 Top 5）。
  const aiContext = t
    ? `计费区间 ${range} · ${bucket === 'day' ? '按天' : '按小时'}\n` +
      `总计: 实测 ${t.core_hours.toFixed(2)} 核时, 申请 ${t.request_core_hours.toFixed(2)} 核时, ` +
      `利用率 ${t.cpu_utilization == null ? '—' : (t.cpu_utilization * 100).toFixed(1) + '%'}, 算力卡时 ${t.compute_card_hours.toFixed(2)}\n` +
      `内存 ${t.mem_gib_hours.toFixed(2)} GiB·h, 存储(目录) ${t.storage_home_gib_hours.toFixed(2)} GiB·h, ` +
      `存储(桶) ${t.storage_minio_gib_hours.toFixed(2)} GiB·h\n` +
      `浪费核时 Top:\n` +
      [...perGroup].sort((a, b) => b.gap_core_hours - a.gap_core_hours).slice(0, 5)
        .map((r) => `  ${r.group_name} 实测 ${r.core_hours.toFixed(2)} 申请 ${r.request_core_hours.toFixed(2)} 浪费 ${r.gap_core_hours.toFixed(2)}`).join('\n')
    : ''

  const exportCsv = () => {
    const header = '组,实测核时,申请核时,浪费核时,GPU显存GiB·h,算力卡时,内存GiB·h,存储目录GiB·h,存储桶GiB·h'
    const body = perGroup.map((r) =>
      [r.group_name, r.core_hours, r.request_core_hours, r.gap_core_hours, r.gpu_mem_gib_hours, r.compute_card_hours, r.mem_gib_hours, r.storage_home_gib_hours, r.storage_minio_gib_hours].join(','))
    const csv = [header, ...body].join('\n')
    const blob = new Blob(['﻿' + csv], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url; a.download = `billing-${range}-${new Date().toISOString().slice(0, 10)}.csv`; a.click()
    URL.revokeObjectURL(url)
  }

  return (
    <>
      <PageHeader
        title="用量"
        description="按核时 / 卡时统计各组资源用量，仅统计不扣费。"
        count={perGroup.length > 0 ? `${perGroup.length} 个组` : undefined}
        doc={{ section: 'ops', item: 3, label: '计费说明' }}
      >
        <PageAiAssistant page="billing" context={aiContext} />
        <Button variant="secondary" size="sm" disabled={!perGroup.length} onClick={exportCsv}><Download size={14} /> 导出</Button>
      </PageHeader>

      <div data-ux="ux-billing-range-memory" className="flex items-center gap-1.5 mb-4 flex-wrap">
        {RANGES.map((r) => (
          <button key={r.key} type="button" onClick={() => chooseRange(r.key)}
            data-assistant-control={`billing-range-${r.key}`}
            data-assistant-label={`计费区间 ${r.label}`}
            data-assistant-actions="inspect click"
            aria-pressed={range === r.key}
            className={'px-3 py-1.5 rounded-md text-xs font-medium transition-colors ' +
              (range === r.key ? 'bg-accent-light text-accent-link' : 'text-muted hover:text-ink hover:bg-surface-2')}>
            {r.label}
          </button>
        ))}
        <span className="mx-1 text-muted/40">|</span>
        {BUCKETS.map((b) => (
          <button key={b.key} type="button" onClick={() => setBucket(b.key)}
            data-assistant-control={`billing-bucket-${b.key}`}
            data-assistant-label={`汇总粒度 ${b.label}`}
            data-assistant-actions="inspect click"
            aria-pressed={bucket === b.key}
            className={'px-3 py-1.5 rounded-md text-xs font-medium transition-colors ' +
              (bucket === b.key ? 'bg-accent-light text-accent-link' : 'text-muted hover:text-ink hover:bg-surface-2')}>
            {b.label}
          </button>
        ))}
      </div>

      {isLoading ? (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3"><SkeletonCard /><SkeletonCard /><SkeletonCard /><SkeletonCard /></div>
      ) : (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3 mb-3">
            <MetricCard icon={<Cpu size={15} className="text-muted" />} label="实测核时" value={(t?.core_hours ?? 0).toFixed(2)} suffix="核时" />
            <MetricCard icon={<Cpu size={15} className="text-muted" />} label="申请核时" value={(t?.request_core_hours ?? 0).toFixed(2)} suffix="核时" />
            <MetricCard icon={<Gauge size={15} className="text-ok" />} label="整体利用率"
              value={t?.cpu_utilization == null ? '—' : (t.cpu_utilization * 100).toFixed(1)} suffix="%"
              percent={t?.cpu_utilization == null ? undefined : t.cpu_utilization * 100} />
            <MetricCard icon={<Zap size={15} className="text-muted" />} label="算力卡时" value={(t?.compute_card_hours ?? 0).toFixed(2)} suffix="卡时" />
          </div>

          <div className="flex items-center gap-3 mb-6 text-xs text-muted flex-wrap">
            <span className="inline-flex items-center gap-1"><MemoryStick size={12} />内存 {(t?.mem_gib_hours ?? 0).toFixed(2)} GiB·h</span>
            <span className="inline-flex items-center gap-1"><HardDrive size={12} />目录 {(t?.storage_home_gib_hours ?? 0).toFixed(2)} GiB·h</span>
            <span>桶 {(t?.storage_minio_gib_hours ?? 0).toFixed(2)} GiB·h</span>
            <span>配额 {(t?.storage_quota_gib_hours ?? 0).toFixed(2)} GiB·h</span>
          </div>

          <Card padding="lg" className="mb-6">
            <div className="flex items-center gap-2 mb-3">
              <Receipt size={15} className="text-muted" />
              <h2 className="text-title font-semibold">平台核时走势：实测 vs 申请</h2>
            </div>
            {chartSeries.length === 0 ? (
              <p className="text-sm text-muted py-10 text-center">该区间暂无用量记录</p>
            ) : (
              <div className="h-64">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={chartSeries} margin={{ top: 4, right: 12, bottom: 0, left: 0 }}>
                    <CartesianGrid stroke={gridStroke(dark)} vertical={false} />
                    <XAxis dataKey="label" tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} minTickGap={20} />
                    <YAxis tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} width={48} />
                    <Tooltip {...chartTooltip(dark)} formatter={(v: any) => `${Number(v).toFixed(2)} 核时`} />
                    <Legend wrapperStyle={{ fontSize: 11 }} />
                    <Bar dataKey="core_hours" name="实测核时" fill={seriesColor(dark, 0)} radius={[3, 3, 0, 0]} isAnimationActive={false} />
                    <Bar dataKey="request_core_hours" name="申请核时" fill={seriesColor(dark, 1)} radius={[3, 3, 0, 0]} isAnimationActive={false} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            )}
          </Card>

          <Card padding="none">
            <DataTable
              columns={[
                { key: 'group_name', title: '组', sortable: true, width: 'minmax(140px, 2fr)', priority: 'primary', render: (r: any) => <span className="font-medium text-sm">{r.group_name}</span> },
                { key: 'core_hours', title: '核时', sortable: true, width: '150px', minWidth: 150, priority: 'primary', mobileLabel: '核时', render: (r: any) => (
                  <span className="flex flex-col leading-tight">
                    <span className="font-mono text-xs tnum">{r.core_hours.toFixed(3)}</span>
                    <span className="font-mono text-[10px] tnum text-muted">申 {r.request_core_hours.toFixed(2)} · 浪 <span className={r.gap_core_hours > 0 ? 'text-warn' : ''}>{r.gap_core_hours.toFixed(2)}</span></span>
                  </span>
                ) },
                { key: 'cpu_utilization', title: '利用率', sortable: true, width: '80px', minWidth: 80, priority: 'primary', render: (r: any) => <span className="font-mono text-xs">{r.cpu_utilization == null ? '—' : `${(r.cpu_utilization * 100).toFixed(0)}%`}</span> },
                { key: 'gpu_mem_gib_hours', title: 'GPU', sortable: true, width: '130px', minWidth: 130, priority: 'secondary', render: (r: any) => (
                  <span className="flex flex-col leading-tight">
                    <span className="font-mono text-xs tnum">{r.gpu_mem_gib_hours.toFixed(3)} GiB·h</span>
                    <span className="font-mono text-[10px] tnum text-muted">{r.compute_card_hours.toFixed(3)} 卡时</span>
                  </span>
                ) },
                { key: 'mem_gib_hours', title: '内存', sortable: true, width: '90px', minWidth: 90, hideBelow: 'lg', priority: 'secondary', render: (r: any) => <span className="font-mono text-xs tnum">{r.mem_gib_hours.toFixed(3)}</span> },
                { key: 'storage', title: '存储', width: '120px', minWidth: 120, hideBelow: 'xl', priority: 'secondary', render: (r: any) => (
                  <span className="flex flex-col leading-tight">
                    <span className="font-mono text-xs tnum">{r.storage_home_gib_hours.toFixed(3)}</span>
                    <span className="font-mono text-[10px] tnum text-muted">{r.storage_minio_gib_hours.toFixed(3)}</span>
                  </span>
                ) },
              ]}
              data={perGroup}
              keyFn={(r: any) => r.group_name}
              empty={<p className="text-sm text-muted py-12 text-center">该区间暂无用量记录</p>}
            />
          </Card>
        </>
      )}
    </>
  )
}
