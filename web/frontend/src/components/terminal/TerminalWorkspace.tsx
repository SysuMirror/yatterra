import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { Loader2, RefreshCw, TerminalSquare, UserRound, Users } from 'lucide-react'
import { PersistentTerminal, type PersistentTerminalHandle } from './PersistentTerminal'
import { TerminalKeyBar } from './TerminalKeyBar'
import { TerminalTabs } from './TerminalTabs'
import type { TerminalRestoreState } from './terminalClient'
import { useTerminalSessionsStore } from '@/stores/terminalSessions'
import { useToastStore } from '@/stores/toast'
import { cn } from '@/lib/cn'
import { preloadSocketIO } from '@/components/pod/TerminalPane'
import { QuarantineNotice } from '@/components/quarantine/QuarantineNotice'

export interface TerminalWorkspaceProps {
  pod: string
  className?: string
  headerless?: boolean
  /** 显示手机辅助键栏(方向键/控制序列/符号),交给当前活动终端 */
  showKeyBar?: boolean
  footer?: React.ReactNode
}
export interface TerminalWorkspaceHandle extends PersistentTerminalHandle {}

/** Shared persistent-terminal UI for IDE and Pod detail hosts. */
export const TerminalWorkspace = forwardRef<TerminalWorkspaceHandle, TerminalWorkspaceProps>(
  function TerminalWorkspace({ pod, className, headerless = false, showKeyBar = false, footer }, ref) {
    const store = useTerminalSessionsStore()
    const termRefs = useRef(new Map<string, PersistentTerminalHandle>())
    const activeIdRef = useRef<string | null>(null)
    activeIdRef.current = store.activeId
    const [creating, setCreating] = useState(false)
    const [loadError, setLoadError] = useState('')
    const [mountedIds, setMountedIds] = useState<Set<string>>(new Set())
    const toast = useToastStore((s) => s.add)
    const sessions = store.pod === pod ? store.sessions : []
    const active = sessions.find((s) => s.id === store.activeId) || null
    const activeId = active?.id || null
    // 只读观察者(state 由 applyStatus 写入):键栏收起按键,只留"接管后可输入"提示。
    const readOnly = active?.state === 'readonly'
    const openIds = store.pod === pod ? store.openIds : []

    // Mount/attach a terminal on first visit only; tabs stay alive afterwards.
    useEffect(() => { setMountedIds(new Set()) }, [pod])
    useEffect(() => {
      if (!activeId) return
      setMountedIds((prev) => prev.has(activeId) ? prev : new Set(prev).add(activeId))
    }, [activeId])
    useEffect(() => {
      setMountedIds((prev) => {
        const next = new Set([...prev].filter((id) => openIds.includes(id)))
        return next.size === prev.size ? prev : next
      })
    }, [openIds])

    const load = useCallback((force = false) => {
      setLoadError('')
      store.load(pod, force).catch((e: any) => setLoadError(e?.message || '加载失败'))
    }, [pod, store.load])
    useEffect(() => { load() }, [load])
    // Fetch xterm and Socket.IO alongside the session list, not after the user
    // clicks a terminal. Dynamic imports are cached for subsequent attachments.
    useEffect(() => {
      void Promise.all([import('@xterm/xterm'), import('@xterm/addon-fit'),
        import('@xterm/xterm/css/xterm.css'), preloadSocketIO()]).catch(() => {})
    }, [])
    useEffect(() => {
      if (!openIds.length) return
      // Presence is pushed by Socket.IO; avoid a kubectl UID + tmux list
      // probe every ten seconds just to refresh the same rows.
      const timer = window.setInterval(() => { store.load(pod, true).catch(() => {}) }, 60_000)
      return () => window.clearInterval(timer)
    }, [pod, store.load, openIds.length])

    useImperativeHandle(ref, () => ({
      fit: () => { const id = activeIdRef.current; if (id) termRefs.current.get(id)?.fit() },
      getFontSize: () => { const id = activeIdRef.current; return (id && termRefs.current.get(id)?.getFontSize()) || 14 },
      setFontSize: (px) => { const id = activeIdRef.current; if (id) termRefs.current.get(id)?.setFontSize(px) },
      input: (data) => { const id = activeIdRef.current; if (id) termRefs.current.get(id)?.input(data) },
      paste: (text) => { const id = activeIdRef.current; if (id) termRefs.current.get(id)?.paste(text) },
      openCopyMenu: () => { const id = activeIdRef.current; if (id) termRefs.current.get(id)?.openCopyMenu() },
    }), [])

    const create = async (scope: 'personal' | 'shared' = 'personal', claudeRecovery = false) => {
      if (creating) return
      setCreating(true)
      try {
        const prefix = scope === 'shared' ? 'Shared' : claudeRecovery ? 'Claude' : 'Terminal'
        const used = new Set(sessions.filter((x) => x.scope === scope)
          .map((x) => /^(\d+)$/.exec(x.name.slice(prefix.length + 1))?.[1]))
        let number = 1
        while (used.has(String(number))) number++
        const s = await store.create(pod, scope, `${prefix} ${number}`, claudeRecovery)
        store.select(pod, s.id)
      } catch (e: any) { toast({ type: 'error', message: e?.message || '创建失败' }) }
      finally { setCreating(false) }
    }
    const rename = async (id: string, name: string) => {
      try { await store.rename(pod, id, name); toast({ type: 'success', message: '已重命名' }) }
      catch (e: any) { toast({ type: 'error', message: e?.message || '重命名失败' }) }
    }
    const flags = async (id: string, value: { pinned?: boolean; locked?: boolean }) => {
      try {
        await store.flags(pod, id, value)
        toast({ type: 'success', message: value.locked === true ? '会话已锁定' : value.locked === false ? '会话已解锁' : value.pinned ? '会话已置顶' : '会话已取消置顶' })
      } catch (e: any) { toast({ type: 'error', message: e?.message || '设置失败' }) }
    }
    const transfer = async (id: string, scope: 'personal' | 'shared') => {
      try {
        await store.transfer(pod, id, scope)
        toast({ type: 'success', message: scope === 'shared' ? '已转为共享会话' : '已转为个人会话' })
      } catch (e: any) { toast({ type: 'error', message: e?.message || '转移失败' }) }
    }
    const kill = async (id: string) => {
      try {
        await store.kill(pod, id)
        store.closeView(id)
        await store.load(pod, true)
        toast({ type: 'success', message: '会话已删除' })
      }
      catch (e: any) { toast({ type: 'error', message: e?.message || '结束失败' }) }
    }
    const status = useCallback((state: string, writer: string | null, terminalId: string) => {
      store.applyStatus(terminalId, state, writer)
      if (state === 'gone' || state === 'lost') store.load(pod, true).catch(() => {})
    }, [pod, store.applyStatus, store.load])
    const onRestoreStatus = useCallback((state: TerminalRestoreState, snapshotAt: string | null, reason: string, terminalId: string) => {
      store.applyRestoreStatus(terminalId, state, snapshotAt, reason)
    }, [store.applyRestoreStatus])
    // 手机辅助键栏 → 当前活动终端的 input()(只读会话在终端内部被拦下)
    const inputActive = useCallback((data: string) => {
      const id = activeIdRef.current
      if (id) termRefs.current.get(id)?.input(data)
    }, [])
    // 「复制」键:打开终端自己的复制菜单(菜单项读取实时选区)。
    const copyFromTerminal = useCallback(() => {
      const id = activeIdRef.current
      if (id) termRefs.current.get(id)?.openCopyMenu?.()
    }, [])
    // 「粘贴」键:读系统剪贴板再送进终端。无权限 / 非安全上下文 / 不支持时
    // readText 会抛异常,给一条 toast 让用户走长按粘贴。
    const pasteToTerminal = useCallback(async () => {
      try {
        const text = await navigator.clipboard.readText()
        const id = activeIdRef.current
        if (id) termRefs.current.get(id)?.paste?.(text)
      } catch {
        toast({ type: 'error', message: '无法读取剪贴板,请长按输入框粘贴' })
      }
    }, [toast])

    return <div className={cn('flex h-full min-h-0 flex-col bg-surface-4 text-ink', className)}>
      <QuarantineNotice pod={pod} compact />
      {!headerless && <TerminalTabs sessions={sessions} openIds={openIds} activeId={store.activeId}
        onSelect={(id) => { store.select(pod, id) }}
        onClose={(id) => store.closeView(id)} onCreate={create}
        onRename={rename}
        onFlags={flags}
        onTransfer={transfer}
        onKill={kill} />}
      <div className="relative min-h-0 flex-1">
        {openIds.filter((id) => mountedIds.has(id)).map((id) => {
          const session = sessions.find((s) => s.id === id)
          if (!session) return null
          return <div key={id} className={cn('absolute inset-0', id !== active?.id && 'hidden')}>
            <PersistentTerminal ref={(handle) => {
              if (handle) termRefs.current.set(id, handle)
              else termRefs.current.delete(id)
            }} pod={pod} terminalId={id} active canWrite={session.canWrite}
              visible={id === active?.id} onStatus={status} onRestoreStatus={onRestoreStatus} />
          </div>
        })}
        {!active ?
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 p-6 text-center text-sm text-muted">
            <TerminalSquare size={32} strokeWidth={1.2} />
            {store.capabilities && !store.capabilities.tmuxInstalled ?
              <div className="max-w-sm space-y-2"><p>此 Pod 未安装 tmux，无法创建持久终端。</p><p className="text-xs text-muted">{store.capabilities.installHint || '请在镜像中安装 tmux 后重试。'}</p></div> :
              <p>新建终端开始工作，关闭页面不会中断任务。</p>}
            <div className="flex flex-wrap items-center justify-center gap-3">
              <button onClick={() => void create('personal')} disabled={creating || !store.capabilities?.tmuxInstalled}
                className="flex items-center gap-2 rounded-lg bg-sky-500 px-4 py-2.5 text-xs font-medium text-white hover:bg-sky-400 disabled:opacity-40">
                {creating ? <Loader2 size={14} className="animate-spin" /> : <UserRound size={14} />}新建终端
              </button>
              <button onClick={() => void create('shared')} disabled={creating || !store.capabilities?.tmuxInstalled}
                className="flex items-center gap-1.5 py-2 text-xs text-muted transition hover:text-accent-link disabled:opacity-40">
                <Users size={13} />创建共享终端
              </button>
              <button onClick={() => void create('personal', true)} disabled={creating || !store.capabilities?.tmuxInstalled}
                className="flex items-center gap-1.5 py-2 text-xs text-muted transition hover:text-accent-link disabled:opacity-40">
                新建 Claude 恢复终端
              </button>
            </div>
            {loadError && <button onClick={() => load(true)} className="flex items-center gap-1 text-xs text-amber-400"><RefreshCw size={12} />{loadError}，点击重试</button>}
          </div> : null}
      </div>
      {showKeyBar && active && <TerminalKeyBar onKey={inputActive} disabled={readOnly}
        onCopy={copyFromTerminal} onPaste={pasteToTerminal} />}
      {footer}
    </div>
  },
)
