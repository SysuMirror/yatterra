import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { Loader2, RotateCw } from 'lucide-react'
import { preloadSocketIO } from '@/components/pod/TerminalPane'
import { terminalClient, type BusyInfo, type TerminalSocket } from './terminalClient'
import { useEditorPrefsStore } from '@/stores/editorPrefs'
import { decodeOsc52 } from './terminalClipboard'

export interface PersistentTerminalHandle {
  fit: () => void
  getFontSize: () => number
  setFontSize: (px: number) => void
}
export interface PersistentTerminalProps {
  pod: string
  terminalId: string
  active: boolean
  visible: boolean
  canWrite: boolean
  takeOver: boolean
  onBusy: (busy: BusyInfo | null, terminalId: string) => void
  onStatus: (state: string, writer: string | null, terminalId: string) => void
}

/** One active view only: switching tabs disposes both xterm and its socket. */
export const PersistentTerminal = forwardRef<PersistentTerminalHandle, PersistentTerminalProps>(
  function PersistentTerminal({ pod, terminalId, active, visible, takeOver, onBusy, onStatus }, ref) {
    const hostRef = useRef<HTMLDivElement>(null)
    const termRef = useRef<any>(null)
    const fitRef = useRef<() => void>(() => {})
    const fontSize = useEditorPrefsStore((s) => s.terminalFontSize)
    const setFontSize = useEditorPrefsStore((s) => s.setTerminalFontSize)
    const [nonce, setNonce] = useState(0)
    const [status, setStatus] = useState<'connecting' | 'open' | 'readonly' | 'closed' | 'error'>('connecting')
    const [error, setError] = useState('')
    const [hasSelection, setHasSelection] = useState(false)
    const [clipboardRetry, setClipboardRetry] = useState<string | null>(null)
    const [clipboardMessage, setClipboardMessage] = useState('')
    const clipboardWritable = useRef(false)
    const callbacks = useRef({ onBusy, onStatus })
    callbacks.current = { onBusy, onStatus }
    const attachedOnce = useRef(false)
    const takeOverRef = useRef(takeOver)
    takeOverRef.current = takeOver

    const copyText = async (text: string, fromApp: boolean) => {
      if (!text) return
      setClipboardMessage('')
      try {
        if (!navigator.clipboard?.writeText) throw new Error('Clipboard API unavailable')
        await navigator.clipboard.writeText(text)
        setClipboardRetry(null)
        setClipboardMessage('已复制')
      } catch {
        // Background OSC52 writes can be blocked by browser user-activation
        // rules. Keep the text so an explicit click can retry reliably.
        if (fromApp) setClipboardRetry(text)
        else setClipboardMessage('复制失败，请允许剪贴板权限')
      }
    }
    const copySelection = () => {
      const text = termRef.current?.getSelection()
      if (text) void copyText(text, false)
    }

    useImperativeHandle(ref, () => ({
      fit: () => fitRef.current(),
      getFontSize: () => fontSize,
      setFontSize: (px) => { setFontSize(px); fitRef.current() },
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
      let attachAttempts = 0
      let oscHandler: { dispose(): void } | null = null
      const connectionId = `c_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`
      setStatus('connecting'); setError(''); callbacks.current.onBusy(null, terminalId)

      ;(async () => {
        try {
          const [{ Terminal: XTerm }, { FitAddon }, io] = await Promise.all([
            import('@xterm/xterm'), import('@xterm/addon-fit'), preloadSocketIO(),
          ])
          await import('@xterm/xterm/css/xterm.css')
          if (disposed || !hostRef.current) return
          term = new XTerm({
            cursorBlink: true, fontSize,
            fontFamily: '"SF Mono", "Menlo", "Consolas", monospace',
            scrollback: 10000, allowProposedApi: true,
            theme: {
              background: '#1d1d1f', foreground: '#f5f5f7', cursor: '#0a84ff',
              selectionBackground: 'rgba(10,132,255,0.25)',
              black: '#3a3a3c', red: '#ff6b6b', green: '#5fd38d', yellow: '#f0c674',
              blue: '#6aa9ff', magenta: '#d18aff', cyan: '#5fd3d3', white: '#d8d8dc',
              brightBlack: '#7a7a7e', brightRed: '#ff8f8f', brightGreen: '#8ce8ac',
              brightYellow: '#ffd98a', brightBlue: '#9cc4ff', brightMagenta: '#e3aaff',
              brightCyan: '#8ce8e8', brightWhite: '#ffffff',
            },
          })
          const fit = new FitAddon()
          term.loadAddon(fit); term.open(hostRef.current); termRef.current = term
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
              // Fullscreen TUIs own the screen. tmux's WheelUpPane binding
              // enters copy-mode, whose history survives application redraws.
              if (!socket?.connected || term.options.disableStdin) return
              const buffer = term.buffer.active
              const button = event.deltaY < 0 ? 64 : 65
              const mouse = `\x1b[<${button};${buffer.cursorX + 1};${buffer.cursorY + 1}M`
              terminalClient.input(socket, terminalId, connectionId, mouse.repeat(lines))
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
          term.onSelectionChange(() => setHasSelection(Boolean(term.getSelection())))
          fitRef.current = () => {
            if (disposed || !term) return
            try { fit.fit() } catch { return }
            if (socket?.connected) terminalClient.resize(socket, terminalId, connectionId, term.cols, term.rows)
          }
          observer = new ResizeObserver(fitRef.current)
          observer.observe(hostRef.current)
          fitRef.current()

          // Same connection_id across reconnects: server releases the old lease
          // and sends a fresh snapshot, making late/duplicate seqs harmless.
          socket = io('/', {}) as TerminalSocket
          let lastSeq = -1
          const attached = (msg: any) => {
            if (disposed || msg?.connection_id !== connectionId) return
            term.reset()
            lastSeq = -1
            if (msg.snapshot) term.write(msg.snapshot, () => {
              try { fit.fit() } catch { /* hidden */ }
            })
            // The server decides whether this connection owns the writer lease.
            // Observers keep live output and scrolling but never send input.
            const readOnly = msg.read_only === true
            clipboardWritable.current = !readOnly
            term.options.disableStdin = readOnly
            attachAttempts = 0
            setError('')
            setStatus(readOnly ? 'readonly' : 'open')
            callbacks.current.onBusy(null, terminalId)
            callbacks.current.onStatus('attached', readOnly ? (msg.writer ?? null) : null, terminalId)
            attachedOnce.current = true
            fitRef.current()
            if (!readOnly) {
              term.focus()
              requestAnimationFrame(() => { if (!disposed) term?.focus() })
              setTimeout(() => { if (!disposed) term?.focus() }, 100)
            }
          }
          const sendAttach = () => {
            if (disposed || !socket?.connected) return
            terminalClient.attach(socket, { terminalId, connectionId, cols: term.cols, rows: term.rows, takeOver: takeOverRef.current && !attachedOnce.current })
          }
          socket.on('connect', sendAttach)
          socket.on('terminal_attached', attached)
          socket.on('terminal_output', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId || typeof msg.data !== 'string') return
            const seq = Number(msg.seq)
            if (Number.isFinite(seq)) {
              if (seq <= lastSeq) return
              lastSeq = seq
            }
            term.write(msg.data)
          })
          socket.on('terminal_status', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId) return
            const state = String(msg.status || '')
            if (state === 'readonly') {
              // A takeover evicted this attachment: restore display but never input.
              term.options.disableStdin = true
              clipboardWritable.current = false
              setStatus('readonly')
            }
            if (state === 'detached') {
              term.options.disableStdin = true
              clipboardWritable.current = false
              setStatus('closed')
            }
            if (state === 'gone' || state === 'lost' || state === 'closed') setStatus('closed')
            callbacks.current.onStatus(state, null, terminalId)
          })
          socket.on('terminal_busy', (msg: any) => {
            if (disposed || msg?.terminal_id !== terminalId) return
            callbacks.current.onBusy({ terminalId, writer: msg.writer ?? null, connectedAt: msg.connected_at }, terminalId)
            setStatus('readonly')
          })
          socket.on('terminal_error', (msg: any) => {
            if (disposed || msg?.connection_id !== connectionId) return
            if (msg.code === 'BUSY' || msg.code === 'TAKEOVER_REQUIRED') {
              callbacks.current.onBusy({ terminalId, writer: msg.writer ?? null }, terminalId)
              return
            }
            const permanent = ['FORBIDDEN', 'NOT_FOUND', 'POD_NOT_FOUND', 'POD_NOT_RUNNING', 'SESSION_GONE', 'BAD_TERMINAL', 'BAD_CONNECTION', 'RATE_LIMITED']
            if (!permanent.includes(msg.code) && socket?.connected && attachAttempts < 4) {
              const delay = Math.min(400 * 2 ** attachAttempts, 3000)
              attachAttempts += 1
              setStatus('connecting')
              retryTimer = setTimeout(sendAttach, delay)
              return
            }
            setError(msg.error || msg.message || msg.code || '终端连接失败')
            setStatus('error')
            callbacks.current.onStatus('error', null, terminalId)
          })
          socket.on('disconnect', () => { if (!disposed) setStatus('connecting') })
          socket.on('connect_error', (e: any) => {
            if (!disposed) { setError(String(e?.message || e)); setStatus('error') }
          })
          term.onData((data: string) => {
            if (socket?.connected && !term.options.disableStdin) terminalClient.input(socket, terminalId, connectionId, data)
          })
          term.attachCustomKeyEventHandler((e: KeyboardEvent) => {
            if (e.type !== 'keydown' || e.altKey) return true
            const k = e.key.toLowerCase()
            if ((e.ctrlKey || e.metaKey) && k === 'c') return term.hasSelection() ? false : true
            if ((e.ctrlKey || e.metaKey) && k === 'v') return false
            return true
          })
        } catch (e: any) {
          if (!disposed) { setError(e?.message || String(e)); setStatus('error') }
        }
      })()
      return () => {
        disposed = true
        if (retryTimer) clearTimeout(retryTimer)
        clipboardWritable.current = false
        oscHandler?.dispose()
        observer?.disconnect()
        if (wheelTarget && onWheel) wheelTarget.removeEventListener('wheel', onWheel)
        if (socket?.connected) terminalClient.detach(socket, terminalId, connectionId)
        try { socket?.close() } catch { /* ignore */ }
        try { term?.dispose() } catch { /* ignore */ }
        termRef.current = null; socket = null; term = null
        fitRef.current = () => {}
        callbacks.current.onBusy(null, terminalId)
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
      if (termRef.current) {
        termRef.current.options.fontSize = fontSize
        fitRef.current()
      }
    }, [fontSize])

    return <div className="relative h-full min-h-0 w-full bg-[#1d1d1f]">
      <div ref={hostRef} className="absolute inset-0 p-2" onPointerDown={() => termRef.current?.focus()} />
      <div className="absolute right-3 top-2 z-10 flex items-center gap-2">
        {clipboardMessage && <span className="rounded bg-black/60 px-2 py-1 text-[11px] text-white/60">{clipboardMessage}</span>}
        {hasSelection && <button onClick={copySelection} className="rounded bg-black/60 px-2 py-1 text-[11px] text-white/70 hover:bg-black/80 hover:text-white">复制选中内容</button>}
        {clipboardRetry && <button onClick={() => void copyText(clipboardRetry, false)} className="rounded bg-amber-500 px-2 py-1 text-[11px] font-medium text-black hover:bg-amber-400">点击复制到浏览器</button>}
      </div>
      {status === 'connecting' && <div className="pointer-events-none absolute inset-0 flex items-center justify-center gap-2 bg-[#1d1d1f] text-xs text-white/60">
        <Loader2 size={15} className="animate-spin" />正在恢复终端…
      </div>}
      {status === 'readonly' && <div className="pointer-events-none absolute right-3 top-10 rounded bg-black/60 px-2 py-1 text-[11px] text-amber-300">只读</div>}
      {status === 'error' && <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-[#1d1d1f] px-6 text-center text-sm text-white/70">
        <span className="whitespace-pre-wrap break-words">{error || '连接失败'}</span>
        <button onClick={() => setNonce((n) => n + 1)} className="flex items-center gap-2 rounded bg-white/10 px-3 py-2 hover:bg-white/15">
          <RotateCw size={14} />重新连接
        </button>
      </div>}
      {status === 'closed' && <div className="pointer-events-none absolute bottom-3 left-3 rounded bg-black/60 px-2 py-1 text-xs text-white/50">会话已结束</div>}
    </div>
  },
)
