import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ShieldAlert, ShieldCheck, ScanSearch, RefreshCw, AlertTriangle, Activity, Search, KeyRound, GitBranch, Swords, Radar, Plus, Play, Pause } from 'lucide-react'
import SectionHeader from '@/components/layout/SectionHeader'
import { MetricCard } from '@/components/domain/MetricCard'
import { SeverityCards } from '@/components/domain/SeverityCards'
import { Card } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Select } from '@/components/ui/Select'
import { Input } from '@/components/ui/Input'
import { EmptyState } from '@/components/ui/EmptyState'
import { Link } from 'react-router'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'
import { formatDatetime, formatDuration } from '@/lib/format'
const SEV_LABEL: Record<string, string> = { critical: '严重', high: '高危', medium: '中危', low: '低危' }
function sevVariant(sev?: string): 'bad' | 'warn' | 'accent' | 'muted' {
  switch ((sev || '').toLowerCase()) { case 'critical': return 'bad'; case 'high': return 'warn'; case 'medium': return 'accent'; default: return 'muted' }
}
function sevHint(sev: string): string { return SEV_LABEL[sev] || sev }
function countOf(v: any): number | null {
  if (typeof v === 'number') return v
  const n = Number(v)
  return Number.isFinite(n) ? n : null
}
function asText(v: any, fallback = ''): string {
  if (v == null) return fallback
  if (typeof v === 'string') return v || fallback
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  try { return JSON.stringify(v) } catch { return fallback }
}
export function ArtexPanel() {
  const qc = useQueryClient()
  const { role } = useAuth()
  const canRun = role === 'super'

  const [sev, setSev] = useState('')
  const [task, setTask] = useState('')
  const [page, setPage] = useState(1)
  const [desc, setDesc] = useState('')
  const [goal, setGoal] = useState('')
  const [pod, setPod] = useState('')
  const [confirm, setConfirm] = useState(false)

  const { data: status, isError: statusError } = useQuery<any>({
    queryKey: ['artex-status'],
    queryFn: () => api.get('/security/artex'),
    staleTime: 10_000,
    refetchInterval: 15_000,
  })
  const { data: stats } = useQuery<any>({
    queryKey: ['artex-stats'],
    queryFn: () => api.get('/security/artex/stats').catch(() => null),
    staleTime: 15_000,
    refetchInterval: 30_000,
  })
  const { data: tasks } = useQuery<any>({
    queryKey: ['artex-tasks'],
    queryFn: () => api.get('/security/artex/tasks').catch(() => null),
    staleTime: 10_000,
    refetchInterval: 10_000,
  })
  const { data: targets, isError: targetsError } = useQuery<any>({
    queryKey: ['artex-targets'],
    // 后端要逐个解析组 Service 的 ClusterIP + 探 :8080，冷启动可能十几秒；
    // 用默认 20s 会被 abort，导致 Pod 下拉为空（“选择不了 Pod”）。
    queryFn: () => api.get('/security/artex/targets', { timeoutMs: 60_000 }).catch(() => null),
    staleTime: 15_000,
    refetchInterval: 30_000,
  })
  const { data: findings } = useQuery<any>({
    queryKey: ['artex-findings', sev, task, page],
    queryFn: () => {
      const p = new URLSearchParams({ page: String(page), limit: '50' })
      if (sev) p.set('severity', sev)
      if (task) p.set('task', task)
      return api.get(`/security/artex/findings?${p.toString()}`)
    },
    staleTime: 10_000,
    refetchInterval: 15_000,
  })

  const createTask = useMutation({
    mutationFn: () =>
      api.post('/security/artex/tasks', { description: desc.trim(), goal: goal.trim() }),
    onSuccess: () => {
      setDesc(''); setGoal('')
      qc.invalidateQueries({ queryKey: ['artex-tasks'] })
      qc.invalidateQueries({ queryKey: ['artex-status'] })
    },
  })
  const control = useMutation({
    mutationFn: ({ id, action }: { id: string; action: string }) =>
      api.post(`/security/artex/tasks/${encodeURIComponent(id)}/control`, { action }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['artex-tasks'] }),
  })
  const podScan = useMutation({
    mutationFn: () => api.post<any>('/security/artex/pod-scan', { pod, goal: goal.trim() }),
    onSuccess: () => {
      setConfirm(false)
      qc.invalidateQueries({ queryKey: ['artex-tasks'] })
      qc.invalidateQueries({ queryKey: ['artex-status'] })
      qc.invalidateQueries({ queryKey: ['artex-targets'] })
    },
  })

  const bySev: Record<string, number> = (stats && (stats.by_severity || stats.severity || stats)) || {}
  const taskList: any[] = (tasks?.tasks || (Array.isArray(tasks) ? tasks : [])) || []
  const activeId = status?.active != null ? String(status.active) : ''
  // 带 task 过滤时 ARTEX 回裸数组（后端已归一化，这里双保险）
  const findingItems: any[] = Array.isArray(findings) ? findings : (findings?.items || [])
  const total = Array.isArray(findings) ? findings.length : (findings?.total ?? 0)
  const targetList: any[] = targets?.targets || []
  const podList: any[] = targetList.filter((t) => t.selectable)
  const sel = podList.find((t) => t.name === pod)

  return (
    <div className="space-y-5">
      <Card padding="md" className="scroll-mt-20" >
        <div id="artex-status" className="flex items-center gap-3 flex-wrap scroll-mt-20">
          <span className="flex items-center gap-2 font-medium text-ink">
            <Swords size={18} />ARTEX 自主渗透平台
          </span>
          <Badge variant={status?.ok ? 'ok' : status ? 'bad' : 'muted'} dot>
            {status?.ok ? '在线' : status?.reachable ? '异常' : status ? '不可达' : '状态未知'}
          </Badge>
          {status?.version && <span className="text-xs text-muted font-mono">v{status.version}</span>}
          {status?.url && <span className="text-xs text-muted font-mono">{status.url}</span>}
          <span className="ml-auto text-sm text-muted">
            任务 {countOf(status?.tasks) ?? taskList.length} · 活跃 {asText(status?.active, '—')}
          </span>
        </div>
        {(statusError || status == null) ? (
          <div className="mt-2 text-sm text-bad">
            无法读取 ARTEX 状态，请稍后重试。
          </div>
        ) : (!status.ok && status.error && (
          <div className="mt-2 text-sm text-bad">连接失败：{status.error}</div>
        ))}
      </Card>

      <SeverityCards bySev={bySev} />

      <Card padding="md" className="scroll-mt-20" >
        <div id="artex-launch" className="text-sm font-medium text-ink mb-3 flex items-center gap-2 scroll-mt-20">
          <Radar size={15} />发起渗透
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          <Select
            value={pod}
            onChange={(v) => { setPod(v); setConfirm(false) }}
            options={[{ value: '', label: '选择 Pod…' },
                      ...podList.map((t) => ({ value: t.name, label: `${t.name}（${t.status}）` }))]}
            className="w-64"
          />
          {sel && <span className="text-xs text-muted font-mono">{sel.internal_url}</span>}
          {targetsError ? (
            <span className="text-xs text-bad">目标列表加载失败，稍后自动重试</span>
          ) : podList.length === 0 ? (
            <span className="text-xs text-muted">暂无可选 Pod</span>
          ) : null}
          {!confirm ? (
            <Button
              size="sm"
              disabled={!canRun || !sel}
              onClick={() => setConfirm(true)}
              title="ARTEX 经集群内网直连该 Pod 的 Web 服务"
            >
              对该 Pod 发起
            </Button>
          ) : (
            <>
              <span className="text-sm text-warn">确认发起真实渗透？</span>
              <Button
                size="sm"
                variant="danger"
                loading={podScan.isPending}
                onClick={() => podScan.mutate()}
              >
                确认
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirm(false)}>取消</Button>
            </>
          )}
          {podScan.isError && (
            <span className="text-sm text-bad">{(podScan.error as any)?.message || '发起失败'}</span>
          )}
          {podScan.isSuccess && (
            <span className="text-sm text-ok">
              已创建任务 {podScan.data?.task?.id || '—'}（目标 {podScan.data?.target}）
            </span>
          )}
        </div>
        <div className="mt-4 pt-3 border-t border-line/60">
          <div className="text-xs text-muted mb-2">或对外部目标新建任务</div>
          <div className="flex items-center gap-2 flex-wrap">
            <Input
              value={desc}
              onChange={(e) => setDesc(e.target.value)}
              placeholder="目标描述，如：对 https://example.com 做端到端渗透，重点测试越权与注入"
              disabled={!canRun}
              className="flex-1 min-w-64"
            />
            <Input
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              placeholder="目标（可选）"
              disabled={!canRun}
              className="w-48"
            />
            <Button
              onClick={() => createTask.mutate()}
              disabled={!canRun || !desc.trim()}
              loading={createTask.isPending}
              size="sm"
            >
              <Plus size={14} className="mr-1" />创建任务
            </Button>
            {createTask.isError && (
              <span className="text-sm text-bad">{(createTask.error as any)?.message || '创建失败'}</span>
            )}
          </div>
          {!canRun && <div className="mt-1 text-xs text-muted">仅超级管理员可执行</div>}
        </div>
      </Card>

      <SectionHeader
        id="artex-tasks"
        title="渗透任务"
        meta={`${taskList.length} 个`}
        collapsible
        defaultOpen={taskList.length <= 8}
      >
        {taskList.length === 0 ? (
          <div className="py-2">
            <EmptyState icon={<Swords size={32} />} title="暂无任务" description="创建一个任务开始端到端渗透。" />
          </div>
        ) : (
          <div className="divide-y divide-line">
            {taskList.map((t) => {
              const st = String(t.status || '').toLowerCase()
              const isActive = String(t.id) === activeId
              const live = (st === 'running' || st === 'active' || isActive) && st !== 'paused'
              const badge: 'ok' | 'warn' | 'muted' =
                st === 'paused' ? 'warn' : live ? 'ok' : st === 'completed' ? 'muted' : 'muted'
              const label = t.paused ? '已暂停' : (asText(t.status) || (live ? '运行中' : '—'))
              return (
              <div key={t.id} className="p-4 flex items-center gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-ink truncate">{asText(t.name) || asText(t.description) || String(t.id)}</span>
                    <Badge variant={badge} dot={live}>{label}</Badge>
                    {isActive && <Badge variant="accent">当前</Badge>}
                  </div>
                  <div className="text-xs text-muted font-mono mt-0.5 truncate">
                    {t.id}
                    {t.created_at ? ` · ${formatDatetime(t.created_at)}` : ''}
                    {countOf(t.findings) != null ? ` · ${countOf(t.findings)} 项结果` : ''}
                  </div>
                </div>
                {canRun && (
                  <div className="flex items-center gap-2 shrink-0">
                    <Button
                      variant="ghost" size="sm"
                      onClick={() => control.mutate({ id: t.id, action: 'resume' })}
                      disabled={control.isPending || !t.paused}
                    >
                      <Play size={14} className="mr-1" />恢复
                    </Button>
                    <Button
                      variant="ghost" size="sm"
                      onClick={() => control.mutate({ id: t.id, action: 'pause' })}
                      disabled={control.isPending || !!t.paused}
                    >
                      <Pause size={14} className="mr-1" />暂停
                    </Button>
                  </div>
                )}
              </div>
              )
            })}
          </div>
        )}
      </SectionHeader>

      <Card padding="none" className="scroll-mt-20" >
        <div id="artex-findings" className="p-4 flex items-center gap-2 flex-wrap border-b border-line scroll-mt-20">
          <span className="text-sm font-medium text-ink">漏洞结果</span>
          <Select
            value={sev}
            onChange={(v) => { setSev(v); setPage(1) }}
            options={[
              { value: '', label: '全部等级' },
              { value: 'critical', label: '严重' },
              { value: 'high', label: '高危' },
              { value: 'medium', label: '中危' },
              { value: 'low', label: '低危' },
            ]}
            className="w-32"
          />
          <Select
            value={task}
            onChange={(v) => { setTask(v); setPage(1) }}
            options={[{ value: '', label: '全部任务' }, ...taskList.map((t) => ({ value: t.id, label: asText(t.name) || String(t.id) }))]}
            className="w-48"
          />
          <span className="ml-auto text-sm text-muted tnum">{total} 项</span>
        </div>
        {findingItems.length === 0 ? (
          <div className="p-6">
            <EmptyState icon={<ShieldCheck size={32} />} title="暂无漏洞结果" description="ARTEX 尚未在此条件下产生结果。" />
          </div>
        ) : (
          <div className="divide-y divide-line">
            {findingItems.map((f) => (
              <div key={f.id} className="p-4 flex items-start gap-3">
                <Badge variant={sevVariant(f.severity)}>{sevHint(f.severity)}</Badge>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium text-ink">{asText(f.vulnclass, '漏洞')}</span>
                    <span className="text-xs text-muted">{asText(f.status)}</span>
                  </div>
                  <div className="text-sm text-muted mt-0.5 break-words">{asText(f.summary)}</div>
                  {Array.isArray(f.assets) && f.assets.length > 0 && (
                    <div className="text-xs text-muted font-mono mt-1 break-all">
                      {f.assets.map((a: any) => asText(a?.url || a?.host || a?.name) || String(a)).slice(0, 4).join(', ')}
                    </div>
                  )}
                </div>
                {f.ts && <span className="text-xs text-muted shrink-0">{formatDatetime(f.ts)}</span>}
              </div>
            ))}
          </div>
        )}
        {total > 50 && (
          <div className="p-3 flex items-center justify-center gap-3 border-t border-line">
            <Button variant="ghost" size="sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
              上一页
            </Button>
            <span className="text-sm text-muted tnum">第 {page} 页</span>
            <Button
              variant="ghost" size="sm"
              disabled={page * 50 >= total}
              onClick={() => setPage((p) => p + 1)}
            >
              下一页
            </Button>
          </div>
        )}
      </Card>
    </div>
  )
}

