"""AI 写动作的审批闸 + 事后核验闭环(最小可用)。

背景:ops agent(宿主机 root)会直接执行写操作,先前唯一的闸是可被绕过的正则
denylist,既没有 dry-run 也没有审批队列。本模块提供一个"需确认的写动作"登记 +
审批 + 事后核验的小闭环,默认只拦**高危写动作**,不打断现有只读巡检/自动化。

设计要点:
  - 分类:classify() 决定一个 tool 调用是否属"需确认的写动作"。
    * run / run_remote 命令命中高危写模式(rm/rmdir/mv/chmod/chown/dd/truncate/
      supervisorctl restart|stop|start、systemctl restart|stop|start|...、
      kubectl delete|scale|apply|patch|...、docker compose down|up|restart|...、
      > 覆盖重定向 等)
    * write_file / edit_file 覆盖非 /tmp 路径(宿主机 runner)
    pod runner(容器内 cloud 自己的环境/build 编程 agent)默认不拦,避免打断。
  - 挂起:gate() 命中时**不执行**,登记一条 pending 记录(内存 + 落盘 JSON),
    返回"已挂起,等待确认(approval id=...)"。
  - 审批:HTTP 端点(/api/agents/approve、/reject,见文件末尾蓝图)由
    admin/super 角色批准后执行(agent.resume_approved),拒绝则作废。
  - 自动档:auto_execute() 供受信内部驱动(如 podwatch 自动处置档)调用——
    命令先经调用方白名单校验,这里登记**并立即执行**,记录直接落 executed
    供审批页过目,并同样登记只读事后核验。人工批准与自动执行共用
    _run_record() 一条执行路径,行为一致,仅 audit action 名不同。
  - 核验:approve 执行成功后会登记一条**只读**核验命令(如"重启 X"→
    "systemctl is-active X"、"kubectl delete/scale"→"kubectl get ..."
    、"write_file"→"ls -l path"),在下次同类操作或 run_agent 启动时执行,
    结果写入 audit 与 agent_memory。只核验"已接管的写动作",读操作不核验。

开关(env,读取时生效,无需重启):
  YATTERRA_APPROVAL_MODE = off | high(默认) | all
    off  : 关闭审批闸(完全恢复旧行为)
    high : 仅高危写动作需确认(默认,保持只读巡检流畅)
    all  : 所有非只读动作都需确认(激进,慎用)
  YATTERRA_APPROVALS_FILE = 记录文件路径(默认 <ROOT>/approvals.json)

本模块不 import agent(避免循环依赖);所有对 agent 的调用都在函数内惰性 import。
"""
import json
import os
import re
import threading
import time
from datetime import datetime

import siteconf

# --- 配置 ---
_FILE = os.environ.get("YATTERRA_APPROVALS_FILE") or siteconf.path("approvals.json")
_MAX_ITEMS = 200          # 落盘记录上限(超出淘汰最旧的已决记录)
_LOCK = threading.RLock()

_readonly = False  # 供测试/降级:置 True 时 gate() 永不挂起


def mode():
    """当前审批模式:off / high / all。默认 high。"""
    try:
        m = (os.environ.get("YATTERRA_APPROVAL_MODE") or "high").strip().lower()
    except Exception:
        m = "high"
    return m if m in ("off", "high", "all") else "high"


# --- 需确认的写动作分类 ---
# 高危写命令模式。**注意**: 宿主/远程 runner 已改用白名单(_host_cmd_reason →
# agent._ops_safe), 此正则仅作参考/兜底(如未来引入其它 runner), 不再决定 host 放行。
_WRITE_CMD_RE = re.compile(
    r"""(?ix)
    (?:
        \brmdir\b | \brm\b |
        \bmv\b |
        \bchmod\b | \bchown\b |
        \bdd\b |
        \btruncate\b |
        \bsupervisorctl\s+(?:restart|stop|start|reread|update|clear)\b |
        \bsystemctl\s+(?:restart|stop|start|disable|enable|reload|mask|kill)\b |
        (?:\bk3s\s+)?kubectl\s+(?:delete|scale|apply|patch|replace|edit|drain|cordon|taint|rollout|set|create|run|exec|label|annotate)\b |
        \bdocker(?:\s+compose)?\s+(?:restart|stop|start|down|up|rm|kill|prune)\b |
        \bkill(?:all)?\b | \bpkill\b |
        \btee\b |
        \bsed\s+-i\b |
        (?:^|\s)>(?!>|&)\s*\S
    )
    """
)

