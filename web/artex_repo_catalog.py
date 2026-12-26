#!/usr/bin/env python3
"""ARTEX finding 目标 → 服务/group/仓库候选目录（无 LLM 调用）。

数据来源（按优先级）：
  1. 静态 override（artex_repo_overrides.json）：手写域名/平台/主站/第三方/Gitee/无仓库
  2. yatterra 动态映射：proxy_mappings.json + groups.json + deploys.json
  3. group home 下有界 git remotes 扫描（去凭据）
  4. GitHub org SysuMirror 仓库列表（description/default_branch，6h 缓存）
  5. 平台自身仓库

不在这里调用 qwen；qwen 选择在 artex_repo_map.py。
"""
import hashlib
import json
import os
import re
import threading
import time
from urllib.parse import urlsplit

import artex_github
import artex_repos
import siteconf

OVERRIDES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "artex_repo_overrides.json")
CATALOG_TTL = int(os.environ.get("YATTERRA_ARTEX_REPO_CATALOG_TTL", "21600"))
ORG = "SysuMirror"

_cache_lock = threading.Lock()
_mem_catalog = {"ts": 0.0, "data": None}
_cluster_ip_cache = {"ts": 0.0, "map": {}}
_scan_cache = {"ts": 0.0, "by_group": {}}

_NOISE_REPOS = {
    "anthropics/claude-plugins-official", "openai/skills", "zkazure/dotfiles",
    "zkazure/emacs.d", "nvm-sh/nvm", "nvidia/dspine", "xindonhub/llm-study-lab",
    "paddlepaddle/paddleocr", "opendatalab/mineru", "sakjijdidji55/ssemarket-x",
    "taynantgt--vice-tay", "yangpuxu/ascendc-autogen-project",
}
_NOISE_SUBSTR = ("llm-study-lab", ".emacs.d", "dotfiles", "claude-plugins",
                 "nvm", "chinesehp", "basalt", "paddleocr", "mineru")


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_overrides(path=None):
    d = _read_json(path or OVERRIDES_FILE) or {}
    return {"hosts": d.get("hosts") or {}, "path_hints": d.get("path_hints") or {}}


def _domain():
    dom = str(getattr(siteconf, "DOMAIN", "") or "").lower()
    return dom if dom and dom != "example.com" else "ssemarket.cn"


def _norm_host(h):
    h = str(h or "").strip().lower().strip("[]")
    if h.startswith("www."):
        return h  # 保留 www.* 以精确匹配 override
    return h.rstrip(".")


# ── 目标提取 ────────────────────────────────────────────────────────────────
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_HOST_RE = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b", re.I)
_SVC_RE = re.compile(r"\b(group-[a-z0-9-]+)(?:-internal)?\b", re.I)
_REPO_PATH_RE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=[\s/)\]\"'?#]|$)", re.I)
_GITEE_PATH_RE = re.compile(r"gitee\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=[\s/)\]\"'?#]|$)", re.I)


def _parse_asset_label(label):
    """从 asset label 提取 host/path/port/repo_url/group/service。"""
    s = str(label or "").strip()
    out = []
    if not s:
        return out
    # 显式 repo mention
    for m in _REPO_PATH_RE.finditer(s):
        key = f"gh:{m.group(1).lower()}/{m.group(2).lower()}"
        out.append({"kind": "repo_url", "value": key, "source": "asset"})
    for m in _GITEE_PATH_RE.finditer(s):
        key = f"gitee:{m.group(1).lower()}/{m.group(2).lower()}"
        out.append({"kind": "repo_url", "value": key, "source": "asset"})
    # service / group 名
    for m in _SVC_RE.finditer(s):
        out.append({"kind": "group", "value": m.group(1).lower(),
                    "group": m.group(1).lower().removeprefix("group-"),
                    "source": "asset"})
    # URLs 优先
    urls = _URL_RE.findall(s)
    if urls:
        for u in urls:
            try:
                sp = urlsplit(u)
            except ValueError:
                continue
            host = _norm_host(sp.hostname or "")
            if not host:
                continue
            if host in ("github.com", "gitee.com") and len((sp.path or "").strip("/").split("/")) == 2:
                continue  # 作为 repo_url 处理，不算服务目标
            try:
                port = sp.port
            except ValueError:
                port = None
            path = (sp.path or "/").strip()
            out.append({"kind": "host", "host": host, "port": port,
                        "path": path, "value": host, "source": "asset"})
    else:
        # 裸 host[:port][/path]
        m = re.match(r"^([A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+)(?::(\d+))?(/[^\s]*)?$", s)
        if m:
            host = _norm_host(m.group(1))
            port = int(m.group(2)) if m.group(2) else None
            path = m.group(3) or "/"
            out.append({"kind": "host", "host": host, "port": port, "path": path,
                        "value": host, "source": "asset"})
    return out


