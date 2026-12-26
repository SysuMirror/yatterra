#!/usr/bin/env python3
"""GitHub issue 集成（ARTEX AI 工作台）。

Token：env YATTERRA_GITHUB_TOKEN / GITHUB_TOKEN 优先；否则读 gh CLI 的
hosts.yml（默认 ~/.config/gh/hosts.yml，可由 YATTERRA_GH_HOSTS_FILE
覆盖）。token 只用于请求头，绝不返回给 API、绝不写日志。

请求显式绕过 HTTP(S)_PROXY（trust_env=False），只访问 api.github.com。
公开仓库的 issue 只使用脱敏/AI 生成的摘要，不含目标域名、原始证据或报告。
"""
import os
import re
import threading
import time

import requests

import siteconf
import redaction
from artex_triage import (
    CATEGORY_LABELS, SUBTAG_LABELS, fallback_issue_fields, secret_scan,
)

API_BASE = "https://api.github.com"
_TIMEOUT = 15
_cache_lock = threading.Lock()
_repo_cache = {}      # repo -> (ts, data)
_auth_cache = {"ts": 0, "data": None}
_REPO_TTL = 300
_AUTH_TTL = 300


class GitHubError(RuntimeError):
    pass


# ── token ───────────────────────────────────────────────────────────────────
def _hosts_file():
    return (os.environ.get("YATTERRA_GH_HOSTS_FILE")
            or getattr(siteconf, "GITHUB_GH_HOSTS_FILE", "")
            or os.path.join(os.path.expanduser("~"), ".config", "gh", "hosts.yml"))


def _read_gh_hosts(path=None):
    path = path or _hosts_file()
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    section = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace() and line.rstrip().endswith(":"):
            section = line.strip()[:-1].strip().strip('"\'')
            continue
        if section == "github.com" and ":" in line:
            k, v = line.strip().split(":", 1)
            out[k.strip()] = v.strip().strip('"\'')
    return out


def get_token():
    """返回 (token, source)，source ∈ env / gh_cli / none。"""
    for env_name in ("YATTERRA_GITHUB_TOKEN", "GITHUB_TOKEN"):
        v = (os.environ.get(env_name) or "").strip()
        if v:
            return v, "env"
    hosts = _read_gh_hosts()
    tok = (hosts.get("oauth_token") or hosts.get("token") or "").strip()
    if tok:
        return tok, "gh_cli"
    return "", "none"


# ── HTTP ────────────────────────────────────────────────────────────────────
def _headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "yatterra-artex-ai",
    }


def _api(method, path, body=None, timeout=_TIMEOUT, allow_ambiguous=False):
    """返回 {ok,status,data,error?,retry_after?,ambiguous?,network_error?}。"""
    token, _ = get_token()
    if not token:
        return {"ok": False, "status": 0, "error": "未配置 GitHub token"}
    sess = requests.Session()
    sess.trust_env = False  # 忽略 HTTP_PROXY/HTTPS_PROXY，直连 api.github.com
    try:
        resp = sess.request(method, API_BASE + path, headers=_headers(token),
                            json=body, timeout=timeout)
    except requests.RequestException as e:
        return {"ok": False, "status": 0, "error": f"GitHub 请求失败: {type(e).__name__}",
                "network_error": True, "ambiguous": bool(allow_ambiguous)}
    data = None
    try:
        data = resp.json()
    except ValueError:
        data = None
    if 200 <= resp.status_code < 300:
        return {"ok": True, "status": resp.status_code, "data": data}
    msg = ""
    if isinstance(data, dict):
        msg = str(data.get("message") or "")
        errs = data.get("errors")
        if errs:
            msg += f" ({errs})"
    if not msg:
        msg = (resp.text or "")[:200]
    retry_after = resp.headers.get("Retry-After")
    if resp.headers.get("X-RateLimit-Remaining") == "0":
        reset = resp.headers.get("X-RateLimit-Reset")
        if reset and reset.isdigit():
            retry_after = str(max(1, int(reset) - int(time.time())))
    out = {"ok": False, "status": resp.status_code,
           "error": f"HTTP {resp.status_code}: {msg[:300]}", "data": data}
    if retry_after:
        try:
            out["retry_after"] = int(retry_after)
        except ValueError:
            pass
    return out


