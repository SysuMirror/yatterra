import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { stripTypeScriptTypes } from 'node:module'

const source = fs.readFileSync(new URL('../src/lib/site.ts', import.meta.url), 'utf8')
const js = stripTypeScriptTypes(source)
const mod = await import(`data:text/javascript;base64,${Buffer.from(js).toString('base64')}`)

const originalFetch = globalThis.fetch

function stubFetch(handler) {
  let calls = 0
  globalThis.fetch = async (url, options) => {
    calls += 1
    return handler(url, options)
  }
  return () => calls
}

test.afterEach(() => {
  globalThis.fetch = originalFetch
  mod.resetSiteConfig()
})

test('uses generic fallback defaults without throwing when the endpoint fails', async () => {
  stubFetch(async () => { throw new Error('network down') })
  const cfg = await mod.loadSiteConfig({ force: true })
  assert.equal(cfg.domain, 'example.com')
  assert.equal(cfg.public_host, 'example.com')
  assert.equal(cfg.public_scheme, 'https')
  assert.equal(cfg.infra_ns, 'platform-infra')
  assert.equal(cfg.default_node, '')
  assert.equal(cfg.relay_host, '')
  assert.equal(mod.getSiteConfig().domain, 'example.com')
})

test('fetches /api/site-config, caches it and only keeps whitelisted public fields', async () => {
  const calls = stubFetch(async (url, options) => {
    assert.equal(url, '/api/site-config')
    assert.equal(options.method, 'GET')
    assert.equal(options.credentials, 'same-origin')
    return {
      ok: true,
      json: async () => ({
        domain: 'site.test',
        public_host: 'edge.site.test',
        public_scheme: 'http',
        infra_ns: 'infra-ns',
        services: {
          minio: 'http://user:secret@minio.infra-ns.svc.cluster.local:9000',
          mysql: 'mysql.infra-ns.svc.cluster.local',
          redis: 'redis.infra-ns.svc.cluster.local',
          qdrant: 'qdrant.infra-ns.svc.cluster.local',
          password: 'must-not-leak',
        },
        default_node: 'node-a',
        relay_host: 'relay.site.test',
        ports: { mysql: 3307, qdrant_grpc: 6334, bad: 70000 },
        relay_ports: { mysql: 25006, bad: 99999 },
        reserved_subdomains: ['www', 'Cloud', 'bad prefix'],
        secret: 'top-secret',
        mysql_root_password: 'root-secret',
      }),
    }
  })
  const cfg = await mod.loadSiteConfig()
  assert.equal(calls(), 1)
  assert.equal(cfg.domain, 'site.test')
  assert.equal(cfg.public_host, 'edge.site.test')
  assert.equal(cfg.public_scheme, 'http')
  assert.equal(cfg.infra_ns, 'infra-ns')
  assert.equal(cfg.default_node, 'node-a')
  assert.equal(cfg.relay_host, 'relay.site.test')
  assert.deepEqual(cfg.ports, { mysql: '3307', qdrant_grpc: '6334' })
  assert.equal(cfg.services.minio, 'http://minio.infra-ns.svc.cluster.local:9000')
  assert.equal('password' in cfg.services, false)
  assert.deepEqual(Object.keys(cfg).sort(), [
    'default_node', 'domain', 'infra_ns', 'ports', 'public_host', 'public_scheme', 'relay_host', 'services',
  ].sort())
  assert.equal('secret' in cfg, false)
  assert.equal('mysql_root_password' in cfg, false)
  assert.equal(JSON.stringify(cfg).includes('top-secret'), false)
  assert.equal(JSON.stringify(cfg).includes('root-secret'), false)
  assert.equal(JSON.stringify(cfg).includes(':secret@'), false)
  assert.equal(mod.relayEndpoint('mysql'), '127.0.0.1:25006')
  assert.equal(mod.relayEndpoint('qdrant'), '127.0.0.1:<qdrant-relay-port>')
  assert.deepEqual(mod.reservedSubdomains(), ['www', 'cloud'])

  // Cached: repeated calls do not hit the network again.
  await mod.loadSiteConfig()
  assert.equal(calls(), 1)
})

test('keeps the last good config when a later refresh fails', async () => {
  let mode = 'ok'
  stubFetch(async () => {
    if (mode === 'fail') throw new Error('down')
    return { ok: true, json: async () => ({ domain: 'cached.test', public_host: 'cached.test' }) }
  })
  await mod.loadSiteConfig({ force: true })
  assert.equal(mod.getSiteConfig().domain, 'cached.test')
  mode = 'fail'
  const cfg = await mod.loadSiteConfig({ force: true })
  assert.equal(cfg.domain, 'cached.test')
  assert.equal(mod.getSiteConfig().public_host, 'cached.test')
})

test('handles non-2xx and malformed payloads with generic fallback', async () => {
  stubFetch(async () => ({ ok: false, status: 404, json: async () => ({ domain: 'bad.test' }) }))
  let cfg = await mod.loadSiteConfig({ force: true })
  assert.equal(cfg.domain, 'example.com')

  mod.resetSiteConfig()
  stubFetch(async () => ({ ok: true, json: async () => 'not-an-object' }))
  cfg = await mod.loadSiteConfig({ force: true })
  assert.equal(cfg.domain, 'example.com')
})

test('builds public URLs and service endpoints from the active config', async () => {
  mod.resetSiteConfig()
  stubFetch(async () => ({
    ok: true,
    json: async () => ({
      domain: 'example.org',
      public_host: 'example.org',
      public_scheme: 'https',
      infra_ns: 'shared',
      services: {
        minio: 'http://minio.shared.svc.cluster.local:9000',
        mysql: 'mysql.shared.svc.cluster.local',
      },
    }),
  }))
  await mod.loadSiteConfig({ force: true })
  const cfg = mod.getSiteConfig()
  assert.equal(mod.publicUrl(23001, cfg), 'https://example.org:23001')
  assert.equal(mod.subdomainUrl('app', cfg), 'https://app.example.org')
  assert.equal(mod.serviceEndpoint('minio', { port: 9000, scheme: 'http', config: cfg }), 'http://minio.shared.svc.cluster.local:9000')
  assert.equal(mod.serviceEndpoint('mysql', { port: 3306, config: cfg }), 'mysql.shared.svc.cluster.local:3306')
  assert.equal(mod.serviceEndpoint('redis', { port: 6379, config: cfg }), 'redis.shared.svc.cluster.local:6379')
  assert.equal(mod.serviceHostPort('mysql', 3306, cfg), 'mysql.shared.svc.cluster.local:3306')
})

test('relay endpoints use generic placeholders until configured', () => {
  mod.resetSiteConfig()
  assert.equal(mod.relayEndpoint('mysql'), '127.0.0.1:<mysql-relay-port>')
  assert.equal(mod.relayEndpoint('qdrant', { scheme: 'http' }), 'http://127.0.0.1:<qdrant-relay-port>')
})
