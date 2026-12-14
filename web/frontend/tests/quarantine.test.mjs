import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { stripTypeScriptTypes } from 'node:module'

const source = fs.readFileSync(new URL('../src/lib/security/quarantine.ts', import.meta.url), 'utf8')
  .replace("import { api, apiFetch } from '@/api/client'", 'const api = { get: (...args) => globalThis.__quarantineGet(...args) }; const apiFetch = (...args) => globalThis.__quarantineApiFetch(...args);')
const js = stripTypeScriptTypes(source)
const mod = await import(`data:text/javascript;base64,${Buffer.from(js).toString('base64')}`)

test('credential filters are server-side and omit empty values', async () => {
  let called = ''
  globalThis.__quarantineGet = async (url) => { called = url; return { items: [] } }
  await mod.quarantineApi.credentials({ state: 'present', group: 'g', q: 'a b', limit: 20, offset: 40, disposition: '' })
  const params = new URL(called, 'https://test').searchParams
  assert.equal(params.get('state'), 'present')
  assert.equal(params.get('group'), 'g')
  assert.equal(params.get('q'), 'a b')
  assert.equal(params.get('limit'), '20')
  assert.equal(params.get('offset'), '40')
  assert.equal(params.has('disposition'), false)
})

test('linked quarantine effects distinguish drafts, failures and verified isolation', () => {
  assert.equal(mod.quarantineEffectLabel('none'), '隔离未提交/已解除')
  assert.equal(mod.quarantineEffectLabel('pending'), '隔离准备中')
  assert.equal(mod.quarantineEffectLabel('failed'), '隔离失败')
  assert.equal(mod.quarantineEffectLabel('active'), '已隔离生效')
  assert.equal(mod.quarantineEffectTone('none'), 'muted')
  assert.equal(mod.quarantineEffectTone('pending'), 'warn')
  assert.equal(mod.quarantineEffectTone('failed'), 'bad')
  assert.equal(mod.quarantineEffectTone('active'), 'ok')
})

test('draft creation includes exposure and location correlation ids', async () => {
  globalThis.__quarantineGet = async () => ({})
  globalThis.__quarantineApiFetch = undefined
  // createDraft uses api.post; install it through a fresh tiny API facade below.
  const facade = `const api = { post: async (_url, body) => { globalThis.__draftPayload = body; return body } }; const apiFetch = () => {};\n`
  const draftMod = await import(`data:text/javascript;base64,${Buffer.from(stripTypeScriptTypes(facade + source.slice(source.indexOf('export type ExposureState')))).toString('base64')}`)
  await draftMod.quarantineApi.createDraft({ group: 'g', exposure_ids: ['e1'], location_ids: ['l1'], reason: 'test', idempotency_key: 'idem' })
  assert.deepEqual(globalThis.__draftPayload.location_ids, ['l1'])
  assert.deepEqual(globalThis.__draftPayload.exposure_ids, ['e1'])
})

test('only verified active quarantine is labelled effective', () => {
  assert.equal(mod.quarantineStatusLabel({ status: 'active', preview: { blockers: [] } }), '已隔离生效')
  assert.equal(mod.quarantineStatusLabel({ status: 'active', preview: { blockers: ['egress'] } }), 'active')
  assert.equal(mod.quarantineStatusLabel({ status: 'draft', preview: { blockers: [] } }), '草稿')
  assert.equal(mod.quarantineStatusLabel({ status: 'queued', preview: { blockers: [] } }), '等待执行')
  assert.equal(mod.quarantineStatusLabel({ status: 'applying', preview: { blockers: [] } }), '执行中')
  assert.equal(mod.quarantineStatusLabel({ status: 'failed', preview: { blockers: [] } }), '隔离失败')
})
