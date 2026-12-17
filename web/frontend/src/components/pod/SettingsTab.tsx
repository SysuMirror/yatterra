import { useCallback, useEffect, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Plus, Trash2, Save } from 'lucide-react'
import { Card } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { AiFormHelper } from '@/components/domain/AiFormHelper'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { useNavigate } from 'react-router'
import { RenameProgressDialog } from '@/components/pod/RenameProgressDialog'
import { PodOpProgressDialog } from '@/components/pod/PodOpProgressDialog'
import { sizeUnit } from '@/lib/format'

function plainQty(value: unknown, fallback: string) {
  const match = String(value ?? fallback).match(/[\d.]+/)
  return match ? match[0] : fallback
}

export function SettingsTab({ podName, pod, canManage }: { podName: string; pod: any; canManage: boolean }) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [cpu, setCpu] = useState(plainQty(pod?.cpu, '2'))
  const [mem, setMem] = useState(plainQty(pod?.mem, '4'))
  const [storage, setStorage] = useState(plainQty(pod?.storage, '10'))
  const [resizing, setResizing] = useState(false)
  // 删除走后台任务+进度弹窗（逐节点删磁盘可能要几分钟）
  const [deleteJob, setDeleteJob] = useState<string | null>(null)

  useEffect(() => {
    setCpu(plainQty(pod?.cpu, '2'))
    setMem(plainQty(pod?.mem, '4'))
    setStorage(plainQty(pod?.storage, '10'))
  }, [podName, pod?.cpu, pod?.mem, pod?.storage])

  const resize = async () => {
    setResizing(true)
    try {
      const data: any = await api.post(`/pods/${podName}/resize`, { cpu: +cpu, mem: +mem, storage: +storage }, { timeoutMs: 180_000 })
      toast({ type: data?.restarted ? 'info' : 'success', message: data?.message || '资源配置已更新' })
      qc.invalidateQueries({ queryKey: ['pod', podName] })
      qc.invalidateQueries({ queryKey: ['pod-placement', podName] })
    } catch (e: any) {
      toast({ type: 'error', message: e?.message || '调整失败' })
    } finally {
      setResizing(false)
    }
  }

  return (
    <div className="space-y-6">
      {/* Resources */}
      <Card padding="lg">
        <h3 data-onboarding-target="pod-resources" className="text-title font-semibold mb-4">资源配置</h3>
        {canManage ? (
          <>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 max-w-xl">
              <Input label="CPU (核)" type="number" value={cpu} onChange={(e) => setCpu(e.target.value)} />
              <Input label="内存 (GB)" type="number" value={mem} onChange={(e) => setMem(e.target.value)} />
              <Input label="存储 (GB)" type="number" value={storage} onChange={(e) => setStorage(e.target.value)} />
            </div>
            <div className="mt-2"><AiFormHelper type="pod" partial={`${cpu}核/${mem}GB/${storage}GB`} context="Pod 资源配置调整，根据工作负载推荐合适的 CPU/内存/存储" onApply={(v) => { const m = v.match(/(\d+)\s*核?\s*\/\s*(\d+)\s*GB?\s*\/\s*(\d+)/); if (m) { setCpu(m[1] ?? ''); setMem(m[2] ?? ''); setStorage(m[3] ?? '') } }} /></div>
          </>
        ) : (
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 text-sm">
            <div><span className="text-muted">CPU</span><p className="font-medium mt-0.5">{pod?.cpu} 核</p></div>
            <div><span className="text-muted">内存</span><p className="font-medium mt-0.5">{sizeUnit(pod?.mem)?.n ?? pod?.mem} {sizeUnit(pod?.mem)?.unit}</p></div>
            <div><span className="text-muted">GPU</span><p className="font-medium mt-0.5">{pod?.gpus?.length ?? pod?.gpus ?? 0}</p></div>
            <div><span className="text-muted">存储</span><p className="font-medium mt-0.5">{sizeUnit(pod?.storage)?.n ?? pod?.storage} {sizeUnit(pod?.storage)?.unit}</p></div>
          </div>
        )}
        {canManage && (
          <div className="mt-4">
            <Button size="sm" onClick={resize} loading={resizing}><Save size={13} /> 应用配置</Button>
          </div>
        )}
        <ul className="mt-4 space-y-1 text-xs text-muted max-w-xl">
          <li>CPU、内存改的是上限。保存后 Pod 会重启，里面的进程会断；supervisor 管的部署会自己拉起来。</li>
          <li>存储只加大容器里的 /data，在线扩容，不重启。不能缩小。/home/cloud 不受这个数字限制，大文件请放 /data 或 MinIO。</li>
          <li>GPU 创建之后不能在这里改。活动账号超过上限时，平台会把数字夹到上限并在结果里说明。</li>
        </ul>
      </Card>

      <PlacementCard podName={podName} pod={pod} canManage={canManage} />

      {/* Activity tag (按标签批量发额度) */}
      <TagCard podName={podName} pod={pod} canManage={canManage} />

      {/* Env vars */}
      <EnvCard podName={podName} initialEnv={pod?.env} canManage={canManage} />

      {/* Internal (cluster-only) service ports */}
      <InternalPortsCard
        podName={podName}
        initialPorts={pod?.internal_ports}
        internalHost={pod?.internal_host}
        canManage={canManage}
      />

      <NameCard podName={podName} canManage={canManage} />

      {/* Move the group onto another node. Public ports stay on the index. */}
      <MigrateCard podName={podName} pod={pod} canManage={canManage} />

      {/* Danger zone */}
      <Card padding="lg">
        <h3 className="text-title font-semibold text-bad mb-3">危险操作</h3>
        <div className="flex items-center gap-3 flex-wrap">
          <Button variant="danger" size="sm" onClick={async () => {
            try {
              const d: any = await api.post(`/pods/${podName}/reset-pw`)
              toast({ type: 'success', message: `新密码: ${d.password}` })
            } catch (e: any) {
              toast({ type: 'error', message: e?.message || '重置密码失败' })
            }
          }}>重置密码</Button>
          {canManage && (
            <Button variant="danger" size="sm" onClick={async () => {
              if (!confirm('确定删除此 Pod？环境内数据将丢失。')) return
              try {
                const d = await api.post<{ job_id?: string }>(`/pods/${podName}/delete`)
                setDeleteJob(d?.job_id ?? null)
              } catch (e: any) {
                toast({ type: 'error', message: e?.message || '删除 Pod 失败' })
              }
            }}>删除 Pod</Button>
          )}
        </div>
      </Card>

      <PodOpProgressDialog
        kind="delete"
        open={!!deleteJob}
        onClose={() => { setDeleteJob(null); qc.invalidateQueries({ queryKey: ['pods'] }) }}
        jobId={deleteJob}
        podName={podName}
        onDone={() => {
          toast({ type: 'success', message: '已删除' })
          qc.invalidateQueries({ queryKey: ['pods'] })
          navigate('/pods')
        }}
      />
    </div>
  )
}

