/**
 * IDE 内 Pod 切换器(全局单例)。
 *
 * 触发(三处 → 同一个窗口事件 openPodPicker):
 *  - IDE 顶栏的 pod 名(桌面 IdeShell / 手机 MobileIdeLayout),名字右侧 ▾
 *  - 手机平台底栏「IDE」Tab 长按
 *  - 桌面侧栏「IDE」项右键
 *
 * 呈现:Dialog —— 桌面居中模态 / 手机底部 Sheet(复用平台质感与动效),
 * 顶部带搜索框(几十个 Pod 时比纯菜单好用),下方「最近」+「全部 Pod」两组。
 * 行内:当前 Pod 打 ✓、右侧状态点 + 我的角色。
 *
 * 选择 → navigate(`/pods/<name>/ide`);每个 Pod 的 IDE 布局本来就分开存
 * (`yatterra.ide.layout.<pod>`),所以切换互不影响对方的开面板/活动 Tab 等状态。
 *
 * 「最近」由 IdeShell 进入 Pod 时写入(rememberPod,MRU 最多 5 个)。
 * 底部的「浏览全部 Pod」指向 /pods 列表页而不是 /ide —— /ide 有 lastPod 时会
 * 直接跳回 IDE(见 routes/ide.tsx),拿不到列表。
 */
import { useEffect, useMemo, useState } from 'react'
import { useLocation, useNavigate } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { ArrowUpRight, Check, ChevronRight, Clock3, LayoutGrid } from 'lucide-react'
import { api } from '@/api/client'
import { Dialog } from '@/components/ui/Dialog'
import { SearchBar } from '@/components/ui/SearchBar'
import { podStatusLabel } from '@/lib/format'
import { haptic } from '@/lib/haptic'
import { cn } from '@/lib/cn'

import { LAST_POD_KEY, readIdeOrigin, readIdeSearchOrigin, readRecentPods, rememberPod, podIdeLocation } from './navigation'

export { RECENT_PODS_KEY, readRecentPods, rememberPod } from './navigation'

const POD_PICKER_EVENT = 'yatterra:pod-picker'

export interface PodLite {
  name: string
  status?: string
  my_role?: string | null
  my_role_for_display?: string | null
}

const ROLE_LABEL: Record<string, string> = {
  owner: '负责人',
  admin: '管理员',
  super: '管理员',
  member: '成员',
}

/** 唤起切换器(任意页面 / 任意触发点)。 */
export function openPodPicker() {
  window.dispatchEvent(new CustomEvent(POD_PICKER_EVENT))
}

/** 全局挂载一次(routes/_layout.tsx):让任何 openPodPicker() 都有落点。 */
export function PodPickerHost() {
  const [open, setOpen] = useState(false)
  useEffect(() => {
    const h = () => setOpen(true)
    window.addEventListener(POD_PICKER_EVENT, h)
    return () => window.removeEventListener(POD_PICKER_EVENT, h)
  }, [])
  return <PodPicker open={open} onClose={() => setOpen(false)} />
}

/** 当前所在 Pod:IDE 页面取路径,其它页面(底栏/侧栏长按)回退到 lastPod。 */
function currentPodName(pathname: string): string | null {
  const m = /^\/pods\/([^/]+)\/ide\/?$/.exec(pathname)
  if (m?.[1]) return decodeURIComponent(m[1])
  try { return localStorage.getItem(LAST_POD_KEY) } catch { return null }
}

