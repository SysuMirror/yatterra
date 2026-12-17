import type { TerminalRestoreState } from './terminalClient'

export interface TerminalRestoreEvent {
  status?: string
  state?: string
  snapshot_at?: string | number | null
  snapshotAt?: string | number | null
  reason?: string | null
  restore_reason?: string | null
  restoreReason?: string | null
  snapshot?: string | null
  error?: string
  message?: string
}

export const RETRYABLE_RESTORE_CODES = new Set(['POD_NOT_RUNNING', 'RESTORING'])

/** Retry indefinitely while a Pod is starting, but never hammer the API. */
export function restoreRetryDelay(attempt: number, hidden = false): number {
  if (hidden) return 0
  return Math.min(1000 * 2 ** Math.max(0, attempt), 10_000)
}

export function parseRestoreEvent(msg: TerminalRestoreEvent | null | undefined): {
  state: TerminalRestoreState
  snapshotAt: string | null
  restoreReason: string
} | null {
  if (!msg) return null
  const state = String(msg.state || msg.status || '') as TerminalRestoreState
  if (!['waiting_pod', 'restoring', 'restored', 'restore_failed'].includes(state)) return null
  const raw = msg.snapshot_at ?? msg.snapshotAt
  const snapshotAt = raw == null || raw === '' ? null : String(raw)
  return {
    state,
    snapshotAt,
    restoreReason: String(msg.reason || msg.restore_reason || msg.restoreReason || msg.error || msg.message || ''),
  }
}

export function restoreStateLabel(state: TerminalRestoreState, snapshotAt: string | null): string {
  if (state === 'restored') {
    return `已恢复最后画面（进程未保留）${snapshotAt ? ` · 快照时间 ${snapshotAt}` : ''}`
  }
  if (state === 'waiting_pod') return '等待 Pod 启动…'
  if (state === 'restoring') return '正在恢复终端快照…'
  return '终端恢复失败'
}
