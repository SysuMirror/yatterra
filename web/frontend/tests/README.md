# tests

前端 Node/浏览器无关单元测试；与对应 src 模块同名保持可发现。

## 维护约定

- 本目录的入口、配置与边界以本文件为准；新增/移动文件时同步更新。
- 主机路径、域名、端口、凭证一律走环境变量或 gitignored 配置，不写死个人机器信息。
- 可重复执行的操作优先沉淀为本仓库 `scripts/` 或 `web/scripts/` 下的脚本。

## 当前文件

- `fuzzy.test.mjs`
- `podFilter.test.mjs`
- `quarantine.test.mjs`
- `swCachePolicy.test.mjs`
- `terminalClipboard.test.mjs`
- `terminalReconnect.test.mjs`
- `terminalRestore.test.mjs`
- `terminalStream.test.mjs`
- `test_docs_lessons.py`
- `test_publish_spa.py`
