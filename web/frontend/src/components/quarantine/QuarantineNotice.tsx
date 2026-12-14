import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ShieldAlert, X } from 'lucide-react'
import { Link } from 'react-router'
import { Dialog } from '@/components/ui/Dialog'
import { quarantineApi } from '@/lib/security/quarantine'

const text = (v: unknown) => v == null ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v)

/** Entry warning for a quarantined Pod: modal once per session, then a small banner. */
export function QuarantineNotice({ pod, compact = false }: { pod: string; compact?: boolean }) {
  const query = useQuery({ queryKey: ['pod-quarantine', pod], queryFn: () => quarantineApi.podQuarantine(pod), staleTime: 15_000, retry: false })
  const data: any = query.data
  const active = Array.isArray(data) ? data : (data?.items || [])
  // Only an affirmative backend flag means quarantined. Status strings such as
  // "none" or "released" are informational and must not trigger the warning.
  const quarantined = data?.quarantined === true
  const status = text(data?.status || active[0]?.status || 'quarantined')
  const reason = text(data?.reason || active[0]?.reason)
  const generation = text(data?.generation ?? active[0]?.generation ?? '')
  const seenKey = `yatterra.quarantine.seen:${pod}:${generation}`
  const [modalOpen, setModalOpen] = useState(false)
  const [bannerDismissed, setBannerDismissed] = useState(false)

  useEffect(() => {
    if (!quarantined) return
    // Claim synchronously so IDE shell and embedded terminal cannot stack two modals.
    try {
      if (sessionStorage.getItem(seenKey)) return
      sessionStorage.setItem(seenKey, '1')
    } catch { /* storage may be unavailable */ }
    setModalOpen(true)
  }, [quarantined, seenKey])
  useEffect(() => { if (modalOpen) setBannerDismissed(false) }, [modalOpen])
  const acknowledge = () => {
    try { sessionStorage.setItem(seenKey, '1') } catch { /* storage may be unavailable */ }
    setModalOpen(false)
  }
  if (!quarantined) return null
  return <>
    <Dialog open={modalOpen} onClose={acknowledge} title="此 Pod 已被安全隔离" description={`${pod} · 状态 ${status}`}>
      <div className="space-y-3 text-sm">
        <p className="flex items-start gap-2 text-warn"><ShieldAlert size={16} className="mt-0.5 shrink-0" />进入终端或 IDE 不会自动解除隔离。GPU、CPU 或出网可能受到限制。</p>
        {reason && <div><div className="mb-1 font-medium">隔离原因</div><p className="whitespace-pre-wrap break-words rounded-md bg-surface-2 p-3 text-muted">{reason}</p></div>}
        <div className="flex flex-wrap justify-end gap-2 pt-2"><Link to="/ops/scan" onClick={acknowledge} className="rounded-md border border-line px-3 py-2 text-sm hover:bg-surface-2">查看处置</Link><button onClick={acknowledge} className="rounded-md bg-surface-3 px-3 py-2 text-sm hover:bg-surface-2">我已知晓</button></div>
      </div>
    </Dialog>
    {!bannerDismissed && !modalOpen && <div className={compact ? 'relative flex shrink-0 flex-wrap items-center gap-2 border-b border-amber-500/30 bg-[#302a1e] px-3 py-1.5 text-[11px] text-amber-100' : 'relative flex items-start gap-2 border-b border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-xs text-amber-200'} role="status">
      <ShieldAlert size={13} className="shrink-0" />
      <span className="min-w-0 flex-1 break-words">安全隔离 · {status}{reason ? ` · ${reason}` : ''}</span>
      <Link to="/ops/scan" className="shrink-0 underline">查看处置</Link>
      <button aria-label="关闭隔离提示" onClick={() => setBannerDismissed(true)} className="shrink-0 p-1 opacity-70 hover:opacity-100"><X size={12} /></button>
    </div>}
  </>
}
