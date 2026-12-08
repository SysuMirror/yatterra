# 配置参考（简体中文）

[English](configuration.zh.md) · [简体中文](configuration.zh.md) · [繁體中文（香港）](configuration.hk.md)

唯一的规则：**源码里的默认值都是占位符；真实值放在 `.env` 里。**

每个 systemd unit 经 `EnvironmentFile` 加载平台根目录的 `.env`。源码默认值是
通用占位符（`example.com`、`/srv/yatterra`），因此仓库里永远不会带上真实部署
拓扑 —— 新 checkout 只有在 `.env` 填好之后才能启动。带注释的模板是
[`.env.example`](../.env.example)。

systemd 之外的手动运行必须先加载同一份文件，否则模块会静默读到占位符路径：

```bash
set -a; . /srv/yatterra/web/env.sh; set +a
```

---

## 站点标识

| 变量 | 默认值 | 含义 |
|---|---|---|
| `YATTERRA_DOMAIN` | `example.com` | 公网父域名；子域名反向代理条目挂在它下面 |
| `YATTERRA_PUBLIC_HOST` | `example.com` | SSH/Web 的公网入口主机名（通常与 DOMAIN 相同） |
| `YATTERRA_PUBLIC_SCHEME` | `https` | 拼公网 URL 时用的 scheme |
| `YATTERRA_PLATFORM_URL` | `https://example.com:24000` | 平台自身的公网 URL |
| `YATTERRA_ROOT` | `/srv/yatterra` | 平台根目录（状态文件、配置、日志） |
| `YATTERRA_WEB_DIR` | `/srv/yatterra/web` | 控制面代码目录 |

## Kubernetes

| 变量 | 默认值 | 含义 |
|---|---|---|
| `YATTERRA_GROUP_NS` | `clouds` | 存放组 pod 的命名空间 |
| `YATTERRA_INFRA_NS` | `platform-infra` | 存放共享服务的命名空间 |
| `YATTERRA_GROUP_IMAGE` | `docker.io/sse/cloud-ubuntu:24.04` | 每组容器镜像 |
| `YATTERRA_GROUP_CONTAINER` | `ubuntu` | pod 内容器名 |
| `YATTERRA_CLOUD_USER` / `YATTERRA_CLOUD_UID` | `cloud` / `1000` | 组容器内的非 root 用户 |
| `YATTERRA_PASSWORD_ENV` | `CLOUD_PASSWORD` | 入口脚本从哪个 env 变量读组密码 |

集群内服务端点（`YATTERRA_MYSQL_SERVICE` 等）默认值是从 infra 命名空间派生的
名字，基本不用改。

## 数据根目录（hostPath 卷）

| 变量 | 默认值 | 存放内容 |
|---|---|---|
| `YATTERRA_GROUP_DATA_ROOT` | `/srv/data/groups` | 每组目录树（`<root>/<group>/home`、`/data`……） |
| `YATTERRA_SHARED_ROOT` | `/srv/data/shared` | 跨 pod 共享目录 |
| `YATTERRA_DB_DATA_ROOT` | `/srv/data/db` | MySQL/Redis/Qdrant 数据 |
| `YATTERRA_MINIO_DATA_ROOT` | `/srv/data/minio` | MinIO 卷 |
| `YATTERRA_HONEYPOT_DIR` | `/srv/data/honeypot` | 蜜罐产物 |
| `YATTERRA_PRESSURE_DIR` | `<shared>/pressure` | 宿主机压力信号文件 |
| `YATTERRA_DISK_MOUNTS` | `/,/srv/data` | fleet 探测采样的挂载点 |

> 手动跑时根目录错了不会响亮报错 —— manifest 只是指向空的 hostPath。
> 永远经过 env 加载器运行。

## 端口算术

组索引 *i*（创建顺序）派生出每个端口：

| 层 | 公式 | 示例（i=1） |
|---|---|---|
| 公网 SSH | `YATTERRA_SSH_PUBLIC_BASE + i`（默认 22000） | 22001 |
| 公网 Web | `YATTERRA_WEB_PUBLIC_BASE + i`（默认 23000） | 23001 |
| 平台 GUI | `YATTERRA_GUI_PORT`（默认 24000） | — |
| NodePort SSH | `YATTERRA_SSH_NODEPORT_BASE + i`（默认 31000） | 31001 |
| NodePort Web | `YATTERRA_WEB_NODEPORT_BASE + i`（默认 32000） | 32001 |

保持公网与 NodePort 两个范围大小对齐 —— 组的数量受先耗尽的那个范围限制。