# 纯只读工具("all" 模式下也不拦)
_READ_TOOLS = {
    "read_file", "grep", "list_dir", "web_search", "fetch_url", "inspect",
    "memory_load", "memory_list", "browser_screenshot",
}


def classify(tool, args, runner):
    """判断一个 tool 调用是否需人工确认。返回理由(中文)或 None(放行)。"""
    m = mode()
    if m == "off" or _readonly:
        return None
    args = args or {}
    if m == "all":
        if tool in _READ_TOOLS:
            return None
        return f"审批模式=all:动作 {tool} 需确认"
    # --- high:宿主/远程命令改为**白名单默认拒绝**(2026-11 起) ---
    # 旧逻辑只拦 _WRITE_CMD_RE 里的"已知高危写命令"(黑名单), 等价改写可绕过。
    # 现策略:只有命中 agent 只读白名单(_ops_safe)的单条命令直接放行, 其余一切
    # 一律转人工审批(默认拒绝)。命中 denylist 的由 agent 立即拒绝, 不入队。
    # pod runner(2026-12 起)同样纳入管线:组内资源放行, 全局资源/提权默认挡,
    # 规则覆盖不了的交 cmd_policy 的 LLM 兜底(见 gate())。
    if tool == "run":
        if runner == "pod":
            return _pod_scope_reason(tool, args)
        return _host_cmd_reason(args.get("command", "") or "", "宿主机 root")
    if tool == "run_remote":
        return _host_cmd_reason(args.get("command", "") or "", "远程主机")
    if tool in ("write_file", "edit_file"):
        if runner == "pod":
            return _pod_scope_reason(tool, args)
        path = (args.get("path") or "").strip()
        if _host_path_denied(path):
            return None  # 已被宿主机路径护栏立即拒绝,无需排队
        if path and path != "/tmp" and not path.startswith("/tmp/"):
            return f"宿主机覆写非 /tmp 路径({tool}: {path})"
        return None
    return None


def _host_cmd_reason(cmd, where):
    """宿主/远程命令的审批判定(白名单默认拒绝)。

    - 命中 agent denylist/敏感目标(sensitive_cmd) → None(已由 agent 立即拒绝, 不入队)。
    - 命中 agent 只读白名单(_ops_safe, 单条/无元字符/非敏感目标)→ None(直接放行)。
    - 其余一切 → 返回"需确认"理由(默认拒绝, 转人工审批)。

    agent 不可导入(异常/旧版无 _ops_safe)时**保守拒绝**: 一律转审批。
    """
    try:
        import agent
        if _denied_immediately(cmd):
            return None
        if agent._ops_safe(cmd):
            return None
    except Exception:
        return f"{where}命令无法完成安全校验(默认拒绝, 需人工确认):" + _cmd_brief(cmd)
    return f"{where}命令不在只读白名单(默认拒绝, 需人工确认):" + _cmd_brief(cmd)


def _denied_immediately(cmd):
    """命令是否已被 agent 的 ops denylist 或敏感目标规则硬拒绝(命中则不入审批队列)。"""
    try:
        import agent
        if agent._ops_denied(cmd):
            return True
        fn = getattr(agent, "sensitive_cmd", None)
        return bool(fn(cmd)) if callable(fn) else False
    except Exception:
        return False


def _host_path_denied(path):
    """宿主机写路径是否已被 agent 的路径护栏拒绝。"""
    try:
        import agent
        return bool(agent._host_write_denied(path))
    except Exception:
        return False


