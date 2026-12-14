import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Activity, RefreshCw, ScanSearch, ShieldAlert } from 'lucide-react'
import { PatrolPanel } from './PatrolPanel'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { EmptyState } from '@/components/ui/EmptyState'
import { quarantineApi } from '@/lib/security/quarantine'
import { formatDatetime } from '@/lib/format'

const text = (v: unknown) => v == null ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v)
const items = (v: any): any[] => Array.isArray(v) ? v : (v?.items || [])

export function PodInspectionPanel() {
  const qc = useQueryClient()
  const [pod, setPod] = useState('')
  const [severity, setSeverity] = useState('')
  const merged = useQuery({ queryKey: ['pod-security-merged', pod], queryFn: () => quarantineApi.podSecurity(pod), enabled: !!pod, staleTime: 10_000 })
  const quarantine = useQuery({ queryKey: ['pod-quarantine', pod], queryFn: () => quarantineApi.podQuarantine(pod), enabled: !!pod, staleTime: 10_000 })
  // Reuse the existing synchronous podwatch action; merged findings refresh on completion.
  const rescan = useMutation({ mutationFn: () => import('@/api/client').then(({ api }) => api.post(`/pods/${encodeURIComponent(pod)}/profile/scan`, {})), onSuccess: () => qc.invalidateQueries({ queryKey: ['pod-security-merged', pod] }) })
  const findings = items(merged.data?.findings).filter((f) => !severity || f.severity === severity)
  const qs = items(quarantine.data)
  return <div className="space-y-4">
    <PatrolPanel selected={pod} onSelect={setPod} />
    {pod && <Card padding="none" className="scroll-mt-20">
      <div id="pod-merged-filter" className="flex flex-wrap items-center gap-2 border-b border-line p-4">
        <ScanSearch size={16} /><h2 className="font-medium mr-auto">Pod 合并视图 · {pod}</h2>
        <select aria-label="严重级别筛选" value={severity} onChange={(e) => setSeverity(e.target.value)} className="rounded border border-line bg-surface-0 px-2 py-1 text-sm"><option value="">全部级别</option><option value="critical">严重</option><option value="high">高危</option><option value="medium">中危</option><option value="low">低危</option></select>
        <Button size="sm" variant="ghost" disabled={rescan.isPending} onClick={() => rescan.mutate()}><RefreshCw size={14} className="mr-1" />重新巡检</Button>
      </div>
      <div className="space-y-4 p-4">
        {merged.isLoading ? <EmptyState title="读取合并安全画像中" /> : merged.error ? <EmptyState icon={<ShieldAlert size={30} />} title="无法读取安全画像" description={text(merged.error.message)} /> : <>
          {merged.data?.patrol && <section className="space-y-2"><h3 className="text-sm font-medium flex items-center gap-2"><Activity size={14} />巡检画像</h3><div className="grid gap-2 text-sm text-muted sm:grid-cols-2"><p>用途：{text(merged.data.patrol.purpose)}</p><p>最近：{text(merged.data.patrol.summary)}</p><p>风险：{text(merged.data.patrol.risk_level)}</p><p>时间：{merged.data.patrol.last_scan ? formatDatetime(merged.data.patrol.last_scan) : '—'}</p></div>{items(merged.data.patrol.hygiene).map((x, i) => <p key={i} className="text-xs text-warn">{text(x)}</p>)}</section>}
          <section className="space-y-2"><h3 className="text-sm font-medium">静态发现 / 巡逻发现（{findings.length}）</h3>{findings.length ? findings.map((f, i) => <div key={text(f.id || i)} className="flex flex-wrap items-center gap-2 border-b border-line pb-2 text-sm"><Badge variant={f.severity === 'critical' ? 'bad' : f.severity === 'high' ? 'warn' : 'muted'}>{text(f.severity)}</Badge><span>{text(f.title || f.check_id || f.category)}</span><span className="text-xs text-muted">{text(f.location || f.path)}</span></div>) : <EmptyState title="暂无发现" />}</section>
          <section className="space-y-2"><h3 className="text-sm font-medium">隔离状态（{qs.length}）</h3>{qs.length ? qs.map((q) => <div key={q.id} className="flex flex-wrap items-center gap-2 text-sm"><Badge variant={q.status === 'released' ? 'ok' : 'warn'}>{text(q.status)}</Badge><span>{text(q.reason)}</span><span className="text-xs text-muted">gen {text(q.generation)}</span></div>) : <p className="text-sm text-muted">未隔离</p>}</section>
        </>}
        {rescan.error && <p className="text-xs text-bad">{text(rescan.error.message)}</p>}
      </div>
    </Card>}
  </div>
}
