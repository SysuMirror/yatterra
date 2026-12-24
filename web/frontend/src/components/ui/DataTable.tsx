import { Fragment, useRef, useState, useMemo } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { ChevronUp, ChevronDown, ChevronsUpDown, ChevronDown as ChevronFold } from 'lucide-react'
import { cn } from '@/lib/cn'
import { useIsMobile, useContainerWidth } from '@/hooks/useMediaQuery'

export interface Column<T> {
  key: string
  /** 2-4 字列头 */
  title: string
  sortable?: boolean
  /** CSS width value — supports px, fr, minmax(), auto, etc.
   *  For responsive flex columns use minmax() e.g. 'minmax(120px, 2fr)' */
  width?: string
  render?: (row: T, index: number) => React.ReactNode
  /** 卡片层级: primary=卡头 meta 行; secondary=<details> 折叠; tertiary=仅桌面(预算不够先删) */
  priority?: 'primary' | 'secondary' | 'tertiary'
  /** 桌面/平板渐进隐藏: 容器预算不足先删 hideBelow='xl' 再删 'lg' */
  hideBelow?: 'lg' | 'xl'
  /** 桌面最小 px; 缺省 = 解析 width 首个 px 数字, 无 width 的 render 列估 180, 纯文本列估 80 */
  minWidth?: number
  /** 卡片行内 label; 缺省 = title; null = 只渲值(状态 Badge) */
  mobileLabel?: string | null
}

interface DataTableProps<T> {
  columns: Column<T>[]
  data: T[]
  keyFn: (row: T) => string
  onRowClick?: (row: T) => void
  /** Highlight the row(s) matching this predicate (e.g. master-detail selection) */
  isRowActive?: (row: T) => boolean
  empty?: React.ReactNode
  className?: string
  mobileVariant?: 'auto' | 'force-cards' | 'force-table'
  /** 与 Sidebar md: 断点一致 */
  mobileBreakpoint?: number
  cardTitle?: (row: T) => React.ReactNode
  cardBadge?: (row: T) => React.ReactNode
  cardMeta?: (row: T) => React.ReactNode
  cardActions?: (row: T) => React.ReactNode
  density?: 'normal' | 'compact'
  /** 受控排序键。与 onSortChange 一起传入即进入受控模式(父组件负责排序)。 */
  sortKey?: string | null
  /** 受控排序方向 */
  sortDir?: SortDir
  /** 受控模式下的排序变更回调(表头点击 / 卡片排序控件都会触发) */
  onSortChange?: (key: string | null, dir: SortDir) => void
  /** 父组件已排好序：跳过内部排序。受控模式下应为 true,否则会二次排序。 */
  manualSort?: boolean
}

export type SortDir = 'asc' | 'desc' | null

const ACTION_KEYS = new Set(['actions', '_actions', 'op', 'action'])
// container-width breakpoints mirroring tailwind lg/xl (applied to the table container)
const LG_PX = 768
const XL_PX = 1024

/** 解析列的桌面最小宽度(px) */
export function columnMinWidth<T>(col: Column<T>): number {
  if (typeof col.minWidth === 'number') return col.minWidth
  const w = col.width
  if (w) {
    const n = /(\d+(?:\.\d+)?)px/.exec(w)?.[1]
    if (n) return parseFloat(n)
  }
  return col.render ? 180 : 80
}

export interface ColumnBudgetResult<T> {
  visible: Column<T>[]
  /** 预算删列后仍放不下 */
  overflows: boolean
}

