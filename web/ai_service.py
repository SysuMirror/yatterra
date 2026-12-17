"""Unified AI service layer for YatTerra.

Wraps llm.chat / llm.stream_chat with task-specific prompts and post-processing.
All calls go through the active LLM provider configured in llm.conf.
"""
import hashlib
import json
import os
import llm
import siteconf

# ── Task-specific system prompts ──────────────────────────────

_SYS_SUMMARIZE = """你是一个精准的摘要助手。用简洁的中文总结输入内容，保留关键信息，去掉冗余。输出1-3段。"""

_SYS_CLASSIFY = """你是一个分类助手。根据输入内容，从给定类别中选择最匹配的，只输出类别名。"""

_SYS_EXTRACT = """你是一个信息提取助手。从输入中提取指定类型的信息，以 JSON 数组输出。"""

_SYS_TRANSLATE = """你是一个翻译助手。将输入翻译为目标语言，保持原文格式和术语。只输出翻译结果。"""

_SYS_EXPLAIN = """你是一个技术解释助手。用通俗易懂的中文解释输入内容（可能是错误信息、日志、代码片段）。
先给出简短的一句话解释，然后给出详细分析和可能的解决方案。"""

_SYS_CODE = """你是一个代码助手。根据要求生成、解释或审查代码。
- 生成代码：输出完整可运行的代码，带注释
- 解释代码：逐段解释，说明关键逻辑
- 审查代码：指出问题（bug/安全/性能），给出修改建议
输出用 markdown 代码块包裹。"""

_SYS_COMPLETE = """你是一个智能补全助手。根据上下文和部分输入，补全剩余内容。
只输出补全部分，不要重复已有内容。"""

_SYS_WEB_QA = """你是一个联网问答助手。你会收到搜索结果和用户问题，基于搜索结果回答问题。
如果搜索结果不足以回答，明确说明。引用来源时标注 [1][2] 等。"""

_SYS_VISION = """你是一个视觉理解助手。分析图片内容，回答用户关于图片的问题。
用中文回答，详细描述你看到的内容。"""

# 页面洞察专用（insight.py 调用，task="insight"）。输出直接渲染在
# AiInsightPanel（Markdown，约 200px 高），必须简短且严格基于数据。
# 修改后请同步 bump insight._PROMPT_REV，让缓存指纹失效并重新生成。
_SYS_INSIGHT = """你是资深 SRE / 平台运维分析师，为控制台页面撰写即时洞察。
规则：
1. 只引用数据中明确给出的事实与数字；不编造指标、日志或事件，不猜测数据未覆盖的维度。
2. 先判断整体是否正常：正常就如实说正常；不要为了填满格式或凑内容制造风险，没有数据支撑的风险一律不写。
3. 列表只展示部分条目（如“前 N 条”“仅列”）属于展示限制，直接忽略，不得据此推断缺失或异常，也不要在输出中提及。
4. 每条风险都要有数据中的具体依据（对象名或数值）；建议只针对真实风险，且针对具体对象、可直接执行，禁止空泛或臆想的建议。
5. 数据不足以判断时，直接指出缺少什么信息。
6. 不要根据名称猜测对象用途、环境或归属。
7. 极简：每项只写一句话；引用数据时最多挑 2-3 个关键数字或对象，不复述全部数据。
输出格式（严格）：
- 输出 3 条 Markdown 列表项，不要标题、开场白、复述数据或解释任务。
- **状态**：<正常|注意|异常>——一句核心结论与关键数字。
- **风险**：最多 2 个要点，用「；」分隔；无风险写「未见明显风险」。
- **建议**：最多 2 个要点，用「；」分隔；无真实风险时写「暂无」。
- 全文不超过 150 字，每条不超过 50 字。"""


def quick_chat(prompt, system="", context=None, max_tokens=4096, caller="ai_chat", user=None):
    """General-purpose chat. Returns full text."""
    messages = []
    if context:
        if isinstance(context, str):
            messages.append({"role": "user", "content": context})
        elif isinstance(context, list):
            messages.extend(context)
    messages.append({"role": "user", "content": prompt})
    return llm.chat(messages, system=system, max_tokens=max_tokens, caller=caller, user=user)


def stream_chat(prompt, system="", context=None, max_tokens=4096, caller="ai_chat", user=None):
    """General-purpose streaming chat. Yields (kind, text) chunks."""
    messages = []
    if context:
        if isinstance(context, str):
            messages.append({"role": "user", "content": context})
        elif isinstance(context, list):
            messages.extend(context)
    messages.append({"role": "user", "content": prompt})
    yield from llm.stream_chat(messages, system=system, max_tokens=max_tokens, caller=caller, user=user)


def analyze_text(text, task="summarize", categories=None, extract_type=None, target=None, user=None, component="ai_analyze"):
    """Analyze text: summarize, classify, extract, translate, explain, insight.

    task: summarize | classify | extract | translate | explain | insight
    categories: list of category names (for classify)
    extract_type: what to extract (for extract)
    target: target language code for translate (zh, en, ja, ko)
    component: usage-attribution label for the caller (default "ai_analyze").
               Internal callers (e.g. insight) override it so their usage is
               not mixed with user-initiated analyze calls.
    """
    if task == "summarize":
        return llm.chat(
            [{"role": "user", "content": f"请总结以下内容：\n\n{text}"}],
            system=_SYS_SUMMARIZE, max_tokens=2048, caller=component, user=user)
    elif task == "classify":
        cats = "、".join(categories or ["技术", "业务", "运维", "安全"])
        return llm.chat(
            [{"role": "user", "content": f"类别：{cats}\n\n请分类：\n\n{text}"}],
            system=_SYS_CLASSIFY, max_tokens=256, caller=component, user=user)
    elif task == "extract":
        return llm.chat(
            [{"role": "user", "content": f"提取{text}：\n\n{text}"}],
            system=_SYS_EXTRACT, max_tokens=2048, caller=component, user=user)
    elif task == "translate":
        lang_map = {"zh": "中文", "en": "英文", "ja": "日文", "ko": "韩文"}
        target_name = lang_map.get(target or "zh", target or "中文")
        return llm.chat(
            [{"role": "user", "content": f"翻译为{target_name}：\n\n{text}"}],
            system=_SYS_TRANSLATE, max_tokens=4096, caller=component, user=user)
    elif task == "explain":
        return llm.chat(
            [{"role": "user", "content": f"请解释以下内容：\n\n{text}"}],
            system=_SYS_EXPLAIN, max_tokens=4096, caller=component, user=user)
    elif task == "insight":
        # text 已是完整提示（页面 + 分析重点 + 数据），不要套“请总结以下内容”包装，
        # 否则模型会把指令本身当成待摘要内容。
        return llm.chat(
            [{"role": "user", "content": text}],
            system=_SYS_INSIGHT, max_tokens=1024, caller=component, user=user)
    else:
        return quick_chat(text, caller=component, user=user)


def analyze_image(image_base64, prompt, user=None):
    """Vision: analyze an image with a prompt.

    image_base64: base64-encoded image data (without data: prefix)
    prompt: question about the image
    """
    messages = [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_base64}"}},
            {"type": "text", "text": prompt},
        ],
    }]
    return llm.chat(messages, system=_SYS_VISION, max_tokens=4096, caller="ai_vision", user=user)


def stream_vision(image_base64, prompt, user=None):
    """Streaming vision analysis. Yields (kind, text) chunks."""
    messages = [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_base64}"}},
            {"type": "text", "text": prompt},
        ],
    }]
    yield from llm.stream_chat(messages, system=_SYS_VISION, max_tokens=4096, caller="ai_vision", user=user)


def generate_code(prompt, language="python", task="generate", user=None):
    """Code generation, explanation, or review.

    task: generate | explain | review
    """
    task_desc = {"generate": "生成", "explain": "解释", "review": "审查"}
    full_prompt = f"请{task_desc.get(task, '生成')}{language}代码：\n\n{prompt}"
    return llm.chat(
        [{"role": "user", "content": full_prompt}],
        system=_SYS_CODE, max_tokens=8192, caller="ai_code", user=user)


def stream_code(prompt, language="python", task="generate", user=None):
    """Streaming code generation. Yields (kind, text) chunks."""
    task_desc = {"generate": "生成", "explain": "解释", "review": "审查"}
    full_prompt = f"请{task_desc.get(task, '生成')}{language}代码：\n\n{prompt}"
    yield from llm.stream_chat(
        [{"role": "user", "content": full_prompt}],
        system=_SYS_CODE, max_tokens=8192, caller="ai_code", user=user)


def web_qa(question, search_results=None, user=None):
    """Answer a question using search results (web-use pattern).

    search_results: list of {title, url, snippet} dicts
    """
    if search_results:
        refs = []
        for i, r in enumerate(search_results, 1):
            refs.append(f"[{i}] {r.get('title', '')}\n{r.get('url', '')}\n{r.get('snippet', '')}")
        context = "搜索结果：\n\n" + "\n\n".join(refs)
    else:
        context = "（无搜索结果，请基于自身知识回答）"
    return llm.chat(
        [{"role": "user", "content": f"{context}\n\n问题：{question}"}],
        system=_SYS_WEB_QA, max_tokens=4096, caller="ai_web_qa", user=user)


def stream_web_qa(question, search_results=None, user=None):
    """Streaming web QA. Yields (kind, text) chunks."""
    if search_results:
        refs = []
        for i, r in enumerate(search_results, 1):
            refs.append(f"[{i}] {r.get('title', '')}\n{r.get('url', '')}\n{r.get('snippet', '')}")
        context = "搜索结果：\n\n" + "\n\n".join(refs)
    else:
        context = "（无搜索结果，请基于自身知识回答）"
    yield from llm.stream_chat(
        [{"role": "user", "content": f"{context}\n\n问题：{question}"}],
        system=_SYS_WEB_QA, max_tokens=4096, caller="ai_web_qa", user=user)


def smart_complete(partial, schema=None, context="", user=None):
    """Smart completion for forms, commands, configs.

    partial: the partial input to complete
    schema: optional JSON schema hint for structured completion
    context: additional context (e.g. current page, form type)
    """
    prompt = f"上下文：{context}\n\n补全：{partial}"
    if schema:
        prompt += f"\n\n期望格式：{json.dumps(schema, ensure_ascii=False)}"
    return llm.chat(
        [{"role": "user", "content": prompt}],
        system=_SYS_COMPLETE, max_tokens=2048, caller="ai_complete", user=user)


# ── Tool-use support for page assistant ─────────────────────────

import subprocess

AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_pods",
            "description": "列出所有 Pod 及其状态(名称、阶段、重启次数)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pod",
            "description": "获取 Pod 详细信息(状态、资源、事件)",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 名称"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_logs",
            "description": "获取 Pod 最近日志",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 名称"},
                    "tail": {"type": "integer", "description": "最后 N 行", "default": 50},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cluster_status",
            "description": "获取集群整体状态(节点、资源用量、事件摘要)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell_exec",
            "description": "在宿主机上执行命令(可读可写, 支持管道/命令链/脚本/重定向)。仅极危险且不可逆的操作会被拒: 关停/重启主机、rm 根目录、mkfs/dd 擦盘、curl|sh、集群级 kubectl delete、drain、关闭 k3s/frps/frpc/yatterra-web、清空防火墙等",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的命令"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取服务器上文件的内容(限制 4000 字符)",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件绝对路径"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_gpu_status",
            "description": "获取 GPU 详细状态(每块 GPU 的利用率、显存、温度、功耗)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_resource_usage",
            "description": "获取集群资源使用详情(各 Pod 的 CPU/内存占用排名)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_services",
            "description": "列出集群中所有 Service 和端口映射(用于网络/代理分析)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_deployments",
            "description": "列出所有 Deployment 及其可用副本数和状态",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_configmaps",
            "description": "列出集群中的 ConfigMap 名称(用于配置分析)",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": f"命名空间(默认 {siteconf.GROUP_NS})", "default": siteconf.GROUP_NS},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_yaml",
            "description": "分析 Kubernetes YAML 配置文件内容，给出优化建议",
            "parameters": {
                "type": "object",
                "properties": {
                    "yaml": {"type": "string", "description": "YAML 配置内容"},
                },
                "required": ["yaml"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_audit_events",
            "description": "查询最近的审计事件(用户操作、登录、资源变更等)",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数(默认20)", "default": 20},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_users",
            "description": "列出平台所有用户及其角色",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pod_events",
            "description": "获取 Pod 的事件信息(调度、健康检查、警告等)",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 名称"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_storage_buckets",
            "description": "列出 MinIO/S3 存储桶及访问密钥状态",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_proxy_mappings",
            "description": "列出所有反向代理子域名映射及启用状态",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_gpu_per_pod",
            "description": "获取各 Pod 的 GPU 使用明细(哪个 Pod 用了哪块 GPU、显存占用)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_scheduler_state",
            "description": "获取调度器状态快照(部署任务、训练队列、GPU 分配)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_host_health",
            "description": "获取主机综合健康状态(CPU/内存/磁盘/swap/负载/k3s/frpc/nvidia)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_threat_data",
            "description": "获取安全威胁数据(攻击源IP、模式、封禁状态、地理信息)",
            "parameters": {
                "type": "object",
                "properties": {
                    "window": {"type": "string", "description": "时间窗口: 1h/3h/1d/3d/7d/all", "default": "3d"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pressure_state",
            "description": "获取资源压力状态(CPU/内存/GPU 压力指标、稳定档 level/瞬时档 level_raw、"
                           "滑窗 stats.now/avg/peak、匿名租户集中度摘要、被驱逐的 Pod、压力降级层级)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_group_events",
            "description": "获取组/Pod 的生命周期事件(调度、健康检查、OOM、重启等)",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "组名或 Pod 名"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_metrics",
            "description": "获取集群实时指标快照(CPU/内存/GPU 利用率历史序列)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_llm_usage",
            "description": "获取 LLM token 用量统计(按天/按组件/按用户汇总,用于成本分析和优化建议)",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "统计天数(默认7)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_agent_sessions",
            "description": "获取 AI 助手的会话历史列表(可用于排查 agent 行为、回顾过往对话)",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "description": "agent 模式(如 ops, build, db 等),留空返回所有"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_deploy_tasks",
            "description": "获取部署任务配置(组的自动部署脚本、仓库地址、分支等 CI/CD 配置)",
            "parameters": {
                "type": "object",
                "properties": {
                    "group": {"type": "string", "description": "组名,留空返回所有组的部署任务"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_groups",
            "description": "获取组列表及其配置(成员、GPU 分配、Pod 状态、资源配额等)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_db_status",
            "description": "获取平台数据库服务状态(运行状态、连接信息、版本等)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_mcp_servers",
            "description": "获取 MCP (Model Context Protocol) 服务器列表及配置(名称、命令、传输方式、启用状态、环境变量)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_shared_files",
            "description": "获取共享目录文件列表(用于查看用户共享的模型权重、数据集等文件)",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "子目录路径(默认根目录)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_push_status",
            "description": "获取 PWA 推送通知状态(订阅数量、VAPID 配置等)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_remote_hosts",
            "description": "获取远程主机状态(经 SSH 中继采集的主机: 磁盘/内存/GPU/vLLM 等)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pod_env",
            "description": "获取 Pod 环境变量(用于调试配置问题)",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 名称"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_file",
            "description": "浏览/读取某个 Pod 持久目录(/home/cloud)里的文件——查看容器内的项目代码、脚本、配置。name 传 Pod/组名；path 传相对 /home/cloud 的路径(如 'deploy/supervisord.conf')，省略则列出根目录。需要该 Pod 的组成员权限(比 shell_exec/read_file 宽松，普通成员即可用)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 或组名"},
                    "path": {"type": "string", "description": "相对 /home/cloud 的路径；省略=列出根目录，目录=列表，文件=内容"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_edit_file",
            "description": (
                "修改某个 Pod 持久目录(/home/cloud)里的已有文本文件(≤512KB)。"
                "修改会以 diff 卡片呈现给用户, 须等用户接受后才真正写入; "
                "用户拒绝或超时则不写任何文件。pod 传 Pod/组名, path 传相对 "
                "/home/cloud 的文件路径。修改方式二选一: new_content=整文件"
                "新内容, 或 search+replace=精确替换(search 须在文件中唯一, "
                "不唯一时请带更多上下文重试)。reason 用一句话说明修改原因"
                "(会展示给用户)。默认仅 Pod owner 可用, member 需组设置 "
                "ai_member_edit=true 放开。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pod": {"type": "string", "description": "Pod 或组名"},
                    "path": {"type": "string", "description": "相对 /home/cloud 的文件路径(须已存在)"},
                    "new_content": {"type": "string", "description": "整文件新内容(与 search/replace 二选一)"},
                    "search": {"type": "string", "description": "要替换的原文(须在文件中唯一)"},
                    "replace": {"type": "string", "description": "替换后的文本"},
                    "reason": {"type": "string", "description": "修改原因(展示给用户)"},
                },
                "required": ["pod", "path", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_code_outline",
            "description": "查看某个 Pod 项目代码的**结构与符号大纲**（哪个文件定义了哪些类/函数、目录里有哪些文件），数据来自平台维护的代码索引，一次调用即得，比逐个 pod_file 浏览快得多。name 传 Pod/组名；path 省略=顶层概览(目录树+核心文件)，传目录=该目录下文件与符号，传文件=该文件的符号表+文件头。需要该 Pod 的组成员权限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 或组名"},
                    "path": {"type": "string", "description": "相对 /home/cloud 的目录或文件路径；省略=顶层概览"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_code_find_symbol",
            "description": "在某个 Pod 的代码索引里按符号名(函数/类/方法，支持部分匹配、不区分大小写)**定位定义位置**，返回 文件:行号: 类型 符号名。当用户问「login 在哪 / X 函数定义在哪 / 授权逻辑在哪个文件」时优先用它。需要该 Pod 的组成员权限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 或组名"},
                    "symbol": {"type": "string", "description": "要查找的符号名(可为片段)"},
                },
                "required": ["name", "symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_code_grep",
            "description": "在某个 Pod 的代码文件里做**正则全文检索**，返回 文件:行号: 该行内容。当已知关键字/字符串(如某个路由、报错文本、配置项)但不知道在哪个文件时使用；也可用 path 限定在某目录/文件内检索。需要该 Pod 的组成员权限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 或组名"},
                    "pattern": {"type": "string", "description": "正则表达式(如 'def login' / 'oauth' / 'csrf')"},
                    "path": {"type": "string", "description": "可选的目录/文件前缀，限定检索范围"},
                },
                "required": ["name", "pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pod_code_search",
            "description": "对某个 Pod 的代码做**语义检索**(向量)，用于「XX 逻辑是怎么实现的 / 在哪里处理 YY」这类不知道确切符号名、只能用自然语言描述的问题。返回最相关的代码片段及出处(文件)。需要该 Pod 的组成员权限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pod 或组名"},
                    "query": {"type": "string", "description": "自然语言描述，如「用户登录时怎么校验密码」"},
                },
                "required": ["name", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "检索平台文档与运维知识库(平台使用方法、API 用法、连接方式、排障知识等)。当问题涉及平台自身用法或运维知识时优先使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索查询词"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_knowledge",
            "description": "把本次对话中值得沉淀的知识(排障过程、配置方法、结论)总结成文档存入平台知识库，供之后 AI 检索",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "文档标题(简明扼要，如「XX 服务排障记录」)"},
                    "content": {"type": "string", "description": "要沉淀的知识内容(排障过程、配置方法、结论等)"},
                    "kb": {"type": "string", "description": "目标知识库: ops(运维库,默认) 或 public(公开库,需更高权限)"},
                },
                "required": ["title", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_llm_providers",
            "description": "获取 LLM Provider 配置列表(名称/类型/Base URL/是否默认/是否启用)",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_control",
            "description": (
                "在用户当前的前端页面上执行页面操作(打开页面/点击按钮/填写输入框/"
                "高亮标记元素)。动作由用户浏览器执行: 受限模式下用户逐批确认, "
                "完全权限模式下自动执行。actions 里的 target_id 必须是页面快照中"
                "登记过的控件 id, 不要凭空编造; navigate 的 route 必须是站内以 / "
                "开头的路由。每批最多 5 个动作, 执行完等结果返回后再决定下一步。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "actions": {
                        "type": "array",
                        "description": "要执行的动作列表(最多 5 个, 顺序执行)",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string",
                                         "description": "navigate|click|fill|inspect"},
                                "target_id": {"type": "string",
                                              "description": "页面控件 id(navigate 可省略)"},
                                "value": {"type": "string",
                                          "description": "fill 要填的文本 / navigate 的站内路由"},
                            },
                            "required": ["type"],
                        },
                    },
                },
                "required": ["actions"],
            },
        },
    },
]

# ── Tool → permission mapping ─────────────────────────────────
# Every AGENT_TOOLS entry must have an entry here ("" = login only).
# The list exposed to the LLM is filtered by these perms (stream_agent),
# AND _execute_tool re-checks before running (defense in depth against
# forged tool calls / prompt injection).
TOOL_PERMS = {
    "list_pods":          "group.view",
    "get_pod":            "group.view",        # + pod member check
    "pod_logs":           "group.view",        # + pod member check
    "get_pod_events":     "group.view",        # + pod member check
    "get_pod_env":        "group.view",        # + pod member check
    "get_group_events":   "group.view",        # + pod member check
    "get_groups": "group.view",
    "cluster_status":     "infra.host.view",
    "shell_exec":         "infra.host",
    "read_file":          "infra.host",
    "get_gpu_status":     "infra.host.view",
    "get_resource_usage": "infra.host.view",
    "list_services":      "infra.host.view",
    "get_deployments":    "infra.host.view",
    "get_configmaps":     "infra.host",
    "get_gpu_per_pod":    "infra.host.view",
    "get_host_health":    "infra.host.view",
    "get_pressure_state": "infra.host.view",
    "get_metrics":        "infra.host.view",
    "get_push_status":    "infra.host.view",
    "get_remote_hosts":   "infra.host.view",
    "get_storage_buckets": "infra.storage.read",
    "get_db_status":      "infra.db.read",
    "get_proxy_mappings": "infra.proxy",
    "get_scheduler_state": "infra.scheduler",
    "get_audit_events":   "ops.audit",
    "get_threat_data":    "ops.threat",
    "get_shared_files":   "ops.shared.read",
    "get_deploy_tasks":   "ops.deploy",
    "list_users":         "admin.users",
    "get_llm_usage":      "dev.llm",
    "get_llm_providers":  "dev.llm",
    "get_agent_sessions": "dev.agent",
    "get_mcp_servers":    "dev.mcp",
    "analyze_yaml":       "",                  # pure LLM, no data access
    # login-only, but scoped by the member check in _POD_TARGET_TOOLS: a plain
    # group member may read *their own* pod's home without infra.host.
    "pod_file":           "",
    # Code-index tools: same member-scoped model as pod_file (login-only global
    # perm, real gate is the pod member check in _POD_TARGET_TOOLS).
    "pod_code_outline":     "",
    "pod_code_find_symbol": "",
    "pod_code_grep":        "",
    "pod_code_search":      "",
    # 写入类工具: 全局层面登录即可, 真正的闸门在执行处——pod 角色 owner
    # (member 需组设置 ai_member_edit=true 放开) + 账号角色下限 user
    # (见 _TOOL_MIN_ROLE) + 用户 diff 卡片确认后才落盘(见 _pod_edit_file)。
    "pod_edit_file":      "",
    "search_knowledge":   "",                  # kb_service routes by perms
    # tuple = any-of; plus a min-role floor (see _TOOL_MIN_ROLE) so guest
    # (which now carries only infra.host.view) cannot write KB docs
    "save_knowledge":     ("infra.host", "ops.audit"),
    # 页面操作工具: 动作最终由用户自己的浏览器执行(且受 browser_assistant 的
    # 敏感/危险目标规则约束), 不触碰服务端数据, 登录即可用。
    "browser_control":    "",
}

# 交互式/有状态工具: 不进 _run_tools_parallel 的线程池(池线程不继承
# contextvars, 且 browser_control/pod_edit_file 需要与前端 rendezvous),
# 一律在调用线程串行。pod_edit_file 是唯一的写入类工具, 也因此绝不并发。
_SERIAL_TOOLS = {"browser_control", "pod_edit_file"}

# Tools that target a specific pod/group: beyond the global perm, the caller
# must have member+ access to that pod (users.pod_role). Pods that are not
# groups (platform-infra pods) require infra.host instead.
_POD_TARGET_TOOLS = {"get_pod", "pod_logs", "get_pod_events",
                     "get_pod_env", "get_group_events", "pod_file",
                     "pod_code_outline", "pod_code_find_symbol",
                     "pod_code_grep", "pod_code_search",
                     "pod_edit_file"}

