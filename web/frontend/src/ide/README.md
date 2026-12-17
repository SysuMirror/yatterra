# ide

Web IDE 外壳、布局适配、panel registry 与 dockview 集成。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `DesktopIdeLayout.tsx`
- `IdeChooser.tsx`
- `IdeShell.tsx`
- `MobileIdeLayout.tsx`
- `PodPicker.tsx`
- `WorkspacePreview.tsx`
- `dockviewAdapter.ts`
- `editorBus.ts`
- `ide-theme.css`
- `ideBus.ts`
- `layout.ts`
- `navigation.ts`
- `panelToggles.ts`
- `panels.tsx`
- `panels/`
- `registry.tsx`
- `types.ts`
