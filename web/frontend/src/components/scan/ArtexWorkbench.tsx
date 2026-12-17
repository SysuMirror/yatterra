import { useEffect, useMemo, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Swords, RefreshCw, Bot, Send, ExternalLink, AlertTriangle, ShieldCheck,
  Search, GitBranch, Loader2, CheckCircle2, ListChecks,
} from 'lucide-react'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Select } from '@/components/ui/Select'
import { Input } from '@/components/ui/Input'
import { Switch } from '@/components/ui/Switch'
import { Dialog } from '@/components/ui/Dialog'
import { EmptyState } from '@/components/ui/EmptyState'
import SectionHeader from '@/components/layout/SectionHeader'
import { ArtexPanel } from '@/components/scan/ArtexPanel'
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
  auto: '自动巡检', sync: '同步快照', triage: 'AI 分类',
  category: '任务分类回写', issue: 'Issue 队列',
}
const RUN_STATUS_LABEL: Record<string, string> = {
  queued: '排队中', running: '运行中', finished: '已完成', failed: '失败',
}
const ISSUE_STATE_LABEL: Record<string, string> = {
  queued: '排队中', submitting: '发送中', created: '已发送', unknown: '待对账',
  failed: '失败', blocked: '已阻断',
}
const SYNC_STATE_LABEL: Record<string, string> = {
  synced: '已同步', drift: '外部已改(未覆盖)', error: '同步失败',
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

function IssueBadge({ issue }: { issue: any }) {
  if (!issue) return <Badge variant="muted">未发送</Badge>
  const v = issue.state === 'created' ? 'ok' : issue.state === 'failed' || issue.state === 'blocked' ? 'bad'
    : issue.state === 'unknown' ? 'warn' : 'accent'
  return (
    <span className="inline-flex items-center gap-1.5">
      <Badge variant={v}>{ISSUE_STATE_LABEL[issue.state] || issue.state}</Badge>
      {issue.url && (
        <a href={issue.url} target="_blank" rel="noreferrer"
           className="text-xs text-accent-link inline-flex items-center gap-0.5 hover:underline"
           onClick={(e) => e.stopPropagation()}>
          #{issue.number ?? 'issue'} <ExternalLink size={11} />
        </a>
      )}
    </span>
  )
}

// ── 主组件 ──────────────────────────────────────────────────────────────────
export function ArtexWorkbench() {
  const qc = useQueryClient()
  const toast = useToastStore(s => s.add)
  const [view, setView] = useState<'workbench' | 'tasks' | 'control'>('workbench')
  const [page, setPage] = useState(1)
  const [filters, setFilters] = useState({
    task: '', category: '', sub_tag: '', severity: '', source: '', issue_state: '', q: '',
  })
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [previewFid, setPreviewFid] = useState<string | null>(null)
  const [previewRepoInput, setPreviewRepoInput] = useState('')
  const [previewRepoApplied, setPreviewRepoApplied] = useState('')
  const [editTitle, setEditTitle] = useState('')
  const [editBody, setEditBody] = useState('')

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
  const detailQ = useQuery<any>({
    queryKey: ['artex-ai-finding', selectedId],
    queryFn: () => api.get(`/security/artex/ai/findings/${encodeURIComponent(selectedId!)}`),
    enabled: !!selectedId,
  })
  const previewQ = useQuery<any>({
    queryKey: ['artex-ai-preview', previewFid, previewRepoApplied],
    queryFn: () => {
      const p = previewRepoApplied ? `?repo=${encodeURIComponent(previewRepoApplied)}` : ''
      return api.get(`/security/artex/ai/findings/${encodeURIComponent(previewFid!)}/issue-preview${p}`)
    },
    enabled: !!previewFid,
    retry: false,
  })

  useEffect(() => {
    if (previewQ.data) {
      setEditTitle(previewQ.data.title || '')
      setEditBody(previewQ.data.body || '')
      if (!previewRepoApplied && previewQ.data.repo) setPreviewRepoInput(previewQ.data.repo)
    }
  }, [previewQ.data])

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ['artex-ai-overview'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-findings'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-finding', selectedId] })
    qc.invalidateQueries({ queryKey: ['artex-ai-tasks'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-preview', previewFid] })
  }

  const analyzeMut = useMutation({
    mutationFn: (body: any) => api.post('/security/artex/ai/findings/analyze', body),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: `已入队 AI 分析（run ${r?.run?.id || '—'}）` })
      invalidateAll()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const runMut = useMutation({
    mutationFn: (body: any) => api.post('/security/artex/ai/runs', body),
    onSuccess: (r: any, vars: any) => {
      toast({ type: 'success', message: `已入队 ${RUN_KIND_LABEL[vars?.kind] || '任务'}（run ${r?.run?.id || '—'}）` })
      invalidateAll()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const settingsMut = useMutation({
    mutationFn: (body: any) => api.put('/security/artex/ai/settings', body),
    onSuccess: () => { toast({ type: 'success', message: '设置已保存' }); invalidateAll() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const overrideMut = useMutation({
    mutationFn: ({ fid, body }: any) => api.patch(`/security/artex/ai/findings/${encodeURIComponent(fid)}/override`, body),
    onSuccess: () => { toast({ type: 'success', message: '标记已保存' }); invalidateAll() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const issueMut = useMutation({
    mutationFn: ({ fid, body }: any) => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/issue`, body),
    onSuccess: (r: any) => {
      toast({ type: r?.state === 'blocked' ? 'warning' : 'success', message: r?.state === 'blocked' ? 'Issue 被阻断，请检查正文' : 'Issue 已入队发送' })
      invalidateAll()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const retryMut = useMutation({
    mutationFn: (fid: string) => api.post(`/security/artex/ai/issues/${encodeURIComponent(fid)}/retry`),
    onSuccess: (r: any) => {
      toast({ type: r?.state === 'created' ? 'success' : 'info', message: r?.state === 'created' ? '已找到/创建 issue' : '已重新入队' })
      invalidateAll()
    },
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
  const issueCounts = overview?.issues || {}

  const subTagOptions = useMemo(() => {
    const map: Record<string, string> = {}
    const groups = filters.category ? [filters.category] : CATS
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
          {/* 汇总 */}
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
              <div className="text-[11px] text-muted">等待 AI 分析</div>
            </button>
            <div className="rounded-md border border-line bg-surface-1 p-3">
              <div className="text-xs text-muted">AI 状态</div>
              <div className="mt-1 flex flex-wrap gap-1">
                {Object.entries(overview?.ai_states || {}).map(([k, v]) => (
                  <Badge key={k} variant={k === 'failed' ? 'bad' : k === 'done' ? 'ok' : 'muted'}>{k} {String(v)}</Badge>
                ))}
                {Object.keys(overview?.ai_states || {}).length === 0 && <span className="text-xs text-muted">—</span>}
              </div>
            </div>
          </div>

          {/* 运行/自动开关 */}
          <Card padding="sm">
            <div className="flex items-center gap-3 flex-wrap">
              <div className="flex items-center gap-2">
                <Switch checked={!!settings.auto_triage} onChange={(v) => settingsMut.mutate({ auto_triage: v })} label="自动分类" />
                <Switch checked={!!settings.auto_category_sync} onChange={(v) => settingsMut.mutate({ auto_category_sync: v })} label="自动回写任务分类" />
                <Switch checked={!!settings.auto_issue} onChange={(v) => settingsMut.mutate({ auto_issue: v })} label="核心代码自动发 Issue" />
              </div>
              <div className="ml-auto flex items-center gap-2 flex-wrap">
                <Button size="sm" variant="outline" loading={runMut.isPending}
                  onClick={() => runMut.mutate({ kind: 'sync' })}>
                  <RefreshCw size={14} className="mr-1" />同步 ARTEX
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
                <Button size="sm" variant="ghost" loading={runMut.isPending}
                  onClick={() => runMut.mutate({ kind: 'issue' })}>
                  <Send size={14} className="mr-1" />处理 Issue 队列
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
              <span className="ml-auto flex items-center gap-1.5 flex-wrap">
                Issue:
                {['created', 'queued', 'unknown', 'failed', 'blocked'].map(k => (
                  issueCounts[k] ? <Badge key={k} variant={k === 'created' ? 'ok' : k === 'failed' || k === 'blocked' ? 'bad' : 'warn'}>
                    {ISSUE_STATE_LABEL[k]} {issueCounts[k]}</Badge> : null
                ))}
                {Object.keys(issueCounts).length === 0 && <span>0</span>}
              </span>
            </div>
          </Card>

          {/* 过滤器 + 列表 */}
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
              <Select value={filters.source} onChange={(v) => setFilter('source', v)} className="w-32"
                options={[{ value: '', label: '全部来源' }, { value: 'ai', label: 'AI' }, { value: 'manual', label: '人工' }, { value: 'none', label: '未标记' }]} />
              <Select value={filters.issue_state} onChange={(v) => setFilter('issue_state', v)} className="w-32"
                options={[{ value: '', label: '全部 Issue' }, { value: 'none', label: '未建 Issue' },
                          ...Object.entries(ISSUE_STATE_LABEL).map(([value, label]) => ({ value, label }))]} />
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
                        <span className="text-xs text-muted">· {asText(f.task_name || `task #${f.task_id}`, '—')}</span>
                        {f.mapped_repo && <span className="text-xs text-muted font-mono">· {f.mapped_repo}</span>}
                      </div>
                      {f.ai_reason && <div className="text-xs text-muted mt-1 line-clamp-1">依据：{f.ai_reason}</div>}
                    </div>
                    <div className="flex flex-col items-end gap-1.5 shrink-0">
                      <IssueBadge issue={f.issue} />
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

      {selectedId && (
        <FindingDetailDialog
          fid={selectedId}
          detailQ={detailQ}
          labels={labels}
          subtags={subtags}
          overrideMut={overrideMut}
          analyzeMut={analyzeMut}
          retryMut={retryMut}
          onClose={() => setSelectedId(null)}
          onPreview={(repo: string) => {
            setPreviewFid(selectedId)
            setPreviewRepoInput(repo || '')
            setPreviewRepoApplied('')
            setEditTitle(''); setEditBody('')
          }}
        />
      )}

      {previewFid && (
        <Dialog open onClose={() => setPreviewFid(null)} title="GitHub Issue 预览" width="max-w-2xl"
          description="确认目标仓库、正文与可见性；公开仓库正文只含 AI 摘要，不含目标与原始证据。">
          {previewQ.isLoading ? (
            <div className="text-sm text-muted py-6 flex items-center gap-2"><Loader2 size={14} className="animate-spin" />生成预览…</div>
          ) : previewQ.isError ? (
            <div className="text-sm text-bad">预览失败：{errMsg(previewQ.error)}</div>
          ) : (() => {
            const pv = previewQ.data || {}
            const blocked: string[] = pv.blocked || []
            const warnings: string[] = pv.warnings || []
            return (
              <div className="space-y-3">
                <div className="flex items-center gap-2 flex-wrap">
                  <Input value={previewRepoInput} onChange={(e) => setPreviewRepoInput(e.target.value)}
                    placeholder="owner/repo（留空用任务映射）" className="flex-1 min-w-48" />
                  <Button size="sm" variant="outline" onClick={() => setPreviewRepoApplied(previewRepoInput.trim())}>刷新预览</Button>
                </div>
                <div className="flex items-center gap-2 flex-wrap text-xs">
                  {pv.repo ? <Badge variant={pv.public ? 'warn' : 'ok'}>{pv.public ? '公开仓库' : '私有仓库'} · {pv.repo}</Badge>
                    : <Badge variant="bad">未映射仓库</Badge>}
                  {pv.label?.category && <Badge variant={catVariant(pv.label.category)}>{labels[pv.label.category] || pv.label.category}</Badge>}
                  {(pv.label?.sub_tags || []).map((t: string) => (
                    <span key={t} className="px-1.5 py-0.5 rounded-xs bg-surface-2 text-muted">{t}</span>
                  ))}
                </div>
                {blocked.length > 0 && (
                  <div className="rounded-md border border-bad/40 bg-bad-bg p-2.5 text-sm text-bad">
                    {blocked.map((b, i) => <div key={i} className="flex items-start gap-1.5"><AlertTriangle size={14} className="mt-0.5 shrink-0" />{b}</div>)}
                  </div>
                )}
                {warnings.length > 0 && (
                  <div className="rounded-md border border-warn/40 bg-warn-bg p-2.5 text-xs text-warn space-y-1">
                    {warnings.map((w, i) => <div key={i}>{w}</div>)}
                  </div>
                )}
                <div>
                  <div className="text-xs text-muted mb-1">标题</div>
                  <Input value={editTitle} onChange={(e) => setEditTitle(e.target.value)} placeholder="Issue 标题" />
                </div>
                <div>
                  <div className="text-xs text-muted mb-1">正文（Markdown，敏感内容会被拦截）</div>
                  <textarea value={editBody} onChange={(e) => setEditBody(e.target.value)}
                    className="min-h-56 w-full rounded-xs border border-line bg-surface-1 p-2 text-sm font-mono" />
                </div>
                <div className="flex items-center justify-end gap-2">
                  <Button variant="ghost" onClick={() => setPreviewFid(null)}>取消</Button>
                  <Button
                    disabled={blocked.length > 0 || issueMut.isPending || !editTitle.trim() || !editBody.trim()}
                    loading={issueMut.isPending}
                    onClick={() => issueMut.mutate({
                      fid: previewFid,
                      body: {
                        repo: pv.repo || undefined,
                        title: editTitle,
                        body: editBody,
                      },
                    }, {
                      onSuccess: () => setPreviewFid(null),
                    })}>
                    <Send size={14} className="mr-1" />发送 Issue
                  </Button>
                </div>
              </div>
            )
          })()}
        </Dialog>
      )}
    </div>
  )
}

// ── Finding 详情/人工标记/issue ──────────────────────────────────────────────
function FindingDetailDialog({
  fid, detailQ, labels, subtags, overrideMut, analyzeMut, retryMut, onClose, onPreview,
}: any) {
  const finding = detailQ.data?.finding
  const repoMapping = detailQ.data?.repo_mapping
  const [category, setCategory] = useState('')
  const [tags, setTags] = useState<string[]>([])
  const [reason, setReason] = useState('')

  useEffect(() => {
    if (!finding) return
    setCategory(finding.ov_category || finding.effective_category || '')
    setTags(finding.ov_sub_tags || finding.effective_sub_tags || [])
    setReason(finding.ov_reason || '')
  }, [finding?.finding_id, finding?.ov_at, finding?.ai_at])

  if (detailQ.isLoading) return (
    <Dialog open onClose={onClose} title={`Finding #${fid}`} width="max-w-3xl">
      <div className="text-sm text-muted py-6 flex items-center gap-2"><Loader2 size={14} className="animate-spin" />加载…</div>
    </Dialog>
  )
  if (detailQ.isError || !finding) return (
    <Dialog open onClose={onClose} title={`Finding #${fid}`} width="max-w-3xl">
      <div className="text-sm text-bad">加载失败：{errMsg(detailQ.error)}</div>
    </Dialog>
  )
  const tagOptions = Object.entries(subtags[category] || {}) as [string, string][]
  const toggleTag = (t: string) => {
    setTags(cur => cur.includes(t) ? cur.filter(x => x !== t) : (cur.length >= 4 ? cur : [...cur, t]))
  }
  const issue = finding.issue

  return (
    <Dialog open onClose={onClose} title={`Finding #${finding.finding_id}`} width="max-w-3xl"
      description={`${asText(finding.name || finding.vulnclass)} · ${sevLabel(finding.severity)} · ${asText(finding.status)}`}>
      <div className="space-y-4 max-h-[70vh] overflow-y-auto pr-1">
        <div className="flex items-center gap-2 flex-wrap">
          <CategoryBadge category={finding.effective_category} subTags={finding.effective_sub_tags}
            confidence={finding.ai_confidence} source={finding.label_source} labels={labels} />
          <span className="text-xs text-muted">ARTEX 分类：{asText(finding.vulnclass, '—')}</span>
          <span className="text-xs text-muted">· 任务：{asText(finding.task_name_live || `#${finding.task_id}`, '—')}</span>
        </div>
        {finding.summary && <div className="text-sm text-ink-2 whitespace-pre-wrap break-words">{finding.summary}</div>}
        {Array.isArray(finding.assets) && finding.assets.length > 0 && (
          <div className="text-xs text-muted font-mono break-all">
            {finding.assets.map((a: any, i: number) => <span key={i} className="mr-2">{a.label || asText(a)}</span>)}
          </div>
        )}

        <div className="rounded-md border border-line p-3 space-y-2">
          <div className="text-sm font-medium text-ink flex items-center gap-1.5"><Bot size={14} />AI 判定</div>
          {finding.ai_category ? (
            <div className="text-sm space-y-1">
              <div>分类：<Badge variant={catVariant(finding.ai_category)}>{labels[finding.ai_category] || finding.ai_category}</Badge>
                <span className="ml-2 text-xs text-muted">置信度 {Math.round((finding.ai_confidence || 0) * 100)}% · stage={finding.ai_stage || '—'} · {finding.ai_model || '—'}</span></div>
              <div className="text-xs text-muted">依据：{finding.ai_reason || '—'}</div>
              {finding.ai_issue_title && <div className="text-xs text-muted">建议标题：{finding.ai_issue_title}</div>}
              {finding.ai_issue_summary && <div className="text-xs text-muted">建议摘要：{finding.ai_issue_summary}</div>}
              <div className="text-xs text-muted">报告状态：{finding.report_state || 'unused'}</div>
            </div>
          ) : <div className="text-xs text-muted">尚未分析</div>}
          {finding.ai_error && <div className="text-xs text-bad">错误：{finding.ai_error}</div>}
          <div className="flex items-center gap-2 flex-wrap">
            <Button size="sm" variant="outline" loading={analyzeMut.isPending}
              onClick={() => analyzeMut.mutate({ ids: [String(finding.finding_id)], force: true })}>
              <Bot size={13} className="mr-1" />重新分析
            </Button>
            <span className="text-xs text-muted">
              仓库映射：{repoMapping?.repo ? <span className="font-mono">{repoMapping.repo}</span> : '未映射'}
              {repoMapping?.mode ? ` (${repoMapping.mode})` : ''}
            </span>
          </div>
        </div>

        {/* 人工标记 */}
        <div className="rounded-md border border-line p-3 space-y-2">
          <div className="text-sm font-medium text-ink">人工标记（优先于 AI）</div>
          <div className="flex items-center gap-2 flex-wrap">
            <Select value={category} onChange={(v) => { setCategory(v); setTags([]) }} className="w-40"
              options={[{ value: '', label: '不指定（用 AI）' }, ...CATS.map(c => ({ value: c, label: labels[c] || c }))]} />
            <Input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="人工备注（可选）" className="flex-1 min-w-40" />
          </div>
          {category && (
            <div className="flex flex-wrap gap-1.5">
              {tagOptions.map(([slug, label]) => (
                <button key={slug} onClick={() => toggleTag(slug)}
                  className={`px-2 py-0.5 rounded-xs text-xs border transition-colors ${tags.includes(slug) ? 'border-accent/60 bg-surface-3 text-ink' : 'border-line text-muted hover:text-ink'}`}>
                  {label}
                </button>
              ))}
            </div>
          )}
          <div className="flex items-center gap-2">
            <Button size="sm" loading={overrideMut.isPending}
              disabled={!category}
              onClick={() => overrideMut.mutate({ fid: String(finding.finding_id),
                body: { category, sub_tags: tags, reason } })}>
              <CheckCircle2 size={13} className="mr-1" />保存人工标记
            </Button>
            {finding.label_source === 'manual' && (
              <Button size="sm" variant="ghost" loading={overrideMut.isPending}
                onClick={() => overrideMut.mutate({ fid: String(finding.finding_id), body: { clear: true } })}>
                清除人工标记
              </Button>
            )}
          </div>
        </div>

        {/* Issue */}
        <div className="rounded-md border border-line p-3 space-y-2">
          <div className="flex items-center gap-2">
            <span className="text-sm font-medium text-ink">GitHub Issue</span>
            <IssueBadge issue={issue} />
          </div>
          {issue?.error && <div className="text-xs text-bad">{issue.error}</div>}
          <div className="flex items-center gap-2 flex-wrap">
            <Button size="sm" onClick={() => onPreview(repoMapping?.repo || '')}>
              <Send size={13} className="mr-1" />预览并{issue?.state === 'created' ? '查看' : '发送'} Issue
            </Button>
            {issue && ['failed', 'blocked', 'unknown'].includes(issue.state) && (
              <Button size="sm" variant="outline" loading={retryMut.isPending}
                onClick={() => retryMut.mutate(String(finding.finding_id))}>
                {issue.state === 'unknown' ? '对账/重试' : '重试发送'}
              </Button>
            )}
          </div>
          <div className="text-xs text-muted">
            自动流程只对「核心代码」且经报告精判的 finding 建 issue；其他类型需在此手动发送。
          </div>
        </div>
      </div>
    </Dialog>
  )
}

// ── 任务 / 仓库映射视图 ─────────────────────────────────────────────────────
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
        <span className="text-sm text-muted">{tasks.length} 个任务 · AI 标签自动回写为 ARTEX 原生分类（不覆盖人工已选分类）</span>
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
    onSuccess: () => { toast({ type: 'success', message: '仓库映射已保存' }); invalidate() },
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
    onSuccess: () => { toast({ type: 'success', message: '已入队该任务的 AI 分析' }); invalidate() },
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
          <Button size="sm" variant="outline" loading={analyze.isPending}
            onClick={() => analyze.mutate(false)}>
            <Bot size={13} className="mr-1" />分析该任务
          </Button>
          <Button size="sm" variant="ghost" loading={analyze.isPending}
            onClick={() => analyze.mutate(true)}>强制重新分析</Button>
          {!forceConfirm ? (
            <Button size="sm" variant="outline" loading={syncCat.isPending}
              onClick={() => syncCat.mutate(false)}>
              <RefreshCw size={13} className="mr-1" />同步分类
            </Button>
          ) : (
            <span className="flex items-center gap-1">
              <Button size="sm" variant="danger" loading={syncCat.isPending}
                onClick={() => { syncCat.mutate(true); setForceConfirm(false) }}>
                确认覆盖
              </Button>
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
          <span className="text-sm font-medium text-ink">GitHub 仓库映射</span>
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
        {repo.notes?.length > 0 && (
          <div className="text-xs text-warn">{repo.notes.join('；')}</div>
        )}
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
          <Button size="sm" loading={saveRepo.isPending} onClick={() => saveRepo.mutate()}>保存映射</Button>
        </div>
      </div>
    </Card>
  )
}
