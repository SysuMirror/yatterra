# 持久终端 Realtime 水平扩展

## 问题

`terminal_socket` 在进程内维护 kubectl PTY、grace buffer 与 output seq。
单机可通过 **`workers>1` + Redis PTY broker** 水平利用 CPU（见 `terminal_broker.py`）；
浏览器默认原生 WebSocket，PTY 操作 RPC 到 owner worker。Socket.IO 路径需 Redis
`message_queue`，且不如原生 WS 简单。

## 推荐拓扑（已实现基础能力）

```
                    ┌─ realtime-1 (workers=1)
router /socket.io ──┼─ realtime-2 (workers=1)
                    └─ realtime-3 (workers=1)
                           │
                    MySQL terminals 表（lease + attachment_epoch）
                           │
                    Redis yt:terminal:control（租约撤销广播，可选）
```

1. **多副本**：每个 realtime **实例** 可仍用 `workers=1`，靠副本数扩展；或单实例 `YATTERRA_GUNICORN_WORKERS>1`（需 Redis）。
2. **入口一致性哈希**：同一 `terminal_id` 的 `/ws/` 与 `/socket.io` 到同一 realtime 副本（nginx 示例见 `runbook.md`）。
3. **`attachment_epoch`**：每次 `claim` 自增；`renew`/`release` 可带 epoch 条件，防止旧 writer 幽灵续租。
4. **Redis 控制频道**：`claim`/`takeover` 后广播 `lease_revoked`，各副本关闭 epoch 落后的 kubectl transport。

## 环境变量

| 变量 | 含义 |
|---|---|
| `YATTERRA_REALTIME_INSTANCE` | 副本标识（默认 `hostname:pid`） |
| `YATTERRA_TERMINAL_CONTROL_CHANNEL` | `0` 关闭 Redis 租约广播 |
| `YATTERRA_TERMINAL_BACKEND=mysql` | 多副本必须使用共享 MySQL registry |

## 注意

- **`workers>1` 无 Redis**：PTY 所有权与 RPC 不成立，gunicorn 会告警。
- **无粘性路由的多 realtime**：务必配置按 `terminal_id` 哈希。
- **`legacy` 角色 `workers>1`**：仍不支持。

详见 `architecture-blueprint.md` P5。

## 原生 WebSocket

- 路径：`GET /ws/terminal/<terminal_id>`（upgrade）
- 帧格式：`{"op":"attach|input|resize|scroll|detach", ...}`，服务端回 `{"event":"terminal_attached",...}`
- Router 的 `/ws/` 与 `/socket.io/` 使用相同的 `terminal_id` 哈希 upstream。

## MinIO 快照

设置 `YATTERRA_TERMINAL_SNAPSHOT_OBJECT_STORE=minio` 或 `dual`，并确保 MinIO 桶存在（默认 `yatterra-terminal-snapshots`）。`payload_ref` 形如 `minio:<bucket>/<tid>/<ts>.ans`。