function PlacementCard({ podName, pod, canManage }: { podName: string; pod: any; canManage: boolean }) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const { data, isLoading, isError, error } = useQuery<any>({
    queryKey: ['pod-placement', podName],
    queryFn: () => api.get(`/pods/${podName}/placement`, { timeoutMs: 60_000 }),
    refetchInterval: 60_000,
    refetchOnWindowFocus: false,
  })
  const repair = useMutation({
    mutationFn: () => api.post(`/pods/${podName}/placement-repair`, {}, { timeoutMs: 180_000 }),
    onSuccess: (d: any) => {
      const actions = d?.actions || []
      toast({
        type: 'success',
        message: actions.length ? actions.map((a: any) => a.message).join('；') : '没有需要自动修复的项',
      })
      qc.invalidateQueries({ queryKey: ['pod-placement', podName] })
    },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '修复失败' }),
  })
  const align = useMutation({
    mutationFn: () => api.post(`/pods/${podName}/placement-align`, {}, { timeoutMs: 60_000 }),
    onSuccess: (d: any) => {
      toast({ type: 'info', message: d?.message || '正在重启以对齐 CPU / 内存' })
      qc.invalidateQueries({ queryKey: ['pod', podName] })
      qc.invalidateQueries({ queryKey: ['pod-placement', podName] })
    },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '对齐失败' }),
  })
  const findings = data?.findings || []
  const warns = findings.filter((f: any) => f.level === 'warn')
  const canAuto = findings.some((f: any) => f.auto)
  const limitsDrift = findings.some((f: any) => f.code === 'limits_drift')

  return (
    <Card padding="lg">
      <div className="mb-3">
        <h3 className="text-title font-semibold">节点和磁盘</h3>
        <p className="mt-1 text-xs text-muted">
          后台大约每 10 分钟查一次。/data 偏小、镜像没挂上、换节点后源目录没删掉，这些会自动修，不重启。
          不会自动换机器，也不会擅自重启来改 CPU。页面上的 AI 洞察读的是同一次检查结果。
        </p>
      </div>
      {isLoading && <p className="text-xs text-muted">正在读节点上的 /data…</p>}
      {isError && <p className="text-xs text-bad">{(error as any)?.message || '检查失败'}</p>}
      {data && (
        <div className="text-sm space-y-2">
          <p>
            调度节点{' '}
            <span className="font-mono">{data.node_effective || data.node}</span>
            {pod?.pinned ? '（已钉住）' : '（自动调度）'}
            {pod?.node_actual && ` · 实际运行: ${pod.node_actual}`}
            {data.operation ? ` · 正在${data.operation}` : ''}
            {data.healthy ? ' · 和记录一致' : ''}
          </p>
          {warns.length === 0 && findings.filter((f: any) => f.level !== 'warn').map((f: any) => (
            <p key={f.code} className="text-xs text-muted">{f.message}</p>
          ))}
          {warns.map((f: any) => (
            <p key={f.code} className="text-xs text-ink-2">{f.message}</p>
          ))}
        </div>
      )}
      {canManage && (
        <div className="mt-4 flex items-center gap-2 flex-wrap">
          <Button size="sm" variant="secondary" loading={repair.isPending} disabled={!canAuto || !!data?.operation} onClick={() => repair.mutate()}>
            立即修复安全项
          </Button>
          {limitsDrift && (
            <Button size="sm" variant="secondary" loading={align.isPending} disabled={!!data?.operation}
              onClick={() => {
                if (!confirm('对齐 CPU / 内存会重启这个 Pod，里面的进程会断。确定继续？')) return
                align.mutate()
              }}>
              重启并对齐 CPU / 内存
            </Button>
          )}
        </div>
      )}
    </Card>
  )
}


