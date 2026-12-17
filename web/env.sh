#!/bin/sh
# 手动跑平台模块时加载部署配置。
#
# 默认从脚本所在仓库根目录读取 .env；也可用 YATTERRA_ENV_FILE / YATTERRA_ROOT 覆盖。
# 用法： set -a; . web/env.sh; set +a
ROOT="${YATTERRA_ROOT:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
ENV_FILE="${YATTERRA_ENV_FILE:-$ROOT/.env}"
if [ -f "$ENV_FILE" ]; then
    . "$ENV_FILE"
else
    echo "env.sh: $ENV_FILE not found; using generic placeholder defaults" >&2
fi
