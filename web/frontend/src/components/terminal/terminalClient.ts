/** Persistent terminal REST and Socket.IO protocol. */
import { api } from '@/api/client'

export type TerminalScope = 'personal' | 'shared'
export type TerminalRestoreState = 'waiting_pod' | 'restoring' | 'restored' | 'restore_failed'
export interface TerminalSession {
  restoreState?: TerminalRestoreState
  snapshotAt?: string | null
  restoreReason?: string
  id: string
  name: string
  scope: TerminalScope
  owner: string
  attached: boolean
  writer: string | null
  canWrite: boolean
  canManage: boolean
  pinned: boolean
  locked: boolean
  tmuxInstalled: boolean
}
export interface TerminalCapabilities { tmuxInstalled: boolean; version?: string; installHint?: string }
export interface BusyInfo { terminalId: string; writer: string | null; connectedAt?: string | number }
export interface AttachOptions { terminalId: string; connectionId: string; cols: number; rows: number; takeOver?: boolean }
export interface TerminalSocket {
  connected: boolean
  on(event: string, handler: (payload: any) => void): void
  off(event: string, handler: (payload: any) => void): void
  emit(event: string, payload?: unknown): void
  close(): void
}
const base = (pod: string) => `/pods/${encodeURIComponent(pod)}/terminals`
export const terminalClient = {
  list: (pod: string, scope: TerminalScope | 'all', signal?: AbortSignal) =>
    api.get<TerminalSession[]>(`${base(pod)}?scope=${scope}`, { signal }),
  capabilities: (pod: string, signal?: AbortSignal) =>
    api.get<TerminalCapabilities>(`/pods/${encodeURIComponent(pod)}/terminal-capabilities`, { signal }),
  create: (pod: string, scope: TerminalScope, name: string, claudeRecovery = false) =>
    api.post<TerminalSession>(base(pod), { scope, name, claudeRecovery }),
  rename: (pod: string, id: string, name: string) =>
    api.post(`${base(pod)}/${encodeURIComponent(id)}/rename`, { name }),
  transfer: (pod: string, id: string, scope: TerminalScope) =>
    api.post<TerminalSession>(`${base(pod)}/${encodeURIComponent(id)}/transfer`, { scope }),
  flags: (pod: string, id: string, flags: { pinned?: boolean; locked?: boolean }) =>
    api.post<TerminalSession>(`${base(pod)}/${encodeURIComponent(id)}/flags`, flags),
  kill: (pod: string, id: string) =>
    api.post(`${base(pod)}/${encodeURIComponent(id)}/kill`),
  attach: (socket: TerminalSocket, options: AttachOptions) =>
    socket.emit('terminal_attach', { connection_id: options.connectionId, terminal_id: options.terminalId,
      cols: options.cols, rows: options.rows, take_over: options.takeOver ?? false }),
  input: (socket: TerminalSocket, terminalId: string, connectionId: string, data: string) =>
    socket.emit('terminal_input', { terminal_id: terminalId, connection_id: connectionId, data }),
  scroll: (socket: TerminalSocket, terminalId: string, connectionId: string, lines: number, direction: 'up' | 'down') =>
    socket.emit('terminal_scroll', { terminal_id: terminalId, connection_id: connectionId, lines, direction }),
  resize: (socket: TerminalSocket, terminalId: string, connectionId: string, cols: number, rows: number) =>
    socket.emit('terminal_resize', { terminal_id: terminalId, connection_id: connectionId, cols, rows }),
  detach: (socket: TerminalSocket, terminalId: string, connectionId: string) =>
    socket.emit('terminal_detach', { terminal_id: terminalId, connection_id: connectionId }),
}
