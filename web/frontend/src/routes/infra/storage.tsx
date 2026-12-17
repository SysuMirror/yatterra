import { motion } from 'framer-motion'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { HardDrive, Plus, Trash2, Key, Eye, EyeOff, FolderOpen, Check, Copy } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import FilterBar from '@/components/layout/FilterBar'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { AiFormHelper } from '@/components/domain/AiFormHelper'
import { Card } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Dialog } from '@/components/ui/Dialog'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { CodeChip } from '@/components/ui/CodeChip'
import { FileBrowser, type FileEntry } from '@/components/domain/FileBrowser'
import { api } from '@/api/client'
import { HostStorageCapacity, CapacityNotice } from '@/components/domain/ServiceCapacity'
import { useToastStore } from '@/stores/toast'
import { useAuth } from '@/hooks/useAuth'
import { useState, useSyncExternalStore } from 'react'
import { getSiteConfig, subscribeSiteConfig, serviceEndpoint, serviceHostPort, servicePort, type SiteConfig } from '@/lib/site'
import { ResponsiveContainer, BarChart, Bar, XAxis, YAxis, Tooltip, CartesianGrid } from 'recharts'
import { MetricCard } from '@/components/domain/MetricCard'
import { useThemeStore } from '@/stores/theme'
import { chartTooltip, axisTick, gridStroke, seriesColor } from '@/lib/chartColors'
import { formatBytes } from '@/lib/format'

function MaskedSecret({ value }: { value: string }) {
  const [revealed, setRevealed] = useState(false)
  const tail = value.length > 4 ? value.slice(-4) : value
  const display = revealed ? value : `****${tail}`
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    await navigator.clipboard.writeText(value)
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  return (
    <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-md bg-surface-2 border-line font-mono text-xs text-ink-2 max-w-full">
      <code className="select-all break-all min-w-0">{display}</code>
      <button
        onClick={handleCopy}
        className="w-8 h-8 rounded flex items-center justify-center text-muted hover:text-ink hover:bg-surface-2 active:bg-surface-2 transition-colors"
        title="复制"
      >
        {copied ? <Check size={13} className="text-ok" /> : <Copy size={13} />}
      </button>
      <button
        onClick={() => setRevealed(!revealed)}
        className="w-8 h-8 rounded flex items-center justify-center text-muted hover:text-ink hover:bg-surface-2 active:bg-surface-2 transition-colors"
        title={revealed ? '隐藏' : '显示'}
      >
        {revealed ? <EyeOff size={12} /> : <Eye size={12} />}
      </button>
    </div>
  )
}

