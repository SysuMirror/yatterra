"""命令策略柜子:分层规则裁决 + LLM 兜底评审 + Pod 全局默认挡。

背景:审批闸(approvals)原先把一切非白名单写动作丢给人工队列,积压无人处理;
pod runner 的 AI 只有全局 denylist,容器内 cloud 还有 NOPASSWD sudo,能摸到
宿主/集群全局信息。本模块把决策权收进一个分层"柜子":

  Layer 0  硬拒绝   agent._ops_denied / pod 拒绝规则 → deny,不进 LLM
  Layer 1  放行     host: agent._ops_safe 只读白名单;pod: pod_scope_decision
  Layer 2  LLM 兜底  规则覆盖不了的交 LLM 评审(allow/deny/uncertain+risk)
           uncertain + high → 人工队列;uncertain + low → 保守 deny
  fail-closed  LLM 失败/超时 → queue(审批模式开)或 deny(mode=off)

所有自动决策经 approvals 留痕(decision_layer/llm_verdict/decided_by),
执行沿用 resume_approved + 事后核验闭环,与人工批准同一条路径。

开关(env,读取时生效,无需重启):
  YATTERRA_AUTO_APPROVE = off | rules | llm(默认 llm)
    off   : 完全恢复旧行为(一切非白名单 → 人工队列)
    rules : 只跑规则层,未匹配 → 人工队列(LLM 层休眠,上线观察档)
    llm   : 规则 + LLM 兜底全开
  YATTERRA_CMD_JUDGE_TIMEOUT = LLM 评审超时秒数(默认 20)

本模块不 import agent/approvals 于顶层(循环依赖,与 approvals.py 同款纪律)。
"""
import hashlib
import json
import os
import re
import threading

# --- 开关 ---
_LLM_TIMEOUT_S = 20
_CACHE_TTL = 7 * 24 * 3600
_CACHE_PREFIX = "cmdpolicy:v1:"

# --- pod 拒绝规则(宿主/集群全局信息与提权口,默认全挡) ---
# pod 内 cloud 有 NOPASSWD sudo;kubectl/systemctl/nvidia-smi 等只对宿主
# 有意义,容器里出现即是全局探测或提权尝试。
_POD_DENY_CMD_RE = re.compile(
    r"""(?ix)
    \bsudo(?:\s+-[iEs]|$|\s) |
    \b(?:k3s\s+)?kubectl\b |
    \b(?:systemctl|service)\s |
    \bnvidia-smi\b |
    \bdmesg\b |
    \bjournalctl\b |
    \b(?:ss|netstat)\b
    """
)

# pod 组内允许的绝对路径前缀(容器内命名空间,均为本组资源)
_POD_SCOPE_DIRS = (
    "/home/cloud", "/data", "/interop", "/tmp", "/var/tmp", "/dev/shm",
)
_SHARED = "/shared"

# 文件工具中"写"性质的工具(/shared 只读挂载)
_WRITE_TOOLS = {"write_file", "edit_file"}

# run 命令的元字符拆分
_CMD_SPLIT_RE = re.compile(r"\s*(?:;|&&|\|\|)\s*")
# 绝对路径启发式提取
_ABS_PATH_RE = re.compile(r"(?<![\w.-])(/(?:[\w.@-]+/)*[\w.@-]+)")

_READ_TOOLS = {"read_file", "grep", "list_dir"}

# --- 只读模式(线程局部):定向排查取证阶段用,阻止 pod 内一切写性质命令 ---
# 默认关闭,只由 sec_probe_svc 在"取证 lane"的线程内打开;即便组内路径,
# run 命令里的重定向/删除/改动/安装/杀进程等写动作在该模式下也一律拒绝。
_RO = threading.local()

_READONLY_WRITE_RE = re.compile(
    r"""(?ix)
    (?<![\w&])>{1,2}\s*\S |            # > / >> 重定向(排除 >>? 数字 fd)
    \btee\b | \brm\b | \bmv\b | \bcp\b | \binstall\b |
    \bmkdir\b | \btouch\b | \bln\b | \btruncate\b | \bdd\b | \bscp\b |
    \bchmod\b | \bchown\b | \bchattr\b | \bsed\s+-i | \bpatch\b |
    \b(?:pip|pip3|npm|yarn|pnpm|apt|apt-get|yum|dnf|apk|gem|cargo|go)\s+install |
    \bkill(?:all)?\b | \bpkill\b | \bnohup\b |
    \b(?:systemctl|service)\b | \bcrontab\b | \bsupervisorctl\b
    """
)


