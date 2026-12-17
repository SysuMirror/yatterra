#!/usr/bin/env python3
"""ARTEX 自主渗透平台客户端 — 驱动端到端渗透测试。

ARTEX(github.com/mhtsec/ARTEX)部署在 `clouds/group-artex` pod，Go 单体后端，
把 Next.js 前端内嵌在二进制里，对外是纯 REST：
  POST /api/tasks                       建任务(description + goal) → 自动起跑
  GET  /api/tasks                       任务列表 + 当前 active
  GET  /api/exploration/findings        漏洞结果(可分页/按任务/按等级过滤)
  GET  /api/stats                       全局统计(资产/流量/引擎状态)
  POST /api/tasks/{id}/control          pause / resume

鉴权只有一条路：JWT(HS256, sub=ARTEX, TTL 7 天)。没有服务 token / API key。
本模块直接读 ARTEX 的签名密钥 `jwt.key`(32 随机字符)自签 token —— 这样平台侧
不必持有 ARTEX 的管理员口令，也不会因管理员改密而失效。密钥路径/URL 走
`siteconf.ARTEX_URL` / `siteconf.ARTEX_KEY_FILE`(env 可覆盖)。

纯 stdlib；任何网络/解析错误都收敛成 (ok, ...) 或抛 ArtexError，绝不 500。
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.request

import siteconf

log = logging.getLogger(__name__)

BASE = siteconf.ARTEX_URL.rstrip("/")
KEY_FILE = siteconf.ARTEX_KEY_FILE
_TIMEOUT = float(os.environ.get("YATTERRA_ARTEX_TIMEOUT", "30"))

_tok_cache = {"token": None, "exp": 0}


class ArtexError(RuntimeError):
    pass


# ── JWT 自签 ────────────────────────────────────────────────────────────────
def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=")


def _mint():
    try:
        with open(KEY_FILE, "rb") as f:
            key = f.read().strip()
    except OSError as e:
        raise ArtexError(f"读不到 ARTEX 签名密钥 {KEY_FILE}: {e}")
    if len(key) < 16:
        raise ArtexError("ARTEX 签名密钥异常(过短)")
    now = int(time.time())
    exp = now + 3600  # 自签 1h，比 ARTEX 的 7 天短——过期内按需重签
    hdr = _b64(json.dumps({"alg": "HS256", "typ": "JWT"},
                          separators=(",", ":")).encode())
    pl = _b64(json.dumps({"sub": "ARTEX", "iat": now, "exp": exp},
                         separators=(",", ":")).encode())
    sig = _b64(hmac.new(key, hdr + b"." + pl, hashlib.sha256).digest())
    return (hdr + b"." + pl + b"." + sig).decode(), exp


def _token(force=False):
    if not force and _tok_cache["token"] and _tok_cache["exp"] - 60 > time.time():
        return _tok_cache["token"]
    tok, exp = _mint()
    _tok_cache.update(token=tok, exp=exp)
    return tok


# ── HTTP ────────────────────────────────────────────────────────────────────
def _request(method, path, body=None, retry=True):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + _token())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 401 and retry:
            _token(force=True)  # 可能密钥轮换了/时钟偏差，重签一次
            return _request(method, path, body, retry=False)
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise ArtexError(f"ARTEX {method} {path} → HTTP {e.code} {detail}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ArtexError(f"连不上 ARTEX({BASE}): {e}")


def _get(path):
    return _request("GET", path)


def _post(path, body):
    return _request("POST", path, body)


# ── 对外 API ────────────────────────────────────────────────────────────────
def status():
    """连通性 + 全局统计 + 任务概览。失败也返回结构体（ok=False），不抛。"""
    out = {"ok": False, "url": BASE, "reachable": False}
    try:
        h = _get("/api/health")
        out["reachable"] = bool(h.get("ok"))
        out["version"] = h.get("version")
    except ArtexError as e:
        out["error"] = str(e)
        return out
    try:
        out["stats"] = _get("/api/stats")
    except ArtexError:
        pass
    try:
        tasks = list_tasks()
        out["tasks"] = tasks.get("tasks", [])
        out["active"] = tasks.get("active")
        out["ok"] = True
    except ArtexError as e:
        out["error"] = str(e)
    return out


def list_tasks():
    d = _get("/api/tasks")
    return {"tasks": d.get("tasks", []) or [], "active": d.get("active") or ""}


def preflight():
    """无副作用自检：签名密钥可读 + ARTEX 可达。**绝不抛**。

    把面板上含糊的「不可达」细化为可读原因——区分「密钥不可读/过短」与
    「ARTEX 网络不可达」。返回 {ok, key_file, key_readable, reachable, error?}。
    """
    out = {"ok": False, "url": BASE, "key_file": KEY_FILE,
           "key_readable": False, "reachable": False}
    try:
        with open(KEY_FILE, "rb") as f:
            key = f.read().strip()
    except OSError as e:
        out["error"] = f"读不到签名密钥 {KEY_FILE}: {e}"
        return out
    out["key_readable"] = len(key) >= 16
    if not out["key_readable"]:
        out["error"] = "签名密钥过短（<16 字节），无法自签 JWT"
        return out
    try:
        out["reachable"] = bool(_get("/api/health").get("ok"))
    except ArtexError as e:
        out["error"] = str(e)
        return out
    out["ok"] = out["reachable"]
    return out


def create_task(description, goal="", name=None, category_id=None,
                company_ids=None, timeout_seconds=None):
    """建一个渗透任务并让它自动起跑。返回 TaskDTO。"""
    body = {"description": (description or "").strip() or "未命名任务",
            "goal": (goal or "").strip()}
    if name:
        body["name"] = name
    if category_id:
        body["category_id"] = category_id
    if company_ids:
        body["company_ids"] = company_ids
    if timeout_seconds:
        body["timeout_seconds"] = int(timeout_seconds)
    return _post("/api/tasks", body)


def add_scope(task_id, kind, value, reason=""):
    """给已建任务补一条 scope（belt-and-suspenders；描述里通常已点名目标）。

    POST /api/tasks/{id}/scope {kind,value,reason}。kind ∈
    company|root_domain|subdomain|ip|cidr|icp|keyword；裸 IP 在 ARTEX 侧存成 /32。
    返回 TaskScope JSON。
    """
    kind = str(kind or "").strip()
    value = str(value or "").strip()
    if not kind or not value:
        raise ArtexError("add_scope 需要 kind 和 value")
    return _post(f"/api/tasks/{task_id}/scope",
                 {"kind": kind, "value": value, "reason": str(reason or "")})


def create_pod_scan(pod, ip, port=8080, goal="", name=None, reason="",
                    timeout_seconds=None):
    """对一个 Pod 的内部 k8s Service 建 ARTEX 渗透任务。

    描述里点名 ``http://<ip>:<port>``（planner 提取目标的主要信号），随后补一条
    ``ip`` scope（/32）。scope 补挂失败只记日志——任务已建成，不因此整体失败
    （描述已含目标）。返回 {"task": TaskDTO, "scope": TaskScope|None, "target": str}。
    """
    target = f"http://{ip}:{port}"
    desc = (f"对 Pod {pod} 的内部 k8s Service {target} 做端到端渗透测试。"
            f"目标仅为该 Pod 的私有服务（ClusterIP {ip}:{port}），"
            f"请勿越界扫描集群内其他资产。")
    t = create_task(desc, goal=(goal or "").strip(),
                    name=name or f"pod-scan:{pod}",
                    timeout_seconds=timeout_seconds)
    tid = t.get("id") or t.get("task_id") or t.get("ID")
    scope = None
    if tid and ip:
        try:
            scope = add_scope(tid, "ip", ip, reason=reason or f"pod-internal:{pod}")
        except ArtexError as e:
            log.warning("add_scope failed task=%s ip=%s: %s", tid, ip, e)
    return {"task": t, "scope": scope, "target": target}


def task_detail(task_id):
    return _get(f"/api/tasks/{task_id}")


def control_task(task_id, action):
    if action not in ("pause", "resume"):
        raise ValueError("action 只能是 pause/resume")
    return _post(f"/api/tasks/{task_id}/control", {"action": action})


def set_active(task_id):
    return _post("/api/active", {"id": str(task_id)})


def list_findings(task=None, severity=None, status=None, q=None,
                  page=1, limit=50):
    """漏洞结果，**统一**返回 {items,total,page,page_size}。

    坑：ARTEX 在带 ``task`` 过滤时返回的是**裸数组**（不理会 page/limit），
    其余情况返回分页对象——调用方只认 ``.items`` 就会把结果当成空。这里归一化。
    """
    from urllib.parse import urlencode
    params = {"page": int(page), "limit": int(limit)}
    if task:
        params["task"] = str(task)
    if severity:
        params["severity"] = severity
    if status:
        params["status"] = status
    if q:
        params["q"] = q
    d = _get("/api/exploration/findings?" + urlencode(params))
    if isinstance(d, list):
        return {"items": d, "total": len(d), "page": 1, "page_size": len(d)}
    if isinstance(d, dict) and "items" not in d:
        # 其他意外形状：只要里面有 list 就当 items，兜底别让前端炸
        for v in d.values():
            if isinstance(v, list):
                return {"items": v, "total": len(v), "page": int(page),
                        "page_size": int(limit), **{k: x for k, x in d.items() if k != "items"}}
        return {"items": [], "total": 0, "page": int(page), "page_size": int(limit)}
    return d


def finding_detail(fid):
    return _get(f"/api/exploration/findings/{fid}")


def findings_stats():
    return _get("/api/exploration/findings/stats")


# ── AI 工作台所需扩展（任务分类 / finding 更新 / 全量分页） ──────────────────
def _patch(path, body):
    return _request("PATCH", path, body)


def list_task_categories():
    d = _get("/api/task-categories")
    return (d or {}).get("categories", []) or []


def find_or_create_task_category(name):
    """按名称（大小写不敏感）查找 ARTEX 任务分类，不存在则创建。"""
    name = str(name or "").strip()
    if not name:
        raise ArtexError("category name 不能为空")
    nk = name.casefold()
    for c in list_task_categories():
        if str(c.get("name") or "").strip().casefold() == nk:
            return c
    try:
        return _post("/api/task-categories", {"name": name})
    except ArtexError as e:
        if "409" not in str(e):
            raise
        for c in list_task_categories():
            if str(c.get("name") or "").strip().casefold() == nk:
                return c
        raise


def patch_task_category(task_id, category_id):
    """给任务设置分类（category_id=None 清空）。"""
    return _patch(f"/api/tasks/{task_id}/category", {"category_id": category_id})


def patch_finding(fid, **fields):
    """更新 finding 的 status/severity/name/vulnclass 子集。"""
    allowed = {"status", "severity", "name", "vulnclass"}
    body = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not body:
        raise ValueError("patch_finding 需要至少一个字段(status/severity/name/vulnclass)")
    return _patch(f"/api/exploration/findings/{fid}", body)


def iter_findings(page_size=200, max_pages=500):
    """分页拉取全部 findings（standalone findings 表模式）。

    仅当所有页都成功时返回列表；中途失败抛 ArtexError（调用方不应据此把
    老数据标成已消失）。
    """
    page_size = max(1, min(200, int(page_size)))
    out, page, total = [], 1, None
    while page <= max_pages:
        d = _get(f"/api/exploration/findings?page={page}&limit={page_size}")
        if isinstance(d, list):
            out.extend(d)
            break
        items = (d or {}).get("items") or []
        out.extend(items)
        tot = (d or {}).get("total")
        if isinstance(tot, int):
            total = tot
        if len(items) < page_size or (total is not None and len(out) >= total):
            break
        page += 1
    return out