function formatDate(ts: number) {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

const permLabel: Record<string, string> = { readwrite: '读写', readonly: '只读', writeonly: '只写' }
const permVariant: Record<string, 'ok' | 'accent' | 'muted'> = { readwrite: 'ok', readonly: 'accent', writeonly: 'muted' }

function minioClusterEndpoint(config: SiteConfig): string {
  return serviceEndpoint('minio', { port: servicePort('minio', 9000, config), scheme: 'http', config })
}

function buildPythonExample(config: SiteConfig): string {
  const endpoint = serviceHostPort('minio', servicePort('minio', 9000, config), config)
  return `from minio import Minio
client = Minio(
    "${endpoint}",
    access_key="管理员发的 AK",
    secret_key="管理员发的 SK",
    secure=False,
)
client.fput_object("授权的桶", "ckpt.bin", "/shared/weights/model.bin")`
}

function toEntries(d: any): FileEntry[] {
  const dirs = (d?.dirs ?? []).map((n: string) => ({ name: n, type: 'dir' as const }))
  const files = (d?.files ?? []).map((f: any) => ({
    name: f.name, type: 'file' as const, size: f.size, modified: f.modified,
  }))
  return [...dirs, ...files]
}

/** Browse a bucket's objects, expanding prefixes lazily. */
function BucketBrowser({ bucket, onClose }: { bucket: string; onClose: () => void }) {
  const q = encodeURIComponent(bucket)
  const { data, isLoading, error } = useQuery<any>({
    queryKey: ['infra-storage-objects', bucket],
    queryFn: () => api.get(`/infra/storage/buckets/${q}/objects`),
  })

  const listPrefix = async (path: string): Promise<FileEntry[]> => {
    const p = path.replace(/^\/+/, '')
    const prefix = p ? `${p}/` : ''
    const d: any = await api.get(`/infra/storage/buckets/${q}/objects?prefix=${encodeURIComponent(prefix)}`)
    return toEntries(d)
  }

  const objectUrl = (path: string, download: boolean) => {
    const key = path.replace(/^\/+/, '')
    return `/api/infra/storage/buckets/${q}/object?key=${encodeURIComponent(key)}${download ? '&download=1' : ''}`
  }

  const entries = toEntries(data)

  return (
    <Dialog open onClose={onClose} title={`浏览：${bucket}`} description="点击目录展开，点击文件预览，⤓ 下载" width="max-w-2xl">
      {isLoading ? (
        <p className="text-sm text-muted py-8 text-center">加载中…</p>
      ) : error ? (
        <p className="text-sm text-bad py-8 text-center">{(error as any)?.message || '加载失败'}</p>
      ) : entries.length === 0 ? (
        <p className="text-sm text-muted py-8 text-center">（空桶）</p>
      ) : (
        <FileBrowser
          entries={entries}
          onExpand={listPrefix}
          onOpen={(path) => window.open(objectUrl(path, false), '_blank', 'noopener')}
          onDownload={(path) => window.open(objectUrl(path, true), '_blank', 'noopener')}
        />
      )}
    </Dialog>
  )
}

/** 存储概览: 指标卡 + 各桶容量条形图。数据来自 /infra/storage/stats(60s 缓存)。 */
function StorageOverview({ keysCount }: { keysCount: number }) {
  const dark = useThemeStore((s) => s.resolved === 'dark')
  const { data: stats } = useQuery<any>({
    queryKey: ['infra-storage-stats'],
    queryFn: () => api.get('/infra/storage/stats').catch(() => null),
    staleTime: 60_000,
  })
  const buckets: { name: string; objects: number; bytes: number }[] = stats?.buckets ?? []
  const totalObjects = buckets.reduce((s, b) => s + b.objects, 0)
  const totalBytes = buckets.reduce((s, b) => s + b.bytes, 0)
  // 条形图最多展示 8 个桶,其余折叠为「其他」
  const MAX_BARS = 8
  const chartData = buckets.slice(0, MAX_BARS).map((b) => ({ label: b.name, bytes: b.bytes }))
  const rest = buckets.slice(MAX_BARS)
  if (rest.length) {
    chartData.push({ label: `其他 ${rest.length} 桶`, bytes: rest.reduce((s, b) => s + b.bytes, 0) })
  }

  return (
    <div className="space-y-4">
      <div data-onboarding-target="storage-overview" className="grid grid-cols-2 sm:grid-cols-4 gap-4">
        <MetricCard icon={<FolderOpen size={15} className="text-muted" />} label="存储桶" value={buckets.length} suffix="个" />
        <MetricCard icon={<HardDrive size={15} className="text-muted" />} label="总大小" value={formatBytes(totalBytes)} />
        <MetricCard icon={<FolderOpen size={15} className="text-muted" />} label="对象总数" value={totalObjects} suffix="个" />
        <MetricCard icon={<Key size={15} className="text-muted" />} label="访问密钥" value={keysCount} suffix="个" />
      </div>
      {chartData.length > 0 && (
        <div className="glass-card p-4">
          <div className="flex items-center justify-between mb-3">
            <p className="text-sm font-medium">各桶容量分布</p>
            <span className="text-xs text-muted">共 {buckets.length} 个桶 · 写操作即时刷新 · 60s 兜底</span>
          </div>
          <div className="h-[220px]">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chartData} margin={{ top: 4, right: 12, bottom: 0, left: 0 }}>
                <CartesianGrid stroke={gridStroke(dark)} vertical={false} />
                <XAxis dataKey="label" tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} minTickGap={12} />
                <YAxis tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} width={64}
                  tickFormatter={(v: any) => formatBytes(Number(v), 0)} />
                <Tooltip {...chartTooltip(dark)} formatter={(v: any) => [formatBytes(Number(v)), '大小']} />
                <Bar dataKey="bytes" name="大小" fill={seriesColor(dark, 0)} radius={[3, 3, 0, 0]} isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}
    </div>
  )
}

