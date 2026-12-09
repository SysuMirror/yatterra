import { useMemo, useState } from 'react'
import { useSearchParams } from 'react-router'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Activity, AlertTriangle, CheckCircle2, Coins, CreditCard, PackageCheck,
  PackagePlus, Play, Receipt, RefreshCw, Save, TrendingUp, Wand2,
} from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { MetricCard } from '@/components/domain/MetricCard'
import { Badge } from '@/components/ui/Badge'
import { Card } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { Tabs } from '@/components/ui/Tabs'
import { DataTable, type Column } from '@/components/ui/DataTable'
import { SkeletonCard } from '@/components/ui/Skeleton'
import { EmptyState } from '@/components/ui/EmptyState'
import { Dialog } from '@/components/ui/Dialog'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Switch } from '@/components/ui/Switch'
import { useToastStore } from '@/stores/toast'
import { billingMoneyApi, billingScopeLabel, type BillingAccount, type GrantByTagResult, type WalletAccount } from '@/api/billing'
import { payApi, type PayItem, type PayOrder } from '@/api/pay'
import { useAuth } from '@/hooks/useAuth'
import { ArrearsPolicyCard } from '@/components/billing/ArrearsPolicyCard'

const yuan = (cents: number | null | undefined) => `¥${(((cents ?? 0) as number) / 100).toFixed(2)}`

/** 单价设置有几种「分/单位」的换算说明（1 核时 = 1 core-hours …）。 */
const UNIT_HINT: Record<string, string> = {
  cpu_core_hour: '每 CPU 核·小时',
  gpu_card_hour: '每算力卡·小时',
  gpu_mem_gib_hour: '每 GPU 显存 GiB·小时',
  mem_gib_hour: '每内存 GiB·小时',
  storage_home_gib_hour: '每（组目录）GiB·小时',
  storage_minio_gib_hour: '每（对象桶）GiB·小时',
  storage_quota_gib_hour: '每（配额）GiB·小时',
}

const ORDER_STATUS: Record<string, string> = {
  pending: '待支付', paid: '已支付', closed: '已关闭', failed: '失败',
}

const TAB_KEYS = ['price', 'accounts', 'wallets', 'items', 'orders'] as const
type TabKey = (typeof TAB_KEYS)[number]

/** 计费运营 —— 单价 / 组账户 / 钱包 / 商品 / 订单 合并页（管理员，?tab= 驱动）。
 *  吸收原 /ops/orders 与 /billing/overview 的管理侧内容。 */
