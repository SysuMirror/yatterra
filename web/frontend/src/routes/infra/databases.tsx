import { useState, useSyncExternalStore } from 'react'
import { motion } from 'framer-motion'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Database, Plus, Trash2, Shield, Link2, Copy, Globe, Server, Terminal } from 'lucide-react'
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
import { CodeChip } from '@/components/ui/CodeChip'
import { Disclosure } from '@/components/ui/Disclosure'
import { Dialog } from '@/components/ui/Dialog'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { api } from '@/api/client'
import { DatabaseCapacity, CapacityNotice } from '@/components/domain/ServiceCapacity'
import { useToastStore } from '@/stores/toast'
import { useAuthStore } from '@/stores/auth'
import { getSiteConfig, subscribeSiteConfig, serviceEndpoint, serviceHostPort, servicePort, relayEndpoint, type SiteConfig } from '@/lib/site'
import { ResponsiveContainer, BarChart, Bar, XAxis, YAxis, Tooltip, CartesianGrid } from 'recharts'
import { MetricCard } from '@/components/domain/MetricCard'
import { useThemeStore } from '@/stores/theme'
import { chartTooltip, axisTick, gridStroke, seriesColor } from '@/lib/chartColors'

const DEFAULT_SERVICE_PORTS: Record<string, number> = { mysql: 3306, redis: 6379, qdrant: 6333, postgres: 5432, clickhouse: 8123, kafka: 9092 }

// In-cluster endpoints (from /api/site-config; generic fallback when unavailable)
function inClusterEndpoints(config: SiteConfig) {
  return [
    { label: 'MySQL', value: serviceEndpoint('mysql', { port: servicePort('mysql', 3306, config), config }) },
    { label: 'Redis', value: serviceEndpoint('redis', { port: servicePort('redis', 6379, config), config }) },
    { label: 'Qdrant', value: serviceEndpoint('qdrant', { port: servicePort('qdrant', 6333, config), scheme: 'http', config }) },
    { label: 'Qdrant gRPC', value: serviceEndpoint('qdrant', { port: servicePort('qdrant_grpc', 6334, config), config }) },
    { label: 'PostgreSQL', value: serviceEndpoint('postgres', { port: servicePort('postgres', 5432, config), config }) },
    { label: 'ClickHouse', value: serviceEndpoint('clickhouse', { port: servicePort('clickhouse', 8123, config), scheme: 'http', config }) },
    { label: 'ClickHouse native', value: serviceEndpoint('clickhouse', { port: servicePort('clickhouse_native', 9000, config), config }) },
    { label: 'Kafka', value: serviceEndpoint('kafka', { port: servicePort('kafka', 9092, config), config }) },
  ]
}

// FRP tunnel endpoints (relay host localhost; ports come from site config)
function frpEndpoints() {
  return [
    { label: 'MySQL', value: relayEndpoint('mysql') },
    { label: 'Redis', value: relayEndpoint('redis') },
    { label: 'Qdrant', value: relayEndpoint('qdrant', { scheme: 'http' }) },
    { label: 'Qdrant gRPC', value: relayEndpoint('qdrant_grpc') },
    { label: 'PostgreSQL', value: relayEndpoint('postgres') },
    { label: 'ClickHouse', value: relayEndpoint('clickhouse_http', { scheme: 'http' }) },
    { label: 'ClickHouse native', value: relayEndpoint('clickhouse_native') },
    { label: 'Kafka', value: relayEndpoint('kafka') },
  ]
}

