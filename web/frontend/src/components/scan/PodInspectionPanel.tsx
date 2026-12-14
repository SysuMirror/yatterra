import { useState } from 'react'
import { ScanSearch } from 'lucide-react'
import { PatrolPanel } from './PatrolPanel'
import { StaticPanel } from './StaticPanel'
import { EmptyState } from '@/components/ui/EmptyState'

export function PodInspectionPanel() {
  const [pod, setPod] = useState('')
  return <div className="space-y-5">
    <section className="space-y-3"><h2 className="font-medium flex items-center gap-2"><ScanSearch size={16} />Pod 巡逻与画像</h2><PatrolPanel selected={pod} onSelect={setPod} /></section>
    <section id="pod-static" className="scroll-mt-20 space-y-3 border-t border-line pt-5">
      <h2 className="font-medium">静态安全检查{pod ? ` · ${pod}` : ''}</h2>
      <p className="text-xs text-muted">静态规则、状态处置、备忘与运行历史复用完整静态检查功能；此处不将资源卫生合并为静态发现。</p>
      {pod ? <StaticPanel podName={pod} /> : <EmptyState icon={<ScanSearch size={30} />} title="选择一个 Pod" description="从上方巡逻列表选择 Pod，查看该 Pod 的静态检查结果。" />}
    </section>
  </div>
}
