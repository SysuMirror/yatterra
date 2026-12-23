import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Radar, Sparkles, Loader2, Play, Trash2, Plus, Send,
  RefreshCw, ChevronRight, Save, MessageSquare, Check, X, ScanSearch,
  Terminal, ShieldCheck, ShieldAlert,
} from 'lucide-react'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { EmptyState } from '@/components/ui/EmptyState'
import { Drawer } from '@/components/ui/Drawer'
import { MarkdownContent } from '@/components/ai'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { formatDatetime } from '@/lib/format'

function errMsg(e: any): string { return e?.message || e?.error || '操作失败' }

const VERDICT_META: Record<string, { label: string; tone: 'ok' | 'warn' | 'bad' | 'muted' }> = {
  confirmed: { label: '问题已确认', tone: 'bad' },
  likely: { label: '很可能成立', tone: 'warn' },
  uncertain: { label: '证据不足', tone: 'warn' },
  unlikely: { label: '大概率不成立', tone: 'ok' },
  refuted: { label: '可排除', tone: 'ok' },
}
const STATUS_LABEL: Record<string, string> = {
  queued: '排队中', running: '取证中', synthesizing: '综合中',
  done: '已完成', failed: '失败', stopped: '已停止',
}
const KIND_LABEL: Record<string, string> = { pod: '容器内', host: '宿主机', manual: '人工' }
const KIND_TONE: Record<string, 'warn' | 'bad' | 'muted'> = { pod: 'warn', host: 'bad', manual: 'muted' }
const RUNNING = ['queued', 'running', 'synthesizing']

function isRunning(p: any): boolean { return RUNNING.includes(p?.status) }

// ── 列表 + 新建 ─────────────────────────────────────────────────────────────
export function ProbePanel() {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const [pod, setPod] = useState('')
  const [direction, setDirection] = useState('')
  const [filterPod, setFilterPod] = useState('')
  const [selected, setSelected] = useState<string | null>(null)

  const podsQ = useQuery<any>({
    queryKey: ['patrol', ''],
    queryFn: () => api.get('/security/patrol'),
    staleTime: 60_000,
  })
  const podOptions = useMemo(
    () => (podsQ.data?.pods || []).map((p: any) => ({ value: p.pod, label: p.pod })),
    [podsQ.data])

  const listQ = useQuery<any>({
    queryKey: ['probes', filterPod],
    queryFn: () => api.get(`/security/probe${filterPod ? `?pod=${encodeURIComponent(filterPod)}` : ''}`),
    refetchInterval: 8000,
  })

  const createMut = useMutation({
    mutationFn: () => api.post<any>('/security/probe', { pod, direction }, { timeoutMs: 30_000 }),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: '已开始定向排查（AI 正在进 Pod 取证）' })
      setDirection('')
      setSelected(r?.probe?.id || null)
      qc.invalidateQueries({ queryKey: ['probes'] })
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const canStart = !!pod && !!direction.trim() && !createMut.isPending

  const probes: any[] = listQ.data?.probes || []

  return (
    <div className="space-y-4">
      <Card padding="sm" className="space-y-3">
        <div className="flex items-center gap-2 flex-wrap">
          <Radar size={16} className="text-muted" />
          <span className="text-sm font-medium text-ink">定向排查</span>
          <span className="text-xs text-muted">
            我填一个方向，AI 真的进指定 Pod 只读取证，判断问题是否存在并给出可编辑、可执行的处置方案。
          </span>
        </div>
        <div className="grid gap-2.5 lg:grid-cols-[220px_minmax(0,1fr)_auto] lg:items-start">
          <Select value={pod} onChange={setPod} options={podOptions}
            placeholder={podsQ.isLoading ? '加载 Pod…' : '选择 Pod'} />
          <textarea value={direction} onChange={(e) => setDirection(e.target.value)}
            placeholder="填写排查方向 / 怀疑，例如：这个 pod 是不是在跑挖矿？有没有可疑外联？代码是否被投毒？supervisord 是否被塞了可疑程序？"
            className="w-full min-h-[76px] rounded-xs border border-line bg-surface-1 p-2.5 text-sm" />
          <Button loading={createMut.isPending} disabled={!canStart}
            onClick={() => createMut.mutate()} className="lg:mt-0">
            <Sparkles size={14} className="mr-1" />开始排查
          </Button>
        </div>
      </Card>

      <Card padding="sm" className="space-y-2.5">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-sm font-medium text-ink">排查记录</span>
          <Input value={filterPod} onChange={(e) => setFilterPod(e.target.value)}
            placeholder="按 Pod 名过滤…" className="w-44" />
          <Button variant="ghost" size="sm" onClick={() => qc.invalidateQueries({ queryKey: ['probes'] })}>
            <RefreshCw size={14} className="mr-1" />刷新
          </Button>
          <span className="ml-auto text-sm text-muted tnum">{probes.length} 条</span>
        </div>
      </Card>

      {listQ.isLoading ? (
        <EmptyState icon={<ScanSearch size={32} />} title="加载中" description="读取排查记录…" />
      ) : probes.length === 0 ? (
        <EmptyState icon={<Radar size={32} />} title="暂无排查记录"
          description="在上方选择 Pod、填写方向后，点「开始排查」。" />
      ) : (
        <div className="space-y-2">
          {probes.map((p: any) => {
            const meta = VERDICT_META[p.verdict]
            return (
              <Card key={p.id} padding="none">
                <button className="w-full text-left p-4 hover:bg-surface-2 transition-colors flex items-start gap-3"
                  onClick={() => setSelected(p.id)}>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-medium text-ink">{p.pod}</span>
                      <Badge variant={isRunning(p) ? 'warn' : p.status === 'failed' ? 'bad'
                        : p.status === 'done' ? 'muted' : 'muted'}>
                        {isRunning(p) && <Loader2 size={11} className="animate-spin" />}
                        {STATUS_LABEL[p.status] || p.status}
                      </Badge>
                      {meta && <Badge variant={meta.tone}>{meta.label}</Badge>}
                      {typeof p.confidence === 'number' && p.status === 'done' && (
                        <span className="text-xs text-muted tnum">置信度 {Math.round(p.confidence * 100)}%</span>
                      )}
                      <span className="text-xs text-muted ml-auto">
                        {p.created_at ? formatDatetime(new Date(p.created_at * 1000).toISOString()) : ''}
                      </span>
                    </div>
                    <div className="text-sm text-ink-2 mt-1 line-clamp-1">方向：{p.direction}</div>
                    {p.error && <div className="text-xs text-bad mt-1 line-clamp-1">{p.error}</div>}
                  </div>
                  <ChevronRight size={16} className="text-muted mt-0.5 shrink-0" />
                </button>
              </Card>
            )
          })}
        </div>
      )}

      {selected && (
        <ProbeDetail id={selected} onClose={() => setSelected(null)}
          onDeleted={() => { setSelected(null); qc.invalidateQueries({ queryKey: ['probes'] }) }} />
      )}
    </div>
  )
}

