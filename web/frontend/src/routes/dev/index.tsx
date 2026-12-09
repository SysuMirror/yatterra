import { Link } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { Bot, Workflow, Plug, ChevronRight } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { AiInsightPanel } from '@/components/domain/AiInsightPanel'
import { api } from '@/api/client'
import { useAuth } from '@/hooks/useAuth'

/** 开发域组根页 —— 纯 perm 过滤链接 hub(perm 是 any-of 多权限, 不能静态 redirect)。 */
export default function DevOverview() {
  const { hasPerm } = useAuth()

  // 轻量计数仅用于页头助手上下文, 不再渲染统计 tile 区
  const { data: agentsRaw, isLoading: agentsLoading } = useQuery<any[]>({
    queryKey: ['agents'],
    queryFn: () => api.get<any>('/agents').then((d: any) => d.agents ?? d),
    staleTime: 15_000,
  })
  const agents = agentsRaw ?? []

  const { data: harnesses } = useQuery<string[]>({
    queryKey: ['harnesses'],
    queryFn: () => fetch('/harness/list', { credentials: 'same-origin' }).then(r => r.json()).then(d => d.names ?? d).catch(() => []),
    staleTime: 30_000,
  })

  const { data: mcpRaw } = useQuery<any[]>({
    queryKey: ['mcp'],
    queryFn: () => api.get<any>('/mcp').then((d: any) => d.servers ?? d).catch(() => []),
    staleTime: 30_000,
  })
  const mcpServers = mcpRaw ?? []

  const { data: llmRaw } = useQuery<any[]>({
    queryKey: ['llm-providers'],
    queryFn: () => api.get<any>('/llm/providers').then((d: any) => d.providers ?? d).catch(() => []),
    staleTime: 30_000,
  })
  const llmProviders = llmRaw ?? []

  const aiContext = `开发概览: Agent ${agents.length} 个, MCP ${mcpServers.length} 个, LLM ${llmProviders.length} 个, Harness ${harnesses?.length ?? 0} 个`

  const links = [
    { to: '/dev/harness', perm: 'dev.harness', icon: <Workflow size={18} className="text-ok" />, label: 'Agent 编排', sub: `${agents.length} 个 · ${agents.filter((a: any) => a.run_id).length} 运行中` },
    { to: '/dev/mcp', perm: 'dev.mcp', icon: <Plug size={18} className="text-warn" />, label: 'MCP 服务器', sub: `${mcpServers.length} 个 · ${mcpServers.filter((m: any) => m.enabled !== false).length} 启用` },
    { to: '/dev/llm', perm: 'dev.llm', icon: <Bot size={18} className="text-muted" />, label: 'LLM 服务', sub: `${llmProviders.length} 个 provider` },
  ].filter((l) => hasPerm(l.perm))

  return (
    <PageShell
      archetype="hub-right"
      header={
        <PageHeader title="开发" description="Agent、编排与模型服务" doc={{ section: 'dev', item: 0, label: '助手文档' }}>
          <PageAiAssistant page="dev" context={aiContext} />
        </PageHeader>
      }
      rail={
        !agentsLoading ? (
          <div data-onboarding-target="dev-insight" className="min-w-0">
            <AiInsightPanel
              page="dev"
              title="开发概览洞察"
              context={aiContext}
            />
          </div>
        ) : undefined
      }
      main={
        /* Link hub — 原 dev-stats 统计 tile 区与各摘要卡已删, 属性挂到保留容器 */
        <div data-onboarding-target="dev-stats" className="min-w-0">
          <section data-onboarding-target="dev-quick" className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            {links.map((l) => (
              <Link
                key={l.to}
                data-onboarding-target={`goto-${l.to}`}
                data-ux="ux-dev-hub-link"
                to={l.to}
                className="glass-card p-4 flex items-center gap-4 hover:bg-surface-2 active:bg-surface-2 transition-colors group"
              >
                <div className="w-10 h-10 rounded-md bg-surface-2 flex items-center justify-center text-muted flex-shrink-0">
                  {l.icon}
                </div>
                <span className="min-w-0">
                  <span className="block text-sm font-semibold group-hover:text-ink transition-colors">{l.label}</span>
                  <span className="block text-xs text-muted tnum truncate">{l.sub}</span>
                </span>
                <ChevronRight size={14} className="ml-auto text-muted/40 group-hover:text-muted transition-colors flex-shrink-0" />
              </Link>
            ))}
          </section>
        </div>
      }
    />
  )
}
