import test from 'node:test'
import assert from 'node:assert/strict'
import { fuzzyMatch, fuzzyFilter, scoreTerm } from '../src/lib/fuzzy.ts'

test('substring hits rank above subsequence hits', () => {
  const sub = scoreTerm('pod', 'mypod')
  const seq = scoreTerm('pd', 'mypod') // 跳过字符
  assert.ok(sub != null && seq != null)
  assert.ok(sub < seq, '子串命中应比子序列命中更相关')
})

test('prefix substring scores best', () => {
  assert.equal(scoreTerm('my', 'mypod'), 0)
  assert.ok(scoreTerm('my', 'x-mypod') > 0)
})

test('subsequence matches with gaps, rejects out-of-order', () => {
  assert.ok(scoreTerm('gpu', 'my-gpu-pod') != null)
  assert.ok(scoreTerm('goup', 'gpu') == null, '字符顺序不符应不命中')
})

test('empty query matches everything with score 0', () => {
  assert.equal(fuzzyMatch('', ['anything']), 0)
  assert.equal(fuzzyMatch('   ', ['anything']), 0)
})

test('multi-term query is AND across fields', () => {
  // 两个词各落在不同字段上也算命中
  const fields = ['mypod', 'wz8', 'alice']
  assert.ok(fuzzyMatch('mypod alice', fields) != null)
  assert.ok(fuzzyMatch('mypod bob', fields) == null, '缺任一词则不命中')
})

test('fuzzyMatch is case-insensitive and null-safe', () => {
  assert.ok(fuzzyMatch('WZ8', ['wz8-node']) != null)
  assert.equal(fuzzyMatch('x', [null, undefined, '']), null)
})

test('fuzzyFilter drops non-matches and sorts by relevance', () => {
  const pods = [
    { name: 'xgp' },      // 无 u —— 不命中
    { name: 'g-p-u' },    // 子序列,命中有跳字符
    { name: 'gpu' },      // 前缀子串,最相关
  ]
  const out = fuzzyFilter('gpu', pods, (p) => [p.name])
  assert.deepEqual(out.map((p) => p.name), ['gpu', 'g-p-u'])
})
