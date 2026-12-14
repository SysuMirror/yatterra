import { api, apiFetch } from '@/api/client'

export interface QuarantineOptions {
  cpu_minutes?: number
  disable_gpu?: boolean
  deny_egress?: boolean
}
export interface QuarantineDraftInput {
  group: string
  exposure_ids: string[]
  reason: string
  options: QuarantineOptions
}
export interface QuarantineDraft extends QuarantineDraftInput {
  id: string
  generation: number
  status: string
  target?: string
}
export interface Quarantine {
  id: string
  group?: string
  target?: string
  status: string
  generation: number
  reason?: string
  options?: QuarantineOptions
  error?: string
  created_at?: string
  released_at?: string
  drafts?: QuarantineDraft[]
}

export const quarantineApi = {
  credentials: () => api.get<{ items: any[]; summary?: any }>('/security/credentials'),
  createDraft: (input: QuarantineDraftInput) => api.post<QuarantineDraft>('/security/quarantine-drafts', input),
  updateDraft: (id: string, input: Partial<QuarantineDraftInput>) => apiFetch<QuarantineDraft>(`/security/quarantine-drafts/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(input) }),
  confirmDraft: (id: string, generation: number) => api.post<Quarantine>(`/security/quarantine-drafts/${encodeURIComponent(id)}/confirm`, { generation, idempotency_key: crypto.randomUUID(), confirmed: true }),
  list: () => api.get<{ items: Quarantine[] } | Quarantine[]>('/security/quarantines'),
  get: (id: string) => api.get<Quarantine>(`/security/quarantines/${encodeURIComponent(id)}`),
  retry: (id: string) => api.post<Quarantine>(`/security/quarantines/${encodeURIComponent(id)}/retry`, {}),
  release: (id: string, generation: number) => api.post<Quarantine>(`/security/quarantines/${encodeURIComponent(id)}/release`, { generation }),
  podSecurity: (name: string) => api.get<any>(`/security/pods/${encodeURIComponent(name)}/security`),
  podQuarantine: (name: string) => api.get<{ items: Quarantine[] } | Quarantine[]>(`/pods/${encodeURIComponent(name)}/quarantine`),
}
