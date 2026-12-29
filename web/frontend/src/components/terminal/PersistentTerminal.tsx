import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { Loader2, RotateCw } from 'lucide-react'
import { preloadSocketIO } from '@/components/pod/TerminalPane'
import { terminalClient, type TerminalSocket } from './terminalClient'
import { createNativeTerminalSocket, preferNativeTerminalWs } from './terminalNativeWs'
import { useEditorPrefsStore } from '@/stores/editorPrefs'
import { useThemeStore } from '@/stores/theme'
import { terminalThemes } from './terminalTheme'
import { decodeOsc52, writeClipboard } from './terminalClipboard'
import { parseRestoreEvent, restoreRetryDelay, restoreStateLabel, RETRYABLE_RESTORE_CODES } from './terminalRestore'
import { ActionSheet } from '@/components/ui/ActionSheet'
import type { TerminalRestoreState } from './terminalClient'
import {
  ATTACH_WATCHDOG_MS, STABLE_RESET_MS, attachReconnectDelay, isPermanentTerminalError,
  isRetryableDetach, outputSeq, resetSnapshotWrite, shouldAttachOnResume,
  snapshotLastSeq, socketReconnectDelay,
} from './terminalReconnect'
import {
  canResyncGap, classifyOutputSeq, createBatcher, deadlineExpired, decodeTerminalChunk,
} from './terminalStream'

type SocketEntry = { socket: TerminalSocket; consumers: number }
const socketsByTerminal = new Map<string, SocketEntry>()
const socketCloseTimers = new Map<string, ReturnType<typeof setTimeout>>()

function acquireSharedSocket(io: any, terminalId: string): TerminalSocket {
  const pending = socketCloseTimers.get(terminalId)
  if (pending) { clearTimeout(pending); socketCloseTimers.delete(terminalId) }
  let entry = socketsByTerminal.get(terminalId)
  if (!entry) {
    const socket = preferNativeTerminalWs()
      ? createNativeTerminalSocket(terminalId)
      : (io('/', {
          query: { terminal_id: terminalId },
          transports: ['websocket', 'polling'],
          tryAllTransports: true,
          reconnection: true,
          reconnectionDelay: socketReconnectDelay(0),
          reconnectionDelayMax: 15_000,
          randomizationFactor: 0.2,
          reconnectionAttempts: Infinity,
          timeout: ATTACH_WATCHDOG_MS,
        }) as TerminalSocket)
    entry = { socket, consumers: 0 }
    socketsByTerminal.set(terminalId, entry)
  }
  entry.consumers += 1
  return entry.socket
}

function releaseSharedSocket(socket: TerminalSocket, terminalId: string) {
  const entry = socketsByTerminal.get(terminalId)
  if (!entry || entry.socket !== socket) return
  entry.consumers = Math.max(0, entry.consumers - 1)
  if (entry.consumers > 0) return
  const timer = setTimeout(() => {
    socketCloseTimers.delete(terminalId)
    const cur = socketsByTerminal.get(terminalId)
    if (!cur || cur.consumers > 0 || cur.socket !== socket) return
    try { socket.close() } catch { /* ignore */ }
    socketsByTerminal.delete(terminalId)
  }, 20_000)
  socketCloseTimers.set(terminalId, timer)
}

function forceReconnectSocket(terminalId: string) {
  const entry = socketsByTerminal.get(terminalId)
  if (!entry) return
  entry.consumers = 0
  socketCloseTimers.delete(terminalId)
  try { entry.socket.disconnect() } catch { try { entry.socket.close() } catch { /* ignore */ } }
  socketsByTerminal.delete(terminalId)
}

export interface PersistentTerminalHandle {
  fit: () => void
  getFontSize: () => number
  setFontSize: (px: number) => void
  /** 手机辅助键栏等:注入一段按键数据(走 onData → 输入缓冲) */
  input: (data: string) => void
  /** 粘贴一段文本:xterm 的 paste 自行处理 bracketed paste 与换行归一 */
  paste: (text: string) => void
  /** 打开复制菜单(复制选中内容 / 复制全部输出) */
  openCopyMenu: () => void
}
export interface PersistentTerminalProps {
  pod: string
  terminalId: string
  active: boolean
  visible: boolean
  canWrite: boolean
  onStatus: (state: string, writer: string | null, terminalId: string) => void
  onRestoreStatus?: (state: TerminalRestoreState, snapshotAt: string | null, reason: string, terminalId: string) => void
}

