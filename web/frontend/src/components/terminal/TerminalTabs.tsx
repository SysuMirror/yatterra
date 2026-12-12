import { Fragment, useEffect, useRef, useState } from 'react'
import { ArrowRightLeft, MoreHorizontal, Pencil, Power, UserRound, Users, X } from 'lucide-react'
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
  onKill: (id: string) => void
}
export function TerminalTabs({ sessions, openIds, activeId, onSelect, onClose, onCreate, onTransfer, onRename, onKill }: TerminalTabsProps) {
  const [menu, setMenu] = useState<string | null>(null)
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
    const close = (e: MouseEvent) => { if (!rootRef.current?.contains(e.target as Node)) setMenu(null) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [menu])
  const commitRename = () => {
    const s = byId.get(renaming || '')
    const name = draft.trim()
    if (s && name && name !== s.name) onRename(s.id, name)
    setRenaming(null)
  }
  return <div ref={rootRef} className="flex min-h-10 items-stretch gap-0.5 overflow-x-auto border-b border-white/10 bg-[#252527] px-1.5">
    {openIds.map((id) => {
      const s = byId.get(id)
      if (!s) return null
      const active = id === activeId
      const index = openIds.indexOf(id)
      const previous = index > 0 ? byId.get(openIds[index - 1]!) : null
      return <Fragment key={id}>
        {(!previous || previous.scope !== s.scope) && <span className="flex shrink-0 items-end pb-1 pl-2 pr-1 text-[10px] text-white/30" title={s.scope === 'shared' ? '共享会话' : '个人会话'}>
          {s.scope === 'shared' ? '共享' : '个人'}
        </span>}
      <div onDoubleClick={() => s.canManage && setRenaming(id)}
        className={cn('group relative flex shrink-0 items-center gap-1.5 rounded-t-md border-x border-t px-2 text-xs transition-colors',
          active ? 'border-white/10 bg-[#1d1d1f] text-white' : 'border-transparent text-white/50 hover:bg-white/5 hover:text-white/80')}>
        {renaming === id ? <input ref={inputRef} value={draft} maxLength={64}
          onChange={(e) => setDraft(e.target.value)} onBlur={commitRename}
          onKeyDown={(e) => { if (e.key === 'Enter') commitRename(); if (e.key === 'Escape') setRenaming(null); e.stopPropagation() }}
          className="w-28 rounded border border-blue-400 bg-black/40 px-1 py-0.5 text-xs text-white outline-none" /> :
          <button onClick={() => onSelect(id)} className="max-w-40 truncate py-2" title={`${s.scope === 'shared' ? '共享' : '个人'} · ${s.owner}`}>
            {s.scope === 'shared' && <span className="mr-1 text-cyan-400">◇</span>}{s.name}
          </button>}
        {renaming !== id && <>
          <button aria-label={`关闭 ${s.name}`} title="关闭视图(会话继续运行)" onClick={(e) => { e.stopPropagation(); onClose(id) }}
            className={cn('rounded p-0.5 hover:bg-white/15', active ? 'text-white/50' : 'opacity-0 group-hover:opacity-100')}><X size={12} /></button>
          {s.canManage && <div className="relative">
            <button aria-label={`${s.name} 菜单`} onClick={(e) => { e.stopPropagation(); setMenu(menu === id ? null : id) }}
              className={cn('rounded p-0.5 hover:bg-white/15', active ? 'text-white/50' : 'opacity-0 group-hover:opacity-100')}><MoreHorizontal size={13} /></button>
            {menu === id && <div className="absolute right-0 top-6 z-30 w-36 rounded-md border border-white/10 bg-[#2c2c2e] py-1 text-xs shadow-xl">
              <button onClick={() => { setMenu(null); setRenaming(id) }} className="flex w-full items-center gap-2 px-3 py-2 hover:bg-white/10"><Pencil size={13} />重命名</button>
              <button onClick={() => { setMenu(null); setTransferId(id) }} className="flex w-full items-center gap-2 px-3 py-2 hover:bg-white/10"><ArrowRightLeft size={13} />{s.scope === 'personal' ? '转为共享会话' : '转为个人会话'}</button>
              <button onClick={() => { setMenu(null); setKillId(id) }} className="flex w-full items-center gap-2 px-3 py-2 text-red-400 hover:bg-red-500/10"><Power size={13} />结束会话</button>
            </div>}
          </div>}
        </>}
      </div>
      </Fragment>
    })}
    <button onClick={() => onCreate('personal')} title="新建个人会话（仅自己可见）" aria-label="新建个人会话"
      className="flex shrink-0 items-center rounded px-2 text-white/50 hover:bg-white/10 hover:text-white"><UserRound size={16} /></button>
    <button onClick={() => onCreate('shared')} title="新建共享会话（Pod 成员可见）" aria-label="新建共享会话"
      className="flex shrink-0 items-center rounded px-2 text-white/50 hover:bg-white/10 hover:text-white"><Users size={16} /></button>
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
        <h3 className="text-sm font-semibold">结束终端会话？</h3>
        <p className="mt-2 text-xs leading-5 text-white/60">“{byId.get(killId)?.name}” 中正在运行的进程将被终止。关闭标签页不会结束会话。</p>
        <div className="mt-5 flex justify-end gap-2">
          <button onClick={() => setKillId(null)} className="rounded px-3 py-1.5 text-xs text-white/70 hover:bg-white/10">取消</button>
          <button onClick={() => { const id = killId; setKillId(null); onKill(id) }} className="rounded bg-red-600 px-3 py-1.5 text-xs hover:bg-red-500">结束会话</button>
        </div>
      </div>
    </div>}
  </div>
}
