import { useState } from 'react'
import { KeyRound, Radar, ScanSearch, Swords } from 'lucide-react'
import PageHeader from '@/components/layout/PageHeader'
import PageShell from '@/components/layout/PageShell'
import { Tabs } from '@/components/ui/Tabs'
import { PageAiAssistant } from '@/components/domain/PageAiAssistant'
import { ExposureQuarantinePanel } from '@/components/quarantine/ExposureQuarantinePanel'
import { ArtexWorkbench } from '@/components/scan/ArtexWorkbench'
import { PodInspectionPanel } from '@/components/scan/PodInspectionPanel'
import { ProbePanel } from '@/components/scan/ProbePanel'

const tabs = [
  { key: 'exposure', label: '暴露与隔离', icon: <KeyRound size={16} /> },
  { key: 'artex', label: 'ARTEX AI 工作台', icon: <Swords size={16} /> },
  { key: 'probe', label: '定向排查', icon: <Radar size={16} /> },
  { key: 'pods', label: 'Pod 安全检查', icon: <ScanSearch size={16} /> },
]

const AI_CONTEXT = [
  '安全巡检页包含四个标签：暴露与隔离、ARTEX AI 工作台、定向排查、Pod 安全检查（内含 Pod 巡逻与画像、静态安全检查）。',
  '暴露与隔离、Pod 巡逻与画像、静态安全检查均接入平台 AI 评估与对话：AI 只给建议，人工在面板确认后应用或调用既有动作；',
  '定向排查：超级管理员填写一个方向/怀疑，平台 AI 真的进指定 Pod 只读取证（进程/网络/文件/持久化分主题），判断该问题是否存在并给出可编辑、可执行的处置方案；执行不走审批链路但过平台硬拒绝闸并留痕。',
  'ARTEX AI 工作台把 ARTEX 自主渗透 findings 用 AI 分为核心代码/凭据泄漏/配置与信息暴露/其他，支持 qwen 识别仓库与 Issue 草稿审核后手动发送（自动发 Issue 已关闭）。',
  '回答时引用页面统计/列表即可，不要编造具体漏洞内容或密钥。',
].join('')

export default function ScanPage() {
  const [tab, setTab] = useState('exposure')
  return <PageShell archetype="list" header={<PageHeader title="安全巡检" description="凭据暴露与隔离 / ARTEX 渗透 / 定向排查 / Pod 巡逻与静态安全检查" doc={{ section: 'ops' }}
    actions={<PageAiAssistant page="scan" context={AI_CONTEXT} />} />}
    main={<div className="space-y-4"><Tabs tabs={tabs} active={tab} onChange={setTab} swipeable />
      {tab === 'exposure' ? <ExposureQuarantinePanel />
        : tab === 'artex' ? <ArtexWorkbench />
          : tab === 'probe' ? <ProbePanel />
            : <PodInspectionPanel />}
    </div>} />
}