# Host-command tools run as root on the server (shell_exec/read_file).
# The guest role carries only infra.host.view for *viewing* host health, and
# plain user carries infra.host; neither must get root shell/file access through
# the AI — enforce a minimum account role.
# shell_exec/read_file/read of configmaps are root-equivalent (k3s.yaml, .env,
# k8s Secrets), and there is no HTTP endpoint that grants them, so they are
# floored at admin (rank 2) — tighter than any read-only perm.
_ROLE_RANK = {"guest": 0, "user": 1, "admin": 2, "super": 3}
_TOOL_MIN_ROLE = {"shell_exec": 2, "read_file": 2, "get_configmaps": 2,
                  "save_knowledge": 1,
                  # 写 pod 文件的工具: guest 账号即使被列进组成员也不放开
                  "pod_edit_file": 1}

# Paths read_file must never return, even for admin: cluster admin kubeconfig,
# platform secrets, and private keys. Matched as substring on the realpath.
_READ_FILE_DENY_STATIC = (
    "k3s.yaml", "db.conf", "/etc/shadow", "/etc/rancher/", "id_rsa",
    "id_ed25519", ".ssh/", ".pem", ".key", "authorized_keys", ".config/gh",
    "hosts.yml",
)


def _platform_roots():
    try:
        roots = siteconf.platform_roots()
        if isinstance(roots, (list, tuple)) and roots:
            clean = [os.path.abspath(str(r)) for r in roots
                     if isinstance(r, str) and r]
            if clean:
                return clean
    except Exception:
        pass
    raw = getattr(siteconf, "ROOT", "")
    if isinstance(raw, str) and raw:
        return [os.path.abspath(raw)]
    return [os.path.join(os.sep, "opt", "yatterra")]


def _read_file_deny_entries():
    entries = list(_READ_FILE_DENY_STATIC)
    for root in _platform_roots():
        entries.extend([
            os.path.join(root, ".env"),
            os.path.join(root, "web", ".env"),
            os.path.join(root, "llm.conf"),
        ])
    return tuple(dict.fromkeys(entry.lower() for entry in entries))


_READ_FILE_DENY = _read_file_deny_entries()


def _expand_perms(perms):
    """Normalize a perms argument into a set of permission strings.

    Accepts: user dict (expanded via users.expanded_perms), a set/list of
    perm strings, or None (→ empty set = login-only tools).
    """
    if perms is None:
        return set()
    if isinstance(perms, (set, frozenset, list, tuple)):
        return set(perms)
    if isinstance(perms, dict):
        try:
            import users
            return users.expanded_perms(perms)
        except Exception:
            return set()
    return set()


def _tool_allowed(name, perms, user=None):
    """True if this perm set grants tool `name`."""
    req = TOOL_PERMS.get(name)
    if req is None:
        return False   # unknown tool — never expose
    if req:
        if isinstance(req, (tuple, list)):
            # any-of permission set
            if not ("*" in perms or any(r in perms for r in req)):
                return False
        elif not ("*" in perms or req in perms):
            return False
    # login-only tools fall through to the min-role floor below —
    # pod_edit_file is login-only globally but must not be usable by guests.
    floor = _TOOL_MIN_ROLE.get(name)
    if floor is not None:
        rank = _ROLE_RANK.get((user or {}).get("role", "guest"), 0) \
            if isinstance(user, dict) else 0
        if rank < floor:
            return False
    return True


def tools_for(perms=None):
    """AGENT_TOOLS filtered to what the caller may use."""
    p = _expand_perms(perms)
    u = perms if isinstance(perms, dict) else None
    return [t for t in AGENT_TOOLS
            if _tool_allowed(t["function"]["name"], p, user=u)]


def _is_privileged(user):
    """super/admin see every pod (mirrors users.pod_role's super/admin branch)."""
    return isinstance(user, dict) and user.get("role") in ("super", "admin")


def _visible_group_names(user):
    """Group names `user` may see — same rule as api/pods.py list_pods.

    A pod is visible iff users.pod_role(user, pod) is not None; super/admin
    see everything (pod_role returns "owner" for them). Returns a set of
    group names. Never raises — on failure returns an empty set (deny).
    """
    try:
        import groups as groups_mod
        import users as users_mod
        pods = groups_mod.load_state()["groups"]
    except Exception:
        return set()
    out = set()
    for name, pod in pods.items():
        try:
            if users_mod.pod_role(user, pod):
                out.add(name)
        except Exception:
            continue
    return out


def _resolve_target_group(target, user):
    """Map a tool's `name` argument to a group name the caller may access.

    Accepts either a group name ("mygroup") or a real k8s pod name
    ("group-mygroup-<hash>-<suffix>"). Returns (group_name, error_str):
    group_name is None when the target cannot be resolved to a group the
    caller owns. This closes the old bypass where any non-group name fell
    through to "platform infra pod → infra.host" (held by user/admin).
    """
    target = (target or "").strip()
    if not target:
        return None, "缺少 Pod 名称"
    try:
        import groups as groups_mod
        import users as users_mod
        pods = groups_mod.load_state()["groups"]
    except Exception:
        return None, "权限校验失败(无法加载组状态)"

    group = target if target in pods else None
    if group is None:
        # reverse-resolve a k8s pod name → group (uses the warmed pod-name cache)
        try:
            for g, pname in groups_mod._pod_cache.get("pod_names", {}).items():
                if pname == target:
                    group = g
                    break
        except Exception:
            group = None
    if group is None:
        # prefix match: group-<group>-<hash>-<suffix>
        for g in pods:
            if target.startswith(f"group-{g}-"):
                group = g
                break
    if group is None:
        # Not a group pod. Only super/admin may touch platform infra pods;
        # everyone else is denied (HTTP /api/pods/<name> 404s non-group names).
        if _is_privileged(user):
            return None, None   # allowed, but no group scoping applies
        return None, f"权限不足: 无权访问 {target} (非本组资源)"
    try:
        if users_mod.pod_role(user, pods[group]):
            return group, None
    except Exception:
        pass
    return None, f"权限不足: 无权访问 Pod {group} (需要组成员权限)"


def _has_infra_proxy(user):
    """True if user holds the global proxy-admin perm (mirrors infra.py)."""
    if _is_privileged(user):
        return True
    try:
        import users as users_mod
        return users_mod.has_perm(user, "infra.proxy")
    except Exception:
        return False


def _check_pod_access(arguments, user, perms):
    """Pod-targeted tools: caller must be member+ of the target pod.

    Returns an error string, or None if allowed. Resolves both group names
    and real k8s pod names; anything else is denied unless super/admin.
    Checked server-side against the real user dict, so prompt injection
    cannot bypass it.
    """
    # 大多数工具用 "name" 传目标; pod_edit_file 按任务契约用 "pod"。
    target = (arguments.get("name") or arguments.get("pod") or "").strip()
    if not target:
        return None
    _group, err = _resolve_target_group(target, user)
    return err


# shell_exec 的命令闸门。策略(2026-10 起)由"只读白名单"改为"默认放行、只拦
# 极其危险的破坏性命令":复用 agent.py 的 ops 黑名单(agent._ops_denied),它是
# 唯一策略源——根目录/顶层系统目录的 rm、mkfs/dd 擦盘、reboot/shutdown、fork
# bomb、curl|sh、chmod/chown -R /、重定向覆盖系统目录、集群级 kubectl delete、
# drain、关掉 k3s/frps/frpc/yatterra-web、网络自锁(iptables -F / ip link down)等。
# 除此之外的一切命令(管道、命令链、子shell、重定向、sed -i、tee、任意脚本)都
# 放行,以便 AI 真正能干活。execution 走 shell=True。
#
# 注意: shell_exec 以宿主机 root 运行, 属于高权限面; 收紧请改 agent._DENY_PATTERNS。
def _is_shell_safe(cmd):
    """[已由 host_cmd_decision 白名单取代, 保留供参考/向后兼容]

    旧语义: 只要不命中 denylist 即视为安全(黑名单)。现 shell_exec 执行前改用
    agent.host_cmd_decision —— 只有只读白名单命令直接执行, 其余转审批。"""
    if not cmd or not cmd.strip():
        return False
    try:
        import agent
        if agent._ops_denied(cmd):
            return False
    except Exception:
        # 宁可兜底拒绝也不放行未校验的命令
        return False
    return True


def _audit_scrub(text):
    """Redact likely credentials/tokens before writing an audit line.

    Mirrors pwa_alerts._safe_text so the audit log never records secrets
    that a tool argument or result may carry. Never raises.
    """
    try:
        import re as _re
        text = str(text or "")
        text = _re.sub(
            r"(?i)(token|password|passwd|secret|authorization|api[_-]?key)\s*[:=]\s*[^\s,;\"}]+",
            r"\1=[redacted]", text)
        text = _re.sub(r"(?i)(https?://)([^/@\s]+):([^/@\s]+)@", r"\1[redacted]@", text)
        text = _re.sub(r"(?i)(bearer\s+|basic\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", text)
        return text
    except Exception:
        return str(text or "")


# Short TTL cache for the heavy read tools. These shell out (kubectl /
# nvidia-smi) or walk a pod's source, and a single conversation re-asks them
# constantly ("看下这个 pod" → status, events, env, logs). A few seconds of
# reuse removes the repeat cost without serving visibly stale data. Tools not
# listed here are never cached (pod_logs deliberately so — it is time-critical).
_TOOL_TTL = {
    "get_pod": 15,
    "get_pod_events": 20,
    "get_pod_env": 30,
    "cluster_status": 20,
    "get_gpu_status": 10,
    "get_resource_usage": 15,
    "pod_code_grep": 300,      # heaviest: reads up to 400 source files
}


def _cache_scope(user):
    """Cache partition key. Tool results are permission-scoped, so they must
    never be shared across callers — partition by username."""
    if isinstance(user, dict):
        return str(user.get("username") or "")
    return ""


def _execute_tool_cached(name, arguments, user=None):
    """_execute_tool_inner wrapped in a short TTL cache for heavy read tools."""
    ttl = _TOOL_TTL.get(name, 0)
    if ttl <= 0:
        return _execute_tool_inner(name, arguments, user=user)
    try:
        import kvcache
        try:
            blob = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        except Exception:
            blob = str(arguments)
        digest = hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]
        key = f"ai:tool:{name}:{_cache_scope(user)}:{digest}"
        cached = kvcache.get(key)
        if isinstance(cached, str):
            return cached
        result = _execute_tool_inner(name, arguments, user=user)
        # Never cache a refusal: a transient access error would stick for the
        # whole TTL and look like a permanent denial.
        if isinstance(result, str) and not result.startswith("权限不足"):
            kvcache.set(key, result, ttl)
        return result
    except Exception:
        # Redis down / serialisation quirk — behave exactly as if uncached.
        return _execute_tool_inner(name, arguments, user=user)


def _execute_tool(name, arguments, user=None):
    """Execute a tool call, audit it, and return the result string.

    Auditing mirrors agent.py (one record per tool call, ~:2012). It is
    strictly best-effort: a lazy import + try/except guarantee an audit
    failure can never affect tool execution. Args/result are truncated and
    scrubbed of likely secrets before being written.
    """
    result = _execute_tool_cached(name, arguments, user=user)
    try:
        import audit as audit_mod
        try:
            args_str = json.dumps(arguments, ensure_ascii=False)
        except Exception:
            args_str = str(arguments)
        detail = (f"tool={name} "
                  f"args={_audit_scrub(args_str)[:300]} "
                  f"result={_audit_scrub(result)[:300]}")
        actor = user.get("username") if isinstance(user, dict) else None
        audit_mod.record("ai_tool", detail=detail, actor=actor)
    except Exception:
        pass
    return result


