import { useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { ArrowUpRight, Box, Code2, Loader2, Plus, Search, X } from 'lucide-react'
import { podIdeLocation, readRecentPods } from './navigation'
import { WorkspacePreview } from './WorkspacePreview'

export interface IdePod {
  name: string
  status?: string
  image?: string
  my_role?: string | null
  my_role_for_display?: string | null
}

const STATUS: Record<string, { label: string; className: string }> = {
  Running: { label: '运行中', className: 'border-emerald-400/20 bg-emerald-400/10 text-emerald-300' },
  Stopped: { label: '已停止', className: 'border-white/10 bg-white/5 text-white/45' },
  Pending: { label: '启动中', className: 'border-amber-400/20 bg-amber-400/10 text-amber-300' },
  Failed: { label: '异常', className: 'border-red-400/20 bg-red-400/10 text-red-300' },
  Succeeded: { label: '已完成', className: 'border-sky-400/20 bg-sky-400/10 text-sky-300' },
}

/** Fallback only: /ide auto-opens accessible recent workspaces before rendering this. */
export function IdeChooser({ pods, loading = false }: { pods: IdePod[]; loading?: boolean }) {
  const navigate = useNavigate()
  const [query, setQuery] = useState('')
  const recent = useMemo(() => new Set(readRecentPods()), [])
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return [...pods].sort((a, b) => Number(recent.has(b.name)) - Number(recent.has(a.name)))
      .filter((p) => !q || p.name.toLowerCase().includes(q) || (p.image || '').toLowerCase().includes(q))
  }, [pods, query, recent])
  const featured = filtered[0] || pods[0]
  const open = (name: string) => navigate(podIdeLocation(name, { pathname: '/pods' }))

  return (
    <div className="ide-chooser relative min-h-full overflow-hidden bg-[#0b0f14] text-[#d7dee8]">
      <div className="pointer-events-none absolute inset-x-0 top-0 h-[420px] bg-[radial-gradient(ellipse_at_top_left,rgba(10,132,255,0.12),transparent_60%)]" />
      <div className="relative mx-auto max-w-6xl px-5 py-10 sm:px-8 lg:py-16">
        <header className="flex items-start justify-between gap-4">
          <div>
            <div className="mb-5 flex items-center gap-2.5">
              <span className="grid size-9 place-items-center rounded-lg border border-sky-400/25 bg-sky-400/10 text-sky-300"><Code2 size={19} /></span>
              <span className="text-sm font-semibold tracking-wide">Yatterra <span className="text-white/35">/</span> IDE</span>
            </div>
            <h1 className="text-2xl font-semibold tracking-tight text-white sm:text-3xl">打开你的工作区</h1>
            <p className="mt-3 max-w-xl text-sm leading-6 text-white/45">每个 Pod 都是独立的开发环境。文件、布局与持久终端会自动保留，随时回到上次的工作现场。</p>
          </div>
          <Link to="/pods" className="hidden shrink-0 items-center gap-1.5 rounded-lg border border-white/10 px-3 py-2 text-xs text-white/55 transition hover:bg-white/5 hover:text-white sm:flex"><Plus size={14} />新建 Pod</Link>
        </header>

        {loading ? (
          <div className="mt-12 flex items-center gap-2 text-sm text-white/45"><Loader2 size={16} className="animate-spin" />正在加载工作区…</div>
        ) : pods.length === 0 ? (
          <div className="mt-12 rounded-xl border border-dashed border-white/10 bg-white/[0.02] px-6 py-16 text-center">
            <Box size={30} className="mx-auto text-white/25" />
            <h2 className="mt-4 text-sm font-medium text-white/80">还没有可用的 Pod</h2>
            <p className="mt-2 text-xs text-white/40">创建一个 Pod，即可获得在线编辑器与持久终端。</p>
            <Link to="/pods" className="mt-6 inline-flex items-center gap-2 rounded-lg bg-sky-500 px-4 py-2.5 text-xs font-medium text-white transition hover:bg-sky-400"><Plus size={14} />创建第一个 Pod</Link>
          </div>
        ) : (
          <div className="mt-10 grid gap-8 lg:grid-cols-[minmax(0,1fr)_400px]">
            <section aria-label="可用工作区">
              <div className="relative">
                <Search size={15} className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-white/30" />
                <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="搜索 Pod 名称或镜像…" aria-label="搜索工作区"
                  className="h-11 w-full rounded-lg border border-white/10 bg-white/[0.035] pl-10 pr-10 text-sm text-white outline-none transition placeholder:text-white/25 focus:border-sky-400/40 focus:bg-white/[0.05]" />
                {query && <button onClick={() => setQuery('')} aria-label="清空搜索" className="absolute right-2 top-1/2 grid size-7 -translate-y-1/2 place-items-center rounded text-white/35 hover:bg-white/5 hover:text-white"><X size={14} /></button>}
              </div>
              <div className="mb-3 mt-5 flex items-center justify-between text-[11px] text-white/35">
                <span className="font-medium uppercase tracking-[0.14em]">工作区</span><span>{filtered.length} 个可用环境</span>
              </div>
              <div className="grid gap-2.5 sm:grid-cols-2">
                {filtered.map((pod) => {
                  const status = STATUS[pod.status || ''] || { label: pod.status || '未知', className: 'border-white/10 bg-white/5 text-white/45' }
                  return (
                    <button key={pod.name} onClick={() => open(pod.name)}
                      className="group relative min-w-0 rounded-xl border border-white/[0.08] bg-white/[0.025] p-4 text-left transition duration-150 hover:-translate-y-0.5 hover:border-sky-400/30 hover:bg-white/[0.05] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-400/60 active:translate-y-0">
                      <div className="flex items-center gap-2">
                        <span className="grid size-7 shrink-0 place-items-center rounded-md bg-white/5 font-mono text-[11px] text-sky-300/80">{pod.name.slice(0, 2).toUpperCase()}</span>
                        <span className="min-w-0 flex-1 truncate font-mono text-[13px] font-medium text-white/85" title={pod.name}>{pod.name}</span>
                        <ArrowUpRight size={14} className="shrink-0 text-white/20 transition group-hover:text-sky-300" />
                      </div>
                      <div className="mt-3.5 flex items-center gap-2">
                        <span className={`rounded border px-1.5 py-0.5 text-[10px] ${status.className}`}>{status.label}</span>
                        {recent.has(pod.name) && <span className="text-[10px] text-white/30">最近打开</span>}
                      </div>
                      <p className="mt-3 truncate font-mono text-[10px] text-white/30" title={pod.image}>{pod.image || '自定义镜像'}</p>
                    </button>
                  )
                })}
              </div>
              {filtered.length === 0 && <div className="rounded-xl border border-dashed border-white/10 py-12 text-center text-xs text-white/40">没有匹配「{query}」的工作区</div>}
            </section>
            {featured && (
              <aside className="hidden lg:block" aria-label="工作区预览">
                <div className="sticky top-8">
                  <div className="mb-3 flex items-center justify-between text-[11px] text-white/35"><span>工作区预览</span><span className="font-mono">{featured.name}</span></div>
                  <WorkspacePreview name={featured.name} image={featured.image} />
                  <p className="mt-4 text-[11px] leading-5 text-white/30">进入后自动恢复上次打开的文件与面板布局。关闭页面不会中断正在运行的命令。</p>
                  <button onClick={() => open(featured.name)} className="mt-5 flex w-full items-center justify-center gap-2 rounded-lg bg-sky-500 px-4 py-3 text-xs font-semibold text-white transition hover:bg-sky-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-300">进入工作区<ArrowUpRight size={14} /></button>
                </div>
              </aside>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
