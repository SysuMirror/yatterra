import { useEffect, useState } from 'react'
import { keepPreviousData, useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { User, Plus, Trash2, Key, Copy, Search, ShieldCheck, AlertTriangle } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import SectionHeader from '@/components/layout/SectionHeader'
import FilterBar from '@/components/layout/FilterBar'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { AiFormHelper } from '@/components/domain/AiFormHelper'
import { EmptyState } from '@/components/ui/EmptyState'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { DataTable, type Column } from '@/components/ui/DataTable'

/** 响应式列扩展(Z2 DataTable 契约): priority/hideBelow/minWidth/mobileLabel, 旧 DataTable 下为无害多余字段 */
type Col<T> = Column<T> & {
  priority?: 'primary' | 'secondary' | 'tertiary'
  hideBelow?: 'lg' | 'xl'
  minWidth?: number
  mobileLabel?: string | null
}
import { Dialog } from '@/components/ui/Dialog'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { api } from '@/api/client'
import { useToastStore } from '@/stores/toast'
import { useAuth } from '@/hooks/useAuth'

const roleOptions = [
  { value: 'super', label: '超级管理员' },
  { value: 'admin', label: '管理员' },
  { value: 'user', label: '普通用户' },
  { value: 'guest', label: '访客' },
]

export default function Users() {
  const toast = useToastStore((s) => s.add)
  const { hasPerm } = useAuth()
  const qc = useQueryClient()
  const [createOpen, setCreateOpen] = useState(false)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [role, setRole] = useState('user')
  const [resetOpen, setResetOpen] = useState(false)
  const [resetUser, setResetUser] = useState('')
  const [newPassword, setNewPassword] = useState('')
  const [tokenOpen, setTokenOpen] = useState(false)
  const [tokenDesc, setTokenDesc] = useState('')
  const [createdToken, setCreatedToken] = useState('')
  const [search, setSearch] = useState('')
  const [selectedUser, setSelectedUser] = useState<string | null>(null)
  const [deleteUserTarget, setDeleteUserTarget] = useState<string | null>(null)
  const [deleteTokenTarget, setDeleteTokenTarget] = useState<string | null>(null)

  const canManage = hasPerm('admin.users')

  const { data, isLoading } = useQuery<{ current: string; users: any[] }>({
    enabled: canManage,
    queryKey: ['users', search],
    queryFn: () => api.get<any>(`/users${search.trim() ? `?q=${encodeURIComponent(search.trim())}` : ''}`).then(d => ({ current: d.current ?? '', users: d.users ?? d })),
    // 搜索换 key 时保留旧列表,避免输入过程中界面闪空
    placeholderData: keepPreviousData,
  })

  const current = data?.current ?? ''
  const users = data?.users ?? []
  const shownUsers = users
  const picked = shownUsers.find((u: any) => (u.username || u.user) === selectedUser) ?? null

  const createMut = useMutation({
    mutationFn: (d: any) => api.post('/users', d),
    onSuccess: () => { toast({ type: 'success', message: '用户已创建' }); setCreateOpen(false); qc.invalidateQueries({ queryKey: ['users'] }) },
    onError: (e: any) => toast({ type: 'error', message: e.message }),
  })

  const deleteMut = useMutation({
    mutationFn: (u: string) => api.del(`/users/${u}`),
    onSuccess: () => { toast({ type: 'success', message: '用户已删除' }); setDeleteUserTarget(null); qc.invalidateQueries({ queryKey: ['users'] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message || '删除用户失败' }),
  })

  const roleMut = useMutation({
    mutationFn: ({ username, role }: { username: string; role: string }) => api.put(`/users/${username}`, { role }),
    onSuccess: () => { toast({ type: 'success', message: '角色已更新' }); qc.invalidateQueries({ queryKey: ['users'] }) },
    onError: (e: any) => toast({ type: 'error', message: e.message }),
  })

  const resetMut = useMutation({
    mutationFn: ({ username, password }: { username: string; password: string }) => api.put(`/users/${username}`, { password }),
    onSuccess: () => { toast({ type: 'success', message: '密码已重置' }); setResetOpen(false); setNewPassword('') },
    onError: (e: any) => toast({ type: 'error', message: e.message }),
  })

  // API Tokens
  const { data: tokens } = useQuery<any[]>({
    queryKey: ['tokens'],
    queryFn: () => api.get<any>('/tokens').then(d => d.tokens ?? d),
  })

  const tokenCreateMut = useMutation({
    mutationFn: (d: any) => api.post('/tokens', d),
    onSuccess: (res: any) => {
      setCreatedToken(res.token ?? res.key ?? '')
      setTokenDesc('')
      qc.invalidateQueries({ queryKey: ['tokens'] })
    },
    onError: (e: any) => toast({ type: 'error', message: e.message }),
  })

  const tokenDeleteMut = useMutation({
    mutationFn: (id: string) => api.del(`/tokens/${encodeURIComponent(id)}`),
    onSuccess: () => { toast({ type: 'success', message: 'Token 已删除' }); setDeleteTokenTarget(null); qc.invalidateQueries({ queryKey: ['tokens'] }) },
    onError: (e: any) => toast({ type: 'error', message: e?.message || 'Token 删除失败' }),
  })

  const roleKinds = new Set(users.map((u: any) => u.role ?? 'user')).size

  // 折叠默认态下的可见用户行(纯前端 slice,不删数据,点「展开全部」恢复)
  const [rowsExpanded, setRowsExpanded] = useState(false)
  const USERS_LIMIT = 20

  // 详情 rail 默认选中: 数据到位且未手动取消选择时, 默认聚焦首个用户
  useEffect(() => {
    if (canManage && !selectedUser && users.length) {
      setSelectedUser(users[0].username ?? users[0].user)
    }
  }, [users, selectedUser, canManage])
  const visibleUsers = rowsExpanded ? shownUsers : shownUsers.slice(0, USERS_LIMIT)

  return (
    <>
    <PageShell
      archetype="list"
      header={
        <PageHeader title="用户管理" description="系统用户与权限管理" count={users.length ? `${users.length} 人` : undefined} doc={{ section: 'ops', item: 1, label: '用户管理文档' }}>
          {canManage && <>
            <PageAiAssistant page="users" context={users.length > 0 ? `用户总数: ${users.length}, 当前用户: ${data?.current ?? ''}\n${users.map((u: any) => `  ${u.label ?? u.name ?? u.username ?? u} [${u.role ?? '?'}]`).join('\n')}` : '暂无用户数据'} />
            <Button data-onboarding-target="users-create" size="sm" onClick={() => setCreateOpen(true)}><Plus size={14} /> 创建用户</Button>
          </>}
        </PageHeader>
      }
      main={
        <>
          {!canManage && (
            <EmptyState
              icon={<ShieldCheck size={16} />}
              title="无权限查看系统用户"
              description="需要 admin.users 权限。你仍可在下方管理自己的 API Token。"
              className="glass-card p-4 py-6"
            />
          )}

          {/* AI Insight */}
          {canManage && !isLoading && users.length > 0 && (
            <div data-onboarding-target="users-insight" className="glass-card p-4 lg:p-5">
              <AiInsightPanel
                page="users"
                title="用户管理洞察"
                context={`用户总数: ${users.length}, 当前用户: ${data?.current ?? ''}\n角色分布: ${['super','admin','owner','user','guest'].map(r => `${r}=${users.filter((u: any) => (u.role ?? 'user') === r).length}`).join(', ')}\n用户列表:\n${users.map((u: any) => `  ${u.label ?? u.name ?? u.username ?? u} [${u.role ?? '?'}]`).join('\n')}\nAPI Tokens: ${tokens?.length ?? 0} 个`}
              />
            </div>
          )}

          {canManage && <>
            <FilterBar
              stats={[
                { label: '用户', value: users.length },
                { label: '角色', value: roleKinds },
              ]}
            >
              <div data-onboarding-target="users-search" className="flex items-center gap-2 max-w-xl min-w-0 flex-1">
                <Search size={16} className="text-muted flex-shrink-0" />
                <Input aria-label="搜索用户" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="搜索昵称、用户名或 OAuth 身份…" />
              </div>
            </FilterBar>

            <div data-ux="ux-users-desk" className="flex flex-col gap-4 lg:flex-row lg:items-start">
              <div data-onboarding-target="users-table" className="glass-card p-4 min-w-0 flex-1">
                <DataTable
                  columns={[
                    { key: 'username', title: '用户名', sortable: true, minWidth: 220, priority: 'primary', render: (r: any) => {
                      const name = r.username || r.user
                      // 昵称(sse_序号) — 外部登录账号用昵称优先显示; 真实账号移入 title 提示, 避免双名同排截断
                      const shown = r.label || r.display_name || name
                      const isCurrent = name === current
                      return (
                        <div className="flex items-center gap-2" title={name}>
                          <div className={`w-7 h-7 rounded-full flex items-center justify-center ${isCurrent ? 'bg-ok-bg' : 'bg-surface-3'}`}>
                            <User size={14} className={isCurrent ? 'text-ok' : 'text-ink'} />
                          </div>
                          <span className="min-w-0"><span className="font-medium block truncate">{shown}</span></span>
                          {isCurrent && <Badge variant="ok" className="text-[10px] px-1.5 py-0">你</Badge>}
                        </div>
                      )
                    }},
                    { key: 'role', title: '角色', sortable: true, width: 'minmax(150px, auto)', minWidth: 150, priority: 'primary', mobileLabel: '角色', render: (r: any) => (
                      <Select
                        onboardingTarget="users-role"
                        value={r.role}
                        onChange={(v) => roleMut.mutate({ username: r.username || r.user, role: v })}
                        options={roleOptions}
                        className="w-[150px] max-w-full min-w-0"
                      />
                    )},
                    { key: 'actions', title: '', width: '90px', minWidth: 90, render: (r: any) => {
                      const name = r.username || r.user
                      if (name === current) return null
                      return (
                        <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                          <Button data-onboarding-target="users-reset" variant="ghost" size="sm" onClick={() => { setResetUser(name); setNewPassword(''); setResetOpen(true) }} title="重置密码" aria-label="重置密码">
                            <Key size={14} />
                          </Button>
                          <Button data-onboarding-target="users-delete" variant="ghost" size="sm" onClick={() => setDeleteUserTarget(name)} aria-label="删除用户">
                            <Trash2 size={14} />
                          </Button>
                        </div>
                      )
                    }},
                  ]}
                  data={visibleUsers}
                  keyFn={(r: any) => r.user_id || r.username || r.user}
                  onRowClick={(r: any) => setSelectedUser(r.username || r.user)}
                  isRowActive={(r: any) => (r.username || r.user) === selectedUser}
                  empty={
                    <EmptyState
                      icon={<User size={16} />}
                      title="还没有用户"
                      action={canManage ? <Button size="sm" onClick={() => setCreateOpen(true)}><Plus size={14} /> 新建用户</Button> : undefined}
                    />
                  }
                />
                {!rowsExpanded && shownUsers.length > USERS_LIMIT && (
                  <div className="flex items-center justify-center pt-3 border-t border-line/60">
                    <Button variant="ghost" size="sm" onClick={() => setRowsExpanded(true)}>
                      展开全部（{shownUsers.length} 人）
                    </Button>
                  </div>
                )}
              </div>
              <div className="glass-card p-4 lg:w-80">
                {picked ? (
                  <div className="space-y-3 text-sm">
                    <div className="flex items-center gap-2">
                      <div className="w-8 h-8 rounded-full flex items-center justify-center bg-surface-3 border border-line">
                        <User size={15} className="text-muted" />
                      </div>
                      <div className="min-w-0">
                        <h2 className="font-semibold truncate">{picked.label || picked.display_name || picked.username || picked.user}</h2>
                        {(picked.display_name || picked.label) && (picked.username || picked.user) && (
                          <p className="text-xs text-muted truncate">{picked.username || picked.user}</p>
                        )}
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      <span className="text-xs text-muted">角色</span>
                      <Badge variant={picked.role === 'super' ? 'bad' : picked.role === 'admin' ? 'warn' : picked.role === 'guest' ? 'muted' : 'accent'}>
                        {roleOptions.find(o => o.value === (picked.role ?? 'user'))?.label ?? picked.role}
                      </Badge>
                      {(picked.username || picked.user) === current && <Badge variant="ok">当前账号</Badge>}
                    </div>
                    <div className="flex gap-2 border-t border-line pt-3">
                      <Button size="sm" variant="secondary" onClick={() => { setResetUser(picked.username || picked.user); setNewPassword(''); setResetOpen(true) }}><Key size={14} /> 重置密码</Button>
                      {(picked.username || picked.user) !== current && (
                        <Button size="sm" variant="danger" onClick={() => setDeleteUserTarget(picked.username || picked.user)}><Trash2 size={14} /> 删除</Button>
                      )}
                    </div>
                    <button type="button" className="text-xs text-muted hover:text-ink transition-colors" onClick={() => setSelectedUser(null)}>取消选择</button>
                  </div>
                ) : (
                  <EmptyState
                    icon={<User size={16} />}
                    title="未选择用户"
                    description="点击左侧列表查看详情"
                    className="py-6"
                  />
                )}
              </div>
            </div>
          </>}

          {/* API Tokens — 含 users-token 等 onboarding target,保持默认展开 */}
          <SectionHeader
            title="API Token"
            onboardingTarget="users-tokens"
            meta={`${tokens?.length ?? 0} 个`}
            actions={
              <Button data-onboarding-target="users-token" size="sm" onClick={() => { setTokenOpen(true); setCreatedToken(''); setTokenDesc('') }}>
                <Plus size={14} /> 创建
              </Button>
            }
          >
            <DataTable
              columns={[
                { key: 'description', title: '描述', sortable: true, minWidth: 200, priority: 'primary', render: (r: any) => (
                  <span className="font-medium">{r.description || r.name || '-'}</span>
                )},
                { key: 'prefix', title: '前缀', width: '100px', minWidth: 100, hideBelow: 'lg', priority: 'secondary', render: (r: any) => (
                  <code className="text-xs font-mono text-muted">{r.prefix || (r.token ? r.token.slice(0, 8) + '…' : '-')}</code>
                )},
                { key: 'created', title: '创建', sortable: true, minWidth: 140, hideBelow: 'xl', priority: 'secondary', render: (r: any) => (
                  <span className="text-sm text-muted">{r.created_at || r.created || '-'}</span>
                )},
                { key: 'last_used', title: '近用', minWidth: 140, hideBelow: 'xl', priority: 'secondary', render: (r: any) => (
                  <span className="text-sm text-muted">{r.last_used_at || r.last_used || '-'}</span>
                )},
                { key: 'actions', title: '', width: '60px', minWidth: 60, render: (r: any) => (
                  <Button data-onboarding-target="users-token-delete" variant="ghost" size="sm" onClick={() => setDeleteTokenTarget(r.id ?? r.name)}>
                    <Trash2 size={14} />
                  </Button>
                )},
              ]}
              data={tokens ?? []}
              keyFn={(r: any) => r.id ?? r.name}
              empty={<p className="text-sm text-muted text-center py-8">暂无 API Token</p>}
            />
          </SectionHeader>
        </>
      }
    />

    <Dialog open={createOpen} onClose={() => setCreateOpen(false)} title="创建用户">
      <div className="space-y-4">
        <div>
          <Input label="用户名" value={username} onChange={(e) => setUsername(e.target.value)} />
          <div className="mt-1"><AiFormHelper type="general" partial={username} context="创建新用户用户名" onApply={setUsername} /></div>
        </div>
        <Input label="密码" type="password" value={password} onChange={(e) => setPassword(e.target.value)} />
        <Select value={role} onChange={setRole} options={roleOptions.filter(o => o.value !== 'super')} />
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setCreateOpen(false)}>取消</Button>
          <Button onClick={() => createMut.mutate({ username, password, role })} disabled={!username || !password}>创建</Button>
        </div>
      </div>
    </Dialog>

    {/* Reset Password Dialog */}
    <Dialog open={resetOpen} onClose={() => setResetOpen(false)} title={`重置密码 - ${resetUser}`}>
      <div className="space-y-4">
        <Input label="新密码" type="password" value={newPassword} onChange={(e) => setNewPassword(e.target.value)} />
        <p className="text-xs text-muted">重置后需通知用户使用新密码登录</p>
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setResetOpen(false)}>取消</Button>
          <Button onClick={() => resetMut.mutate({ username: resetUser, password: newPassword })} disabled={!newPassword}>确认</Button>
        </div>
      </div>
    </Dialog>

    {/* Delete user confirm */}
    <ConfirmDialog
      open={!!deleteUserTarget}
      onClose={() => setDeleteUserTarget(null)}
      onConfirm={() => deleteUserTarget && deleteMut.mutate(deleteUserTarget)}
      loading={deleteMut.isPending}
      title={`删除用户 ${deleteUserTarget ?? ''}`}
      description="该操作不可撤销，用户将被永久移除。"
    />

    {/* Delete token confirm */}
    <ConfirmDialog
      open={!!deleteTokenTarget}
      onClose={() => setDeleteTokenTarget(null)}
      onConfirm={() => deleteTokenTarget && tokenDeleteMut.mutate(deleteTokenTarget)}
      loading={tokenDeleteMut.isPending}
      title="删除 API Token"
      description="删除后使用该 Token 的应用将立即失去访问权限，该操作不可撤销。"
    />

    {/* Create Token Dialog */}
    <Dialog open={tokenOpen} onClose={() => setTokenOpen(false)} title="创建 API Token">
      <div className="space-y-4">
        {!createdToken ? (
          <>
            <div>
              <Input label="描述" value={tokenDesc} onChange={(e) => setTokenDesc(e.target.value)} placeholder="例如: CI/CD 部署" />
              <div className="mt-1"><AiFormHelper type="general" partial={tokenDesc} context="API Token 描述" onApply={setTokenDesc} /></div>
            </div>
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setTokenOpen(false)}>取消</Button>
              <Button onClick={() => tokenCreateMut.mutate({ name: tokenDesc })} disabled={!tokenDesc}>创建</Button>
            </div>
          </>
        ) : (
          <>
            <p className="text-sm text-muted">Token 已创建，请妥善保存，此值仅显示一次：</p>
            <div className="flex items-center gap-2">
              <code className="flex-1 text-sm font-mono bg-warn/5 border border-warn/20 rounded px-3 py-2 break-all select-all">{createdToken}</code>
              <Button variant="ghost" size="sm" onClick={() => { navigator.clipboard.writeText(createdToken); toast({ type: 'success', message: '已复制' }) }}>
                <Copy size={14} />
              </Button>
            </div>
            <p className="text-xs text-warn flex items-center gap-1"><AlertTriangle size={12} /> 请立即复制，此 Token 仅显示一次</p>
            <div className="flex justify-end">
              <Button onClick={() => setTokenOpen(false)}>关闭</Button>
            </div>
          </>
        )}
      </div>
    </Dialog>
    </>
  )
}

