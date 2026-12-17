import { useSyncExternalStore } from 'react'
import { Pin, Wind } from 'lucide-react'
import { cn } from '../../lib/cn'
import { getSiteConfig, subscribeSiteConfig } from '../../lib/site'

/** Location badge: which cluster node a pod runs on.
 *  Styled to sit next to <Badge>: same size, padding and default tint.
 *  Pinned pods (nodeSelector in manifest, e.g. GPU pods) get a pin icon;
 *  auto-scheduled pods get a wind icon — the shown node is where the pod
 *  actually landed, not where it was pinned. When neither the live node nor
 *  the pod config names a node, fall back to the site's configured default
 *  node or a neutral placeholder instead of a hardcoded machine name. */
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
  const site = useSyncExternalStore(subscribeSiteConfig, getSiteConfig, getSiteConfig)
  const named = actual || node || site.default_node || ''
  const n = named || '—'
  const Icon = pinned ? Pin : Wind
  const title = !named
    ? '节点未上报'
    : pinned
      ? `钉住节点: ${n}`
      : `自动调度 · 实际节点: ${n}`
  return (
    <span
      title={title}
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
