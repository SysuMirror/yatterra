import test from 'node:test'
import assert from 'node:assert/strict'
import { filterSortPods, isPodMine, compareBy } from '../src/lib/podFilter.ts'

const pods = [
  { name: 'alpha', status: 'Running', type: 'cpu', gpus: [], my_role_explicit: 'owner', my_role_for_display: 'owner' },
  { name: 'beta', status: 'Failed', type: 'gpu', gpus: [0], my_role_explicit: 'member', my_role_for_display: 'member' },
  { name: 'gamma', status: 'Running', type: 'cpu', gpus: [], my_role_explicit: null, my_role_for_display: 'admin' },
  { name: 'zeta', status: 'Stopped', gpus: [], my_role_explicit: null, my_role_for_display: null },
]
const names = (list) => list.map((p) => p.name)

test('default order is status priority then name', () => {
  // Failed(0) < Running(2) < Stopped(3); 同为 Running 按名称 alpha<gamma
  assert.deepEqual(names(filterSortPods(pods, {})), ['beta', 'alpha', 'gamma', 'zeta'])
})

test('status filter narrows the list', () => {
  assert.deepEqual(names(filterSortPods(pods, { status: 'Running' })), ['alpha', 'gamma'])
})

test('type filter treats gpu inferred from gpus length, else cpu', () => {
  assert.deepEqual(names(filterSortPods(pods, { type: 'gpu' })), ['beta'])
  assert.deepEqual(names(filterSortPods(pods, { type: 'cpu' })), ['alpha', 'gamma', 'zeta'])
})

test('node filter matches effective placement', () => {
  const withNode = pods.map((p, i) => ({ ...p, node_effective: i < 2 ? 'wz8' : 'spark' }))
  assert.deepEqual(names(filterSortPods(withNode, { node: 'spark' })), ['gamma', 'zeta'])
})

test('role filter uses explicit membership (admin implicit owner excluded)', () => {
  assert.deepEqual(names(filterSortPods(pods, { role: 'owner' })), ['alpha'])
  assert.deepEqual(names(filterSortPods(pods, { role: 'member' })), ['beta'])
  assert.deepEqual(names(filterSortPods(pods, { role: 'mine' })), ['beta', 'alpha'])
  assert.equal(isPodMine(pods[2]), false, '管理员隐式拥有不算「我参与的」')
})

test('explicit sort overrides the default order, both directions', () => {
  assert.deepEqual(names(filterSortPods(pods, { sortKey: 'name', sortDir: 'asc' })), ['alpha', 'beta', 'gamma', 'zeta'])
  assert.deepEqual(names(filterSortPods(pods, { sortKey: 'name', sortDir: 'desc' })), ['zeta', 'gamma', 'beta', 'alpha'])
  assert.deepEqual(names(filterSortPods(pods, { sortKey: 'gpus', sortDir: 'desc' }))[0], 'beta')
})

test('null/undefined sort values always land last, regardless of direction', () => {
  const withTs = pods.map((p, i) => ({ ...p, code_updated_ts: i === 0 ? 100 : null }))
  // alpha 有值恒在前；其余全空值按原序留在后
  assert.deepEqual(names(filterSortPods(withTs, { sortKey: 'code_updated_ts', sortDir: 'asc' })), ['alpha', 'beta', 'gamma', 'zeta'])
  assert.deepEqual(names(filterSortPods(withTs, { sortKey: 'code_updated_ts', sortDir: 'desc' })), ['alpha', 'beta', 'gamma', 'zeta'])
})

test('fuzzy search matches across fields and ranks by relevance', () => {
  const data = [
    { name: 'trainer', status: 'Running', owner_labels: ['bob'] },
    { name: 'x', status: 'Running', node_effective: 'gpu-node' },
  ]
  assert.deepEqual(names(filterSortPods(data, { search: 'train' })), ['trainer'])
  assert.deepEqual(names(filterSortPods(data, { search: 'gpu node' })), ['x'])
  assert.deepEqual(names(filterSortPods(data, { search: 'bob' })), ['trainer'])
})

test('compareBy places nulls last and honours direction', () => {
  const a = { name: 'a', status: 'Running', code_updated_ts: 1 }
  const b = { name: 'b', status: 'Running', code_updated_ts: null }
  assert.equal(compareBy(a, b, 'code_updated_ts', 1), -1)
  assert.equal(compareBy(a, b, 'code_updated_ts', -1), -1, '空值恒排后：方向不影响空值位置')
})
