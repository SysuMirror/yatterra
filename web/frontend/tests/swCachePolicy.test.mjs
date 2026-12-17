import test from 'node:test'
import assert from 'node:assert/strict'
import {
  APP_SHELL_URL, STATIC_CACHE, STATIC_RUNTIME_CACHE, staleAppCacheNames,
} from '../src/lib/sw-cache-policy.ts'

test('only obsolete versioned app caches are pruned', () => {
  assert.equal(APP_SHELL_URL, '/index.html')
  const names = [
    'workbox-precache-v2-https://cloud.ssemarket.cn/',
    'workbox-runtime-https://cloud.ssemarket.cn/',
    STATIC_CACHE,
    STATIC_RUNTIME_CACHE,
    'yatterra-static-v2',
    'yatterra-navigation-v2',
    'someone-else-cache',
  ]
  assert.deepEqual(
    staleAppCacheNames(names),
    ['yatterra-static-v2', 'yatterra-navigation-v2'],
  )
})

test('current static cache names survive activation', () => {
  assert.ok(!staleAppCacheNames([STATIC_CACHE, STATIC_RUNTIME_CACHE]).includes(STATIC_CACHE))
  assert.ok(!staleAppCacheNames([STATIC_CACHE, STATIC_RUNTIME_CACHE]).includes(STATIC_RUNTIME_CACHE))
})
