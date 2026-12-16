import { api, apiFetch } from '@/api/client'

export type ExposureState = 'present' | 'missing' | 'needs_review'
export type Disposition = 'acknowledged' | 'false_positive' | 'rotated'

export interface CredentialExposure {
  exposure_id: string
  location_id: string
  credential_id: string
  credential_ref: string
  group: string
  scope_kind: string
  scope_name: string
  path: string
  line?: number | null
  key_type: string
  encrypted: boolean
  state: ExposureState
  disposition: Disposition | null
  first_seen: string
  last_seen: string
  missing_since?: string | null
  severity: string
  title: string
  advice: string
  risk: 'context' | 'expected' | 'review'
  risk_label: string
  quarantine_id?: string | null
  quarantine_effect?: string | null
  containment?: unknown
  historical: boolean
  version: number
}

export interface CredentialSummary {
  total: number
  present: number
  missing: number
  needs_review: number
  historical: number
  quarantined: number
  quarantine_failed: number
}

export interface CredentialLocation {
  path: string
  line?: number | null
  scope_kind?: string
  scope_name?: string
  first_seen?: string
  last_seen?: string
  missing_since?: string | null
}

export interface CredentialEvent {
  id?: string
  ts: string
  kind: string
  actor?: string
  detail?: string
  reason?: string
}

export interface CredentialDetail {
  item: CredentialExposure
  locations: CredentialLocation[]
  events: CredentialEvent[]
  evidence: unknown
  coverage?: Record<string, unknown>
}

export interface CredentialFilters {
  state?: string
  disposition?: string
  group?: string
  q?: string
  key_type?: string
  risk?: string
  limit?: number
  offset?: number
}

export interface CredentialCoverage {
  scan_id: string
  scope: string
  started_at: number
  finished_at?: number
  complete: boolean
  truncated: boolean
  files_visited: number
  files_read: number
  skipped_files: number
  detail?: string
}

export interface CredentialPage {
  items: CredentialExposure[]
  summary: CredentialSummary
  coverage: { latest: CredentialCoverage | null; items: CredentialCoverage[] }
  total: number
  limit: number
  offset: number
}

export interface QuarantineOptions {
  cpu_minutes?: number
  disable_gpu?: boolean
  deny_egress?: boolean
  server_policy?: Record<string, unknown>
}

export interface QuarantineDraftInput {
  group: string
  exposure_ids: string[]
  location_ids?: string[]
  reason: string
  idempotency_key: string
}

export interface QuarantineStep {
  step: string
  detail?: string
  ts?: string
}

export interface QuarantinePreview {
  current: Record<string, unknown>
  effective: Record<string, unknown>
  warnings: string[]
  blockers: string[]
  snapshot_hash: string
}

export interface Quarantine {
  id: string
  generation: number
  status: string
  group: string
  reason: string
  options: QuarantineOptions
  error?: string | null
  created_at?: string
  released_at?: string | null
  steps: QuarantineStep[]
  preview: QuarantinePreview
  containment: unknown
  evidence: unknown
  drafts?: QuarantineDraft[]
}

export interface QuarantineDraft {
  id: string
  generation: number
  status: string
  group: string
  reason: string
  exposure_ids: string[]
  options: QuarantineOptions
  preview: QuarantinePreview
  created_at?: string
}

export interface QuarantineList {
  items: Quarantine[]
}

const quarantinePath = (id: string) => `/security/quarantines/${encodeURIComponent(id)}`

export const quarantineApi = {
  credentials: (filters: CredentialFilters = {}) => {
    const params = new URLSearchParams()
    for (const [key, value] of Object.entries(filters)) {
      if (value !== undefined && value !== '') params.set(key, String(value))
    }
    return api.get<CredentialPage>(`/security/credentials?${params.toString()}`)
  },
  scanCredentials: () => api.post<{ started: boolean; error?: string }>('/security/scan', { kinds: ['credentials'] }),
  credential: (id: string) => api.get<CredentialDetail>(`/security/credentials/${encodeURIComponent(id)}`),
  disposition: (id: string, input: { disposition: Disposition; reason: string; expected_version: number; rotated_at?: string }) =>
    api.post<CredentialDetail>(`/security/credentials/${encodeURIComponent(id)}/disposition`, input),
  createDraft: (input: QuarantineDraftInput) => api.post<QuarantineDraft>('/security/quarantine-drafts', input),
  confirmDraft: (id: string, input: { confirmed: true; generation: number; idempotency_key: string; snapshot_hash: string }) =>
    api.post<Quarantine>(`/security/quarantine-drafts/${encodeURIComponent(id)}/confirm`, input),
  list: () => api.get<QuarantineList>('/security/quarantines'),
  get: (id: string) => api.get<Quarantine>(quarantinePath(id)),
  retry: (id: string, reason: string) => api.post<Quarantine>(`${quarantinePath(id)}/retry`, { reason }),
  release: (id: string, generation: number, reason: string) => api.post<Quarantine>(`${quarantinePath(id)}/release`, { generation, reason }),
  podQuarantine: (name: string) => api.get<QuarantineList>(`/pods/${encodeURIComponent(name)}/quarantine`),
}

export function quarantineEffectLabel(effect: string): string {
  if (effect === 'active') return '已隔离生效'
  if (effect === 'pending') return '隔离准备中'
  if (effect === 'failed') return '隔离失败'
  if (effect === 'none') return '隔离未提交/已解除'
  return '隔离状态未知'
}

export function quarantineEffectTone(effect: string): 'ok' | 'warn' | 'bad' | 'muted' {
  if (effect === 'active') return 'ok'
  if (effect === 'failed') return 'bad'
  if (effect === 'pending') return 'warn'
  return 'muted'
}

/** The backend's verified state is authoritative; a draft is never shown as isolated. */
export function isVerifiedActive(q: Pick<Quarantine, 'status' | 'preview'>): boolean {
  return q.status === 'active' && q.preview?.blockers?.length === 0
}

export function quarantineStatusLabel(q: Pick<Quarantine, 'status' | 'preview'>): string {
  if (isVerifiedActive(q)) return '已隔离生效'
  if (q.status === 'failed') return '隔离失败'
  if (q.status === 'draft' || q.status === 'queued' || q.status === 'applying') return q.status === 'draft' ? '草稿' : q.status === 'queued' ? '等待执行' : '执行中'
  if (q.status === 'released') return '已解除'
  return q.status
}