// ── 详情 Drawer ─────────────────────────────────────────────────────────────
function ProbeDetail({ id, onClose, onDeleted }: {
  id: string; onClose: () => void; onDeleted: () => void
}) {
  const qc = useQueryClient()
  const toast = useToastStore((s) => s.add)
  const enc = encodeURIComponent(id)
  const base = `/security/probe/${enc}`

  const q = useQuery<any>({
    queryKey: ['probe', id],
    queryFn: () => api.get(base),
    refetchInterval: (qq: any) => (isRunning(qq.state.data?.investigation) ? 4000 : false),
  })
  const inv = q.data?.investigation
  const chat: any[] = q.data?.chat || []
  const execs: any[] = q.data?.executions || []

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['probe', id] })
    qc.invalidateQueries({ queryKey: ['probes'] })
  }

  // 可编辑方案草稿
  const [steps, setSteps] = useState<any[]>([])
  const [planMd, setPlanMd] = useState('')
  const [dirty, setDirty] = useState(false)
  useEffect(() => {
    if (!inv) return
    setSteps(Array.isArray(inv.plan) ? inv.plan.map((s: any, i: number) => ({ ...s, idx: i })) : [])
    setPlanMd(inv.plan_md || '')
    setDirty(false)
  }, [inv?.plan_rev, inv?.id])

  const editStep = (i: number, patch: any) => {
    setSteps((cur) => cur.map((s, j) => (j === i ? { ...s, ...patch } : s)))
    setDirty(true)
  }
  const addStep = () => {
    setSteps((cur) => [...cur, { idx: cur.length, title: '', rationale: '', kind: 'pod', cmd: '', expected: '' }])
    setDirty(true)
  }
  const removeStep = (i: number) => {
    setSteps((cur) => cur.filter((_, j) => j !== i).map((s, j) => ({ ...s, idx: j })))
    setDirty(true)
  }

  const saveMut = useMutation({
    mutationFn: () => api.post(base + '/plan', { steps, plan_md: planMd }, { timeoutMs: 30_000 }),
    onSuccess: () => { toast({ type: 'success', message: '方案已保存' }); setDirty(false); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const rerunMut = useMutation({
    mutationFn: () => api.post(base + '/rerun', {}, { timeoutMs: 30_000 }),
    onSuccess: (r: any) => {
      toast({ type: 'success', message: '已重新发起排查' })
      qc.invalidateQueries({ queryKey: ['probes'] })
      const nid = r?.probe?.id
      if (nid) { onClose() }
    },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const delMut = useMutation({
    mutationFn: () => api.del(base),
    onSuccess: () => { toast({ type: 'success', message: '已删除' }); onDeleted() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const stopMut = useMutation({
    mutationFn: () => api.post(base + '/stop', {}),
    onSuccess: () => { toast({ type: 'success', message: '已请求停止' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  const execStepMut = useMutation({
    mutationFn: async (i: number) => {
      if (dirty) await saveMut.mutateAsync()
      return api.post(base + `/steps/${i}/execute`, {}, { timeoutMs: 90_000 })
    },
    onSuccess: () => { toast({ type: 'success', message: '已执行该步骤' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const execAllMut = useMutation({
    mutationFn: async () => {
      if (dirty) await saveMut.mutateAsync()
      return api.post(base + '/steps/execute', {}, { timeoutMs: 30_000 })
    },
    onSuccess: () => { toast({ type: 'success', message: '已开始执行全部可执行步骤' }); invalidate() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })

  // 每条步骤最近一次执行结果
  const lastExec = useMemo(() => {
    const m: Record<number, any> = {}
    for (const e of execs) m[e.step_idx] = e
    return m
  }, [execs])

  const meta = inv ? VERDICT_META[inv.verdict] : null
  const evidence: any[] = Array.isArray(inv?.evidence) ? inv.evidence : []
  const lanes: any[] = Array.isArray(inv?.lanes) ? inv.lanes : []
  const running = isRunning(inv)

  return (
    <Drawer open onClose={onClose} side="right"
      width="w-[min(1160px,calc(100vw-1rem))]"
      title={`定向排查 · ${inv?.pod || ''}`}>
      {q.isLoading ? (
        <div className="py-10 flex items-center gap-2 text-sm text-muted">
          <Loader2 size={14} className="animate-spin" />加载中…
        </div>
      ) : q.isError || !inv ? (
        <div className="py-6 text-sm text-bad">加载失败：{errMsg(q.error)}</div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_340px] gap-4 items-start">
          <div className="space-y-4 min-w-0">
            {/* 概览 */}
            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="font-medium text-ink">{inv.pod}</span>
                <Badge variant={running ? 'warn' : inv.status === 'failed' ? 'bad' : 'muted'}>
                  {running && <Loader2 size={11} className="animate-spin" />}
                  {STATUS_LABEL[inv.status] || inv.status}
                </Badge>
                {meta && inv.status === 'done' && (
                  <Badge variant={meta.tone}>
                    {inv.verdict === 'confirmed' || inv.verdict === 'likely'
                      ? <ShieldAlert size={11} /> : <ShieldCheck size={11} />}
                    {meta.label}
                  </Badge>
                )}
                {inv.severity && inv.status === 'done' && <Badge variant="muted">严重度 {inv.severity}</Badge>}
                {typeof inv.confidence === 'number' && inv.status === 'done' && (
                  <span className="text-xs text-muted tnum">置信度 {Math.round(inv.confidence * 100)}%</span>
                )}
                <span className="text-xs text-muted ml-auto">
                  {inv.started_at ? formatDatetime(new Date(inv.started_at * 1000).toISOString()) : ''}
                </span>
              </div>
              <div className="text-sm text-ink-2 whitespace-pre-wrap break-words rounded-xs bg-surface-2 p-2">
                <span className="text-muted">排查方向：</span>{inv.direction}
              </div>
              {inv.summary && (
                <div className="text-sm text-ink font-medium">{inv.summary}</div>
              )}
              {inv.error && <div className="text-xs text-bad">错误：{inv.error}</div>}
            </section>

            {/* 取证进度 / 各 lane */}
            {running && (
              <section className="rounded-md border border-line p-4 space-y-2">
                <div className="text-sm font-medium text-ink flex items-center gap-2">
                  <Loader2 size={14} className="animate-spin" />
                  {inv.status === 'synthesizing' ? 'AI 正在综合结论…' : 'AI 正在进 Pod 只读取证…'}
                </div>
                <div className="text-xs text-muted">
                  分主题并行取证（进程/网络/文件/持久化），每条 lane 会在容器内发多条只读命令。
                </div>
                <div className="space-y-1.5">
                  {(lanes.length ? lanes : []).map((l: any, i: number) => (
                    <div key={i} className="text-xs rounded-xs border border-line p-2">
                      <div className="flex items-center gap-1.5">
                        <Badge variant={l.ok ? 'ok' : 'muted'}>{l.ok ? '完成' : '进行中'}</Badge>
                        <span className="text-ink">{l.label || l.lane}</span>
                      </div>
                      {l.summary && <div className="text-muted mt-1 line-clamp-3 whitespace-pre-wrap">{l.summary}</div>}
                    </div>
                  ))}
                  {lanes.length === 0 && <div className="text-xs text-muted">正在启动取证 lane…</div>}
                </div>
              </section>
            )}

            {/* 结论 + 证据 */}
            {inv.status === 'done' && (
              <section className="rounded-md border border-line p-4 space-y-2">
                <div className="text-sm font-medium text-ink">取证证据</div>
                {evidence.length === 0 ? (
                  <div className="text-xs text-muted">未发现与该方向相关的证据。</div>
                ) : (
                  <div className="space-y-1.5">
                    {evidence.map((e: any, i: number) => (
                      <div key={i} className="rounded-xs border border-line p-2 text-xs space-y-0.5">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <Badge variant="muted">{e.kind || 'cmd'}</Badge>
                          <span className="text-ink break-words">{e.claim}</span>
                          {e.lane && <span className="text-muted">· {e.lane}</span>}
                        </div>
                        {e.ref && <div className="text-muted font-mono break-all">出处：{e.ref}</div>}
                        {e.snippet && (
                          <pre className="mt-0.5 whitespace-pre-wrap break-words rounded-xs bg-surface-2 p-1.5 max-h-40 overflow-y-auto">{e.snippet}</pre>
                        )}
                      </div>
                    ))}
                  </div>
                )}
                {lanes.length > 0 && (
                  <details className="text-xs">
                    <summary className="cursor-pointer text-muted">各 lane 取证摘要（{lanes.length}）</summary>
                    <div className="mt-1.5 space-y-1.5">
                      {lanes.map((l: any, i: number) => (
                        <div key={i} className="rounded-xs border border-line p-2">
                          <div className="text-ink">{l.label || l.lane}{l.ok ? '' : '（未完成）'}</div>
                          <div className="text-muted whitespace-pre-wrap break-words">{l.summary || l.error || '—'}</div>
                        </div>
                      ))}
                    </div>
                  </details>
                )}
              </section>
            )}

            {/* 处置方案（可编辑 + 可执行） */}
            {inv.status === 'done' && (
              <section className="rounded-md border border-line p-4 space-y-2.5">
                <div className="flex items-center gap-2 flex-wrap">
                  <Terminal size={15} className="text-muted" />
                  <span className="text-sm font-medium text-ink">处置方案（可编辑）</span>
                  {dirty && <Badge variant="warn">未保存</Badge>}
                  <div className="ml-auto flex items-center gap-1.5">
                    <Button size="sm" variant="ghost" onClick={addStep}><Plus size={13} className="mr-1" />添加步骤</Button>
                    <Button size="sm" variant="outline" loading={saveMut.isPending} disabled={!dirty}
                      onClick={() => saveMut.mutate()}><Save size={13} className="mr-1" />保存方案</Button>
                    <Button size="sm" loading={execAllMut.isPending}
                      disabled={!steps.some((s: any) => s.kind !== 'manual')}
                      onClick={() => execAllMut.mutate()}>
                      <Play size={13} className="mr-1" />执行全部
                    </Button>
                  </div>
                </div>
                <div className="text-[11px] text-warn">
                  执行不经审批链路，直接以超级管理员身份在容器内 / 宿主执行；仍会被平台硬拒绝闸拦截危险命令并留痕。
                </div>
                {steps.length === 0 && <div className="text-xs text-muted">暂无处置步骤。可手动「添加步骤」，或让 AI 通过对话补充。</div>}
                <div className="space-y-2">
                  {steps.map((s: any, i: number) => {
                    const ex = lastExec[i]
                    return (
                      <div key={i} className="rounded-xs border border-line p-2.5 space-y-1.5">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className="text-xs text-muted tnum">{i + 1}</span>
                          <Input value={s.title} onChange={(e) => editStep(i, { title: e.target.value })}
                            placeholder="步骤标题" className="w-56 h-7 text-xs" />
                          <Select value={s.kind || 'pod'} onChange={(v) => editStep(i, { kind: v })}
                            options={[
                              { value: 'pod', label: '容器内命令' },
                              { value: 'host', label: '宿主机命令' },
                              { value: 'manual', label: '人工操作' },
                            ]} className="w-32" />
                          <Badge variant={KIND_TONE[s.kind] || 'muted'}>{KIND_LABEL[s.kind] || s.kind}</Badge>
                          <div className="ml-auto flex items-center gap-1.5">
                            <Button size="sm" variant="outline" disabled={s.kind === 'manual'}
                              loading={execStepMut.isPending && execStepMut.variables === i}
                              onClick={() => execStepMut.mutate(i)}>
                              <Play size={12} className="mr-1" />执行
                            </Button>
                            <Button size="sm" variant="ghost" onClick={() => removeStep(i)}>
                              <Trash2 size={12} />
                            </Button>
                          </div>
                        </div>
                        {s.kind !== 'manual' && (
                          <textarea value={s.cmd} onChange={(e) => editStep(i, { cmd: e.target.value })}
                            placeholder={s.kind === 'host' ? '宿主机命令（root）' : '容器内命令（cloud）'}
                            className="w-full min-h-[44px] rounded-xs border border-line bg-surface-1 p-2 text-xs font-mono" />
                        )}
                        <Input value={s.rationale} onChange={(e) => editStep(i, { rationale: e.target.value })}
                          placeholder="为什么这么做（可选）" className="w-full h-7 text-xs" />
                        {s.expected && <div className="text-[11px] text-muted">预期：{s.expected}</div>}
                        {ex && (
                          <div className="border-t border-line pt-1.5 space-y-0.5">
                            <div className="flex items-center gap-1.5">
                              <Badge variant={ex.status === 'ok' ? 'ok' : ex.status === 'skipped' ? 'muted'
                                : ex.status === 'denied' ? 'warn' : 'bad'}>
                                {ex.status === 'running' ? '执行中' : ex.status === 'ok' ? '成功'
                                  : ex.status === 'denied' ? '被拒绝' : ex.status === 'skipped' ? '跳过' : '失败'}
                              </Badge>
                              {ex.layer && <span className="text-[11px] text-muted">闸：{ex.layer}</span>}
                              {ex.finished_at && <span className="text-[11px] text-muted ml-auto">
                                {formatDatetime(new Date(ex.finished_at * 1000).toISOString())}</span>}
                            </div>
                            {ex.output && (
                              <pre className="whitespace-pre-wrap break-words rounded-xs bg-surface-2 p-1.5 max-h-48 overflow-y-auto text-[11px]">{ex.output}</pre>
                            )}
                            {ex.error && <div className="text-[11px] text-bad">{ex.error}</div>}
                          </div>
                        )}
                      </div>
                    )
                  })}
                </div>
                <details className="text-xs" open={!!planMd}>
                  <summary className="cursor-pointer text-muted">方案备注（Markdown）</summary>
                  <textarea value={planMd} onChange={(e) => { setPlanMd(e.target.value); setDirty(true) }}
                    className="mt-1.5 w-full min-h-20 rounded-xs border border-line bg-surface-1 p-2 text-xs font-mono"
                    placeholder="处置思路概述（可选）" />
                  {planMd && <div className="mt-1.5 rounded-xs bg-surface-2 p-2"><MarkdownContent content={planMd} size="xs" /></div>}
                </details>
              </section>
            )}

            {/* 底部动作 */}
            <section className="rounded-md border border-line p-4 space-y-2">
              <div className="flex items-center gap-2 flex-wrap">
                <Button size="sm" loading={rerunMut.isPending} onClick={() => rerunMut.mutate()}>
                  <RefreshCw size={13} className="mr-1" />重新排查
                </Button>
                {running && (
                  <Button size="sm" variant="outline" loading={stopMut.isPending} onClick={() => stopMut.mutate()}>
                    <X size={13} className="mr-1" />停止
                  </Button>
                )}
                <Button size="sm" variant="danger" loading={delMut.isPending} onClick={() => delMut.mutate()}>
                  <Trash2 size={13} className="mr-1" />删除
                </Button>
                <span className="text-xs text-muted">取证为只读；执行仅超级管理员可用且不自动运行。</span>
              </div>
            </section>
          </div>

          {/* 对话 */}
          <ProbeChat id={id} chat={chat} onChanged={invalidate} disabled={running} />
        </div>
      )}
    </Drawer>
  )
}

// ── 对话 ────────────────────────────────────────────────────────────────────
function ProbeChat({ id, chat, onChanged, disabled }: {
  id: string; chat: any[]; onChanged: () => void; disabled: boolean
}) {
  const toast = useToastStore((s) => s.add)
  const [input, setInput] = useState('')
  const boxRef = useRef<HTMLDivElement>(null)
  const base = `/security/probe/${encodeURIComponent(id)}`

  useEffect(() => { setInput('') }, [id])
  useEffect(() => {
    const el = boxRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [chat.length])

  const chatMut = useMutation({
    mutationFn: (msg: string) => api.post(base + '/chat', { message: msg }, { timeoutMs: 120_000 }),
    onSuccess: () => { setInput(''); onChanged() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const applyMut = useMutation({
    mutationFn: (mid: number) => api.post(base + `/chat/${mid}/apply`, {}, { timeoutMs: 30_000 }),
    onSuccess: () => { toast({ type: 'success', message: '已应用 AI 修正方案' }); onChanged() },
    onError: (e: any) => toast({ type: 'error', message: errMsg(e) }),
  })
  const dismissMut = useMutation({
    mutationFn: (mid: number) => api.post(base + `/chat/${mid}/dismiss`, {}),
    onSuccess: () => onChanged(),
  })

  const send = () => {
    const msg = input.trim()
    if (!msg || chatMut.isPending || disabled) return
    chatMut.mutate(msg)
  }

  return (
    <aside className="rounded-md border border-line p-3 lg:sticky lg:top-0 flex flex-col max-h-[75vh]">
      <div className="flex items-center gap-1.5 text-sm font-medium text-ink pb-2 border-b border-line">
        <MessageSquare size={14} />和 AI 讨论 / 修正方案
      </div>
      <div ref={boxRef} className="flex-1 overflow-y-auto py-2 space-y-2 min-h-40">
        {(chat || []).length === 0 && (
          <div className="text-xs text-muted py-6 text-center">
            {disabled ? '取证进行中，结束后即可讨论。' : '可以追问证据、让 AI 调整处置方案。'}
          </div>
        )}
        {(chat || []).map((m: any) => (
          <div key={m.id}
            className={`text-xs rounded-md p-2 ${m.role === 'user' ? 'bg-surface-3 text-ink ml-6' : 'bg-surface-2 text-ink-2 mr-2'}`}>
            <div className="whitespace-pre-wrap break-words">{m.content}</div>
            {m.proposed_plan && (
              <div className="mt-2 border border-line rounded-md p-2 bg-surface-1 space-y-1">
                <div className="flex items-center gap-1.5 flex-wrap">
                  <Badge variant={m.plan_state === 'open' ? 'accent' : 'muted'}>
                    AI 修正方案 · {m.plan_state || 'open'}
                  </Badge>
                  <span className="text-ink font-medium">{m.proposed_plan.length} 个步骤</span>
                </div>
                {m.plan_state === 'open' && (
                  <div className="flex items-center gap-1.5 pt-1">
                    <Button size="sm" loading={applyMut.isPending} onClick={() => applyMut.mutate(m.id)}>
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
        ))}
      </div>
      <div className="border-t border-line pt-2 flex gap-1.5">
        <textarea value={input} onChange={(e) => setInput(e.target.value)}
          placeholder={disabled ? '取证进行中…' : '例如：把清理命令改成先备份再删（Enter 发送）'}
          disabled={disabled}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() }
          }}
          className="flex-1 min-h-16 max-h-32 rounded-xs border border-line bg-surface-1 p-2 text-xs disabled:opacity-50" />
        <Button size="sm" loading={chatMut.isPending} disabled={!input.trim() || disabled}
          onClick={send}><Send size={13} /></Button>
      </div>
    </aside>
  )
}