def _cmd_brief(cmd):
    c = " ".join((cmd or "").split())
    return c[:120] + ("…" if len(c) > 120 else "")


def _pod_scope_reason(tool, args):
    """pod runner 动作的范围判定(classify 用)。组内放行,其余给理由进管线。

    硬 deny 由 agent._exec_tool 的 cmd_policy.pod_gate 先行拦截;这里把
    deny/unknown 都返回理由,交给 gate() 的 cmd_policy.decide 落记录裁决,
    保证自动拒绝也留痕。
    """
    try:
        import cmd_policy
        d, reason = cmd_policy.pod_scope_decision(tool, args or {}, None)
        if d == "allow":
            return None
        return reason or f"pod 动作需评审({tool})"
    except Exception:
        return None  # 判定异常保守放行(上游 pod_gate/denylist 仍在兜底)


# --- 存储 ---
def _load():
    try:
        with open(_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except Exception:
        pass
    return {"seq": 0, "items": []}


def _save(data):
    """原子落盘,失败静默(不因审批记录写失败影响主流程)。"""
    try:
        tmp = _FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, _FILE)
    except Exception:
        pass


def _evict(items):
    """控制文件大小:保留全部 pending + 最近的已决记录。"""
    if len(items) <= _MAX_ITEMS:
        return items
    pending = [r for r in items if r.get("status") == "pending"]
    decided = [r for r in items if r.get("status") != "pending"]
    keep = decided[-(_MAX_ITEMS - len(pending)):] if len(pending) < _MAX_ITEMS else []
    return pending + keep


def _new_id(data):
    data["seq"] = int(data.get("seq", 0)) + 1
    return "ap-%s-%04d" % (datetime.utcnow().strftime("%Y%m%d%H%M%S"), data["seq"])


def _actor_name(user):
    if isinstance(user, dict):
        return user.get("username") or "system"
    return str(user or "system")


def gate(tool, args, runner, agent_def=None, pod=None, run_id=None, user=None):
    """审批闸入口(由 agent._exec_tool 调用)。

    需确认则进入 cmd_policy 规则柜子自动裁决:
      - 规则/LLM 判 allow → 登记后立即执行(复用 _run_record 执行+核验路径),
        返回执行结果串;
      - 判 deny → 登记后标 rejected(decided_by=cmd_policy:<layer>),返回拒绝串;
      - 判 queue(uncertain+高危 / LLM 失败 / 自动裁决关闭)→ 登记pending 等
        人工,返回"已挂起"提示串。
    不需确认(只读/组内)返回 None(正常执行)。
    """
    try:
        reason = classify(tool, args, runner)
        if not reason:
            return None
        # 自动裁决管线(off 档 decide 返回 queue,与旧行为一致)
        try:
            import cmd_policy
            verdict = cmd_policy.decide(tool, args or {}, runner, pod)
        except Exception:
            verdict = None
        if verdict and verdict.get("decision") == "allow":
            aid, _ = _create(tool, args, runner, agent_def, pod, run_id, user,
                             reason, auto=True, layer=verdict.get("layer"),
                             llm_verdict=verdict.get("llm_verdict"),
                             llm_reason=verdict.get("llm_reason"))
            rec = get(aid)
            if rec:
                ok, out = _run_record(rec, actor_user=user,
                                      action="approval_auto_allow")
                return (f"【自动审批已执行({verdict.get('layer')})】"
                        f"{'OK' if ok else '执行失败'}: {str(out)[:1500]}")
            return None  # 登记失败 → 放行给正常执行路径(白名单/护栏仍在)
        if verdict and verdict.get("decision") == "deny":
            aid, _ = _create(tool, args, runner, agent_def, pod, run_id, user,
                             reason, auto=True, layer=verdict.get("layer"),
                             llm_verdict=verdict.get("llm_verdict"),
                             llm_reason=verdict.get("llm_reason"))
            if aid:
                _mark_rejected(aid, decided_by=f"cmd_policy:{verdict.get('layer')}",
                               note=verdict.get("reason") or reason)
            return (f"【安全限制:该动作被自动审批拒绝({verdict.get('layer')})】"
                    f"{verdict.get('reason') or reason}。请换组内/只读方式重试,不要重复提交。")
        return submit(tool, args, runner, agent_def, pod, run_id, user, reason)
    except Exception as e:
        # 分类/登记异常时保守放行既有自动化(denylist 仍在兜底)
        try:
            import audit
            audit.record("approval_error", detail=f"gate 异常: {e!r}", actor="approvals")
        except Exception:
            pass
        return None