def extract_targets(finding):
    """从 finding 的 assets / name / summary / task 文本提取目标（去重、限量）。"""
    if not finding:
        return []
    targets, seen = [], set()

    def add(t):
        key = (t.get("kind"), t.get("value") or t.get("host"),
               t.get("path"), t.get("port"), t.get("group"))
        if key in seen:
            return
        seen.add(key)
        targets.append(t)

    assets = finding.get("assets")
    if isinstance(assets, str):
        try:
            assets = json.loads(assets)
        except Exception:
            assets = []
    if isinstance(assets, list):
        for a in assets:
            label = a.get("label") if isinstance(a, dict) else str(a)
            for t in _parse_asset_label(label):
                add(t)
    # 文本字段（name/vulnclass/summary）：只做辅助，标 source=text
    # 任务描述常提测试工具/平台自身，不参与 host 提取（只用于 pod-scan 组提示）
    text_fields = [("name", finding.get("name")), ("vulnclass", finding.get("vulnclass")),
                   ("summary", finding.get("summary"))]
    for field, val in text_fields:
        s = str(val or "")
        if not s:
            continue
        for m in _REPO_PATH_RE.finditer(s):
            add({"kind": "repo_url", "value": f"gh:{m.group(1).lower()}/{m.group(2).lower()}",
                 "source": f"text:{field}"})
        for m in _GITEE_PATH_RE.finditer(s):
            add({"kind": "repo_url", "value": f"gitee:{m.group(1).lower()}/{m.group(2).lower()}",
                 "source": f"text:{field}"})
        for u in _URL_RE.findall(s):
            try:
                sp = urlsplit(u)
                host = _norm_host(sp.hostname or "")
            except ValueError:
                continue
            if host and host not in ("github.com", "gitee.com"):
                add({"kind": "host", "host": host, "port": None,
                     "path": sp.path or "/", "value": host, "source": f"text:{field}"})
        if not _URL_RE.findall(s):
            for m in _HOST_RE.finditer(s):
                h = _norm_host(m.group(0))
                if h.endswith("." + _domain()) or h in load_overrides()["hosts"]:
                    add({"kind": "host", "host": h, "port": None, "path": "/",
                         "value": h, "source": f"text:{field}"})
        for m in _SVC_RE.finditer(s):
            add({"kind": "group", "value": m.group(1).lower(),
                 "group": m.group(1).lower().removeprefix("group-"), "source": f"text:{field}"})
    # task name 里的 pod-scan:<group> / 已知 group 名
    task_name = str(finding.get("task_name") or "")
    if task_name.startswith("pod-scan:"):
        g = task_name.split(":", 1)[1].strip().lower()
        if g:
            add({"kind": "group", "value": g, "group": g, "source": "task"})
    # path hints（/iwiki-api 等）
    hints = load_overrides()["path_hints"]
    all_paths = {t.get("path") for t in targets if t.get("path")}
    for p in list(all_paths) + [str(finding.get("summary") or "")]:
        for prefix, svc in hints.items():
            if p and prefix in p:
                add({"kind": "path_hint", "value": prefix, "service": svc,
                     "path": prefix, "source": "path_hint"})
    return targets[:30]


