/**
 * Site configuration — runtime-first with build-time fallbacks.
 *
 * The backend exposes a read-only, non-secret document at
 * `GET /api/site-config`. This module fetches it lazily (once, cached in
 * memory), normalises only the whitelisted public fields, and never throws:
 * if the endpoint is unavailable the UI keeps rendering generic placeholders
 * (`example.com`, derived `*.svc.cluster.local` names, empty node/relay host).
 *
 * Build-time `VITE_*` variables still seed the fallback defaults so static
 * deployments and older bundles keep working. No credentials or secret fields
 * are read from the endpoint — any userinfo embedded in service endpoints is
 * stripped and unknown keys are ignored.
 */

type EnvMap = Record<string, string | undefined>

const env: EnvMap = (() => {
  try {
    const meta = import.meta as unknown as { env?: EnvMap }
    return meta?.env ?? {}
  } catch {
    return {}
  }
})()

export interface SiteConfig {
  domain: string
  public_host: string
  public_scheme: string
  infra_ns: string
  services: Record<string, string>
  ports: Record<string, string>
  default_node: string
  relay_host: string
}

const DEFAULT_DOMAIN = 'example.com'
const DEFAULT_SCHEME = 'https'
const DEFAULT_INFRA_NS = 'platform-infra'
const RETRY_AFTER_MS = 30_000
const FETCH_TIMEOUT_MS = 5_000

/** Service keys accepted from the API; anything else is ignored. */
const SERVICE_KEYS = ['minio', 'mysql', 'redis', 'qdrant', 'postgres', 'clickhouse', 'kafka'] as const
const PORT_KEYS = ['minio', 'mysql', 'redis', 'qdrant', 'qdrant_grpc', 'postgres', 'clickhouse', 'clickhouse_native', 'kafka'] as const
const SERVICE_DNS: Record<string, string> = {
  clickhouse: 'langfuse-clickhouse',
}

function envText(value: string | undefined): string {
  return typeof value === 'string' ? value.trim() : ''
}

function safeHost(value: unknown, max = 253): string {
  const s = typeof value === 'string' ? value.trim() : ''
  if (!s || s.length > max) return ''
  if (/[\s\u0000-\u001f\u007f/@?#]/.test(s)) return ''
  return s
}

function safeNamespace(value: unknown): string {
  const s = typeof value === 'string' ? value.trim() : ''
  if (!s || s.length > 253) return ''
  if (!/^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$/.test(s)) return ''
  return s
}

function safeScheme(value: unknown): string {
  const s = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return s === 'http' || s === 'https' ? s : ''
}

/** Sanitise a service endpoint: never keep credentials or control chars. */
function safeEndpoint(value: unknown): string {
  let s = typeof value === 'string' ? value.trim() : ''
  if (!s || s.length > 512) return ''
  if (/[\s\u0000-\u001f\u007f]/.test(s)) return ''
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) {
    try {
      const u = new URL(s)
      u.username = ''
      u.password = ''
      return u.toString().replace(/\/$/, '')
    } catch {
      return ''
    }
  }
  if (s.includes('@')) s = s.slice(s.lastIndexOf('@') + 1)
  if (!s || /[@\s]/.test(s)) return ''
  return s
}

function parseRelayPorts(raw: unknown): Record<string, string> {
  const out: Record<string, string> = {}
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (!/^[a-z0-9][a-z0-9_-]{0,47}$/i.test(key)) continue
    const num = typeof value === 'number' ? value : Number(String(value ?? '').trim())
    if (Number.isInteger(num) && num > 0 && num <= 65535) out[key] = String(num)
  }
  return out
}

function parseServicePorts(raw: unknown): Record<string, string> {
  const out: Record<string, string> = {}
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out
  const parsed = parseRelayPorts(raw)
  for (const key of PORT_KEYS) {
    if (parsed[key]) out[key] = parsed[key]
  }
  return out
}

function parseReservedSubdomains(raw: unknown): string[] {
  const values = Array.isArray(raw)
    ? raw
    : typeof raw === 'string'
      ? raw.split(',')
      : []
  const out: string[] = []
  for (const item of values) {
    const s = typeof item === 'string' ? item.trim().toLowerCase() : ''
    if (s && s.length <= 63 && /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(s) && !out.includes(s)) out.push(s)
  }
  return out
}

function envRelayPorts(): Record<string, string> {
  const raw = envText(env.VITE_RELAY_PORTS)
  if (!raw) return {}
  try {
    return parseRelayPorts(JSON.parse(raw))
  } catch {
    return {}
  }
}

function envReservedSubdomains(): string[] {
  return parseReservedSubdomains(envText(env.VITE_RESERVED_SUBDOMAINS))
}

function defaultServices(infraNs: string): Record<string, string> {
  const ns = infraNs || DEFAULT_INFRA_NS
  const out: Record<string, string> = {}
  for (const key of SERVICE_KEYS) {
    out[key] = `${SERVICE_DNS[key] ?? key}.${ns}.svc.cluster.local`
  }
  return out
}