function TagCard({ podName, pod, canManage }: { podName: string; pod: any; canManage: boolean }) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const [tag, setTag] = useState(pod?.tag ?? '')

  useEffect(() => { setTag(pod?.tag ?? '') }, [podName, pod?.tag])

  const save = useMutation({
    mutationFn: (value: string) => api.post<{ ok: boolean; tag: string | null }>(`/pods/${podName}/tag`, { tag: value }),
    onSuccess: (d: any) => {
      toast({ type: 'success', message: d?.tag ? `标签已设为「${d.tag}」` : '标签已清空' })
      qc.invalidateQueries({ queryKey: ['pod', podName] })
      qc.invalidateQueries({ queryKey: ['pods'] })
    },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '保存失败' }),
  })

  return (
    <Card padding="lg">
      <div className="mb-4">
        <h3 className="text-title font-semibold">活动标签</h3>
        <p className="mt-1 text-xs text-muted">
          给 Pod 打标签（如「活动X」），管理员可按标签一键给这一批 Pod 发放额度。纯元数据，不影响运行。
        </p>
      </div>
      {canManage ? (
        <div className="flex items-center gap-2 flex-wrap">
          <Input placeholder="活动X" value={tag} maxLength={64} onChange={(e) => setTag(e.target.value)} className="w-56" />
          <Button size="sm" loading={save.isPending} onClick={() => save.mutate(tag.trim())}>
            <Save size={13} /> 保存
          </Button>
          {pod?.tag && (
            <Button variant="secondary" size="sm" disabled={save.isPending}
                    onClick={() => { setTag(''); save.mutate('') }}>清空</Button>
          )}
        </div>
      ) : (
        <p className="text-sm">{pod?.tag ? <span className="font-medium">{pod.tag}</span> : <span className="text-muted">未设置</span>}</p>
      )}
    </Card>
  )
}