# ── 动态映射来源 ────────────────────────────────────────────────────────────
def _load_groups():
    return ((_read_json(siteconf.path("groups.json")) or {}).get("groups") or {})


def _load_proxy_mappings():
    d = _read_json(siteconf.path("proxy_mappings.json"))
    return d if isinstance(d, list) else []


def _load_deploys():
    return ((_read_json(siteconf.path("deploys.json")) or {}).get("deploys") or {})


def _group_for_port(port, groups):
    if port is None:
        return ""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return ""
    for name, g in (groups or {}).items():
        cand = set()
        for k in ("web_public", "web_nodeport", "ssh_public", "ssh_nodeport"):
            if g.get(k) is not None:
                try:
                    cand.add(int(g[k]))
                except (TypeError, ValueError):
                    pass
        if g.get("web_public"):
            try:
                cand.add(int(g["web_public"]) - 10000)
            except (TypeError, ValueError):
                pass
        if g.get("ssh_public"):
            try:
                cand.add(int(g["ssh_public"]) - 10000)
            except (TypeError, ValueError):
                pass
        if p in cand:
            return name
    return ""


def _cluster_ip_to_group(ip):
    now = time.time()
    if now - _cluster_ip_cache["ts"] > 300:
        try:
            import groups as groups_mod
            m = groups_mod.service_cluster_ips() or {}
            _cluster_ip_cache.update(ts=now, map={v: k for k, v in m.items() if v})
        except Exception:
            _cluster_ip_cache.update(ts=now, map={})
    return _cluster_ip_cache["map"].get(str(ip), "")


def _scan_group_remotes():
    """有界扫描 /mnt/sdb/groups/<group>/home 下 .git/config；返回 {group: set(urls)}。"""
    now = time.time()
    if now - _scan_cache["ts"] < 3600 and _scan_cache["by_group"]:
        return _scan_cache["by_group"]
    root = str(getattr(siteconf, "GROUP_DATA_ROOT", "") or "")
    by_group = {}
    if not root or not os.path.isdir(root):
        return by_group
    skip = {"node_modules", ".cache", ".local", ".claude", ".vscode-server",
            ".cursor-server", ".trae", ".npm", ".yarn", ".nvm", ".pnpm-store",
            "__pycache__", "venv", ".venv", ".emacs.d", ".codex", ".gemini",
            ".opencode", ".cursor", ".trae-cn", ".trae-aicc"}
    base_depth = root.rstrip(os.sep).count(os.sep)
    configs = 0
    for dirpath, dirnames, _ in os.walk(root, followlinks=False):
        rel = os.path.relpath(dirpath, root)
        parts = [] if rel == "." else rel.split(os.sep)
        depth = len(parts)
        if depth >= 7:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in skip
                       and not os.path.islink(os.path.join(dirpath, d))]
        if ".git" in dirnames:
            group = parts[0] if parts else ""
            cfg = os.path.join(dirpath, ".git", "config")
            if group and os.path.isfile(cfg):
                for u in artex_repos._git_config_urls(cfg):
                    by_group.setdefault(group, set()).add(u)
                configs += 1
                if configs >= 500:
                    _scan_cache.update(ts=now, by_group=by_group)
                    return by_group
            dirnames.remove(".git")
    _scan_cache.update(ts=now, by_group=by_group)
    return by_group


def _parse_remote_entry(url, source, group=""):
    p = artex_repos.parse_remote(url)
    if not p or not p.get("host"):
        return None
    host = p["host"]
    if host in ("gh-proxy.com",):
        return None
    repo_path = p.get("repo") if host == "github.com" else ""
    if not repo_path:
        path = str(p.get("path") or "").strip("/")
        parts = path.split("/")
        if len(parts) == 2:
            repo_path = f"{parts[0]}/{parts[1]}"
    if not repo_path or ":" in repo_path or "@" in repo_path:
        return None
    if host == "github.com" and p.get("repo"):
        repo_path = p["repo"]
    key = artex_github.make_repo_key(host, repo_path)
    if not key:
        return None
    low = key.lower()
    if key in _NOISE_REPOS or any(s in low for s in _NOISE_SUBSTR):
        return None
    return {"repo_key": key, "host": host, "repo": repo_path.lower(),
            "url": f"https://{host}/{repo_path.lower()}",
            "source": source, "group": group}


