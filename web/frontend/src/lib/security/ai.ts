/** 安全巡检 AI 工作台共享标签与类型（静态检查 / 凭据暴露 / Pod 巡逻）。 */

export type AiModule = 'static' | 'credential' | 'pod'

export interface AiAssessment {
  module?: string
  item_id?: string
  state?: 'new' | 'done' | 'failed' | string
  verdict?: string | null
  ai_verdict?: string | null
  severity?: string | null
  confidence?: number | null
  reason?: string
  advice?: string
  override?: boolean
  error?: string | null
  analyzed_at?: number | null
  model?: string
  data?: Record<string, any>
}

export const MODULE_LABEL: Record<AiModule, string> = {
  static: '静态安全检查',
  credential: '暴露与隔离',
  pod: 'Pod 巡逻与画像',
}

export const VERDICT_LABEL: Record<AiModule, Record<string, string>> = {
  static: { true_positive: '真实问题', false_positive: '误报', uncertain: '待复核' },
  credential: {
    rotate: '需尽快轮换', quarantine: '建议隔离/核对', false_positive: '误报/样例',
    expected: '常规/可接受', uncertain: '待复核',
  },
  pod: { healthy: '健康', watch: '需关注', needs_action: '需处置', critical: '严重' },
}

export const VERDICT_TONE: Record<AiModule, Record<string, 'ok' | 'warn' | 'bad' | 'accent' | 'muted'>> = {
  static: { true_positive: 'bad', false_positive: 'ok', uncertain: 'warn' },
  credential: {
    rotate: 'bad', quarantine: 'warn', false_positive: 'ok', expected: 'muted', uncertain: 'warn',
  },
  pod: { healthy: 'ok', watch: 'warn', needs_action: 'bad', critical: 'bad' },
}

export const SEVERITY_LABEL: Record<string, string> = {
  critical: '严重', high: '高危', medium: '中危', low: '低危', info: '提示',
}
export const SEVERITY_TONE: Record<string, 'bad' | 'warn' | 'accent' | 'muted'> = {
  critical: 'bad', high: 'warn', medium: 'accent', low: 'muted', info: 'muted',
}
export const STATUS_LABEL: Record<string, string> = {
  open: '待处理', ignored: '已忽略', resolved: '已解决',
}
export const DISPOSITION_LABEL: Record<string, string> = {
  open: '未处置', acknowledged: '已知悉', false_positive: '误报', rotated: '已轮换',
}
export const DISPOSITION_TONE: Record<string, 'ok' | 'warn' | 'bad' | 'muted'> = {
  open: 'muted', acknowledged: 'warn', false_positive: 'ok', rotated: 'ok',
}

export function verdictLabel(module: AiModule, verdict?: string | null): string {
  if (!verdict) return '未评估'
  return VERDICT_LABEL[module][verdict] || verdict
}

export function verdictTone(module: AiModule, verdict?: string | null): 'ok' | 'warn' | 'bad' | 'accent' | 'muted' {
  if (!verdict) return 'muted'
  return VERDICT_TONE[module][verdict] || 'muted'
}

export function aiStateLabel(ai?: AiAssessment | null): string {
  if (!ai || !ai.state || ai.state === 'new') return '未评估'
  if (ai.state === 'failed') return '评估失败'
  return verdictLabel('static', ai.verdict)
}

export function runStatusLabel(status?: string): string {
  if (status === 'queued') return '排队中'
  if (status === 'running') return '运行中'
  if (status === 'finished') return '已完成'
  if (status === 'failed') return '失败'
  return status || '—'
}
