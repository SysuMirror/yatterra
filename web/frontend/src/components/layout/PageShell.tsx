import { cn } from '@/lib/cn'
import PageRail from './PageRail'

type Archetype = 'hub-left' | 'hub-right' | 'list' | 'list-two-col' | 'detail' | 'report'

interface PageShellProps {
  archetype: Archetype
  /** PageHeader 实例原样传入(组件自身 mb-6 不动,壳不再加间距) */
  header?: React.ReactNode
  /** 主列内容 */
  main: React.ReactNode
  /** hub-* 与 detail 必填;report 传左导航;list 可省 */
  rail?: React.ReactNode
  className?: string
}

/**
 * 页面统一外壳:收口 content-max(--content-max:1200px,1440 视口内容 1140 无变化)
 * 与四原型 grid(HUB/LIST/DETAIL/REPORT)。≥1024 起分栏,<1024 一切 grid 回单列,
 * <768 完全不写容器改动。所有 grid 子容器 min-w-0 由本组件保证。
 */
export default function PageShell({ archetype, header, main, rail, className }: PageShellProps) {
  const rootCls = cn(
    'mx-auto flex w-full min-w-0 flex-col gap-6',
    'max-w-[var(--content-max)]',
    className,
  )

  let grid: React.ReactNode
  switch (archetype) {
    case 'hub-left':
      // md:(768~1023)=窄桌面单列: 主列在前 rail 在后; lg:(1024+)恢复源序分栏; 3xl:(1920+) rail 340
      grid = (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[300px_minmax(0,1fr)] lg:items-start xl:grid-cols-[320px_minmax(0,1fr)] 3xl:grid-cols-[340px_minmax(0,1fr)]">
          <PageRail className="md:order-2 lg:order-none">{rail}</PageRail>
          <div className="flex min-w-0 flex-col gap-6 md:order-1 lg:order-none">{main}</div>
        </div>
      )
      break
    case 'hub-right':
      grid = (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[minmax(0,1fr)_300px] lg:items-start xl:grid-cols-[minmax(0,1fr)_320px] 3xl:grid-cols-[minmax(0,1fr)_340px]">
          <PageRail className="md:order-2 lg:order-2">{rail}</PageRail>
          <div className="flex min-w-0 flex-col gap-6 md:order-1 lg:order-1">{main}</div>
        </div>
      )
      break
    case 'detail':
      grid = (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[minmax(0,1fr)_300px] lg:items-start xl:grid-cols-[minmax(0,1fr)_320px] 3xl:grid-cols-[minmax(0,1fr)_340px]">
          <div className="flex min-w-0 flex-col gap-6 md:order-1 lg:order-none">{main}</div>
          <PageRail className="md:order-2 lg:order-none">{rail}</PageRail>
        </div>
      )
      break
    case 'report':
      // 唯一例外: 页内导航, 掉下方会先滚过全部报告才见目录, rail 保持主列上方(md: 不加 order); 2xl:(1440+) 导航 240
      grid = (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[220px_minmax(0,1fr)] lg:items-start 2xl:grid-cols-[240px_minmax(0,1fr)]">
          <PageRail>{rail}</PageRail>
          <div className="flex min-w-0 flex-col gap-6">{main}</div>
        </div>
      )
      break
    case 'list-two-col':
      grid = (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[repeat(auto-fit,minmax(420px,1fr))] lg:items-start [&>*]:min-w-0">
          {main}
        </div>
      )
      break
    case 'list':
    default:
      grid = <div className="flex min-w-0 flex-col gap-6">{main}</div>
      break
  }

  return (
    <div className={rootCls}>
      {/* PageHeader 自带 mb-6(全站锚+onboarding 定位,不许动);壳的 gap-6 会叠加成 48px,
          用 -mb-6 抵消,壳对 header 不再加间距——header→内容净间距 24px(gap-6)。 */}
      {header && <div className="-mb-6">{header}</div>}
      {grid}
    </div>
  )
}
