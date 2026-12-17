# domain

跨页面领域组件（Pod/GPU/指标/文件/日志/AI 助手等）。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `AiContextMenu.tsx`
- `AiFormHelper.tsx`
- `AiInsightPanel.tsx`
- `ClusterMetrics.tsx`
- `CpuRequestPie.tsx`
- `CredentialCard.tsx`
- `DeployRow.tsx`
- `DocHint.tsx`
- `FileBrowser.tsx`
- `GlobalAiAssistant.tsx`
- `GpuCard.tsx`
- `GpuPodDonut.tsx`
- `LiveUsagePie.tsx`
- `LogViewer.tsx`
- `MetricCard.tsx`
- `ModelFallbackList.tsx`
- `NodeTag.tsx`
- `PageAiAssistant.tsx`
- `PodCard.tsx`
- `ServiceCapacity.tsx`
- `SeverityCards.tsx`