def _merge_entry(entries, item, desc="", role="", sources=(), groups=()):
    key = item["repo_key"]
    e = entries.get(key)
    if e is None:
        e = {"repo_key": key, "host": item.get("host") or "",
             "repo": item.get("repo") or "", "url": item.get("url") or "",
             "description": desc or "", "default_branch": "",
             "roles": set(), "groups": set(), "sources": set(),
             "archived": False, "private": None}
        entries[key] = e
    if desc and not e.get("description"):
        e["description"] = desc
    for r in ([role] if role else []):
        if r:
            e["roles"].add(r)
    e["sources"].update(sources or [item.get("source") or ""])
    if item.get("group"):
        e["groups"].add(item["group"])
    if groups:
        e["groups"].update([g for g in groups if g])


def _finalize_catalog(entries, overrides):
    out = []
    for key in sorted(entries):
        e = entries[key]
        out.append({
            "repo_key": e["repo_key"], "host": e["host"], "repo": e["repo"],
            "url": e["url"], "description": e.get("description") or "",
            "default_branch": e.get("default_branch") or "",
            "roles": sorted(e.get("roles") or []),
            "groups": sorted(e.get("groups") or []),
            "sources": sorted(x for x in (e.get("sources") or []) if x),
            "archived": bool(e.get("archived")),
            "private": e.get("private"),
        })
    canonical = {"entries": out, "hosts": overrides.get("hosts") or {},
                 "path_hints": overrides.get("path_hints") or {}}
    ver = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()[:16]
    return {"version": ver, "entries": out,
            "hosts": overrides.get("hosts") or {},
            "path_hints": overrides.get("path_hints") or {}}


def _fetch_org_repos():
    """GitHub org 仓库（description/default_branch）；失败返回 []。"""
    r = artex_github._api("GET", f"/orgs/{ORG}/repos?per_page=100&type=all", timeout=15)
    if not r.get("ok") or not isinstance(r.get("data"), list):
        return []
    out = []
    for d in r["data"]:
        full = str(d.get("full_name") or "")
        if "/" not in full:
            continue
        key = artex_github.make_repo_key("github.com", full)
        if not key:
            continue
        out.append({"repo_key": key, "host": "github.com", "repo": full.lower(),
                    "url": d.get("html_url") or f"https://github.com/{full.lower()}",
                    "description": str(d.get("description") or d.get("description") or ""),
                    "default_branch": str(d.get("default_branch") or ""),
                    "archived": bool(d.get("archived")),
                    "private": bool(d.get("private"))})
    return out