export default function InfraStorage() {
  const toast = useToastStore((s) => s.add)
  const { hasPerm } = useAuth()
  const canManage = hasPerm('infra.storage')
  const qc = useQueryClient()
  const [createOpen, setCreateOpen] = useState(false)
  const [bucketName, setBucketName] = useState('')
  const [keyFormOpen, setKeyFormOpen] = useState(false)
  const [keyLabel, setKeyLabel] = useState('')
  const [keyBucket, setKeyBucket] = useState('')
  const [keyPerm, setKeyPerm] = useState('readwrite')
  const [endpointCopied, setEndpointCopied] = useState(false)
  const [browseBucket, setBrowseBucket] = useState<string | null>(null)
  const [deleteBucketTarget, setDeleteBucketTarget] = useState<string | null>(null)
  const [deleteKeyTarget, setDeleteKeyTarget] = useState<any | null>(null)
  const [bucketQuery, setBucketQuery] = useState('')
  const site = useSyncExternalStore(subscribeSiteConfig, getSiteConfig, getSiteConfig)
  const clusterEndpoint = minioClusterEndpoint(site)
  const pythonExample = buildPythonExample(site)

  const { data, isLoading } = useQuery<any>({
    queryKey: ['infra-storage'],
    queryFn: () => api.get('/infra/storage'),
  })

  const ensureMut = useMutation({
    mutationFn: () => api.post('/infra/storage/ensure'),
    onSuccess: () => { toast({ type: 'success', message: '存储服务已初始化' }); qc.invalidateQueries({ queryKey: ['infra-storage'] }); qc.invalidateQueries({ queryKey: ['infra-storage-stats'] }) },
    onError: (err: any) => { toast({ type: 'error', message: err?.message || '初始化存储失败' }) },
  })

  const createBucketMut = useMutation({
    mutationFn: (name: string) => api.post('/infra/storage/buckets', { name }),
    onSuccess: () => { toast({ type: 'success', message: '桶已创建' }); setCreateOpen(false); qc.invalidateQueries({ queryKey: ['infra-storage'] }); qc.invalidateQueries({ queryKey: ['infra-storage-stats'] }) },
    onError: (err: any) => { toast({ type: 'error', message: err?.message || '创建桶失败' }) },
  })

  const createKeyMut = useMutation({
    mutationFn: (params: { label: string; bucket: string; perm: string }) => api.post('/infra/storage/keys', params),
    onSuccess: () => { toast({ type: 'success', message: '密钥已创建' }); setKeyFormOpen(false); setKeyLabel(''); setKeyBucket(''); setKeyPerm('readwrite'); qc.invalidateQueries({ queryKey: ['infra-storage'] }); qc.invalidateQueries({ queryKey: ['infra-storage-stats'] }) },
    onError: (err: any) => { toast({ type: 'error', message: err?.message || '创建密钥失败' }) },
  })

  const deleteBucketMut = useMutation({
    mutationFn: (name: string) => api.del(`/infra/storage/buckets/${name}`),
    onSuccess: () => { toast({ type: 'success', message: '桶已删除' }); setDeleteBucketTarget(null); qc.invalidateQueries({ queryKey: ['infra-storage'] }); qc.invalidateQueries({ queryKey: ['infra-storage-stats'] }) },
    onError: (err: any) => { toast({ type: 'error', message: err?.message || '删除桶失败' }) },
  })

  const deleteKeyMut = useMutation({
    mutationFn: (id: string) => api.del(`/infra/storage/keys/${id}`),
    onSuccess: () => { toast({ type: 'success', message: '密钥已删除' }); setDeleteKeyTarget(null); qc.invalidateQueries({ queryKey: ['infra-storage'] }); qc.invalidateQueries({ queryKey: ['infra-storage-stats'] }) },
    onError: (err: any) => { toast({ type: 'error', message: err?.message || '删除密钥失败' }) },
  })

  const buckets = data?.buckets ?? []
  const bucketQueryNorm = bucketQuery.trim().toLowerCase()
  const visibleBuckets = buckets.filter((b: any) => {
    const name = (typeof b === 'string' ? b : String(b?.name ?? '')).toLowerCase()
    return !bucketQueryNorm || name.includes(bucketQueryNorm)
  })
  const bucketOptions = buckets.map((b: any) => {
    const name = typeof b === 'string' ? b : b.name
    return { value: name, label: name }
  })

  const handleCopyEndpoint = async () => {
    await navigator.clipboard.writeText(clusterEndpoint)
    setEndpointCopied(true)
    setTimeout(() => setEndpointCopied(false), 2000)
  }

  return (
    <>
      <PageShell
        archetype="list"
        header={
          <PageHeader title="对象存储" description="MinIO 存储桶与访问密钥管理" doc={{ section: 'infra', item: 1, label: '对象存储文档' }}>
            <PageAiAssistant page="storage" context={buckets.length > 0 ? `存储桶: ${buckets.length} 个\n${buckets.map((b: any) => `  ${b.name ?? b} (${b.creation_date ?? b.created ?? '?'})`).join('\n')}` : '暂无存储桶'} />
            <div className="flex gap-2">
              {canManage && <>
                <Button data-onboarding-target="storage-ensure" variant="secondary" size="sm" onClick={() => ensureMut.mutate()}>初始化</Button>
                <Button data-onboarding-target="storage-create" size="sm" onClick={() => setCreateOpen(true)}><Plus size={14} /> 创建桶</Button>
              </>}
            </div>
          </PageHeader>
        }
        main={
          <>

      <section>
        <SectionHeader title="宿主存储容量" meta="每 30 秒刷新" />
        <CapacityNotice />
        <HostStorageCapacity />
      </section>

      {/* AI Insight */}
      {!isLoading && data && (
        <div data-onboarding-target="storage-insight">
        <AiInsightPanel
          page="storage"
          title="存储洞察"
          context={`MinIO 状态: ${data?.status?.ready ? '运行中' : data?.status?.deployed ? '启动中' : '未部署'}\n存储桶: ${buckets.length} 个 (${buckets.map((b: any) => typeof b === 'string' ? b : b.name).join(', ')})\n访问密钥: ${data?.keys?.length ?? 0} 个\n${data?.keys?.length ? '密钥详情:\n' + data.keys.slice(0, 10).map((k: any) => `  ${k.label ?? k.id}: 桶=${k.bucket ?? '?'}, 权限=${k.perm ?? 'rw'}`).join('\n') : ''}`}
        />
        </div>
      )}

      {/* Status */}
      {data?.status && (
        <div data-onboarding-target="storage-status">
          <Badge variant={data.status.ready ? 'ok' : data.status.deployed ? 'warn' : 'bad'} dot>
            MinIO {data.status.deployed ? (data.status.ready ? '运行中' : data.status.phase || '启动中') : '未部署'}
          </Badge>
        </div>
      )}

      {/* 存储概览: 桶容量/对象分布 */}
      {data?.status?.ready && <StorageOverview keysCount={(data?.keys ?? []).length} />}

      {/* In-cluster Endpoint */}
      {data?.status?.deployed && (
        <SectionHeader title="Pod 内连接端点" onboardingTarget="storage-endpoint-card">
          <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-md bg-surface-2 border-line font-mono text-xs text-ink-2 max-w-full">
            <code className="select-all break-all min-w-0">{clusterEndpoint}</code>
            <button
              data-onboarding-target="storage-endpoint"
              onClick={handleCopyEndpoint}
              data-ux="ux-storage-copy-tap"
              className="rounded flex items-center justify-center text-xs text-muted hover:text-ink hover:bg-surface-2 active:bg-surface-2 transition-colors"
              title="复制"
            >
              {endpointCopied ? <Check size={13} className="text-ok" /> : <Copy size={13} />}
            </button>
          </div>
        </SectionHeader>
      )}

      {/* Admin Credentials */}
      {data?.conf && (
        <SectionHeader title="Root 凭证" onboardingTarget="storage-root" meta={<Badge variant="muted">仅管理员</Badge>} collapsible defaultOpen={false}>
          <div className="space-y-3">
            <div className="flex items-center gap-3">
              <span className="text-xs text-muted w-16 shrink-0">Access Key</span>
              <CodeChip code={data.conf.access_key} mask />
            </div>
            <div className="flex items-center gap-3">
              <span className="text-xs text-muted w-16 shrink-0">Secret</span>
              <MaskedSecret value={data.conf.secret} />
            </div>
          </div>
        </SectionHeader>
      )}

      {/* 桶/密钥筛选行 */}
      <FilterBar stats={[{ label: '桶', value: buckets.length }, { label: '密钥', value: data?.keys?.length ?? 0 }]}>
        <input
          data-ux="ux-storage-buckets"
          value={bucketQuery}
          onChange={(e) => setBucketQuery(e.target.value)}
          placeholder="按名称筛选桶"
          aria-label="按名称筛选桶"
          className="h-8 w-full max-w-xs rounded-xs border border-line-strong bg-transparent px-2 text-xs"
        />
      </FilterBar>

      {/* Buckets */}
      <SectionHeader title="存储桶" onboardingTarget="storage-buckets" meta={`${visibleBuckets.length}/${buckets.length}`}>
        {visibleBuckets.length ? (
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3">
            {visibleBuckets.map((b: any, i: number) => {
              const name = typeof b === 'string' ? b : b.name
              return (
                <div key={i} className="flex flex-col gap-2 p-4 rounded-md border-line bg-surface-2 hover:bg-surface-2 transition-colors">
                  <div className="flex items-center gap-2">
                    <HardDrive size={14} className="text-muted shrink-0" />
                    <span className="font-medium text-sm truncate" title={name}>{name}</span>
                  </div>
                  <div className="flex gap-1 self-start">
                    <Button data-onboarding-target="storage-browse" variant="ghost" size="sm" onClick={() => setBrowseBucket(name)}>
                      <FolderOpen size={12} /> 浏览
                    </Button>
                    {canManage && <Button variant="ghost" size="sm" aria-label="删除桶" onClick={() => setDeleteBucketTarget(name)}>
                      <Trash2 size={12} />
                    </Button>}
                  </div>
                </div>
              )
            })}
          </div>
        ) : (
          <p className="text-sm text-muted">{buckets.length ? '没有匹配的桶' : '暂无桶'}</p>
        )}
      </SectionHeader>

      {/* Access Keys */}
      <SectionHeader title="访问密钥" onboardingTarget="storage-keys" meta={`${data?.keys?.length ?? 0} 个`}
        actions={canManage && <Button data-onboarding-target="storage-key" size="sm" onClick={() => { setKeyFormOpen(true); if (bucketOptions.length && !keyBucket) setKeyBucket(bucketOptions[0].value) }}>
          <Plus size={14} /> 发密钥
        </Button>}>

        {/* Key creation form */}
        {keyFormOpen && (
          <div className="p-4 rounded-md border-line bg-surface-2 mb-4 space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <Input label="标签" value={keyLabel} onChange={(e) => setKeyLabel(e.target.value)} placeholder="如 group-A" />
                <div className="mt-1"><AiFormHelper type="general" partial={keyLabel} context="存储访问密钥标签" onApply={setKeyLabel} /></div>
              </div>
              <Select
                label="桶"
                value={keyBucket}
                onChange={setKeyBucket}
                options={bucketOptions}
                placeholder="选择桶..."
              />
              <Select
                label="权限"
                value={keyPerm}
                onChange={setKeyPerm}
                options={[
                  { value: 'readwrite', label: '读写' },
                  { value: 'readonly', label: '只读' },
                  { value: 'writeonly', label: '只写' },
                ]}
              />
            </div>
            <div className="flex gap-2">
              <Button
                onClick={() => createKeyMut.mutate({ label: keyLabel, bucket: keyBucket, perm: keyPerm })}
                disabled={!keyLabel.trim() || !keyBucket}
              >
                发密钥
              </Button>
              <Button variant="secondary" onClick={() => setKeyFormOpen(false)}>取消</Button>
            </div>
          </div>
        )}

        {data?.keys?.length ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            {data.keys.map((k: any, i: number) => (
              <div key={i} className="p-4 rounded-md border-line bg-surface-2">
                <div className="flex items-center gap-2 mb-3 flex-wrap">
                  <span className="text-sm font-semibold">{k.label || `key-${i}`}</span>
                  {k.bucket && (
                    <Badge variant="muted">🪣 {k.bucket}</Badge>
                  )}
                  <Badge variant={permVariant[k.perm] || 'muted'}>{permLabel[k.perm] || k.perm || '读写'}</Badge>
                  <div className="flex-1" />
                  {canManage && <Button variant="ghost" size="sm" aria-label="删除密钥" onClick={() => setDeleteKeyTarget(k)}>
                    <Trash2 size={14} />
                  </Button>}
                </div>
                <div className="space-y-2">
                  <div className="flex items-center gap-3">
                    <span className="text-xs text-muted w-[78px] shrink-0">Access Key</span>
                    <CodeChip code={k.access_key || k.name || `key-${i}`} />
                  </div>
                  {canManage && <div className="flex items-center gap-3">
                    <span className="text-xs text-muted w-[78px] shrink-0">Secret</span>
                    <MaskedSecret value={k.secret || ''} />
                  </div>}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-sm text-muted">暂无访问密钥，先建桶再发</p>
        )}
      </SectionHeader>

      {/* Python connection example */}
      {data?.status?.deployed && (
        <SectionHeader title="Python 连接示例" onboardingTarget="storage-example" collapsible defaultOpen={false}>
          <pre className="p-3 rounded-md bg-[#3a3329] text-[#d9d2c8] text-xs whitespace-pre-wrap break-words font-mono leading-relaxed">
            <code>{pythonExample}</code>
          </pre>
        </SectionHeader>
      )}
          </>
        }
      />

      {/* Delete bucket confirm */}
      <ConfirmDialog
        open={!!deleteBucketTarget}
        onClose={() => setDeleteBucketTarget(null)}
        onConfirm={() => deleteBucketTarget && deleteBucketMut.mutate(deleteBucketTarget)}
        loading={deleteBucketMut.isPending}
        title={`删除桶 ${deleteBucketTarget ?? ''}`}
        description="桶内数据将全部丢失，该操作不可撤销。"
      />

      {/* Delete key confirm */}
      <ConfirmDialog
        open={!!deleteKeyTarget}
        onClose={() => setDeleteKeyTarget(null)}
        onConfirm={() => deleteKeyTarget && deleteKeyMut.mutate(deleteKeyTarget.id)}
        loading={deleteKeyMut.isPending}
        title="删除访问密钥"
        description={`确定删除密钥 ${deleteKeyTarget?.label || String(deleteKeyTarget?.id ?? '')}？使用该密钥的应用将立即失去访问权限。`}
      />

      {/* Bucket Browser */}
      {browseBucket && (
        <BucketBrowser bucket={browseBucket} onClose={() => setBrowseBucket(null)} />
      )}

      {/* Create Bucket Dialog */}
      <Dialog open={createOpen} onClose={() => setCreateOpen(false)} title="创建存储桶">
        <div className="space-y-4">
          <div>
            <Input label="桶名称" value={bucketName} onChange={(e) => setBucketName(e.target.value)} placeholder="my-bucket" />
            <div className="mt-1"><AiFormHelper type="general" partial={bucketName} context="S3 存储桶名称，需符合 DNS 命名规范（小写字母、数字、连字符）" onApply={setBucketName} /></div>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={() => setCreateOpen(false)}>取消</Button>
            <Button onClick={() => createBucketMut.mutate(bucketName)} disabled={!bucketName.trim()}>创建</Button>
          </div>
        </div>
      </Dialog>
    </>
  )
}