def _create(tool, args, runner, agent_def, pod, run_id, user, reason,
            origin=None, auto=False, layer=None, llm_verdict=None,
            llm_reason=None):
    """登记一条写动作(不推送),返回 (aid, reused)。相同(pending)动作去重。

    ``origin`` 标注记录来源(如 "podwatch"),仅用于前端区分「AI 建议」与
    人工/agent 触发的挂起动作;为空即普通来源,向后兼容旧调用点。
    ``auto`` 标记该记录由自动档登记(经 auto_execute 立即执行,非人工批准)。
    ``layer``/``llm_verdict``/``llm_reason`` 是 cmd_policy 自动裁决的溯源字段。
    """
    args = args or {}
    actor = _actor_name(user)
    aid = None
    reused = False
    with _LOCK:
        data = _load()
        # 去重:同一 actor+tool+args 已有 pending 时复用
        sig = json.dumps({"t": tool, "a": args}, ensure_ascii=False, sort_keys=True)
        for r in data.get("items", []):
            if r.get("status") == "pending" and r.get("actor") == actor and \
                    json.dumps({"t": r.get("tool"), "a": r.get("args", {})},
                               ensure_ascii=False, sort_keys=True) == sig:
                aid = r["id"]
                reused = True
                break
        if aid is None:
            aid = _new_id(data)
            rec = {
                "id": aid,
                "ts": datetime.utcnow().isoformat(),
                "actor": actor,
                "role": (user or {}).get("role") if isinstance(user, dict) else "",
                "tool": tool,
                "args": args,
                "runner": runner,
                "pod": pod or "",
                "agent_id": (agent_def or {}).get("id", "") if agent_def else "",
                "run_id": run_id or "",
                "reason": reason,
                "origin": origin or "",
                "auto": bool(auto),
                "decision_layer": layer or "",
                "llm_verdict": llm_verdict or "",
                "llm_reason": llm_reason or "",
                "status": "pending",
                "decided_ts": None,
                "decided_by": None,
                "executed_ts": None,
                "exec_ok": None,
                "exec_out": "",
                "verify": None,
            }
            data.setdefault("items", []).append(rec)
            data["items"] = _evict(data["items"])
            _save(data)
    try:
        import audit
        audit.record("approval_pending",
                     detail=f"id={aid} tool={tool} runner={runner} reason={reason}",
                     actor=actor)
    except Exception:
        pass
    return aid, reused


def submit(tool, args, runner, agent_def=None, pod=None, run_id=None, user=None,
           reason="", origin=None):
    """登记一条待确认写动作,返回提示串。相同(pending)动作去重。"""
    aid, reused = _create(tool, args, runner, agent_def, pod, run_id, user,
                          reason, origin=origin)
    # 新 pending 记录 → 推送 admin 群(kind='approval-pending')。同一 pod 5 分钟
    # 内多条 pending 合并成一条(event_key 带时间桶); 去重记录复用时不重推。
    # 收件人是 admin(has_perm('infra.host')/admin/super), notify_event 按组解析
    # 发不到, 走 cert_alerts.notify_admins 直发。独立线程, 不阻塞提交流程。
    if not reused:
        threading.Thread(target=_notify_pending, args=(pod, reason),
                         daemon=True).start()
    return (f"【已挂起,等待确认(approval id={aid})】本次未执行。该动作属需确认的写操作,"
            f"已登记审批队列,请勿重复提交;由具备 admin/infra.host 权限者经 "
            f"POST /api/agents/approve 批准后执行,或 /api/agents/reject 作废。可继续其它只读步骤。")


