import { Pin, Wind } from 'lucide-react'
import { cn } from '../../lib/cn'

/** Location badge: which cluster node a pod runs on (wz8 / spark / …).
 *  Styled to sit next to <Badge>: same size, padding and default tint.
 *  Pinned pods (nodeSelector in manifest, e.g. GPU pods) get a pin icon;
 *  auto-scheduled pods get a wind icon — the shown node is where the pod
 *  actually landed, not where it was pinned. */
export function NodeTag({
  node,
  actual,
  pinned,
  className,
}: {
  node?: string | null
  /** live k8s nodeName; takes precedence over the static config value */
  actual?: string | null
  pinned?: boolean
  className?: string
}) {
  const n = actual || node || 'wz8'
  const Icon = pinned ? Pin : Wind
  return (
    <span
      title={pinned ? `钉住节点: ${n}` : `自动调度 · 实际节点: ${n}`}
      className={cn(
        'inline-flex items-center gap-1.5 px-2 h-6 font-mono text-xs tnum rounded-xs bg-surface-2 border border-line text-ink-2 whitespace-nowrap',
        className,
      )}
    >
      <Icon size={12} className="opacity-70" strokeWidth={2.2} />
      {n}
    </span>
  )
}