function InternalPortsCard({ podName, initialPorts, internalHost, canManage }: {
  podName: string
  initialPorts: number[] | undefined
  internalHost: string | undefined
  canManage: boolean
}) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const { data } = useQuery<{ ports: number[] }>({
    queryKey: ['pod-internal-ports', podName],
    queryFn: () => api.get(`/pods/${podName}/internal-ports`),
    initialData: initialPorts ? { ports: initialPorts } : undefined,
  })
  const ports = data?.ports ?? []
  const [draft, setDraft] = useState('')

  const save = useMutation({
    mutationFn: (next: number[]) =>
      api.post<{ ports: number[] }>(`/pods/${podName}/internal-ports`, { ports: next }),
    onSuccess: () => {
      toast({ type: 'success', message: '已更新；Service 立即生效，Pod 内 INTERNAL_PORTS 变量重启后刷新' })
      qc.invalidateQueries({ queryKey: ['pod-internal-ports', podName] })
      qc.invalidateQueries({ queryKey: ['pod', podName] })
    },
    onError: (e: any) => toast({ type: 'error', message: e?.message }),
  })

  const addPort = () => {
    const v = draft.trim()
    if (!v) return
    const n = Number(v)
    if (!Number.isInteger(n) || n < 1 || n > 65535) {
      toast({ type: 'error', message: '端口需为 1-65535 的整数' })
      return
    }
    if (ports.includes(n)) { setDraft(''); return }
    save.mutate([...ports, n])
    setDraft('')
  }

  return (
    <Card padding="lg">
      <div className="mb-4">
        <h3 className="text-title font-semibold">内网端口</h3>
        <p className="mt-1 text-xs text-muted">
          只对 k3s 集群内的 Pod 开放（Service 上不分配 NodePort，公网访问不到）。
          集群内用 <span className="font-mono">{internalHost || `group-${podName}-internal.clouds.svc.cluster.local`}</span> 加端口访问。
          列表自动从小到大排序；修改只重写 Service，不会重启 Pod。
        </p>
      </div>
      <div className="space-y-1.5 font-mono text-xs">
        {ports.map((p) => (
          <div key={p} className="flex items-center gap-2 py-1 group">
            <span className="text-ink">{p}</span>
            <span className="text-muted flex-1 break-all">
              {internalHost || `group-${podName}-internal.clouds.svc.cluster.local`}:{p}
            </span>
            {canManage && (
              <button
                aria-label={`删除端口 ${p}`}
                data-ux="ux-settings-touch" className="show-on-fine-hover p-1 rounded-xs text-muted hover:text-bad hover:bg-bad-bg transition-all flex-shrink-0"
                onClick={() => save.mutate(ports.filter((x) => x !== p))}
              >
                <Trash2 size={12} />
              </button>
            )}
          </div>
        ))}
        {!ports.length && <p className="text-muted text-sm font-sans">暂无内网端口</p>}
      </div>
      {canManage && (
        <div className="flex items-center gap-2 mt-4 flex-wrap">
          <Input
            placeholder="端口，如 8000"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') addPort() }}
            className="w-36 font-mono"
          />
          <Button variant="secondary" size="sm" disabled={!draft.trim()} loading={save.isPending} onClick={addPort}>
            <Plus size={13} /> 添加
          </Button>
        </div>
      )}
    </Card>
  )
}


