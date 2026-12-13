import { api } from './client'

/** Records are intentionally open: the maintenance service adds fields incrementally. */
export type MaintenanceRecord = Record<string, any>
export type MaintenanceMode = 'pause' | 'observe' | 'auto'
export interface MaintenanceEvent { id?: string | number; type?: string; event?: string; data?: unknown; [key: string]: unknown }

const base = '/maintenance'
const unwrap = <T>(data: any, key: string): T => (Array.isArray(data) ? data : data?.[key] ?? data) as T
const enc = encodeURIComponent

export const maintenanceApi = {
  overview: () => api.get<MaintenanceRecord>(`${base}/overview`),
  incidents: () => api.get<any>(`${base}/incidents`).then(d => unwrap<MaintenanceRecord[]>(d, 'incidents')),
  incident: (id: string) => api.get<MaintenanceRecord>(`${base}/incidents/${enc(id)}`),
  runs: () => api.get<any>(`${base}/runs`).then(d => unwrap<MaintenanceRecord[]>(d, 'runs')),
  harnesses: () => api.get<any>(`${base}/harnesses`).then(d => unwrap<MaintenanceRecord[]>(d, 'harnesses')),
  policy: () => api.get<MaintenanceRecord>(`${base}/policy`),
  setMode: (mode: MaintenanceMode) => api.post<MaintenanceRecord>(`${base}/control`, { mode }),
  investigate: (id: string) => api.post<MaintenanceRecord>(`${base}/incidents/${enc(id)}/investigate`),
  retry: (id: string) => api.post<MaintenanceRecord>(`${base}/incidents/${enc(id)}/retry`),
  resolve: (id: string, reason: string) => api.post<MaintenanceRecord>(`${base}/incidents/${enc(id)}/resolve`, { reason }),
  suppress: (id: string, seconds = 86400, reason = '') => api.post<MaintenanceRecord>(`${base}/incidents/${enc(id)}/suppress`, { seconds, reason }),
  activate: (name: string, revision: string | number) => api.post<MaintenanceRecord>(`${base}/harnesses/${enc(name)}/activate`, { revision }),
  retire: (name: string, revision: string | number) => api.post<MaintenanceRecord>(`${base}/harnesses/${enc(name)}/retire`, { revision: Number(revision) }),
  /** SSE must not use apiFetch (it owns a timeout/abort and expects a finite response). */
  eventStream: (signal?: AbortSignal, after = 0) => fetch(`/api${base}/events/stream?after=${after}`, { credentials: 'same-origin', signal, headers: { Accept: 'text/event-stream' } }),
}
