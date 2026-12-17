/** Streaming helpers modeled after AIRI's audio/video stream-kit pipelines. */

export type BatchScheduler = (callback: () => void, delayMs: number) => () => void

export interface BatcherOptions<T> {
  /** The longest time the first pending item waits before a flush. */
  readonly maxWaitMs: number
  /** Flushes immediately when this many items wait. */
  readonly maxItems?: number
  /** Receives each nonempty batch, in push order. A push inside flush starts a new batch. */
  readonly flush: (items: T[]) => void
  /** When given, a push after the deadline flushes synchronously even if a background timer is late. */
  readonly now?: () => number
  readonly schedule?: BatchScheduler
}

export interface Batcher<T> {
  push: (item: T) => void
  flush: () => void
  /** Flushes pending items and ignores later pushes. */
  close: () => void
}

const defaultSchedule: BatchScheduler = (callback, delayMs) => {
  const timer = setTimeout(callback, delayMs)
  return () => clearTimeout(timer)
}

export function createBatcher<T>(options: BatcherOptions<T>): Batcher<T> {
  const maxItems = options.maxItems ?? Number.POSITIVE_INFINITY
  if (!Number.isFinite(options.maxWaitMs) || options.maxWaitMs < 0)
    throw new Error('maxWaitMs must be finite and nonnegative')
  if (maxItems < 1)
    throw new Error('maxItems must be at least 1')

  const schedule = options.schedule ?? defaultSchedule
  let items: T[] = []
  let deadline = 0
  let cancelTimer: (() => void) | undefined
  let closed = false

  function flush() {
    cancelTimer?.()
    cancelTimer = undefined
    if (items.length === 0) return
    // Take the batch before invoking the callback so a push inside it starts a fresh batch.
    const batch = items
    items = []
    options.flush(batch)
  }

  function push(item: T) {
    if (closed) return
    if (items.length > 0 && options.now && options.now() >= deadline) flush()
    items.push(item)
    if (items.length >= maxItems) {
      flush()
      return
    }
    if (items.length === 1) {
      deadline = (options.now?.() ?? 0) + options.maxWaitMs
      cancelTimer = schedule(flush, options.maxWaitMs)
    }
  }

  return {
    push,
    flush,
    close() {
      closed = true
      flush()
    },
  }
}

export const GAP_RESYNC_COOLDOWN_MS = 5_000

export type OutputSeqClass = 'accept' | 'duplicate' | 'gap' | 'unsequenced'

export function classifyOutputSeq(seq: number | null, lastSeq: number): OutputSeqClass {
  if (seq === null) return 'unsequenced'
  if (seq <= lastSeq) return 'duplicate'
  if (lastSeq >= 0 && seq > lastSeq + 1) return 'gap'
  return 'accept'
}

export function canResyncGap(now: number, lastResyncAt: number, cooldownMs = GAP_RESYNC_COOLDOWN_MS): boolean {
  if (!Number.isFinite(cooldownMs) || cooldownMs < 0) return false
  if (!Number.isFinite(lastResyncAt)) return true
  return now - lastResyncAt >= cooldownMs
}

export function deadlineExpired(deadline: number, now: number): boolean {
  return deadline > 0 && now >= deadline
}

export interface ByteDecoder {
  decode(input: Uint8Array, options?: { stream?: boolean }): string
}

/**
 * Decode one Socket.IO terminal frame. Strings are the legacy JSON protocol;
 * ArrayBuffer/TypedArray frames are negotiated binary output. A streaming
 * UTF-8 decoder keeps multibyte characters intact across frame boundaries.
 */
export function decodeTerminalChunk(data: unknown, decoder: ByteDecoder): string | null {
  if (typeof data === 'string') return data
  if (data instanceof ArrayBuffer) return decoder.decode(new Uint8Array(data), { stream: true })
  if (ArrayBuffer.isView(data)) {
    const view = data as ArrayBufferView
    return decoder.decode(new Uint8Array(view.buffer, view.byteOffset, view.byteLength), { stream: true })
  }
  return null
}