/** 纯函数: 按容器宽度剔除 hideBelow / tertiary 列, 返回仍可见的列与是否仍超预算。可单测。 */
export function computeVisibleColumns<T>(columns: Column<T>[], containerWidth: number): ColumnBudgetResult<T> {
  const budget = containerWidth - 24 - 2
  if (!Number.isFinite(containerWidth)) return { visible: columns, overflows: false }

  // hideBelow 断点剔除(按容器宽)
  let visible = columns.filter((col) => {
    if (col.hideBelow === 'xl') return containerWidth >= XL_PX
    if (col.hideBelow === 'lg') return containerWidth >= LG_PX
    return true
  })

  const sum = () => visible.reduce((s, c) => s + columnMinWidth(c), 0)
  if (sum() <= budget) return { visible, overflows: false }

  // 预算不够: 依次剔 hideBelow=xl → lg → tertiary
  const drop = (pred: (c: Column<T>) => boolean) => {
    for (let i = visible.length - 1; i >= 0; i--) {
      const c = visible[i]
      if (c && pred(c)) {
        visible = visible.filter((_, idx) => idx !== i)
        return true
      }
    }
    return false
  }
  while (sum() > budget) {
    if (drop((c) => c.hideBelow === 'xl')) continue
    if (drop((c) => c.hideBelow === 'lg')) continue
    if (drop((c) => c.priority === 'tertiary')) continue
    break
  }
  return { visible, overflows: sum() > budget }
}

