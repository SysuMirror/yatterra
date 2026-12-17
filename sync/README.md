# sync

外部数据/镜像同步脚本；所有目标路径和远端应由环境变量或配置文件提供。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `import-market-test.sh`
- `logs/`
- `market-restore.sh`
- `sync-join-store.sh`
- `sync-mirror.sh`
- `sync-unisso.sh`