def _execute_tool_inner(name, arguments, user=None):
    """Execute a tool call and return the result string.

    `user` is the caller's user dict (or a perm set). Permission is
    re-checked here even though the tool list given to the LLM was already
    filtered — a forged/hallucinated tool call must not bypass perms.
    """
    try:
        perms = _expand_perms(user)
        if not _tool_allowed(name, perms, user=user):
            req = TOOL_PERMS.get(name)
            if isinstance(req, (tuple, list)):
                req = " 或 ".join(req)
            if req:
                return f"权限不足: 工具 {name} 需要 {req} 权限"
            floor = _TOOL_MIN_ROLE.get(name)
            if floor is not None:
                _need = {v: k for k, v in _ROLE_RANK.items()}.get(floor, "?")
                return f"权限不足: 工具 {name} 需要不低于 {_need} 的账号角色"
            return f"权限不足: 未知工具 {name}"
        if name in _POD_TARGET_TOOLS:
            denied = _check_pod_access(arguments, user, perms)
            if denied:
                return denied

        if name == "list_pods":
            # Scoped to the caller's own groups — mirrors api/pods.py list_pods.
            try:
                import groups as groups_mod
                import users as users_mod
                pods = groups_mod.load_state()["groups"]
            except Exception:
                return "无法加载组状态"
            lines = []
            for gname, pod in pods.items():
                role = users_mod.pod_role(user, pod)
                if role is None:
                    continue
                lines.append(
                    f"{gname}: 状态 {groups_mod.pod_status(gname)}, "
                    f"GPU {pod.get('gpus', [])}, CPU {pod.get('cpu', '?')}, "
                    f"内存 {pod.get('mem', '?')}, 我的角色 {role}")
            return "\n".join(lines) if lines else "你暂无可见的 Pod"

        elif name == "get_pod":
            _g, _err = _resolve_target_group(arguments.get("name", ""), user)
            if _err:
                return _err
            if _g is None:
                pod_name = arguments.get("name", "")
            else:
                import groups as groups_mod
                pod_name = groups_mod.resolve_pod_name(_g) or _g
            r = subprocess.run(
                ["kubectl", "get", "pod", pod_name, "-n", siteconf.GROUP_NS, "-o", "json"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode != 0:
                return f"错误: {r.stderr[:500]}"
            try:
                d = json.loads(r.stdout)
                status = d.get("status", {})
                spec = d.get("spec", {})
                info = (
                    f"名称: {d['metadata']['name']}\n"
                    f"状态: {status.get('phase', '?')}\n"
                    f"节点: {spec.get('nodeName', '?')}\n"
                    f"容器: {len(spec.get('containers', []))}\n"
                    f"重启: {sum(c.get('restartCount', 0) for c in status.get('containerStatuses', []))}\n"
                )
                conditions = status.get("conditions", [])
                for c in conditions:
                    if c.get("status") != "True":
                        info += f"⚠ {c.get('type')}: {c.get('message', '')[:200]}\n"
                return info
            except Exception:
                return r.stdout[:3000]

        elif name == "pod_logs":
            _g, _err = _resolve_target_group(arguments.get("name", ""), user)
            if _err:
                return _err
            if _g is None:
                pod_name = arguments.get("name", "")
            else:
                import groups as groups_mod
                pod_name = groups_mod.resolve_pod_name(_g) or _g
            tail = arguments.get("tail", 50)
            r = subprocess.run(
                ["kubectl", "logs", pod_name, "-n", siteconf.GROUP_NS, f"--tail={tail}"],
                capture_output=True, text=True, timeout=15,
            )
            output = r.stdout[:4000]
            if r.stderr and "error" not in r.stdout.lower():
                output += f"\nSTDERR: {r.stderr[:500]}"
            return output or "(无日志)"

        elif name == "cluster_status":
            parts = []
            for cmd in [
                ["kubectl", "get", "nodes", "-o", "wide", "--no-headers"],
                ["kubectl", "top", "nodes"],
                ["kubectl", "get", "events", "--field-selector", "type=Warning",
                 "--sort-by=-lastTimestamp", "--no-headers"],
            ]:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if r.returncode == 0 and r.stdout.strip():
                    parts.append(r.stdout[:2000])
            return "\n---\n".join(parts) if parts else "无法获取集群状态"

        elif name == "shell_exec":
            cmd = arguments.get("command", "").strip()
            if not cmd:
                return "空命令"
            # 宿主 root 命令面: 唯一策略源 agent.host_cmd_decision(白名单默认拒绝)。
            #   deny    → 命中黑名单, 拒绝;
            #   allow   → 单条只读白名单命令, 直接以 root 执行;
            #   confirm → 其余一切, 转入审批队列(由 admin 批准后执行), 不直接执行。
            try:
                import agent as _agent
                _decision = _agent.host_cmd_decision(cmd)
            except Exception:
                _decision = "confirm"  # 无法完成校验 → 保守拒绝
            if _decision == "deny":
                return ("安全限制: 该命令命中危险操作黑名单(rm 根/顶层系统目录、mkfs/dd "
                        "擦盘、reboot/shutdown、curl|sh、重定向覆盖系统目录、集群级 kubectl "
                        "delete、drain、关闭 k3s/frps/frpc/yatterra-web、iptables -F/ip link "
                        "down、SSH 后门/账号提权/cron 持久化/密钥读取 等)。换一种方式重试")
            if _decision != "allow":
                # 非只读白名单命令 → 走 cmd_policy 规则柜子自动裁决(2026-12):
                #   allow  → LLM 评审放行, 直接执行(留痕在 approvals);
                #   deny   → 自动拒绝;
                #   queue  → uncertain+高危/LLM 失败 → 人工队列。
                # 审批闸关闭(mode=off)时不再入队, 直接 fail-closed 拒绝。
                try:
                    import approvals as _approvals
                    if _approvals.mode() == "off":
                        return ("安全限制: 该命令不在宿主只读白名单, 且审批闸已关闭"
                                "(YATTERRA_APPROVAL_MODE=off) → fail-closed 拒绝, 未执行。")
                    try:
                        import cmd_policy as _cp
                        _v = _cp.decide("run", {"command": cmd}, "host", None)
                    except Exception:
                        _v = None
                    if _v and _v.get("decision") == "allow":
                        pass  # LLM 放行 → 落到下方执行
                    elif _v and _v.get("decision") == "deny":
                        return (f"安全限制: 该命令被自动审批拒绝({_v.get('layer')}):"
                                f"{_v.get('reason')}。换一种方式重试")
                    else:
                        return _approvals.submit(
                            "run", {"command": cmd}, "host", None, None, None, user,
                            reason="AI 交互式 shell_exec 非白名单命令")
                except Exception:
                    return ("安全限制: 交互式 shell_exec 仅放行宿主只读白名单命令"
                            "(如 df/journalctl/systemctl status/kubectl get/nvidia-smi 等)。"
                            "需要执行其它命令请改用 ops agent(走审批流), 或由管理员在审批页处理。")
            r = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=15,
            )
            output = r.stdout[:4000]
            if r.stderr:
                output += f"\nSTDERR: {r.stderr[:500]}"
            return output or "(无输出)"

        elif name == "read_file":
            path = arguments.get("path", "").strip()
            if not path:
                return "空路径"
            # Security: no path traversal
            if ".." in path or not path.startswith("/"):
                return "安全限制: 仅允许绝对路径且不含 .."
            # Sensitive-path denylist: kubeconfig, platform secrets, private keys.
            _rp = os.path.realpath(path)
            if any(d in _rp.lower() for d in _read_file_deny_entries()):
                return "安全限制: 该路径属于敏感文件,禁止读取"
            try:
                with open(path) as f:
                    return f.read(4000)
            except OSError as e:
                return f"读取失败: {e}"

        elif name == "get_gpu_status":
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode != 0:
                return f"GPU 查询失败: {r.stderr[:300]}"
            lines = r.stdout.strip().split("\n")
            result = []
            for line in lines:
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 7:
                    result.append(f"GPU {parts[0]}: {parts[1]}, 利用率 {parts[2]}%, 显存 {parts[3]}/{parts[4]} MB, 温度 {parts[5]}°C, 功耗 {parts[6]}/{parts[7]} W")
            return "\n".join(result) if result else "无 GPU 数据"

        elif name == "get_resource_usage":
            parts = []
            r = subprocess.run(["kubectl", "top", "pods", "-n", siteconf.GROUP_NS,
                                "--sort-by=cpu", "--no-headers"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                visible = _visible_group_names(user)
                rows = []
                try:
                    import groups as groups_mod
                    groups_mod.all_pod_statuses()   # warm pod-name cache
                    name_to_group = {pn: g for g, pn
                                     in groups_mod._pod_cache.get("pod_names", {}).items()}
                except Exception:
                    name_to_group = {}
                for line in r.stdout.splitlines():
                    pname = line.split()[0] if line.split() else ""
                    grp = name_to_group.get(pname)
                    if grp in visible:
                        rows.append(line)
                if rows:
                    parts.append("Pod 资源占用排名(CPU):\n" + "\n".join(rows)[:2000])
            r = subprocess.run(["kubectl", "top", "nodes", "--no-headers"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                parts.append("节点资源使用:\n" + r.stdout[:1000])
            return "\n---\n".join(parts) if parts else "无法获取资源使用数据"

        elif name == "list_services":
            r = subprocess.run(
                ["kubectl", "get", "svc", "-o", "wide", "--no-headers"],
                capture_output=True, text=True, timeout=10,
            )
            return r.stdout[:3000] if r.returncode == 0 else f"错误: {r.stderr[:500]}"

        elif name == "get_deployments":
            r = subprocess.run(
                ["kubectl", "get", "deployments", "-o", "wide", "--no-headers"],
                capture_output=True, text=True, timeout=10,
            )
            return r.stdout[:3000] if r.returncode == 0 else f"错误: {r.stderr[:500]}"

        elif name == "get_configmaps":
            ns = arguments.get("namespace", siteconf.GROUP_NS)
            r = subprocess.run(
                ["kubectl", "get", "configmaps", "-n", ns, "--no-headers"],
                capture_output=True, text=True, timeout=10,
            )
            return r.stdout[:3000] if r.returncode == 0 else f"错误: {r.stderr[:500]}"

        elif name == "analyze_yaml":
            yaml_content = arguments.get("yaml", "")
            if not yaml_content.strip():
                return "空 YAML 内容"
            # Use LLM to analyze the YAML
            try:
                result = llm.chat(
                    f"分析以下 Kubernetes YAML 配置，给出优化建议（资源限制、安全性、健康检查、副本数等）：\n\n{yaml_content[:3000]}",
                    system="你是 K8s 配置专家。分析 YAML 配置的问题和优化建议。简洁输出。",
                    max_tokens=1024, caller="ai_tool_yaml",
                )
                return result
            except Exception as e:
                return f"分析失败: {e}"

        elif name == "get_audit_events":
            limit = arguments.get("limit", 20)
            try:
                import audit as audit_mod
                entries = audit_mod.audit_entries(limit=limit)
                if not entries:
                    return "暂无审计事件"
                lines = []
                for e in entries:
                    ts = e.get("ts", e.get("time", ""))
                    actor = e.get("actor", e.get("user", "?"))
                    action = e.get("action", "?")
                    target = e.get("target", "")
                    ok = "✓" if e.get("ok", True) else "✗"
                    detail = f"{ts} [{ok}] {actor} {action}"
                    if target:
                        detail += f" {target}"
                    lines.append(detail)
                return "\n".join(lines)
            except Exception as e:
                return f"查询审计失败: {e}"

        elif name == "list_users":
            try:
                import users as users_mod
                ulist = users_mod.list_users()
                if not ulist:
                    return "暂无用户"
                lines = []
                for u in ulist:
                    uname = u.get("username", u.get("user", "?"))
                    role = u.get("role", "?")
                    lines.append(f"{uname} (角色: {role})")
                return "\n".join(lines)
            except Exception as e:
                return f"查询用户失败: {e}"

        elif name == "get_pod_events":
            _g, _err = _resolve_target_group(arguments.get("name", ""), user)
            if _err:
                return _err
            if _g is None:
                pname = arguments.get("name", "")
            else:
                import groups as groups_mod
                pname = groups_mod.resolve_pod_name(_g) or _g
            if not pname:
                return "缺少 Pod 名称"
            out = subprocess.run(
                ["kubectl", "get", "events", "-n", siteconf.GROUP_NS,
                 "--field-selector", f"involvedObject.name={pname}",
                 "--sort-by", ".lastTimestamp"],
                capture_output=True, text=True, timeout=15,
            )
            if out.returncode != 0:
                return f"kubectl 失败: {out.stderr.strip()}"
            return out.stdout.strip() or "无事件"

        elif name == "get_storage_buckets":
            try:
                import minio_svc
                bs = minio_svc.buckets()
                if not bs:
                    return "暂无存储桶"
                lines = []
                for b in bs:
                    if isinstance(b, dict):
                        lines.append(f"  {b.get('name', '?')}: {b.get('size', '?')} 对象 {b.get('objects', '?')}")
                    else:
                        lines.append(f"  {b}")
                try:
                    keys = minio_svc.list_keys()
                    if isinstance(keys, list):
                        lines.append(f"访问密钥: {len(keys)} 个")
                        for k in keys[:5]:
                            if isinstance(k, dict):
                                lines.append(f"    {k.get('label', k.get('id', '?'))}: bucket={k.get('bucket', '?')}, perm={k.get('perm', '?')}")
                            else:
                                lines.append(f"    {k}")
                except Exception:
                    pass
                return "\n".join(lines)
            except Exception as e:
                return f"查询存储失败: {e}"

        elif name == "get_proxy_mappings":
            try:
                import proxy_map
                maps = proxy_map.list_mappings()
                if not maps:
                    return "暂无代理映射"
                # Non-admins only see mappings bound to their own pods —
                # mirrors api/infra.py infra_proxy_list.
                privileged = _is_privileged(user) or _has_infra_proxy(user)
                if not privileged:
                    visible = _visible_group_names(user)
                    maps = [m for m in maps if m.get("pod") in visible]
                lines = []
                for m in maps:
                    en = "✓" if m.get("enabled", True) else "✗"
                    lines.append(f"  {m.get('subdomain', '?')} → :{m.get('port', '?')} [{en}] {m.get('note', '')}")
                return "\n".join(lines) if lines else "你暂无可见的代理映射"
            except Exception as e:
                return f"查询代理失败: {e}"

        elif name == "get_gpu_per_pod":
            try:
                import gpu_stats
                usage = gpu_stats.per_pod_usage()
                if not usage:
                    return "暂无 Pod GPU 使用数据"
                visible = _visible_group_names(user)
                try:
                    import groups as groups_mod
                    groups_mod.all_pod_statuses()   # warm pod-name cache
                    name_to_group = {pn: g for g, pn
                                     in groups_mod._pod_cache.get("pod_names", {}).items()}
                except Exception:
                    name_to_group = {}

                def _allowed(pod_key):
                    grp = name_to_group.get(pod_key)
                    if grp is None:
                        # key may already be a group name
                        grp = pod_key if pod_key in visible else None
                    return grp in visible

                lines = []
                if isinstance(usage, dict):
                    for pod, info in usage.items():
                        if not _allowed(pod):
                            continue
                        if isinstance(info, dict):
                            # {gpu_id: mem_used_mb}
                            for gpu_id, mem in info.items():
                                lines.append(f"  {pod}: GPU {gpu_id}, 显存 {mem} MB")
                        elif isinstance(info, list):
                            for g in info:
                                if isinstance(g, dict):
                                    lines.append(f"  {pod}: GPU {g.get('gpu', g.get('gpu_id', '?'))}, 显存 {g.get('mem_used', '?')}/{g.get('mem_total', '?')} MB")
                                else:
                                    lines.append(f"  {pod}: {g}")
                        else:
                            lines.append(f"  {pod}: {info}")
                elif isinstance(usage, list):
                    for u in usage:
                        if isinstance(u, dict):
                            if not _allowed(u.get("pod", "")):
                                continue
                            lines.append(f"  {u.get('pod', '?')}: GPU {u.get('gpu', u.get('gpu_id', '?'))}, 显存 {u.get('mem_used', '?')}/{u.get('mem_total', '?')} MB")
                        else:
                            lines.append(f"  {u}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询 GPU 使用失败: {e}"

        elif name == "get_scheduler_state":
            try:
                import scheduler
                snap = scheduler.snapshot()
                deps = snap.get("deploys", []) if isinstance(snap, dict) else []
                trains = snap.get("queued_trains", []) if isinstance(snap, dict) else []
                gpus = snap.get("gpus", []) if isinstance(snap, dict) else []
                lines = []
                lines.append(f"部署任务: {len(deps)} 个")
                lines.append(f"训练队列: {len(trains)} 个")
                lines.append(f"GPU 分配: {len(gpus)} 块")
                for d in deps[:10]:
                    lines.append(f"  部署 {d.get('name', '?')}: {d.get('status', '?')}")
                for t in trains[:10]:
                    lines.append(f"  训练 {t.get('name', '?')}: {t.get('status', '?')}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询调度器失败: {e}"

        elif name == "get_host_health":
            try:
                import host_health
                h = host_health.host_health()
                if not isinstance(h, dict):
                    return str(h)[:2000]
                lines = []
                mem = h.get("mem", {})
                if isinstance(mem, dict):
                    lines.append(f"内存: {mem.get('used_pct', '?')}% ({mem.get('used_h', mem.get('used', '?'))}/{mem.get('total_h', mem.get('total', '?'))})")
                load = h.get("load", {})
                if isinstance(load, dict):
                    lines.append(f"负载: {load.get('load1', '?')} {load.get('load5', '?')} {load.get('load15', '?')}")
                swap = h.get("swap", {})
                if isinstance(swap, dict):
                    lines.append(f"Swap: {swap.get('used_pct', '?')}%")
                disk = h.get("disk", [])
                if isinstance(disk, list):
                    for d in disk[:4]:
                        if isinstance(d, dict):
                            lines.append(f"磁盘 {d.get('mount', '?')}: {d.get('used_pct', '?')}% ({d.get('used_h', '?')}/{d.get('total_h', '?')})")
                elif isinstance(disk, dict):
                    lines.append(f"磁盘: {disk.get('used_pct', '?')}%")
                uptime = h.get("uptime", {})
                if isinstance(uptime, dict):
                    lines.append(f"运行: {uptime.get('human', '?')}")
                k3s = h.get("k3s", {})
                if isinstance(k3s, dict):
                    nodes = k3s.get("nodes", [])
                    if isinstance(nodes, list):
                        lines.append(f"K3s: {len(nodes)} 节点")
                    else:
                        lines.append(f"K3s: {k3s.get('count', '?')} 节点")
                frpc = h.get("frpc", {})
                if isinstance(frpc, dict) and frpc:
                    lines.append(f"FRP: {frpc.get('running', '?')}/{frpc.get('total', '?')} 隧道")
                nv = h.get("nvidia", {})
                if isinstance(nv, dict) and nv.get("count", 0):
                    lines.append(f"GPU: {nv.get('count', '?')} 块, 驱动 {nv.get('driver_version', '?')}")
                return "\n".join(lines) if lines else "暂无主机健康数据"
            except Exception as e:
                return f"查询主机健康失败: {e}"

        elif name == "get_threat_data":
            window = arguments.get("window", "3d")
            if window not in ("1h", "3h", "1d", "3d", "7d", "all"):
                window = "3d"
            try:
                import json as _json
                path = os.path.join(siteconf.HONEYPOT_DIR, f"feed_{window}.json")
                with open(path) as f:
                    data = _json.load(f)
                attacks = data.get("attacks", [])
                stats = data.get("stats", {})
                lines = [f"攻击总数: {stats.get('total_attacks', 0)}, 封禁: {stats.get('total_banned', 0)}"]
                for a in attacks[:20]:
                    lines.append(f"  {a.get('ip', '?')} ({a.get('city', '?')}, {a.get('country', '?')}): {a.get('pattern', '?')}, {a.get('count', 0)} 次{' [封禁]' if a.get('banned') else ''}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询威胁数据失败: {e}"

        elif name == "get_pressure_state":
            try:
                import priority_kill
                st = priority_kill.read_pressure()
                if not st:
                    return "暂无压力数据"
                # 裁剪租户块: 匿名份额最多 10 条/维 × 每卡一组, 全量灌进上下文
                # 又长又没用; 只留规模与集中度摘要, 分布细节让 agent 直接读文件。
                tenants = None
                if isinstance(st, dict):
                    tenants = st.pop("tenants", None) or None
                lines = []
                if isinstance(st, dict):
                    for key, val in st.items():
                        if isinstance(val, dict):
                            lines.append(f"{key}:")
                            for k2, v2 in val.items():
                                lines.append(f"  {k2}: {v2}")
                        elif isinstance(val, list) and len(val) > 8:
                            lines.append(f"{key}: [{len(val)} items]")
                        else:
                            lines.append(f"{key}: {val}")
                else:
                    lines.append(str(st)[:2000])
                if tenants:
                    n = tenants.get("n")
                    top = tenants.get("top")
                    lines.append(f"tenants: 共 {n} 组, 最大 CPU 份额 {top}"
                                 " (匿名分布, 明细见 /shared/pressure/pressure.json)")
                return "\n".join(lines)
            except Exception as e:
                return f"查询压力状态失败: {e}"

        elif name == "get_group_events":
            gname = arguments.get("name", "")
            if not gname:
                return "缺少组名"
            try:
                import lifecycle
                events = lifecycle.group_events(gname)
                if not events:
                    return f"组 {gname} 无事件"
                lines = []
                for ev in events[:30]:
                    if isinstance(ev, dict):
                        lines.append(f"  {ev.get('ts', '?')} {ev.get('type', '?')} {ev.get('message', '')}")
                    else:
                        lines.append(f"  {ev}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询组事件失败: {e}"

        elif name == "get_metrics":
            try:
                import metrics
                snap = metrics.metrics_now()
                if not snap:
                    return "暂无指标数据"
                lines = []
                if isinstance(snap, dict):
                    for key, val in snap.items():
                        if isinstance(val, (int, float)):
                            lines.append(f"{key}: {val}")
                        elif isinstance(val, dict):
                            lines.append(f"{key}: {', '.join(f'{k}={v}' for k, v in val.items())}")
                else:
                    lines.append(str(snap)[:2000])
                return "\n".join(lines)
            except Exception as e:
                return f"查询指标失败: {e}"

        elif name == "get_llm_usage":
            days = arguments.get("days", 7)
            try:
                import llm_usage
                lines = []
                # Total summary
                total = llm_usage.total_summary(days=days)
                lines.append(f"=== 总计({days}天) ===")
                if isinstance(total, dict):
                    for k, v in total.items():
                        lines.append(f"  {k}: {v}")
                # Per-day breakdown
                day_data = llm_usage.day_summary(days=days)
                lines.append("\n=== 按天 ===")
                if isinstance(day_data, list):
                    for d in day_data[:days]:
                        lines.append(f"  {d}")
                elif isinstance(day_data, dict):
                    for k, v in list(day_data.items())[:days]:
                        lines.append(f"  {k}: {v}")
                # Top users — only super/admin may see the cross-user board.
                # Everyone else sees their own usage only (no HTTP endpoint
                # exposes platform-wide top users to non-admins).
                caller = (user or {}).get("username") if isinstance(user, dict) else None
                top = llm_usage.top_users(days=days, limit=10)
                lines.append("\n=== Top 用户 ===")
                if isinstance(top, list):
                    for u in top[:10]:
                        if isinstance(u, dict):
                            uname = u.get("user", u.get("username", "?"))
                            if not _is_privileged(user) and uname != caller:
                                continue
                            lines.append(f"  {uname}: {u.get('total', u.get('tokens', '?'))} tokens, {u.get('calls', '?')} calls")
                        else:
                            lines.append(f"  {u}")
                # Component breakdown
                comp = llm_usage.component_summary(days=days)
                lines.append("\n=== 按组件 ===")
                if isinstance(comp, list):
                    for c in comp[:10]:
                        lines.append(f"  {c}")
                elif isinstance(comp, dict):
                    for k, v in list(comp.items())[:10]:
                        lines.append(f"  {k}: {v}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询 LLM 用量失败: {e}"

        elif name == "get_agent_sessions":
            mode = arguments.get("mode", "")
            caller = (user or {}).get("username") if isinstance(user, dict) else None
            try:
                import agent_runs
                lines = []
                if mode:
                    modes = [mode]
                else:
                    # Derive the mode list from the agent registry (which
                    # includes custom agents) instead of a hardcoded list
                    # that drifts out of sync with agent_conf.
                    try:
                        import agent_conf
                        modes = [a["id"] for a in agent_conf.load_agents()
                                 if a.get("id")]
                    except Exception:
                        modes = []
                for m in modes:
                    try:
                        # Scope to the caller — the HTTP endpoint
                        # (api/agents.py agents_sessions) does the same.
                        sessions = agent_runs.list_sessions(m, caller)
                        if sessions:
                            lines.append(f"=== {m} ===")
                            if isinstance(sessions, list):
                                for s in sessions[:10]:
                                    if isinstance(s, dict):
                                        lines.append(f"  {s.get('id', s.get('session_id', '?'))}: {s.get('title', s.get('name', '?'))} ({s.get('turns', '?')} turns)")
                                    else:
                                        lines.append(f"  {s}")
                    except Exception:
                        pass
                return "\n".join(lines) if lines else "暂无 agent 会话"
            except Exception as e:
                return f"查询 agent 会话失败: {e}"

        elif name == "get_deploy_tasks":
            group = arguments.get("group", "")
            visible = _visible_group_names(user)
            try:
                import deploys
                lines = []
                if group:
                    if group not in visible:
                        return f"权限不足: 无权查看组 {group} 的部署任务"
                    tasks = deploys.list_for(group)
                    lines.append(f"=== 组 {group} 的部署任务 ===")
                    if isinstance(tasks, list):
                        for t in tasks:
                            if isinstance(t, dict):
                                lines.append(f"  {t.get('id', t.get('name', '?'))}: repo={t.get('repo', '?')}, branch={t.get('branch', '?')}, script={t.get('script', t.get('script_path', '?'))}, enabled={t.get('enabled', '?')}")
                            else:
                                lines.append(f"  {t}")
                else:
                    state = deploys.load()
                    lines.append("=== 所有部署任务 ===")
                    if isinstance(state, dict):
                        for g, tasks in state.items():
                            if g not in visible:
                                continue
                            if isinstance(tasks, list):
                                lines.append(f"  组 {g}: {len(tasks)} 个任务")
                                for t in tasks[:5]:
                                    if isinstance(t, dict):
                                        lines.append(f"    {t.get('id', t.get('name', '?'))}: repo={t.get('repo', '?')}, branch={t.get('branch', '?')}")
                    elif isinstance(state, list):
                        for t in state[:20]:
                            lines.append(f"  {t}")
                return "\n".join(lines) if lines else "暂无部署任务"
            except Exception as e:
                return f"查询部署任务失败: {e}"

        elif name == "get_groups":
            try:
                import groups as groups_mod
                state = groups_mod.load_state()
                visible = _visible_group_names(user)
                lines = []
                if isinstance(state, dict):
                    groups_list = state.get("groups", state)
                    if isinstance(groups_list, list):
                        for g in groups_list:
                            if isinstance(g, dict):
                                name = g.get("name", g.get("group", "?"))
                                if name not in visible:
                                    continue
                                members = g.get("members", [])
                                gpu = g.get("gpu_ids", g.get("gpus", []))
                                cpu = g.get("cpu", g.get("millicpu", "?"))
                                mem = g.get("memory", g.get("mem", "?"))
                                lines.append(f"  {name}: 成员 {len(members) if isinstance(members, list) else members}, GPU {gpu}, CPU {cpu}, 内存 {mem}")
                    elif isinstance(groups_list, dict):
                        for name, g in groups_list.items():
                            if name not in visible:
                                continue
                            if isinstance(g, dict):
                                members = g.get("members", [])
                                gpu = g.get("gpu_ids", g.get("gpus", []))
                                lines.append(f"  {name}: 成员 {len(members) if isinstance(members, list) else members}, GPU {gpu}")
                # Pod statuses (only visible groups)
                try:
                    statuses = groups_mod.all_pod_statuses()
                    if isinstance(statuses, dict):
                        rows = [f"  {sname}: {phase}" for sname, phase
                                in statuses.items() if sname in visible]
                        if rows:
                            lines.append("\n=== Pod 状态 ===")
                            lines.extend(rows)
                except Exception:
                    pass
                return "\n".join(lines) if lines else "你暂无可见的组"
            except Exception as e:
                return f"查询组失败: {e}"

        elif name == "get_db_status":
            try:
                import db_svc
                st = db_svc.status()
                lines = []
                if isinstance(st, dict):
                    for k, v in st.items():
                        lines.append(f"  {k}: {v}")
                else:
                    lines.append(str(st)[:2000])
                return "\n".join(lines) if lines else "暂无数据库状态"
            except Exception as e:
                return f"查询数据库状态失败: {e}"

        elif name == "get_mcp_servers":
            try:
                import json as _json
                mcp_file = siteconf.path("mcp_servers.json")
                try:
                    with open(mcp_file) as f:
                        servers = _json.load(f)
                except FileNotFoundError:
                    servers = []
                if not servers:
                    return "暂无 MCP 服务器"
                lines = []
                if isinstance(servers, dict):
                    servers = servers.get("servers", list(servers.values()))
                for s in servers:
                    if isinstance(s, dict):
                        name = s.get("name", s.get("id", "?"))
                        cmd = s.get("command", "?")
                        transport = s.get("transport", "stdio")
                        enabled = s.get("enabled", True)
                        args = s.get("args", [])
                        env_keys = list(s.get("env", {}).keys()) if isinstance(s.get("env"), dict) else []
                        lines.append(f"  {name}: cmd={cmd}, transport={transport}, enabled={enabled}, args={args}, env_keys={env_keys}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询 MCP 服务器失败: {e}"

        elif name == "get_shared_files":
            path = arguments.get("path", "")
            try:
                import shared as shared_mod
                entries, cur = shared_mod.list_dir(path)
                lines = [f"当前目录: {cur}"]
                if isinstance(entries, list):
                    for e in entries[:50]:
                        if isinstance(e, dict):
                            is_dir = e.get("is_dir", e.get("type") == "dir")
                            name = e.get("name", "?")
                            size = e.get("size", "")
                            lines.append(f"  {'📁' if is_dir else '📄'} {name} {f'({size})' if size else ''}")
                        else:
                            lines.append(f"  {e}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询共享文件失败: {e}"

        elif name == "get_push_status":
            try:
                import json as _json
                subs_file = siteconf.web_path("push_subscriptions.json")
                try:
                    with open(subs_file) as f:
                        subs = _json.load(f)
                except FileNotFoundError:
                    subs = []
                count = len(subs) if isinstance(subs, list) else len(subs) if isinstance(subs, dict) else 0
                vapid_ok = False
                try:
                    with open(siteconf.web_path("vapid.json")) as f:
                        vapid_ok = True
                except FileNotFoundError:
                    pass
                return f"推送通知: {count} 个订阅, VAPID {'已配置' if vapid_ok else '未配置'}"
            except Exception as e:
                return f"查询推送状态失败: {e}"

        elif name == "get_remote_hosts":
            try:
                import remote_hosts
                hosts = remote_hosts.all_hosts()
                if not hosts:
                    return "暂无远程主机"
                lines = [f"远程主机: {len(hosts)} 台"]
                for h in hosts:
                    if isinstance(h, dict):
                        d = h.get("data", h)
                        name = h.get("name", h.get("host", "?"))
                        err = d.get("error") if isinstance(d, dict) else None
                        if err:
                            lines.append(f"  {name}: 采集失败 - {err}")
                            continue
                        kernel = d.get("kernel_os", {}) if isinstance(d, dict) else {}
                        load = d.get("load", {}) if isinstance(d, dict) else {}
                        mem = d.get("mem", {}) if isinstance(d, dict) else {}
                        nvidia = d.get("nvidia", {}) if isinstance(d, dict) else {}
                        vllm = d.get("vllm") if isinstance(d, dict) else None
                        uptime = d.get("uptime", {}) if isinstance(d, dict) else {}
                        lines.append(f"  {name}: {kernel.get('os_pretty', '?')}, 内核 {kernel.get('release', '?')}")
                        lines.append(f"    负载: {load.get('load1', '?')} / {load.get('load5', '?')} / {load.get('load15', '?')}")
                        lines.append(f"    内存: {mem.get('used_h', '?')} / {mem.get('total_h', '?')} ({mem.get('used_pct', '?')}%)")
                        lines.append(f"    运行: {uptime.get('human', '?')}")
                        if nvidia.get("count"):
                            lines.append(f"    GPU: {nvidia.get('count')} 块, 驱动 {nvidia.get('driver_version', '?')}")
                        if vllm:
                            lines.append(f"    vLLM: {'healthy' if vllm.get('healthy') else 'down'}, 模型 {vllm.get('model', '?')}")
                    else:
                        lines.append(f"  {h}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询远程主机失败: {e}"

        elif name == "get_pod_env":
            _g, _err = _resolve_target_group(arguments.get("name", ""), user)
            if _err:
                return _err
            if _g is None:
                pname = arguments.get("name", "")
            else:
                import groups as groups_mod
                pname = groups_mod.resolve_pod_name(_g) or _g
            if not pname:
                return "缺少 Pod 名称"
            try:
                import subprocess as _sp
                result = _sp.run(
                    ["kubectl", "get", "pod", pname, "-n", siteconf.GROUP_NS, "-o", "jsonpath={.spec.containers[0].env}"],
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode != 0:
                    return f"获取 Pod {pname} 环境变量失败: {result.stderr.strip()}"
                env_str = result.stdout.strip()
                if not env_str:
                    return f"Pod {pname} 无环境变量"
                # Parse JSON array of env vars
                import json as _json
                try:
                    envs = _json.loads(env_str)
                    lines = [f"Pod {pname} 环境变量:"]
                    for e in envs:
                        if isinstance(e, dict):
                            name_e = e.get("name", "?")
                            value = e.get("value", "")
                            if not value and "valueFrom" in e:
                                value = "[from ref]"
                            # Mask sensitive values
                            if any(s in name_e.upper() for s in ["KEY", "SECRET", "PASS", "TOKEN", "CRED"]):
                                value = "***" if value else "[from ref]"
                            lines.append(f"  {name_e}={value}")
                    return "\n".join(lines)
                except _json.JSONDecodeError:
                    return f"Pod {pname} 环境变量(原始): {env_str[:2000]}"
            except Exception as e:
                return f"获取 Pod 环境变量失败: {e}"

        elif name == "pod_file":
            # Browse/read a group pod's persistent home (/home/cloud) on the
            # host. Member-scoped: any member of the group may read their own
            # pod's files (unlike read_file/shell_exec which need infra.host).
            _g, _err = _resolve_target_group(arguments.get("name", ""), user)
            if _err:
                return _err
            if _g is None:
                return "该目标没有可浏览的持久目录(仅组容器支持 /home/cloud)"
            try:
                import groups as groups_mod
                root = os.path.realpath(
                    os.path.join(groups_mod.GROUP_DATA_ROOT, _g, "home"))
            except Exception as e:
                return f"读取失败: {e}"
            rel = (arguments.get("path") or "").strip().replace("\\", "/").lstrip("/")
            target = os.path.realpath(os.path.join(root, rel))
            if target != root and not target.startswith(root + os.sep):
                return "安全限制: 路径越界(不允许访问 /home/cloud 之外)"
            _low = target.lower()
            if any(d in _low for d in _read_file_deny_entries()):
                return "安全限制: 该文件在禁止读取列表内"
            try:
                if os.path.isdir(target):
                    names = sorted(os.listdir(target))[:200]
                    if not names:
                        return f"/home/cloud/{rel} 是空目录" if rel else "/home/cloud 是空目录"
                    lines = []
                    for fn in names:
                        fp = os.path.join(target, fn)
                        try:
                            st = os.stat(fp)
                            kind = "d" if os.path.isdir(fp) else "-"
                            lines.append(f"  {kind} {st.st_size:>9}  {fn}")
                        except OSError:
                            lines.append(f"  ?         ?  {fn}")
                    where = f"/home/cloud/{rel}" if rel else "/home/cloud"
                    return f"{where} 目录({len(lines)} 项):\n" + "\n".join(lines)
                if not os.path.exists(target):
                    return f"路径不存在: /home/cloud/{rel}"
                size = os.path.getsize(target)
                if size > 512 * 1024:
                    return f"文件过大({size} 字节),仅支持读取 ≤512KB 的文本文件"
                with open(target, "rb") as f:
                    raw = f.read(8000)
                if b"\x00" in raw:
                    return f"二进制文件({size} 字节),不展示内容"
                text = raw.decode("utf-8", errors="replace")
                more = f"(仅显示前 {len(text)} 字节,文件共 {size} 字节)" if size > len(text) else ""
                return f"/home/cloud/{rel} ({size} 字节{more}):\n{text}"
            except OSError as e:
                return f"读取失败: {e}"

        elif name == "pod_edit_file":
            # 唯一的写入类工具: 校验/算 diff 后经 _pod_edit_file 与前端
            # rendezvous, 用户在 diff 卡片上接受才备份并写入。
            return _pod_edit_file(arguments, user)

        elif name in ("pod_code_outline", "pod_code_find_symbol",
                      "pod_code_grep", "pod_code_search"):
            # Code-index tools over the pod's hostPath home (member-scoped).
            _g, _err = _resolve_target_group(arguments.get("name", ""), user)
            if _err:
                return _err
            if _g is None:
                return "该目标没有代码索引(仅组容器支持 /home/cloud)"
            try:
                import podcode
            except Exception as e:
                return f"代码索引不可用: {e}"
            if name == "pod_code_outline":
                out = podcode.outline(_g, arguments.get("path", "") or "")
                return out or ("该 Pod 暂无代码索引(podwatch 下一轮会自动建立，"
                               "或请管理员触发重建)")
            if name == "pod_code_find_symbol":
                sym = (arguments.get("symbol") or "").strip()
                if not sym:
                    return "缺少 symbol 参数"
                out, _n = podcode.find_symbol(_g, sym)
                return out if out is not None else _n
            if name == "pod_code_grep":
                pat = (arguments.get("pattern") or "").strip()
                if not pat:
                    return "缺少 pattern 参数"
                if len(pat) > 200:
                    return "正则过长(限 200 字符)"
                out, _n = podcode.grep(_g, pat, arguments.get("path", "") or "")
                return out if out is not None else _n
            # pod_code_search
            q = (arguments.get("query") or "").strip()
            if not q:
                return "缺少 query 参数"
            hits = podcode.semantic(_g, q, k=6)
            if not hits:
                return ("代码语义检索无结果(索引可能尚未建立，"
                        "可先用 pod_code_outline / pod_code_grep)")
            lines = []
            for i, h in enumerate(hits, 1):
                lines.append(f"[{i}] {h['rel']} (相关度 {h['score']})\n{h['text']}")
            return "\n\n".join(lines)

        elif name == "get_llm_providers":
            try:
                # llm.load_conf() never carries a "providers" key — the real
                # registry lives in llm_conf. Only echo non-sensitive fields;
                # api_key / base_url must never be surfaced here.
                import llm_conf
                providers = llm_conf.list_providers()
                if not providers:
                    return "暂无 LLM Provider"
                try:
                    active_id = (llm_conf.load() or {}).get("active_id")
                except Exception:
                    active_id = None
                lines = [f"LLM Providers: {len(providers)} 个"]
                for p in providers:
                    if not isinstance(p, dict):
                        continue
                    pid = p.get("id", "?")
                    pname = p.get("name", pid)
                    model = p.get("model", "?")
                    enabled = p.get("enabled", True)
                    mark = " (当前)" if pid == active_id else ""
                    lines.append(
                        f"  {pid} / {pname} [{model}] "
                        f"{'启用' if enabled else '禁用'}{mark}")
                return "\n".join(lines)
            except Exception as e:
                return f"查询 LLM Providers 失败: {e}"

        elif name == "search_knowledge":
            query = (arguments.get("query") or "").strip()
            if not query:
                return "缺少 query 参数"
            try:
                import kb_service
                hits = kb_service.retrieve(query, user, k=5)
                if not hits:
                    return "知识库中未找到相关内容"
                lines = []
                for i, h in enumerate(hits, 1):
                    lines.append(f"[{i}] 来源: {h['source']} | {h['title']} "
                                 f"(相关度 {h['score']})\n{h['text']}")
                return "\n\n".join(lines)
            except Exception as e:
                return f"知识库检索失败: {e}"

        elif name == "save_knowledge":
            title = (arguments.get("title") or "").strip()
            content = (arguments.get("content") or "").strip()
            kb = arguments.get("kb", "ops") or "ops"
            if not title or not content:
                return "缺少 title 或 content 参数"
            try:
                import kb_service
                # content is auto-summarized into structured markdown,
                # then stored + indexed via the same path as POST /api/ai/kb/docs
                r = kb_service.save_doc(title, content, kb=kb,
                                        summarize=True, user=user)
                return (f"已存入知识库: 《{r['title']}》 (id={r['id']}, "
                        f"kb={r['kb']}, {r['chunks']} 个块, "
                        f"{'AI 总结后' if r['summarized'] else '原文'}入库)。"
                        "之后 AI 检索知识库时即可命中该文档。")
            except PermissionError as e:
                return f"权限不足: {e}"
            except ValueError as e:
                return f"参数错误: {e}"
            except Exception as e:
                return f"知识库入库失败: {e}"

        elif name == "browser_control":
            return _browser_control(arguments)

        else:
            return f"未知工具: {name}"
    except subprocess.TimeoutExpired:
        return "命令超时"
    except Exception as e:
        return f"执行失败: {e}"


# ── browser_control: 与前端 rendezvous 的页面操作工具 ───────────
# 当前 run 上下文: page_ai_runs 的 worker 线程在消费 stream_agent 生成器前
# set_browser_run(run), browser_control 执行时(串行, 同一线程)即可取回。
# 生成器体在迭代线程中执行, 且 browser_control 在 _SERIAL_TOOLS 里不进
# 线程池, 所以 contextvar 一定可见 —— 这是侵入最小的 run 传递方案。
import contextvars

_BROWSER_RUN_CTX = contextvars.ContextVar("browser_run_ctx", default=None)


def set_browser_run(run):
    """在当前线程登记 page_ai_runs.Run 对象(供 browser_control 使用)。"""
    return _BROWSER_RUN_CTX.set(run)


def _rendezvous_reset(run):
    """清空上一轮 rendezvous 的结果槽(action_event/action_result)。

    必须在 run.add(发出新事件)**之前**调用: 前端只有收到事件后才知道新的
    action_id, 不可能更早回传; 而不清空的话, 同一 run 里第二次等待会立刻
    读到上一批动作的旧结果(browser_control 连续两批 / pod_edit_file 紧跟
    browser_control 都会踩中)。
    """
    with run.cond:
        run.action_event.clear()
        run.action_result = None


# 每批动作上限: 与系统提示词一致, 防止模型一次塞一长串
_BROWSER_MAX_ACTIONS = 5
# 等前端回传执行结果的超时(受限模式下等用户点确认, 给足时间)
_BROWSER_WAIT_TIMEOUT = 300


def _browser_validate_actions(actions):
    """校验模型给出的动作批, 返回 (ok_actions, errors)。

    规则沿用 browser_assistant: 只允许 navigate/click/fill/inspect;
    target_id 必须是简单标识符; 敏感(password/token/credential...)与危险
    (delete/submit/deploy...)目标直接拒绝, 不产生 page_action 事件。
    """
    import re as _re
    from browser_assistant import _SENSITIVE, _BLOCKED
    if not isinstance(actions, list) or not actions:
        return [], ["actions 必须是非空数组"]
    if len(actions) > _BROWSER_MAX_ACTIONS:
        return [], [f"一次最多 {_BROWSER_MAX_ACTIONS} 个动作, 请分批小步执行"]
    ok, errors = [], []
    for i, item in enumerate(actions, 1):
        if not isinstance(item, dict):
            errors.append(f"动作{i}: 不是对象")
            continue
        atype = item.get("type")
        target = item.get("target_id") or ""
        if atype not in ("navigate", "click", "fill", "inspect"):
            errors.append(f"动作{i}: 未知类型 {atype!r}")
            continue
        if atype != "navigate":
            if not isinstance(target, str) \
                    or not _re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", target):
                errors.append(f"动作{i}: target_id 非法")
                continue
            if _SENSITIVE.search(target):
                errors.append(f"动作{i}: 目标 {target} 被安全策略禁止(敏感字段)")
                continue
            # 危险目标: pod-tab- 前缀的 tab 切换除外(与 browser_assistant 一致)
            if _BLOCKED.search(target) and not target.startswith("pod-tab-"):
                errors.append(f"动作{i}: 目标 {target} 被安全策略禁止(危险操作)")
                continue
        action = {"type": atype, "target_id": target}
        if atype == "fill":
            value = item.get("value", "")
            if not isinstance(value, str) or len(value) > 2000 \
                    or _SENSITIVE.search(value):
                errors.append(f"动作{i}: fill 的 value 非法或含敏感内容")
                continue
            action["value"] = value
        elif atype == "navigate":
            # 两种形态: ① target_id="route:<站内路径>"(推荐, 走前端路由注册表,
            # 不依赖当前页渲染的控件); ② target_id=当前页登记的控件 id + value/route。
            if target.startswith("route:"):
                route = target[len("route:"):]
                if not route.startswith("/") or route.startswith("//") \
                        or "\\" in route or len(route) > 300:
                    errors.append(f"动作{i}: navigate 的 route 路径非法")
                    continue
                action["target_id"] = "route:" + route
                action["route"] = route
            else:
                route = item.get("value") or item.get("route") or ""
                if not isinstance(route, str) or not route.startswith("/") \
                        or route.startswith("//") or "\\" in route or len(route) > 300:
                    errors.append(f"动作{i}: navigate 的 route 必须是站内 / 开头路由")
                    continue
                action["route"] = route
        ok.append(action)
    return ok, errors


def _browser_control(arguments):
    """browser_control 工具体: 发 page_action 事件给前端, 等执行结果回传。

    run 对象(page_ai_runs.Run)需提供: add(event) / action_event(Event) /
    action_result(结果槽) / action_ids(已回传去重) / stop_event。超时或
    run 被停止时返回中文提示, 让模型自行决定下一步。
    """
    run = _BROWSER_RUN_CTX.get()
    if run is None:
        return ("当前会话不支持页面操作(仅页面助手后台 run 可用), "
                "请改用文字回答或查询类工具。")
    actions, errors = _browser_validate_actions(arguments.get("actions"))
    if errors:
        return "动作被拒绝, 未执行任何页面操作:\n- " + "\n- ".join(errors)
    if not actions:
        return "动作列表为空, 未执行任何页面操作。"
    import uuid
    action_id = uuid.uuid4().hex
    _rendezvous_reset(run)
    run.add({"type": "page_action",
             "data": {"action_id": action_id, "actions": actions}})
    # 等前端 POST /api/ai/page/action_result 填结果槽(最长 300s)
    waited = 0.0
    while waited < _BROWSER_WAIT_TIMEOUT:
        if run.action_event.wait(timeout=min(5.0, _BROWSER_WAIT_TIMEOUT - waited)):
            break
        waited += 5.0
        if run.stop_event.is_set():
            return "用户已停止本次任务, 页面操作未执行。"
    results = run.action_result
    if results is None:
        return ("用户未确认这批页面操作(等待超时), 未执行。"
                "请总结当前进展或换一种方式继续。")
    # 格式化成文本喂给模型
    lines = []
    for r in results if isinstance(results, list) else []:
        if not isinstance(r, dict):
            continue
        target = str(r.get("target_id", "?"))
        if r.get("ok"):
            lines.append(f"已执行: {r.get('detail') or target} ({target})")
        else:
            lines.append(f"失败: {target} — {r.get('detail') or '未知原因'}")
    return "\n".join(lines) if lines else "页面操作已处理, 但未返回具体结果。"


# ── pod_edit_file: 经用户 diff 卡片确认的 Pod 文件修改工具 ──────
_POD_EDIT_MAX_BYTES = 512 * 1024      # 与 pod_file 读取上限一致
_POD_EDIT_DIFF_MAX = 20000            # diff 卡片展示的截断长度
# 组设置键: 置 true 时 member 也可用 AI 改本组文件(默认仅 owner)
_POD_EDIT_MEMBER_OPTIN = "ai_member_edit"


def _pod_edit_file(arguments, user):
    """pod_edit_file 工具体: 校验 + 算 diff → 发 file_edit 事件给前端 →
    等用户在 diff 卡片上接受/拒绝 → 仅接受时备份原文件并写入。

    拒绝 / 超时 / run 被停止 / 无 run 上下文(同步会话)一律不写文件。
    前端回传契约(POST /api/ai/page/action_result):
      {run_id, action_id, results: [{"accepted": true|false, "detail": "..."}]}
    """
    import difflib
    import time as _time

    _g, _err = _resolve_target_group(arguments.get("pod", ""), user)
    if _err:
        return _err
    if _g is None:
        return "该目标没有可编辑的持久目录(仅组容器支持 /home/cloud)"
    # 角色闸门: 默认 owner; member 需组设置 ai_member_edit=true 放开
    try:
        import groups as groups_mod
        import users as users_mod
        pod_dict = groups_mod.load_state()["groups"].get(_g) or {}
    except Exception:
        return "权限校验失败(无法加载组状态)"
    role = users_mod.pod_role(user, pod_dict)
    _optin = bool(pod_dict.get(_POD_EDIT_MEMBER_OPTIN)
                  or (pod_dict.get("settings") or {})
                  .get(_POD_EDIT_MEMBER_OPTIN))
    if not (role == "owner" or (role == "member" and _optin)):
        if role == "member":
            return ("权限不足: pod_edit_file 默认仅 owner 可用, "
                    "member 需在组设置中开启 ai_member_edit=true")
        return "权限不足: 无权修改该 Pod 的文件"

    rel = (arguments.get("path") or "").strip().replace("\\", "/").lstrip("/")
    if not rel:
        return "缺少 path 参数"
    try:
        import groups as groups_mod
        root = os.path.realpath(
            os.path.join(groups_mod.GROUP_DATA_ROOT, _g, "home"))
    except Exception as e:
        return f"执行失败: {e}"
    target = os.path.realpath(os.path.join(root, rel))
    if target != root and not target.startswith(root + os.sep):
        return "安全限制: 路径越界(不允许访问 /home/cloud 之外)"
    if any(d in target.lower() for d in _read_file_deny_entries()):
        return "安全限制: 该文件在禁止修改列表内"
    if not os.path.isfile(target):
        return f"文件不存在: /home/cloud/{rel} (仅支持修改已有文件)"
    size = os.path.getsize(target)
    if size > _POD_EDIT_MAX_BYTES:
        return f"文件过大({size} 字节), 仅支持修改 ≤512KB 的文本文件"
    try:
        with open(target, "rb") as f:
            raw = f.read()
    except OSError as e:
        return f"读取失败: {e}"
    if b"\x00" in raw:
        return f"二进制文件({size} 字节), 不支持修改"
    old_text = raw.decode("utf-8", errors="replace")

    # 修改方式二选一: 整文件覆盖 或 唯一匹配的 search/replace
    new_content = arguments.get("new_content")
    search = arguments.get("search")
    replace = arguments.get("replace")
    _has_sr = isinstance(search, str) and bool(search) \
        and isinstance(replace, str)
    _has_full = isinstance(new_content, str)
    if _has_sr and _has_full:
        return "参数冲突: new_content 与 search/replace 只能二选一"
    if _has_sr:
        n = old_text.count(search)
        if n == 0:
            return "search 文本在文件中未找到, 未做任何修改"
        if n > 1:
            return (f"search 文本在文件中出现 {n} 次, "
                    "请带上更多上下文使其唯一后再试")
        new_text = old_text.replace(search, replace, 1)
    elif _has_full:
        new_text = new_content
    else:
        return ("缺少修改内容: 需提供 new_content(整文件新内容) 或 "
                "search+replace(精确替换)")
    if len(new_text.encode("utf-8", errors="ignore")) > _POD_EDIT_MAX_BYTES:
        return "新内容超过 512KB, 拒绝写入"

    # 统一 diff(给前端 diff 卡片 + 行数摘要)
    diff_lines = list(difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"a/{rel}", tofile=f"b/{rel}"))
    added = sum(1 for l in diff_lines
                if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in diff_lines
                  if l.startswith("-") and not l.startswith("---"))
    diff_summary = f"+{added} -{removed} 行"
    diff_text = "".join(diff_lines)
    if len(diff_text) > _POD_EDIT_DIFF_MAX:
        diff_text = diff_text[:_POD_EDIT_DIFF_MAX] + "\n…(diff 过长已截断)"

    # 与前端 rendezvous: 无 run 上下文(同步会话)拿不到用户确认, 直接拒绝
    run = _BROWSER_RUN_CTX.get()
    if run is None:
        return ("当前会话不支持文件修改确认(仅页面助手后台 run 可用), "
                "未写入任何文件。")
    import uuid
    action_id = uuid.uuid4().hex
    backup_rel = f"{rel}.bak-{int(_time.time())}"
    _rendezvous_reset(run)
    run.add({"type": "file_edit",
             "data": {"action_id": action_id, "pod": _g, "path": rel,
                      "reason": str(arguments.get("reason") or "")[:500],
                      "diff": diff_text, "diff_summary": diff_summary,
                      "old_size": size,
                      "new_size": len(new_text.encode("utf-8",
                                                      errors="ignore")),
                      "backup_path": f"/home/cloud/{backup_rel}"}})
    # 等前端 POST /api/ai/page/action_result 填结果槽(最长 300s)
    waited = 0.0
    while waited < _BROWSER_WAIT_TIMEOUT:
        if run.action_event.wait(
                timeout=min(5.0, _BROWSER_WAIT_TIMEOUT - waited)):
            break
        waited += 5.0
        if run.stop_event.is_set():
            return "用户已停止本次任务, 文件未修改。"
    results = run.action_result
    if results is None:
        return ("用户未确认本次文件修改(等待超时), 未写入。"
                "请总结当前进展或换一种方式继续。")
    accepted, detail = False, ""
    if isinstance(results, dict):
        accepted = results.get("accepted") is True
        detail = str(results.get("detail") or "")
    else:
        for r in results if isinstance(results, list) else []:
            if not isinstance(r, dict):
                continue
            accepted = accepted or r.get("accepted") is True
            detail = detail or str(r.get("detail") or "")
    if not accepted:
        return ("用户拒绝了本次文件修改, 未写入任何文件。"
                + (f"理由: {detail[:200]}" if detail else ""))

    # 用户已接受: 先备份原文件(<path>.bak-<ts>), 再写入新内容
    # TOCTOU 防护: 上面的校验与读取发生在等待用户确认(最长 300s)之前,
    # 期间 pod 内进程(hostPath 可写)可能已把文件换成指向宿主机文件的符号
    # 链接。因此写入前必须重新校验 realpath, 且全程不跟随符号链接:
    #   - 备份/读取用 os.open(O_NOFOLLOW), 目标是符号链接直接报错;
    #   - 写入走同目录临时文件 + os.replace, rename 替换符号链接本身
    #     而非跟随, 即使校验后被瞬间篡改也写不出 /home/cloud 之外。
    target_now = os.path.realpath(os.path.join(root, rel))
    if target_now != target:
        return ("安全限制: 文件在等待确认期间被改动(路径指向已变化), "
                "已拒绝写入; 请重新发起修改。")
    backup_abs = os.path.join(root, backup_rel)
    tmp_abs = os.path.join(
        os.path.dirname(target),
        f".{os.path.basename(target)}.tmp-{uuid.uuid4().hex}")
    try:
        import shutil
        import stat as stat_mod
        # 备份: O_NOFOLLOW 打开原文件, 不跟随符号链接
        with open(os.open(target, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
            st = os.fstat(src.fileno())
            if not stat_mod.S_ISREG(st.st_mode):
                raise OSError("目标已不是普通文件")
            with open(os.open(
                    backup_abs,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o644), "wb") as dst:
                shutil.copyfileobj(src, dst)
        # 写入: 同目录临时文件(O_EXCL 防抢占) + rename 原子替换
        with open(os.open(
                tmp_abs,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                stat_mod.S_IMODE(st.st_mode)), "w", encoding="utf-8") as f:
            f.write(new_text)
        os.replace(tmp_abs, target)
    except OSError as e:
        try:
            if os.path.lexists(tmp_abs):
                os.unlink(tmp_abs)
        except OSError:
            pass
        return (f"写入失败: {e} "
                f"(原文件备份在 /home/cloud/{backup_rel}, 可据此恢复)")
    return json.dumps({"path": f"/home/cloud/{rel}",
                       "diff_summary": diff_summary,
                       "backup_path": f"/home/cloud/{backup_rel}"},
                      ensure_ascii=False)


_TOOL_POOL = 4      # gunicorn runs gthread threads=4 — keep the fan-out small


def _run_tools_parallel(tool_calls, user=None):
    """Execute this turn's tool calls concurrently, preserving call order.

    A single turn frequently carries several independent reads (pod status +
    events + a code grep). Running them one-by-one is what made multi-step
    questions crawl and burn the iteration budget. Every tool that may run in
    the pool is read-only — the one mutating tool (pod_edit_file) is in
    _SERIAL_TOOLS and always runs in the calling thread, never here.

    Returns a list of result strings aligned with *tool_calls*. Each call is
    isolated: an exception becomes that call's result, never a crash.

    _SERIAL_TOOLS 里的工具(如 browser_control)不进线程池: 池线程不继承
    contextvars(拿不到当前 run 上下文), 且它们本身要与前端交互, 必须在
    调用线程里串行执行。
    """
    def _one(tc):
        try:
            return _execute_tool(tc["name"], tc["arguments"], user=user)
        except Exception as e:
            return f"执行失败: {e}"

    if len(tool_calls) <= 1 or any(tc["name"] in _SERIAL_TOOLS
                                   for tc in tool_calls):
        return [_one(tc) for tc in tool_calls]
    import concurrent.futures as _cf
    try:
        with _cf.ThreadPoolExecutor(max_workers=min(_TOOL_POOL, len(tool_calls))) as ex:
            return list(ex.map(_one, tool_calls))    # ex.map keeps input order
    except Exception:
        # Pool creation failed — degrade to serial rather than drop tools.
        return [_one(tc) for tc in tool_calls]


def stream_agent(messages, system="", max_tokens=4096, max_iterations=6,
                 caller="ai_agent", user=None, perms=None, max_wall=None):
    """Agentic loop: stream LLM with tools, execute tools, continue.

    Yields (kind, data) chunks where kind is:
      - "reasoning": thinking text (incremental)
      - "content": response text (incremental)
      - "tool_call": complete tool call {"id", "name", "arguments"}
      - "tool_result": tool execution result {"tool_call_id", "name", "result"}

    perms: the caller's user dict (recommended — enables pod-level checks)
    or an iterable of permission strings. Tools are filtered by TOOL_PERMS
    before being offered to the LLM, and re-checked in _execute_tool.
    With perms=None only login-free tools are available.

    max_wall: hard wall-clock cap in seconds for the whole loop. When None,
    agent_conf limits.max_wall is used (fallback 300s). On timeout the loop
    ends gracefully with a Chinese notice instead of hanging forever.
    """
    allowed_tools = tools_for(perms)
    # Resolve the wall-clock cap: explicit arg > agent_conf > 300s default.
    if not max_wall or max_wall <= 0:
        try:
            import agent_conf
            max_wall = int(agent_conf.load().get("limits", {}).get("max_wall", 300))
        except Exception:
            max_wall = 300
    if not max_wall or max_wall <= 0:
        max_wall = 300
    import time as _time
    _start = _time.monotonic()

    def _wall_exceeded():
        return _time.monotonic() - _start > max_wall

    for iteration in range(max_iterations):
        if _wall_exceeded():
            yield ("content", f"\n\n[已达到最大耗时 {max_wall}s，自动停止。"
                              "可继续提问或缩小任务范围。]")
            return
        tool_calls_pending = []
        content_parts = []

        try:
            stream = llm.stream_chat_with_tools(
                messages, system=system, max_tokens=max_tokens,
                tools=allowed_tools, caller=caller, user=user,
            )
        except llm.LLMError as e:
            # Fallback: if tools not supported, use regular stream
            try:
                stream = llm.stream_chat(
                    messages, system=system, max_tokens=max_tokens,
                    caller=caller, user=user,
                )
            except llm.LLMError:
                yield ("content", f"LLM 错误: {e}")
                return

        has_tool_calls = False
        _timed_out = False
        for kind, data in stream:
            if _wall_exceeded():
                _timed_out = True
                break
            if kind == "reasoning":
                yield ("reasoning", data)
            elif kind == "content":
                content_parts.append(data)
                yield ("content", data)
            elif kind == "tool_call_done":
                has_tool_calls = True
                tool_calls_pending.append(data)
                yield ("tool_call", data)
            elif kind == "truncated":
                # max_tokens 截断(llm.py 显式信号): 标注而非无声结束
                yield ("content",
                       "\n\n[⚠ 回答被 max_tokens 截断,内容可能不完整;"
                       "可以让我继续写完,或让我精简后重答。]")

        if _timed_out:
            yield ("content", f"\n\n[已达到最大耗时 {max_wall}s，自动停止。"
                              "可继续提问或缩小任务范围。]")
            return

        # If no tool calls, the agent is done
        if not has_tool_calls:
            break

        # Build assistant message with tool_calls for history
        assistant_msg = {"role": "assistant", "content": "".join(content_parts)}
        if tool_calls_pending:
            assistant_msg["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                    },
                }
                for tc in tool_calls_pending
            ]
        messages.append(assistant_msg)

        # Execute each tool call (concurrently) and yield results in call order.
        for tc, result in zip(tool_calls_pending,
                              _run_tools_parallel(tool_calls_pending, perms)):
            result_data = {
                "tool_call_id": tc["id"],
                "name": tc["name"],
                "result": result,
            }
            yield ("tool_result", result_data)
            # Add tool result to messages for next iteration
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })
