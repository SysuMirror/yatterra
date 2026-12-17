# layout

应用壳、侧栏、顶栏、页面框架和移动端导航。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `AnchorNav.tsx`
- `AppShell.tsx`
- `FilterBar.tsx`
- `MobileTabBar.tsx`
- `PageHeader.tsx`
- `PageRail.tsx`
- `PageShell.tsx`
- `RebootBanner.tsx`
- `SectionHeader.tsx`
- `Sidebar.tsx`
- `TopBar.tsx`
