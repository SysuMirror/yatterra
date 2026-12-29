/** Native WebSocket transport for persistent terminals (`/ws/terminal/<id>`). */
import type { TerminalSocket } from './terminalClient'
import { socketReconnectDelay } from './terminalReconnect'

const EVENT_TO_OP: Record<string, string> = {
  terminal_attach: 'attach',
  terminal_input: 'input',
  terminal_scroll: 'scroll',
  terminal_resize: 'resize',
  terminal_detach: 'detach',
}

export function preferNativeTerminalWs(): boolean {
  const mode = (import.meta.env.VITE_TERMINAL_TRANSPORT as string | undefined)?.toLowerCase()
  if (mode === 'socketio' || mode === 'socket.io') return false
  if (mode === 'native' || mode === 'ws') return true
  return true
}

type Listener = (payload: unknown) => void

export function createNativeTerminalSocket(terminalId: string): TerminalSocket & {
  open(): void
  disconnect(): void
} {
  const listeners = new Map<string, Set<Listener>>()
  let ws: WebSocket | null = null
  let intentionalClose = false
  let reconnectAttempt = 0
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null

  const emitLocal = (event: string, payload: unknown) => {
    const set = listeners.get(event)
    if (!set) return
    for (const fn of set) {
      try { fn(payload) } catch { /* ignore */ }
    }
  }

  const clearReconnect = () => {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
  }

  const scheduleReconnect = () => {
    if (intentionalClose) return
    clearReconnect()
    const delay = socketReconnectDelay(reconnectAttempt++)
    reconnectTimer = setTimeout(() => connect(), delay)
  }

  const connect = () => {
    clearReconnect()
    if (intentionalClose) return
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const qs = `terminal_id=${encodeURIComponent(terminalId)}`
    const url = `${proto}//${window.location.host}/ws/terminal/${encodeURIComponent(terminalId)}?${qs}`
    try {
      ws = new WebSocket(url)
    } catch {
      emitLocal('connect_error', {})
      scheduleReconnect()
      return
    }
    ws.onopen = () => {
      reconnectAttempt = 0
      emitLocal('connect', {})
    }
    ws.onmessage = (ev) => {
      if (typeof ev.data !== 'string') return
      try {
        const msg = JSON.parse(ev.data) as { event?: string }
        if (msg?.event) emitLocal(msg.event, msg)
      } catch {
        emitLocal('terminal_error', { code: 'BAD_FRAME', error: '无效 JSON' })
      }
    }
    ws.onerror = () => {
      emitLocal('connect_error', {})
    }
    ws.onclose = () => {
      ws = null
      emitLocal('disconnect', {})
      scheduleReconnect()
    }
  }

  connect()

  return {
    get connected() {
      return ws?.readyState === WebSocket.OPEN
    },
    on(event: string, handler: Listener) {
      let set = listeners.get(event)
      if (!set) {
        set = new Set()
        listeners.set(event, set)
      }
      set.add(handler)
    },
    off(event: string, handler: Listener) {
      listeners.get(event)?.delete(handler)
    },
    emit(event: string, payload?: unknown) {
      const op = EVENT_TO_OP[event]
      if (!op || !ws || ws.readyState !== WebSocket.OPEN) return
      const body = typeof payload === 'object' && payload !== null
        ? { op, ...(payload as Record<string, unknown>) }
        : { op }
      ws.send(JSON.stringify(body))
    },
    open() {
      if (!this.connected) connect()
    },
    disconnect() {
      intentionalClose = true
      clearReconnect()
      try { ws?.close() } catch { /* ignore */ }
      ws = null
    },
    close() {
      this.disconnect()
    },
  }
}