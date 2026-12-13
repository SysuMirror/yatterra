import test from 'node:test'
import assert from 'node:assert/strict'
import { decodeOsc52 } from '../src/components/terminal/terminalClipboard.ts'

const encode = (text) => Buffer.from(text, 'utf8').toString('base64')

test('decodes clipboard and selection-prefixed OSC52 payloads', () => {
  assert.equal(decodeOsc52(`c;${encode('中文 😀')}`), '中文 😀')
  assert.equal(decodeOsc52(`0c;${encode('selected')}`), 'selected')
})

test('rejects queries, malformed base64 and unsupported targets', () => {
  assert.equal(decodeOsc52('c;?'), null)
  assert.equal(decodeOsc52('c;%%%'), null)
  assert.equal(decodeOsc52('c;YQ'), null)
  assert.equal(decodeOsc52(`x;${encode('text')}`), null)
  assert.equal(decodeOsc52(`c;${Buffer.from([0xff]).toString('base64')}`), null)
})

test('bounds clipboard payloads', () => {
  assert.equal(decodeOsc52(`c;${'A'.repeat(1024 * 1024 * 2 + 4)}`), null)
})
