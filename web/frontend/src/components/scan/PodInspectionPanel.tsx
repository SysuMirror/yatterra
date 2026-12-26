import { useState } from 'react'
import { Activity, ScanSearch } from 'lucide-react'
import { Tabs } from '@/components/ui/Tabs'
import { PatrolPanel } from './PatrolPanel'
import { StaticPanel } from './StaticPanel'

const SUB_TABS = [
  { key: 'patrol', label: 'Pod 巡逻与画像', icon: <Activity size={15} /> },
  { key: 'static', label: '静态安全检查', icon: <ScanSearch size={15} /> },
]

export function PodInspectionPanel() {
  const [tab, setTab] = useState('patrol')
  const [pod, setPod] = useState('')
  return (
    <div className="space-y-4">
      <Tabs tabs={SUB_TABS} active={tab} onChange={setTab} swipeable />
      {tab === 'patrol' ? (
        <PatrolPanel onViewStatic={(p) => { setPod(p); setTab('static') }} />
      ) : (
        <StaticPanel podName={pod || undefined} onClearPod={() => setPod('')} />
      )}
    </div>
  )
}
