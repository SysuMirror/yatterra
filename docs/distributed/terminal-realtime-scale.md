# 持久终端 Realtime 水平扩展

## 问题

`terminal_socket` 在进程内维护 kubectl PTY、grace buffer 与 output seq。
**单个 gunicorn worker 内无法**通过 `workers>1` 安全拆分（Socket.IO 无 worker 级粘性）。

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

1. **每个 realtime 进程保持 `workers=1`**（见 `gunicorn.conf.py`）。
2. **入口一致性哈希**：同一 `terminal_id` 的 `/socket.io` 总是到同一 realtime 副本（nginx 示例见 `runbook.md`）。
3. **`attachment_epoch`**：每次 `claim` 自增；`renew`/`release` 可带 epoch 条件，防止旧 writer 幽灵续租。
4. **Redis 控制频道**：`claim`/`takeover` 后广播 `lease_revoked`，各副本关闭 epoch 落后的 kubectl transport。

## 环境变量

| 变量 | 含义 |
|---|---|
| `YATTERRA_REALTIME_INSTANCE` | 副本标识（默认 `hostname:pid`） |
| `YATTERRA_TERMINAL_CONTROL_CHANNEL` | `0` 关闭 Redis 租约广播 |
| `YATTERRA_TERMINAL_BACKEND=mysql` | 多副本必须使用共享 MySQL registry |

## 仍不支持

- 同一 realtime 进程 **`workers>1`**：请加副本而不是加 worker。
- **无粘性路由的多 realtime**：务必配置按 `terminal_id` 哈希。

详见 `architecture-blueprint.md` P5。

## 原生 WebSocket

- 路径：`GET /ws/terminal/<terminal_id>`（upgrade）
- 帧格式：`{"op":"attach|input|resize|scroll|detach", ...}`，服务端回 `{"event":"terminal_attached",...}`
- Router 的 `/ws/` 与 `/socket.io/` 使用相同的 `terminal_id` 哈希 upstream。

## MinIO 快照

设置 `YATTERRA_TERMINAL_SNAPSHOT_OBJECT_STORE=minio` 或 `dual`，并确保 MinIO 桶存在（默认 `yatterra-terminal-snapshots`）。`payload_ref` 形如 `minio:<bucket>/<tid>/<ts>.ans`。
