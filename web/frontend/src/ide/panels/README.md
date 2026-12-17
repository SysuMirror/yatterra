# panels

IDE 可停靠面板（编辑器、文件树、终端、日志、AI、浏览器、设置）。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `AiPanel.tsx`
- `BrowserPanel.tsx`
- `EditorPanel.tsx`
- `FileTreePanel.tsx`
- `LogsPanel.tsx`
- `SettingsPanel.tsx`
- `TerminalPanel.tsx`
