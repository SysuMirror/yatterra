# scripts

仓库级运维脚本（部署、迁移、备份、健康检查），必须支持 --help 且不依赖硬编码个人路径。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `backup_state.py`
- `deploy_roles.py`
- `migrate_group.py`
- `provision_control_db.py`
- `reload_web.sh`
- `web_supervisor.py`
