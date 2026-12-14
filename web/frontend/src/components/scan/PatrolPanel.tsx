import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ScanSearch, RefreshCw, Activity, HardDrive, AlertTriangle } from 'lucide-react'
import { MetricCard } from '@/components/domain/MetricCard'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { EmptyState } from '@/components/ui/EmptyState'
import { api } from '@/api/client'
import { formatDatetime } from '@/lib/format'
function asText(v: any, fallback = ''): string { if (v == null) return fallback; if (typeof v === 'string') return v || fallback; if (typeof v === 'number' || typeof v === 'boolean') return String(v); try { return JSON.stringify(v) } catch { return fallback } }
export function PatrolPanel({ selected, onSelect }: { selected?: string; onSelect?: (pod: string) => void }) {
  const qc = useQueryClient()
  const [q, setQ] = useState('')

  const { data, isLoading, error } = useQuery<any>({
    queryKey: ['patrol', q],
    queryFn: () => {
      const p = new URLSearchParams()
      if (q) p.set('q', q)
      return api.get(`/security/patrol?${p.toString()}`)
    },
    staleTime: 30_000,
  })

  const scanPod = useMutation({
    mutationFn: (pod: string) => api.post(`/pods/${encodeURIComponent(pod)}/profile/scan`, {}),
    onSuccess: () => {
      // 端点为同步执行，立即刷新一次，再延迟兜底刷新
      qc.invalidateQueries({ queryKey: ['patrol'] })
      setTimeout(() => qc.invalidateQueries({ queryKey: ['patrol'] }), 15_000)
    },
  })

  const pods: any[] = data?.pods || []
  const hygiene = (p: any): string[] => Array.isArray(p.hygiene) ? p.hygiene : []
  const flagged = data?.flagged ?? 0
  const totalHomeGb = Math.round(pods.reduce((a: number, p: any) => a + (p.home_mb || 0), 0) / 1024)

  // 折叠默认态下的可见 Pod 数(纯前端 slice,不删数据,点「展开全部」恢复)
  const [podsExpanded, setPodsExpanded] = useState(false)
  const PODS_LIMIT = 18
  const visiblePods = podsExpanded ? pods : pods.slice(0, PODS_LIMIT)

  return (
    <div className="space-y-4">
      <div id="patrol-overview" className="grid grid-cols-3 gap-3 scroll-mt-20">
        <MetricCard size="sm" icon={<Activity size={15} />} label="巡检 Pod" value={pods.length} color="accent" />
        <MetricCard size="sm" icon={<HardDrive size={15} />} label="home 总量" value={`${totalHomeGb}G`} color={totalHomeGb > 500 ? 'bad' : 'ok'} />
        <MetricCard size="sm" icon={<AlertTriangle size={15} />} label="资源卫生告警" value={flagged} color={flagged ? 'warn' : 'ok'} />
      </div>

      <div className="flex items-center gap-2">
        <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="按 Pod 名过滤…" className="w-56" />
        <Button variant="ghost" size="sm" onClick={() => qc.invalidateQueries({ queryKey: ['patrol'] })}>
          <RefreshCw size={14} className="mr-1" />刷新
        </Button>
        <span className="ml-auto text-sm text-muted tnum">{pods.length} 个 Pod</span>
      </div>

      {error && <p className="text-sm text-bad">{error instanceof Error ? error.message : '巡逻加载失败'}</p>}
      {isLoading ? (
        <EmptyState icon={<ScanSearch size={32} />} title="加载中" description="读取巡检画像…" />
      ) : pods.length === 0 ? (
        <EmptyState icon={<ScanSearch size={32} />} title="暂无巡检数据" description="后台巡检线程尚未建立画像,稍后自动刷新。" />
      ) : (
        <div id="patrol-pods" className="space-y-2 scroll-mt-20">
          {visiblePods.map((p: any) => (
            <Card key={p.pod} padding="none">
              <div className="block hover:bg-surface-2 transition-colors">
              <div className="p-4">
                <div className="flex items-center gap-2 flex-wrap">
                  <button className="font-medium text-ink" onClick={() => onSelect?.(p.pod)}>{p.pod}</button>
                  {p.risk_level && (
                    <Badge variant={p.risk_level === 'high' ? 'bad' : p.risk_level === 'medium' ? 'warn' : 'muted'}>
                      风险 {p.risk_level}
                    </Badge>
                  )}
                  {p.home_mb > 20 * 1024 && <Badge variant="warn" dot>home {Math.round(p.home_mb / 1024)}G</Badge>}
                  {hygiene(p).length === 0 && <Badge variant="ok" dot>卫生 OK</Badge>}
                  <div className="ml-auto flex items-center gap-2">
                    {p.last_scan && <span className="text-xs text-muted">{formatDatetime(p.last_scan)}</span>}
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={scanPod.isPending}
                      title="对该 Pod 立即跑一次巡检"
                      onClick={(e) => { e.preventDefault(); e.stopPropagation(); scanPod.mutate(p.pod) }}
                    >
                      <ScanSearch size={14} className="mr-1" />立即巡检
                    </Button>
                  </div>
                </div>
                {p.purpose && <div className="text-sm text-muted mt-1.5 line-clamp-2">{p.purpose}</div>}
                {p.summary && <div className="text-xs text-muted mt-1 line-clamp-1">最近: {p.summary}</div>}

                {Array.isArray(p.proc_top) && p.proc_top.length > 0 && (
                  <div className="mt-2 text-xs text-muted flex items-center gap-1.5 flex-wrap">
                    <Activity size={12} />
                    {p.proc_top.map((t: any, i: number) => (
                      <span key={i} className="tnum">
                        {asText(t.comm)}({asText(t.cpu)}%)
                      </span>
                    ))}
                    {p.proc_ts && <span className="text-muted/70">· {formatDatetime(p.proc_ts)}</span>}
                  </div>
                )}

                {hygiene(p).length > 0 && (
                  <div className="mt-2 space-y-1">
                    {hygiene(p).map((f: string, i: number) => (
                      <div key={i} className="text-xs text-warn flex items-start gap-1.5">
                        <AlertTriangle size={12} className="mt-0.5 shrink-0" />
                        <span className="break-all">{f}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
              </div>
            </Card>
          ))}
          {!podsExpanded && pods.length > PODS_LIMIT && (
            <div className="flex items-center justify-center pt-1">
              <Button variant="ghost" size="sm" onClick={() => setPodsExpanded(true)}>
                展开全部（{pods.length} 个 Pod）
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