function buildConnExample(config: SiteConfig): string {
  const mysqlHost = serviceHostPort('mysql', null, config)
  const redisHost = serviceHostPort('redis', null, config)
  const qdrantHost = serviceHostPort('qdrant', null, config)
  const postgresHost = serviceHostPort('postgres', null, config)
  const clickhouseHost = serviceHostPort('clickhouse', null, config)
  const kafkaBootstrap = serviceEndpoint('kafka', { port: servicePort('kafka', 9092, config), config })
  return `# MySQL (pip install --break-system-packages pymysql)
import pymysql
db = pymysql.connect(host="${mysqlHost}", port=${servicePort('mysql', 3306, config)},
                     user="管理员发的用户", password="管理员发的密码",
                     database="管理员发的库")

# Redis (pip install --break-system-packages redis)
import redis
r = redis.Redis(host="${redisHost}", port=${servicePort('redis', 6379, config)},
                username="管理员发的用户", password="管理员发的密码")
r.set("前缀:mykey", "v")   # 键必须以 前缀: 开头

# Qdrant (pip install --break-system-packages qdrant-client)
from qdrant_client import QdrantClient
qc = QdrantClient(host="${qdrantHost}", port=${servicePort('qdrant', 6333, config)},
                  api_key="管理员发的key", https=False)
# 集合名以 前缀_ 开头,如 前缀_docs

# PostgreSQL (pip install --break-system-packages psycopg[binary])
import psycopg
conn = psycopg.connect(host="${postgresHost}", port=${servicePort('postgres', 5432, config)},
                        user="管理员发的用户", password="管理员发的密码",
                        dbname="管理员发的库")

# ClickHouse HTTP (pip install --break-system-packages clickhouse-connect)
import clickhouse_connect
ch = clickhouse_connect.get_client(host="${clickhouseHost}",
                                    port=${servicePort('clickhouse', 8123, config)}, username="管理员发的用户", password="管理员发的密码")
ch.query("SELECT 1")

# Kafka (pip install --break-system-packages kafka-python)
from kafka import KafkaProducer, KafkaConsumer
producer = KafkaProducer(bootstrap_servers="${kafkaBootstrap}")
producer.send("前缀_my-topic", b"hello")   # topic 名以 前缀_ 开头
producer.flush()
consumer = KafkaConsumer("前缀_my-topic", bootstrap_servers="${kafkaBootstrap}")
for msg in consumer:
    print(msg.value)`
}

function buildConnStr(svc: string, cred: any, conf: any, config: SiteConfig): string | null {
  const host = serviceHostPort(svc, servicePort(svc, DEFAULT_SERVICE_PORTS[svc] || 0, config), config)
  if (svc === 'mysql') {
    const user = cred?.username || 'root'
    const pass = svc === 'mysql' && !cred?.secret ? conf?.mysql_root_password : cred?.secret
    const db = cred?.database || ''
    return `mysql://${user}:${pass}@${host}/${db}`
  }
  if (svc === 'redis') {
    const pass = cred?.secret || conf?.redis_password
    return `redis://:${pass}@${host}`
  }
  if (svc === 'qdrant') {
    const key = cred?.secret || conf?.qdrant_api_key
    return `http://${host}?api_key=${key}`
  }
  if (svc === 'postgres') {
    const user = cred?.username || 'postgres'
    const pass = cred?.secret || conf?.postgres_password
    const db = cred?.database || ''
    return `postgresql://${user}:${pass}@${host}/${db}`
  }
  if (svc === 'clickhouse') {
    const user = cred?.username || 'clickhouse'
    const pass = cred?.secret || conf?.password
    const db = cred?.database || 'default'
    return `clickhouse://${user}:${pass}@${host}/${db}`
  }
  if (svc === 'kafka') {
    return `kafka://${host}`
  }
  return null
}

function maskStr(s: string): string {
  if (s.length <= 4) return '••••'
  return s.slice(0, 2) + '••••' + s.slice(-2)
}