def auto_execute(tool, args, runner, agent_def=None, pod=None, run_id=None,
                 user=None, reason="", origin="auto"):
    """自动档:登记**并立即执行**一条动作,不经人工审批。返回 (ok, output)。

    仅供受信的内部驱动(podwatch 自动档)调用——命令必须先由调用方白名单校验
    (_validate_remedy),此处沿用 approve() 的同一条执行路径
    (agent.resume_approved)与事后核验闭环,记录状态直接落 executed,供审批页过目。
    """
    aid, _ = _create(tool, args, runner, agent_def, pod, run_id, user,
                     reason, origin=origin, auto=True, layer="podwatch_rules")
    rec = get(aid)
    if not rec:
        return False, f"审批记录登记失败: {aid}"
    try:
        import audit
        audit.record("approval_auto",
                     detail=f"id={aid} tool={tool} runner={runner} "
                            f"pod={pod or '-'} reason={str(reason)[:120]}",
                     actor=_actor_name(user))
    except Exception:
        pass
    return _run_record(rec, actor_user=user, action="approval_auto_exec")


def _notify_pending(pod, reason):
    """推送 admin: 有新的待审批 AI 命令(合并去重, best-effort)。"""
    try:
        import cert_alerts
        brief = " ".join(str(reason or "").split())[:80]
        scope = pod or "host"
        bucket = int(time.time() // 300)  # 5 分钟桶: 同一 pod 多条 pending 合并
        cert_alerts.notify_admins(
            f"approval:{scope}:{bucket}", "approval-pending",
            "AI 待审批命令",
            f"AI 待审批命令:{brief}" + (f"(pod: {pod})" if pod else ""),
            url="/ops/approvals", urgency="high")
    except Exception:
        pass


# --- 查询 ---
def get(aid):
    with _LOCK:
        for r in _load().get("items", []):
            if r.get("id") == aid:
                return r
    return None


def list_records(status=None, limit=50):
    with _LOCK:
        items = list(_load().get("items", []))
    if status == "done":
        # "done" is the UI's umbrella for anything already decided.
        items = [r for r in items if r.get("status") != "pending"]
    elif status and status != "all":
        items = [r for r in items if r.get("status") == status]
    return list(reversed(items))[:limit]


# --- 审批执行 ---
def approve(aid, actor_user=None):
    """批准并执行一条挂起动作。返回 (ok, message)。"""
    rec = get(aid)
    if not rec:
        return False, f"审批记录不存在: {aid}"
    if rec.get("status") != "pending":
        return False, f"该动作已处理(status={rec.get('status')})"
    # "下次同类操作":批准前顺带核验上一批待核验动作(只读,best-effort)
    try:
        verify_pending(limit=3)
    except Exception:
        pass
    return _run_record(rec, actor_user=actor_user, action="approval_approve")


def _run_record(rec, actor_user=None, action="approval_approve"):
    """执行一条已登记动作,回写状态并登记事后核验。返回 (ok, output)。

    approve()(人工批准)与 auto_execute()(自动档)共用此路径,确保两条入口的
    执行、落盘与核验行为完全一致,只有 audit action 名不同。
    """
    aid = rec.get("id")
    by = _actor_name(actor_user)
    try:
        import agent
        ok, out = agent.resume_approved(rec, user=actor_user)
    except Exception as e:
        ok, out = False, f"执行异常: {e!r}"
    with _LOCK:
        data = _load()
        for r in data.get("items", []):
            if r.get("id") == aid:
                r["status"] = "executed" if ok else "failed"
                r["decided_ts"] = datetime.utcnow().isoformat()
                r["decided_by"] = by
                r["executed_ts"] = datetime.utcnow().isoformat()
                r["exec_ok"] = bool(ok)
                r["exec_out"] = str(out)[:2000]
                if ok:
                    vcmd = build_verify_cmd(r)
                    if vcmd:
                        r["verify"] = {"cmd": vcmd, "status": "pending",
                                       "ts": None, "out": ""}
                break
        _save(data)
    try:
        import audit
        audit.record(action,
                     detail=f"id={aid} ok={ok} by={by} out={str(out)[:300]}",
                     actor=by)
    except Exception:
        pass
    return ok, out


def _mark_rejected(aid, decided_by="", note=""):
    """把一条 pending 记录直接标 rejected(自动裁决拒绝/一次性清理用)。"""
    with _LOCK:
        data = _load()
        for r in data.get("items", []):
            if r.get("id") == aid and r.get("status") == "pending":
                r["status"] = "rejected"
                r["decided_ts"] = datetime.utcnow().isoformat()
                r["decided_by"] = decided_by or "cmd_policy"
                if note:
                    r["exec_out"] = str(note)[:500]
                break
        _save(data)
    try:
        import audit
        audit.record("approval_auto_reject",
                     detail=f"id={aid} by={decided_by} note={str(note)[:200]}",
                     actor=decided_by or "cmd_policy")
    except Exception:
        pass


def reject(aid, actor_user=None, reason=""):
    """拒绝/作废一条挂起动作。返回 (ok, message)。"""
    rec = get(aid)
    if not rec:
        return False, f"审批记录不存在: {aid}"
    if rec.get("status") != "pending":
        return False, f"该动作已处理(status={rec.get('status')})"
    by = _actor_name(actor_user)
    with _LOCK:
        data = _load()
        for r in data.get("items", []):
            if r.get("id") == aid:
                r["status"] = "rejected"
                r["decided_ts"] = datetime.utcnow().isoformat()
                r["decided_by"] = by
                r["exec_out"] = str(reason or "")[:500]
                break
        _save(data)
    try:
        import audit
        audit.record("approval_reject", detail=f"id={aid} by={by} reason={reason}", actor=by)
    except Exception:
        pass
    return True, f"已拒绝并作废 {aid}"


# --- 事后核验闭环 ---
def build_verify_cmd(rec):
    """为一个已执行的写动作构造**只读**核验命令(无法构造则返回 None)。"""
    tool = rec.get("tool")
    args = rec.get("args") or {}
    if tool in ("run", "run_remote"):
        cmd = args.get("command", "") or ""
        if re.search(r"(?i)\bsystemctl\s+(?:restart|stop|start)\s+([\w.@-]+)", cmd):
            unit = re.search(r"(?i)\bsystemctl\s+(?:restart|stop|start)\s+([\w.@-]+)", cmd).group(1)
            return f"systemctl is-active {unit} 2>&1; systemctl --no-pager --lines=0 status {unit} 2>&1 | head -5"
        m = re.search(r"(?i)\bsupervisorctl\s+(?:restart|stop|start)\s+([\w.:-]+)", cmd)
        if m:
            return f"supervisorctl status {m.group(1)} 2>&1"
        m = re.search(r"(?i)kubectl\s+(?:delete|scale|apply|patch|rollout|edit|replace)\s+(\w+)\s*([^\s|;]*)?", cmd)
        if m:
            kind, name = m.group(1), (m.group(2) or "").lstrip("/")
            if name:
                return f"kubectl get {kind} {name} -A 2>&1 || kubectl get {kind} {name} 2>&1"
            return f"kubectl get {kind} -A 2>&1 | head -30"
        m = re.search(r"(?i)\bdocker(?:\s+compose)?\s+(?:restart|stop|start|up|down)\s*([^\s|;]*)?", cmd)
        if m:
            svc = (m.group(1) or "").strip()
            return (f"docker compose ps {svc} 2>&1 || docker ps -a --filter name={svc} 2>&1"
                    if svc else "docker compose ps 2>&1 || docker ps -a 2>&1")
        # rm/rmdir/mv:确认目标是否已消失
        m = re.search(r"(?i)\b(?:rm|rmdir)\b[^\s]*\s+(?:-[^\s]+\s+)*([^\s|;&]+)", cmd)
        if m:
            tgt = m.group(1)
            if tgt.startswith("/") or tgt.startswith("~"):
                import shlex
                return f"test -e {shlex.quote(tgt)} && echo '仍存在' || echo '已删除'"
        # truncate/chmod/chown:看目标元数据
        m = re.search(r"(?i)\b(?:truncate|chmod|chown)\b[^\n]*?\s([^\s|;&]+)$", cmd)
        if m and m.group(1).startswith("/"):
            import shlex
            return f"ls -ld {shlex.quote(m.group(1))} 2>&1"
        return None
    if tool in ("write_file", "edit_file"):
        path = (args.get("path") or "").strip()
        if path:
            import shlex
            return f"ls -l {shlex.quote(path)} 2>&1"
    return None


def _run_verify(rec, vcmd):
    """执行只读核验命令,返回 (ok, out)。按记录的 runner 决定执行位置。"""
    import agent
    runner = rec.get("runner")
    if rec.get("tool") == "run_remote":
        import remote_hosts
        return remote_hosts.run_remote((rec.get("args") or {}).get("host", ""),
                                       vcmd, sudo=False, timeout=15)
    if runner == "pod" and rec.get("pod"):
        return agent._run_in_pod(rec["pod"], vcmd, 15)
    return agent._run_host(vcmd, 15)


def verify_pending(limit=5):
    """执行若干待核验记录(只读),结果写 audit + agent_memory。返回 (n, results)。"""
    todo = []
    with _LOCK:
        for r in _load().get("items", []):
            if r.get("status") == "executed" and isinstance(r.get("verify"), dict) \
                    and r["verify"].get("status") == "pending":
                todo.append(r["id"])
    todo = todo[-max(1, int(limit)):]
    results = []
    for aid in todo:
        rec = get(aid)
        if not rec or not rec.get("verify"):
            continue
        vcmd = rec["verify"].get("cmd")
        try:
            ok, out = _run_verify(rec, vcmd)
        except Exception as e:
            ok, out = False, f"核验异常: {e!r}"
        out_s = str(out or "")[:500]
        with _LOCK:
            data = _load()
            for r in data.get("items", []):
                if r.get("id") == aid and isinstance(r.get("verify"), dict):
                    r["verify"]["status"] = "ok" if ok else "fail"
                    r["verify"]["ts"] = datetime.utcnow().isoformat()
                    r["verify"]["out"] = out_s
                    break
            _save(data)
        # 写入 audit + agent_memory
        try:
            import audit
            audit.record("approval_verify",
                         detail=f"id={aid} cmd={vcmd} ok={ok} out={out_s[:200]}",
                         actor="approvals")
        except Exception:
            pass
        try:
            import agent_memory
            ns = rec.get("agent_id") or "ops"
            agent_memory.save(ns, f"verify:{aid}",
                              f"[{'OK' if ok else 'FAIL'}] {vcmd} -> {out_s[:300]}")
        except Exception:
            pass
        results.append({"id": aid, "cmd": vcmd, "ok": ok, "out": out_s})
    return len(results), results


# --- HTTP 端点(仅 admin+/infra.host 可用) ---
# 说明:本蓝图由 app.py 在启动时显式 register_blueprint(approvals.approvals_bp) 注册。
try:
    from flask import Blueprint, request, jsonify
    import users

    approvals_bp = Blueprint("api_approvals", __name__, url_prefix="/api/agents")

    def _has_bearer_header():
        """请求是否使用 Authorization: Bearer token(审批端点不允许)。"""
        auth = request.headers.get("Authorization", "") or ""
        return re.match(r"^\s*bearer(?:\s|$)", auth, re.I) is not None

    @approvals_bp.before_request
    def _approvals_deny_guest():
        """审批端点只接受交互式登录会话: 拒绝 Bearer token(防零登录审批绕过), 封禁 guest。"""
        if _has_bearer_header():
            return jsonify({"error": {
                "code": "FORBIDDEN",
                "message": "审批端点仅允许交互式登录会话,不接受 Bearer token;"
                           "Approval endpoints require an interactive session "
                           "(Bearer tokens are not accepted)"}}), 403
        _u = _resolve_actor()
        if _u and (_u.get("role") or "") == "guest":
            return jsonify({"error": {"code": "FORBIDDEN",
                                      "message": "游客无权访问审批"}}), 403
        return None

    def _resolve_actor():
        """解析当前操作者(仅 Flask 登录会话; 不接受 Bearer token),失败返回 None。"""
        try:
            from flask import session
            if session.get("logged_in"):
                u = users.get_user(session.get("user"))
                if u:
                    return u
        except Exception:
            pass
        return None

    def _is_approver(u):
        # 仅 admin/super 可审批。infra.host 被 guest 与 user 共同持有,若作为审批
        # 依据则申请者可自审批自己的高危写动作 → 必须收口到角色。
        if not u:
            return False
        return (u.get("role") or "") in ("super", "admin")

    def _as_int(v, default, lo=1, hi=200):
        try:
            return max(lo, min(hi, int(v)))
        except Exception:
            return default

    def _deny():
        u = _resolve_actor()
        if not u:
            return jsonify({"error": {"code": "UNAUTHORIZED",
                                      "message": "需要登录"}}), 401
        if not _is_approver(u):
            return jsonify({"error": {"code": "FORBIDDEN",
                                      "message": "需要 admin 及以上权限"}}), 403
        return u

    @approvals_bp.route("/approvals", methods=["GET"])
    def approvals_list():
        u = _deny()
        if not isinstance(u, dict):
            return u
        status = (request.args.get("status") or "pending").strip()
        recs = list_records(status=status, limit=_as_int(request.args.get("limit"), 50))
        return jsonify({"approvals": recs, "mode": mode()})

    @approvals_bp.route("/approve", methods=["POST"])
    def approvals_approve():
        u = _deny()
        if not isinstance(u, dict):
            return u
        body = request.get_json(silent=True) or {}
        aid = (body.get("id") or "").strip()
        if not aid:
            return jsonify({"error": {"code": "BAD_REQUEST", "message": "缺少 id"}}), 400
        ok, msg = approve(aid, actor_user=u)
        return jsonify({"ok": ok, "message": msg, "id": aid}), (200 if ok else 400)

    @approvals_bp.route("/reject", methods=["POST"])
    def approvals_reject():
        u = _deny()
        if not isinstance(u, dict):
            return u
        body = request.get_json(silent=True) or {}
        aid = (body.get("id") or "").strip()
        if not aid:
            return jsonify({"error": {"code": "BAD_REQUEST", "message": "缺少 id"}}), 400
        ok, msg = reject(aid, actor_user=u, reason=body.get("reason", ""))
        return jsonify({"ok": ok, "message": msg, "id": aid}), (200 if ok else 400)

    @approvals_bp.route("/approvals/verify", methods=["POST"])
    def approvals_verify():
        u = _deny()
        if not isinstance(u, dict):
            return u
        n, results = verify_pending(limit=_as_int((request.get_json(silent=True) or {}).get("limit"), 5))
        return jsonify({"ok": True, "checked": n, "results": results})

    _HAS_BP = True
except Exception:
    approvals_bp = None
    _HAS_BP = False
    import logging
    logging.getLogger("approvals").exception("审批蓝图创建失败,/api/agents/approvals 等端点将不可用")

# app.py 启动时 import 本模块(approvals), 借此拉起 cert_alerts 的证书到期/
# 攻击激增检查线程(同 podwatch 的 import 自启模式; app.py 不归本包改)。
try:
    import cert_alerts  # noqa: F401
except Exception:
    import logging
    logging.getLogger("approvals").exception("cert_alerts 启动失败")

