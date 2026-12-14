import { useState } from 'react'
import { KeyRound, ScanSearch, Swords } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import { Tabs } from '@/components/ui/Tabs'
import { ExposureQuarantinePanel } from '@/components/quarantine/ExposureQuarantinePanel'
import { ArtexPanel } from '@/components/scan/ArtexPanel'
import { PodInspectionPanel } from '@/components/scan/PodInspectionPanel'

const tabs = [
  { key: 'exposure', label: '暴露与隔离', icon: <KeyRound size={16} /> },
  { key: 'artex', label: 'ARTEX 渗透', icon: <Swords size={16} /> },
  { key: 'pods', label: 'Pod 安全检查', icon: <ScanSearch size={16} /> },
]

export default function ScanPage() {
  const [tab, setTab] = useState('exposure')
  return <PageShell archetype="report" header={<PageHeader title="安全巡检" description="凭据暴露处置 / ARTEX 渗透 / Pod 静态与巡逻合并检查" doc={{ section: 'ops' }} />}
    main={<div className="space-y-4"><Tabs tabs={tabs} active={tab} onChange={setTab} swipeable />
      {tab === 'exposure' ? <ExposureQuarantinePanel /> : tab === 'artex' ? <ArtexPanel /> : <PodInspectionPanel />}
    </div>} />
}