function NameCard({ podName, canManage }: { podName: string; canManage: boolean }) {
  const toast = useToastStore((s) => s.add)
  const navigate = useNavigate()
  const qc = useQueryClient()
  const [draft, setDraft] = useState(podName)
  const [jobId, setJobId] = useState<string | null>(null)
  const [showProgress, setShowProgress] = useState(false)

  useEffect(() => { setDraft(podName) }, [podName])

  // The rename runs as a background job; the dialog follows its SSE stream.
  const rename = useMutation({
    mutationFn: () => api.post<{ job_id: string; name: string }>(`/pods/${podName}/rename`, { name: draft.trim() }),
    onSuccess: (d: any) => {
      setJobId(d?.job_id ?? null)
      setShowProgress(true)
    },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '改名失败' }),
  })

  const onRename = () => {
    const next = draft.trim()
    if (!next || next === podName) return
    if (!confirm(`确定把 ${podName} 改名为 ${next}？\n\n公网端口不变。页面地址会变成 /pods/${next}。`)) return
    rename.mutate()
  }

  const onDone = useCallback((next: string) => {
    toast({ type: 'success', message: `已改名为 ${next}，公网端口不变` })
    setShowProgress(false)
    qc.invalidateQueries({ queryKey: ['pods'] })
    qc.invalidateQueries({ queryKey: ['pod', next] })
    navigate(`/pods/${next}?tab=settings`)
  }, [navigate, qc, toast])

  return (
    <Card padding="lg">
      <div className="mb-4">
        <h3 data-onboarding-target="pod-name" className="text-title font-semibold">名称</h3>
        <p className="mt-1 text-xs text-muted">
          名字是地址的一部分。改名会换掉 Deployment 和目录名，ssh / web 公网端口保持原编号。
        </p>
      </div>
      {canManage ? (
        <div className="flex items-center gap-2 flex-wrap max-w-md">
          <Input value={draft} onChange={(e) => setDraft(e.target.value)} className="font-mono" />
          <Button size="sm" disabled={!draft.trim() || draft.trim() === podName || rename.isPending} loading={rename.isPending} onClick={onRename}>
            改名
          </Button>
        </div>
      ) : (
        <p className="font-mono text-sm">{podName}</p>
      )}
      <RenameProgressDialog
        open={showProgress}
        onClose={() => setShowProgress(false)}
        jobId={jobId}
        podName={podName}
        onDone={onDone}
      />
    </Card>
  )
}


