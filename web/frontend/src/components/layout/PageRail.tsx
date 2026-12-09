import { cn } from '@/lib/cn'

interface PageRailProps {
  /** rail 内各段(紧凑小卡 glass-card p-3,段间 gap-4 由本组件提供) */
  children: React.ReactNode
  /** 默认 true;REPORT 左导航同款粘性。粘性只 lg: 起,参照 main 滚动容器 */
  sticky?: boolean
  className?: string
}

/** 主列旁的窄栏容器:粘性 + 内滚 + overscroll-contain 防触屏劫持滚轮。
 * min-w-0 必在——防内部宽表撑破外层 grid。 */
export default function PageRail({ children, sticky = true, className }: PageRailProps) {
  return (
    <aside
      className={cn(
        'flex min-w-0 flex-col gap-4',
        sticky !== false && 'lg:sticky lg:top-2 lg:max-h-[calc(100dvh-7rem)] lg:overflow-y-auto overscroll-contain pb-2',
        className,
      )}
    >
      {children}
    </aside>
  )
}