def build_catalog(fetch_github=True):
    imports = ["artex_ai_store"]
    import artex_ai_store as store  # 延迟避免循环
    overrides = load_overrides()
    entries = {}

    # 1) 静态 override
    for host, rec in (overrides.get("hosts") or {}).items():
        for rr in rec.get("repos") or []:
            key = artex_github.make_repo_key(rr.get("host") or "github.com",
                                             rr.get("repo") or "")
            if not key:
                continue
            item = {"repo_key": key,
                    "host": ("github.com" if key.startswith("gh:") else
                             "gitee.com" if key.startswith("gitee:") else ""),
                    "repo": key.split(":", 1)[1],
                    "url": f"https://{'github.com' if key.startswith('gh:') else 'gitee.com'}/{key.split(':', 1)[1]}",
                    "source": "static_override", "group": rec.get("group") or ""}
            _merge_entry(entries, item, desc=rr.get("description") or "", role=rr.get("role") or "",
                         sources=["static_override"])

    # 2) deploys.json
    for group, val in _load_deploys().items():
        stack = [val]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                repo = x.get("repo")
                if repo:
                    item = _parse_remote_entry(repo, "deploy", group)
                    if item:
                        _merge_entry(entries, item, role="service", sources=["deploy"])
            elif isinstance(x, list):
                stack.extend(x)

    # 3) group home git remotes（只收 SysuMirror 的 GitHub 与可用 Gitee，过滤 noise）
    for group, urls in _scan_group_remotes().items():
        for u in urls:
            item = _parse_remote_entry(u, "local_git", group)
            if not item:
                continue
            if item["host"] == "github.com" and not item["repo_key"].startswith("gh:sysumirror/"):
                continue
            _merge_entry(entries, item, role="service", sources=["local_git"])

    # 4) 平台自身
    plat = artex_repos._platform_repo()
    if plat:
        key = artex_github.make_repo_key("github.com", plat)
        _merge_entry(entries, {"repo_key": key, "host": "github.com", "repo": plat,
                               "url": f"https://github.com/{plat}", "source": "platform"},
                     desc="", role="platform", sources=["platform"])

    # 5) GitHub org（失败回退旧缓存描述）
    org_items = _fetch_org_repos() if fetch_github else []
    for oi in org_items:
        _merge_entry(entries, {"repo_key": oi["repo_key"], "host": "github.com",
                               "repo": oi["repo"], "url": oi["url"], "source": "github_org"},
                     desc=oi.get("description") or "", sources=["github_org"])
        e = entries.get(oi["repo_key"])
        if e:
            e["default_branch"] = oi.get("default_branch") or e.get("default_branch") or ""
            e["archived"] = bool(oi.get("archived"))
            e["private"] = oi.get("private")
    prev = store.get_repo_catalog()
    if fetch_github and not org_items and prev and isinstance(prev.get("data"), dict):
        for pe in prev["data"].get("entries") or []:
            if "github_org" in (pe.get("sources") or []):
                e = entries.get(pe["repo_key"])
                if e:
                    if pe.get("description") and not e.get("description"):
                        e["description"] = pe["description"]
                    if pe.get("default_branch") and not e.get("default_branch"):
                        e["default_branch"] = pe["default_branch"]
    return _finalize_catalog(entries, overrides)


def load_catalog(force=False, fetch_github=True):
    """返回 {version, entries, hosts, path_hints, stale?}；内存/DB 缓存。"""
    import artex_ai_store as store
    now = time.time()
    with _cache_lock:
        if not force and _mem_catalog["data"] and now - _mem_catalog["ts"] < CATALOG_TTL:
            return _mem_catalog["data"]
    if not force:
        row = store.get_repo_catalog()
        if row and now - float(row.get("built_at") or 0) < CATALOG_TTL and isinstance(row.get("data"), dict):
            data = row["data"]
            data["version"] = row["version"]
            with _cache_lock:
                _mem_catalog.update(ts=float(row.get("built_at") or now), data=data)
            return data
    data = build_catalog(fetch_github=fetch_github)
    try:
        store.save_repo_catalog(data["version"], data, built_at=now)
    except Exception:
        pass
    with _cache_lock:
        _mem_catalog.update(ts=now, data=data)
    return data


# ── 目标解析 / 候选卡片 ─────────────────────────────────────────────────────
def _entry_card(entry, source="catalog", role=""):
    return {
        "repo_key": entry["repo_key"], "host": entry.get("host") or "",
        "repo": entry.get("repo") or "", "url": entry.get("url") or "",
        "description": entry.get("description") or "",
        "roles": entry.get("roles") or ([role] if role else []),
        "groups": entry.get("groups") or [],
        "source": source,
    }


def _entries_for_group(catalog, group):
    return [e for e in catalog.get("entries") or [] if group and group in (e.get("groups") or [])]