def auth_status(force=False):
    """给 UI 用的认证状态（不含 token）。带缓存避免每次轮询都打网络。"""
    now = time.time()
    with _cache_lock:
        if not force and _auth_cache["data"] and now - _auth_cache["ts"] < _AUTH_TTL:
            return dict(_auth_cache["data"])
    tok, source = get_token()
    data = {"configured": bool(tok), "source": source, "login": None, "error": None}
    if tok:
        r = _api("GET", "/user", timeout=8)
        if r.get("ok") and isinstance(r.get("data"), dict):
            data["login"] = r["data"].get("login")
        elif r.get("status") == 401:
            data["error"] = "GitHub token 无效或已过期"
        else:
            data["error"] = r.get("error")
    with _cache_lock:
        _auth_cache.update(ts=now, data=data)
    return dict(data)


# ── repo metadata ───────────────────────────────────────────────────────────
def repo_info(repo, force=False):
    repo = str(repo or "").strip().lower()
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo):
        return {"ok": False, "error": "仓库格式应为 owner/repo"}
    now = time.time()
    with _cache_lock:
        hit = _repo_cache.get(repo)
        if not force and hit and now - hit[0] < _REPO_TTL:
            return dict(hit[1])
    r = _api("GET", f"/repos/{repo}")
    if not r.get("ok"):
        out = {"ok": False, "repo": repo, "error": r.get("error") or "读取仓库失败"}
    else:
        d = r.get("data") or {}
        perms = d.get("permissions") or {}
        out = {
            "ok": True, "repo": repo, "full_name": d.get("full_name") or repo,
            "private": bool(d.get("private")),
            "visibility": d.get("visibility") or ("private" if d.get("private") else "public"),
            "public": not bool(d.get("private")),
            "archived": bool(d.get("archived")),
            "has_issues": bool(d.get("has_issues", True)),
            "can_push": bool(perms.get("push")),
            "permissions": {"admin": bool(perms.get("admin")),
                            "push": bool(perms.get("push")),
                            "pull": bool(perms.get("pull"))},
            "default_branch": d.get("default_branch") or "",
            "html_url": d.get("html_url") or f"https://github.com/{repo}",
        }
    with _cache_lock:
        _repo_cache[repo] = (now, out)
    return dict(out)


def make_repo_key(host, repo):
    """('github.com','Owner/Repo') -> 'gh:owner/repo'；gitee -> 'gitee:owner/repo'。"""
    host = (host or "").lower().replace("www.", "")
    repo = str(repo or "").strip().strip("/")
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if host in ("github.com", "gh"):
        return f"gh:{repo.lower()}" if repo else ""
    if host in ("gitee.com", "gitee"):
        return f"gitee:{repo.lower()}" if repo else ""
    return f"{host}:{repo.lower()}" if host and repo else ""


def parse_repo_key(repo_key):
    """返回 (host, owner/repo, html_url)。"""
    key = str(repo_key or "").strip()
    if not key:
        return "", "", ""
    if ":" in key:
        p, repo = key.split(":", 1)
        host = {"gh": "github.com", "gitee": "gitee.com"}.get(p.lower(), p.lower())
    else:
        host, repo = "github.com", key
    repo = repo.strip("/")
    url = f"https://{host}/{repo}" if host and repo else ""
    return host, repo, url


def issue_target_status(repo_key, force=False):
    """判断仓库是否可作为 issue 目标（仅 GitHub 且 token 有 push 权限）。"""
    host, repo, url = parse_repo_key(repo_key)
    out = {"ok": False, "writable": False, "repo_key": str(repo_key or ""),
           "host": host, "repo": repo, "html_url": url, "reason": "",
           "public": None, "visibility": "", "default_branch": ""}
    if not repo_key or not repo:
        out["reason"] = "未识别到对应仓库"
        return out
    if host != "github.com":
        out["reason"] = f"非 GitHub 仓库（{host}），不支持自动/手动创建 GitHub issue"
        return out
    info = repo_info(repo, force=force)
    if not info.get("ok"):
        out["reason"] = info.get("error") or "仓库不可用"
        return out
    out.update({"public": info.get("public"), "visibility": info.get("visibility", ""),
                "default_branch": info.get("default_branch", "")})
    if info.get("archived"):
        out["reason"] = "仓库已归档（archived），无法创建 issue"
        return out
    if info.get("has_issues") is False:
        out["reason"] = "仓库未启用 Issues"
        return out
    if not info.get("can_push"):
        out["reason"] = "当前 GitHub token 无该仓库写权限（可能为第三方上游仓库）"
        return out
    out.update({"ok": True, "writable": True,
                "reason": "GitHub 仓库可写，可创建 issue"})
    return out