export default function OpsPricing() {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const { hasPerm } = useAuth()
  const canPrice = hasPerm('billing.price')
  const canAccount = hasPerm('billing.account')

  // ── ?tab= 驱动（/ops/orders 旧深链重定向到这里时带 tab=orders）────
  const [searchParams, setSearchParams] = useSearchParams()
  const rawTab = searchParams.get('tab') ?? ''
  const tab: TabKey = (TAB_KEYS as readonly string[]).includes(rawTab) ? (rawTab as TabKey) : 'accounts'
  const chooseTab = (key: string) => {
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev)
      next.set('tab', key)
      return next
    }, { replace: true })
  }

  const [draft, setDraft] = useState<Record<string, string>>({})
  const [bulkText, setBulkText] = useState('')
  const [bulkBusy, setBulkBusy] = useState(false)
  const [acctFilter, setAcctFilter] = useState('')
  const [acctScope, setAcctScope] = useState<'all' | 'internal' | 'external'>('all')
  const [adjustFor, setAdjustFor] = useState<BillingAccount | null>(null)
  const [adjustCents, setAdjustCents] = useState('')
  const [adjustNote, setAdjustNote] = useState('')
  const [settling, setSettling] = useState(false)
  const [priceFind, setPriceFind] = useState('')
  const [orderFind, setOrderFind] = useState('')
  const [edit, setEdit] = useState<Partial<PayItem> | null>(null)
  const [reconciling, setReconciling] = useState(false)
  const [acctRowsExpanded, setAcctRowsExpanded] = useState(false)
  const ACCT_ROWS_LIMIT = 30

  // ── 数据：单价 / 账户 / 收支 / 钱包 / 商品 / 订单 / 统计 / 体检 / 标签 ──
  const { data: priceData, isLoading: priceLoading, refetch: refetchPrices } = useQuery({
    queryKey: ['billing-prices'],
    queryFn: () => billingMoneyApi.prices(),
    staleTime: 30_000,
  })
  const keys = priceData?.keys ?? []
  const prices = priceData?.prices ?? {}
  const labels = priceData?.labels ?? {}
  const priceQuery = priceFind.trim().toLowerCase()
  const shownPriceKeys = keys.filter((k) => !priceQuery || k.toLowerCase().includes(priceQuery))
  const valueOf = (k: string) => (k in draft ? draft[k] : String(prices[k] ?? 0))

  const { data: acctData, refetch: refetchAccts } = useQuery({
    queryKey: ['billing-accounts'],
    queryFn: () => billingMoneyApi.accounts(),
    enabled: canAccount,
    staleTime: 15_000,
  })
  const accounts: BillingAccount[] = acctData?.accounts ?? []
  const internalCount = accounts.filter((a) => a.internal).length
  const acctQuery = acctFilter.trim().toLowerCase()
  const filteredAccts = useMemo(() => {
    const rows = acctData?.accounts ?? []
    return rows.filter((a) => {
      if (acctScope === 'internal' && !a.internal) return false
      if (acctScope === 'external' && a.internal) return false
      if (!acctQuery) return true
      return a.group_name.toLowerCase().includes(acctQuery)
    })
  }, [acctData, acctQuery, acctScope])
  const bulkNames = useMemo(
    () => bulkText.split(/[\s,，]+/).map((s) => s.trim()).filter(Boolean),
    [bulkText],
  )
  const unknownBulk = bulkNames.filter((n) => !accounts.some((a) => a.group_name === n))

  const { data: incomeData, refetch: refetchIncome } = useQuery({
    queryKey: ['billing-income'],
    queryFn: () => billingMoneyApi.income(),
    enabled: canAccount,
    staleTime: 30_000,
  })
  const byKind = incomeData?.by_kind ?? {}

  const { data: walletData, refetch: refetchWallets } = useQuery({
    queryKey: ['billing-wallets'],
    queryFn: () => billingMoneyApi.adminWallets(),
    enabled: canAccount,
    staleTime: 15_000,
  })
  const wallets: WalletAccount[] = walletData?.wallets ?? []
  const [walletAdjustFor, setWalletAdjustFor] = useState<WalletAccount | null>(null)
  const [walletAdjustYuan, setWalletAdjustYuan] = useState('')
  const [walletAdjustNote, setWalletAdjustNote] = useState('')
  const [allocWallet, setAllocWallet] = useState<WalletAccount | null>(null)
  const [allocGroup, setAllocGroup] = useState('')
  const [allocDir, setAllocDir] = useState<'in' | 'out'>('in')
  const [allocYuan, setAllocYuan] = useState('')

  // ── 原 /ops/orders：商品 / 订单 / 对账 / 统计 ────────────────────
  const { data: stats, refetch: refetchStats } = useQuery({
    queryKey: ['pay-stats'], queryFn: () => payApi.adminStats(), enabled: canAccount, staleTime: 20_000,
  })
  const { data: ordersData, refetch: refetchOrders } = useQuery({
    queryKey: ['pay-admin-orders'], queryFn: () => payApi.adminOrders(100), enabled: canAccount, staleTime: 15_000,
  })
  const { data: itemsData, refetch: refetchItems } = useQuery({
    queryKey: ['pay-admin-items'], queryFn: () => payApi.adminItems(), enabled: canPrice, staleTime: 30_000,
  })
  const orders: PayOrder[] = ordersData?.orders ?? []
  const items: PayItem[] = itemsData?.items ?? []
  const orderQuery = orderFind.trim().toLowerCase()
  const shownOrders = orders.filter((o) => {
    if (!orderQuery) return true
    return (o.username ?? '').toLowerCase().includes(orderQuery)
      || o.out_trade_no.toLowerCase().includes(orderQuery)
      || (o.fs_order_no ?? '').toLowerCase().includes(orderQuery)
  })

  // ── 原 /billing/overview：计费体检（只读自检） ──────────────────
  const { data: health } = useQuery({
    queryKey: ['billing-health'],
    queryFn: () => billingMoneyApi.health(),
    enabled: canAccount,
    staleTime: 60_000,
    retry: false,
  })

  const refresh = () => {
    void refetchPrices(); void refetchAccts(); void refetchWallets(); void refetchIncome()
    void refetchStats(); void refetchOrders(); void refetchItems()
  }

  // ── 操作 ───────────────────────────────────────────────────────
  const [saving, setSaving] = useState(false)
  const savePrices = async () => {
    const payload: Record<string, number> = {}
    for (const k of keys) {
      const raw = draft[k]
      if (raw === undefined) continue
      const n = Number(raw)
      if (!Number.isFinite(n) || n < 0) { toast({ type: 'error', message: `${labels[k] ?? k} 不是合法数值` }); return }
      payload[k] = n
    }
    if (!Object.keys(payload).length) { toast({ type: 'info', message: '没有改动' }); return }
    setSaving(true)
    try {
      await billingMoneyApi.setPrices(payload)
      setDraft({})
      toast({ type: 'success', message: '单价已保存' })
      void refetchPrices()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '保存失败' })
    } finally {
      setSaving(false)
    }
  }

  const runSettle = async (dryRun: boolean) => {
    setSettling(true)
    try {
      const r = await billingMoneyApi.settle({ dry_run: dryRun }) as { hours: number; groups: number; charged_cents: number; skipped?: boolean }
      if (r.skipped) {
        toast({ type: 'info', message: '欠费限制未打开，这次没有扣费。试算仍可预览。' })
        return
      }
      toast({ type: 'success', message: `结算完成：${r.hours} 小时 / ${r.groups} 组 / ${yuan(r.charged_cents)}${dryRun ? '（试算）' : ''}` })
      void refetchAccts()
      void refetchIncome()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '结算失败' })
    } finally {
      setSettling(false)
    }
  }

  const doAdjust = async () => {
    if (!adjustFor) return
    const cents = Math.round(Number(adjustCents) * 100)
    if (!Number.isFinite(cents) || cents === 0) { toast({ type: 'error', message: '请输入非零金额（元）' }); return }
    try {
      await billingMoneyApi.adjust(adjustFor.group_name, cents, adjustNote || '人工调整')
      toast({ type: 'success', message: `已调整 ${yuan(cents)}` })
      setAdjustFor(null); setAdjustCents(''); setAdjustNote('')
      void refetchAccts()
      void refetchIncome()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '调整失败' })
    }
  }

  const setStatus = async (acct: BillingAccount, status: string) => {
    try {
      await billingMoneyApi.setAccount(acct.group_name, { status: status as BillingAccount['status'] })
      toast({ type: 'success', message: `${acct.group_name} → ${status}` })
      void refetchAccts()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '修改失败' })
    }
  }

  const [restoring, setRestoring] = useState<string | null>(null)
  const restore = async (acct: BillingAccount) => {
    setRestoring(acct.group_name)
    try {
      const r = await billingMoneyApi.restoreAccount(acct.group_name, true)
      if (r.started) {
        toast({ type: 'success', message: `${acct.group_name} 已恢复并启动` })
      } else {
        // 账户解冻成功但 Pod 没起来 —— 多半是组不存在/节点无资源，如实报出来
        const err = (r.start_result as { error?: string } | null)?.error
        toast({ type: 'warning', message: `${acct.group_name} 账户已恢复，但 Pod 启动未成功${err ? `：${err}` : ''}` })
      }
      void refetchAccts()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '恢复失败' })
    } finally {
      setRestoring(null)
    }
  }

  const setInternal = async (acct: BillingAccount, flag: boolean) => {
    try {
      await billingMoneyApi.bulkAccounts([acct.group_name], { internal: flag })
      toast({
        type: 'success',
        message: flag
          ? `${acct.group_name} → 平台内部，不结算、不提醒`
          : `${acct.group_name} → 外部。计费开关不会自动打开；欠费限制关闭时也不会扣费`,
      })
      void refetchAccts()
      void qc.invalidateQueries({ queryKey: ['billing-health'] })
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '修改失败' })
    }
  }

  const setBillable = async (acct: BillingAccount) => {
    if (acct.internal) return
    try {
      await billingMoneyApi.setAccount(acct.group_name, { billable: acct.billable ? 0 : 1 })
      toast({ type: 'success', message: `${acct.group_name} 计费${acct.billable ? '关' : '开'}` })
      void refetchAccts()
      void qc.invalidateQueries({ queryKey: ['billing-health'] })
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '修改失败' })
    }
  }

  const runBulk = async (flag: boolean) => {
    const names = bulkNames
    if (!names.length) { toast({ type: 'info', message: '请先填写组名(逗号/空格分隔)' }); return }
    setBulkBusy(true)
    try {
      const r = await billingMoneyApi.bulkAccounts(names, { internal: flag })
      toast({
        type: r.errors.length ? 'warning' : 'success',
        message: `已设为${flag ? '内部' : '外部'} ${r.updated.length} 个${r.errors.length ? `，失败 ${r.errors.length} 个` : ''}`,
      })
      setBulkText('')
      void refetchAccts()
      void qc.invalidateQueries({ queryKey: ['billing-health'] })
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '批量修改失败' })
    } finally {
      setBulkBusy(false)
    }
  }

  // ── 用户钱包（两层资金的个人层）──────────────────────────────────
  const doWalletAdjust = async () => {
    if (!walletAdjustFor) return
    const cents = Math.round(Number(walletAdjustYuan) * 100)
    if (!Number.isFinite(cents) || cents === 0) { toast({ type: 'error', message: '请输入非零金额（元）' }); return }
    try {
      await billingMoneyApi.adminWalletAdjust(walletAdjustFor.username, cents, walletAdjustNote || '人工调整')
      toast({ type: 'success', message: `已调整 ${walletAdjustFor.username} 钱包 ${yuan(cents)}` })
      setWalletAdjustFor(null); setWalletAdjustYuan(''); setWalletAdjustNote('')
      void refetchWallets()
      void refetchIncome()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '调整失败' })
    }
  }

  const setWalletStatus = async (w: WalletAccount, status: string) => {
    try {
      await billingMoneyApi.adminWalletSet(w.username, { status: status as WalletAccount['status'] })
      toast({ type: 'success', message: `${w.username} → ${status}` })
      void refetchWallets()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '修改失败' })
    }
  }

  const doAdminAllocate = async () => {
    if (!allocWallet) return
    const group = allocGroup.trim()
    const cents = Math.round(Number(allocYuan) * 100)
    if (!group) { toast({ type: 'error', message: '请填写目标 Pod 名' }); return }
    if (!Number.isFinite(cents) || cents <= 0) { toast({ type: 'error', message: '请输入正的金额（元）' }); return }
    try {
      await billingMoneyApi.adminAllocate(allocWallet.username, group, cents, allocDir, '管理员代分配')
      toast({ type: 'success', message: `${allocDir === 'in' ? '分配' : '收回'} ${yuan(cents)} · ${allocWallet.username} ⇄ ${group}` })
      setAllocWallet(null); setAllocGroup(''); setAllocYuan('')
      void refetchWallets()
      void refetchAccts()
      void refetchIncome()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '操作失败' })
    }
  }

  // ── 原 /ops/orders：对账 / 商品编辑 ────────────────────────────
  const reconcile = async () => {
    setReconciling(true)
    try {
      const r = await payApi.reconcile(100) as any
      toast({ type: 'success', message: `对账：扫描 ${r.pending} 单 / 回源 ${r.checked} / 补结算 ${r.settled.length} / 失败 ${r.errors}` })
      refresh()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '对账失败' })
    } finally {
      setReconciling(false)
    }
  }

  const saveItem = async () => {
    if (!edit) return
    try {
      await payApi.upsertItem({
        item_key: edit.item_key ?? '',
        title: edit.title ?? '',
        amount_cents: Math.round(Number(edit.amount_cents) || 0),
        credit_cents: Math.round(Number(edit.credit_cents ?? edit.amount_cents) || 0),
        description: edit.description ?? null,
        sort_order: Number(edit.sort_order ?? 0),
        is_active: (edit.is_active ?? 1) ? 1 : 0,
      })
      toast({ type: 'success', message: '商品已保存' })
      setEdit(null); refresh()
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '保存失败' })
    }
  }

  // ── 表格列（响应式预算见施工契约 I）─────────────────────────────
  const acctCols: Column<BillingAccount>[] = [
    { key: 'group_name', title: '组', width: 'minmax(150px, 2fr)', sortable: true, priority: 'primary', render: (a) => (
      <span className="flex items-center gap-1.5 min-w-0" title={a.group_name}>
        <span className="truncate">{a.group_name}</span>
        {a.synthetic && (
          <Badge variant="muted" className="text-[10px] flex-shrink-0"
                 title="尚未建账：结算 / 充值 / 调整后自动建账，此处显示默认值">未建账</Badge>
        )}
      </span>
    ) },
    { key: 'internal', title: '归属', width: '150px', hideBelow: 'xl', priority: 'secondary', render: (a) => (
      <button className={`text-xs hover:underline ${a.internal ? 'text-muted' : 'text-accent-link'}`}
              onClick={() => setInternal(a, !a.internal)}
              title={a.internal ? '平台内部组，点击改为外部' : '外部组，点击改为平台内部'}>
        {billingScopeLabel(a)}
      </button>
    ) },
    { key: 'balance_cents', title: '余额', width: '110px', minWidth: 110, sortable: true, priority: 'primary', render: (a) => (
      <span className={`tnum ${a.balance_cents <= 0 ? 'text-bad' : 'text-ink'}`}>{yuan(a.balance_cents)}</span>
    ) },
    { key: 'credit_limit_cents', title: '额度', width: '100px', hideBelow: 'lg', priority: 'secondary', sortable: true, render: (a) => <span className="tnum">{yuan(a.credit_limit_cents)}</span> },
    { key: 'status', title: '状态', width: '110px', minWidth: 110, priority: 'primary', mobileLabel: null, render: (a) => (
      <Select
        className="w-24"
        value={a.status}
        onChange={(v) => setStatus(a, v)}
        options={[{ value: 'active', label: '正常' }, { value: 'suspended', label: '停用' }, { value: 'closed', label: '关闭' }]}
      />
    ) },
    { key: 'billable', title: '计费', width: '90px', priority: 'primary', render: (a) => (
      <button className={`text-xs ${a.internal ? 'text-muted/40 cursor-not-allowed' : 'text-accent-link hover:underline'}`}
              disabled={!!a.internal}
              title={a.internal ? '平台内部组不走这个开关' : '只对外部组生效。欠费限制关闭时仍然不扣费'}
              onClick={() => setBillable(a)}>
        {a.billable ? '开' : '关'}
      </button>
    ) },
    { key: 'op', title: '操作', width: '130px', minWidth: 130, priority: 'primary', render: (a) => (
      <div className="flex items-center gap-2">
        <button className="text-xs text-accent-link hover:underline" onClick={() => setAdjustFor(a)}>调整</button>
        {a.status !== 'active' && (
          <button
            className="text-xs text-ok hover:underline disabled:opacity-50"
            disabled={restoring === a.group_name}
            title="解冻账户并把停机的 Pod 拉起来(停机是两步，恢复也一步到位)"
            onClick={() => restore(a)}
          >
            {restoring === a.group_name ? '启动中…' : '恢复并启动'}
          </button>
        )}
      </div>
    ) },
  ]

  const walletCols: Column<WalletAccount>[] = [
    { key: 'username', title: '用户', width: 'minmax(200px, 2fr)', priority: 'primary', render: (w) => (
      <span title={w.label || w.username}>{w.label || w.username}{w.label && w.label !== w.username ? <span className="text-muted text-xs"> ({w.username})</span> : null}</span>
    ) },
    { key: 'balance_cents', title: '余额', width: '110px', minWidth: 110, priority: 'primary', render: (w) => (
      <span className={`tnum ${w.balance_cents <= 0 ? 'text-muted' : 'text-ink'}`}>{yuan(w.balance_cents)}</span>
    ) },
    { key: 'status', title: '状态', width: '110px', minWidth: 110, priority: 'primary', mobileLabel: null, render: (w) => (
      <Select
        className="w-24"
        value={w.status}
        onChange={(v) => setWalletStatus(w, v)}
        options={[{ value: 'active', label: '正常' }, { value: 'suspended', label: '冻结' }, { value: 'closed', label: '关闭' }]}
      />
    ) },
    { key: 'op', title: '操作', width: '130px', minWidth: 130, priority: 'primary', render: (w) => (
      <div className="flex items-center gap-3">
        <button className="text-xs text-accent-link hover:underline" onClick={() => setWalletAdjustFor(w)}>调整</button>
        <button className="text-xs text-accent-link hover:underline" onClick={() => { setAllocWallet(w); setAllocGroup(''); setAllocYuan(''); setAllocDir('in') }}>代分配</button>
      </div>
    ) },
  ]

  const orderCols: Column<PayOrder>[] = [
    { key: 'out_trade_no', title: '订单号', width: 'minmax(160px, 2fr)', hideBelow: 'xl', priority: 'secondary', render: (o) => <span className="tnum text-xs">{o.out_trade_no}</span> },
    { key: 'group_name', title: '组', width: 'minmax(100px, 1fr)', priority: 'primary' },
    { key: 'username', title: '用户', width: 'minmax(90px, 1fr)', hideBelow: 'xl', priority: 'secondary', render: (o) => <span className="text-xs">{o.username || '—'}</span> },
    { key: 'subject', title: '商品', width: 'minmax(120px, 2fr)', priority: 'primary' },
    { key: 'amount_cents', title: '金额', width: '90px', minWidth: 90, priority: 'primary', render: (o) => <span className="tnum">{yuan(o.amount_cents)}</span> },
    { key: 'status', title: '状态', width: '80px', priority: 'primary', mobileLabel: null, render: (o) => <span className={o.status === 'paid' ? 'text-ok' : 'text-muted'}>{ORDER_STATUS[o.status] ?? o.status}</span> },
    { key: 'created_at', title: '创建', width: 'minmax(130px, 1fr)', hideBelow: 'xl', priority: 'secondary', render: (o) => <span className="text-xs text-muted tnum">{o.created_at?.replace('T', ' ').slice(0, 19)}</span> },
  ]

  const itemCols: Column<PayItem>[] = [
    { key: 'item_key', title: 'Key', width: 'minmax(120px, 1fr)', hideBelow: 'lg', priority: 'secondary' },
    { key: 'title', title: '标题', width: 'minmax(140px, 2fr)', priority: 'primary' },
    { key: 'amount_cents', title: '售价', width: '90px', minWidth: 90, priority: 'primary', render: (i) => <span className="tnum">{yuan(i.amount_cents)}</span> },
    { key: 'credit_cents', title: '到账', width: '90px', minWidth: 90, priority: 'primary', render: (i) => <span className="tnum">{yuan(i.credit_cents)}</span> },
    { key: 'is_active', title: '状态', width: '70px', priority: 'primary', mobileLabel: null, render: (i) => <span className={i.is_active ? 'text-ok' : 'text-muted'}>{i.is_active ? '上架' : '下架'}</span> },
    { key: 'op', title: '操作', width: '110px', minWidth: 110, priority: 'primary', render: (i) => (
      <div className="flex gap-2">
        <button className="text-xs text-accent-link hover:underline" onClick={() => setEdit({ ...i })}>编辑</button>
        {i.is_active ? (
          <button className="text-xs text-bad hover:underline"
                  onClick={() => payApi.deleteItem(i.item_key).then(() => { toast({ type: 'success', message: '已下架' }); refresh() })}>下架</button>
        ) : null}
      </div>
    ) },
  ]

  const aiContext = `计费运营\n单价: ` + keys.map((k) => `${labels[k] ?? k}=${prices[k] ?? 0}分`).join('，')
    + `\n账户 ${accounts.length} 个；钱包 ${wallets.length} 个；商品 ${items.length} 个`
    + `\n收支：` + Object.entries(byKind).map(([k, v]) => `${k} ${yuan(v.total_cents)}`).join('，')
    + (stats ? `\n充值累计 ${stats.total.orders} 单 / 已付 ${stats.total.paid} / ${yuan(stats.total.amount_cents)}；今日 ${yuan(stats.today.amount_cents)}` : '')

  const tabs = [
    ...(canPrice ? [{ key: 'price', label: '单价' }] : []),
    ...(canAccount ? [{ key: 'accounts', label: '组账户' }] : []),
    ...(canAccount ? [{ key: 'wallets', label: '钱包' }] : []),
    ...(canPrice ? [{ key: 'items', label: '商品' }] : []),
    ...(canAccount ? [{ key: 'orders', label: '订单' }] : []),
  ]
  const activeTab = tabs.some((t) => t.key === tab) ? tab : (tabs[0]?.key ?? 'accounts')

  return (
    <>
      <PageShell
        archetype="list"
        header={
          <PageHeader title="计费运营" description="管理组账户、钱包与充值商品"
                      doc={{ section: 'ops', item: 3, label: '计费说明' }}>
            <Button variant="secondary" size="sm" onClick={refresh}>
              <RefreshCw size={14} /> 刷新
            </Button>
            <PageAiAssistant page="pricing" context={aiContext} />
          </PageHeader>
        }
        main={
          <>
      <Tabs tabs={tabs} active={activeTab} onChange={chooseTab} />

      {/* 平台充值汇总（原计费总览页头数字）—— 仅台账管理员 */}
      {canAccount && stats && (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <MetricCard icon={<TrendingUp size={15} className="text-muted" />} label="平台累计充值" value={yuan(stats.total.amount_cents)} />
          <MetricCard icon={<TrendingUp size={15} className="text-ok" />} label="今日充值" value={yuan(stats.today.amount_cents)} />
          <MetricCard icon={<Receipt size={15} className="text-muted" />} label="已支付订单" value={stats.total.paid} suffix="笔" />
          <MetricCard icon={<PackageCheck size={15} className="text-muted" />} label="上架档位" value={stats.active_items} suffix="个" />
        </div>
      )}

      {/* ── tab: 单价 ───────────────────────────────────────────── */}
      {activeTab === 'price' && (canPrice ? (priceLoading ? <SkeletonCard /> : (
        <>
          <SectionHeader
            title="资源单价"
            meta={`${shownPriceKeys.length}/${keys.length} 项`}
            actions={<Button size="sm" loading={saving} onClick={savePrices}><Save size={14} /> 保存</Button>}
          >
            <div className="mb-3 flex flex-wrap items-center gap-2">
              <div className="w-full max-w-xs">
                <Input
                  data-ux="ux-pricing-find"
                  value={priceFind}
                  onChange={(e) => setPriceFind(e.target.value)}
                  placeholder="筛选单价 key"
                  aria-label="筛选单价"
                  className="h-9 py-1.5 text-xs"
                />
              </div>
            </div>
            {shownPriceKeys.length === 0 ? (
              <p className="text-sm text-muted py-4 text-center">{keys.length ? '无匹配单价' : '暂无单价'}</p>
            ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
              {shownPriceKeys.map((k) => (
                <Input
                  key={k}
                  label={labels[k] ?? k}
                  hint={UNIT_HINT[k]}
                  type="number" step="0.000001" min="0"
                  value={valueOf(k)}
                  onChange={(e) => setDraft((d) => ({ ...d, [k]: e.target.value }))}
                />
              ))}
            </div>
            )}
          </SectionHeader>

          <div className="grid grid-cols-1 gap-6 lg:grid-cols-[repeat(auto-fit,minmax(420px,1fr))] lg:items-start [&>*]:min-w-0">
            <div className="glass-card p-4">
              <div className="flex flex-wrap items-center gap-3">
                <Button size="sm" loading={settling} onClick={() => runSettle(false)} title="欠费限制打开后每小时结算一次（幂等）。欠费限制关闭时不会扣费"><Play size={14} /> 立即结算</Button>
                <Button size="sm" variant="outline" loading={settling} onClick={() => runSettle(true)} title="预览本次结算结果，不落账">试算</Button>
              </div>
            </div>

            {Object.keys(byKind).length > 0 && (
              <SectionHeader title="台账收支（按类型）">
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                  {Object.entries(byKind).map(([kind, v]) => (
                    <div key={kind} className="rounded-md bg-surface-2 px-3 py-2">
                      <div className="text-xs text-muted">{kind}</div>
                      <div className="text-title font-semibold tnum">{yuan(v.total_cents)}</div>
                      <div className="text-[10px] text-muted tnum">{v.count} 笔</div>
                    </div>
                  ))}
                </div>
              </SectionHeader>
            )}
          </div>
        </>
      )) : (
        <Card padding="md"><p className="text-sm text-muted">改单价需要「设置单价」权限。</p></Card>
      ))}

      {/* ── tab: 组账户 ─────────────────────────────────────────── */}
      {activeTab === 'accounts' && canAccount && (
        <>
          {/* 配置卡区: 欠费策略 + 计费体检 + 按标签发额度 双列 auto-fit(billing-health / billing-grant-tag target 保留, 不可折叠) */}
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-[repeat(auto-fit,minmax(420px,1fr))] lg:items-start [&>*]:min-w-0">
            <ArrearsPolicyCard />

            {health && (
              <Card data-onboarding-target="billing-health" padding="lg">
              <div className="flex items-center gap-2 mb-3">
                <Activity size={16} className={health.ok ? 'text-ok' : 'text-warn'} />
                <h2 className="text-title font-semibold">计费体检</h2>
                <Badge variant={health.ok ? 'ok' : 'warn'}>{health.ok ? '运行中' : '未启用'}</Badge>
              </div>
              <div className="space-y-1.5">
                <HealthRow ok={health.prices.set > 0} label="资源单价"
                  detail={health.prices.set > 0 ? `已设 ${health.prices.set}/${health.prices.keys} 项` : `全部为 0(${health.prices.keys} 项)—— 不会扣任何费`} />
                <HealthRow ok={health.settle.charges > 0} label="结算运行"
                  detail={health.settle.charges > 0 ? `累计 ${health.settle.charges} 笔 · ${yuan(health.settle.charged_cents)}` : '从未结算过'} />
                <HealthRow ok={health.pay.configured} label="支付网关"
                  detail={health.pay.configured ? `已配置 · 订单 ${health.pay.orders} 单(已付 ${health.pay.paid})` : '未配置 —— 用户无法充值'} />
                <HealthRow ok={!!health.policy?.arrears_limit} label="欠费限制"
                  detail={health.policy?.arrears_limit ? '已打开：欠费会提醒，持续欠费会停机' : '关闭：不扣费、不提醒、不限制任何资源'} />
                <HealthRow ok={health.accounts.billable > 0} label="计费组"
                  detail={`计费中 ${health.accounts.billable} 个 · 平台内部 ${health.accounts.internal} 个 · 外部但计费关 ${health.accounts.external_off?.length ?? 0} 个`} />
                {(health.accounts.external_off?.length ?? 0) > 0 && (
                  <HealthRow ok={false} label="外部但计费关" detail={health.accounts.external_off!.join('、')} />
                )}
                {health.accounts.arrears.length > 0 && (
                  <HealthRow ok={false} label="欠费组" detail={health.accounts.arrears.join('、')} />
                )}
                {health.accounts.suspended.length > 0 && (
                  <HealthRow ok={false} label="已停机组" detail={health.accounts.suspended.join('、')} />
                )}
                {health.accounts.zombies.length > 0 && (
                  <HealthRow ok={false} label="遗留账户行"
                    detail={`${health.accounts.zombies.join('、')}(组已不存在,已不再提醒/停机)`} />
                )}
              </div>
            </Card>
          )}

          <GrantByTagCard />
          </div>

          <Card padding="none">
            <div className="px-4 py-3 border-b border-line space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                {([
                  ['all', '全部'],
                  ['internal', '平台内部'],
                  ['external', '外部'],
                ] as const).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setAcctScope(k)}
                    className={`rounded-md px-2.5 py-1 text-xs font-medium ${acctScope === k ? 'bg-accent-light text-accent-link' : 'bg-surface-2 text-muted'}`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <div className="w-full sm:w-64">
                  <Input value={bulkText} onChange={(e) => setBulkText(e.target.value)}
                         placeholder="批量组名，逗号或空格分隔" />
                </div>
                <Button size="sm" variant="outline" loading={bulkBusy} onClick={() => runBulk(true)}>设为平台内部</Button>
                <Button size="sm" variant="outline" loading={bulkBusy} onClick={() => runBulk(false)}>设为外部</Button>
              </div>
              {bulkNames.length > 0 && (
                <p className="text-xs text-muted">
                  将修改 {bulkNames.length} 个：{bulkNames.slice(0, 12).join('、')}{bulkNames.length > 12 ? '…' : ''}
                  {unknownBulk.length > 0 ? `。其中 ${unknownBulk.slice(0, 8).join('、')} 不在组列表里` : ''}
                </p>
              )}
            </div>
            <div className="p-2">
              <div className="flex flex-wrap items-center gap-3 px-2 pb-2">
                <div className="w-full sm:w-56">
                  <Input value={acctFilter} onChange={(e) => setAcctFilter(e.target.value)} placeholder="筛选组名…" />
                </div>
                <span className="text-xs text-muted tnum">
                  {acctQuery || acctScope !== 'all' ? `匹配 ${filteredAccts.length} / ${accounts.length}` : `共 ${accounts.length} 组`}
                  {internalCount > 0 ? ` · 平台内部 ${internalCount}` : ''}
                </span>
              </div>
              <DataTable columns={acctCols} data={acctRowsExpanded ? filteredAccts : filteredAccts.slice(0, ACCT_ROWS_LIMIT)} keyFn={(a) => a.group_name}
                         empty={<EmptyState icon={<Coins size={20} />}
                                            title={acctQuery ? '无匹配组' : '暂无账户'}
                                            description={acctQuery ? '换个关键字试试。' : '结算或首次充值后自动建账。'} />} />
              {!acctRowsExpanded && filteredAccts.length > ACCT_ROWS_LIMIT && (
                <div className="flex items-center justify-center gap-3 pt-2 pb-2 border-t border-line/60">
                  <Button variant="ghost" size="sm" onClick={() => setAcctRowsExpanded(true)}>
                    展开全部（{filteredAccts.length} 组）
                  </Button>
                </div>
              )}
            </div>
          </Card>
        </>
      )}

      {/* ── tab: 钱包 ───────────────────────────────────────────── */}
      {activeTab === 'wallets' && canAccount && (
        <SectionHeader title="用户钱包" meta={`${wallets.length} 个`} collapsible defaultOpen={false}>
          <DataTable columns={walletCols} data={wallets} keyFn={(w) => w.username}
                     empty={<EmptyState icon={<Coins size={20} />} title="暂无钱包" description="用户首次充值或首次分配后自动建钱包。" />} />
        </SectionHeader>
      )}

      {/* ── tab: 商品 ───────────────────────────────────────────── */}
      {activeTab === 'items' && (canPrice ? (
        <SectionHeader
          title="充值商品"
          meta={`${items.length} 个`}
          collapsible
          defaultOpen={false}
          actions={
            <div className="flex items-center gap-2">
              <Button size="sm" variant="outline" loading={reconciling} onClick={reconcile} title="回调丢失时，去支付网关回源查单并补结算"><Wand2 size={14} /> 对账</Button>
              <Button size="sm" onClick={() => setEdit({ is_active: 1, credit_cents: 0 })}><PackagePlus size={14} /> 新增商品</Button>
            </div>
          }
        >
          <DataTable columns={itemCols} data={items} keyFn={(i) => i.item_key}
                     empty={<EmptyState icon={<PackagePlus size={20} />} title="暂无商品" description="新增充值金额档位。" />} />
        </SectionHeader>
      ) : (
        <Card padding="md">
          <EmptyState icon={<PackagePlus size={20} />} title="需要「设置单价」权限" description="获得权限后可在这里上下架充值商品。" />
        </Card>
      ))}

      {/* ── tab: 订单 ───────────────────────────────────────────── */}
      {activeTab === 'orders' && (canAccount ? (
        <SectionHeader
          title="最近订单"
          meta={`${shownOrders.length} 单`}
          actions={
            <div className="w-full max-w-xs">
              <Input
                data-ux="ux-orders-find"
                value={orderFind}
                onChange={(e) => setOrderFind(e.target.value)}
                placeholder="用户或订单号"
                aria-label="筛选订单"
                className="h-9 py-1.5 text-xs"
              />
            </div>
          }
        >
          <DataTable columns={orderCols} data={shownOrders} keyFn={(o) => o.out_trade_no}
                     empty={<EmptyState icon={<CreditCard size={20} />} title={orderQuery ? '无匹配订单' : '暂无订单'} />} />
        </SectionHeader>
      ) : (
        <Card padding="md">
          <EmptyState icon={<CreditCard size={20} />} title="需要「账户与台账管理」权限" description="获得权限后可在这里查看订单与对账统计。" />
        </Card>
      ))}
          </>
        }
      />

      <Dialog
        open={!!adjustFor}
        onClose={() => setAdjustFor(null)}
        title={`调整余额 · ${adjustFor?.group_name ?? ''}`}
        width="max-w-sm"
      >
        <div className="space-y-3">
          <p className="text-xs text-muted">当前余额 {yuan(adjustFor?.balance_cents)}。正数增加、负数扣减（单位：元）。</p>
          <Input label="金额（元）" type="number" step="0.01" value={adjustCents}
                 onChange={(e) => setAdjustCents(e.target.value)} placeholder="如 10 或 -5.5" />
          <Input label="备注" value={adjustNote} onChange={(e) => setAdjustNote(e.target.value)} placeholder="原因" />
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="secondary" onClick={() => setAdjustFor(null)}>取消</Button>
            <Button onClick={doAdjust}>确认调整</Button>
          </div>
        </div>
      </Dialog>

      {/* 调整钱包余额 */}
      <Dialog
        open={!!walletAdjustFor}
        onClose={() => setWalletAdjustFor(null)}
        title={`调整钱包 · ${walletAdjustFor?.username ?? ''}`}
        width="max-w-sm"
      >
        <div className="space-y-3">
          <p className="text-xs text-muted">当前钱包余额 {yuan(walletAdjustFor?.balance_cents)}。正数增加、负数扣减（单位：元）。</p>
          <Input label="金额（元）" type="number" step="0.01" value={walletAdjustYuan}
                 onChange={(e) => setWalletAdjustYuan(e.target.value)} placeholder="如 100 或 -5.5" />
          <Input label="备注" value={walletAdjustNote} onChange={(e) => setWalletAdjustNote(e.target.value)} placeholder="原因" />
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="secondary" onClick={() => setWalletAdjustFor(null)}>取消</Button>
            <Button onClick={doWalletAdjust}>确认调整</Button>
          </div>
        </div>
      </Dialog>

      {/* 代分配 / 收回 */}
      <Dialog
        open={!!allocWallet}
        onClose={() => setAllocWallet(null)}
        title={`代分配 · ${allocWallet?.username ?? ''}`}
        width="max-w-sm"
      >
        <div className="space-y-3">
          <p className="text-xs text-muted">以该用户钱包代向指定 Pod 分配额度（in），或从 Pod 收回退回其钱包（out）。</p>
          <Input label="目标 Pod 名" value={allocGroup} onChange={(e) => setAllocGroup(e.target.value)} placeholder="如 my-pod" />
          <div className="flex items-center gap-2">
            <Button size="sm" variant={allocDir === 'in' ? 'primary' : 'outline'} onClick={() => setAllocDir('in')}>分配进 Pod</Button>
            <Button size="sm" variant={allocDir === 'out' ? 'primary' : 'outline'} onClick={() => setAllocDir('out')}>从 Pod 收回</Button>
          </div>
          <Input label="金额（元）" type="number" step="0.01" value={allocYuan}
                 onChange={(e) => setAllocYuan(e.target.value)} placeholder="如 50" />
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="secondary" onClick={() => setAllocWallet(null)}>取消</Button>
            <Button onClick={doAdminAllocate}>确认</Button>
          </div>
        </div>
      </Dialog>

      {/* 充值商品编辑（原 /ops/orders 弹窗） */}
      <Dialog open={!!edit} onClose={() => setEdit(null)} title="充值商品" width="max-w-md">
        {edit && (
          <div className="space-y-3">
            <Input label="Key（字母数字 _ . -）" value={edit.item_key ?? ''} disabled={!!edit.title && items.some((i) => i.item_key === edit.item_key)}
                   onChange={(e) => setEdit({ ...edit, item_key: e.target.value })} placeholder="topup_10" />
            <Input label="标题" value={edit.title ?? ''} onChange={(e) => setEdit({ ...edit, title: e.target.value })} placeholder="充值 ¥10" />
            <div className="grid grid-cols-2 gap-3">
              <Input label="售价（分）" type="number" value={String(edit.amount_cents ?? '')} onChange={(e) => setEdit({ ...edit, amount_cents: Number(e.target.value) })} placeholder="1000" />
              <Input label="到账（分）" type="number" value={String(edit.credit_cents ?? '')} onChange={(e) => setEdit({ ...edit, credit_cents: Number(e.target.value) })} placeholder="留空=同售价" />
            </div>
            <Input label="描述（可选）" value={edit.description ?? ''} onChange={(e) => setEdit({ ...edit, description: e.target.value })} />
            <Switch checked={!!edit.is_active} onChange={(v) => setEdit({ ...edit, is_active: v ? 1 : 0 })} label="上架" />
            <div className="flex justify-end gap-2 pt-2">
              <Button variant="secondary" onClick={() => setEdit(null)}>取消</Button>
              <Button onClick={saveItem}>保存</Button>
            </div>
          </div>
        )}
      </Dialog>
    </>
  )
}