def _override_repo_cards(rec):
    out = []
    for rr in (rec or {}).get("repos") or []:
        key = artex_github.make_repo_key(rr.get("host") or "github.com",
                                         rr.get("repo") or "")
        if not key:
            continue
        out.append({
            "repo_key": key,
            "host": ("github.com" if key.startswith("gh:") else
                     "gitee.com" if key.startswith("gitee:") else ""),
            "repo": key.split(":", 1)[1],
            "url": f"https://{'github.com' if key.startswith('gh:') else 'gitee.com'}/{key.split(':', 1)[1]}",
            "description": rr.get("description") or "",
            "roles": [rr.get("role") or "service"],
            "groups": [rec.get("group")] if rec.get("group") else [],
            "source": "host_override",
        })
    return out


def resolve_targets(targets, catalog):
    """输入 extract_targets 结果，解析出服务/group/候选仓库与原因说明。"""
    catalog = catalog or {}
    overrides = {"hosts": catalog.get("hosts") or load_overrides()["hosts"],
                 "path_hints": catalog.get("path_hints") or load_overrides()["path_hints"]}
    hosts_map = overrides["hosts"]
    groups = _load_groups()
    mappings = _load_proxy_mappings()
    domain = _domain()
    resolved = {"services": [], "groups": [], "cards": [], "notes": [],
                "no_repo_reason": "", "explicit_repos": []}
    seen_keys = set()

    def add_card(card, source=None):
        key = card.get("repo_key")
        if not key or key in seen_keys:
            return
        seen_keys.add(key)
        if source:
            card = {**card, "source": source}
        resolved["cards"].append(card)

    def add_group(group, source):
        g = str(group or "").strip().lower()
        if not g:
            return
        if g not in resolved["groups"]:
            resolved["groups"].append(g)
        for e in _entries_for_group(catalog, g):
            add_card(_entry_card(e, source=source), source)

    def add_host(host, t):
        host = _norm_host(host)
        rec = hosts_map.get(host)
        if not rec and host.startswith("www."):
            rec = hosts_map.get(host[4:])
        if rec:
            svc = rec.get("service") or ""
            if svc and svc not in resolved["services"]:
                resolved["services"].append(svc)
            if rec.get("group"):
                add_group(rec["group"], "host_override")
            for c in _override_repo_cards(rec):
                add_card(c, "host_override")
            if rec.get("note"):
                resolved["notes"].append(rec["note"])
            if rec.get("local_only"):
                resolved["no_repo_reason"] = rec.get("no_repo_reason") or "本地服务，无公开仓库"
            return rec
        # 动态：proxy_mappings / group 名
        label = host[:-len("." + domain)] if host.endswith("." + domain) else host
        if host == domain:
            label = ""
        group = ""
        for m in mappings:
            if not m.get("enabled", True):
                continue
            sub = str(m.get("subdomain") or "").lower()
            if sub and (sub == host or sub == label or f"{sub}.{domain}" == host):
                group = str(m.get("pod") or sub).lower()
                break
        if not group and label in groups:
            group = label
        if not group and label and label in hosts_map:
            return add_host(f"{label}.{domain}", t)
        if group:
            add_group(group, "proxy_mapping")
            # 若 group 有 deploy repo 但 catalog 未命中（e.g. 静态过滤），尝试 group deploy
            return None
        return None

    for t in targets or []:
        kind = t.get("kind")
        if kind == "repo_url":
            key = t.get("value") or ""
            resolved["explicit_repos"].append(key)
            for e in catalog.get("entries") or []:
                if e["repo_key"] == key:
                    add_card(_entry_card(e, source="explicit_repo"), "explicit_repo")
            continue
        if kind == "path_hint":
            svc = t.get("service") or ""
            # 找到静态 override 中 service 匹配的 host
            for host, rec in hosts_map.items():
                if rec.get("service") == svc:
                    add_host(host, t)
                    break
            if svc == "ssemarket-admin":
                for host in ("admin.ssemarket.cn",):
                    add_host(host, t)
            continue
        if kind == "group":
            add_group(t.get("group") or t.get("value"), "finding_group")
            continue
        if kind == "host":
            host = _norm_host(t.get("host") or t.get("value"))
            port = t.get("port")
            path = t.get("path") or "/"
            if not host:
                continue
            # IP / 端口
            if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host):
                g = ""
                if port:
                    g = _group_for_port(port, groups)
                if not g and host.startswith("10.43."):
                    g = _cluster_ip_to_group(host)
                if g:
                    add_group(g, "ip_port")
                else:
                    resolved["notes"].append(f"目标 {host}:{port} 未匹配到已知 group")
                continue
            rec = add_host(host, t)
            # path 提示（/iwiki-api 等）补充
            for prefix, svc in (overrides.get("path_hints") or {}).items():
                if prefix in path:
                    for h2, r2 in hosts_map.items():
                        if r2.get("service") == svc:
                            add_host(h2, t)
                    if svc == "ssemarket-admin":
                        add_host("admin.ssemarket.cn", t)
    # 对显式 repo mention 但不在 catalog 的，也作为卡片
    for key in resolved["explicit_repos"]:
        host, repo, url = artex_github.parse_repo_key(key)
        if host in ("github.com", "gitee.com") and repo:
            add_card({"repo_key": key, "host": host, "repo": repo, "url": url,
                      "description": "", "roles": [], "groups": [],
                      "source": "explicit_repo"}, "explicit_repo")
    # local_only / 无仓库原因整理
    if not resolved["cards"] and not resolved["no_repo_reason"]:
        for t in targets or []:
            if t.get("kind") == "host":
                rec = hosts_map.get(_norm_host(t.get("host") or t.get("value")))
                if rec and rec.get("local_only"):
                    resolved["no_repo_reason"] = rec.get("no_repo_reason") or ""
                    break
    return resolved


