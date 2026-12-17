#!/usr/bin/env python3
"""ARTEX 任务 → GitHub 仓库自动推导。

优先级：显式设置（由调用方处理）> 任务文本里的 GitHub URL > 任务对应的
yatterra group 的 deploys.json / git remotes > 平台自身 git remote > 仓库
basename 唯一匹配。歧义时不自动选中（返回候选供 UI 选择）。只读本地状态与
git 元数据，不访问网络；不记录 remote URL 里的凭据。
"""
import json
import os
import re
from urllib.parse import urlsplit

import siteconf

_GH_URL_RE = re.compile(
    r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=[\s/)\]\"'?#]|$)", re.I)
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def parse_remote(url):
    """解析 git remote / URL → {host, repo(owner/repo or path), path}；无效返回 None。"""
    if not url:
        return None
    raw = str(url).strip()
    if not raw:
        return None
    host, path = "", ""
    if "://" in raw:
        try:
            u = urlsplit(raw)
        except ValueError:
            return None
        host = (u.hostname or "").lower()
        path = (u.path or "").lstrip("/")
    elif re.match(r"^[^/]+@[^/:]+:", raw) or re.match(r"^[^/:]+:[^/]", raw):
        # scp-like: git@github.com:owner/repo.git
        m = re.match(r"^(?:[^@/]+@)?([^/:]+):(.+)$", raw)
        if not m:
            return None
        host = m.group(1).lower()
        path = m.group(2).lstrip("/")
    else:
        return None
    if host == "www.github.com":
        host = "github.com"
    path = re.sub(r"\.git$", "", path).strip("/")
    if host == "github.com":
        parts = path.split("/")
        if len(parts) != 2 or not all(parts):
            return {"host": host, "repo": "", "path": path}
        owner, name = parts[0], parts[1]
        if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", name):
            return {"host": host, "repo": "", "path": path}
        return {"host": host, "repo": f"{owner}/{name}".lower(), "path": path}
    return {"host": host, "repo": "", "path": path}


def normalize_github_repo(value):
    """把 owner/repo 或 github URL 归一化为小写 owner/repo；非 GitHub 返回 None。"""
    if not value:
        return None
    s = str(value).strip()
    if _OWNER_REPO_RE.match(s):
        owner, name = s.split("/", 1)
        if owner.lower() in ("github.com", "www.github.com"):
            return None
        return f"{owner}/{name}".lower()
    p = parse_remote(s)
    if p and p.get("host") == "github.com" and p.get("repo"):
        return p["repo"]
    return None


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _git_config_urls(path):
    """从 .git/config 文本提取所有 remote url（不解析凭据、不执行 git）。"""
    urls = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return urls
    in_remote = False
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            in_remote = s.lower().startswith('[remote "')
            continue
        if in_remote and "=" in s:
            k, v = s.split("=", 1)
            if k.strip().lower() == "url":
                urls.append(v.strip())
    return urls


def find_git_remotes(root, max_depth=4, max_configs=80):
    """限深扫描 root 下的 .git/config（跳过符号链接与常见大目录）。"""
    urls = []
    if not root or not os.path.isdir(root):
        return urls
    base_depth = root.rstrip(os.sep).count(os.sep)
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        # 不跟随符号链接，跳过体积大/无关目录
        dirnames[:] = [d for d in dirnames
                       if not os.path.islink(os.path.join(dirpath, d))
                       and d not in ("node_modules", ".cache", ".local", "__pycache__",
                                     "venv", ".venv", ".nvm", ".pnpm-store",
                                     ".claude", ".vscode-server", ".cursor-server",
                                     ".trae", ".npm", ".yarn")]
        if ".git" in dirnames:
            cfg = os.path.join(dirpath, ".git", "config")
            if os.path.isfile(cfg):
                urls.extend(_git_config_urls(cfg))
                seen += 1
                if seen >= max_configs:
                    break
            dirnames.remove(".git")
    return urls


def _platform_repo():
    root = getattr(siteconf, "ROOT", "")
    if not root:
        return None
    for u in _git_config_urls(os.path.join(root, ".git", "config")):
        p = parse_remote(u)
        if p and p.get("host") == "github.com" and p.get("repo"):
            return p["repo"]
    return None


def _deploys_for_group(deploys, group):
    if not isinstance(deploys, dict):
        return []
    v = deploys.get(group)
    out = []

    def _walk(x):
        if isinstance(x, dict):
            if x.get("repo"):
                out.append(str(x.get("repo")))
        elif isinstance(x, list):
            for it in x:
                _walk(it)

    _walk(v)
    return out


def _all_github_deploy_repos(deploys):
    out = set()
    if not isinstance(deploys, dict):
        return out
    for v in deploys.values():
        stack = [v]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                if x.get("repo"):
                    p = parse_remote(x.get("repo"))
                    if p and p.get("host") == "github.com" and p.get("repo"):
                        out.add(p["repo"])
            elif isinstance(x, list):
                stack.extend(x)
    return out


def _candidate_from_remote(url, source):
    p = parse_remote(url)
    if not p:
        return None
    if p["host"] == "github.com" and p.get("repo"):
        return {"repo": p["repo"], "host": "github.com", "source": source}
    if p.get("host") and p["host"] != "github.com":
        return {"repo": "", "host": p["host"], "path": p.get("path") or "",
                "source": source, "note": f"候选仓库在 {p['host']}，不支持自动发 GitHub issue"}
    return None


