import { useQuery } from '@tanstack/react-query'
import { ResponsiveContainer, PieChart, Pie, Cell, Tooltip } from 'recharts'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Progress } from '@/components/ui/Progress'
import { StatusBanner } from '@/components/ui/Banner'
import { api } from '@/api/client'
import { formatBytes } from '@/lib/format'
import { chartTooltip, otherColor, piePalette } from '@/lib/chartColors'
import { useThemeStore } from '@/stores/theme'

type Num = number | null
interface Service {
  name: string; status: string; node: string | null; error_code: string | null
  resources: { cpu_request_cores: Num; cpu_limit_cores: Num; memory_request_bytes: Num; memory_limit_bytes: Num }
  live: { cpu_cores: Num; memory_working_set_bytes: Num }
  logical: { used_bytes: Num; total_bytes: Num; detail: string | null }
}
interface HostStorage { node: string; mount: string; total_bytes: Num; used_bytes: Num; available_bytes: Num }
interface CapacityData { generated_at: string | null; services: Service[]; host_storage: HostStorage[]; warnings: string[] }
const known = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0
const ratio = (a: Num, b: Num): Num => known(a) && known(b) && b > 0 ? a / b * 100 : null
const bytes = (v: Num) => v == null ? '未知' : formatBytes(v)
const pct = (v: Num) => v == null ? '未知' : `${v.toFixed(0)}%`
const cores = (v: Num) => v == null ? '未知' : `${v.toFixed(2)} 核`

export function useServiceCapacity() {
  return useQuery<CapacityData>({ queryKey: ['infra-platform-capacity'], queryFn: () => api.get('/infra/platform-capacity'), refetchInterval: 30_000 })
}

export function CapacityNotice() {
  const { data, error } = useServiceCapacity()
  if (error) return <StatusBanner tone="bad">容量数据加载失败，显示已有数据（如有）。</StatusBanner>
  if (data?.warnings?.length) return <StatusBanner tone="warn">部分容量数据暂不可用：{data.warnings.join('、')}</StatusBanner>
  return null
}

export function DatabaseCapacity() {
  const { data, isLoading, error } = useServiceCapacity()
  const names = ['mysql', 'postgres', 'redis', 'clickhouse', 'kafka', 'qdrant']
  const services = (data?.services ?? []).filter(s => names.includes(s.name))
  if (isLoading) return <p className="text-sm text-muted">正在读取服务容量…</p>
  if (error || !services.length) return <p className="text-sm text-muted">暂无数据库与消息服务容量数据。</p>
  return <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
    {services.map(s => <Card key={s.name} padding="lg">
      <div className="flex items-center gap-2 mb-3"><h3 className="font-mono text-sm font-semibold">{s.name}</h3><Badge variant={s.status === 'healthy' ? 'ok' : 'bad'} dot>{s.status === 'healthy' ? '正常' : '异常'}</Badge>{s.node && <span className="text-xs text-muted ml-auto">{s.node}</span>}</div>
      <div className="flex justify-between text-xs text-muted mb-1"><span>实时内存 / 上限</span><span className="tnum">{bytes(s.live.memory_working_set_bytes)} / {bytes(s.resources.memory_limit_bytes)} · {pct(ratio(s.live.memory_working_set_bytes, s.resources.memory_limit_bytes))}</span></div>
      {ratio(s.live.memory_working_set_bytes, s.resources.memory_limit_bytes) == null ? <p className="text-xs text-muted mb-3">用量未知</p> : <Progress value={ratio(s.live.memory_working_set_bytes, s.resources.memory_limit_bytes)!} size="sm" color={(ratio(s.live.memory_working_set_bytes, s.resources.memory_limit_bytes) ?? 0) >= 85 ? 'bad' : 'accent'} className="mb-3" />}
      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
        <div><dt className="text-muted">CPU 请求 / 上限</dt><dd className="tnum">{cores(s.resources.cpu_request_cores)} / {cores(s.resources.cpu_limit_cores)}</dd></div>
        <div><dt className="text-muted">实时 CPU</dt><dd className="tnum">{cores(s.live.cpu_cores)}</dd></div>
        <div><dt className="text-muted">内存请求</dt><dd className="tnum">{bytes(s.resources.memory_request_bytes)}</dd></div>
        <div><dt className="text-muted">{s.name === 'redis' ? '内存用量 / maxmemory' : '逻辑存储'}</dt><dd className="tnum">{bytes(s.logical.used_bytes)} / {bytes(s.logical.total_bytes)}</dd></div>
      </dl>
    </Card>)}
  </div>
}

export function HostStorageCapacity() {
  const { data } = useServiceCapacity()
  const dark = useThemeStore((s) => s.resolved) === 'dark'
  const colors = piePalette(dark)
  const disks = data?.host_storage ?? []
  const slices = disks.flatMap((d, i) => [
    { name: `${d.node} · 已用`, value: known(d.used_bytes) ? d.used_bytes : 0, color: colors[i % colors.length] },
    { name: `${d.node} · 可用`, value: known(d.available_bytes) ? d.available_bytes : 0, color: otherColor(dark) },
  ]).filter(s => s.value > 0)
  const total = disks.reduce<Num>((sum, d) => sum === null || !known(d.used_bytes) || !known(d.available_bytes) ? null : sum + d.used_bytes + d.available_bytes, 0)
  return <div className="space-y-4">
    <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
      {disks.map(d => <Card key={`${d.node}-${d.mount}`} padding="lg">
        <div className="flex items-center justify-between mb-2"><h3 className="text-sm font-semibold">{d.node}</h3><span className="text-xs font-mono text-muted">{d.mount}</span></div>
        <p className="text-xs text-muted mb-2">已用 {bytes(d.used_bytes)} / 总量 {bytes(d.total_bytes)} · 可用 {bytes(d.available_bytes)} · {pct(ratio(d.used_bytes, d.total_bytes))}</p>
        {ratio(d.used_bytes, d.total_bytes) == null ? <p className="text-xs text-muted">使用率未知</p> : <Progress value={ratio(d.used_bytes, d.total_bytes)!} color={(ratio(d.used_bytes, d.total_bytes) ?? 0) >= 85 ? 'bad' : 'accent'} />}
      </Card>)}
      <Card padding="lg"><h3 className="text-sm font-semibold mb-3">宿主磁盘已用 / 可用</h3>
        {slices.length ? <div className="h-[220px]"><ResponsiveContainer width="100%" height="100%"><PieChart><Pie data={slices} dataKey="value" nameKey="name" innerRadius="60%" outerRadius="90%" paddingAngle={1.5} isAnimationActive={false}>{slices.map((s, i) => <Cell key={i} fill={s.color} />)}</Pie><Tooltip {...chartTooltip(dark)} formatter={(v: any, n: any) => [formatBytes(Number(v)), n]} /></PieChart></ResponsiveContainer></div> : <p className="text-sm text-muted">暂无宿主存储数据。</p>}
        <p className="text-xs text-muted mt-2">合计 {bytes(total)}；同一节点的共享文件系统只计一次。</p>
      </Card>
    </div>
  </div>
}
