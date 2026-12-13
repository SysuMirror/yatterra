import { useQuery } from '@tanstack/react-query'
import { api } from '@/api/client'
import { StatusBanner } from '@/components/ui/Banner'

interface RebootWindow {
  host: string
  label: string
  at_text: string
  running: string
  installed: string
}

/** Tells every signed-in user which machine will reboot, and when. */
export function RebootBanner() {
  const { data } = useQuery({
    queryKey: ['maintenance-windows'],
    queryFn: () => api.get<{ windows: RebootWindow[] }>('/infra/maintenance'),
    refetchInterval: 60_000,
    staleTime: 30_000,
    retry: false,
  })
  const windows = data?.windows ?? []
  if (!windows.length) return null
  return (
    <StatusBanner tone="warn" className="m-0 rounded-none border-b border-l-0 px-4 py-2">
      {windows.map((item) => (
        <p key={item.host}>
          {item.label} 将于 {item.at_text}（北京时间）重启，以加载新的 NVIDIA 驱动（{item.running} → {item.installed}）。这台机器上的 Pod 会中断几分钟。
        </p>
      ))}
    </StatusBanner>
  )
}
