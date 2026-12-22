/**
 * 手机终端辅助键栏:软键盘给不了的方向键 / 控制序列 / 常见符号,这里补齐。
 *
 * - 每个按键把原始字节交给 onKey(上层喂给 xterm 的 input()),走和软键盘
 *   完全同一条 onData 路径 —— 只读会话照样被拦下。
 * - 用 onClick 而不是 pointerdown 触发:键栏比屏幕宽、要横滑,pointerdown
 *   会让每次横滑都误触发一个键;click 在滑动时不会触发,天然只响应「点按」。
 *   焦点问题交给 PersistentTerminal.input() 之后重新 focus 终端来解决,
 *   这样不依赖 preventDefault,横滑也不会被打断。
 * - 触控目标 ≥44px(平台移动端规范)。
 */
import { useState } from 'react'
import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp } from 'lucide-react'
import { haptic } from '@/lib/haptic'
import { cn } from '@/lib/cn'

interface KeyDef {
  /** 按钮文字(方向键用图标) */
  label?: string
  icon?: React.ReactNode
  /** 发送的字节 */
  data: string
  aria: string
  /** 高亮(危险/常用,如 ^C) */
  accent?: boolean
}

const KEYS: KeyDef[] = [
  { label: 'Esc', data: '\x1b', aria: 'Esc' },
  { label: 'Tab', data: '\t', aria: 'Tab 补全' },
  { label: '^C', data: '\x03', aria: 'Ctrl-C 中断', accent: true },
  { label: '^D', data: '\x04', aria: 'Ctrl-D 结束输入' },
  { label: '^Z', data: '\x1a', aria: 'Ctrl-Z 挂起' },
  { label: '^L', data: '\x0c', aria: 'Ctrl-L 清屏' },
  { icon: <ChevronLeft size={18} />, data: '\x1b[D', aria: '方向键 左' },
  { icon: <ChevronUp size={18} />, data: '\x1b[A', aria: '方向键 上' },
  { icon: <ChevronDown size={18} />, data: '\x1b[B', aria: '方向键 下' },
  { icon: <ChevronRight size={18} />, data: '\x1b[C', aria: '方向键 右' },
  // 数字:部分手机软键盘在终端里打不出数字,这里给一条可靠通道
  ...'0123456789'.split('').map((d): KeyDef => ({ label: d, data: d, aria: `数字 ${d}` })),
  { label: '|', data: '|', aria: '竖线' },
  { label: '-', data: '-', aria: '减号' },
  { label: '~', data: '~', aria: '波浪号' },
  { label: '/', data: '/', aria: '斜杠' },
  { label: '空格', data: ' ', aria: '空格' },
]

export function TerminalKeyBar({ onKey, className }: { onKey: (data: string) => void; className?: string }) {
  const [pressed, setPressed] = useState<string | null>(null)
  const fire = (k: KeyDef) => {
    haptic('light')
    onKey(k.data)
  }
  return (
    <div
      role="toolbar"
      aria-label="终端辅助键"
      className={cn(
        'flex items-stretch gap-1 overflow-x-auto no-scrollbar px-1.5 py-1 shrink-0',
        'border-t bg-surface-2',
        className,
      )}
    >
      {KEYS.map((k) => (
        <button
          key={k.aria}
          type="button"
          aria-label={k.aria}
          title={k.aria}
          onPointerDown={() => setPressed(k.aria)}
          onPointerUp={() => setPressed(null)}
          onPointerLeave={() => setPressed(null)}
          onPointerCancel={() => setPressed(null)}
          onClick={() => fire(k)}
          className={cn(
            'flex h-11 min-w-[44px] shrink-0 items-center justify-center rounded-lg px-2',
            'text-[12px] font-mono select-none transition-colors',
            k.accent ? 'text-bad' : 'text-ink-soft',
            pressed === k.aria ? 'bg-ink/15' : 'bg-ink/5 active:bg-ink/15',
          )}
        >
          {k.icon ?? k.label}
        </button>
      ))}
    </div>
  )
}