function HealthRow({ ok, label, detail }: { ok: boolean; label: string; detail: string }) {
  return (
    <div className="flex items-start gap-2.5">
      {ok
        ? <CheckCircle2 size={14} className="text-ok mt-0.5 flex-shrink-0" />
        : <AlertTriangle size={14} className="text-warn mt-0.5 flex-shrink-0" />}
      <span className="text-xs font-medium w-20 flex-shrink-0">{label}</span>
      <span className="text-xs text-muted min-w-0 flex-1">{detail}</span>
    </div>
  )
}

/** 按标签批量发额度（活动发放）—— 仅台账管理员（自 /billing/overview 迁入）。 */
function GrantByTagCard({ className }: { className?: string }) {
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()
  const { data } = useQuery({
    queryKey: ['billing-tags'],
    queryFn: () => billingMoneyApi.adminTags(),
    staleTime: 30_000,
    retry: false,
  })
  const tags = data?.tags ?? []
  const [tag, setTag] = useState('')
  const [amount, setAmount] = useState('10')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<GrantByTagResult | null>(null)

  const picked = tags.find((t) => t.tag === tag.trim())
  const [confirming, setConfirming] = useState(false)

  const run = () => {
    const name = tag.trim()
    const cents = Math.round(parseFloat(amount) * 100)
    if (!name) { toast({ type: 'error', message: '请填写标签' }); return }
    if (!Number.isFinite(cents) || cents <= 0) { toast({ type: 'error', message: '金额需为正数' }); return }
    setConfirming(true)
  }

  const doGrant = async () => {
    const name = tag.trim()
    const cents = Math.round(parseFloat(amount) * 100)
    setConfirming(false)
    setBusy(true)
    try {
      const r = await billingMoneyApi.grantByTag(name, cents)
      setResult(r)
      toast({ type: 'success', message: `已发放 ${r.granted.length} 个 Pod，跳过 ${r.skipped.length} 个` })
      void qc.invalidateQueries({ queryKey: ['billing-tags'] })
      void qc.invalidateQueries({ queryKey: ['billing-accounts'] })
    } catch (e) {
      toast({ type: 'error', message: e instanceof Error ? e.message : '发放失败' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card data-onboarding-target="billing-grant-tag" padding="lg" className={className}>
      <div className="flex items-center gap-2 mb-1">
        <Coins size={16} className="text-muted" />
        <h2 className="text-title font-semibold">按标签批量发额度</h2>
        <Badge variant="muted">{data?.count ?? 0} 个标签</Badge>
      </div>
      <p className="text-xs text-muted mb-3">
        给同一标签下的所有 Pod 各发一笔额度。只命中「标签匹配、非平台内部、计费开」的组；同一批重放不会重复加钱。
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="w-48">
          <Input label="标签" value={tag} onChange={(e) => setTag(e.target.value)} placeholder="活动X" />
        </div>
        <div className="w-32">
          <Input label="每个 (元)" type="number" value={amount} onChange={(e) => setAmount(e.target.value)} />
        </div>
        <Button size="sm" loading={busy} onClick={run}><Coins size={13} /> 发放</Button>
      </div>

      {tags.length > 0 && (
        <div className="flex flex-wrap gap-1.5 mt-3">
          {tags.slice(0, 12).map((t) => (
            <button
              key={t.tag}
              type="button"
              onClick={() => setTag(t.tag)}
              className={`rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${tag.trim() === t.tag ? 'bg-accent-light text-accent-link' : 'bg-surface-2 text-muted hover:bg-surface-3'}`}
            >
              {t.tag} · {t.count}
            </button>
          ))}
        </div>
      )}

      {picked ? (
        <p className="text-xs text-muted mt-2">
          命中「{picked.tag}」：{picked.count} 个 Pod · 余额合计 {yuan(picked.balance_cents)}
          {picked.internal > 0 && ` · 含内部组 ${picked.internal}（会被跳过）`} · {picked.groups.join('、')}
        </p>
      ) : tag.trim() ? (
        <p className="text-xs text-warn mt-2">没有 Pod 使用这个标签。</p>
      ) : null}

      {result && (
        <div className="mt-3 text-xs space-y-1">
          <p className="text-ok font-medium">已发放 {result.granted.length} 个 · 跳过 {result.skipped.length} 个 · 批次 {result.batch}</p>
          {result.granted.map((g) => (
            <p key={g.group} className="text-muted">
              {g.group} → 余额 {yuan(g.balance_cents)}{g.reused && '（此批已发放过，未重复加钱）'}
            </p>
          ))}
          {result.skipped.map((s) => (
            <p key={s.group} className="text-muted">{s.group} — 跳过：{s.reason}</p>
          ))}
        </div>
      )}

      <ConfirmDialog
        open={confirming}
        onClose={() => setConfirming(false)}
        onConfirm={doGrant}
        title="按标签批量发额度"
        description={`给标签「${tag.trim()}」下 ${picked?.count || '?'} 个 Pod 各发 ${yuan(Math.round(parseFloat(amount) * 100) || 0)}？${(picked?.count ?? 0) === 0 ? '（未找到匹配 Pod，仍会尝试）' : ''}`}
        confirmText="确认发放"
      />
    </Card>
  )
}