# ── issue rendering ─────────────────────────────────────────────────────────
def marker_for(fid):
    return f"<!-- yatterra-artex-finding:{fid} -->"


def _safe_issue_text(label, finding):
    """校验 AI 生成的 issue 文本；缺失/含敏感内容时走安全兜底。"""
    cat = label.get("category") or "other"
    sev = str(finding.get("severity") or "")
    title = str(label.get("issue_title") or "").strip()
    summary = str(label.get("issue_summary") or "").strip()
    if not title or secret_scan(title) or re.search(r"https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b", title):
        title, summary = fallback_issue_fields(cat, sev)
    elif not summary or secret_scan(summary):
        _, summary = fallback_issue_fields(cat, sev)
    return title[:140], summary[:800]


def render_issue(finding, task, label, repo_meta, custom_title=None, custom_body=None):
    """渲染最终 issue。返回 {title, body, marker, blocked, warnings, public, repo}。

    custom_title/custom_body 用于人工编辑（仍会经过敏感检查）；auto 模式只用
    AI 生成的脱敏摘要 + 结构化标签。
    """
    fid = str(finding.get("finding_id") or finding.get("id") or "")
    marker = marker_for(fid)
    cat = label.get("category") or "other"
    cat_label = CATEGORY_LABELS.get(cat, cat)
    tags = label.get("sub_tags") or []
    sev = str(finding.get("severity") or "unknown")
    repo = repo_meta.get("repo") or repo_meta.get("full_name") or ""
    is_public = bool(repo_meta.get("public", True))
    warnings, blocked = [], []

    if not repo_meta.get("ok"):
        blocked.append(repo_meta.get("error") or "仓库不可用")
    if repo_meta.get("archived"):
        blocked.append("仓库已归档（archived），无法创建 issue")
    if repo_meta.get("has_issues") is False:
        blocked.append("仓库未启用 Issues")
    if repo_meta.get("ok") and not repo_meta.get("can_push"):
        warnings.append("当前 token 可能没有该仓库写权限（将以实际创建结果为准）")

    if custom_title is not None or custom_body is not None:
        title = str(custom_title if custom_title is not None else "").strip()[:160]
        body = str(custom_body if custom_body is not None else "")
        if not title:
            blocked.append("标题不能为空")
        if not body.strip():
            blocked.append("正文不能为空")
        if marker not in body:
            body = (body.rstrip() + "\n\n" + marker)
    elif is_public:
        ai_title, ai_summary = _safe_issue_text(label, finding)
        title = f"[ARTEX][{sev}][{cat_label}] {ai_title}"[:160]
        tag_text = ", ".join(f"{t}({SUBTAG_LABELS.get(t, t)})" for t in tags) or "-"
        body = (
            "## 问题摘要\n"
            f"{ai_summary}\n\n"
            "## 分类\n"
            f"- 一级分类: {cat_label} (`{cat}`)\n"
            f"- 严重度: {sev}\n"
            f"- 细标签: {tag_text}\n\n"
            "## 处理建议\n"
            "请结合内部 ARTEX 渗透报告定位相关代码逻辑并修复；"
            "本 issue 由 AI 归类自动生成，正文不包含目标地址与原始证据。\n\n"
            "---\n"
            f"ARTEX finding `#{fid}` · 由 YatTerra ARTEX AI 工作台生成\n"
            f"{marker}\n"
        )
    else:
        ai_title, ai_summary = _safe_issue_text(label, finding)
        title = f"[ARTEX][{sev}][{cat_label}] {ai_title}"[:160]
        tag_text = ", ".join(f"{t}({SUBTAG_LABELS.get(t, t)})" for t in tags) or "-"
        raw_bits = []
        vc = redaction.redact(finding.get("vulnclass") or "", 300)
        nm = redaction.redact(finding.get("name") or "", 300)
        sm = redaction.redact(finding.get("summary") or "", 800)
        if vc and not secret_scan(vc):
            raw_bits.append(f"- ARTEX 分类: {vc}")
        if nm and not secret_scan(nm):
            raw_bits.append(f"- ARTEX 标题: {nm}")
        raw_text = "\n".join(raw_bits)
        excerpt = ""
        if sm and not secret_scan(sm):
            excerpt = f"\n## ARTEX 摘要（已脱敏）\n{sm}\n"
        elif sm:
            warnings.append("ARTEX 摘要含疑似敏感内容，已省略")
        reason = str(label.get("reason") or "").strip()
        body = (
            "## 问题摘要\n"
            f"{ai_summary}\n\n"
            "## 分类\n"
            f"- 一级分类: {cat_label} (`{cat}`)\n"
            f"- 严重度: {sev}\n"
            f"- 细标签: {tag_text}\n"
            + (f"- AI 依据: {reason}\n" if reason and not secret_scan(reason) else "")
            + (raw_text + "\n" if raw_text else "")
            + excerpt +
            "\n## 处理建议\n"
            "请结合 ARTEX 渗透报告定位相关代码并修复。\n\n"
            "---\n"
            f"ARTEX finding `#{fid}` · 由 YatTerra ARTEX AI 工作台生成\n"
            f"{marker}\n"
        )

    # 最终敏感信息检查（公开/私有都查；命中则阻断，绝不能把密钥发到 GitHub）
    hits = secret_scan(title) + secret_scan(body)
    if hits:
        uniq = sorted(set(hits))
        blocked.append("标题/正文含疑似敏感信息: " + ", ".join(uniq))
    if is_public and re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", body):
        warnings.append("公开仓库 issue 正文含 IP 地址，请确认已脱敏")
    if is_public:
        warnings.append("目标仓库是公开仓库：正文仅包含 AI 摘要与分类，不含目标/证据/报告")
    return {"title": title, "body": body, "marker": marker, "blocked": blocked,
            "warnings": warnings, "public": is_public, "repo": repo,
            "repo_info": repo_meta}


