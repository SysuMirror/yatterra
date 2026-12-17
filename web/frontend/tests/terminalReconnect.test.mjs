import test from 'node:test'
import assert from 'node:assert/strict'
import {
  attachReconnectDelay, socketReconnectDelay, snapshotLastSeq, outputSeq,
  resetSnapshotWrite, isRetryableDetach, isPermanentTerminalError,
  shouldAttachOnResume, ATTACH_WATCHDOG_MS, STABLE_RESET_MS,
} from '../src/components/terminal/terminalReconnect.ts'

test('socket backoff doubles from 1s and caps at 15s with +/-20% jitter', () => {
  assert.equal(socketReconnectDelay(0, () => 0), 800)
  assert.equal(socketReconnectDelay(0, () => 1), 1200)
  assert.equal(socketReconnectDelay(1, () => 0.5), 2000)
  assert.equal(socketReconnectDelay(100, () => 0.5), 15000)
})

test('app attach backoff starts at 500ms and caps at 5s', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 100].map((n) => attachReconnectDelay(n, () => 0.5)), [500, 1000, 2000, 4000, 5000, 5000])
  assert.equal(ATTACH_WATCHDOG_MS, 10000)
  assert.equal(STABLE_RESET_MS, 30000)
})

test('only numeric snapshot sequences are honored', () => {
  assert.equal(snapshotLastSeq(42), 42)
  for (const value of ['42', undefined, null, NaN, Infinity]) assert.equal(snapshotLastSeq(value), null)
  assert.equal(outputSeq('9'), null)
  assert.equal(outputSeq(9), 9)
})

test('snapshot reset and content are one atomic write', () => {
  assert.equal(resetSnapshotWrite('screen'), '\x1bcscreen')
  assert.equal(resetSnapshotWrite(undefined), '\x1bc')
})

test('disconnect detaches retry while explicit closure is final', () => {
  assert.ok(isRetryableDetach('disconnect'))
  assert.ok(isRetryableDetach('transport'))
  for (const reason of ['closed', 'gone', 'lost', 'detached', undefined]) assert.ok(!isRetryableDetach(reason))
  for (const code of ['FORBIDDEN', 'NOT_FOUND', 'SESSION_GONE', 'RATE_LIMITED']) assert.ok(isPermanentTerminalError(code))
  assert.ok(!isPermanentTerminalError('TRANSPORT_ERROR'))
})

test('a clean attached tab does not duplicate attach on visibility resume', () => {
  assert.equal(shouldAttachOnResume(true), false)
  assert.equal(shouldAttachOnResume(false), true)
})