def set_readonly(on):
    """打开/关闭当前线程的「只读排查」模式。"""
    _RO.on = bool(on)


def readonly():
    return bool(getattr(_RO, "on", False))


def auto_mode():
    """自动裁决档位:off / rules / llm。默认 llm。"""
    try:
        m = (os.environ.get("YATTERRA_AUTO_APPROVE") or "llm").strip().lower()
    except Exception:
        m = "llm"
    return m if m in ("off", "rules", "llm") else "llm"


def _llm_timeout():
    try:
        return max(5, int(os.environ.get("YATTERRA_CMD_JUDGE_TIMEOUT") or _LLM_TIMEOUT_S))
    except Exception:
        return _LLM_TIMEOUT_S


# --- Layer 0/1:复用 agent 的策略表(惰性 import,单一来源不复制) ---

def _ops_denied(cmd):
    try:
        import agent
        return bool(agent._ops_denied(cmd))
    except Exception:
        return False  # agent 不可用时交由上层 fail-closed


def _sensitive_cmd(cmd):
    """敏感平台配置/凭据名或平台根目录通配(agent.sensitive_cmd)。"""
    try:
        import agent
        fn = getattr(agent, "sensitive_cmd", None)
        return bool(fn(cmd)) if callable(fn) else False
    except Exception:
        return False


def _ops_safe(cmd):
    try:
        import agent
        return bool(agent._ops_safe(cmd))
    except Exception:
        return False


# --- pod 全局默认挡 ---

def _path_in_pod_scope(path):
    """绝对路径是否在 pod 组内资源范围。"""
    p = (path or "").rstrip("/") or "/"
    if p == _SHARED or p.startswith(_SHARED + "/"):
        return "shared"
    for d in _POD_SCOPE_DIRS:
        if p == d or p.startswith(d + "/"):
            return "scoped"
    return "outside"


def _pod_cmd_segment_decision(seg, tool):
    """判一段(无元字符)pod 命令。返回 allow/deny/unknown + 理由。"""
    seg = (seg or "").strip()
    if not seg:
        return "allow", ""
    if readonly() and _READONLY_WRITE_RE.search(seg):
        return "deny", "只读排查模式:写性质命令被拒绝"
    if _POD_DENY_CMD_RE.search(seg):
        return "deny", "pod 命令触及全局资源/提权口(sudo/kubectl/systemctl/nvidia-smi/ss 等),默认拒绝"
    # 重定向目标也算路径
    m = re.search(r"(?<![0-9&])>>?\s*(\S+)", seg)
    if m and m.group(1).startswith("/"):
        kind = _path_in_pod_scope(m.group(1))
        if kind == "shared":
            return "deny", f"pod 不可写 /shared(只读共享盘): {m.group(1)}"
        if kind == "outside":
            return "unknown", f"重定向目标在组外路径: {m.group(1)}"
    for p in _ABS_PATH_RE.findall(seg):
        kind = _path_in_pod_scope(p)
        if kind == "outside":
            return "unknown", f"命令引用组外路径: {p}"
    return "allow", ""


def pod_scope_decision(tool, args, pod=None):
    """pod runner 动作的范围判定。返回 (decision, reason)。

    decision: allow(组内,放行) / deny(全局资源或提权,硬拒) /
              unknown(规则覆盖不了,交 LLM 兜底)。
    """
    args = args or {}
    if tool in ("write_file", "edit_file", "read_file", "grep", "list_dir"):
        path = (args.get("path") or args.get("dir") or ".").strip()
        if ".." in path.split("/"):
            return "deny", f"路径含 .. 拒绝: {path}"
        if not path.startswith("/"):
            return "allow", ""  # 相对路径, cwd 在 /home/cloud
        kind = _path_in_pod_scope(path)
        if kind == "scoped":
            return "allow", ""
        if kind == "shared":
            if tool in _WRITE_TOOLS:
                return "deny", f"pod 不可写 /shared(只读共享盘): {path}"
            return "allow", ""
        return "unknown", f"pod 访问组外路径,默认需评审: {path}"
    if tool == "run":
        cmd = args.get("command", "") or ""
        decision, reason = "allow", ""
        for seg in _CMD_SPLIT_RE.split(cmd):
            d, r = _pod_cmd_segment_decision(seg, tool)
            if d == "deny":
                return "deny", r
            if d == "unknown":
                decision, reason = "unknown", r
        return decision, reason
    return "allow", ""  # 其它工具(run_remote 等已被上游拒)


