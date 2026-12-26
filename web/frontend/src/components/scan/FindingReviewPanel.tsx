import { useEffect, useRef, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Bot, Send, RefreshCw, GitBranch, MessageSquare, ShieldAlert, CheckCircle2,
  ExternalLink, ChevronDown, Loader2, RotateCcw, XCircle, AlertTriangle, Sparkles,
} from 'lucide-react'
import { Drawer } from '@/components/ui/Drawer'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { MarkdownContent } from '@/components/ai'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'

const CAT_LABEL: Record<string, string> = {
  core_code: '核心代码', credential: '凭据泄漏', exposure: '配置/信息暴露', other: '其他',
}
const SEV_LABEL: Record<string, string> = { critical: '严重', high: '高危', medium: '中危', low: '低危' }
const DRAFT_STATE: Record<string, string> = {
  editing: '草稿', sending: '发送中', sent: '已发送', unknown: '待对账',
}
const REV_KIND: Record<string, string> = {
  create: '初始草稿', manual_edit: '人工编辑', reset: '重新生成',
  reject_ai: '打回后 AI 修订', chat_apply: '应用 AI 对话建议', send_snapshot: '发送快照',
}
const SEVERITY_ORDER: Record<string, string> = { critical: 'bad', high: 'warn', medium: 'accent', low: 'muted' }

function errMsg(e: any): string {
  if (e?.errors?.length) return e.errors.join('；')
  return e?.message || '操作失败'
}
function asText(v: any, fb = ''): string {
  if (v == null) return fb
  if (typeof v === 'string') return v || fb
  try { return JSON.stringify(v) } catch { return fb }
}

interface Props {
  fid: string
  onClose: () => void
}

