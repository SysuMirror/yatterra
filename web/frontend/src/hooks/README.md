# hooks

跨页面 React hooks（认证、SSE、WebSocket、媒体查询等）。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `useAuth.ts`
- `useCountUp.ts`
- `useLongPress.ts`
- `useMediaQuery.ts`
- `useMetrics.ts`
- `usePods.ts`
- `useSSE.ts`
- `useSwipeGesture.ts`
- `useWebSocket.ts`
