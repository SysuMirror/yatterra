/** Shared IDE navigation, recent workspaces and safe return targets. */
export const LAST_POD_KEY = 'yatterra.ide.lastPod'
export const RECENT_PODS_KEY = 'yatterra.ide.recentPods'
const RECENT_MAX = 5

export interface IdeOrigin {
  pathname: string
  search?: string
  hash?: string
}

export function readRecentPods(): string[] {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(RECENT_PODS_KEY) || '[]')
    if (!Array.isArray(raw)) return []
    return raw.filter((x): x is string => typeof x === 'string' && !!x).slice(0, RECENT_MAX)
  } catch {
    return []
  }
}

export function rememberPod(name: string) {
  if (!name) return
  try {
    const next = [name, ...readRecentPods().filter((n) => n !== name)].slice(0, RECENT_MAX)
    localStorage.setItem(RECENT_PODS_KEY, JSON.stringify(next))
    localStorage.setItem(LAST_POD_KEY, name)
  } catch { /* localStorage 不可用时静默降级 */ }
}

export const podIdePath = (name: string) => `/pods/${encodeURIComponent(name)}/ide`

/** Only same-site, non-IDE routes are valid return targets. */
export function readIdeOrigin(value: unknown): IdeOrigin | null {
  if (!value || typeof value !== 'object') return null
  const candidate = value as Record<string, unknown>
  const pathname = candidate.pathname
  if (typeof pathname !== 'string' || !pathname.startsWith('/') || pathname.startsWith('//')) return null
  if (/^\/ide\/?$/.test(pathname) || /^\/pods\/[^/]+\/ide\/?$/.test(pathname)) return null
  const search = typeof candidate.search === 'string' && candidate.search.startsWith('?') ? candidate.search : ''
  const hash = typeof candidate.hash === 'string' && candidate.hash.startsWith('#') ? candidate.hash : ''
  return { pathname, search, hash }
}

export function originTarget(origin: IdeOrigin): string {
  return `${origin.pathname}${origin.search || ''}${origin.hash || ''}`
}

export function readIdeSearchOrigin(search: string): IdeOrigin | null {
  const from = new URLSearchParams(search).get('ideFrom')
  if (!from) return null
  try {
    const url = new URL(from, 'https://yatterra.invalid')
    return readIdeOrigin({ pathname: url.pathname, search: url.search, hash: url.hash })
  } catch {
    return null
  }
}

export function resolveIdeBack(value: unknown, podName: string, search = ''): string {
  const stateOrigin = readIdeOrigin(value) || readIdeSearchOrigin(search)
  if (stateOrigin) return originTarget(stateOrigin)
  return `/pods/${encodeURIComponent(podName)}`
}

export function podIdeLocation(name: string, origin: IdeOrigin) {
  const valid = readIdeOrigin(origin)
  return {
    pathname: podIdePath(name),
    search: valid ? `?${new URLSearchParams({ ideFrom: originTarget(valid) })}` : '',
    state: { ideOrigin: valid },
  }
}