/** One active view only: switching tabs disposes both xterm and its socket. */
export const PersistentTerminal = forwardRef<PersistentTerminalHandle, PersistentTerminalProps>(
  function PersistentTerminal({ pod, terminalId, active, visible, onStatus, onRestoreStatus }, ref) {
    const hostRef = useRef<HTMLDivElement>(null)
    const termRef = useRef<any>(null)
    const fitRef = useRef<() => void>(() => {})
    const fontSize = useEditorPrefsStore((s) => s.terminalFontSize)
    const setFontSize = useEditorPrefsStore((s) => s.setTerminalFontSize)
    const dark = useThemeStore((s) => s.resolved === 'dark')
    const [nonce, setNonce] = useState(0)
    const [reconnecting, setReconnecting] = useState(false)
    const [status, setStatus] = useState<'connecting' | 'open' | 'readonly' | 'closed' | 'error' | TerminalRestoreState>('connecting')
    const [restoreInfo, setRestoreInfo] = useState<{ state: TerminalRestoreState; snapshotAt: string | null; restoreReason: string } | null>(null)
    const [retrying, setRetrying] = useState(false)
    const [takingOver, setTakingOver] = useState(false)
    const [error, setError] = useState('')
    const [hasSelection, setHasSelection] = useState(false)
    const [clipboardRetry, setClipboardRetry] = useState<string | null>(null)
    const [clipboardMessage, setClipboardMessage] = useState('')
    // 复制菜单(ActionSheet)开关,由宿主经 ref.openCopyMenu() 打开。
    const [copyMenuOpen, setCopyMenuOpen] = useState(false)
    const clipboardWritable = useRef(false)
    const callbacks = useRef({ onStatus, onRestoreStatus })
    callbacks.current = { onStatus, onRestoreStatus }
    const attachedOnce = useRef(false)
    const takeOverActionRef = useRef<() => void>(() => {})
    // xterm 的选区可能在点「复制」按钮/被抢焦点时被清空(按钮在 xterm 宿主之外),
    // 因此记住最后一次非空选区,复制时优先用实时选区、取不到再回退到它。
    const lastSelectionRef = useRef('')

    const copyText = async (text: string, fromApp: boolean) => {
      if (!text) return
      setClipboardMessage('')
      try {
        await writeClipboard(text)
        setClipboardRetry(null)
        setClipboardMessage('已复制')
      } catch {
        // Background OSC52 writes, and some browsers even for a click, are
        // blocked by user-activation rules. Keep the text so an explicit click
        // on the retry button (a fresh gesture) can reliably write it.
        void fromApp
        setClipboardRetry(text)
        setClipboardMessage('复制失败，请点「点击复制到浏览器」')
      }
    }
    const copySelection = () => {
      const text = termRef.current?.getSelection() || lastSelectionRef.current
      if (text) void copyText(text, false)
    }
    // 「已复制 / 复制失败」提示几秒后自动消失,否则会一直挂在右上角
    useEffect(() => {
      if (!clipboardMessage) return
      const t = window.setTimeout(() => setClipboardMessage(''), 2000)
      return () => window.clearTimeout(t)
    }, [clipboardMessage])

    useImperativeHandle(ref, () => ({
      fit: () => fitRef.current(),
      getFontSize: () => fontSize,
      setFontSize: (px) => { setFontSize(px); fitRef.current() },
      // 手机辅助键栏:把按键喂给 xterm(触发 onData → 现有输入缓冲)。
      // 只读会话由 onData/flushInput 的 disableStdin 判定拦下,这里不必判断。
      // 键栏按钮按下会把焦点挪出 xterm(软键盘收起),注入后把焦点还回去。
      input: (data: string) => {
        try {
          termRef.current?.input?.(data, true)
          if (!termRef.current?.options.disableStdin) termRef.current?.focus?.()
        } catch { /* 未挂载 */ }
      },
      // 粘贴文本:xterm 的 paste 会自行处理 bracketed paste 包裹与换行归一,
      // 这里不自己拼转义序列。注入后把焦点还给终端(若非只读)。
      paste: (text: string) => {
        try {
          termRef.current?.paste?.(text)
          if (!termRef.current?.options.disableStdin) termRef.current?.focus?.()
        } catch { /* 未挂载 */ }
      },
      // 打开复制菜单:只翻一个 component state,菜单项在渲染期读取实时选区。
      openCopyMenu: () => setCopyMenuOpen(true),
    }), [fontSize, setFontSize])

    useEffect(() => {
      if (!active) return
      let disposed = false
      let socket: TerminalSocket | null = null
      let term: any = null
      let observer: ResizeObserver | null = null
      let wheelTarget: HTMLElement | null = null
      let onWheel: ((event: WheelEvent) => void) | null = null
      let retryTimer: ReturnType<typeof setTimeout> | null = null
      let watchdogTimer: ReturnType<typeof setTimeout> | null = null
      let stableTimer: ReturnType<typeof setTimeout> | null = null
      const focusTimers: ReturnType<typeof setTimeout>[] = []
      let attachAttempts = 0
      let restoreAttempts = 0
      let hidden = typeof document !== 'undefined' && document.hidden
      let attachedClean = false
      let attachPending = false
      let sentCols = 0
      let sentRows = 0
      let resizeTimer: ReturnType<typeof setTimeout> | null = null
      let resizeDeadline = 0
      let fitRaf = 0
      let inputBuffer = ''
      let inputTimer: ReturnType<typeof setTimeout> | null = null
      let inputDeadline = 0
      let binaryDecoder = new TextDecoder('utf-8')
      const resetBinaryDecoder = () => { binaryDecoder = new TextDecoder('utf-8') }
      // 手机软键盘兜底(见 term.open 后 textarea input 监听的注释):
      let taInputTarget: HTMLTextAreaElement | null = null
      let taInputHandler: ((e: InputEvent) => void) | null = null
      // 最近 xterm 经 onData 发出的数据(用于判断 input 事件是否已被 xterm 处理)
      const recentEmit: { text: string; at: number }[] = []
      const registeredListeners: Array<{ event: string; handler: (payload: any) => void }> = []
      let sendAttach: (takeOver?: boolean, resync?: boolean) => void = () => {}
      const flushResize = () => {
        resizeTimer = null
        resizeDeadline = 0
        if (disposed || !term || !socket?.connected || !attachedClean) return
        if (term.cols === sentCols && term.rows === sentRows) return
        sentCols = term.cols; sentRows = term.rows
        terminalClient.resize(socket, terminalId, connectionId, term.cols, term.rows)
      }
      const sendInputText = (text: string) => {
        let start = 0
        while (start < text.length) {
          let end = Math.min(text.length, start + 32768)
          if (end < text.length) {
            const code = text.charCodeAt(end - 1)
            if (code >= 0xd800 && code <= 0xdbff) end -= 1
          }
          terminalClient.input(socket as TerminalSocket, terminalId, connectionId, text.slice(start, end))
          start = end
        }
      }
      const flushInput = () => {
        if (inputTimer) { clearTimeout(inputTimer); inputTimer = null }
        inputDeadline = 0
        if (!inputBuffer) return
        const data = inputBuffer
        inputBuffer = ''
        if (socket?.connected && term && !term.options.disableStdin) sendInputText(data)
      }
      const clearWatchdog = () => {
        if (watchdogTimer) clearTimeout(watchdogTimer)
        watchdogTimer = null
      }
      const clearAttachRetry = () => {
        if (retryTimer) clearTimeout(retryTimer)
        retryTimer = null
      }
      const scheduleAttach = (delay: number) => {
        clearAttachRetry()
        if (disposed || hidden || delay <= 0) return
        setRetrying(true)
        retryTimer = setTimeout(() => { retryTimer = null; setRetrying(false); sendAttach() }, delay)
      }
      const onVisibility = () => {
        hidden = document.hidden
        if (hidden || disposed) { clearAttachRetry(); setRetrying(false); return }
        // Resume immediately; backoff restarts only if this attach fails.
        if (!socket?.connected) (socket as any)?.open?.()
        else if (shouldAttachOnResume(attachedClean)) sendAttach()
      }
      const onOnline = () => {
        if (hidden || disposed) return
        clearAttachRetry()
        if (!socket?.connected) (socket as any)?.open?.()
        else if (shouldAttachOnResume(attachedClean)) sendAttach()
      }
      document.addEventListener('visibilitychange', onVisibility)
      window.addEventListener('online', onOnline)
      let oscHandler: { dispose(): void } | null = null
      const connectionId = `c_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`
      // Deadline-aware wheel batching: a late background timer cannot hold
      // accumulated scrolls until it wakes; the next event flushes synchronously.
      const scrollBatcher = createBatcher<number>({
        maxWaitMs: 30,
        maxItems: 16,
        now: () => performance.now(),
        flush: (steps) => {
          if (disposed || !socket?.connected) return
          let total = 0
          for (const step of steps) total += step
          if (!total) return
          const step = Math.max(-200, Math.min(200, total))
          terminalClient.scroll(socket, terminalId, connectionId, Math.abs(step), step > 0 ? 'up' : 'down')
          if (total !== step) scrollBatcher.push(total - step)
        },
      })
      setStatus('connecting'); setError(''); setRetrying(false); setReconnecting(false); setTakingOver(false)

      ;(async () => {
        try {
          const nativeWs = preferNativeTerminalWs()
          const [{ Terminal: XTerm }, { FitAddon }, io] = await Promise.all([
            import('@xterm/xterm'),
            import('@xterm/addon-fit'),
            nativeWs ? Promise.resolve(null) : preloadSocketIO(),
          ])
          await import('@xterm/xterm/css/xterm.css')
          if (disposed || !hostRef.current) return
          term = new XTerm({
            cursorBlink: true, fontSize, disableStdin: true,
            fontFamily: '"SF Mono", "Menlo", "Consolas", monospace',
            scrollback: 10000, allowProposedApi: true,
            theme: terminalThemes[dark ? 'dark' : 'light'],
          })
          const fit = new FitAddon()
          term.loadAddon(fit); term.open(hostRef.current); termRef.current = term
          // 手机软键盘的坑:数字/空格/标点在部分手机键盘上 keydown 报 Unidentified
          // (keyCode 229)、keypress 根本不触发,于是 xterm 的 keydown 取不到 key;
          // 而它唯一的 input 兜底 `_inputEvent` 又被 `_keyDownSeen` 抑制(keydown 与
          // input 之间往往没有 keyup)→ 这些键全丢(字母走 IME 合成路径所以没事)。
          // 这里在 xterm 之后给 textarea 再挂一个 input 监听:xterm 处理过的事件会
          // preventDefault(defaultPrevented=true)或刚经 onData 发过(recentEmit 命中)
          // → 跳过;被抑制、没人管的插入文本则直接送进终端并清空 textarea。
          taInputTarget = (term.textarea as HTMLTextAreaElement | null) ?? null
          if (taInputTarget) {
            taInputHandler = (ev: InputEvent) => {
              // 合成过程中的插入(insertCompositionText)交给输入法/合成逻辑处理,不兜底。
              if (ev.inputType === 'insertCompositionText') return
              if (ev.inputType !== 'insertText' || !ev.data || ev.isComposing) return
              if (ev.defaultPrevented) return
              const now = performance.now()
              // 去重窗口 80ms:超出窗口的旧 onData 记录不再算作"刚被 xterm 处理过"。
              while (recentEmit.length && now - recentEmit[0]!.at > 80) recentEmit.shift()
              if (recentEmit.some((r) => r.text.includes(ev.data!) || ev.data!.includes(r.text))) return
              if (!socket?.connected || term?.options.disableStdin) return
              sendInputText(ev.data!)
              if (taInputTarget) taInputTarget.value = ''
            }
            taInputTarget.addEventListener('input', taInputHandler)
          }
          // Own wheel scrolling at the terminal surface. This prevents parent
          // panes from stealing the gesture and works even when a fullscreen
          // application has focus; positive amounts move toward older output.
          wheelTarget = hostRef.current
          onWheel = (event: WheelEvent) => {
            if (!event.deltaY || !term) return
            event.preventDefault()
            const lineHeight = Math.max(12, term.options.fontSize || 14)
            const lines = Math.max(1, Math.min(20, Math.ceil(Math.abs(event.deltaY) / lineHeight)))
            if (term.buffer.active.type === 'alternate') {
              // Fullscreen TUIs use tmux's alternate screen and have no xterm
              // scrollback. Scroll via the dedicated tmux control channel so
              // observers can navigate copy-mode without writer permission.
              // Coalesce wheel bursts: one exec per RPC, not one per event.
              if (!socket?.connected) return
              scrollBatcher.push(event.deltaY < 0 ? lines : -lines)
            } else {
              term.scrollLines(event.deltaY < 0 ? lines : -lines)
            }
          }
          wheelTarget.addEventListener('wheel', onWheel, { passive: false })
          // xterm's parser buffers OSC sequences across writes and handles
          // both BEL and ST terminators, including sequences split by sockets.
          oscHandler = term.parser.registerOscHandler(52, (data: string) => {
            const text = decodeOsc52(data)
            if (text && clipboardWritable.current) void copyText(text, true)
            return true
          })
          term.onSelectionChange(() => {
            const sel = term.getSelection()
            if (sel) lastSelectionRef.current = sel
            setHasSelection(Boolean(sel))
          })
          fitRef.current = () => {
            if (disposed || !term) return
            const host = hostRef.current
            if (!host || host.clientWidth < 20 || host.clientHeight < 20) return
            try { fit.fit() } catch { return }
            if (socket?.connected && attachedClean && (term.cols !== sentCols || term.rows !== sentRows)) {
              const now = performance.now()
              if (resizeTimer && deadlineExpired(resizeDeadline, now)) {
                clearTimeout(resizeTimer)
                resizeTimer = null
                flushResize()
              }
              if (!resizeTimer && (term.cols !== sentCols || term.rows !== sentRows)) {
                resizeDeadline = now + 60
                resizeTimer = setTimeout(flushResize, 60)
              }
            }
          }
          observer = new ResizeObserver(() => {
            if (disposed || fitRaf) return
            fitRaf = requestAnimationFrame(() => { fitRaf = 0; fitRef.current() })
          })
          observer.observe(hostRef.current)
          fitRef.current()

          // Same connection_id across reconnects: server releases the old lease
          // and sends a fresh snapshot, making late/duplicate seqs harmless.
          // One socket is shared by all terminals in this page: terminal_id /
          // connection_id filter events, and switching/reopening saves a
          // handshake and one server thread per terminal.
          socket = acquireSharedSocket(io, terminalId)
          const on = (event: string, handler: (payload: any) => void) => {
            registeredListeners.push({ event, handler })
            socket!.on(event, handler)
          }
          let lastSeq = -1
          let lastResyncAt = -Infinity
          let awaitingSnapshot = false
          let pendingOutput: { seq: number | null; data: string }[] = []
          const applySnapshot = (msg: any) => {
            // Buffer live output until the authoritative snapshot and its sequence arrive.
            const seq = snapshotLastSeq(msg?.snapshot_seq)
            if (seq !== null) lastSeq = seq
            awaitingSnapshot = false
            resetBinaryDecoder()
            term.write(resetSnapshotWrite(msg.snapshot), () => {
              try { fit.fit() } catch { /* hidden */ }
            })
            const buffered = pendingOutput
            pendingOutput = []
            for (const item of buffered) {
              if (item.seq !== null && item.seq <= lastSeq) continue
              if (item.seq !== null) lastSeq = item.seq
              if (item.data) term.write(item.data)
            }
          }
          const finishAttach = (msg: any, readOnly: boolean) => {
            clipboardWritable.current = !readOnly
            term.options.disableStdin = readOnly
            sentCols = typeof msg.cols === 'number' ? msg.cols : term.cols
            sentRows = typeof msg.rows === 'number' ? msg.rows : term.rows
            attachAttempts = 0
            restoreAttempts = 0
            setRetrying(false)
            setError('')
            setStatus(readOnly ? 'readonly' : 'open')
            // 只读观察者如实上报 'readonly'(不是 'attached'),TerminalWorkspace
            // 才能据此把键栏切成"接管后可输入"的提示态。
            callbacks.current.onStatus(readOnly ? 'readonly' : 'attached', readOnly ? (msg.writer ?? null) : null, terminalId)
            attachedOnce.current = true
            setReconnecting(false)
            if (stableTimer) clearTimeout(stableTimer)
            stableTimer = setTimeout(() => {
              stableTimer = null
              if (!disposed) { attachAttempts = 0; restoreAttempts = 0 }
            }, STABLE_RESET_MS)
            fitRef.current()
            if (!readOnly) {
              term.focus()
              focusTimers.push(requestAnimationFrame(() => { if (!disposed) term?.focus() }))
              focusTimers.push(setTimeout(() => { if (!disposed) term?.focus() }, 100))
            }
          }
          const attached = (msg: any) => {
            if (disposed || msg?.connection_id !== connectionId) return
            clearWatchdog(); clearAttachRetry(); restoreAttempts = 0
            attachPending = false
            attachedClean = true
            setTakingOver(false)
            applySnapshot(msg)
            // The server decides whether this connection owns the writer lease.
            // Observers keep live output and scrolling but never send input.
            finishAttach(msg, msg.read_only === true)
          }
          const resumed = (msg: any) => {
            if (disposed || msg?.connection_id !== connectionId) return
            clearWatchdog(); clearAttachRetry(); restoreAttempts = 0
            attachPending = false
            attachedClean = true
            setTakingOver(false)
            resetBinaryDecoder()
            const seq = outputSeq(msg.seq)
            const text = decodeTerminalChunk(msg.data, binaryDecoder)
            if (seq !== null) lastSeq = seq
            if (text) term.write(text)
            awaitingSnapshot = false
            const buffered = pendingOutput
            pendingOutput = []
            for (const item of buffered) {
              if (item.seq !== null && item.seq <= lastSeq) continue
              if (item.seq !== null) lastSeq = item.seq
              if (item.data) term.write(item.data)
            }
            finishAttach(msg, msg.read_only === true)
          }
          sendAttach = (takeOver = false, resync = false) => {
            if (disposed || hidden || !socket?.connected) return
            if (attachPending && !takeOver && !resync) return
            clearAttachRetry(); clearWatchdog()
            attachPending = true
            terminalClient.attach(socket, {
              terminalId, connectionId, cols: term.cols, rows: term.rows, takeOver, resync,
              binaryOutput: true, resumeSeq: lastSeq >= 0 ? lastSeq : undefined,
            })
            watchdogTimer = setTimeout(() => {
              watchdogTimer = null
              attachPending = false
              if (disposed || hidden) return
              // A late response can still attach us; a fresh same-CID attach is idempotent.
              scheduleAttach(attachReconnectDelay(attachAttempts++))
            }, ATTACH_WATCHDOG_MS)
          }
          takeOverActionRef.current = () => {
            if (disposed || !socket?.connected) return
            setTakingOver(true)
            sendAttach(true)
          }
          const connectHandler = () => {
            if (disposed) return
            attachedClean = false; attachPending = false; setTakingOver(false)
            setStatus('connecting'); setError('')
            sendAttach()
          }
          on('connect', connectHandler)
          on('terminal_attached', attached)
          on('terminal_resumed', resumed)
          on('terminal_restore_status', (msg: any) => {
            if (disposed || (msg?.terminal_id && msg.terminal_id !== terminalId) ||
              (msg?.connection_id && msg.connection_id !== connectionId)) return
            const event = parseRestoreEvent(msg || {})
            if (!event) return
            setRestoreInfo(event)
            setStatus(event.state)
            setError(event.state === 'restore_failed' ? event.restoreReason || '终端恢复失败' : '')
            callbacks.current.onRestoreStatus?.(event.state, event.snapshotAt, event.restoreReason, terminalId)
            if (event.state === 'restored' && typeof msg.snapshot === 'string') applySnapshot(msg)
            if (event.state === 'waiting_pod' || event.state === 'restoring') restoreAttempts = 0
            if (event.state === 'restore_failed') {
              term.options.disableStdin = true
              clipboardWritable.current = false
              if (RETRYABLE_RESTORE_CODES.has(event.restoreReason)) {
                restoreAttempts += 1
                scheduleAttach(restoreRetryDelay(restoreAttempts - 1, hidden))
              }
            }
          })
          on('terminal_output', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId) return
            const seq = outputSeq(msg.seq)
            if (seq !== null && seq <= lastSeq) return
            if (seq !== null && !awaitingSnapshot && classifyOutputSeq(seq, lastSeq) === 'gap') {
              const now = performance.now()
              if (canResyncGap(now, lastResyncAt)) {
                // Ordered transport should never gap; if it does, drop this
                // packet and replace the stream with an authoritative snapshot.
                lastResyncAt = now
                awaitingSnapshot = true
                pendingOutput = []
                attachedClean = false
                setReconnecting(true)
                setStatus('connecting')
                sendAttach(false, true)
                return
              }
            }
            const text = decodeTerminalChunk(msg?.data, binaryDecoder)
            if (text === null) return
            if (awaitingSnapshot) { pendingOutput.push({ seq, data: text }); return }
            if (seq !== null) lastSeq = seq
            if (text) term.write(text)
          })
          on('terminal_status', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId) return
            const state = String(msg.status || '')
            if (state === 'reconnecting') {
              attachedClean = false; attachPending = false; clearWatchdog()
              term.options.disableStdin = true
              clipboardWritable.current = false
              setReconnecting(true)
              setStatus('connecting')
            }
            if (state === 'readonly') {
              // A takeover evicted this attachment: restore display but never input.
              attachedClean = false; attachPending = false
              term.options.disableStdin = true
              clipboardWritable.current = false
              setTakingOver(false)
              setStatus('readonly')
            }
            if (state === 'detached') {
              term.options.disableStdin = true
              clipboardWritable.current = false
              attachedClean = false; attachPending = false
              clearWatchdog(); clearAttachRetry()
              setTakingOver(false)
              if (msg.reason === 'takeover') {
                // Lost the writer lease: re-attach as a read-only observer so
                // live output continues and the takeover control stays usable.
                awaitingSnapshot = true
                pendingOutput = []
                setReconnecting(false)
                setStatus('readonly')
                scheduleAttach(attachReconnectDelay(0))
              } else if (isRetryableDetach(msg.reason)) {
                awaitingSnapshot = true
                pendingOutput = []
                setReconnecting(true)
                setStatus('connecting')
                scheduleAttach(attachReconnectDelay(attachAttempts++))
              } else {
                setStatus('closed')
              }
            }
            if (state === 'gone' || state === 'lost' || state === 'closed') setStatus('closed')
            callbacks.current.onStatus(state, null, terminalId)
          })
          on('terminal_busy', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId) return
            attachPending = false; clearWatchdog(); setTakingOver(false)
            term.options.disableStdin = true
            clipboardWritable.current = false
            setStatus('readonly')
          })
          on('terminal_wrong_node', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId) return
            attachPending = false; clearWatchdog(); clearAttachRetry(); setTakingOver(false)
            setError(msg?.error || '正在切换到正确的 realtime 节点…')
            setReconnecting(true)
            setStatus('connecting')
            forceReconnectSocket(terminalId)
            scheduleAttach(attachReconnectDelay(attachAttempts++))
          })
          on('terminal_error', (msg: any) => {
            if (disposed || msg?.connection_id !== connectionId) return
            if (msg.code === 'WRONG_NODE') {
              attachPending = false; clearWatchdog(); clearAttachRetry(); setTakingOver(false)
              setError(msg.error || '正在切换到正确的 realtime 节点…')
              setReconnecting(true)
              setStatus('connecting')
              forceReconnectSocket(terminalId)
              scheduleAttach(attachReconnectDelay(attachAttempts++))
              return
            }
            if (msg.code === 'BUSY' || msg.code === 'TAKEOVER_REQUIRED') {
              attachPending = false; clearWatchdog(); setTakingOver(false)
              term.options.disableStdin = true
              clipboardWritable.current = false
              setStatus('readonly')
              return
            }
            attachPending = false; setTakingOver(false)
            if (isPermanentTerminalError(msg.code)) {
              attachedClean = false; clearWatchdog(); clearAttachRetry()
              if (stableTimer) clearTimeout(stableTimer)
              term.options.disableStdin = true
              clipboardWritable.current = false
              setError(msg.error || msg.message || msg.code || '终端连接失败')
              setStatus('error')
              callbacks.current.onStatus('error', null, terminalId)
              return
            }
            if (RETRYABLE_RESTORE_CODES.has(msg.code)) {
              attachedClean = false; clearWatchdog()
              const state: TerminalRestoreState = msg.code === 'POD_NOT_RUNNING' ? 'waiting_pod' : 'restoring'
              restoreAttempts += 1
              attachAttempts += 1
              setRestoreInfo({ state, snapshotAt: null, restoreReason: msg.code })
              setStatus(state)
              callbacks.current.onRestoreStatus?.(state, null, msg.code, terminalId)
              scheduleAttach(restoreRetryDelay(restoreAttempts - 1, hidden))
              return
            }
            // Unknown protocol failures are treated as transient until a permanent code arrives.
            if (socket?.connected) {
              attachedClean = false; clearWatchdog()
              term.options.disableStdin = true
              clipboardWritable.current = false
              awaitingSnapshot = true
              setReconnecting(true)
              setStatus('connecting')
              scheduleAttach(attachReconnectDelay(attachAttempts++))
              return
            }
            setError(msg.error || msg.message || msg.code || '终端连接失败')
            setStatus('error')
            callbacks.current.onStatus('error', null, terminalId)
          })
          on('disconnect', () => {
            if (disposed) return
            attachedClean = false; attachPending = false
            clearWatchdog(); clearAttachRetry(); setTakingOver(false)
            term.options.disableStdin = true
            clipboardWritable.current = false
            awaitingSnapshot = true
            pendingOutput = []
            resetBinaryDecoder()
            setReconnecting(true)
            setStatus('connecting'); setError('')
          })
          on('connect_error', (e: any) => {
            if (!disposed) {
              attachedClean = false; attachPending = false
              setError(''); setReconnecting(true); setStatus('connecting')
            }
          })
          if (socket.connected) connectHandler()
          term.onData((data: string) => {
            recentEmit.push({ text: data, at: performance.now() })
            if (recentEmit.length > 64) recentEmit.splice(0, recentEmit.length - 64)
            if (!socket?.connected || term?.options.disableStdin) return
            if (inputTimer && deadlineExpired(inputDeadline, performance.now())) flushInput()
            inputBuffer += data
            if (inputBuffer.length >= 16384) { flushInput(); return }
            if (!inputTimer) {
              inputDeadline = performance.now() + 8
              inputTimer = setTimeout(flushInput, 0)
            }
          })
          term.attachCustomKeyEventHandler((e: KeyboardEvent) => {
            if (e.type !== 'keydown' || e.altKey) return true
            const k = e.key.toLowerCase()
            if ((e.ctrlKey || e.metaKey) && k === 'c') {
              if (!term.hasSelection()) return true
              // xterm selections live in its canvas/textarea, not a DOM range,
              // so returning false alone leaves the browser with nothing to copy.
              e.preventDefault()
              void copyText(term.getSelection() || lastSelectionRef.current, false)
              return false
            }
            if ((e.ctrlKey || e.metaKey) && k === 'v') return false
            return true
          })
        } catch (e: any) {
          if (!disposed) { setError(e?.message || String(e)); setStatus('error') }
        }
      })()
      return () => {
        disposed = true
        document.removeEventListener('visibilitychange', onVisibility)
        window.removeEventListener('online', onOnline)
        clearAttachRetry(); clearWatchdog()
        if (resizeTimer) clearTimeout(resizeTimer)
        if (inputTimer) { clearTimeout(inputTimer); inputTimer = null }
        inputBuffer = ''
        scrollBatcher.close()
        if (fitRaf) cancelAnimationFrame(fitRaf)
        if (stableTimer) clearTimeout(stableTimer)
        for (const timer of focusTimers) {
          if (typeof timer === 'number') cancelAnimationFrame(timer)
          else clearTimeout(timer)
        }
        focusTimers.length = 0
        clipboardWritable.current = false
        oscHandler?.dispose()
        observer?.disconnect()
        if (wheelTarget && onWheel) wheelTarget.removeEventListener('wheel', onWheel)
        if (taInputTarget && taInputHandler) taInputTarget.removeEventListener('input', taInputHandler)
        taInputHandler = null; taInputTarget = null
        if (socket?.connected) terminalClient.detach(socket, terminalId, connectionId)
        if (socket) {
          for (const { event, handler } of registeredListeners) socket.off(event, handler)
          releaseSharedSocket(socket, terminalId)
        }
        try { term?.dispose() } catch { /* ignore */ }
        termRef.current = null; socket = null; term = null
        fitRef.current = () => {}
        takeOverActionRef.current = () => {}
      }
    }, [pod, terminalId, active, nonce]) // fontSize is applied live below

    useEffect(() => {
      if (!visible) return
      // A hidden xterm cannot measure its container. Refit and restore focus
      // when its kept-alive tab becomes visible; no new socket or attach.
      const frame = requestAnimationFrame(() => {
        fitRef.current()
        if (!termRef.current?.options.disableStdin) termRef.current?.focus()
      })
      return () => cancelAnimationFrame(frame)
    }, [visible])

    useEffect(() => {
      if (termRef.current) termRef.current.options.theme = terminalThemes[dark ? 'dark' : 'light']
    }, [dark])

    useEffect(() => {
      if (termRef.current) {
        termRef.current.options.fontSize = fontSize
        fitRef.current()
      }
    }, [fontSize])

    return <div className="relative h-full min-h-0 w-full bg-surface-4">
      <div ref={hostRef} className="absolute inset-0 p-2" onPointerDown={() => termRef.current?.focus()} />
      <div className="absolute right-3 top-2 z-10 flex items-center gap-2">
        {status === 'readonly' && <div className="pointer-events-none flex items-center gap-1.5 rounded bg-surface-1/90 px-2 py-1 text-[11px] text-warn-fg" role="status">
          <span>只读</span>
          <button onClick={() => takeOverActionRef.current()} disabled={takingOver}
            title="接管写入权，原连接将转为只读"
            className="pointer-events-auto rounded bg-amber-500 px-1.5 py-0.5 text-[11px] font-medium text-black hover:bg-amber-400 disabled:opacity-50">
            {takingOver ? '接管中…' : '接管'}
          </button>
        </div>}
        {clipboardMessage && <span className="rounded bg-surface-1/90 px-2 py-1 text-[11px] text-ink-soft">{clipboardMessage}</span>}
        {hasSelection && <button onPointerDown={(e) => e.preventDefault()} onClick={copySelection} className="rounded bg-surface-1/90 px-2 py-1 text-[11px] text-ink-soft hover:bg-surface-2 hover:text-ink">复制选中内容</button>}
        {clipboardRetry && <button onPointerDown={(e) => e.preventDefault()} onClick={() => void copyText(clipboardRetry, false)} className="rounded bg-amber-500 px-2 py-1 text-[11px] font-medium text-black hover:bg-amber-400">点击复制到浏览器</button>}
      </div>
      {status === 'connecting' && !attachedOnce.current && <div className="pointer-events-none absolute inset-0 flex items-center justify-center gap-2 bg-surface-4 text-xs text-ink-soft">
        <Loader2 size={15} className="animate-spin" />正在恢复终端…
      </div>}
      {(status === 'waiting_pod' || status === 'restoring' || status === 'restore_failed') && <div className="pointer-events-none absolute inset-x-0 top-2 z-10 flex flex-col items-center gap-1 text-center text-xs text-ink-soft">
        <span className="flex items-center gap-2 rounded bg-surface-1/90 px-3 py-1.5">
          {status !== 'restore_failed' && <Loader2 size={14} className="animate-spin" />}
          {restoreStateLabel(status, restoreInfo?.snapshotAt ?? null)}
          {retrying && status !== 'restore_failed' ? '（自动重试）' : ''}
        </span>
        {status === 'restore_failed' && restoreInfo?.restoreReason && <span className="rounded bg-surface-1/90 px-2 py-1 text-[11px] text-warn-fg">{restoreInfo.restoreReason}</span>}
        {status === 'restore_failed' && <button onClick={() => setNonce((n) => n + 1)} className="pointer-events-auto flex items-center gap-2 rounded bg-ink/10 px-3 py-1.5 hover:bg-ink/15">
          <RotateCw size={14} />重试恢复
        </button>}
      </div>}
      {restoreInfo?.state === 'restored' && <div className="pointer-events-none absolute bottom-3 left-3 right-3 rounded bg-surface-1/90 px-3 py-2 text-xs text-accent-link" role="status">
        {restoreStateLabel('restored', restoreInfo.snapshotAt)}
      </div>}
      {attachedOnce.current && reconnecting && status === 'connecting' && <div className="pointer-events-none absolute right-3 top-2 z-10 flex items-center gap-2 rounded bg-surface-1/90 px-2 py-1 text-[11px] text-ink-soft" role="status">
        <Loader2 size={12} className="animate-spin" />正在重新连接{retrying ? '…' : ''}
      </div>}
      {status === 'error' && <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-surface-4 px-6 text-center text-sm text-ink-soft">
        <span className="whitespace-pre-wrap break-words">{error || '连接失败'}</span>
        <button onClick={() => setNonce((n) => n + 1)} className="flex items-center gap-2 rounded bg-ink/10 px-3 py-2 hover:bg-ink/15">
          <RotateCw size={14} />重新连接
        </button>
      </div>}
      {status === 'closed' && <div className="pointer-events-none absolute bottom-3 left-3 rounded bg-surface-1/90 px-2 py-1 text-xs text-muted">会话已结束</div>}
      {/* 复制菜单:复用已有的 copyText(内部已处理失败重试提示),不新造剪贴板逻辑。 */}
      <ActionSheet
        open={copyMenuOpen}
        onClose={() => setCopyMenuOpen(false)}
        title="复制"
        items={[
          {
            key: 'copy-sel',
            label: '复制选中内容',
            // 无实时选区时禁用(选区可能已被菜单打开手势清空);点击时回退到最后一次非空选区。
            disabled: !termRef.current?.getSelection(),
            onClick: () => void copyText(termRef.current?.getSelection() || lastSelectionRef.current, false),
          },
          {
            key: 'copy-all',
            label: '复制全部输出',
            onClick: () => {
              // 先全选拿到整段输出,复制完再清掉选区,避免污染界面状态。
              termRef.current?.selectAll()
              void copyText(termRef.current?.getSelection() || '', false)
              termRef.current?.clearSelection()
            },
          },
        ]}
      />
    </div>
  },
)
