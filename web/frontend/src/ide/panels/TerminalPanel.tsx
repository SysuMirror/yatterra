/** IDE terminal host: persistent workspace plus IDE chrome/fullscreen. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Loader2, Maximize2, Minimize2, Minus, Plus, Expand, Shrink } from 'lucide-react'
import { api } from '@/api/client'
import { useEditorPrefsStore } from '@/stores/editorPrefs'
import { cn } from '@/lib/cn'
import { TerminalWorkspace, type TerminalWorkspaceHandle } from '@/components/terminal/TerminalWorkspace'
import { preloadSocketIO } from '@/components/pod/TerminalPane'
import { useIsTouch } from '@/hooks/useMediaQuery'
import type { PanelProps } from '../types'

// Preserve compatibility for callers that imported the old loader here.
export { preloadSocketIO }
const FONT_MIN = 10
const FONT_MAX = 28
const LEGACY_FONT_KEY = 'yatterra.term.fontSize'
const PREFS_KEY = 'yatterra.ide.prefs'
function touchDistance(touches: TouchList): number {
  const a = touches[0], b = touches[1]
  return a && b ? Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) : 0
}

export function TerminalPanel({ podName, panelKey, surface, maximized, toggleMaximize, openInstance }: PanelProps) {
  const paneRef = useRef<HTMLDivElement>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  const workspaceRef = useRef<TerminalWorkspaceHandle>(null)
  const [fullscreen, setFullscreen] = useState(false)
  const [vv, setVv] = useState<{ top: number; left: number; width: number; height: number } | null>(null)
  const terminalFontSize = useEditorPrefsStore((s) => s.terminalFontSize)
  const setTerminalFontSize = useEditorPrefsStore((s) => s.setTerminalFontSize)
  const isTouch = useIsTouch()
  const { data: pod } = useQuery<any>({ queryKey: ['pod', podName], queryFn: () => api.get(`/pods/${podName}`),
    enabled: !!podName, staleTime: 5_000, refetchInterval: 15_000, retry: false })
  const statusKnown = pod !== undefined
  const running = pod?.status === 'Running'

  useEffect(() => {
    if (!localStorage.getItem(PREFS_KEY)) {
      const raw = Number(localStorage.getItem(LEGACY_FONT_KEY))
      if (Number.isFinite(raw) && raw >= FONT_MIN && raw <= FONT_MAX) setTerminalFontSize(raw)
    }
  }, [setTerminalFontSize])
  useEffect(() => { try { localStorage.setItem(LEGACY_FONT_KEY, String(terminalFontSize)) } catch { /* ignore */ } }, [terminalFontSize])
  useEffect(() => { const id = requestAnimationFrame(() => workspaceRef.current?.fit()); return () => cancelAnimationFrame(id) }, [maximized, fullscreen])
  useEffect(() => {
    const el = containerRef.current
    if (!el || !running) return
    let startDist = 0, startFont = terminalFontSize
    const start = (e: TouchEvent) => { if (e.touches.length === 2) { startDist = touchDistance(e.touches); startFont = workspaceRef.current?.getFontSize() ?? terminalFontSize } else startDist = 0 }
    const move = (e: TouchEvent) => {
      if (!startDist || e.touches.length !== 2) return
      e.preventDefault()
      const next = Math.min(FONT_MAX, Math.max(FONT_MIN, Math.round(startFont * touchDistance(e.touches) / startDist)))
      workspaceRef.current?.setFontSize(next)
    }
    const end = (e: TouchEvent) => { if (e.touches.length >= 2) return; if (startDist) setTerminalFontSize(workspaceRef.current?.getFontSize() ?? terminalFontSize); startDist = 0 }
    el.addEventListener('touchstart', start, { passive: true }); el.addEventListener('touchmove', move, { passive: false })
    el.addEventListener('touchend', end, { passive: true }); el.addEventListener('touchcancel', end, { passive: true })
    return () => { el.removeEventListener('touchstart', start); el.removeEventListener('touchmove', move); el.removeEventListener('touchend', end); el.removeEventListener('touchcancel', end) }
  }, [running, terminalFontSize, setTerminalFontSize])

  const savedAncestors = useRef<Array<{ el: HTMLElement; willChange: string; transform: string; contain: string; filter: string; perspective: string; overflow: string; overscroll: string; touchAction: string }>>([])
  const leaveFullscreen = useCallback(() => {
    for (const s of savedAncestors.current) {
      s.el.style.willChange = s.willChange; s.el.style.transform = s.transform; s.el.style.contain = s.contain
      s.el.style.filter = s.filter; s.el.style.perspective = s.perspective; s.el.style.overflow = s.overflow
      s.el.style.overscrollBehavior = s.overscroll; s.el.style.touchAction = s.touchAction
    }
    savedAncestors.current = []; setFullscreen(false)
  }, [])
  const toggleFullscreen = async () => {
    const el = paneRef.current
    if (fullscreen) { if (document.fullscreenElement) { try { await document.exitFullscreen() } catch { /* ignore */ } } leaveFullscreen(); return }
    let apiOk = false
    if (el?.requestFullscreen) { try { await el.requestFullscreen(); apiOk = true } catch { /* ignore */ } }
    setFullscreen(true)
    if (!apiOk) return
    document.addEventListener('fullscreenchange', function onFs() { if (!document.fullscreenElement) { document.removeEventListener('fullscreenchange', onFs); leaveFullscreen() } })
  }
  useEffect(() => {
    if (!fullscreen) return
    for (let n = paneRef.current?.parentElement; n && n !== document.body; n = n.parentElement) {
      const cs = getComputedStyle(n)
      const transformed = cs.transform !== 'none' || cs.filter !== 'none' || cs.perspective !== 'none' || cs.contain !== 'none' || (cs.willChange !== 'auto' && cs.willChange !== '')
      const scrollable = cs.overflowY === 'auto' || cs.overflowY === 'scroll'
      if (!transformed && !scrollable) continue
      savedAncestors.current.push({ el: n, willChange: n.style.willChange, transform: n.style.transform, contain: n.style.contain, filter: n.style.filter, perspective: n.style.perspective, overflow: n.style.overflow, overscroll: n.style.overscrollBehavior, touchAction: n.style.touchAction })
      if (transformed) { n.style.willChange = 'auto'; n.style.transform = 'none'; n.style.contain = 'none'; n.style.filter = 'none'; n.style.perspective = 'none' }
      if (scrollable) { n.scrollTop = 0; n.style.overflow = 'hidden'; n.style.overscrollBehavior = 'none'; n.style.touchAction = 'none' }
    }
    return () => { leaveFullscreen() }
  }, [fullscreen, leaveFullscreen])
  useEffect(() => {
    if (!fullscreen) return
    const chrome = Array.from(document.querySelectorAll('header, .mobile-tabbar')) as HTMLElement[]
    const prev = chrome.map((el) => el.style.display); chrome.forEach((el) => { el.style.display = 'none' })
    const html = document.documentElement, oldHtml = html.style.overflow, oldBody = document.body.style.overflow
    html.style.overflow = 'hidden'; document.body.style.overflow = 'hidden'
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') leaveFullscreen() }
    window.addEventListener('keydown', key)
    return () => { chrome.forEach((el, i) => { el.style.display = prev[i] ?? '' }); html.style.overflow = oldHtml; document.body.style.overflow = oldBody; window.removeEventListener('keydown', key) }
  }, [fullscreen, leaveFullscreen])
  useEffect(() => {
    const v = window.visualViewport
    if (!v || !fullscreen) { setVv(null); return }
    const update = () => setVv({ top: v.offsetTop, left: v.offsetLeft, width: v.width, height: v.height })
    update(); v.addEventListener('resize', update); v.addEventListener('scroll', update)
    return () => { v.removeEventListener('resize', update); v.removeEventListener('scroll', update) }
  }, [fullscreen])

  const mobile = surface === 'mobile'
  const iconBtn = mobile ? 'h-11 w-11' : 'h-8 w-8'
  if (!statusKnown) return <div className="flex h-full w-full flex-col items-center justify-center gap-2"><Loader2 size={16} className="animate-spin" /><p className="text-xs text-muted">检查 Pod 状态…</p></div>
  if (!running) return <div className="flex h-full w-full flex-col items-center justify-center gap-2 text-muted"><p className="text-[13px]">Pod 未运行</p><p className="text-xs">启动 Pod 后即可打开持久终端。</p></div>
  const fullscreenStyle: React.CSSProperties | undefined = fullscreen ? { position: 'fixed', top: vv?.top ?? 0, left: vv?.left ?? 0, right: vv ? 'auto' : 0, bottom: vv ? 'auto' : 0, ...(vv ? { width: vv.width, height: vv.height } : {}), padding: '0.5rem', paddingTop: 'max(0.5rem, env(safe-area-inset-top))', paddingBottom: 'max(0.5rem, env(safe-area-inset-bottom))' } : undefined
  return <div ref={paneRef} className={cn(fullscreen ? 'fixed inset-0 z-[100] bg-surface-4' : 'relative h-full w-full')}>
    <div className="flex h-full flex-col" style={fullscreenStyle}>
      <div className={cn('mb-1.5 flex shrink-0 items-center gap-1.5', fullscreen ? 'text-white' : 'text-muted', !fullscreen && mobile && 'ide-m-panelhead')}>
        <div className="flex-1" />
        <div className={cn('flex shrink-0 items-center overflow-hidden rounded-lg', fullscreen ? 'bg-ink/10' : 'bg-ink/5')}>
          <button aria-label="缩小字号" onClick={() => setTerminalFontSize(terminalFontSize - 1)} disabled={terminalFontSize <= FONT_MIN} className={cn('flex items-center justify-center disabled:opacity-30', iconBtn)}><Minus size={13} /></button>
          <span className="px-1 text-[10px] tabular-nums">{terminalFontSize}</span>
          <button aria-label="放大字号" onClick={() => setTerminalFontSize(terminalFontSize + 1)} disabled={terminalFontSize >= FONT_MAX} className={cn('flex items-center justify-center disabled:opacity-30', iconBtn)}><Plus size={13} /></button>
        </div>
        {!mobile && openInstance && <button aria-label="新开一个终端" title="新开一个终端" onClick={openInstance} className={cn('flex items-center justify-center rounded-lg', iconBtn)}><Plus size={14} /></button>}
        {!mobile && <button aria-label={maximized ? '还原面板大小' : '最大化面板'} onClick={toggleMaximize} className={cn('flex items-center justify-center rounded-lg', iconBtn)}>{maximized ? <Shrink size={14} /> : <Expand size={14} />}</button>}
        <button aria-label={fullscreen ? '退出全屏' : '全屏'} onClick={toggleFullscreen} className={cn('flex items-center justify-center rounded-lg', iconBtn)}>{fullscreen ? <Minimize2 size={14} /> : <Maximize2 size={14} />}</button>
      </div>
      <div ref={containerRef} className="min-h-0 flex-1 overflow-hidden rounded-xl bg-surface-4">
        <TerminalWorkspace ref={workspaceRef} pod={podName} className="h-full" showKeyBar={mobile && isTouch} />
      </div>
    </div>
  </div>
}