export function FindingReviewPanel({ fid, onClose }: Props) {
  const qc = useQueryClient()
  const toast = useToastStore(s => s.add)

  const reviewQ = useQuery<any>({
    queryKey: ['artex-ai-review', fid],
    queryFn: () => api.get(`/security/artex/ai/findings/${encodeURIComponent(fid)}/review`),
  })
  const detailQ = useQuery<any>({
    queryKey: ['artex-ai-artex-detail', fid],
    queryFn: () => api.get(`/security/artex/ai/findings/${encodeURIComponent(fid)}/artex-detail`, { timeoutMs: 30_000 }).catch((e: any) => ({ ok: false, error: errMsg(e) })),
    staleTime: 60_000,
  })

  const review = reviewQ.data
  const finding = review?.finding
  const draft = review?.draft
  const mapping = review?.repo_mapping
  const draftTarget = review?.draft_target_status

  // 草稿编辑表单
  const [title, setTitle] = useState('')
  const [body, setBody] = useState('')
  const [repoKey, setRepoKey] = useState('')
  const [rejectComment, setRejectComment] = useState('')
  const [confirmSend, setConfirmSend] = useState(false)
  const [showReject, setShowReject] = useState(false)
  const [showDetail, setShowDetail] = useState(true)
  const [identInput, setIdentInput] = useState('')
  const ensureTried = useRef(false)

  // 仓库 override 表单
  const [ovMode, setOvMode] = useState('auto')
  const [ovRepo, setOvRepo] = useState('')
  const [ovReason, setOvReason] = useState('')

  // AI 对话
  const [chatInput, setChatInput] = useState('')

  // 初始识别输入
  const [repoInput, setRepoInput] = useState('')

  useEffect(() => {
    ensureTried.current = false
    setConfirmSend(false); setShowReject(false); setChatInput(''); setRejectComment('')
  }, [fid])

  useEffect(() => {
    if (draft) {
      setTitle(draft.title || '')
      setBody(draft.body || '')
      setRepoKey(draft.repo_key || '')
    } else {
      setTitle(''); setBody(''); setRepoKey('')
    }
  }, [draft?.version, fid])

  useEffect(() => {
    if (mapping) {
      setOvMode(mapping.mode || 'auto')
      setOvRepo(mapping.repo_key || '')
      setOvReason(mapping.ov_reason || '')
    }
  }, [mapping?.mode, mapping?.repo_key, mapping?.ov_reason, fid])

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['artex-ai-review', fid] })
    qc.invalidateQueries({ queryKey: ['artex-ai-artex-detail', fid] })
    qc.invalidateQueries({ queryKey: ['artex-ai-findings'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-overview'] })
    qc.invalidateQueries({ queryKey: ['artex-ai-tasks'] })
  }

  const draftCreateMut = useMutation({
    mutationFn: () => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft`, {}),
    onSuccess: () => invalidate(),
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  // 打开详情时若尚无草稿，自动创建基线草稿（仅本地写，不调 LLM/不发送）
  useEffect(() => {
    if (reviewQ.isSuccess && review && !review.draft && !ensureTried.current && !draftCreateMut.isPending) {
      ensureTried.current = true
      draftCreateMut.mutate()
    }
  }, [reviewQ.isSuccess, review?.draft, draftCreateMut.isPending])

  const saveDraftMut = useMutation({
    mutationFn: () => api.put(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft`, {
      expected_version: draft?.version,
      title, body, repo_key: repoKey.trim(),
    }, { timeoutMs: 30_000 }),
    onSuccess: () => { toast({ type: 'success', message: '草稿已保存' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const resetDraftMut = useMutation({
    mutationFn: () => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/reset`, {
      expected_version: draft?.version,
    }, { timeoutMs: 30_000 }),
    onSuccess: () => { toast({ type: 'success', message: '已重新生成基线草稿' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const rejectMut = useMutation({
    mutationFn: () => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/reject`, {
      comment: rejectComment.trim(), expected_version: draft?.version,
    }, { timeoutMs: 120_000 }),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: r?.change_summary ? `AI 已修订：${r.change_summary}` : 'AI 已按打回意见修订草稿' })
      setRejectComment(''); setShowReject(false)
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const sendMut = useMutation({
    mutationFn: () => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/send`, {
      expected_version: draft?.version,
    }, { timeoutMs: 60_000 }),
    onSuccess: (r: any) => {
      setConfirmSend(false)
      if (r?.ok) toast({ type: 'success', message: r.adopted ? `已关联已有 issue #${r.number}` : `Issue 已创建 #${r.number}` })
      else if (r?.state === 'unknown') toast({ type: 'warning', message: `发送结果不确定：${r.error || '请点对账'}` })
      else toast({ type: 'error', message: r?.error || '发送失败' })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const reconcileMut = useMutation({
    mutationFn: () => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/reconcile`, {}, { timeoutMs: 60_000 }),
    onSuccess: (r: any) => {
      if (r?.ok) toast({ type: 'success', message: `已对账到 issue #${r.number}` })
      else toast({ type: 'warning', message: r?.error || '尚未找到已创建的 issue' })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const overrideMut = useMutation({
    mutationFn: () => api.put(`/security/artex/ai/findings/${encodeURIComponent(fid)}/repo-map/override`, {
      mode: ovMode, repo: ovMode === 'set' ? ovRepo.trim() : undefined, reason: ovReason.trim(),
    }),
    onSuccess: () => { toast({ type: 'success', message: '仓库映射已保存' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const identifyMut = useMutation({
    mutationFn: () => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/repo-map/identify`, { force: true }, { timeoutMs: 120_000 }),
    onSuccess: (r: any) => {
      const rm = r?.repo_mapping
      toast({ type: 'success', message: rm?.repo_key ? `识别为 ${rm.repo_key}` : (rm?.reason || '未识别到仓库') })
      invalidate()
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const chatMut = useMutation({
    mutationFn: (msg: string) => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/chat`, { message: msg }, { timeoutMs: 120_000 }),
    onSuccess: () => { setChatInput(''); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const applyProposalMut = useMutation({
    mutationFn: (messageId: string) => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/chat/${encodeURIComponent(messageId)}/apply`, {
      expected_version: draft?.version,
    }),
    onSuccess: () => { toast({ type: 'success', message: '已应用 AI 建议到草稿' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const dismissProposalMut = useMutation({
    mutationFn: (messageId: string) => api.post(`/security/artex/ai/findings/${encodeURIComponent(fid)}/draft/chat/${encodeURIComponent(messageId)}/dismiss`, {}),
    onSuccess: () => invalidate(),
  })

  const detail: any = detailQ.data
  const draftEditable = draft?.status === 'editing'
  const canSend = draftEditable && !!draftTarget?.writable && !!title.trim() && !!body.trim() && !sendMut.isPending
  const draftChanged = !!draft && (title !== (draft.title || '') || body !== (draft.body || '') || repoKey !== (draft.repo_key || ''))

  return (
    <Drawer open onClose={onClose} side="right"
      width="w-[min(1180px,calc(100vw-1rem))]"
      title={`Finding #${fid}${finding?.name ? ` · ${finding.name}` : ''}`}>
      {reviewQ.isLoading ? (
        <div className="py-10 flex items-center gap-2 text-sm text-muted"><Loader2 size={14} className="animate-spin" />加载中…</div>
      ) : reviewQ.isError || !review ? (
        <div className="py-6 text-sm text-bad">加载失败：{errMsg(reviewQ.error)}</div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_340px] gap-4 items-start">
          <div className="space-y-4 min-w-0">
            {/* 问题详情 */}
            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <Badge variant={(SEVERITY_ORDER[finding?.severity] || 'muted') as any}>{SEV_LABEL[finding?.severity] || finding?.severity || '—'}</Badge>
                <Badge variant="muted">{CAT_LABEL[finding?.effective_category] || finding?.effective_category || '未标记'}</Badge>
                {(finding?.effective_sub_tags || []).map((t: string) => (
                  <span key={t} className="text-[11px] px-1.5 py-0.5 rounded-xs bg-surface-2 text-muted">{t}</span>
                ))}
                <span className="text-xs text-muted font-mono">任务 {asText(finding?.task_name_live || `#${finding?.task_id}`, '—')}</span>
              </div>
              <div className="text-sm text-ink-2 whitespace-pre-wrap break-words">{asText(finding?.summary, '')}</div>
              {Array.isArray(finding?.assets) && finding.assets.length > 0 && (
                <div className="text-xs text-muted font-mono break-all flex flex-wrap gap-x-3 gap-y-0.5">
                  {finding.assets.map((a: any, i: number) => <span key={i}>{a.label || asText(a)}</span>)}
                </div>
              )}
              {finding?.ai_reason && <div className="text-xs text-muted">AI 依据：{finding.ai_reason}</div>}
              <button onClick={() => setShowDetail(v => !v)} className="text-xs text-accent-link inline-flex items-center gap-1">
                <ChevronDown size={13} className={showDetail ? '' : '-rotate-90'} />
                {showDetail ? '收起 ARTEX 原始问题详情' : '展开 ARTEX 原始问题详情（report/evidence）'}
              </button>
              {showDetail && (
                detailQ.isLoading ? <div className="text-xs text-muted">加载 ARTEX 详情…</div> : detail?.ok ? (
                  <div className="space-y-2 border-t border-line pt-2">
                    <div className="text-[11px] text-muted">以下来自 ARTEX 实时详情，已脱敏{Object.values(detail.truncated || {}).some(Boolean) ? '并截断' : ''}</div>
                    {detail.summary && <div className="text-sm whitespace-pre-wrap break-words">{detail.summary}</div>}
                    {detail.evidence && (
                      <details className="text-xs">
                        <summary className="cursor-pointer text-muted">Evidence</summary>
                        <pre className="mt-1 whitespace-pre-wrap break-words rounded-xs bg-surface-2 p-2 max-h-56 overflow-y-auto">{detail.evidence}</pre>
                      </details>
                    )}
                    {detail.report && (
                      <details className="text-xs" open>
                        <summary className="cursor-pointer text-muted">Report（Markdown）</summary>
                        <div className="mt-1 rounded-xs bg-surface-2 p-2 max-h-72 overflow-y-auto"><MarkdownContent content={detail.report} size="xs" /></div>
                      </details>
                    )}
                  </div>
                ) : (
                  <div className="text-xs text-warn border-t border-line pt-2">ARTEX 详情暂不可用：{detail?.error || '未知错误'}（仍可基于已存摘要处理）</div>
                )
              )}
            </section>

            {/* 仓库映射 */}
            <section className="rounded-md border border-line p-4 space-y-2.5">
              <div className="flex items-center gap-2 flex-wrap">
                <GitBranch size={15} className="text-muted" />
                <span className="text-sm font-medium text-ink">对应仓库（qwen 识别）</span>
                {mapping?.repo_key ? (
                  <Badge variant={mapping.writable ? 'ok' : 'warn'}>
                    {mapping.repo_key}
                  </Badge>
                ) : <Badge variant="muted">未识别</Badge>}
                {mapping?.source && mapping.repo_key && <span className="text-xs text-muted">来源：{mapping.source === 'qwen' ? 'qwen' : mapping.source === 'manual' ? '人工' : mapping.source}</span>}
                {mapping?.confidence != null && mapping?.source === 'qwen' && <span className="text-xs text-muted tnum">置信度 {Math.round((mapping.confidence || 0) * 100)}%</span>}
                {mapping?.writable
                  ? <Badge variant="ok">可创建 GitHub Issue</Badge>
                  : <Badge variant="warn">{mapping?.unsupported_reason || mapping?.reason || '不可发 issue'}</Badge>}
                <Button size="sm" variant="outline" className="ml-auto" loading={identifyMut.isPending}
                  onClick={() => identifyMut.mutate()}>
                  <Sparkles size={13} className="mr-1" />{mapping?.repo_key ? '重新识别仓库' : '识别仓库'}
                </Button>
              </div>
              {mapping?.reason && <div className="text-xs text-ink-2">qwen 依据：{mapping.reason}</div>}
              {mapping?.auto_status && mapping.auto_status !== 'mapped' && (
                <div className="text-xs text-muted">识别状态：{mapping.auto_status}{mapping.auto_error ? ` · ${mapping.auto_error}` : ''}</div>
              )}
              {mapping?.targets?.length > 0 && (
                <div className="text-xs text-muted">
                  解析目标：
                  {mapping.targets.slice(0, 8).map((t: any, i: number) => (
                    <span key={i} className="mr-2 font-mono">{t.kind}:{t.host || t.value || t.group}{t.path && t.path !== '/' ? t.path : ''}</span>
                  ))}
                </div>
              )}
              {mapping?.candidates?.length > 0 && (
                <div className="flex items-center gap-1.5 flex-wrap text-xs">
                  <span className="text-muted">候选：</span>
                  {mapping.candidates.map((c: any, i: number) => (
                    <button key={i} title={c.description || ''}
                      onClick={() => { setOvMode('set'); setOvRepo(c.repo_key); setRepoKey(c.repo_key || '') }}
                      className="px-1.5 py-0.5 rounded-xs border border-line hover:bg-surface-2 font-mono">
                      {c.repo_key}{c.roles?.length ? ` (${c.roles.join('/')})` : ''}
                    </button>
                  ))}
                </div>
              )}
              <div className="border-t border-line pt-2.5 space-y-2">
                <div className="text-xs text-muted">人工覆盖（优先于 qwen；none=不发送）</div>
                <div className="flex items-center gap-2 flex-wrap">
                  <Select value={ovMode} onChange={(v) => setOvMode(v)} className="w-36"
                    options={[{ value: 'auto', label: 'auto（用 qwen）' }, { value: 'set', label: 'set（手工指定）' }, { value: 'none', label: 'none（禁用）' }]} />
                  {ovMode === 'set' && (
                    <Input value={ovRepo} onChange={(e) => setOvRepo(e.target.value)}
                      placeholder="owner/repo 或 gh:owner/repo 或 GitHub URL" className="flex-1 min-w-52" />
                  )}
                  <Input value={ovReason} onChange={(e) => setOvReason(e.target.value)}
                    placeholder="原因（可选）" className="w-44" />
                  <Button size="sm" loading={overrideMut.isPending}
                    onClick={() => { overrideMut.mutate(); if (ovMode === 'set') setRepoKey(ovRepo.trim()) }}>
                    保存仓库设置
                  </Button>
                </div>
              </div>
            </section>

            {/* Issue 草稿 */}
            <section className="rounded-md border border-line p-4 space-y-2.5">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-sm font-medium text-ink">Issue 草稿</span>
                {draft ? (
                  <>
                    <Badge variant={draft.status === 'sent' ? 'ok' : draft.status === 'unknown' ? 'warn' : 'muted'}>
                      {DRAFT_STATE[draft.status] || draft.status} · v{draft.version}
                    </Badge>
                    {review.draft_stale && <Badge variant="warn">finding 已更新，可重置草稿</Badge>}
                    {draftTarget?.writable
                      ? <Badge variant="ok">目标可写</Badge>
                      : <Badge variant="warn">{draftTarget?.reason || '目标不可发送'}</Badge>}
                  </>
                ) : <Badge variant="muted">创建中…</Badge>}
                {draft?.status === 'sent' && draft.send_issue_url && (
                  <a href={draft.send_issue_url} target="_blank" rel="noreferrer"
                     className="text-xs text-accent-link inline-flex items-center gap-1 hover:underline">
                    issue #{draft.send_issue_number} <ExternalLink size={11} />
                  </a>
                )}
                <Button size="sm" variant="ghost" className="ml-auto" loading={resetDraftMut.isPending}
                  disabled={!draftEditable}
                  onClick={() => resetDraftMut.mutate()}>
                  <RotateCcw size={13} className="mr-1" />重置草稿
                </Button>
              </div>
              {draft?.status === 'unknown' && (
                <div className="rounded-md border border-warn/40 bg-warn-bg p-2.5 text-xs text-warn flex items-center gap-2">
                  <AlertTriangle size={14} />
                  <span className="flex-1">上次发送结果不确定（{draft.send_error || '超时/5xx'}），需先对账后才能继续编辑或重发。</span>
                  <Button size="sm" variant="outline" loading={reconcileMut.isPending}
                    onClick={() => reconcileMut.mutate()}>对账</Button>
                </div>
              )}
              {draft?.send_error && draft?.status === 'editing' && (
                <div className="text-xs text-bad">上次发送失败：{draft.send_error}</div>
              )}
              <div className="space-y-2">
                <Input value={title} onChange={(e) => setTitle(e.target.value)} disabled={!draftEditable}
                  placeholder="Issue 标题" />
                <Input value={repoKey} onChange={(e) => setRepoKey(e.target.value)} disabled={!draftEditable}
                  placeholder="目标仓库 gh:owner/repo / owner/repo" className="font-mono text-xs" />
                <textarea value={body} onChange={(e) => setBody(e.target.value)} disabled={!draftEditable}
                  placeholder="Issue 正文（Markdown）" className="min-h-52 w-full rounded-xs border border-line bg-surface-1 p-2 text-sm font-mono" />
              </div>
              <div className="flex items-center gap-2 flex-wrap">
                <Button size="sm" variant="outline" loading={saveDraftMut.isPending}
                  disabled={!draftEditable || !draftChanged}
                  onClick={() => saveDraftMut.mutate()}>
                  保存草稿
                </Button>
                <Button size="sm" variant="outline" disabled={!draftEditable}
                  onClick={() => setShowReject(v => !v)}>
                  <XCircle size={13} className="mr-1" />打回并评论
                </Button>
                {!confirmSend ? (
                  <Button size="sm" disabled={!canSend}
                    onClick={() => setConfirmSend(true)}
                    title={draftTarget?.writable ? '' : (draftTarget?.reason || '目标仓库不可发送')}>
                    <Send size={13} className="mr-1" />发送 Issue
                  </Button>
                ) : (
                  <span className="flex items-center gap-1.5 flex-wrap">
                    <span className="text-xs text-warn">确认发送到 <span className="font-mono">{repoKey}</span>？</span>
                    <Button size="sm" variant="danger" loading={sendMut.isPending}
                      onClick={() => sendMut.mutate()}>确认发送</Button>
                    <Button size="sm" variant="ghost" onClick={() => setConfirmSend(false)}>取消</Button>
                  </span>
                )}
                {!draftTarget?.writable && (
                  <span className="text-xs text-muted">{draftTarget?.reason || '仅 GitHub 且可写仓库可发送'}</span>
                )}
              </div>
              {showReject && draftEditable && (
                <div className="rounded-md border border-line bg-surface-2 p-2.5 space-y-2">
                  <div className="text-xs text-muted">写评论打回：qwen 会根据评论修改 issue 标题/正文措辞与目标仓库（公开仓库仍禁止目标/证据/凭据）。</div>
                  <textarea value={rejectComment} onChange={(e) => setRejectComment(e.target.value)}
                    placeholder="例如：标题不够具体，请突出未授权访问；正文简化到 3 点；这个其实属于 SSEMarket-Server 而不是前端"
                    className="min-h-20 w-full rounded-xs border border-line bg-surface-1 p-2 text-sm" />
                  <div className="flex items-center gap-2">
                    <Button size="sm" loading={rejectMut.isPending}
                      disabled={!rejectComment.trim()}
                      onClick={() => rejectMut.mutate()}>
                      <Bot size={13} className="mr-1" />提交打回并由 AI 修订
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => setShowReject(false)}>取消</Button>
                  </div>
                </div>
              )}
              {(review.revisions || []).length > 0 && (
                <details className="text-xs border-t border-line pt-2">
                  <summary className="cursor-pointer text-muted">修订历史（{review.revisions.length}）</summary>
                  <div className="mt-1.5 space-y-1.5">
                    {review.revisions.map((r: any) => (
                      <div key={r.version} className="rounded-xs bg-surface-2 p-2">
                        <div className="flex items-center gap-2 flex-wrap">
                          <Badge variant="muted">v{r.version}</Badge>
                          <span className="text-muted">{REV_KIND[r.kind] || r.kind}</span>
                          <span className="text-muted font-mono">{r.repo_key}</span>
                          <span className="ml-auto text-muted">{r.created_at ? formatDatetime(new Date(r.created_at * 1000).toISOString()) : ''}</span>
                        </div>
                        <div className="text-ink-2 mt-0.5">{r.title}</div>
                        {r.change_summary && <div className="text-muted mt-0.5">说明：{r.change_summary}</div>}
                      </div>
                    ))}
                  </div>
                </details>
              )}
            </section>
          </div>

          {/* AI 对话 */}
          <aside className="rounded-md border border-line p-3 lg:sticky lg:top-0 flex flex-col max-h-[75vh]">
            <div className="flex items-center gap-1.5 text-sm font-medium text-ink pb-2 border-b border-line">
              <MessageSquare size={14} />和 AI 讨论这个 Issue
            </div>
            <div className="flex-1 overflow-y-auto py-2 space-y-2 min-h-40">
              {(review.chat || []).length === 0 && (
                <div className="text-xs text-muted py-6 text-center">可以问 AI 这条 finding 的证据、修复建议，或让它帮你改 issue 草稿（会给出建议稿，确认后才应用）。</div>
              )}
              {review.chat.map((m: any) => (
                <div key={m.id} className={`text-xs rounded-md p-2 ${m.role === 'user' ? 'bg-surface-3 text-ink ml-6' : 'bg-surface-2 text-ink-2 mr-2'}`}>
                  <div className="whitespace-pre-wrap break-words">{m.content}</div>
                  {m.proposal && (
                    <div className="mt-2 border border-line rounded-md p-2 bg-surface-1 space-y-1">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <Badge variant={m.proposal_state === 'open' ? 'accent' : 'muted'}>
                          AI 建议 · {m.proposal_state || 'open'}
                        </Badge>
                        <span className="font-mono text-[11px] text-muted">{m.proposal.repo_key}</span>
                      </div>
                      <div className="font-medium text-ink">{m.proposal.title}</div>
                      <pre className="whitespace-pre-wrap break-words max-h-36 overflow-y-auto font-mono text-[11px] rounded-xs bg-surface-2 p-1.5">{m.proposal.body}</pre>
                      {m.proposal.change_summary && <div className="text-muted">说明：{m.proposal.change_summary}</div>}
                      {m.proposal_state === 'open' && (
                        <div className="flex items-center gap-1.5 pt-1">
                          <Button size="sm" loading={applyProposalMut.isPending}
                            disabled={m.base_version !== draft?.version || !draftEditable}
                            onClick={() => applyProposalMut.mutate(m.id)}>应用修改</Button>
                          <Button size="sm" variant="ghost" onClick={() => dismissProposalMut.mutate(m.id)}>忽略</Button>
                          {m.base_version !== draft?.version && <span className="text-[11px] text-warn">草稿已更新，建议已过期</span>}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              ))}
            </div>
            <div className="border-t border-line pt-2 flex gap-1.5">
              <textarea value={chatInput} onChange={(e) => setChatInput(e.target.value)}
                placeholder="问 AI 关于这个 issue…（Enter 发送，Shift+Enter 换行）"
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault()
                    if (chatInput.trim() && !chatMut.isPending) chatMut.mutate(chatInput.trim())
                  }
                }}
                className="flex-1 min-h-16 max-h-32 rounded-xs border border-line bg-surface-1 p-2 text-xs" />
              <Button size="sm" loading={chatMut.isPending} disabled={!chatInput.trim() || !draft}
                onClick={() => chatMut.mutate(chatInput.trim())}>
                <Send size={13} />
              </Button>
            </div>
          </aside>
        </div>
      )}
    </Drawer>
  )
}