def candidates_for_task(task, group_root=None, deploys_path=None, groups_path=None):
    """返回 {repo, evidence, candidates, notes}（repo 为 None 表示无唯一确定结果）。"""
    task = task or {}
    name = str(task.get("name") or "")
    desc = str(task.get("description") or "")
    goal = str(task.get("goal") or "")
    text = "\n".join([name, desc, goal])
    evidence, notes, candidates = [], [], []

    def add(cand, strong_source=None):
        if not cand:
            return
        if not cand.get("repo"):
            note = cand.get("note") or f"非 GitHub 候选: {cand.get('host')}"
            if note not in notes:
                notes.append(note)
            return
        if not any(c.get("repo") == cand["repo"] for c in candidates):
            candidates.append(cand)

    # 1) task 文本里的 GitHub URL
    url_repos = []
    for m in _GH_URL_RE.finditer(text):
        r = f"{m.group(1)}/{m.group(2)}".lower().rstrip(".")
        if r not in url_repos:
            url_repos.append(r)
    for r in url_repos:
        evidence.append({"source": "task_text", "repo": r})
        add({"repo": r, "host": "github.com", "source": "task_text"})
    if len(url_repos) == 1:
        return {"repo": url_repos[0], "evidence": evidence,
                "candidates": candidates, "notes": notes}

    # 2) 任务对应 group 的 deploy 记录 / git remotes
    groups_state = (_read_json(groups_path or siteconf.path("groups.json")) or {}).get("groups", {})
    deploys = (_read_json(deploys_path or siteconf.path("deploys.json")) or {}).get("deploys", {})
    group_names = []
    if name.startswith("pod-scan:"):
        group_names.append(name.split(":", 1)[1].strip())
    if name in groups_state:
        group_names.append(name)
    for m in re.finditer(r"pod-scan:([A-Za-z0-9_.-]+)", desc):
        group_names.append(m.group(1))
    for m in re.finditer(r"\bPod\s+([A-Za-z0-9_.-]+)", desc):
        group_names.append(m.group(1))
    group_names = list(dict.fromkeys(g for g in group_names if g))

    for g in group_names:
        for repo_url in _deploys_for_group(deploys, g):
            c = _candidate_from_remote(repo_url, f"deploy:{g}")
            if c and c.get("repo"):
                evidence.append({"source": f"deploy:{g}", "repo": c["repo"]})
            add(c)
        ghome = group_root or os.path.join(getattr(siteconf, "GROUP_DATA_ROOT", ""), g, "home")
        if ghome and os.path.isdir(ghome):
            for u in find_git_remotes(ghome):
                c = _candidate_from_remote(u, f"git:{g}")
                if c and c.get("repo"):
                    evidence.append({"source": f"git:{g}", "repo": c["repo"]})
                add(c)
        gh_repos = [c for c in candidates if c.get("source") in (f"deploy:{g}", f"git:{g}")]
        if len(gh_repos) == 1:
            return {"repo": gh_repos[0]["repo"], "evidence": evidence,
                    "candidates": candidates, "notes": notes}

    # 3) 平台自身仓库（任务名/目标指向 yatterra 平台；仅凭名字/目标主机判断，
    #    避免描述里顺带提到 yatterra 就被误映射）
    plat = _platform_repo()
    name_l = name.strip().lower()
    looks_platform = (
        name_l == "yatterra" or name_l.startswith("yatterra")
        or "cloud.ssemarket.cn" in text.lower())
    if looks_platform and plat:
        evidence.append({"source": "platform_git", "repo": plat})
        add({"repo": plat, "host": "github.com", "source": "platform_git"})
        return {"repo": plat, "evidence": evidence, "candidates": candidates, "notes": notes}

    # 4) 仓库 basename 唯一匹配（仅看任务名，避免描述/goal 里顺带提到的项目名误匹配）
    tokens = {t.lower() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,}", name)}
    known = set(_all_github_deploy_repos(deploys))
    if plat:
        known.add(plat)
    for repo in sorted(known):
        base = repo.split("/", 1)[1]
        if base.lower() in tokens:
            evidence.append({"source": "basename", "repo": repo})
            add({"repo": repo, "host": "github.com", "source": "basename"})
    gh = [c for c in candidates if c.get("repo")]
    if len({c["repo"] for c in gh}) == 1:
        return {"repo": gh[0]["repo"], "evidence": evidence,
                "candidates": candidates, "notes": notes}
    return {"repo": None, "evidence": evidence, "candidates": candidates, "notes": notes}


def resolve_task_repo(task, override=None):
    """结合任务当前快照 + 持久化覆盖，返回生效仓库映射。

    返回 {repo, mode, evidence, candidates, notes}；无可用 GitHub 仓库时 repo 为空串。
    """
    override = override or {}
    mode = override.get("mode") or "auto"
    if mode == "none":
        return {"repo": "", "mode": "none",
                "evidence": override.get("evidence") or [],
                "candidates": override.get("candidates") or [], "notes": []}
    if mode == "set":
        repo = normalize_github_repo(override.get("repo") or "")
        return {"repo": repo or "", "mode": "set",
                "evidence": override.get("evidence") or [{"source": "manual", "repo": repo}],
                "candidates": override.get("candidates") or [],
                "notes": [] if repo else ["手工映射为空或不是合法 GitHub 仓库"]}
    res = candidates_for_task(task)
    return {"repo": res.get("repo") or "", "mode": "auto",
            "evidence": res.get("evidence") or [],
            "candidates": res.get("candidates") or [],
            "notes": res.get("notes") or []}
