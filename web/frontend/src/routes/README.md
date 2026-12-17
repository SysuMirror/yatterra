# routes

页面路由组件；与 lib/appRoutes.ts 和 ux/inventory 保持一致。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `_auth.layout.tsx`
- `_layout.tsx`
- `billing.tsx`
- `dev/`
- `docs.tsx`
- `ide.tsx`
- `index.tsx`
- `infra/`
- `landing-background.tsx`
- `landing-illustrations.tsx`
- `landing.i18n.ts`
- `landing.tsx`
- `login.tsx`
- `not-found.tsx`
- `ops/`
- `pods/`
- `profile.tsx`
- `reports.architecture.ts`
- `reports.data.ts`
- `reports.data.zh.ts`
- `reports.diagrams.ts`
- `reports.tsx`
- `threat-map.tsx`
- `users.tsx`
