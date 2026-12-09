import { cn } from '@/lib/cn'

interface FilterBarProps {
  /** 「N 个 Pod / 共 X 条」类尾注,统一右对齐 mono 口径 */
  stats?: { label: string; value: string | number }[]
  /** 各页原有搜索 Input/筛选/刷新按钮原样搬入,不改其内部 */
  children?: React.ReactNode
  onboardingTarget?: string
  className?: string
}

/** LIST 原型工具行:≥44px 触控兜底,flex-wrap 换行(手机不横拖)。 */
export default function FilterBar({ stats, children, onboardingTarget, className }: FilterBarProps) {
  return (
    <div
      data-onboarding-target={onboardingTarget}
      className={cn('flex min-h-[44px] min-w-0 flex-wrap items-center gap-2', className)}
    >
      {stats?.map((s) => (
        <span key={s.label} className="text-meta text-muted whitespace-nowrap">
          {s.label} <span className="text-num font-mono tnum text-ink">{s.value}</span>
        </span>
      ))}
      {children}
    </div>
  )
}
