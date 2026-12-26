import { useEffect, useMemo, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Swords, RefreshCw, Bot, Search, GitBranch, Loader2, ListChecks, Sparkles,
  GitPullRequest, MessageSquare, ShieldCheck,
} from 'lucide-react'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Select } from '@/components/ui/Select'
import { Input } from '@/components/ui/Input'
import { Switch } from '@/components/ui/Switch'
import { EmptyState } from '@/components/ui/EmptyState'
import { ArtexPanel } from '@/components/scan/ArtexPanel'
import { FindingReviewPanel } from '@/components/scan/FindingReviewPanel'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'

const SEV_LABEL: Record<string, string> = { critical: '严重', high: '高危', medium: '中危', low: '低危' }
const CATS = ['core_code', 'credential', 'exposure', 'other'] as const
const CAT_LABEL: Record<string, string> = {
  core_code: '核心代码', credential: '凭据泄漏', exposure: '配置/信息暴露', other: '其他',
}
const CAT_HINT: Record<string, string> = {
  core_code: '需要改代码的逻辑/代码缺陷', credential: '凭据/密钥/弱口令暴露',
  exposure: '配置/信息暴露（无明确代码缺陷）', other: '其他/无法判断',
}
const RUN_KIND_LABEL: Record<string, string> = {
  auto: '自动巡检', sync: '同步快照', triage: 'AI 分类', repo_map: '识别仓库',
  category: '任务分类回写', issue: 'Issue 队列',
}
const RUN_STATUS_LABEL: Record<string, string> = {
  queued: '排队中', running: '运行中', finished: '已完成', failed: '失败',
}
const DRAFT_STATE_LABEL: Record<string, string> = {
  editing: '草稿', sending: '发送中', sent: '已发送', unknown: '待对账',
}
const SYNC_STATE_LABEL: Record<string, string> = {
  synced: '已同步', drift: '外部已改(未覆盖)', error: '同步失败',
}
const AUTO_STATUS_LABEL: Record<string, string> = {
  mapped: '已识别', no_repo: '无仓库', unknown: '未识别', low_confidence: '置信度不足', error: '识别失败',
}

function sevVariant(sev?: string): 'bad' | 'warn' | 'accent' | 'muted' {
  switch ((sev || '').toLowerCase()) {
    case 'critical': return 'bad'
    case 'high': return 'warn'
    case 'medium': return 'accent'
    default: return 'muted'
  }
}
function sevLabel(sev?: string) { return SEV_LABEL[(sev || '').toLowerCase()] || sev || '—' }
function catVariant(cat?: string | null): 'bad' | 'warn' | 'accent' | 'muted' {
  if (cat === 'core_code') return 'bad'
  if (cat === 'credential') return 'warn'
  if (cat === 'exposure') return 'accent'
  return 'muted'
}
function asText(v: any, fallback = ''): string {
  if (v == null) return fallback
  if (typeof v === 'string') return v || fallback
  try { return JSON.stringify(v) } catch { return fallback }
}
function errMsg(e: any): string {
  return e?.message || e?.error || '操作失败'
}

function CategoryBadge({ category, subTags, confidence, source, labels }: any) {
  if (!category) return <Badge variant="muted">未标记</Badge>
  return (
    <div className="flex items-center gap-1.5 flex-wrap">
      <Badge variant={catVariant(category)}>{labels?.[category] || CAT_LABEL[category] || category}</Badge>
      {source === 'manual' && <Badge variant="muted">人工</Badge>}
      {(subTags || []).map((t: string) => (
        <span key={t} className="text-[11px] px-1.5 py-0.5 rounded-xs bg-surface-2 text-muted">{t}</span>
      ))}
      {typeof confidence === 'number' && source !== 'manual' && (
        <span className="text-[11px] text-muted tnum">{Math.round(confidence * 100)}%</span>
      )}
    </div>
  )
}

