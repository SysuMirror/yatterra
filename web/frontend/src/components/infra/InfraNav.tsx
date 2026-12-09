import { NavLink, useLocation } from 'react-router'
import { useAuth } from '@/hooks/useAuth'
import { cn } from '@/lib/cn'

const ITEMS: { to: string; label: string; perm?: string; end?: boolean; active?: (search: string) => boolean }[] = [
  { to: '/infra', label: '总览', end: true, perm: 'infra.host.view' },
  { to: '/infra/host', label: '机器', perm: 'infra.host.view', active: (search) => new URLSearchParams(search).get('tab') !== 'fleet' },
  { to: '/infra/gpu', label: '加速器', perm: 'infra.host.view' },
  { to: '/infra/host?tab=fleet', label: '对比', perm: 'infra.host.view', active: (search) => new URLSearchParams(search).get('tab') === 'fleet' },
  { to: '/infra/storage', label: '存储', perm: 'infra.storage.read' },
  { to: '/infra/databases', label: '数据库', perm: 'infra.db.read' },
  { to: '/infra/proxy', label: '子域名', perm: 'infra.proxy' },
]

/** Shared child nav so infra pages stay nested under one section. */
export default function InfraNav() {
  const { hasPerm } = useAuth()
  const { search } = useLocation()
  // 切 机器/对比 tab 时保留 machine 参数(替代已删除的 HostTabRow),
  // 否则从远程机器详情点「机器」会被踢回本机。
  const machine = new URLSearchParams(search).get('machine')
  const keepMachine = machine && machine !== 'local' ? `?machine=${machine}` : ''
  const items = ITEMS.filter((item) => !item.perm || hasPerm(item.perm) || hasPerm('*'))
  return (
    <nav data-ux="ux-infra-nav" aria-label="基础设施" className="mb-4 flex flex-wrap gap-1" data-sticky="ux-infra-sticky">
      {items.map((item) => (
        <NavLink
          key={item.to}
          to={item.to === '/infra/host' ? '/infra/host' + keepMachine
            : item.to === '/infra/host?tab=fleet' ? '/infra/host?tab=fleet' + (keepMachine ? `&machine=${machine}` : '')
            : item.to}
          end={item.end}
          className={({ isActive }) => cn(
            'inline-flex items-center rounded-md px-2.5 py-1 text-xs',
            isActive && (item.active ? item.active(search) : true) ? 'bg-accent/15 text-accent font-medium' : 'text-muted hover:bg-black/[0.04]',
          )}
        >
          {item.label}
        </NavLink>
      ))}
    </nav>
  )
}