const fallbackDomain = safeHost(envText(env.VITE_DOMAIN)) || DEFAULT_DOMAIN
const fallbackScheme = safeScheme(envText(env.VITE_PUBLIC_SCHEME)) || DEFAULT_SCHEME
const fallbackHost = safeHost(envText(env.VITE_PUBLIC_HOST)) || fallbackDomain
const fallbackInfraNs = safeNamespace(envText(env.VITE_INFRA_NS)) || DEFAULT_INFRA_NS
const fallbackDefaultNode = safeHost(envText(env.VITE_DEFAULT_NODE))
const fallbackRelayHost = safeHost(envText(env.VITE_RELAY_HOST))

function buildFallbackConfig(): SiteConfig {
  return {
    domain: fallbackDomain,
    public_host: fallbackHost,
    public_scheme: fallbackScheme,
    infra_ns: fallbackInfraNs,
    services: defaultServices(fallbackInfraNs),
    ports: {},
    default_node: fallbackDefaultNode,
    relay_host: fallbackRelayHost,
  }
}

let currentConfig: SiteConfig = buildFallbackConfig()
let currentRelayPorts: Record<string, string> = envRelayPorts()
let currentReservedSubdomains: string[] = envReservedSubdomains()
let hasFetched = false
let lastAttemptAt = 0
let inflight: Promise<SiteConfig> | null = null
const listeners = new Set<() => void>()

function notify() {
  for (const listener of Array.from(listeners)) {
    try {
      listener()
    } catch {
      /* listeners must never break config updates */
    }
  }
}

function normalizeSiteConfig(raw: unknown): SiteConfig | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const obj = raw as Record<string, unknown>
  const domain = safeHost(obj.domain) || fallbackDomain
  const publicHost = safeHost(obj.public_host) || (safeHost(obj.domain) ? domain : fallbackHost)
  const scheme = safeScheme(obj.public_scheme) || fallbackScheme
  const infraNs = safeNamespace(obj.infra_ns) || fallbackInfraNs
  const services: Record<string, string> = {}
  if (obj.services && typeof obj.services === 'object' && !Array.isArray(obj.services)) {
    const source = obj.services as Record<string, unknown>
    for (const key of SERVICE_KEYS) {
      const endpoint = safeEndpoint(source[key])
      if (endpoint) services[key] = endpoint
    }
  }
  return {
    domain,
    public_host: publicHost,
    public_scheme: scheme,
    infra_ns: infraNs,
    services,
    ports: parseServicePorts(obj.ports),
    default_node: safeHost(obj.default_node),
    relay_host: safeHost(obj.relay_host),
  }
}

function extractExtensions(raw: unknown): { relayPorts: Record<string, string> | null; reserved: string[] | null } {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return { relayPorts: null, reserved: null }
  const obj = raw as Record<string, unknown>
  const relayPorts = obj.relay_ports === undefined ? null : parseRelayPorts(obj.relay_ports)
  const reserved = obj.reserved_subdomains === undefined ? null : parseReservedSubdomains(obj.reserved_subdomains)
  return { relayPorts, reserved }
}

/**
 * Fetch `GET /api/site-config` once and cache the normalised result.
 *
 * Fail-safe: network errors, non-2xx responses, malformed JSON and invalid
 * payloads never throw — the previously cached config (or generic defaults)
 * stays in place. Pass `{ force: true }` to bypass the cache/retry window.
 */
export async function loadSiteConfig(options: { force?: boolean } = {}): Promise<SiteConfig> {
  if (inflight) return inflight
  if (!options.force) {
    if (hasFetched) return currentConfig
    if (Date.now() - lastAttemptAt < RETRY_AFTER_MS) return currentConfig
  }
  if (typeof fetch !== 'function') return currentConfig
  lastAttemptAt = Date.now()
  inflight = (async () => {
    let timer: ReturnType<typeof setTimeout> | null = null
    let controller: AbortController | null = null
    try {
      let signal: AbortSignal | undefined
      if (typeof AbortController !== 'undefined') {
        controller = new AbortController()
        signal = controller.signal
        timer = setTimeout(() => {
          try {
            controller?.abort()
          } catch {
            /* ignore abort errors */
          }
        }, FETCH_TIMEOUT_MS)
      }
      const res = await fetch('/api/site-config', {
        method: 'GET',
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
        signal,
      })
      if (!res || res.ok === false || typeof res.json !== 'function') {
        if (res && res.status === 401) lastAttemptAt = 0
        return currentConfig
      }
      const data: unknown = await res.json()
      const next = normalizeSiteConfig(data)
      if (!next) return currentConfig
      const ext = extractExtensions(data)
      currentConfig = next
      if (ext.relayPorts) currentRelayPorts = { ...ext.relayPorts }
      if (ext.reserved) currentReservedSubdomains = ext.reserved
      hasFetched = true
      notify()
      return currentConfig
    } catch {
      return currentConfig
    } finally {
      if (timer) clearTimeout(timer)
      inflight = null
    }
  })()
  return inflight
}