function MigrateCard({ podName, pod, canManage }: { podName: string; pod: any; canManage: boolean }) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const current = pod?.node || 'auto'
  const isVm = pod?.type === 'windows' || pod?.type === 'android'
  const { data: nodesData } = useQuery<any>({
    queryKey: ['infra-nodes'],
    queryFn: () => api.get('/infra/nodes'),
    staleTime: 60_000,
    enabled: canManage && !isVm,
  })
  const nodeOptions: string[] = ((nodesData?.placement_options ?? ['auto']) as string[]).filter((n) => n !== 'auto')
  const nodeInfos: any[] = nodesData?.nodes ?? []
  const [target, setTarget] = useState('')
  const [excludeWeights, setExcludeWeights] = useState(true)
  const [jobId, setJobId] = useState<string | null>(null)
  const [jobNode, setJobNode] = useState('')
  const [showProgress, setShowProgress] = useState(false)
  const { data: modeData, isFetching: modeLoading } = useQuery<{ mode?: string }>({
    queryKey: ['pod-migrate-mode', podName, target],
    queryFn: () => api.get(`/pods/${podName}/migrate-mode?node=${encodeURIComponent(target)}`),
    enabled: canManage && !!target && !isVm,
  })
  const copyHome = modeData?.mode === 'copy'
  const modeKnown = !!modeData?.mode

  const migrate = useMutation({
    mutationFn: () => api.post(`/pods/${podName}/migrate`, {
      node: target,
      exclude_weights: copyHome ? excludeWeights : true,
    }),
    onSuccess: (d: any) => {
      setJobId(d?.job_id ?? null)
      setJobNode(d?.node ?? target)
      setShowProgress(true)
    },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '迁移失败' }),
  })

  const onMigrate = () => {
    if (!target || !modeKnown) return
    const how = copyHome
      ? `会先停止，再把 home 和 /data 拷到 ${target}。${excludeWeights ? '权重文件（*.pt / *.safetensors 等）不传。' : '权重文件也会传。'}`
      : `目录已经在 ${target} 上，只改调度并重新启动，不拷贝文件。`
    if (!confirm(`确定把 ${podName} 换到节点 ${target}？\n\n${how}\n公网端口不变。进度会显示在接下来的窗口里。`)) return
    migrate.mutate()
  }

  if (isVm) {
    return (
      <Card padding="lg">
        <h3 className="text-title font-semibold">换节点</h3>
        <p className="mt-1 text-xs text-muted">android / windows 的磁盘在默认节点上，不能换到别的机器。</p>
      </Card>
    )
  }
  if (nodeOptions.length === 0) return null

  return (
    <Card padding="lg">
      <div className="mb-4">
        <h3 data-onboarding-target="pod-node" className="text-title font-semibold">换节点</h3>
        <p className="mt-1 text-xs text-muted">
          当前节点: <span className="font-mono text-ink-2">{current === 'auto' ? 'auto（调度器自选）' : current}</span>。
          公网端口不变。目录还没共享时会停机，拷贝 home 和 /data，再在目标启动；拷贝失败会删掉目标上的半份并回到原节点。
          目录已经共享时只改调度。有 GPU 时，目标节点必须有这些卡。训练任务换 GPU 卡不在这里。
        </p>
      </div>
      {canManage ? (
        <>
          <div className="grid grid-cols-2 gap-2 max-w-md">
            {nodeOptions.map((n) => {
              const info = nodeInfos.find((x) => x.name === n)
              const disabled = n === current
              return (
                <button
                  key={n}
                  type="button"
                  disabled={disabled}
                  onClick={() => setTarget(n)}
                  className={
                    'px-3 py-2 rounded-md text-sm text-left border transition-all duration-100 ' +
                    (disabled
                      ? 'border-line bg-surface-2 text-muted cursor-not-allowed'
                      : target === n
                      ? 'border-accent bg-accent-light text-accent-link font-semibold'
                      : 'border-line bg-surface-2 text-ink-2 hover:bg-surface-3')
                  }
                >
                  <span className="block">{n}{disabled ? '（当前）' : ''}</span>
                  {info && (
                    <span className="block text-[11px] font-normal text-muted mt-0.5">
                      {info.arch} · {info.gpu_models?.replace(/-/g, ' ') || '无 GPU 标签'}
                    </span>
                  )}
                </button>
              )
            })}
          </div>
          {copyHome && (
            <label className="flex items-center gap-2 mt-3 text-xs text-ink-2 select-none w-fit">
              <input
                type="checkbox"
                checked={excludeWeights}
                onChange={(e) => setExcludeWeights(e.target.checked)}
                className="accent-[#0a84ff]"
              />
              排除权重文件（*.pt / *.safetensors / *.gguf 等不跨节点传输）
            </label>
          )}
          {target && modeKnown && !copyHome && (
            <p className="mt-3 text-xs text-muted">这份目录已经在 {target} 上，不会拷贝，也不会排除权重。</p>
          )}
          <div className="mt-4">
            <Button size="sm" disabled={!target || !modeKnown || migrate.isPending} loading={migrate.isPending || modeLoading} onClick={onMigrate}>
              {target ? `换到 ${target}${modeKnown ? (copyHome ? '（会拷贝 home 和 /data）' : '（目录已共享，只改调度）') : ''}` : '换到 …'}
            </Button>
          </div>
          <RenameProgressDialog
            open={showProgress}
            onClose={() => {
              setShowProgress(false)
              qc.invalidateQueries({ queryKey: ['pod', podName] })
              qc.invalidateQueries({ queryKey: ['pods'] })
              qc.invalidateQueries({ queryKey: ['pod-placement', podName] })
            }}
            jobId={jobId}
            podName={podName}
            onDone={() => {
              setShowProgress(false)
              setTarget('')
              toast({ type: 'success', message: `已换到 ${jobNode || target}，公网端口不变` })
              qc.invalidateQueries({ queryKey: ['pod', podName] })
              qc.invalidateQueries({ queryKey: ['pods'] })
            }}
            title="正在换节点"
            description={`${podName} → ${jobNode || target}（公网端口不变）`}
            streamBase="/api/pods/migrate-jobs"
            doneText="已换到"
            doneLabel="完成"
            failPrefix="换节点失败"
            runningHint="换节点在后台进行，这个窗口会显示做到哪一步"
            autoAdvance={false}
          />
        </>
      ) : (
        <p className="text-xs text-muted">仅负责人可换节点。</p>
      )}
    </Card>
  )
}


