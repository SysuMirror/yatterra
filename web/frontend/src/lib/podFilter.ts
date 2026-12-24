/** Pod 列表的纯函数筛选/排序管线（无 React 依赖，可单测）。
 *  搜索走 [[fuzzy]] 的子串+子序列匹配，跨名称/节点/负责人/成员/类型/标签多字段。 */
import { fuzzyFilter } from './fuzzy.ts'

export type SortDir = 'asc' | 'desc' | null

/** 仅声明筛选/排序用到的字段；调用方的 Pod 类型是其超集即可。 */
export interface PodLike {
  name: string
  status: string
  type?: string
  cpu?: string | number
  mem?: string | number
  storage?: string | number
  gpus?: number[]
  owners?: string[]
  members?: string[]
  owner_labels?: string[]
  member_labels?: string[]
  node?: string
  node_effective?: string
  node_actual?: string
  tag?: string | null
  /** effective role（super/admin 处处为 owner）——权限门控用 */
  my_role?: string
  /** 仅显式 owners/members 成员身份；纯隐式时为空 */
  my_role_explicit?: string | null
  /** 展示用角色：显式角色，否则 管理员，否则 唯一 owner 时 负责人 */
  my_role_for_display?: string | null
  code_updated_ts?: number | null
}

export const statusOrder: Record<string, number> = {
  Failed: 0, Pending: 1, Running: 2, Stopped: 3, Succeeded: 4,
}

/** 排序字段 → 取值；空值统一排到最后。 */
export const SORT_FIELDS: Record<string, (p: PodLike) => string | number | null> = {
  name: (p) => p.name,
  status: (p) => statusOrder[p.status] ?? 9,
  node: (p) => p.node_effective ?? p.node ?? '',
  cpu: (p) => toNum(p.cpu),
  mem: (p) => toNum(p.mem),
  gpus: (p) => p.gpus?.length ?? 0,
  storage: (p) => toNum(p.storage),
  code_updated_ts: (p) => p.code_updated_ts ?? null,
  owners: (p) => (p.owner_labels ?? p.owners ?? []).join('、'),
  my_role: (p) => p.my_role_for_display ?? p.my_role ?? '',
}

export const SORT_OPTIONS = [
  { value: '', label: '默认排序' },
  { value: 'name', label: '名称' },
  { value: 'status', label: '状态' },
  { value: 'node', label: '节点' },
  { value: 'code_updated_ts', label: '代码更新' },
  { value: 'cpu', label: 'CPU' },
  { value: 'mem', label: '内存' },
  { value: 'gpus', label: 'GPU 数' },
  { value: 'owners', label: '负责人' },
]

export function toNum(v: string | number | null | undefined): number {
  if (typeof v === 'number') return v
  const n = parseFloat(String(v ?? ''))
  return Number.isFinite(n) ? n : 0
}

/** 用于模糊搜索的字段集合。 */
export function podSearchFields(p: PodLike): (string | number | null | undefined)[] {
  return [
    p.name,
    p.node_effective,
    p.node_actual,
    p.node,
    p.type,
    p.tag,
    ...(p.owner_labels ?? p.owners ?? []),
    ...(p.member_labels ?? p.members ?? []),
  ]
}

/** 「我参与的」= 展示角色为负责人/成员（管理员隐式 owner 不算参与）。 */
export function isPodMine(p: PodLike): boolean {
  return p.my_role_for_display === 'owner' || p.my_role_for_display === 'member'
}

/** 通用比较：字符串 localeCompare，数字相减；null/undefined 恒排最后（与方向无关）。 */
export function compareBy(a: PodLike, b: PodLike, key: string, dir: 1 | -1 = 1): number {
  const get = SORT_FIELDS[key]
  if (!get) return 0
  const av = get(a)
  const bv = get(b)
  if (av == null && bv == null) return 0
  if (av == null) return 1
  if (bv == null) return -1
  const cmp = typeof av === 'string' && typeof bv === 'string' ? av.localeCompare(bv) : (av as number) - (bv as number)
  return dir * cmp
}

export interface PodFilterOptions {
  search?: string
  status?: string
  node?: string
  type?: string
  /** '' | mine | owner | member */
  role?: string
  sortKey?: string | null
  sortDir?: SortDir
}

function roleMatches(p: PodLike, role: string): boolean {
  if (role === 'mine') return isPodMine(p)
  // 角色筛选按「显式成员身份」判定：管理员即便隐式拥有也不该混进「我的」。
  if (role === 'owner') return (p.my_role_explicit ?? p.my_role) === 'owner'
  if (role === 'member') return (p.my_role_explicit ?? p.my_role) === 'member'
  return true
}

/** 筛选(状态/节点/类型/角色) + 模糊搜索 + 排序，全部客户端完成。
 *  有搜索词时按相关度排，否则默认「状态 → 名称」；显式排序最后覆盖。 */
export function filterSortPods<T extends PodLike>(pods: readonly T[], opts: PodFilterOptions): T[] {
  const { search = '', status = '', node = '', type = '', role = '', sortKey = null, sortDir = null } = opts
  let list = pods.slice()
  if (status) list = list.filter((p) => p.status === status)
  if (node) list = list.filter((p) => (p.node_effective ?? p.node) === node)
  if (type) list = list.filter((p) => (p.type ?? (p.gpus?.length ? 'gpu' : 'cpu')) === type)
  if (role) list = list.filter((p) => roleMatches(p, role))

  if (search.trim()) {
    list = fuzzyFilter(search, list, podSearchFields)
  } else {
    list.sort((a, b) =>
      (statusOrder[a.status] ?? 9) - (statusOrder[b.status] ?? 9) || a.name.localeCompare(b.name),
    )
  }
  if (sortKey && sortDir) {
    const dir = sortDir === 'asc' ? 1 : -1
    list.sort((a, b) => compareBy(a, b, sortKey, dir))
  }
  return list
}
