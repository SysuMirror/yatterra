import test from 'node:test'
import assert from 'node:assert/strict'
import {
  GAP_RESYNC_COOLDOWN_MS, canResyncGap, classifyOutputSeq, createBatcher,
  deadlineExpired, decodeTerminalChunk,
} from '../src/components/terminal/terminalStream.ts'

test('deadline batcher flushes at maxItems and on late timer deadline', () => {
  const batches = []
  const timers = []
  let now = 0
  const schedule = (cb, ms) => {
    const timer = { cb, ms, cancelled: false }
    timers.push(timer)
    return () => { timer.cancelled = true }
  }
  const batcher = createBatcher({
    maxWaitMs: 50, maxItems: 3, now: () => now, schedule,
    flush: (items) => batches.push(items),
  })
  batcher.push(1)
  batcher.push(2)
  assert.deepEqual(batches, [])
  now = 60 // timer was throttled: next push must not wait for it
  batcher.push(3)
  assert.deepEqual(batches, [[1, 2]])
  assert.equal(timers[0].cancelled, true)
  timers[1].cb()
  assert.deepEqual(batches, [[1, 2], [3]])
  batcher.push(4)
  batcher.push(5)
  batcher.push(6) // maxItems
  assert.deepEqual(batches, [[1, 2], [3], [4, 5, 6]])
  batcher.close()
  batcher.push(7)
  assert.deepEqual(batches, [[1, 2], [3], [4, 5, 6]])
})

test('a push inside flush starts a new batch', () => {
  const batches = []
  const batcher = createBatcher({
    maxWaitMs: 20, schedule: () => () => {},
    flush: (items) => {
      batches.push(items)
      if (items[0] === 'a') batcher.push('b')
    },
  })
  batcher.push('a')
  batcher.flush()
  assert.deepEqual(batches, [['a']])
  batcher.flush()
  assert.deepEqual(batches, [['a'], ['b']])
})

test('batcher validates options', () => {
  assert.throws(() => createBatcher({ maxWaitMs: -1, flush: () => {} }))
  assert.throws(() => createBatcher({ maxWaitMs: Infinity, flush: () => {} }))
  assert.throws(() => createBatcher({ maxWaitMs: 1, maxItems: 0, flush: () => {} }))
})

test('sequence classes detect duplicates and gaps', () => {
  assert.equal(classifyOutputSeq(null, 4), 'unsequenced')
  assert.equal(classifyOutputSeq(5, 4), 'accept')
  assert.equal(classifyOutputSeq(4, 4), 'duplicate')
  assert.equal(classifyOutputSeq(3, 4), 'duplicate')
  assert.equal(classifyOutputSeq(6, 4), 'gap')
  assert.equal(classifyOutputSeq(1, -1), 'accept')
})

test('gap resync obeys cooldown and deadline helper is strict', () => {
  assert.equal(canResyncGap(100, -Infinity), true)
  assert.equal(canResyncGap(100, 99), false)
  assert.equal(canResyncGap(1000 + GAP_RESYNC_COOLDOWN_MS - 1, 1000), false)
  assert.equal(canResyncGap(1000 + GAP_RESYNC_COOLDOWN_MS, 1000), true)
  assert.equal(canResyncGap(5000, 1000, 1000), true)
  assert.equal(canResyncGap(5000, 1000, -1), false)
  assert.equal(deadlineExpired(0, 100), false)
  assert.equal(deadlineExpired(100, 99), false)
  assert.equal(deadlineExpired(100, 100), true)
})

test('binary chunks decode through one streaming UTF-8 decoder', () => {
  const decoder = new TextDecoder('utf-8')
  assert.equal(decodeTerminalChunk('legacy string', decoder), 'legacy string')
  assert.equal(decodeTerminalChunk(null, decoder), null)

  const encoded = new TextEncoder().encode('中😀')
  assert.equal(encoded.length, 7)
  // Split inside the 3-byte CJK character and again inside the 4-byte emoji.
  const firstHalf = encoded.buffer.slice(encoded.byteOffset, encoded.byteOffset + 2)
  const secondHalf = encoded.subarray(2, 5)
  const third = encoded.buffer.slice(encoded.byteOffset + 5, encoded.byteOffset + 7)
  assert.equal(decodeTerminalChunk(firstHalf, decoder), '')
  assert.equal(decodeTerminalChunk(secondHalf, decoder), '中')
  assert.equal(decodeTerminalChunk(third, decoder), '😀')

  const padded = new Uint8Array([0, ...new TextEncoder().encode('A'), 0])
  assert.equal(decodeTerminalChunk(padded.subarray(1, 2), decoder), 'A')
})