export function DataTable<T>({
  columns,
  data,
  keyFn,
  onRowClick,
  isRowActive,
  empty,
  className,
  mobileVariant = 'auto',
  mobileBreakpoint = 768,
  cardTitle,
  cardBadge,
  cardMeta,
  cardActions,
  density = 'normal',
  sortKey: sortKeyProp,
  sortDir: sortDirProp,
  onSortChange,
  manualSort = false,
}: DataTableProps<T>) {
  const [internalKey, setInternalKey] = useState<string | null>(null)
  const [internalDir, setInternalDir] = useState<SortDir>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  const containerWidth = useContainerWidth(containerRef)
  const isMobileViewport = useIsMobile(mobileBreakpoint)

  // 受控模式：父组件拿着排序键(自排 data 并传 manualSort)。否则内部自管。
  const controlled = onSortChange != null
  const sortKey = controlled ? (sortKeyProp ?? null) : internalKey
  const sortDir = controlled ? (sortDirProp ?? null) : internalDir

  const sorted = useMemo(() => {
    if (manualSort) return data
    if (!sortKey || !sortDir) return data
    return [...data].sort((a, b) => {
      const av = (a as any)[sortKey]
      const bv = (b as any)[sortKey]
      if (av == null) return 1
      if (bv == null) return -1
      const cmp = typeof av === 'string' ? av.localeCompare(bv) : av - bv
      return sortDir === 'asc' ? cmp : -cmp
    })
  }, [data, sortKey, sortDir, manualSort])

  /** 统一的排序写入入口(受控/非受控都走这里)。 */
  const applySort = (key: string | null, dir: SortDir) => {
    if (controlled) onSortChange?.(key, dir)
    else {
      setInternalKey(key)
      setInternalDir(dir)
    }
  }

  // 表头点击循环：升序 → 降序 → 取消(回到默认顺序)
  const handleSort = (key: string) => {
    if (sortKey === key) {
      const next: SortDir = sortDir === 'asc' ? 'desc' : sortDir === 'desc' ? null : 'asc'
      applySort(next == null ? null : key, next)
    } else {
      applySort(key, 'asc')
    }
  }

  // 兼容门: 未补 priority 且未传卡片自定义 → 一律桌面表格分支(渲染与改造前一致, 仅叠加 fixed 布局加固)
  const migrated = columns.some((c) => c.priority) || !!cardTitle || !!cardBadge

  const { visible, overflows } = useMemo(
    () => computeVisibleColumns(columns, containerWidth),
    [columns, containerWidth],
  )

  // 卡片模式激活: 显式 force-cards; 或 auto/移动视口且已迁移; 或窄容器删列后仍放不下且已迁移
  const cardMode =
    mobileVariant === 'force-cards' ||
    (migrated &&
      mobileVariant === 'auto' &&
      (isMobileViewport || (Number.isFinite(containerWidth) && containerWidth < mobileBreakpoint) || (overflows && migrated)))

  if (!data.length) {
    return empty ? <div className="py-2">{empty}</div> : null
  }

  const cellPad = density === 'compact' ? 'px-2 py-1.5' : 'px-3 py-2.5'

  // ---- 卡片模式(手机 / 窄容器删列后仍溢出) ----
  if (cardMode) {
    const titleCol = columns[0]
    const badgeCol = columns.find((c) => c.priority === 'primary' && c.mobileLabel === null)
    const actionsCol = columns.find((c) => ACTION_KEYS.has(c.key) && c.render)
    const primaryCols = columns.filter(
      (c) =>
        c.priority === 'primary' &&
        c !== titleCol &&
        c !== badgeCol &&
        c !== actionsCol &&
        c.mobileLabel !== null,
    )
    const secondaryCols = columns.filter(
      (c) => (c.priority === 'secondary' || c.priority === 'tertiary') && c !== actionsCol,
    )
    const sortableCols = columns.filter((c) => c.sortable)

    const renderTitle = (row: T, i: number) =>
      cardTitle ? cardTitle(row) : titleCol?.render ? titleCol.render(row, i) : ((row as any)[titleCol?.key ?? ''] as React.ReactNode)
    const renderBadge = (row: T, i: number) =>
      cardBadge ? cardBadge(row) : badgeCol?.render ? badgeCol.render(row, i) : null
    const renderActions = (row: T, i: number) =>
      cardActions ? cardActions(row) : actionsCol?.render ? actionsCol.render(row, i) : null

    return (
      <div data-ux="ux-table-cards" ref={containerRef} className={cn('rounded-md border border-line bg-surface-0', className)}>
        {sortableCols.length > 0 && (
          <div className="flex items-center justify-end gap-1 px-3 py-2 border-b border-line bg-surface-2">
            {sortKey && sortDir && (
              <button
                type="button"
                aria-label="切换排序方向"
                className="h-8 w-8 min-h-[44px] min-w-[44px] inline-flex items-center justify-center rounded-xs border border-line text-muted hover:text-ink"
                onClick={() => applySort(sortKey, sortDir === 'asc' ? 'desc' : 'asc')}
              >
                {sortDir === 'asc' ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
              </button>
            )}
            <select
              aria-label="排序"
              value={sortKey ?? ''}
              className="h-8 rounded-xs border border-line bg-transparent px-2 text-xs min-h-[44px]"
              onChange={(e) => {
                const k = e.target.value
                applySort(k || null, k ? 'asc' : null)
              }}
            >
              <option value="">默认排序</option>
              {sortableCols.map((c) => (
                <option key={c.key} value={c.key}>
                  {c.title}
                </option>
              ))}
            </select>
          </div>
        )}
        <div className="divide-y divide-line">
          <AnimatePresence initial={false}>
            {sorted.map((row, i) => {
              const actionsNode = renderActions(row, i)
              return (
                <motion.div
                  key={keyFn(row)}
                  data-ux="ux-table-card"
                  onClick={(e) => {
                    if (!(e.target as HTMLElement).closest('a,button,input,select,textarea,summary')) onRowClick?.(row)
                  }}
                  className="w-full text-left px-3 py-2.5 flex flex-col gap-2 hover:bg-surface-2 active:bg-surface-3 min-h-[44px]"
                  initial={{ opacity: 0, y: 4 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0 }}
                  transition={{ duration: 0.15, delay: Math.min(i * 0.02, 0.3) }}
                >
                  <div className="flex items-center justify-between gap-2 min-w-0">
                    <span className="font-medium text-sm truncate min-w-0">{renderTitle(row, i)}</span>
                    <span className="flex-shrink-0">{renderBadge(row, i)}</span>
                  </div>
                  {cardMeta && <div className="text-xs text-muted min-w-0">{cardMeta(row)}</div>}
                  {primaryCols.length > 0 && (
                    <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted min-w-0">
                      {primaryCols.map((col) => (
                        <span key={col.key} className="min-w-0">
                          <span>{col.mobileLabel ?? col.title}:</span>{' '}
                          <span className="text-ink font-mono tnum">{col.render ? col.render(row, i) : (row as any)[col.key]}</span>
                        </span>
                      ))}
                    </div>
                  )}
                  {secondaryCols.length > 0 && (
                    <details className="group">
                      <summary className="text-xs text-muted inline-flex items-center gap-1 cursor-pointer list-none min-h-[44px]">
                        <ChevronFold size={12} className="group-open:rotate-180 transition-transform" />
                        详情
                      </summary>
                      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs pt-1">
                        {secondaryCols.map((col) => (
                          <Fragment key={col.key}>
                            <dt className="text-muted">{col.mobileLabel ?? col.title}</dt>
                            <dd className="text-ink min-w-0 break-words">
                              {col.render ? col.render(row, i) : (row as any)[col.key]}
                            </dd>
                          </Fragment>
                        ))}
                      </dl>
                    </details>
                  )}
                  {actionsNode && (
                    <div className="flex flex-wrap gap-1 pt-1" onClick={(e) => e.stopPropagation()}>
                      {actionsNode}
                    </div>
                  )}
                </motion.div>
              )
            })}
          </AnimatePresence>
        </div>
      </div>
    )
  }

  // ---- 桌面表格分支(含兼容门下的旧调用点; fixed 布局加固) ----
  // 溢出兜底: 删列后仍放不下且未迁移 → 退回 overflow-x-auto(现状)
  const useCols = visible
  const lastAutoIdx = (() => {
    for (let i = useCols.length - 1; i >= 0; i--) {
      if (!useCols[i]?.width) return i
    }
    return -1
  })()

  return (
    <div data-ux="ux-table-cards" ref={containerRef} className={cn('rounded-md border border-line bg-surface-0', className)}>
      <div className="overflow-x-auto">
      <table className="w-full text-sm" style={{ tableLayout: 'fixed' }}>
        <colgroup>
          {useCols.map((col, idx) => {
            if (idx === lastAutoIdx) return <col key={col.key} />
            const w = typeof col.minWidth === 'number' ? `${col.minWidth}px` : col.width
            return <col key={col.key} style={w ? { width: w.includes('minmax') ? undefined : w } : undefined} />
          })}
        </colgroup>
        <thead>
          <tr className="border-b-2 border-line-strong bg-surface-2">
            {useCols.map((col) => (
              <th
                key={col.key}
                aria-sort={
                  col.sortable && sortKey === col.key && sortDir
                    ? (sortDir === 'asc' ? 'ascending' : 'descending')
                    : undefined
                }
                tabIndex={col.sortable ? 0 : undefined}
                title={col.sortable ? '点击排序' : undefined}
                onClick={col.sortable ? () => handleSort(col.key) : undefined}
                onKeyDown={
                  col.sortable
                    ? (e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault()
                          handleSort(col.key)
                        }
                      }
                    : undefined
                }
                className={cn(
                  'text-left text-xs font-semibold text-muted whitespace-nowrap',
                  cellPad,
                  col.sortable && 'cursor-pointer select-none hover:text-ink focus:outline-none focus-visible:text-ink focus-visible:ring-2 focus-visible:ring-accent/40',
                )}
              >
                <span className="inline-flex items-center gap-1">
                  {col.title}
                  {col.sortable && (
                    sortKey === col.key && sortDir ? (
                      sortDir === 'asc' ? <ChevronUp size={12} /> : <ChevronDown size={12} />
                    ) : (
                      <ChevronsUpDown size={12} className="opacity-40" />
                    )
                  )}
                </span>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          <AnimatePresence initial={false}>
            {sorted.map((row, i) => (
              <motion.tr
                key={keyFn(row)}
                className={cn(
                  'border-b border-line last:border-0 transition-colors hover:bg-surface-2',
                  onRowClick && 'cursor-pointer active:bg-surface-3',
                  isRowActive?.(row) && 'bg-accent-light',
                )}
                onClick={(e) => {
                  if ((e.target as HTMLElement).closest('a,button,input,select,textarea')) return
                  onRowClick?.(row)
                }}
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.15, delay: Math.min(i * 0.02, 0.3) }}
              >
                {useCols.map((col) => (
                  <td key={col.key} className={cellPad}>
                    <div className="max-w-[320px] truncate">
                      {col.render ? col.render(row, i) : (row as any)[col.key]}
                    </div>
                  </td>
                ))}
              </motion.tr>
            ))}
          </AnimatePresence>
        </tbody>
      </table>
      </div>
    </div>
  )
}
