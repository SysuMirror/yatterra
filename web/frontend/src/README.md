# src

React + TypeScript 前端源码入口；按 api/hooks/components/routes/stores 分层。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `App.tsx`
- `api/`
- `components/`
- `hooks/`
- `ide/`
- `lib/`
- `main.tsx`
- `routes/`
- `stores/`
- `styles/`
- `sw.ts`
- `ux/`
- `vite-env.d.ts`