## 凭证（无默认值）

用到哪个功能就必须配哪项 —— 平台宁可拒绝半配置的密钥，也不替你编造：

| 类别 | 变量 |
|---|---|
| 数据存储 | `MYSQL_ROOT_PASSWORD`、`REDIS_PASSWORD`、`QDRANT_API_KEY`、`MINIO_ACCESS_KEY`、`MINIO_SECRET` |
| LLM | `LLM_API_KEY`、`EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY`、`LLM_MAX_CONCURRENCY`、`LLM_MAX_RETRIES` |
| OAuth | `SSEMARKET_OAUTH_APP_ID/_SECRET`、`UNISSO_OAUTH_CLIENT_ID/_SECRET`（加各 provider 的 URL/scope） |
| Webhook | `WEBHOOK_SECRET`（留空则自动生成写进 `webhook.conf`） |
| frp admin | `FRPC_ADMIN_URL`、`FRPC_ADMIN_USER`、`FRPC_ADMIN_PASS` |
| 支付（可选） | `PAY_API_BASE`、`PAY_APP_ID`、`PAY_APP_SECRET`、`PAY_NOTIFY_URL`、`PAY_RETURN_URL` |

## 中继 / 反向代理

| 变量 | 含义 |
|---|---|
| `YATTERRA_RELAY_HOST` | 中继机在 `remote_hosts.json` 里的条目名 |
| `YATTERRA_NGINX_PROXY_CONF` / `YATTERRA_NGINX_PROXY_CONTAINER` | 中继侧 nginx 配置 + 要 reload 的容器 |
| `YATTERRA_NGINX_WEB_CONF` | 中继侧 HTTPS web 配置 |
| `YATTERRA_NGINX_SSL_CERT` / `YATTERRA_NGINX_SSL_KEY` | 中继证书路径 |
| `YATTERRA_RESERVED_SUBDOMAINS` | 永不分配给组的子域名 |

## 节点 profile 分层

节点事实（arch、GPU 库存、MPS、宿主 CUDA、磁盘挂载）按三层解析，每个 key
取第一个命中的：

1. `web/nodes.py` 的 `_PROFILES` —— 仓库内为少数已知节点形态准备的默认值；
   每个 profile key 都在那里有文档。
2. **`<root>/nodes.json`** —— 数据文件。root 属主 `0600`，在默认值之上按键
   深合并，**每次**访问都重新读取，因此运行中的 web 进程无需重启就能拾取
   profile 变更。`node_join` 和 `node_label_sync` 写的就是这里。
3. `YATTERRA_NODES_JSON` —— env-JSON 覆盖，供想把 profile 完全从环境注入的
   站点使用。

`YATTERRA_NODES_JSON_PATH` 可以挪走数据文件。常用 profile key：

| Key | 类型 | 作用 |
|---|---|---|
| `arch` | `amd64`/`arm64` | 镜像架构选择 |
| `gpu_ids` | 列表 | 调度器可分配的设备序号（`NVIDIA_VISIBLE_DEVICES` = 库存 ∩ 组分配） |
| `unified_memory` | 布尔 | 把 GPU 注入切换为 CDI `nvidia.com/gpu=all`（GB10 级别） |
| `mps` | 布尔 | 挂载宿主 MPS control 目录 |
| `cuda_host` | 路径 | 要挂载的宿主 CUDA toolkit |
| `ssh_host` | 名字 | 远程命令使用的 `remote_hosts.json` 条目 |
| `k8s_node` | 名字 | 把该 profile 标记为映射到真实节点的*落位别名* |
| `disk_mounts` | 列表 | 该节点上 fleet 探测采样的挂载点 |

## 杂项

`YATTERRA_FRPC_FILE`（frpc 配置）、`YATTERRA_FLEET_DB` / `YATTERRA_FLEET_CONFIG`
（fleet SQLite + SSH 清单路径）、`YATTERRA_HARNESSES_DIR` /
`YATTERRA_HARNESSES_PUBLIC_DIR`、`YATTERRA_LOCAL_HOST_NAME`（平台节点在 fleet
里的名字）、`YATTERRA_KB_PREFIX`（RAG 集合前缀）、`YATTERRA_STORAGE_INTERVAL`
（usage-meter du 刷新）、`YATTERRA_BILLING_AUTO_SUSPEND`（余额为负自动停机开关）。

计费内部机制、podwatch 自动化档位（`YATTERRA_PODWATCH_AUTO`）和降级阶梯在
[operations.md](operations.zh.md) 里有文档。