function RepoBadge({ rm }: { rm: any }) {
  if (!rm) return <Badge variant="muted">仓库未识别</Badge>
  if (rm.repo_key) {
    const nonGh = rm.host && rm.host !== 'github.com'
    return (
      <span className="inline-flex items-center gap-1">
        <Badge variant={nonGh ? 'warn' : rm.source === 'manual' ? 'ok' : 'default'}>
          {rm.repo_key}
        </Badge>
        {rm.source === 'qwen' && typeof rm.confidence === 'number' && (
          <span className="text-[11px] text-muted tnum">{Math.round(rm.confidence * 100)}%</span>
        )}
        {rm.source === 'manual' && <span className="text-[11px] text-muted">人工</span>}
      </span>
    )
  }
  const st = rm.auto_status || rm.status
  return <Badge variant={st === 'no_repo' ? 'muted' : 'warn'}>{AUTO_STATUS_LABEL[st] || '未识别'}</Badge>
}

function DraftBadge({ f }: { f: any }) {
  const d = f.draft
  if (d) {
    const v = d.status === 'sent' ? 'ok' : d.status === 'unknown' ? 'warn' : 'accent'
    return (
      <span className="inline-flex items-center gap-1.5">
        <Badge variant={v}>{DRAFT_STATE_LABEL[d.status] || d.status} v{d.version}</Badge>
        {d.status === 'sent' && d.send_issue_url && (
          <a href={d.send_issue_url} target="_blank" rel="noreferrer"
            className="text-xs text-accent-link hover:underline"
            onClick={(e) => e.stopPropagation()}>
            #{d.send_issue_number}
          </a>
        )}
      </span>
    )
  }
  if (f.issue?.url) {
    return (
      <a href={f.issue.url} target="_blank" rel="noreferrer"
        className="text-xs text-accent-link hover:underline" onClick={(e) => e.stopPropagation()}>
        issue #{f.issue.number}
      </a>
    )
  }
  return <span className="text-xs text-muted">无草稿</span>
}

