/** /ide — resume the newest accessible workspace; chooser is a first-run fallback. */
import { useMemo } from 'react'
import { Link, Navigate } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { Loader2, RefreshCw } from 'lucide-react'
import { api } from '@/api/client'
import { IdeChooser, type IdePod } from '@/ide/IdeChooser'
import { podIdeLocation, readRecentPods } from '@/ide/navigation'
import { usePageAiAllowed } from '@/lib/pagePerms'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'

export default function IdeLandingPage() {
  const { data, isLoading, isError, refetch } = useQuery<{ pods: IdePod[] }>({
    queryKey: ['ide-pods'],
    queryFn: () => api.get('/pods?per_page=200'),
  })
  const aiAllowed = usePageAiAllowed('pod_ide')
  const pods = useMemo(() => data?.pods ?? [], [data])
  const recent = useMemo(() => readRecentPods(), [data])

  if (isLoading) {
    return <div className="flex min-h-[50vh] items-center justify-center gap-2 text-sm text-muted"><Loader2 size={16} className="animate-spin" />正在恢复工作区…</div>
  }
  if (isError) {
    return <div className="flex min-h-[50vh] flex-col items-center justify-center gap-3 text-sm text-muted">
      <p>工作区列表加载失败</p>
      <button onClick={() => void refetch()} className="flex items-center gap-1.5 rounded-lg border border-border px-3 py-2 text-xs hover:bg-accent"><RefreshCw size={13} />重试</button>
    </div>
  }

  const accessible = new Set(pods.map((p) => p.name))
  const last = recent.find((name) => accessible.has(name))
  if (last) return <Navigate replace to={podIdeLocation(last, { pathname: '/pods' })} />

  return <>
    <IdeChooser pods={pods} />
    {aiAllowed && <PageAiAssistant page="pod_ide" context="IDE 工作区选择页: 用户正在挑选 Pod 进入 Web IDE" />}
    {pods.length === 0 && <Link to="/pods" className="sr-only">前往 Pod 列表</Link>}
  </>
}