def _text_match_cards(finding, catalog, limit=5):
    """弱文本匹配：finding 文本里以完整词出现的仓库 basename（不看任务描述/域名关键词）。"""
    text = " ".join(str(finding.get(k) or "") for k in ("name", "vulnclass", "summary")).lower()
    if not text:
        return []
    scored = []
    for e in catalog.get("entries") or []:
        base = (e.get("repo") or "").split("/")[-1].lower()
        if len(base) < 3:
            continue
        # 完整词匹配（避免 ssemarket 命中 ssemarket-server，也避免域名里的子串误命中）
        if re.search(r"(?<![a-z0-9_-])" + re.escape(base) + r"(?![a-z0-9_-])", text):
            scored.append((len(base), e))
    scored.sort(key=lambda x: (-x[0], x[1]["repo_key"]))
    return [_entry_card(e, source="text_match") for _, e in scored[:limit]]


def candidates_for_finding(finding, catalog=None):
    """返回 {targets, candidates, notes, no_repo_reason, catalog_entries}。"""
    catalog = catalog or load_catalog()
    targets = extract_targets(finding)
    resolved = resolve_targets(targets, catalog)
    cards, seen = [], set()
    for c in resolved["cards"]:
        if c["repo_key"] not in seen:
            seen.add(c["repo_key"])
            cards.append(c)
    for c in _text_match_cards(finding, catalog):
        if c["repo_key"] not in seen and len(cards) < 12:
            seen.add(c["repo_key"])
            cards.append(c)
    # 附加显式 repo mention 的卡片（即使不在 catalog）
    for key in resolved.get("explicit_repos") or []:
        if key in seen:
            continue
        host, repo, url = artex_github.parse_repo_key(key)
        if host in ("github.com", "gitee.com") and repo:
            seen.add(key)
            cards.append({"repo_key": key, "host": host, "repo": repo, "url": url,
                          "description": "", "roles": [], "groups": [],
                          "source": "explicit_repo"})
    return {
        "targets": targets,
        "candidates": cards[:12],
        "notes": resolved.get("notes") or [],
        "no_repo_reason": resolved.get("no_repo_reason") or "",
        "services": resolved.get("services") or [],
        "groups": resolved.get("groups") or [],
        "catalog_entries": catalog.get("entries") or [],
        "catalog_version": catalog.get("version") or "",
    }
