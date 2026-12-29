/** Pure reconnect policies and rendering helpers for persistent terminals. */

export const SOCKET_RETRY_BASE_MS = 1_000
export const SOCKET_RETRY_CAP_MS = 15_000
export const ATTACH_RETRY_BASE_MS = 500
export const ATTACH_RETRY_CAP_MS = 5_000
export const ATTACH_WATCHDOG_MS = 10_000
export const STABLE_RESET_MS = 30_000

/** +/-20% jitter; injectable random source keeps the helper deterministic. */
export function jitterDelay(baseMs: number, capMs: number, attempt: number, random = Math.random): number {
  const backoff = Math.min(capMs, baseMs * 2 ** Math.max(0, attempt))
  return Math.round(backoff * (0.8 + random() * 0.4))
}

export function socketReconnectDelay(attempt: number, random = Math.random): number {
  return jitterDelay(SOCKET_RETRY_BASE_MS, SOCKET_RETRY_CAP_MS, attempt, random)
}

export function attachReconnectDelay(attempt: number, random = Math.random): number {
  return jitterDelay(ATTACH_RETRY_BASE_MS, ATTACH_RETRY_CAP_MS, attempt, random)
}

/** Only a numeric snapshot sequence is authoritative (no string/undefined coercion). */
export function snapshotLastSeq(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

export function outputSeq(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

/** One write prevents xterm from painting an intermediate blank screen. */
export function resetSnapshotWrite(snapshot: unknown): string {
  return `\x1bc${typeof snapshot === 'string' ? snapshot : ''}`
}

export function isRetryableDetach(reason: unknown): boolean {
  if (typeof reason !== 'string' || !reason) return false
  return ['disconnect', 'transport', 'transport_error', 'ssh_exit', 'process_exit', 'eio', 'reconnect'].includes(reason)
}

export function isPermanentTerminalError(code: unknown): boolean {
  return typeof code === 'string' && [
    'FORBIDDEN', 'NOT_FOUND', 'POD_NOT_FOUND', 'POD_NOT_RUNNING', 'SESSION_GONE',
    'BAD_TERMINAL', 'BAD_CONNECTION', 'RATE_LIMITED', 'GONE', 'LOST', 'CLOSED',
  ].includes(code)
}

/** Routing / broker mismatch — client should reopen Socket.IO with terminal_id query. */
export function isWrongNodeError(code: unknown): boolean {
  return code === 'WRONG_NODE'
}

/** A resumed tab only re-attaches when its current attachment is not clean. */
export function shouldAttachOnResume(attachedClean: boolean): boolean {
  return !attachedClean
}