function EnvCard({ podName, initialEnv, canManage }: { podName: string; initialEnv: Record<string, string> | undefined; canManage: boolean }) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const { data } = useQuery<Record<string, string>>({
    queryKey: ['pod-env', podName],
    queryFn: () => api.get(`/pods/${podName}/env`),
    initialData: initialEnv,
  })
  const env = data ?? {}
  const [newKey, setNewKey] = useState('')
  const [newVal, setNewVal] = useState('')

  const add = useMutation({
    mutationFn: () => api.post(`/pods/${podName}/env`, { key: newKey, value: newVal }),
    onSuccess: () => { toast({ type: 'success', message: '已添加，重启后生效' }); setNewKey(''); setNewVal(''); qc.invalidateQueries({ queryKey: ['pod-env', podName] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message }),
  })
  const del = useMutation({
    mutationFn: (k: string) => api.del(`/pods/${podName}/env/${encodeURIComponent(k)}`),
    onSuccess: () => { toast({ type: 'success', message: '已删除，重启后生效' }); qc.invalidateQueries({ queryKey: ['pod-env', podName] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message }),
  })

  return (
    <Card padding="lg">
      <div className="mb-4">
        <h3 data-onboarding-target="pod-env" className="text-title font-semibold">环境变量</h3>
        <p className="mt-1 text-xs text-muted">保存后会触发 Pod 重启；重启完成后请重新运行部署，刷新 supervisor 中已持久化的环境。不要把密钥写入日志。</p>
        <a href="/docs?lesson=environment" className="mt-1 inline-flex text-xs text-accent-link hover:underline">环境变量教程</a>
      </div>
      <div className="space-y-1.5 font-mono text-xs max-h-72 overflow-y-auto overflow-x-auto">
        {Object.entries(env).map(([k, v]) => (
          <div key={k} className="flex items-center gap-2 py-1 group">
            <span className="text-ink">{k}</span>
            <span className="text-muted">=</span>
            <span className="text-ink-2 flex-1 break-all">{String(v)}</span>
            {canManage && (
              <button
                aria-label={`删除 ${k}`}
                data-ux="ux-settings-touch" className="show-on-fine-hover p-1 rounded-xs text-muted hover:text-bad hover:bg-bad-bg transition-all flex-shrink-0"
                onClick={() => del.mutate(k)}
              >
                <Trash2 size={12} />
              </button>
            )}
          </div>
        ))}
        {!Object.keys(env).length && <p className="text-muted text-sm font-sans">暂无环境变量</p>}
      </div>
      {canManage && (
        <div className="flex items-center gap-2 mt-4 flex-wrap">
          <Input placeholder="KEY" value={newKey} onChange={(e) => setNewKey(e.target.value)} className="w-36 font-mono" />
          <Input placeholder="value" value={newVal} onChange={(e) => setNewVal(e.target.value)} className="w-48 font-mono" />
          <Button variant="secondary" size="sm" disabled={!newKey.trim()} loading={add.isPending} onClick={() => add.mutate()}>
            <Plus size={13} /> 添加
          </Button>
          <div className="w-full mt-1"><AiFormHelper type="general" partial={newVal} context="环境变量 KEY=VALUE" onApply={(v) => { const idx = v.indexOf('='); if (idx > 0) { setNewKey(v.slice(0, idx).trim()); setNewVal(v.slice(idx + 1).trim()); } }} /></div>
        </div>
      )}
    </Card>
  )
}
