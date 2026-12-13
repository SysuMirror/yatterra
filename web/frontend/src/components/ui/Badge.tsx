import { cn } from '@/lib/cn'

type Variant = 'default' | 'ok' | 'warn' | 'bad' | 'accent' | 'muted'

interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  variant?: Variant
  dot?: boolean
  children: React.ReactNode
  className?: string
}

const variants: Record<Variant, string> = {
  default: 'bg-surface-2 text-ink-2',
  ok: 'bg-ok-bg text-ok',
  warn: 'bg-warn-bg text-warn',
  bad: 'bg-bad-bg text-bad',
  accent: 'bg-surface-2 text-ink-2', // accent 装饰已收权, API 兼容映射为 default
  muted: 'bg-surface-2 text-muted',
}

export function Badge({ variant = 'default', dot, children, className, ...rest }: BadgeProps) {
  return (
    <span
      {...rest}
      className={cn(
        'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-xs text-xs font-medium tnum',
        variants[variant],
        className,
      )}
    >
      {dot && <span className="status-dot" aria-hidden />}
      {children}
    </span>
  )
}
