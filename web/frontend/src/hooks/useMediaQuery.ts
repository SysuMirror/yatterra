import { useEffect, useState } from 'react'

/** ResizeObserver-based container width. Returns Infinity when ref is
 *  unset or SSR (callers treat Infinity as "no constraint"). Cleanup is
 *  idempotent for StrictMode double-mount. */
export function useContainerWidth<T extends HTMLElement>(ref: React.RefObject<T | null>): number {
  const [width, setWidth] = useState<number>(() =>
    ref.current ? ref.current.getBoundingClientRect().width : Infinity,
  )
  useEffect(() => {
    const el = ref.current
    if (!el) return
    setWidth(el.getBoundingClientRect().width)
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const w = entry.contentRect?.width ?? entry.borderBoxSize?.[0]?.inlineSize
        if (typeof w === 'number') setWidth(w)
      }
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [ref])
  return width
}

/** True below `breakpoint` px (default 768, aligned with Sidebar md:). */
export function useIsMobile(breakpoint = 768): boolean {
  return useMediaQuery(`(max-width: ${breakpoint - 1}px)`)
}

/** 真正的触屏设备((pointer: coarse) 主指针)。终端辅助键栏只在触屏上显示:
 *  窄桌面(把窗口拖窄)没有软键盘,点键栏的空档反而挤占行数,不该出现。 */
export function useIsTouch(): boolean {
  return useMediaQuery('(pointer: coarse)')
}

/** Reactive CSS media query. SSR-safe (defaults false, updates after mount). */
export function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() =>
    typeof window !== 'undefined' ? window.matchMedia(query).matches : false,
  )
  useEffect(() => {
    const mql = window.matchMedia(query)
    const onChange = (e: MediaQueryListEvent) => setMatches(e.matches)
    setMatches(mql.matches)
    mql.addEventListener('change', onChange)
    return () => mql.removeEventListener('change', onChange)
  }, [query])
  return matches
}

/** Desktop layout starts at 768px. ux-phone-landscape stays in this comment so
 *  a short landscape phone is still named in source; width alone decides. */
export function useIsDesktop(): boolean {
  return useMediaQuery('(min-width: 768px)')
}

/** Web IDE 内核选择(桌面 dockview / 手机堆叠)。比 useIsDesktop 多一条高度门槛:
 *  手机横屏(如 844×390)宽度过了 768 线,但高度只有 390 —— dockview 在那里
 *  只剩一条缝,工具栏+面板全挤扁,仍是"手机"。故 IDE 只在"够宽且够高"时才用桌面内核。
 *  注意:IdeShell 选内核与 routes/_layout.tsx 的 hideTopBar 必须用同一个断言,
 *  否则横屏会同时出现平台 TopBar 和 IDE 顶栏(两条栏又叠回来)。 */
export function useIsIdeDesktop(): boolean {
  return useMediaQuery('(min-width: 768px) and (min-height: 480px)')
}

/** 窄桌面 768~1023: 壳层断言(转场/PullToRefresh/IDE 内核)仍走 useIsDesktop(≥768)不变;
 *  仅 Sidebar 在此区间强制 56px 图标轨。勿改 useIsDesktop 语义——844×390 横屏 IDE 依赖它。 */
export function useIsNarrowDesktop(): boolean {
  return useMediaQuery('(min-width: 768px) and (max-width: 1023.98px)')
}