export function ArtexWorkbench() {
  const qc = useQueryClient()
  const toast = useToastStore(s => s.add)
  const [view, setView] = useState<'workbench' | 'tasks' | 'control'>('workbench')
  const [page, setPage] = useState(1)
  const [filters, setFilters] = useState({
    task: '', category: '', sub_tag: '', severity: '', source: '',
    repo_state: '', draft_state: '', q: '',
  })
  const [selectedId, setSelectedId] = useState<string | null>(null)

  const overviewQ = useQuery<any>({
    queryKey: ['artex-ai-overview'],
    queryFn: () => api.get('/security/artex/ai/overview'),
    refetchInterval: 8000,
  })
  const tasksQ = useQuery<any>({
    queryKey: ['artex-ai-tasks'],
    queryFn: () => api.get('/security/artex/ai/tasks'),
    refetchInterval: 30000,
  })
  const findingsQ = useQuery<any>({
    queryKey: ['artex-ai-findings', page, filters],
    queryFn: () => {
      const p = new URLSearchParams({ page: String(page), limit: '50' })
      Object.entries(filters).forEach(([k, v]) => { if (v) p.set(k, v) })
      return api.get(`/security/artex/ai/findings?${p.toString()}`)
    },
    refetchInterval: 10000,
  })

  const analyzeMut = useMutation({
    mutationFn: (body: any) => api.post('/security/artex/ai/findings/analyze', body),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: `已入队 AI 分类（run ${r?.run?.id || '—'}）` })
      qc.invalidateQueries({ queryKey: ['artex-ai-overview'] })
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const runMut = useMutation({
    mutationFn: (body: any) => api.post('/security/artex/ai/runs', body),
    onSuccess: (r: any, vars: any) => {
      toast({ type: 'success', message: `已入队 ${RUN_KIND_LABEL[vars?.kind] || '任务'}（run ${r?.run?.id || '—'}）` })
      qc.invalidateQueries({ queryKey: ['artex-ai-overview'] })
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const repoMapRunMut = useMutation({
    mutationFn: (body: any) => api.post('/security/artex/ai/repo-map/run', body),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: `已入队仓库识别（run ${r?.run?.id || '—'}）` })
      qc.invalidateQueries({ queryKey: ['artex-ai-overview'] })
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const settingsMut = useMutation({
    mutationFn: (body: any) => api.put('/security/artex/ai/settings', body),
    onSuccess: () => { toast({ type: 'success', message: '设置已保存' }); qc.invalidateQueries({ queryKey: ['artex-ai-overview'] }) },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const overview = overviewQ.data
  const labels = overview?.category_labels || CAT_LABEL
  const subtags = overview?.subtags || {}
  const tasks = tasksQ.data?.tasks || []
  const items = findingsQ.data?.items || []
  const total = findingsQ.data?.total || 0
  const settings = overview?.settings || {}
  const activeRun = (overview?.active_runs || [])[0]
  const lastRun = (overview?.runs || [])[0]
  const ghInfo = overview?.github || {}
  const repoStats = overview?.repo_mapping || {}

  const subTagOptions = useMemo(() => {
    const map: Record<string, string> = {}
    const groups = filters.category && filters.category !== 'unlabeled' ? [filters.category] : CATS
    groups.forEach((c: string) => {
      Object.entries(subtags[c] || {}).forEach(([k, v]) => { map[k] = String(v) })
    })
    return [{ value: '', label: '全部细标签' }, ...Object.entries(map).map(([value, label]) => ({ value, label }))]
  }, [subtags, filters.category])

  const setFilter = (k: string, v: string) => { setFilters(f => ({ ...f, [k]: v })); setPage(1) }

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2 flex-wrap">
        <div className="flex items-center gap-1 rounded-md border border-line bg-surface-1 p-1">
          {([
            ['workbench', 'AI 工作台', <Bot key="i" size={14} />],
            ['tasks', '任务与仓库', <GitBranch key="i" size={14} />],
            ['control', '渗透控制', <Swords key="i" size={14} />],
          ] as const).map(([k, label, icon]) => (
            <button key={k} onClick={() => setView(k as any)}
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-xs text-sm transition-colors ${view === k ? 'bg-surface-3 text-ink font-medium' : 'text-muted hover:text-ink'}`}>
              {icon}{label}
            </button>
          ))}
        </div>
        <span className="text-xs text-muted">仓库映射 {repoStats.mapped ?? 0}/{repoStats.total ?? 0} 已识别</span>
        <span className="ml-auto text-xs text-muted">
          {ghInfo.configured
            ? <>GitHub: <span className="font-mono">{ghInfo.login ? `@${ghInfo.login}` : ghInfo.source}</span>{ghInfo.error ? ` · ${ghInfo.error}` : ''}</>
            : 'GitHub token 未配置'}
        </span>
      </div>

      {view === 'control' && <ArtexPanel />}

      {view === 'tasks' && (
        <TasksView tasks={tasks} labels={labels} onRefresh={() => tasksQ.refetch()} />
      )}

      {view === 'workbench' && (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2">
            {CATS.map(cat => {
              const c = overview?.categories?.[cat] || { count: 0, manual: 0 }
              const active = filters.category === cat
              return (
                <button key={cat} onClick={() => setFilter('category', active ? '' : cat)}
                  title={CAT_HINT[cat]}
                  className={`text-left rounded-md border p-3 transition-colors ${active ? 'border-accent/60 bg-surface-2' : 'border-line bg-surface-1 hover:bg-surface-2'}`}>
                  <div className="text-xs text-muted">{labels[cat] || cat}</div>
                  <div className="text-2xl font-semibold text-ink tnum mt-0.5">{c.count ?? 0}</div>
                  <div className="text-[11px] text-muted">{c.manual ? `人工 ${c.manual}` : CAT_HINT[cat]}</div>
                </button>
              )
            })}
            <button onClick={() => setFilter('category', filters.category === 'unlabeled' ? '' : 'unlabeled')}
              className={`text-left rounded-md border p-3 transition-colors ${filters.category === 'unlabeled' ? 'border-accent/60 bg-surface-2' : 'border-line bg-surface-1 hover:bg-surface-2'}`}>
              <div className="text-xs text-muted">未标记</div>
              <div className="text-2xl font-semibold text-ink tnum mt-0.5">{overview?.unlabeled ?? 0}</div>
              <div className="text-[11px] text-muted">等待 AI 分类</div>
            </button>
            <div className="rounded-md border border-line bg-surface-1 p-3">
              <div className="text-xs text-muted">仓库映射</div>
              <div className="mt-1 flex flex-wrap gap-1">
                <Badge variant="ok">已识别 {repoStats.mapped ?? 0}</Badge>
                <Badge variant="muted">未识别 {repoStats.unmapped ?? 0}</Badge>
              </div>
            </div>
          </div>

          <Card padding="sm">
            <div className="flex items-center gap-3 flex-wrap">
              <div className="flex items-center gap-2 flex-wrap">
                <Switch checked={!!settings.auto_triage} onChange={(v) => settingsMut.mutate({ auto_triage: v })} label="自动分类" />
                <Switch checked={!!settings.auto_category_sync} onChange={(v) => settingsMut.mutate({ auto_category_sync: v })} label="自动回写任务分类" />
                <Badge variant="muted">自动发 Issue 已关闭 · 仅手动审稿发送</Badge>
                <a href="#selected" onClick={(e) => { e.preventDefault(); setView('workbench') }} className="hidden" />
              </div>
              <div className="ml-auto flex items-center gap-2 flex-wrap">
                <Button size="sm" variant="outline" loading={runMut.isPending}
                  onClick={() => runMut.mutate({ kind: 'sync' })}>
                  <RefreshCw size={14} className="mr-1" />同步 ARTEX
                </Button>
                <Button size="sm" variant="outline" loading={repoMapRunMut.isPending}
                  onClick={() => repoMapRunMut.mutate({ limit: 500 })}
                  title="用 qwen 识别未映射/已过期 findings 对应的仓库（只写本地映射，不发 issue）">
                  <Sparkles size={14} className="mr-1" />识别未映射仓库
                </Button>
                <Button size="sm" loading={analyzeMut.isPending}
                  onClick={() => analyzeMut.mutate({})}>
                  <Bot size={14} className="mr-1" />分析待处理
                </Button>
                <Button size="sm" variant="outline" loading={analyzeMut.isPending}
                  onClick={() => analyzeMut.mutate({ force: true, limit: 500 })}
                  title="对最多 500 条 findings 强制重新分类（会消耗 LLM 额度）">
                  <ListChecks size={14} className="mr-1" />全量分析
                </Button>
              </div>
            </div>
            <div className="mt-2 flex items-center gap-3 flex-wrap text-xs text-muted">
              {activeRun ? (
                <span className="flex items-center gap-1 text-ink">
                  <Loader2 size={13} className="animate-spin" />
                  {RUN_KIND_LABEL[activeRun.kind] || activeRun.kind} · {RUN_STATUS_LABEL[activeRun.status] || activeRun.status}
                  {activeRun.total ? ` · ${activeRun.done}/${activeRun.total}` : ''}
                </span>
              ) : lastRun ? (
                <span>上次运行：{RUN_KIND_LABEL[lastRun.kind] || lastRun.kind} · {RUN_STATUS_LABEL[lastRun.status] || lastRun.status}
                  {lastRun.finished_at ? ` · ${formatDatetime(new Date(lastRun.finished_at * 1000).toISOString())}` : ''}
                  {lastRun.error ? ` · ${lastRun.error}` : ''}</span>
              ) : <span>尚无运行记录</span>}
            </div>
          </Card>

          <Card padding="none">
            <div className="p-3 flex items-center gap-2 flex-wrap border-b border-line">
              <Select value={filters.task} onChange={(v) => setFilter('task', v)} className="w-44"
                options={[{ value: '', label: '全部任务' }, ...tasks.map((t: any) => ({
                  value: t.task_id, label: t.name ? `${t.name} (#${t.task_id})` : `#${t.task_id}`,
                }))]} />
              <Select value={filters.category} onChange={(v) => setFilter('category', v)} className="w-36"
                options={[{ value: '', label: '全部分类' }, ...CATS.map(c => ({ value: c, label: labels[c] || c })),
                          { value: 'unlabeled', label: '未标记' }]} />
              <Select value={filters.sub_tag} onChange={(v) => setFilter('sub_tag', v)} className="w-40"
                options={subTagOptions} />
              <Select value={filters.severity} onChange={(v) => setFilter('severity', v)} className="w-28"
                options={[{ value: '', label: '全部等级' }, { value: 'critical', label: '严重' }, { value: 'high', label: '高危' },
                          { value: 'medium', label: '中危' }, { value: 'low', label: '低危' }]} />
              <Select value={filters.repo_state} onChange={(v) => setFilter('repo_state', v)} className="w-32"
                options={[{ value: '', label: '全部仓库' }, { value: 'mapped', label: '已识别仓库' },
                          { value: 'unmapped', label: '未识别仓库' }, { value: 'unidentified', label: '待识别' }]} />
              <Select value={filters.draft_state} onChange={(v) => setFilter('draft_state', v)} className="w-32"
                options={[{ value: '', label: '全部草稿' }, { value: 'none', label: '无草稿' },
                          ...Object.entries(DRAFT_STATE_LABEL).map(([value, label]) => ({ value, label }))]} />
              <div className="flex items-center gap-1 min-w-48 flex-1">
                <Input value={filters.q} onChange={(e) => setFilter('q', e.target.value)}
                  placeholder="搜索标题/分类/摘要…" className="flex-1" />
                <Search size={14} className="text-muted -ml-7 pointer-events-none" />
              </div>
              <Button size="sm" variant="ghost" onClick={() => findingsQ.refetch()} loading={findingsQ.isFetching}>
                <RefreshCw size={14} />
              </Button>
              <span className="text-xs text-muted tnum">{total} 项</span>
            </div>
            {findingsQ.isError ? (
              <div className="p-4 text-sm text-bad">加载失败：{errMsg(findingsQ.error)}</div>
            ) : items.length === 0 ? (
              <div className="p-6"><EmptyState icon={<ShieldCheck size={32} />} title="暂无匹配的 findings"
                description="可以点击「同步 ARTEX」获取最新结果，或调整筛选条件。" /></div>
            ) : (
              <div className="divide-y divide-line">
                {items.map((f: any) => (
                  <button key={f.finding_id} onClick={() => setSelectedId(String(f.finding_id))}
                    className="w-full text-left p-3.5 flex items-start gap-3 hover:bg-surface-2 transition-colors">
                    <Badge variant={sevVariant(f.severity)}>{sevLabel(f.severity)}</Badge>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-medium text-ink break-words">{asText(f.name || f.vulnclass, '漏洞')}</span>
                        {f.ai_state !== 'done' && (
                          <Badge variant={f.ai_state === 'failed' ? 'bad' : 'muted'}>
                            AI: {f.ai_state === 'new' ? '待分析' : f.ai_state === 'failed' ? '失败' : f.ai_state}
                          </Badge>
                        )}
                      </div>
                      <div className="text-sm text-muted mt-0.5 break-words line-clamp-2">{asText(f.summary)}</div>
                      <div className="mt-1.5 flex items-center gap-2 flex-wrap">
                        <CategoryBadge category={f.effective_category} subTags={f.effective_sub_tags}
                          confidence={f.ai_confidence} source={f.label_source} labels={labels} />
                        <RepoBadge rm={f.repo_map} />
                        <span className="text-xs text-muted">· {asText(f.task_name || `task #${f.task_id}`, '—')}</span>
                      </div>
                      {f.ai_reason && <div className="text-xs text-muted mt-1 line-clamp-1">依据：{f.ai_reason}</div>}
                    </div>
                    <div className="flex flex-col items-end gap-1.5 shrink-0">
                      <DraftBadge f={f} />
                      <span className="text-[11px] text-muted">{f.ts ? formatDatetime(f.ts) : ''}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
            {total > 50 && (
              <div className="p-3 flex items-center justify-center gap-3 border-t border-line">
                <Button variant="ghost" size="sm" disabled={page <= 1} onClick={() => setPage(p => p - 1)}>上一页</Button>
                <span className="text-sm text-muted tnum">第 {page} / {Math.max(1, Math.ceil(total / 50))} 页</span>
                <Button variant="ghost" size="sm" disabled={page * 50 >= total} onClick={() => setPage(p => p + 1)}>下一页</Button>
              </div>
            )}
          </Card>
        </>
      )}

      {selectedId && <FindingReviewPanel fid={selectedId} onClose={() => setSelectedId(null)} />}
    </div>
  )
}

function TasksView({ tasks, labels, onRefresh }: any) {
  const qc = useQueryClient()
  const toast = useToastStore(s => s.add)
  if (!tasks.length) {
    return (
      <Card padding="md"><EmptyState icon={<GitBranch size={32} />} title="暂无任务"
        description="先同步 ARTEX 任务快照。" /></Card>
    )
  }
  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <span className="text-sm text-muted">{tasks.length} 个任务 · 任务分类回写仅为 ARTEX 展示；Issue 目标仓库现在按 finding 用 qwen 识别</span>
        <Button size="sm" variant="ghost" onClick={onRefresh}><RefreshCw size={14} className="mr-1" />刷新</Button>
      </div>
      {tasks.map((t: any) => <TaskCard key={t.task_id} task={t} labels={labels} qc={qc} toast={toast} />)}
    </div>
  )
}

function TaskCard({ task, labels, qc, toast }: any) {
  const repo = task.repo || {}
  const [mode, setMode] = useState(repo.mode || 'auto')
  const [repoInput, setRepoInput] = useState(repo.repo || '')
  const [forceConfirm, setForceConfirm] = useState(false)

  useEffect(() => {
    setMode(repo.mode || 'auto')
    setRepoInput(repo.repo || '')
  }, [task.task_id, repo.mode, repo.repo])

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['artex-ai-tasks'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-overview'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-findings'] })
  }
  const saveRepo = useMutation({
    mutationFn: () => api.put(`/security/artex/ai/tasks/${encodeURIComponent(task.task_id)}/repo`,
      { mode, repo: mode === 'set' ? repoInput.trim() : undefined }),
    onSuccess: () => { toast({ type: 'success', message: '任务提示仓库已保存' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const syncCat = useMutation({
    mutationFn: (force: boolean) => api.post(`/security/artex/ai/tasks/${encodeURIComponent(task.task_id)}/category-sync`, { force }),
    onSuccess: () => { toast({ type: 'success', message: '已入队任务分类同步' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const analyze = useMutation({
    mutationFn: (force: boolean) => api.post('/security/artex/ai/findings/analyze',
      { task_id: String(task.task_id), force, limit: 200 }),
    onSuccess: () => { toast({ type: 'success', message: '已入队该任务的 AI 分类' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const remap = useMutation({
    mutationFn: () => api.post('/security/artex/ai/repo-map/run',
      { task_id: String(task.task_id), limit: 500 }),
    onSuccess: () => { toast({ type: 'success', message: '已入队该任务的仓库识别' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const syncBadge = task.sync_state === 'synced' ? 'ok'
    : task.sync_state === 'drift' ? 'warn' : task.sync_state === 'error' ? 'bad' : 'muted'
  return (
    <Card padding="md" className="space-y-3">
      <div className="flex items-start gap-3 flex-wrap">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="font-medium text-ink">{asText(task.name, '未命名任务')}</span>
            <span className="text-xs text-muted font-mono">#{task.task_id}</span>
            <Badge variant={task.paused ? 'warn' : task.status === 'done' ? 'muted' : 'ok'}>{asText(task.status, '—')}</Badge>
            {task.agg_category
              ? <Badge variant={catVariant(task.agg_category)}>AI: {labels[task.agg_category] || task.agg_category}</Badge>
              : <Badge variant="muted">未分类</Badge>}
            <Badge variant={syncBadge}>{SYNC_STATE_LABEL[task.sync_state] || task.sync_state || '未同步'}</Badge>
          </div>
          <div className="text-xs text-muted mt-1 break-words">{asText(task.description, '')}</div>
          <div className="text-xs text-muted mt-1">
            findings {task.findings_total ?? 0} 条
            {task.agg_counts && Object.keys(task.agg_counts).length > 0 && (
              <> · {Object.entries(task.agg_counts).map(([k, v]) => `${labels[k] || k} ${v}`).join(' / ')}</>
            )}
            {task.agg_reason ? ` · ${task.agg_reason}` : ''}
          </div>
          <div className="text-xs mt-1">
            ARTEX 当前分类：<span className="font-mono">{task.category_name || task.category_id || '未设置'}</span>
            {task.sync_error && <span className="text-warn ml-2">{task.sync_error}</span>}
          </div>
        </div>
        <div className="flex items-center gap-2 flex-wrap shrink-0">
          <Button size="sm" variant="outline" loading={remap.isPending} onClick={() => remap.mutate()}>
            <Sparkles size={13} className="mr-1" />识别本任务仓库
          </Button>
          <Button size="sm" variant="outline" loading={analyze.isPending} onClick={() => analyze.mutate(false)}>
            <Bot size={13} className="mr-1" />分类该任务
          </Button>
          <Button size="sm" variant="ghost" loading={analyze.isPending} onClick={() => analyze.mutate(true)}>强制重新分类</Button>
          {!forceConfirm ? (
            <Button size="sm" variant="outline" loading={syncCat.isPending} onClick={() => syncCat.mutate(false)}>
              <RefreshCw size={13} className="mr-1" />同步分类
            </Button>
          ) : (
            <span className="flex items-center gap-1">
              <Button size="sm" variant="danger" loading={syncCat.isPending}
                onClick={() => { syncCat.mutate(true); setForceConfirm(false) }}>确认覆盖</Button>
              <Button size="sm" variant="ghost" onClick={() => setForceConfirm(false)}>取消</Button>
            </span>
          )}
          {(task.sync_state === 'drift' || task.sync_state === 'error') && !forceConfirm && (
            <Button size="sm" variant="ghost" onClick={() => setForceConfirm(true)}>强制覆盖分类</Button>
          )}
        </div>
      </div>

      <div className="rounded-md border border-line/70 p-3 space-y-2">
        <div className="flex items-center gap-2 flex-wrap">
          <GitBranch size={14} className="text-muted" />
          <span className="text-sm font-medium text-ink">任务级仓库提示（仅候选提示，finding 仓库由 qwen/人工逐条决定）</span>
          <Badge variant={repo.repo ? 'ok' : 'warn'}>{repo.repo || '未映射'}</Badge>
          <span className="text-xs text-muted">模式：{repo.mode || 'auto'}</span>
        </div>
        {repo.evidence?.length > 0 && (
          <div className="text-xs text-muted">
            推导依据：{repo.evidence.map((e: any, i: number) => (
              <span key={i} className="mr-2 font-mono">{e.source}{e.repo ? `→${e.repo}` : ''}</span>
            ))}
          </div>
        )}
        {repo.notes?.length > 0 && <div className="text-xs text-warn">{repo.notes.join('；')}</div>}
        {repo.candidates?.length > 0 && (
          <div className="text-xs text-muted flex items-center gap-1.5 flex-wrap">
            候选：
            {repo.candidates.map((c: any, i: number) => (
              <button key={i} onClick={() => { setMode('set'); setRepoInput(c.repo || '') }}
                className="px-1.5 py-0.5 rounded-xs border border-line hover:bg-surface-2 font-mono">
                {c.repo || `${c.host}:${c.path || ''}`} <span className="opacity-60">({c.source})</span>
              </button>
            ))}
          </div>
        )}
        <div className="flex items-center gap-2 flex-wrap">
          <Select value={mode} onChange={setMode} className="w-40"
            options={[{ value: 'auto', label: '自动推导' }, { value: 'set', label: '手工指定' }, { value: 'none', label: '禁用/不发送' }]} />
          {mode === 'set' && (
            <Input value={repoInput} onChange={(e) => setRepoInput(e.target.value)}
              placeholder="owner/repo 或 GitHub URL" className="flex-1 min-w-52" />
          )}
          <Button size="sm" loading={saveRepo.isPending} onClick={() => saveRepo.mutate()}>保存</Button>
        </div>
      </div>
    </Card>
  )
}
