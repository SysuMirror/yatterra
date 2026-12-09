import { useCountUp } from '@/hooks/useCountUp'
import { cn } from '@/lib/cn'

interface MetricCardProps {
  icon?: React.ReactNode
  label: string
  value: number | string
  suffix?: string
  /** 0–100; renders an inline usage bar and threshold-tints the value. */
  percent?: number
  /** Force a color; otherwise derived from percent thresholds (neutral by default). */
  color?: 'accent' | 'ok' | 'warn' | 'bad'
  sparkline?: number[]
  /** 'sm' = rail 紧凑格(忽略 sparkline/用量条);默认 'lg' 现有用法零迁移 */
  size?: 'lg' | 'sm'
  className?: string
}

/** Neutral by default — color is earned: amber ≥70, red ≥85. */
function thresholdTone(pct?: number): 'accent' | 'ok' | 'warn' | 'bad' {
  if (pct == null) return 'accent'
  if (pct >= 85) return 'bad'
  if (pct >= 70) return 'warn'
  return 'ok'
}

/** ok 态不上色：accent/ok 一律文字墨色，只有越阈的 warn/bad 才给状态色 */
const valueTone = {
  accent: 'text-ink',
  ok: 'text-ink',
  warn: 'text-warn',
  bad: 'text-bad',
} as const

/** 用量条常态灰墨，越阈才上色 */
const barTone = {
  accent: 'bg-ink-2',
  ok: 'bg-ink-2',
  warn: 'bg-warn',
  bad: 'bg-bad',
} as const

export function MetricCard({ icon, label, value, suffix = '', percent, color, sparkline, size = 'lg', className }: MetricCardProps) {
  const tone = color ?? thresholdTone(percent)
  const isNum = typeof value === 'number'
  const animated = useCountUp(isNum ? (value as number) : 0, {
    duration: 400,
    decimals: isNum && (value as number) % 1 ? 2 : 0,
  })
  const displayValue = isNum ? animated : (value as string)

  if (size === 'sm') {
    return (
      <div className={cn('flex items-center justify-between gap-2 rounded-xs border border-line bg-surface-2 p-2', className)}>
        <div className="flex items-center gap-1.5 min-w-0">
          {icon && <span className="text-muted flex-shrink-0 flex items-center">{icon}</span>}
          <span className="text-meta truncate text-muted">{label}</span>
        </div>
        <span className={cn('text-num font-mono tnum min-w-0 text-right', percent != null ? valueTone[tone] : undefined)}>
          {displayValue}{suffix}
        </span>
      </div>
    )
  }

  return (
    <div className={cn('flex flex-col gap-1.5 pt-3 border-t border-line', className)}>
      <div className="flex items-center gap-2">
        {icon && <span className="text-muted flex-shrink-0">{icon}</span>}
        <span className="text-xs font-medium text-muted tracking-wide truncate">{label}</span>
      </div>

      <div className="flex items-baseline gap-1 min-w-[3ch]">
        <span className={cn('text-num font-medium tnum', valueTone[tone])}>
          {displayValue}
        </span>
        {suffix && <span className="text-meta text-muted flex-shrink-0">{suffix}</span>}
      </div>

      {percent != null && (
        <div className="h-[3px] rounded-full bg-surface-3 overflow-hidden" role="progressbar" aria-valuenow={Math.round(percent)} aria-valuemin={0} aria-valuemax={100} aria-label={label}>
          <div
            className={cn('h-full rounded-full origin-left transition-transform duration-500 will-change-transform', barTone[tone])}
            style={{ transform: `scaleX(${Math.min(1, Math.max(0, percent / 100))})` }}
          />
        </div>
      )}

      {sparkline && sparkline.length > 1 && (
        <svg className="w-full h-8" viewBox={`0 0 ${sparkline.length - 1} 1`} preserveAspectRatio="none" aria-hidden>
          <polyline
            fill="none"
            stroke="var(--ink-soft)"
            strokeWidth="0.03"
            strokeLinejoin="round"
            points={sparkline.map((v, i) => `${i},${1 - v}`).join(' ')}
          />
        </svg>
      )}
    </div>
  )
}
