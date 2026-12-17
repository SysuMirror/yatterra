import test from 'node:test'
import assert from 'node:assert/strict'
import { decodeOsc52, writeClipboard } from '../src/components/terminal/terminalClipboard.ts'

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

test('copies through the async Clipboard API when allowed', async () => {
  const originalNavigator = globalThis.navigator
  let copied = ''
  Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText: async (text) => { copied = text } } }, configurable: true })
  try {
    await writeClipboard('terminal output')
    assert.equal(copied, 'terminal output')
  } finally {
    Object.defineProperty(globalThis, 'navigator', { value: originalNavigator, configurable: true })
  }
})

test('falls back to a temporary selection when Clipboard API is denied', async () => {
  const originalNavigator = globalThis.navigator
  const originalDocument = globalThis.document
  let selected = ''
  let removed = false
  Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText: async () => { throw new Error('denied') } } }, configurable: true })
  Object.defineProperty(globalThis, 'document', { value: {
    body: { appendChild() {} },
    createElement: () => ({
      value: '', setAttribute() {}, select() { selected = this.value },
      remove() { removed = true },
      style: {},
    }),
    execCommand: (command) => command === 'copy',
  }, configurable: true })
  try {
    await writeClipboard('fallback output')
    assert.equal(selected, 'fallback output')
    assert.equal(removed, true)
  } finally {
    Object.defineProperty(globalThis, 'navigator', { value: originalNavigator, configurable: true })
    Object.defineProperty(globalThis, 'document', { value: originalDocument, configurable: true })
  }
})
