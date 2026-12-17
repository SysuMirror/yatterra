# scripts

Web 侧一次性/维护性脚本（运行时 SQLite 迁移、种子数据、节点安装辅助）。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `INSTALL-NODE.md`
- `claude_resume_launcher.py`
- `install-node.sh`
- `mark_internal_groups.py`
- `migrate_runtime_sqlite.py`
- `seed_pay_items.py`
- `smoke_runtime_mysql.py`
