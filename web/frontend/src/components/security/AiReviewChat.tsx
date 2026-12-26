import { useEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Check, MessageSquare, Send, X } from 'lucide-react'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { DISPOSITION_LABEL, STATUS_LABEL, type AiModule } from '@/lib/security/ai'

function errMsg(e: any): string {
  return e?.message || e?.error || '操作失败'
}

function proposalText(module: AiModule, p: any): { label: string; detail: string } | null {
  if (!p || typeof p !== 'object') return null
  if (module === 'static') {
    const st = String(p.status || '')
    if (!st) return null
    return {
      label: `将发现状态改为「${STATUS_LABEL[st] || st}」`,
      detail: String(p.reason || ''),
    }
  }
  if (module === 'credential') {
    const d = String(p.disposition || '')
    if (!d) return null
    return {
      label: `将处置改为「${DISPOSITION_LABEL[d] || d}」`,
      detail: String(p.reason || ''),
    }
  }
  return null
}

export function AiReviewChat({ module, itemId, chat, onChanged, hint }: {
  module: AiModule
  itemId: string
  chat: any[]
  onChanged: () => void
  hint?: string
}) {
  const toast = useToastStore((s) => s.add)
  const [input, setInput] = useState('')
  const boxRef = useRef<HTMLDivElement>(null)
  const enc = encodeURIComponent(itemId)
  const base = `/security/ai/${module}/${enc}`

  useEffect(() => {
    setInput('')
  }, [module, itemId])

  useEffect(() => {
    const el = boxRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [chat.length])

  const chatMut = useMutation({
    mutationFn: (msg: string) => api.post(`${base}/chat`, { message: msg }, { timeoutMs: 120_000 }),
    onSuccess: () => { setInput(''); onChanged() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const applyMut = useMutation({
    mutationFn: (mid: number) => api.post(`${base}/chat/${mid}/apply`, {}, { timeoutMs: 30_000 }),
    onSuccess: () => { toast({ type: 'success', message: '已应用 AI 建议' }); onChanged() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const dismissMut = useMutation({
    mutationFn: (mid: number) => api.post(`${base}/chat/${mid}/dismiss`, {}),
    onSuccess: () => onChanged(),
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const send = () => {
    const msg = input.trim()
    if (!msg || chatMut.isPending) return
    chatMut.mutate(msg)
  }

  return (
    <aside className="rounded-md border border-line p-3 lg:sticky lg:top-0 flex flex-col max-h-[75vh]">
      <div className="flex items-center gap-1.5 text-sm font-medium text-ink pb-2 border-b border-line">
        <MessageSquare size={14} />和 AI 讨论
      </div>
      <div ref={boxRef} className="flex-1 overflow-y-auto py-2 space-y-2 min-h-40">
        {(chat || []).length === 0 && (
          <div className="text-xs text-muted py-6 text-center">
            {hint || '可以问 AI 这条记录的细节、依据与处置建议。'}
          </div>
        )}
        {(chat || []).map((m: any) => {
          const prop = proposalText(module, m.proposal)
          return (
            <div key={m.id}
              className={`text-xs rounded-md p-2 ${m.role === 'user'
                ? 'bg-surface-3 text-ink ml-6'
                : 'bg-surface-2 text-ink-2 mr-2'}`}>
              <div className="whitespace-pre-wrap break-words">{m.content}</div>
              {prop && (
                <div className="mt-2 border border-line rounded-md p-2 bg-surface-1 space-y-1">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <Badge variant={m.proposal_state === 'open' ? 'accent' : 'muted'}>
                      AI 建议 · {m.proposal_state || 'open'}
                    </Badge>
                    <span className="text-ink font-medium">{prop.label}</span>
                  </div>
                  {prop.detail && <div className="text-muted">理由：{prop.detail}</div>}
                  {m.proposal_state === 'open' && (
                    <div className="flex items-center gap-1.5 pt-1">
                      <Button size="sm" loading={applyMut.isPending}
                        onClick={() => applyMut.mutate(m.id)}>
                        <Check size={12} className="mr-1" />应用
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => dismissMut.mutate(m.id)}>
                        <X size={12} className="mr-1" />忽略
                      </Button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
      <div className="border-t border-line pt-2 flex gap-1.5">
        <textarea value={input} onChange={(e) => setInput(e.target.value)}
          placeholder="问 AI…（Enter 发送，Shift+Enter 换行）"
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              send()
            }
          }}
          className="flex-1 min-h-16 max-h-32 rounded-xs border border-line bg-surface-1 p-2 text-xs" />
        <Button size="sm" loading={chatMut.isPending} disabled={!input.trim()}
          onClick={send}>
          <Send size={13} />
        </Button>
      </div>
    </aside>
  )
}
