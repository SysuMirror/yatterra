/**
 * Service-worker cache names and cleanup policy, kept pure for unit tests.
 *
 * Workbox precache/runtime caches are owned by Workbox (cleanupOutdatedCaches
 * handles old revisions). Only our own versioned app caches are pruned here.
 */
export const APP_SHELL_URL = '/index.html'
export const STATIC_CACHE = 'yatterra-static-v3'
export const STATIC_RUNTIME_CACHE = 'yatterra-static-runtime-v1'

const ACTIVE_APP_CACHES = new Set([STATIC_CACHE, STATIC_RUNTIME_CACHE])

export function staleAppCacheNames(names: readonly string[]): string[] {
  return names.filter((name) => name.startsWith('yatterra-') && !ACTIVE_APP_CACHES.has(name))
}
