import { useState } from 'react'
import { KeyRound, ScanSearch, Swords } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import { Tabs } from '@/components/ui/Tabs'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { ExposureQuarantinePanel } from '@/components/quarantine/ExposureQuarantinePanel'
import { ArtexWorkbench } from '@/components/scan/ArtexWorkbench'
import { PodInspectionPanel } from '@/components/scan/PodInspectionPanel'

const tabs = [
  { key: 'exposure', label: '暴露与隔离', icon: <KeyRound size={16} /> },
  { key: 'artex', label: 'ARTEX AI 工作台', icon: <Swords size={16} /> },
  { key: 'pods', label: 'Pod 安全检查', icon: <ScanSearch size={16} /> },
]

const AI_CONTEXT = [
  '安全巡检页包含三个标签：暴露与隔离、ARTEX AI 工作台、Pod 安全检查。',
  'ARTEX AI 工作台把 ARTEX 自主渗透 findings 用 AI 分为 核心代码(core_code)/凭据泄漏(credential)/配置与信息暴露(exposure)/其他(other)，',
  '并聚合为任务级标签回写 ARTEX 任务分类；核心代码类 finding 自动创建 GitHub issue，其他类型可在工作台手动预览发送。',
  '回答时引用工作台统计/列表即可，不要编造具体漏洞内容或密钥。',
].join('')

export default function ScanPage() {
  const [tab, setTab] = useState('exposure')
  return <PageShell archetype="list" header={<PageHeader title="安全巡检" description="凭据暴露处置 / ARTEX AI 工作台 / Pod 静态检查与巡逻" doc={{ section: 'ops' }}
    actions={<PageAiAssistant page="scan" context={AI_CONTEXT} />} />}
    main={<div className="space-y-4"><Tabs tabs={tabs} active={tab} onChange={setTab} swipeable />
      {tab === 'exposure' ? <ExposureQuarantinePanel /> : tab === 'artex' ? <ArtexWorkbench /> : <PodInspectionPanel />}
    </div>} />
}
