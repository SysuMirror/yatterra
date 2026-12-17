import test from 'node:test'
import assert from 'node:assert/strict'
import { parseRestoreEvent, restoreRetryDelay, restoreStateLabel, RETRYABLE_RESTORE_CODES } from '../src/components/terminal/terminalRestore.ts'

test('parses all restore states and snake_case snapshot metadata', () => {
  assert.deepEqual(parseRestoreEvent({ status: 'restored', snapshot_at: 1700000000, restore_reason: 'pod_restarted' }), {
    state: 'restored', snapshotAt: '1700000000', restoreReason: 'pod_restarted',
  })
  for (const state of ['waiting_pod', 'restoring', 'restore_failed']) {
    assert.equal(parseRestoreEvent({ state })?.state, state)
  }
  assert.equal(parseRestoreEvent({ state: 'attached' }), null)
  assert.equal(parseRestoreEvent(null), null)
})

test('retries Pod startup with exponential backoff capped at ten seconds', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 100].map((n) => restoreRetryDelay(n)), [1000, 2000, 4000, 8000, 10000, 10000])
  assert.equal(restoreRetryDelay(0, true), 0)
  assert.ok(RETRYABLE_RESTORE_CODES.has('POD_NOT_RUNNING'))
  assert.ok(RETRYABLE_RESTORE_CODES.has('RESTORING'))
  assert.ok(!RETRYABLE_RESTORE_CODES.has('FORBIDDEN'))
})

test('restored banner explicitly says processes were not preserved and shows snapshot time', () => {
  assert.equal(restoreStateLabel('restored', '2026-12-15 10:00:00'),
    '已恢复最后画面（进程未保留） · 快照时间 2026-12-15 10:00:00')
  assert.equal(restoreStateLabel('restored', null), '已恢复最后画面（进程未保留）')
})
