# distributed

分布式角色部署的配置示例、router 模板与说明。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `config.example.json`
- `config.json`
- `router.conf.template`

## 用法

```bash
cp deploy/distributed/config.example.json deploy/distributed/config.json
# 按实际主机修改 root/python/gunicorn/nginx/端口/render 目录
sudo python3 scripts/deploy_roles.py install
sudo python3 scripts/deploy_roles.py activate
```

`config.json` 被 gitignore 且 `deploy_roles.py` 不会在缺失时静默回退 example；`router.conf.template` 和 `config.example.json` 入库。
`scripts/provision_control_db.py` 读取 config 里的 `control_db` 段创建/迁移控制面库。