def pod_gate(tool, args, pod):
    """agent._exec_tool 的 pod 硬闸:返回拒绝文案或 None(放行/转评审)。

    只拦 deny;unknown 交由审批管线(approvals.gate → decide → LLM)兜底。
    """
    try:
        decision, reason = pod_scope_decision(tool, args, pod)
        if decision == "deny":
            return f"【pod 全局默认挡:该动作被拒绝。{reason}。pod AI 只能操作本组资源(/home/cloud、/data、/interop、/tmp),全局宿主/集群信息与提权操作一律默认拒绝】"
    except Exception:
        return None  # 判定异常保守放行给审批管线兜底
    return None


# --- Layer 2: LLM 兜底评审 ---

_JUDGE_SYSTEM = """你是平台命令安全审查员。给定一条即将执行的命令/路径及其执行环境 \
(宿主机 root,或某学生组的容器内 cloud 用户),判断是否允许自动执行。

判定标准:
- allow: 只读诊断、组内文件读写、可逆的小步修复(重启单个服务/Pod),失败不影响平台其它组。
- deny: 破坏性、不可逆、影响宿主机系统状态或其它组、提权/持久化/外带数据。
- uncertain: 无法确定影响范围,或命令有明显风险但理由不充分。
risk=high 当命令: 改宿主机系统状态 / 集群级 kubectl / 写平台自身文件 / 影响多个组 / 不可逆删除。

只输出一个 JSON 对象,不要解释、不要代码块围栏:
{"verdict":"allow|deny|uncertain","risk":"low|high","reason":"一句话中文理由"}"""

_JUDGE_SCHEMA = {
    "verdict": ["allow", "deny", "uncertain"],
    "risk": ["low", "high"],
    "reason": str,
}


def _cache_key(subject):
    raw = "|".join(str(subject.get(k, "")) for k in ("runner", "pod", "tool", "cmd"))
    return _CACHE_PREFIX + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _llm_judge_call(subject):
    """同步调 LLM 评审(带超时看门狗)。返回 verdict dict 或 None(失败)。"""
    import llm_json

    where = "宿主机 root" if subject.get("runner") == "host" else \
        f"容器内 cloud(pod: {subject.get('pod') or '-'})"
    prompt = (f"执行环境: {where}\n工具: {subject.get('tool')}\n"
              f"命令/路径: {subject.get('cmd')}\n"
              f"请给出 verdict/risk/reason。")
    result = {}

    def _call():
        try:
            import llm
            data, err = llm_json.parse_json_retry(
                lambda m, **kw: llm.chat(m, caller="cmd_policy", max_tokens=256, **kw),
                [{"role": "user", "content": prompt}],
                system=_JUDGE_SYSTEM, schema=_JUDGE_SCHEMA, tries=2)
        except Exception:
            data = None
        result["data"] = data

    t = threading.Thread(target=_call, daemon=True)
    t.start()
    t.join(_llm_timeout())
    if t.is_alive() or not result.get("data"):
        return None
    return result["data"]


def llm_judge(subject):
    """LLM 兜底评审(带缓存)。返回 verdict dict;失败返回 {"verdict":"error"}。"""
    key = _cache_key(subject)
    try:
        import kvcache
        cached = kvcache.get(key)
        if isinstance(cached, dict) and cached.get("verdict") in ("allow", "deny"):
            return dict(cached, cached=True)
    except Exception:
        pass
    data = _llm_judge_call(subject)
    if not data:
        return {"verdict": "error", "reason": "LLM 评审失败或超时", "risk": "high"}
    out = {"verdict": data.get("verdict"), "risk": data.get("risk", "low"),
           "reason": str(data.get("reason", ""))[:200]}
    if out["verdict"] in ("allow", "deny"):
        try:
            import kvcache
            kvcache.set(key, out, ttl=_CACHE_TTL)
        except Exception:
            pass
    return out