function PodPicker({ open, onClose }: { open: boolean; onClose: () => void }) {
  const navigate = useNavigate()
  const location = useLocation()
  const [q, setQ] = useState('')

  useEffect(() => { if (open) setQ('') }, [open])

  const { data, isLoading } = useQuery<{ pods: PodLite[] }>({
    queryKey: ['ide-pods'],
    queryFn: () => api.get('/pods?per_page=200'),
    enabled: open,
    staleTime: 30_000,
  })

  const pods = useMemo(() => data?.pods ?? [], [data])
  const byName = useMemo(() => new Map(pods.map((p) => [p.name, p])), [pods])
  const current = currentPodName(location.pathname)

  const kw = q.trim().toLowerCase()
  const matched = useMemo(
    () => (kw ? pods.filter((p) => p.name.toLowerCase().includes(kw)) : pods),
    [pods, kw],
  )

  // 「最近」只列仍然可见(有权限 / 未被删除)的 Pod,避免点了 403
  const recent = useMemo(
    () => (kw ? [] : readRecentPods().map((n) => byName.get(n)).filter((p): p is PodLite => !!p)),
    [kw, byName],
  )
  const recentNames = useMemo(() => new Set(recent.map((p) => p.name)), [recent])
  const rest = useMemo(
    () => (kw ? matched : matched.filter((p) => !recentNames.has(p.name))),
    [kw, matched, recentNames],
  )

  const pick = (name: string) => {
    haptic('selection')
    onClose()
    if (name === current && /\/ide\/?$/.test(location.pathname)) return
    const saved = /\/ide\/?$/.test(location.pathname)
      ? readIdeOrigin(location.state?.ideOrigin) || readIdeOrigin(readIdeSearchOrigin(location.search))
      : null
    navigate(podIdeLocation(name, saved || { pathname: current ? `/pods/${encodeURIComponent(current)}` : '/pods' }))
  }

  return (
    <Dialog open={open} onClose={onClose} title="切换工作区" description="文件、终端与面板布局按 Pod 独立保存" width="max-w-xl"
      className="ide-pod-picker rounded-2xl p-0 sm:p-0 [&>div:nth-child(2)]:border-b [&>div:nth-child(2)]:border-line [&>div:nth-child(2)]:px-5 [&>div:nth-child(2)]:pb-5 [&>div:nth-child(2)]:pt-6 [&>div:nth-child(2)_h3]:text-lg sm:[&>div:nth-child(2)]:px-6">
      <div className="px-5 pb-5 pt-1 sm:px-6 sm:pb-6">
      <SearchBar value={q} onChange={setQ} placeholder="搜索 Pod…" className="mb-3" />

      {isLoading && pods.length === 0 ? (
        <div className="py-8 text-center text-sm text-muted">加载中…</div>
      ) : matched.length === 0 ? (
        <div className="py-8 text-center text-sm text-muted">
          {kw ? `没有匹配「${q.trim()}」的 Pod` : '还没有可访问的 Pod'}
        </div>
      ) : (
        <div className="space-y-3">
          {recent.length > 0 && (
            <Group title="最近">
              {recent.map((p) => (
                <PodRow key={p.name} pod={p} current={p.name === current} onPick={pick} />
              ))}
            </Group>
          )}
          {rest.length > 0 && (
            <Group title={kw ? '搜索结果' : '全部 Pod'}>
              {rest.map((p) => (
                <PodRow key={p.name} pod={p} current={p.name === current} onPick={pick} />
              ))}
            </Group>
          )}
        </div>
      )}

      <button
        type="button"
        onClick={() => { haptic('light'); onClose(); navigate('/pods') }}
        className="mt-4 flex min-h-11 w-full items-center gap-3 rounded-xl border border-line bg-surface-1 px-3.5 py-3 text-left transition hover:border-accent/30 hover:bg-accent/5 active:bg-accent/10"
      >
        <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-accent/10 text-accent"><LayoutGrid size={15} /></span>
        <span className="min-w-0 flex-1">
          <span className="block text-[13px] font-medium text-ink">浏览全部 Pod</span>
          <span className="mt-0.5 block text-[11px] text-muted">查看资源状态或创建新工作区</span>
        </span>
        <ChevronRight size={16} className="shrink-0 text-muted" />
      </button>
      </div>
    </Dialog>
  )
}

function Group({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="mb-2 flex items-center gap-2 px-1 pt-1 text-[10px] font-semibold uppercase tracking-[0.16em] text-muted">
        {title === '最近' ? <Clock3 size={12} /> : <LayoutGrid size={12} />}{title}
      </div>
      <div className="space-y-1">{children}</div>
    </div>
  )
}

function PodRow({ pod, current, onPick }: { pod: PodLite; current: boolean; onPick: (name: string) => void }) {
  const role = (pod.my_role_for_display ?? pod.my_role) ? ROLE_LABEL[pod.my_role_for_display ?? pod.my_role ?? ''] : null
  return (
    <button
      type="button"
      onClick={() => onPick(pod.name)}
      aria-current={current ? 'true' : undefined}
      className={cn(
        'group flex min-h-14 w-full items-center gap-3 rounded-xl border px-3 py-2.5 text-left transition-all active:scale-[0.99]',
        current
          ? 'border-accent/25 bg-accent/8'
          : 'border-transparent hover:border-line hover:bg-surface-1 active:bg-surface-2',
      )}
    >
      <span className={cn(
        'grid size-9 shrink-0 place-items-center rounded-lg border font-mono text-[11px] font-semibold',
        current ? 'border-accent/20 bg-accent/12 text-accent' : 'border-line bg-surface-2 text-muted group-hover:text-ink',
      )}>
        {pod.name.slice(0, 2).toUpperCase()}
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-2">
          <span className="truncate font-mono text-[13px] font-medium text-ink" title={pod.name}>{pod.name}</span>
          {current && <span className="shrink-0 rounded bg-accent/12 px-1.5 py-0.5 text-[9px] font-medium text-accent">当前</span>}
        </span>
        <span className="mt-1 flex items-center gap-1.5 text-[11px] text-muted">
          {role || '工作区'}
          <span className="size-0.5 rounded-full bg-line-strong" />
          <span className={cn('size-1.5 rounded-full', pod.status === 'Running' ? 'bg-emerald-500' : pod.status === 'Failed' ? 'bg-red-500' : 'bg-muted/50')} />
          {podStatusLabel(pod.status || 'Stopped')}
        </span>
      </span>
      {current
        ? <Check size={16} className="shrink-0 text-accent" />
        : <ArrowUpRight size={15} className="shrink-0 text-muted/50 transition group-hover:text-accent" />}
    </button>
  )
}
