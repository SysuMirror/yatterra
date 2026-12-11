import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { api } from '@/api/client'

/** 威胁地图默认统计窗口：ops 概览卡与 /threat-map 页保持同一口径。 */
export const THREAT_WINDOW_DEFAULT = '3d'

/** 审计动作 → Badge 变体（ops 概览与审计页共用）。 */
export function actionVariant(action: string): 'bad' | 'ok' | 'accent' | 'muted' {
  const a = action.toLowerCase()
  if (a.includes('fail') || a.includes('delete') || a.includes('remove')) return 'bad'
  if (a.includes('create') || a.includes('start') || a.includes('mkdir')) return 'ok'
  if (a.includes('login') || a.includes('update') || a.includes('stop')) return 'accent'
  return 'muted'
}

/** 时间范围 → /audit 的 since ISO 参数。 */
export function sinceParam(range: string): string | undefined {
  if (range === 'today') {
    const d = new Date(); d.setHours(0, 0, 0, 0); return d.toISOString()
  }
  if (range === '7d') {
    const d = new Date(); d.setDate(d.getDate() - 7); return d.toISOString()
  }
  return undefined
}

export interface AuditQueryOpts {
  actor?: string
  action?: string
  /** '' 全部 / 'today' 今天 / '7d' 最近 7 天 */
  dateRange?: string
  /** 条数上限（audit 页用） */
  limit?: string
  /** 每页条数（ops 概览摘要用） */
  perPage?: number
}

/** /audit 查询共享 hook：审计页全参数化，ops 概览走 { perPage, dateRange } 摘要。 */
export function useAuditQuery(opts: AuditQueryOpts = {}) {
  const { actor = '', action = '', dateRange = '', limit, perPage } = opts
  return useQuery<any>({
    queryKey: ['audit', { actor, action, dateRange, limit, perPage }],
    queryFn: () => {
      const params = new URLSearchParams()
      if (actor) params.set('actor', actor)
      if (action) params.set('action', action)
      if (limit) params.set('limit', limit)
      if (perPage) params.set('per_page', String(perPage))
      const since = sinceParam(dateRange)
      if (since) params.set('since', since)
      return api.get(`/audit?${params}`)
    },
    staleTime: 10_000,
    // 搜索/筛选换 key 时保留旧数据,避免输入过程中界面闪空
    placeholderData: keepPreviousData,
  })
}

/** 威胁地图摘要共享 hook：window 参数化，默认与 /threat-map 页同为 3d。 */
export function useThreatSummary(window: string = THREAT_WINDOW_DEFAULT) {
  return useQuery<any>({
    queryKey: ['threat-summary', window],
    queryFn: () => api.get<any>(`/threat-map?window=${window}`).then((d: any) => ({
      attacks: d?.stats?.total_attacks ?? d?.attacks?.length ?? 0,
      banned: d?.stats?.total_banned ?? 0,
      normal: d?.stats?.total_normal ?? 0,
    })).catch(() => ({ attacks: 0, banned: 0, normal: 0 })),
    staleTime: 30_000,
  })
}