# ── issue API ───────────────────────────────────────────────────────────────
def create_issue(repo, title, body, token=None):
    """创建 issue。返回 {ok,status,number,url,error,ambiguous,retry_after}。"""
    if not title or not body:
        return {"ok": False, "status": 0, "error": "标题/正文不能为空", "ambiguous": False}
    r = _api("POST", f"/repos/{repo}/issues",
             body={"title": title, "body": body}, allow_ambiguous=True)
    if r.get("ok"):
        d = r.get("data") or {}
        return {"ok": True, "status": r.get("status", 201),
                "number": d.get("number"), "url": d.get("html_url"),
                "ambiguous": False}
    return {"ok": False, "status": r.get("status", 0),
            "error": r.get("error") or "创建 issue 失败",
            "ambiguous": bool(r.get("ambiguous")),
            "retry_after": r.get("retry_after")}


def lookup_marker(repo, marker, timeout=_TIMEOUT):
    """按 body marker 搜索已有 issue，区分“查询失败”和“未找到”。

    返回 {ok, found, error?}；ok=False 时调用方应阻断发送（避免重复）。
    """
    if not marker:
        return {"ok": True, "found": None}
    m = re.search(r"yatterra-artex-finding:([A-Za-z0-9_-]+)", marker)
    needle = (f"yatterra-artex-finding:{m.group(1)}" if m else marker.strip())
    q = f'repo:{repo} "{needle}"'
    from urllib.parse import quote
    r = _api("GET", f"/search/issues?q={quote(q)}&per_page=10", timeout=timeout)
    if not r.get("ok"):
        return {"ok": False, "found": None, "error": r.get("error") or "搜索已有 issue 失败"}
    for it in (r.get("data") or {}).get("items") or []:
        if marker in (it.get("body") or ""):
            return {"ok": True, "found": {
                "number": it.get("number"), "url": it.get("html_url"),
                "state": it.get("state"), "repo": repo}}
    return {"ok": True, "found": None}


def find_issue_by_marker(repo, marker, timeout=_TIMEOUT):
    """按 body marker 搜索已有 issue（用于 timeout/unknown 对账）。"""
    r = lookup_marker(repo, marker, timeout=timeout)
    return r.get("found") if r.get("ok") else None


def get_issue_by_number(repo, number):
    r = _api("GET", f"/repos/{repo}/issues/{int(number)}")
    if not r.get("ok"):
        return None
    d = r.get("data") or {}
    return {"number": d.get("number"), "url": d.get("html_url"), "state": d.get("state")}