function fmtDate(ts: number): string {
  return new Date(ts * 1000).toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

export default function InfraDatabases() {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const [createOpen, setCreateOpen] = useState(false)
  const [group, setGroup] = useState('')
  const [service, setService] = useState('')
  const [deleteCredTarget, setDeleteCredTarget] = useState<any | null>(null)
  const [dbQuery, setDbQuery] = useState('')
  const site = useSyncExternalStore(subscribeSiteConfig, getSiteConfig, getSiteConfig)

  const { data, isLoading } = useQuery<any>({
    queryKey: ['infra-databases'],
    queryFn: () => api.get('/infra/databases'),
  })

  const { data: chData } = useQuery<any>({
    queryKey: ['infra-clickhouse'],
    queryFn: () => api.get('/infra/clickhouse'),
  })

  const { data: kafkaData } = useQuery<any>({
    queryKey: ['infra-kafka'],
    queryFn: () => api.get('/infra/kafka'),
  })

  // Merge ClickHouse + Kafka status/creds into the main data
  const mergedData = data ? {
    ...data,
    status: { ...(data.status || {}), ...(chData?.status ? { clickhouse: chData.status } : {}), ...(kafkaData?.status ? { kafka: kafkaData.status } : {}) },
    creds: [...(data.creds || []), ...(chData?.creds || []), ...(kafkaData?.creds || [])],
    conf: { ...(data.conf || {}), ...(chData?.conf || {}), ...(kafkaData?.conf || {}) },
  } : data

  const ensureMut = useMutation({
    mutationFn: async () => {
      await api.post('/infra/databases/ensure')
      await api.post('/infra/clickhouse/ensure')
      await api.post('/infra/kafka/ensure')
    },
    onSuccess: () => { toast({ type: 'success', message: '数据库服务已初始化' }); qc.invalidateQueries({ queryKey: ['infra-databases'] }); qc.invalidateQueries({ queryKey: ['infra-clickhouse'] }); qc.invalidateQueries({ queryKey: ['infra-kafka'] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '初始化数据库失败' }),
  })

  const createCredMut = useMutation({
    mutationFn: (d: { group: string; service: string }) => {
      const body = { group: d.group }
      if (d.service === 'clickhouse') return api.post('/infra/clickhouse/creds', body)
      if (d.service === 'kafka') return api.post('/infra/kafka/creds', body)
      return api.post('/infra/databases/creds', { ...body, service: d.service })
    },
    onSuccess: () => { toast({ type: 'success', message: '凭证已创建' }); setCreateOpen(false); qc.invalidateQueries({ queryKey: ['infra-databases'] }); qc.invalidateQueries({ queryKey: ['infra-clickhouse'] }); qc.invalidateQueries({ queryKey: ['infra-kafka'] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '创建凭证失败' }),
  })

  const deleteCredMut = useMutation({
    mutationFn: (target: { id: string; service?: string }) => {
      const kid = target.id
      if (target.service === 'clickhouse') return api.del(`/infra/clickhouse/creds/${kid}`)
      if (target.service === 'kafka') return api.del(`/infra/kafka/creds/${kid}`)
      return api.del(`/infra/databases/creds/${kid}`)
    },
    onSuccess: () => { toast({ type: 'success', message: '凭证已删除' }); setDeleteCredTarget(null); qc.invalidateQueries({ queryKey: ['infra-databases'] }); qc.invalidateQueries({ queryKey: ['infra-clickhouse'] }); qc.invalidateQueries({ queryKey: ['infra-kafka'] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '删除凭证失败' }),
  })

  const copyConnStr = (str: string) => {
    navigator.clipboard.writeText(str)
    toast({ type: 'success', message: '连接串已复制' })
  }

  const copyText = (text: string) => {
    navigator.clipboard.writeText(text)
    toast({ type: 'success', message: '已复制' })
  }

  const auth = useAuthStore()
  const canManage = auth.perms.has('*') || auth.perms.has('infra.db')
  const anyReady = mergedData?.status && Object.values(mergedData.status).some((s: any) => s?.ready)
  const dbServices = ['mysql', 'redis', 'qdrant', 'postgres', 'clickhouse', 'kafka']
  const dbQueryNorm = dbQuery.trim().toLowerCase()
  const visibleServices = dbServices.filter((svc) => !dbQueryNorm || svc.includes(dbQueryNorm))

  // Group credentials by service
  const credsByService: Record<string, any[]> = {}
  if (mergedData?.creds) {
    for (const c of mergedData.creds) {
      const svc = c.service || c.kind || 'unknown'
      if (!credsByService[svc]) credsByService[svc] = []
      credsByService[svc].push(c)
    }
  }
  const dark = useThemeStore((s) => s.resolved === 'dark')
  const readyCount = dbServices.filter((s) => mergedData?.status?.[s]?.ready).length
  const pendingCount = dbServices.filter((s) => mergedData?.status?.[s]?.deployed && !mergedData?.status?.[s]?.ready).length
  const credsChartData = Object.entries(credsByService)
    .map(([svc, list]) => ({ label: svc, creds: list.length }))
    .sort((a, b) => b.creds - a.creds)
  const inclusterEndpoints = inClusterEndpoints(site)
  const frpEndpointList = frpEndpoints()
  const connExample = buildConnExample(site)
  const relayLabel = site.relay_host || site.public_host || '中继机'

  return (
    <>
      <PageShell
        archetype="list"
        header={
          <PageHeader title="数据库" description="MySQL / Redis / Qdrant / PostgreSQL / ClickHouse / Kafka 服务与凭证" doc={{ section: 'infra', item: 2, label: '数据库文档' }}>
            <PageAiAssistant page="databases" context={mergedData?.creds?.length > 0 ? `数据库凭证: ${mergedData.creds.length} 个\n${Object.entries(credsByService).map(([svc, list]: [string, any[]]) => `  ${svc}: ${list.length} 个 (${list.map((c: any) => c.group ?? c.name).join(', ')})`).join('\n')}` : '暂无数据库凭证'} />
            <div className="flex gap-2">
              {canManage && <>
                <Button data-onboarding-target="db-ensure" variant="secondary" size="sm" onClick={() => ensureMut.mutate()}>初始化</Button>
                <Button data-onboarding-target="db-create" size="sm" onClick={() => setCreateOpen(true)}><Plus size={14} /> 创建凭证</Button>
              </>}
            </div>
          </PageHeader>
        }
        main={
          <>

      {/* AI Insight */}
      {!isLoading && mergedData && (
        <div data-onboarding-target="db-insight">
        <AiInsightPanel
          page="databases"
          title="数据库洞察"
          context={`数据库状态: ${['mysql','redis','qdrant','postgres','clickhouse','kafka'].map(s => `${s}=${mergedData?.status?.[s]?.ready ? '运行' : mergedData?.status?.[s]?.deployed ? '启动中' : '未部署'}`).join(', ')}\n凭证: ${mergedData?.creds?.length ?? 0} 个\n${Object.entries(credsByService).map(([svc, list]: [string, any[]]) => `  ${svc}: ${list.length} 个 (${list.map((c: any) => c.group ?? c.username ?? c.id).join(', ')})`).join('\n')}`}
        />
        </div>
      )}

      <FilterBar stats={[{ label: '服务', value: dbServices.length }, { label: '凭证', value: mergedData?.creds?.length ?? 0 }]}>
        <input
          data-ux="ux-db-find"
          value={dbQuery}
          onChange={(e) => setDbQuery(e.target.value)}
          placeholder="按名称筛选服务"
          aria-label="按名称筛选数据库服务"
          className="h-8 w-full max-w-xs rounded-xs border border-line-strong bg-transparent px-2 text-xs"
        />
      </FilterBar>

      {/* 服务概览: 状态指标卡 + 凭证按服务分布 */}
      {!isLoading && mergedData && (
        <div data-onboarding-target="db-overview" className="space-y-4">
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
            <MetricCard icon={<Database size={15} className="text-muted" />} label="运行中服务" value={readyCount} suffix={`/ ${dbServices.length}`} color={readyCount === dbServices.length ? 'ok' : readyCount > 0 ? 'warn' : 'bad'} />
            <MetricCard icon={<Database size={15} className="text-muted" />} label="未部署" value={dbServices.length - readyCount - pendingCount} suffix="个" />
            <MetricCard icon={<Shield size={15} className="text-muted" />} label="凭证总数" value={mergedData.creds?.length ?? 0} suffix="个" />
            <MetricCard icon={<Shield size={15} className="text-muted" />} label="已接入服务" value={Object.keys(credsByService).length} suffix="种" />
          </div>
          {Object.keys(credsByService).length > 0 && (
            <div className="glass-card p-4">
              <div className="flex items-center justify-between mb-3">
                <p className="text-sm font-medium">凭证按服务分布</p>
                <span className="text-xs text-muted">共 {mergedData.creds?.length ?? 0} 个凭证</span>
              </div>
              <div className="h-[200px]">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={credsChartData} margin={{ top: 4, right: 12, bottom: 0, left: 0 }}>
                    <CartesianGrid stroke={gridStroke(dark)} vertical={false} />
                    <XAxis dataKey="label" tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} minTickGap={12} />
                    <YAxis tick={{ fontSize: 10, fill: axisTick(dark) }} tickLine={false} axisLine={false} width={36} allowDecimals={false} />
                    <Tooltip {...chartTooltip(dark)} formatter={(v: any) => [`${v} 个`, '凭证']} />
                    <Bar dataKey="creds" name="凭证" fill={seriesColor(dark, 0)} radius={[3, 3, 0, 0]} isAnimationActive={false} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </div>
          )}
        </div>
      )}

      <section>
        <SectionHeader title="服务资源与存储" meta="每 30 秒刷新" />
        <CapacityNotice />
        <DatabaseCapacity />
      </section>

      {/* Service Status */}
      <div data-onboarding-target="db-status" className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-4">
        {visibleServices.length === 0 && <p className="text-sm text-muted col-span-full">没有匹配的服务</p>}
        {visibleServices.map((svc) => {
          const info = mergedData?.status?.[svc]
          const conf = mergedData?.conf
          const port = servicePort(svc, DEFAULT_SERVICE_PORTS[svc] || 0, site)
          const connStr = buildConnStr(svc, null, conf, site)
          return (
            <Card key={svc} padding="lg">
              <div className="flex items-center gap-2 mb-2">
                <Database size={16} className="text-muted" />
                <span className="text-sm font-semibold capitalize">{svc}</span>
                {info && <Badge variant={info.ready ? 'ok' : info.deployed ? 'warn' : 'bad'} dot>
                  {info.deployed ? (info.ready ? '运行中' : info.phase || '启动中') : '未部署'}
                </Badge>}
              </div>
              <CodeChip code={serviceHostPort(svc, port, site)} className="mt-2" />
              {connStr && (
                <Button data-ux="ux-db-copy-tap" data-onboarding-target="db-copy" variant="ghost" size="sm" className="mt-2" onClick={() => copyConnStr(connStr)}>
                  <Link2 size={14} /> 复制连接串
                </Button>
              )}
            </Card>
          )
        })}
      </div>

      {/* 连接端点: in-cluster + frp 双栏 */}
      {anyReady && (
        <SectionHeader title="连接端点" meta="in-cluster · frp 隧道">
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div data-onboarding-target="db-incluster" className="min-w-0">
            <div className="flex items-center gap-2 mb-3">
              <Globe size={16} className="text-muted" />
              <p className="text-sm font-medium">Pod 内端点</p>
              <Badge variant="muted">in-cluster</Badge>
            </div>
            <p className="text-xs text-muted mb-3">组内连接信息，pod 经内网访问</p>
            <div className="space-y-2">
            {inclusterEndpoints.map((ep) => (
              <div key={ep.label} className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">{ep.label}</span>
                <CodeChip code={ep.value} />
                <Button variant="ghost" size="sm" onClick={() => copyText(ep.value)}>
                  <Copy size={12} />
                </Button>
              </div>
            ))}
            </div>
          </div>
          <div data-onboarding-target="db-frp" className="min-w-0">
            <div className="flex items-center gap-2 mb-3">
              <Server size={16} className="text-muted" />
              <p className="text-sm font-medium">{relayLabel} 本机端点</p>
              <Badge variant="muted">frp 隧道</Badge>
            </div>
            <p className="text-xs text-muted mb-3">仅 {relayLabel} 上的应用可连(127.0.0.1)，公网不可达</p>
            <div className="space-y-2">
            {frpEndpointList.map((ep) => (
              <div key={ep.label} className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">{ep.label}</span>
                <CodeChip code={ep.value} />
                <Button variant="ghost" size="sm" onClick={() => copyText(ep.value)}>
                  <Copy size={12} />
                </Button>
              </div>
            ))}
            </div>
          </div>
          </div>
        </SectionHeader>
      )}

      {/* Root credentials (admin only) */}
      {anyReady && canManage && mergedData?.conf && (
        <SectionHeader title="Root 凭证" onboardingTarget="db-root" meta={<Badge variant="warn">仅管理员</Badge>} collapsible defaultOpen={false}>
          <p className="text-xs text-muted mb-3">排障用，请勿分享</p>
          <div className="space-y-2">
            {mergedData.conf.mysql_root_password && (
              <div className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">MySQL root</span>
                <CodeChip code={maskStr(mergedData.conf.mysql_root_password)} />
                <Button variant="ghost" size="sm" onClick={() => copyText(mergedData.conf.mysql_root_password)}>
                  <Copy size={12} />
                </Button>
              </div>
            )}
            {mergedData.conf.redis_password && (
              <div className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">Redis default</span>
                <CodeChip code={maskStr(mergedData.conf.redis_password)} />
                <Button variant="ghost" size="sm" onClick={() => copyText(mergedData.conf.redis_password)}>
                  <Copy size={12} />
                </Button>
              </div>
            )}
            {mergedData.conf.qdrant_api_key && (
              <div className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">Qdrant api key</span>
                <CodeChip code={maskStr(mergedData.conf.qdrant_api_key)} />
                <Button variant="ghost" size="sm" onClick={() => copyText(mergedData.conf.qdrant_api_key)}>
                  <Copy size={12} />
                </Button>
              </div>
            )}
            {mergedData.conf.postgres_password && (
              <div className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">Postgres root</span>
                <CodeChip code={maskStr(mergedData.conf.postgres_password)} />
                <Button variant="ghost" size="sm" onClick={() => copyText(mergedData.conf.postgres_password)}>
                  <Copy size={12} />
                </Button>
              </div>
            )}
            {mergedData.conf.password && (
              <div className="flex items-center gap-3">
                <span className="text-xs text-muted w-20 flex-shrink-0 font-semibold">ClickHouse root</span>
                <CodeChip code={maskStr(mergedData.conf.password)} />
                <Button variant="ghost" size="sm" onClick={() => copyText(mergedData.conf.password)}>
                  <Copy size={12} />
                </Button>
              </div>
            )}
          </div>
        </SectionHeader>
      )}

      {/* Connection examples */}
      {anyReady && (
        <SectionHeader title="连接示例" onboardingTarget="db-examples" meta="Python" collapsible defaultOpen={false}>
          <pre className="bg-[var(--surface-4)] text-[var(--ink)] p-3 rounded-md text-xs whitespace-pre-wrap break-words">
            <code>{connExample}</code>
          </pre>
        </SectionHeader>
      )}

      {/* Credentials grouped by service */}
      <div data-onboarding-target="db-creds" className="space-y-3">
        {['mysql', 'redis', 'qdrant', 'postgres', 'clickhouse', 'kafka'].map((svc) => {
          const creds = credsByService[svc]
          if (!creds?.length) return null
          return (
            <Disclosure key={svc} title={`${svc.charAt(0).toUpperCase() + svc.slice(1)} 凭证 (${creds.length})`} defaultOpen>
              <div className="space-y-2 -mx-4 -mb-3">
                {creds.map((c: any) => {
                  const credConnStr = buildConnStr(svc, c, mergedData?.conf, site)
                  return (
                    <div key={c.id} className="flex items-center gap-3 p-3 rounded-md hover:bg-surface-2">
                      <Shield size={14} className="text-muted" />
                      <div className="flex flex-col gap-0.5 min-w-0">
                        <div className="flex items-center gap-2">
                          <CodeChip code={c.username || c.user || c.prefix || c.id} />
                          {c.database && <CodeChip code={c.database} />}
                          {c.prefix && <CodeChip code={`${c.prefix}_<topic>`} />}
                          {c.label && <Badge variant="muted">{c.label}</Badge>}
                        </div>
                        <div className="flex items-center gap-2 mt-1">
                          {c.secret && <CodeChip code={maskStr(c.secret)} />}
                          {c.created && <span className="text-xs text-muted">{fmtDate(c.created)}</span>}
                        </div>
                      </div>
                      <div className="flex-1" />
                      <div className="flex items-center gap-1">
                        {credConnStr && (
                          <Button variant="ghost" size="sm" onClick={() => copyConnStr(credConnStr)}>
                            <Link2 size={14} />
                          </Button>
                        )}
                        {canManage && <Button variant="ghost" size="sm" aria-label="删除凭证" onClick={() => setDeleteCredTarget(c)}>
                          <Trash2 size={14} />
                        </Button>}
                      </div>
                    </div>
                  )
                })}
              </div>
            </Disclosure>
          )
        })}
        {/* Credentials for services not in the standard list */}
        {Object.keys(credsByService).filter((s) => !['mysql', 'redis', 'qdrant', 'postgres', 'clickhouse', 'kafka'].includes(s)).map((svc) => {
          const creds = credsByService[svc] ?? []
          return (
            <Disclosure key={svc} title={`${svc} 凭证 (${creds.length})`} defaultOpen>
              <div className="space-y-2 -mx-4 -mb-3">
                {creds.map((c: any) => (
                  <div key={c.id} className="flex items-center gap-3 p-3 rounded-md hover:bg-surface-2">
                    <Shield size={14} className="text-muted" />
                    <CodeChip code={c.username || c.user || c.id} />
                    {c.label && <Badge variant="muted">{c.label}</Badge>}
                    {c.created && <span className="text-xs text-muted">{fmtDate(c.created)}</span>}
                    <div className="flex-1" />
                    {canManage && <Button variant="ghost" size="sm" aria-label="删除凭证" onClick={() => setDeleteCredTarget(c)}>
                      <Trash2 size={14} />
                    </Button>}
                  </div>
                ))}
              </div>
            </Disclosure>
          )
        })}
        {!mergedData?.creds?.length && (
          <Card padding="lg">
            <p className="text-sm text-muted">暂无凭证</p>
          </Card>
        )}
      </div>

          </>
        }
      />

      {/* Delete cred confirm */}
      <ConfirmDialog
        open={!!deleteCredTarget}
        onClose={() => setDeleteCredTarget(null)}
        onConfirm={() => deleteCredTarget && deleteCredMut.mutate({ id: deleteCredTarget.id, service: deleteCredTarget.service })}
        loading={deleteCredMut.isPending}
        title="删除数据库凭证"
        description={`确定删除凭证 ${deleteCredTarget?.username || deleteCredTarget?.user || String(deleteCredTarget?.id ?? '')}？使用该凭证的应用将立即失去访问权限。`}
      />

      {/* Create Cred Dialog */}
      <Dialog open={createOpen} onClose={() => setCreateOpen(false)} title="创建数据库凭证">
        <div className="space-y-4">
          <div>
            <Input label="分组" value={group} onChange={(e) => setGroup(e.target.value)} placeholder="my-group" />
            <div className="mt-1"><AiFormHelper type="general" partial={group} context="数据库凭证分组名称，用于组织管理数据库连接" onApply={setGroup} /></div>
          </div>
          <Select value={service} onChange={setService} options={[
            { value: 'mysql', label: 'MySQL' },
            { value: 'redis', label: 'Redis' },
            { value: 'qdrant', label: 'Qdrant' },
            { value: 'postgres', label: 'PostgreSQL' },
            { value: 'clickhouse', label: 'ClickHouse' },
            { value: 'kafka', label: 'Kafka' },
          ]} />
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={() => setCreateOpen(false)}>取消</Button>
            <Button onClick={() => createCredMut.mutate({ group, service })} disabled={!group || !service}>创建</Button>
          </div>
        </div>
      </Dialog>
    </>
  )
}
