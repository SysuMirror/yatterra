import { ChevronDown } from 'lucide-react'
import { cn } from '@/lib/cn'

interface SectionHeaderProps {
  /** 锚点 id(REPORT scroll-spy/深链);组件在 section 上加 scroll-mt-20 */
  id?: string
  title: string
  /** 右侧计数/副注 */
  meta?: React.ReactNode
  /** 右侧按钮组(sm 尺寸) */
  actions?: React.ReactNode
  /** 默认 false;true 时包 <details> 折叠 */
  collapsible?: boolean
  /** collapsible 时默认展开态,默认 true。含 data-onboarding-target 的 section 必须 true */
  defaultOpen?: boolean
  /** 透传为 section 上的 data-onboarding-target */
  onboardingTarget?: string
  className?: string
  children?: React.ReactNode
}

/** 全站唯一 section 形制:glass-card 容器 + text-title 标题 + 右对齐 mono 计数。
 * section 间距由父容器(PageShell gap-6)提供,header 与内容间距固定 16px。 */
export default function SectionHeader({
  id,
  title,
  meta,
  actions,
  collapsible = false,
  defaultOpen = true,
  onboardingTarget,
  className,
  children,
}: SectionHeaderProps) {
  const sectionCls = cn('glass-card p-4 lg:p-5 scroll-mt-20', className)

  if (!collapsible) {
    return (
      <section id={id} data-onboarding-target={onboardingTarget} className={sectionCls}>
        <header className="mb-4 flex items-center justify-between gap-3 min-w-0">
          <h2 className="text-title font-semibold shrink-0">{title}</h2>
          <div className="ml-auto flex items-center gap-2 text-meta text-muted min-w-0">
            {meta && <span className="font-mono tnum min-w-0 truncate">{meta}</span>}
            {actions}
          </div>
        </header>
        {children}
      </section>
    )
  }

  return (
    <section id={id} data-onboarding-target={onboardingTarget} className={sectionCls}>
      <details open={defaultOpen} className="group">
        <summary className="flex cursor-pointer list-none items-center justify-between gap-3 min-w-0 [&::-webkit-details-marker]:hidden">
          <h2 className="text-title font-semibold shrink-0">{title}</h2>
          <div className="ml-auto flex items-center gap-2 text-meta text-muted min-w-0">
            {meta && <span className="font-mono tnum min-w-0 truncate">{meta}</span>}
            {actions}
            <ChevronDown
              size={14}
              className="transition-transform group-open:rotate-180"
              aria-hidden
            />
          </div>
        </summary>
        <div className="mt-4">{children}</div>
      </details>
    </section>
  )
}
