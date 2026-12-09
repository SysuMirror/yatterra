import { ShieldAlert, AlertTriangle, Shield, ShieldCheck } from 'lucide-react'
import { MetricCard } from './MetricCard'

/** 严重度四卡（严重/高危/中危/低危）：静态巡检与 ARTEX 渗透面板共用。 */
export function SeverityCards({ bySev }: { bySev: Record<string, number> }) {
  return (
    <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
      <MetricCard icon={<ShieldAlert size={15} />} label="严重" value={bySev.critical ?? 0} color="bad" />
      <MetricCard icon={<AlertTriangle size={15} />} label="高危" value={bySev.high ?? 0} color="warn" />
      <MetricCard icon={<Shield size={15} />} label="中危" value={bySev.medium ?? 0} color="accent" />
      <MetricCard icon={<ShieldCheck size={15} />} label="低危" value={bySev.low ?? 0} color="ok" />
    </div>
  )
}
