import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowRightLeft, Check, List, Lock, LockOpen, MoreHorizontal, Pencil, Pin, PinOff, Plus, Power, UserRound, Users, X } from 'lucide-react'
import type { TerminalSession } from './terminalClient'
import { cn } from '@/lib/cn'

interface TerminalTabsProps {
  sessions: TerminalSession[]
  openIds: string[]
  activeId: string | null
  onSelect: (id: string) => void
  onClose: (id: string) => void
  onCreate: (scope?: 'personal' | 'shared') => void
  onTransfer: (id: string, scope: 'personal' | 'shared') => void
  onRename: (id: string, name: string) => void
  onFlags: (id: string, flags: { pinned?: boolean; locked?: boolean }) => void
  onKill: (id: string) => void
}

const scopeLabel = (scope: 'personal' | 'shared') => scope === 'shared' ? '共享终端' : '个人终端'

export function TerminalTabs({ sessions, openIds, activeId, onSelect, onClose, onCreate, onTransfer, onRename, onFlags, onKill }: TerminalTabsProps) {
  const [menu, setMenu] = useState<string | null>(null)
  const [anchor, setAnchor] = useState<{ top: number; right: number } | null>(null)
  const [submenuAnchor, setSubmenuAnchor] = useState<{ top: number; right: number } | null>(null)
  const openMenu = (value: string, el: HTMLButtonElement) => {
    const rect = el.getBoundingClientRect()
    const next = { top: rect.bottom + 4, right: window.innerWidth - rect.right }
    // The list keeps the coordinate of its trigger; only the submenu follows
    // the clicked row's three-dot button.
    if (value === 'list' || !anchor) setAnchor(next)
    if (value.startsWith('session:')) setSubmenuAnchor(next)
    setMenu(value)
  }
  const [renaming, setRenaming] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [killId, setKillId] = useState<string | null>(null)
  const [transferId, setTransferId] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const byId = new Map(sessions.map((s) => [s.id, s]))
  useEffect(() => {
    if (renaming) { setDraft(byId.get(renaming)?.name || ''); requestAnimationFrame(() => inputRef.current?.select()) }
  }, [renaming])
  useEffect(() => {
    if (!menu) return
    const close = (e: MouseEvent) => { const target = e.target as Element; if (!rootRef.current?.contains(target) && !target.closest('[data-terminal-menu]')) setMenu(null) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [menu])
  const commitRename = () => {
    const s = byId.get(renaming || '')
    const name = draft.trim()
    if (s && name && name !== s.name) onRename(s.id, name)
    setRenaming(null)
  }
  const row = (s: TerminalSession) => {
    const Icon = s.scope === 'shared' ? Users : UserRound
    return <Icon size={14} className={s.scope === 'shared' ? 'shrink-0 text-violet-400' : 'shrink-0 text-sky-400'} />
  }
  const menuItem = 'flex min-h-10 w-full items-center gap-2.5 px-3 text-left text-xs text-white/75 transition hover:bg-white/8 hover:text-white'

  return <div ref={rootRef} className="relative flex min-h-11 items-stretch gap-0.5 border-b border-white/10 bg-[#252527] px-1.5">
    <div className="flex min-w-0 flex-1 items-stretch gap-0.5 overflow-x-auto">
    {openIds.map((id) => {
      const s = byId.get(id)
      if (!s) return null
      const active = id === activeId
      return <div key={id} onDoubleClick={() => s.canManage && setRenaming(id)}
        className={cn('group relative flex shrink-0 items-center gap-1.5 rounded-t-lg border-x border-t px-2.5 text-xs transition-colors',
          active ? 'border-white/10 bg-[#1d1d1f] text-white' : 'border-transparent text-white/45 hover:bg-white/5 hover:text-white/80')}>
        {renaming === id ? <input ref={inputRef} value={draft} maxLength={64}
          onChange={(e) => setDraft(e.target.value)} onBlur={commitRename}
          onKeyDown={(e) => { if (e.key === 'Enter') commitRename(); if (e.key === 'Escape') setRenaming(null); e.stopPropagation() }}
          className="w-28 rounded border border-sky-400 bg-black/40 px-1.5 py-1 text-xs text-white outline-none" /> :
          <button onClick={() => onSelect(id)} className="flex min-w-0 max-w-44 items-center gap-2 py-2.5" title={`${scopeLabel(s.scope)} · ${s.owner}`}>
            {row(s)}<span className="truncate">{s.name}</span>
          </button>}
        {renaming !== id && <button aria-label={`关闭 ${s.name}`} title="关闭标签（会话继续运行）" onClick={(e) => { e.stopPropagation(); onClose(id) }}
          className={cn('grid size-6 place-items-center rounded hover:bg-white/15', active ? 'text-white/40' : 'opacity-0 group-hover:opacity-100')}><X size={12} /></button>}
      </div>
    })}
    </div>

    <div className="relative flex shrink-0 items-center">
      <button onClick={() => setMenu(menu === 'new' ? null : 'new')} title="新建终端" aria-label="新建终端"
        className="grid size-8 place-items-center rounded-lg text-white/45 transition hover:bg-white/10 hover:text-white"><Plus size={17} /></button>
      {menu === 'new' && <div className="absolute left-0 top-9 z-30 w-52 rounded-lg border border-white/10 bg-[#2c2c2e] p-1 text-xs shadow-xl">
        <div className="px-3 pb-1 pt-2 text-[10px] font-medium uppercase tracking-wider text-white/30">新建终端</div>
        <button onClick={() => { setMenu(null); onCreate('personal') }} className={menuItem}><UserRound size={15} className="text-sky-400" /><span><span className="block text-white/85">个人终端</span><span className="mt-0.5 block text-[10px] text-white/35">仅自己可见</span></span></button>
        <button onClick={() => { setMenu(null); onCreate('shared') }} className={menuItem}><Users size={15} className="text-violet-400" /><span><span className="block text-white/85">共享终端</span><span className="mt-0.5 block text-[10px] text-white/35">Pod 成员共同使用</span></span></button>
      </div>}
    </div>
    <button onMouseDown={(e) => e.preventDefault()} onClick={(e) => openMenu(menu === 'list' ? '' : 'list', e.currentTarget)} title="全部会话" aria-label="全部会话"
      className={cn('ml-auto flex shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-[11px] transition hover:bg-white/10 hover:text-white', menu === 'list' ? 'bg-white/10 text-white' : 'text-white/40')}>
      <List size={15} /><span className="hidden sm:inline">会话</span><span className="tabular-nums text-white/30">{sessions.length}</span>
    </button>
    {(menu === 'list' || menu?.startsWith('session:')) && anchor && createPortal(<div data-terminal-menu style={{ top: anchor.top, right: anchor.right, maxHeight: `min(640px, calc(100dvh - ${anchor.top + 8}px))` }} className="fixed z-[80] w-[min(360px,calc(100vw-2rem))] overflow-y-auto rounded-xl border border-white/10 bg-[#2c2c2e] p-2 text-xs text-white shadow-2xl">
      <div className="flex items-center justify-between px-2 pb-2 pt-1"><span className="font-medium text-white/85">全部会话</span><span className="text-[10px] text-white/30">关闭标签不会结束会话</span></div>
      {sessions.length === 0 && <p className="px-2 py-8 text-center text-white/35">还没有会话</p>}
      {(['personal', 'shared'] as const).map((scope) => {
        const group = sessions.filter((s) => s.scope === scope)
        if (!group.length) return null
        return <div key={scope} className="mb-1">
          <div className="flex items-center gap-1.5 px-2 py-1.5 text-[10px] text-white/30">{scope === 'shared' ? <Users size={12} /> : <UserRound size={12} />}{scopeLabel(scope)}</div>
          {group.map((s) => <div key={s.id} className={cn('group relative flex items-center gap-1 rounded-lg pr-1', s.id === activeId ? 'bg-sky-400/10' : 'hover:bg-white/5')}>
            <button onClick={() => { onSelect(s.id); setMenu(null) }} className="flex min-h-10 min-w-0 flex-1 items-center gap-2 px-2 text-left">
              {row(s)}<span className="min-w-0 flex-1"><span className="flex items-center gap-1.5"><span className="truncate text-white/80">{s.name}</span>{s.pinned && <Pin size={10} className="shrink-0 text-amber-400" />}{s.locked && <Lock size={10} className="shrink-0 text-white/35" />}</span><span className="mt-0.5 block truncate text-[10px] text-white/30">{s.owner}{s.writer ? ' · 正在使用' : ''}</span></span>
              {s.id === activeId && <Check size={13} className="shrink-0 text-sky-400" />}
            </button>
            {s.canManage && <button aria-label={`${s.name} 菜单`} onMouseDown={(e) => e.preventDefault()} onClick={(e) => openMenu(menu === idMenu(s.id) ? '' : idMenu(s.id), e.currentTarget)} className="grid size-8 shrink-0 place-items-center rounded text-white/30 hover:bg-white/10 hover:text-white"><MoreHorizontal size={14} /></button>}
          </div>)}
        </div>
      })}
    </div>, document.body)}

    {menu?.startsWith('session:') && submenuAnchor && (() => {
      const s = byId.get(menu.slice('session:'.length))
      if (!s) return null
      return createPortal(<div data-terminal-menu style={{ top: submenuAnchor.top, right: submenuAnchor.right }} className="fixed z-[90] w-48 overflow-hidden rounded-lg border border-white/10 bg-[#38383a] p-1 text-xs shadow-xl">
        <button onClick={() => { onSelect(s.id); setMenu(null); setRenaming(s.id) }} className={menuItem}><Pencil size={13} />重命名</button>
        <button onClick={() => { setMenu(null); setTransferId(s.id) }} className={menuItem}><ArrowRightLeft size={13} />变更权限</button>
        <button onClick={() => { setMenu(null); onFlags(s.id, { pinned: !s.pinned }) }} className={menuItem}>{s.pinned ? <PinOff size={13} /> : <Pin size={13} />}{s.pinned ? '取消置顶' : '固定置顶'}</button>
        <button onClick={() => { setMenu(null); onFlags(s.id, { locked: !s.locked }) }} className={menuItem}>{s.locked ? <LockOpen size={13} /> : <Lock size={13} />}{s.locked ? '解除锁定' : '锁定会话'}</button>
        <div className="my-1 h-px bg-white/8" />
        <button disabled={s.locked} title={s.locked ? '请先解除锁定' : '永久删除 tmux 会话及其进程'} onClick={() => { setMenu(null); setKillId(s.id) }} className={cn(menuItem, 'text-red-400 hover:bg-red-500/10 hover:text-red-300 disabled:cursor-not-allowed disabled:opacity-30')}><Power size={13} />永久删除会话</button>
      </div>, document.body)
    })()}

    {transferId && <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onMouseDown={() => setTransferId(null)}>
      <div role="alertdialog" aria-modal="true" onMouseDown={(e) => e.stopPropagation()} className="w-80 rounded-lg border border-white/10 bg-[#252527] p-5 text-white shadow-2xl">
        <h3 className="text-sm font-semibold">转移终端会话？</h3>
        <p className="mt-2 text-xs leading-5 text-white/60">“{byId.get(transferId)?.name}” 将转为{byId.get(transferId)?.scope === 'personal' ? '共享，Pod 成员可见' : '个人，仅自己可见'}。正在运行的进程不会中断。</p>
        <div className="mt-5 flex justify-end gap-2">
          <button onClick={() => setTransferId(null)} className="rounded px-3 py-1.5 text-xs text-white/70 hover:bg-white/10">取消</button>
          <button onClick={() => { const s = byId.get(transferId)!; setTransferId(null); onTransfer(s.id, s.scope === 'personal' ? 'shared' : 'personal') }} className="rounded bg-blue-600 px-3 py-1.5 text-xs hover:bg-blue-500">确认转移</button>
        </div>
      </div>
    </div>}
    {killId && <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onMouseDown={() => setKillId(null)}>
      <div role="alertdialog" aria-modal="true" onMouseDown={(e) => e.stopPropagation()} className="w-80 rounded-lg border border-white/10 bg-[#252527] p-5 text-white shadow-2xl">
        <h3 className="text-sm font-semibold">永久删除 tmux 会话？</h3>
        <p className="mt-2 text-xs leading-5 text-white/60">“{byId.get(killId)?.name}” 的 tmux 会话及其中正在运行的进程将被永久终止，此操作不可恢复。关闭标签页不会结束会话。</p>
        <div className="mt-5 flex justify-end gap-2">
          <button onClick={() => setKillId(null)} className="rounded px-3 py-1.5 text-xs text-white/70 hover:bg-white/10">取消</button>
          <button onClick={() => { const id = killId; setKillId(null); onKill(id) }} className="rounded bg-red-600 px-3 py-1.5 text-xs hover:bg-red-500">永久删除</button>
        </div>
      </div>
    </div>}
  </div>
}

const idMenu = (id: string) => `session:${id}`