/** Synchronous snapshot: loaded site config, cached result, or generic fallback. */
export function getSiteConfig(): SiteConfig {
  return currentConfig
}

/** Subscribe as an external store (for React `useSyncExternalStore`). */
export function subscribeSiteConfig(listener: () => void): () => void {
  listeners.add(listener)
  void loadSiteConfig()
  return () => {
    listeners.delete(listener)
  }
}

/** Reset cache/fallback state (tests). */
export function resetSiteConfig(): void {
  currentConfig = buildFallbackConfig()
  currentRelayPorts = envRelayPorts()
  currentReservedSubdomains = envReservedSubdomains()
  hasFetched = false
  lastAttemptAt = 0
  inflight = null
  notify()
}

/* -------------------------------------------------------------------------- */
/*  Backwards-compatible build-time exports                                   */
/* -------------------------------------------------------------------------- */

/** Public relay parent domain fallback, e.g. "example.com". */
export const DOMAIN: string = fallbackDomain

/** Public host for SSH / web entry fallback (usually the same as DOMAIN). */
export const PUBLIC_HOST: string = fallbackHost

/** Scheme for public URLs fallback. */
export const PUBLIC_SCHEME: string = fallbackScheme

/** Build a public URL for a relay port using the current site config. */
export function publicUrl(port?: number | string | null, config: SiteConfig = getSiteConfig()): string {
  const base = `${config.public_scheme}://${config.public_host}`
  return port ? `${base}:${port}` : base
}

/** Build a subdomain URL, e.g. sub("app") → "https://app.example.com". */
export function subdomainUrl(sub: string, config: SiteConfig = getSiteConfig()): string {
  return `${config.public_scheme}://${sub}.${config.domain}`
}

/* -------------------------------------------------------------------------- */
/*  Endpoint helpers                                                          */
/* -------------------------------------------------------------------------- */

function serviceFallbackHost(service: string, infraNs: string): string {
  const ns = infraNs || DEFAULT_INFRA_NS
  const name = SERVICE_DNS[service] ?? service
  return `${name}.${ns}.svc.cluster.local`
}

function endpointHasPort(value: string): boolean {
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(value)) {
    try {
      return Boolean(new URL(value).port)
    } catch {
      return false
    }
  }
  return /:\d+$/.test(value)
}

/**
 * In-cluster endpoint for a named service from site config (or a derived
 * generic `*.svc.cluster.local` fallback). Handles configured values that are
 * host only, host:port, or full URLs; adds a scheme/port when requested.
 */
export function serviceEndpoint(
  service: string,
  options: { port?: number | string | null; scheme?: string; config?: SiteConfig } = {},
): string {
  const config = options.config ?? getSiteConfig()
  let out = config.services[service] || serviceFallbackHost(service, config.infra_ns)
  const scheme = safeScheme(options.scheme)
  if (scheme && !/^[a-z][a-z0-9+.-]*:\/\//i.test(out)) out = `${scheme}://${out}`
  const port = options.port
  if (port !== undefined && port !== null && port !== '' && !endpointHasPort(out)) {
    if (/^[a-z][a-z0-9+.-]*:\/\//i.test(out)) {
      try {
        const u = new URL(out)
        u.port = String(port)
        out = u.toString().replace(/\/$/, '')
      } catch {
        /* leave as-is if unparseable */
      }
    } else {
      out = `${out.replace(/\/+$/, '')}:${port}`
    }
  }
  return out
}

/** Host[:port] form (no scheme) for Python client snippets. */
export function serviceHostPort(service: string, port?: number | string | null, config: SiteConfig = getSiteConfig()): string {
  return serviceEndpoint(service, { port, config }).replace(/^[a-z][a-z0-9+.-]*:\/\//i, '')
}

/** Configured service port with a generic fallback for old bundles. */
export function servicePort(service: string, fallback: number, config: SiteConfig = getSiteConfig()): number {
  const value = Number(config.ports?.[service])
  return Number.isInteger(value) && value > 0 && value <= 65535 ? value : fallback
}

/**
 * Relay-host (`127.0.0.1`) tunnel endpoint for a service. Ports come from the
 * optional `relay_ports` field of site config (or `VITE_RELAY_PORTS` JSON);
 * when unavailable a clearly generic placeholder is shown instead of a real
 * deployment port number.
 */
export function relayEndpoint(key: string, options: { scheme?: string } = {}): string {
  const port = currentRelayPorts[key]
  const base = port ? `127.0.0.1:${port}` : `127.0.0.1:<${key}-relay-port>`
  const scheme = safeScheme(options.scheme)
  return scheme && !/^[a-z][a-z0-9+.-]*:\/\//i.test(base) ? `${scheme}://${base}` : base
}

/** Reserved subdomain list advertised by site config (optional extension). */
export function reservedSubdomains(): string[] {
  return [...currentReservedSubdomains]
}
