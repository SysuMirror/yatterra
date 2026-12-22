import { create } from 'zustand'
import { terminalClient, type BusyInfo, type TerminalCapabilities, type TerminalScope, type TerminalSession } from '@/components/terminal/terminalClient'

// 会话对象在服务端返回字段之上,额外记录最近一次 terminal_status 的原始状态
// (如 "readonly" / "attached"),供 TerminalWorkspace 判断只读等。
interface TerminalSessionState extends TerminalSession {
  state?: string
}

interface TerminalSessionsState {
  pod: string | null
  sessions: TerminalSessionState[]
  capabilities: TerminalCapabilities | null
  activeId: string | null
  openIds: string[]
  loading: boolean
  error: string
  busy: BusyInfo | null
  load: (pod: string, force?: boolean) => Promise<void>
  create: (pod: string, scope: TerminalScope, name: string, claudeRecovery?: boolean) => Promise<TerminalSession>
  transfer: (pod: string, id: string, scope: TerminalScope) => Promise<void>
  rename: (pod: string, id: string, name: string) => Promise<void>
  flags: (pod: string, id: string, flags: { pinned?: boolean; locked?: boolean }) => Promise<void>
  kill: (pod: string, id: string) => Promise<void>
  select: (pod: string, id: string | null) => void
  closeView: (id: string) => void
  setCapabilities: (caps: TerminalCapabilities | null) => void
  setBusy: (busy: BusyInfo | null) => void
  applyStatus: (id: string, state: string, writer: string | null) => void
  applyRestoreStatus: (id: string, state: import('@/components/terminal/terminalClient').TerminalRestoreState,
    snapshotAt: string | null, restoreReason: string) => void
}

export const useTerminalSessionsStore = create<TerminalSessionsState>((set, get) => ({
  pod: null, sessions: [], capabilities: null, activeId: null, openIds: [],
  loading: false, error: '', busy: null,
  load: async (pod, force = false) => {
    if (!force && get().pod === pod && get().sessions.length) return
    const previousPod = get().pod
    const previousIds = get().openIds
    const previousActive = get().activeId
    if (previousPod !== pod) set({ pod })
    set({ loading: true, error: '' })
    try {
      const [sessions, capabilities] = await Promise.all([
        terminalClient.list(pod, 'all'), terminalClient.capabilities(pod),
      ])
      if (get().pod !== pod) return
      const openIds = previousPod === pod
        ? previousIds.filter((id) => sessions.some((s) => s.id === id))
        : sessions.map((s) => s.id)
      const activeId = openIds.includes(previousActive || '') ? previousActive : openIds[0] || null
      const previousSessions = previousPod === pod ? get().sessions : []
      const merged = sessions.map((session) => {
        const previous = previousSessions.find((x) => x.id === session.id)
        return previous ? { ...previous, ...session,
          restoreState: session.restoreState ?? previous.restoreState,
          snapshotAt: session.snapshotAt === undefined ? previous.snapshotAt : session.snapshotAt,
          restoreReason: session.restoreReason ?? previous.restoreReason } : session
      })
      set({ sessions: merged, capabilities, openIds, activeId, loading: false })
    } catch (e: any) {
      set({ loading: false, error: e?.message || '终端列表加载失败' })
      throw e
    }
  },
  create: async (pod, scope, name, claudeRecovery) => {
    const session = await terminalClient.create(pod, scope, name, claudeRecovery)
    set((s) => ({ pod, sessions: [...s.sessions.filter((x) => x.id !== session.id), session],
      activeId: session.id, openIds: [...s.openIds.filter((id) => id !== session.id), session.id], error: '' }))
    return session
  },
  transfer: async (pod, id, scope) => {
    const session = await terminalClient.transfer(pod, id, scope)
    set((s) => ({ sessions: s.sessions.map((x) => x.id === id ? session : x) }))
  },
  rename: async (pod, id, name) => {
    await terminalClient.rename(pod, id, name)
    set((s) => ({ sessions: s.sessions.map((x) => x.id === id ? { ...x, name } : x) }))
  },
  flags: async (pod, id, flags) => {
    const session = await terminalClient.flags(pod, id, flags)
    set((s) => ({ sessions: s.sessions.map((x) => x.id === id ? session : x)
      .sort((a, b) => Number(b.pinned) - Number(a.pinned)) }))
  },
  kill: async (pod, id) => {
    await terminalClient.kill(pod, id)
    const remaining = get().openIds.filter((x) => x !== id)
    set((s) => ({ sessions: s.sessions.filter((x) => x.id !== id), openIds: remaining,
      activeId: s.activeId === id ? remaining[remaining.length - 1] || null : s.activeId }))
  },
  select: (pod, id) => {
    set((s) => ({ pod, activeId: id, openIds: id && !s.openIds.includes(id) ? [...s.openIds, id] : s.openIds }))
  },
  closeView: (id) => {
    const remaining = get().openIds.filter((x) => x !== id)
    set((s) => ({ openIds: remaining, activeId: s.activeId === id ? remaining[remaining.length - 1] || null : s.activeId }))
  },
  setCapabilities: (capabilities) => set({ capabilities }),
  setBusy: (busy) => set({ busy }),
  applyStatus: (id, state, writer) => set((s) => ({
    // 'readonly' 也是"已连上(只是没写权限)",attached 不该因此翻 false
    sessions: s.sessions.map((x) => x.id === id ? { ...x, writer, state, attached: state === 'attached' || state === 'running' || state === 'readonly' } : x),
    busy: state === 'gone' || state === 'lost' ? null : s.busy,
  })),
  applyRestoreStatus: (id, restoreState, snapshotAt, restoreReason) => set((s) => ({
    sessions: s.sessions.map((x) => x.id === id ? { ...x, restoreState, snapshotAt, restoreReason } : x),
  })),
}))