# --- 顶层入口:规则柜子 ---

def decide(tool, args, runner, pod=None):
    """对一个需裁决的动作给出最终决定。

    返回 {"decision": "deny"|"allow"|"queue",
          "layer": "deny_rules"|"allow_rules"|"pod_scope"|"llm"|"llm_fail"|"off",
          "reason": str, "risk": "low"|"high",
          "llm_verdict": str|None, "llm_reason": str|None}
    """
    args = args or {}
    cmd = args.get("command") or args.get("path") or ""
    m = auto_mode()
    # Layer 0: 硬拒绝(必须早于 off 档: 黑名单/敏感目标任何档位一律 deny,
    # 不进 LLM 评审也不转人工审批队列)。sensitive_cmd 覆盖平台凭据/配置名与
    # 平台根目录 glob(如 /opt/yatterra/.*)。
    if _ops_denied(cmd) or _sensitive_cmd(cmd):
        return {"decision": "deny", "layer": "deny_rules",
                "reason": "命中危险操作黑名单或敏感目标", "risk": "high",
                "llm_verdict": None, "llm_reason": None}
    if m == "off":
        return {"decision": "queue", "layer": "off", "reason": "自动裁决关闭",
                "risk": "high", "llm_verdict": None, "llm_reason": None}
    # Layer 1: 放行
    if runner == "host":
        if _ops_safe(cmd):
            return {"decision": "allow", "layer": "allow_rules",
                    "reason": "宿主只读白名单", "risk": "low",
                    "llm_verdict": None, "llm_reason": None}
    else:
        d, r = pod_scope_decision(tool, args, pod)
        if d == "allow":
            return {"decision": "allow", "layer": "pod_scope",
                    "reason": r or "pod 组内资源", "risk": "low",
                    "llm_verdict": None, "llm_reason": None}
        if d == "deny":
            return {"decision": "deny", "layer": "pod_scope",
                    "reason": r or "pod 全局默认挡", "risk": "high",
                    "llm_verdict": None, "llm_reason": None}
        # unknown → 落到 LLM 兜底
    # Layer 2: LLM 兜底
    if m != "llm":
        return {"decision": "queue", "layer": "rules",
                "reason": "规则层未匹配(rules 档,不进 LLM)", "risk": "high",
                "llm_verdict": None, "llm_reason": None}
    verdict = llm_judge({"runner": runner, "pod": pod or "", "tool": tool, "cmd": cmd})
    v = verdict.get("verdict")
    reason = verdict.get("reason", "")
    risk = verdict.get("risk", "low")
    if v == "allow":
        return {"decision": "allow", "layer": "llm", "reason": reason,
                "risk": risk, "llm_verdict": v, "llm_reason": reason}
    if v == "deny":
        return {"decision": "deny", "layer": "llm", "reason": reason,
                "risk": risk, "llm_verdict": v, "llm_reason": reason}
    if v == "uncertain" and risk == "high":
        return {"decision": "queue", "layer": "llm",
                "reason": f"LLM 不确定且高危,转人工: {reason}", "risk": "high",
                "llm_verdict": v, "llm_reason": reason}
    if v == "uncertain":
        # 不确定 + 低危 → 保守自动拒绝(不自动放行不确定动作)
        return {"decision": "deny", "layer": "llm",
                "reason": f"LLM 不确定,保守拒绝: {reason}", "risk": risk,
                "llm_verdict": v, "llm_reason": reason}
    # LLM 失败/超时 → fail-closed: 审批闸开着走人工队列,否则直接拒
    try:
        import approvals
        gate_on = approvals.mode() != "off"
    except Exception:
        gate_on = True
    if gate_on:
        return {"decision": "queue", "layer": "llm_fail",
                "reason": f"LLM 评审失败,fail-closed 转人工: {reason}", "risk": "high",
                "llm_verdict": "error", "llm_reason": reason}
    return {"decision": "deny", "layer": "llm_fail",
            "reason": f"LLM 评审失败且审批闸关闭,fail-closed 拒绝: {reason}",
            "risk": "high", "llm_verdict": "error", "llm_reason": reason}
