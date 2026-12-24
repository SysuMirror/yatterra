# lib

无 React 依赖或轻量前端工具模块（格式化、路由、PWA、图表、权限映射）。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `acceleratorSeries.ts`
- `app-badge.ts`
- `appRoutes.ts`
- `assistantControl.ts`
- `badge.ts`
- `chartColors.ts`
- `cn.ts`
- `fleetMachines.ts`
- `format.ts`
- `fuzzy.ts`
- `gesture.ts`
- `haptic.ts`
- `hostCharts.ts`
- `machineVitals.ts`
- `network-status.ts`
- `pagePerms.ts`
- `podDownload.ts`
- `podFilter.ts`
- `podPiles.ts`
- `push.ts`
- `pwa-install.ts`
- `pwa-storage.ts`
- `security/`
- `site.ts`
- `sw-update.ts`
- `uxRecover.ts`
