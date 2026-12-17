#!/usr/bin/python3
"""Generalized internal DNS/relay nginx sync (formerly /opt/ssemarket-internal/gen.py).

Derives an ``internal subdomain -> local k8s NodePort`` mapping from:
  1. relay sdpy subdomain config      (subdomain -> 23xxx)
  2. relay host nginx https config    (23xxx -> 13xxx)
  3. local frpc.toml proxies          (13xxx -> 32xxx)
  4. k8s NodePort service set         (32xxx must exist)

then renders the internal TLS gateway nginx config and (optionally) the
CoreDNS override ConfigMap.

Safety:
  * default mode is dry-run/--check: prints unified diffs, writes nothing;
  * --apply acquires a flock, backs up existing files/ConfigMap, writes
    atomically, validates with nginx -t, reloads, and rolls back on failure;
  * every host/IP/domain/key/path/port comes from the JSON config or env;
  * frpc admin binding is validated to loopback (see --render-frpc).

Usage:
  relay_dns_sync.py --config CFG [--check|--apply] [--json]
  relay_dns_sync.py --config CFG --render-frpc
"""
import argparse
import difflib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_REL = "deploy/interconnect/config.json"
PLACEHOLDER_RE = re.compile(r"@[A-Z][A-Z0-9_]*@")
SERVER_BEGIN = "#@@SERVER_TEMPLATE_BEGIN@@"
SERVER_END = "#@@SERVER_TEMPLATE_END@@"


def run_cmd(cmd, input_text=None, check=True, env=None, cwd=None):
    proc = subprocess.run(list(cmd), input=input_text, text=True,
                          capture_output=True, env=env, cwd=cwd)
    if check and proc.returncode != 0:
        raise RuntimeError(
            "command failed (%d): %s\n%s\n%s" % (
                proc.returncode, " ".join(str(c) for c in cmd),
                proc.stdout.strip()[:500], proc.stderr.strip()[:500]))
    return proc


def resolve_config_path(explicit=None):
    if explicit:
        return Path(explicit)
    env = os.environ.get("YATTERRA_INTERCONNECT_CONFIG")
    if env:
        return Path(env)
    return REPO_ROOT / DEFAULT_CONFIG_REL


def load_config(path):
    p = Path(path)
    if not p.is_file():
        raise RuntimeError("missing interconnect config: %s "
                           "(copy deploy/interconnect/config.example.json "
                           "to a gitignored config and edit values)" % p)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("invalid interconnect config %s: %s" % (p, exc))
    if not isinstance(cfg, dict):
        raise RuntimeError("interconnect config must be a JSON object")
    cfg["_path"] = str(p)
    return cfg


def resolve_asset(path_value, config_path, repo):
    if not path_value:
        raise RuntimeError("missing template path in config")
    p = Path(path_value)
    if p.is_absolute():
        return p
    candidates = [Path(repo) / p, Path(config_path).resolve().parent / p]
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


# ---------------------------------------------------------------------------
# Parsers (pure functions, easy to unit test)
# ---------------------------------------------------------------------------
def parse_subdomains(conf, suffix, proxy_pattern=None):
    """Parse sdpy host config blocks: subdomain -> public port (23xxx)."""
    if not suffix:
        raise RuntimeError("site.suffix is required")
    pattern = re.compile(
        proxy_pattern or r"proxy_pass\s+https://host\.docker\.internal:(\d+)")
    suffix_l = "." + suffix.lower().lstrip(".")
    out = {}
    for block in conf.split("# module=")[1:]:
        header = "\n".join(block.splitlines()[:3])
        if "kind=subdomain" not in header:
            continue
        names = []
        for m in re.finditer(r"server_name\s+([^;]+);", block):
            for token in m.group(1).split():
                token = token.lower().strip()
                if token.endswith(suffix_l) or token == suffix.lower():
                    names.append(token)
        ports = pattern.findall(block)
        if not names or not ports:
            continue
        port = int(ports[0])
        for name in names:
            out[name] = port
    return out


def parse_host_nginx(conf, upstream_pattern=None):
    """Parse relay host nginx: listen 23xxx ssl -> proxy_pass 127.0.0.1:13xxx."""
    pattern = re.compile(
        upstream_pattern or r"proxy_pass\s+http://127\.0\.0\.1:(\d+)")
    out = {}
    for block in conf.split("server {")[1:]:
        listen = re.search(r"listen\s+(\d+)\s+ssl", block)
        if not listen:
            continue
        pass_m = pattern.search(block)
        if pass_m:
            out[int(listen.group(1))] = int(pass_m.group(1))
    return out


def _uncommented_lines(text):
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        yield line.split("#", 1)[0]


def parse_frpc(toml_text):
    """Parse active [[proxies]] blocks: remotePort -> localPort."""
    out = {}
    for block in toml_text.split("[[proxies]]")[1:]:
        remote = local = None
        for line in _uncommented_lines(block):
            m = re.match(r"\s*remotePort\s*=\s*(\d+)\s*$", line)
            if m:
                remote = int(m.group(1))
            m = re.match(r"\s*localPort\s*=\s*(\d+)\s*$", line)
            if m:
                local = int(m.group(1))
        if remote is not None and local is not None:
            out[remote] = local
    return out


def parse_nodeports_json(text):
    data = json.loads(text)
    ports = set()
    for item in data.get("items", []) or []:
        for port in (item.get("spec") or {}).get("ports") or []:
            np = port.get("nodePort")
            if isinstance(np, int) and np > 0:
                ports.add(np)
    return ports


def build_mapping(subdomains, hostmap, frpcmap, nodeports, extra=None):
    mapping = {}
    skipped = []
    for host, p23 in sorted(subdomains.items()):
        p13 = hostmap.get(p23)
        p32 = frpcmap.get(p13) if p13 is not None else None
        if p32 is not None and p32 in nodeports:
            mapping[host] = p32
        else:
            skipped.append({"host": host, "public_port": p23,
                            "relay_port": p13, "nodeport": p32})
    for host, port in sorted((extra or {}).items()):
        port = int(port)
        if port in nodeports:
            mapping[host] = port
        else:
            skipped.append({"host": host, "public_port": None,
                            "relay_port": None, "nodeport": port})
    return mapping, skipped


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------
def _replace_tokens(text, values):
    out = text
    for key, value in values.items():
        out = out.replace("@" + key + "@", str(value))
    left = PLACEHOLDER_RE.findall(out)
    if left:
        raise RuntimeError("unresolved template placeholders: %s"
                           % ", ".join(sorted(set(left))))
    return out


def render_nginx_conf(relay_cfg, site_cfg, mapping, template_text):
    if SERVER_BEGIN not in template_text or SERVER_END not in template_text:
        raise RuntimeError("nginx template missing server template markers")
    before, rest = template_text.split(SERVER_BEGIN, 1)
    server_tpl, after = rest.split(SERVER_END, 1)
    if after.strip():
        raise RuntimeError("nginx template has content after server template end")
    values = {
        "GATEWAY_IP": site_cfg.get("gateway_ip", ""),
        "LOOPBACK_ADDR": site_cfg.get("loopback_addr", "127.0.0.1"),
        "SSL_CERT": relay_cfg.get("ssl_cert", ""),
        "SSL_KEY": relay_cfg.get("ssl_key", ""),
        "TLS_PROTOCOLS": relay_cfg.get("tls_protocols", "TLSv1.2 TLSv1.3"),
        "CLIENT_MAX_BODY_SIZE": relay_cfg.get("client_max_body_size", "200m"),
        "UPSTREAM_HOST": relay_cfg.get("upstream_host", "127.0.0.1"),
        "PROXY_READ_TIMEOUT": relay_cfg.get("proxy_read_timeout", "3600s"),
        "PROXY_SEND_TIMEOUT": relay_cfg.get("proxy_send_timeout", "3600s"),
        "CONNECTION_MAP_NAME": relay_cfg.get(
            "connection_map_name", "yatterra_internal_upgrade"),
    }
    for key in ("GATEWAY_IP", "SSL_CERT", "SSL_KEY"):
        if not values[key]:
            raise RuntimeError("missing required relay_dns value: %s" % key)
    blocks = []
    for host, nodeport in sorted(mapping.items()):
        if not re.match(r"^[a-z0-9][a-z0-9.-]*$", host):
            raise RuntimeError("unsafe hostname in mapping: %r" % host)
        vals = dict(values, HOST=host, NODEPORT=int(nodeport))
        blocks.append(_replace_tokens(server_tpl, vals).strip("\n") + "\n")
    header = (
        "# mapped hosts: %d; skipped: %d (subdomain -> host nginx -> frpc "
        "-> k8s NodePort)\n" % (len(mapping), 0))
    head = _replace_tokens(before, dict(
        values, HEADER=header.rstrip("\n")))
    return head + "\n".join(blocks)


def render_coredns_override(site_cfg, relay_cfg, mapping):
    suffix = site_cfg.get("suffix", "").strip(".")
    gateway_ip = site_cfg.get("gateway_ip", "")
    if not suffix:
        raise RuntimeError("site.suffix is required for coredns")
    if not gateway_ip:
        raise RuntimeError("site.gateway_ip is required for coredns")
    coredns = relay_cfg.get("coredns") or {}
    ttl = int(coredns.get("ttl", 60))
    if not mapping:
        return ""
    labels = []
    suffix_dot = "." + suffix.lower()
    for host in sorted(mapping):
        h = host.lower()
        if h.endswith(suffix_dot):
            labels.append(h[:-len(suffix_dot)])
        else:
            labels.append(h)
    names = "|".join(re.escape(x) for x in labels)
    return (
        "template IN %s {\n"
        "  match \"^(%s)\\.%s\\.$\"\n"
        "  answer \"{{ .Name }} %d IN A %s\"\n"
        "  fallthrough\n"
        "}\n" % (suffix, names, re.escape(suffix), ttl, gateway_ip))


def validate_frpc_config(frpc_cfg):
    admin_addr = str(frpc_cfg.get("admin_addr", "")).strip()
    if admin_addr not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError(
            "frpc webServer.addr must be loopback (got %r); refusing to "
            "render a publicly bound admin UI" % admin_addr)
    admin_port = int(frpc_cfg.get("admin_port", 7500))
    for proxy in frpc_cfg.get("proxies") or []:
        name = str(proxy.get("name", ""))
        local_port = int(proxy.get("localPort", proxy.get("local_port", 0)) or 0)
        if local_port == admin_port or "gui" in name.lower() and "web" in name.lower():
            raise RuntimeError(
                "frpc proxy %r exposes admin port %d; public admin mappings "
                "are forbidden" % (name, admin_port))


def _resolve_env_ref(value, env=None):
    env = os.environ if env is None else env
    if isinstance(value, str) and value.startswith("env:"):
        name = value[4:]
        if name not in env:
            raise RuntimeError("missing environment variable for secret ref: %s"
                               % name)
        return env[name]
    return "" if value is None else str(value)


def render_frpc(frpc_cfg, template_text, env=None):
    validate_frpc_config(frpc_cfg)
    proxies_lines = []
    for proxy in frpc_cfg.get("proxies") or []:
        name = proxy.get("name")
        if not name:
            raise RuntimeError("frpc proxy missing name")
        proxies_lines.append("\n[[proxies]]")
        proxies_lines.append('name = "%s"' % name)
        proxies_lines.append('type = "%s"' % proxy.get("type", "tcp"))
        if proxy.get("localIP", proxy.get("local_ip")):
            proxies_lines.append('localIP = "%s"'
                                 % proxy.get("localIP", proxy.get("local_ip")))
        for key_toml, aliases in (("localPort", ("localPort", "local_port")),
                                  ("remotePort", ("remotePort", "remote_port"))):
            val = next((proxy[a] for a in aliases if a in proxy), None)
            if val is not None:
                proxies_lines.append("%s = %d" % (key_toml, int(val)))
        if proxy.get("customDomains"):
            proxies_lines.append("customDomains = %s"
                                 % json.dumps(proxy["customDomains"]))
    values = {
        "FRPC_SERVER_ADDR": frpc_cfg.get("server_addr", ""),
        "FRPC_SERVER_PORT": int(frpc_cfg.get("server_port", 7000)),
        "FRPC_TLS_ENABLE": "true" if frpc_cfg.get("tls_enable", True) else "false",
        "FRPC_LOGIN_FAIL_EXIT": "true" if frpc_cfg.get(
            "login_fail_exit", False) else "false",
        "FRPC_AUTH_METHOD": frpc_cfg.get("auth_method", "token"),
        "FRPC_AUTH_TOKEN": _resolve_env_ref(
            frpc_cfg.get("auth_token_ref", ""), env),
        "FRPC_ADMIN_ADDR": frpc_cfg.get("admin_addr", "127.0.0.1"),
        "FRPC_ADMIN_PORT": int(frpc_cfg.get("admin_port", 7500)),
        "FRPC_ADMIN_USER": frpc_cfg.get("admin_user", "admin"),
        "FRPC_ADMIN_PASSWORD": _resolve_env_ref(
            frpc_cfg.get("admin_password_ref", ""), env),
        "PROXIES": "".join(proxies_lines),
    }
    if not values["FRPC_SERVER_ADDR"]:
        raise RuntimeError("frpc.server_addr is required")
    return _replace_tokens(template_text, values)


# ---------------------------------------------------------------------------
# IO / transaction helpers
# ---------------------------------------------------------------------------
def _kubectl_env(base_env, kubeconfig):
    env = dict(os.environ if base_env is None else base_env)
    if kubeconfig:
        env["KUBECONFIG"] = kubeconfig
    return env


def _read_source(spec, runner):
    if not isinstance(spec, dict):
        raise RuntimeError("source must be an object with 'file' or 'cmd'")
    if spec.get("file"):
        p = Path(spec["file"])
        try:
            return p.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError("cannot read source file %s: %s" % (p, exc))
    cmd = spec.get("cmd")
    if not cmd:
        raise RuntimeError("source needs 'file' or 'cmd'")
    return runner(cmd, check=True).stdout


def _kubectl_nodeports(relay_cfg, runner):
    np = relay_cfg.get("nodeports") or {}
    if np.get("explicit") is not None and np.get("file") is None and np.get("cmd") is None:
        return {int(x) for x in (np.get("explicit") or [])}
    if np.get("file"):
        return parse_nodeports_json(Path(np["file"]).read_text(encoding="utf-8"))
    cmd = np.get("cmd") or (relay_cfg.get("kubectl") or ["kubectl"]) + [
        "get", "svc", "-A", "-o", "json"]
    env = _kubectl_env(None, relay_cfg.get("kubeconfig"))
    return parse_nodeports_json(runner(cmd, check=True, env=env).stdout)


def _read_text_maybe(path, prefix, runner):
    p = Path(path)
    if not prefix:
        try:
            return p.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
    proc = runner(list(prefix) + ["cat", str(p)], check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _write_text_atomic(path, text, prefix, runner, mode=0o644):
    p = Path(path)
    if prefix:
        fd, tmp = tempfile.mkstemp(prefix=".yatterra-sync-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp, mode)
            runner(list(prefix) + ["install", "-m", "%04o" % mode, tmp, str(p)],
                   check=True)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".yatterra-sync-", suffix=".tmp",
                               dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _backup_file(path, backup_dir, prefix, runner, stamp):
    bdir = Path(backup_dir)
    if prefix:
        runner(list(prefix) + ["install", "-d", "-m", "0700", str(bdir)],
               check=True)
        proc = runner(list(prefix) + ["test", "-e", str(path)], check=False)
        if proc.returncode != 0:
            return None
        dst = bdir / ("%s.%s.bak" % (Path(path).name, stamp))
        runner(list(prefix) + ["cp", "-a", str(path), str(dst)], check=True)
        return dst
    bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not Path(path).exists():
        return None
    dst = bdir / ("%s.%s.bak" % (Path(path).name, stamp))
    shutil.copy2(path, dst)
    os.chmod(dst, 0o600)
    return dst


def _unlink(path, prefix, runner):
    if prefix:
        runner(list(prefix) + ["rm", "-f", str(path)], check=False)
    else:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass


class Lock:
    def __init__(self, path):
        self.path = Path(path)
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            raise RuntimeError("lock busy: %s" % self.path)
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None
        return False


def _diff(old, new, label):
    old_lines = (old or "").splitlines(keepends=True)
    new_lines = (new or "").splitlines(keepends=True)
    return "".join(difflib.unified_diff(
        old_lines, new_lines, fromfile="current:%s" % label,
        tofile="new:%s" % label))


def _coredns_commands(relay_cfg):
    cd = relay_cfg.get("coredns") or {}
    kubectl = list(cd.get("kubectl") or relay_cfg.get("kubectl") or ["kubectl"])
    env = _kubectl_env(None, relay_cfg.get("kubeconfig"))
    ns = cd.get("namespace", "kube-system")
    cm = cd.get("configmap", "coredns-custom")
    key = cd.get("key", "yatterra.override")
    return kubectl, env, ns, cm, key


def _coredns_get(relay_cfg, runner):
    kubectl, env, ns, cm, key = _coredns_commands(relay_cfg)
    escaped = key.replace(".", "\\.")
    cmd = kubectl + ["-n", ns, "get", "cm", cm, "-o",
                     "jsonpath={.data.%s}" % escaped]
    proc = runner(cmd, check=False, env=env)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _coredns_yaml(relay_cfg, content):
    kubectl, env, ns, cm, key = _coredns_commands(relay_cfg)
    lines = [
        "apiVersion: v1",
        "kind: ConfigMap",
        "metadata:",
        "  name: %s" % cm,
        "  namespace: %s" % ns,
        "data:",
        "  %s: |" % key,
    ]
    for line in content.rstrip("\n").split("\n"):
        lines.append("    " + line if line else "")
    return "\n".join(lines) + "\n"


def run_sync(config, apply=False, repo=REPO_ROOT, runner=run_cmd, out=print):
    relay = config.get("relay_dns")
    site = config.get("site") or {}
    if not isinstance(relay, dict):
        raise RuntimeError("config missing relay_dns section")
    config_path = config.get("_path", "")
    template_path = resolve_asset(relay.get("template"), config_path, repo)
    template_text = Path(template_path).read_text(encoding="utf-8")

    sources = relay.get("sources") or {}
    sdpy = _read_source(sources.get("sdpy"), runner)
    hostconf = _read_source(sources.get("host_nginx"), runner)
    frpc_path = relay.get("frpc_file")
    if not frpc_path:
        raise RuntimeError("relay_dns.frpc_file is required")
    frpc_text = Path(frpc_path).read_text(encoding="utf-8")
    nodeports = _kubectl_nodeports(relay, runner)

    suffix = relay.get("domain_suffix") or site.get("suffix")
    subdomains = parse_subdomains(sdpy, suffix, relay.get("sdpy_proxy_pattern"))
    hostmap = parse_host_nginx(hostconf, relay.get("host_nginx_upstream_pattern"))
    frpcmap = parse_frpc(frpc_text)
    mapping, skipped = build_mapping(subdomains, hostmap, frpcmap, nodeports)
    new_nginx = render_nginx_conf(relay, site, mapping, template_text)
    new_coredns = render_coredns_override(site, relay, mapping)

    out("mapping: %d hosts, skipped: %d" % (len(mapping), len(skipped)))
    for host, port in sorted(mapping.items()):
        out("  %s -> 127.0.0.1:%d" % (host, port))
    for item in skipped:
        out("  skipped %s (public=%s relay=%s nodeport=%s)" % (
            item["host"], item["public_port"], item["relay_port"],
            item["nodeport"]))

    nginx_out = relay.get("nginx_out")
    if not nginx_out:
        raise RuntimeError("relay_dns.nginx_out is required")
    prefix = list(relay.get("privileged_prefix") or [])
    old_nginx = _read_text_maybe(nginx_out, prefix, runner)
    nginx_changed = old_nginx != new_nginx

    coredns_cfg = relay.get("coredns") or {}
    coredns_enabled = bool(coredns_cfg.get("enabled"))
    old_coredns = None
    coredns_changed = False
    if coredns_enabled:
        old_coredns = _coredns_get(relay, runner)
        if old_coredns is None:
            old_coredns = ""
        coredns_changed = old_coredns.strip() != new_coredns.strip()

    if not apply:
        out(_diff(old_nginx, new_nginx, nginx_out) or "nginx: no changes")
        if coredns_enabled:
            label = "coredns:%s/%s[%s]" % (
                coredns_cfg.get("namespace", "kube-system"),
                coredns_cfg.get("configmap", "coredns-custom"),
                coredns_cfg.get("key", "yatterra.override"))
            out(_diff(old_coredns, new_coredns, label)
                or "coredns: no changes")
        return {"mapping": mapping, "skipped": skipped,
                "nginx_changed": nginx_changed,
                "coredns_changed": coredns_changed, "applied": False}

    if not nginx_changed and not coredns_changed:
        out("no changes")
        return {"mapping": mapping, "skipped": skipped,
                "nginx_changed": False, "coredns_changed": False,
                "applied": False}

    lock_path = relay.get("lock_file") or "/run/lock/yatterra-relay-dns.lock"
    backup_dir = relay.get("backup_dir") or "/var/backups/yatterra-interconnect/relay-dns"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    with Lock(lock_path):
        rollback = []
        nginx_state = {"reloaded": False}
        try:
            if nginx_changed:
                backup = _backup_file(nginx_out, backup_dir, prefix, runner, stamp)
                _write_text_atomic(nginx_out, new_nginx, prefix, runner, 0o644)

                def restore_nginx():
                    if backup is not None:
                        prev = _read_text_maybe(backup, prefix, runner)
                        if prev is not None:
                            _write_text_atomic(nginx_out, prev, prefix, runner,
                                               0o644)
                    else:
                        _unlink(nginx_out, prefix, runner)
                    if nginx_state["reloaded"]:
                        reload_cmd = relay.get("nginx_reload_cmd")
                        if reload_cmd:
                            try:
                                runner(list(prefix) + list(reload_cmd), check=False)
                            except Exception:
                                pass

                rollback.append(("nginx", restore_nginx))
                validate = relay.get("nginx_validate_cmd")
                if validate:
                    runner(list(prefix) + list(validate), check=True)
                reload_cmd = relay.get("nginx_reload_cmd")
                if reload_cmd:
                    runner(list(prefix) + list(reload_cmd), check=True)
                    nginx_state["reloaded"] = True

            if coredns_enabled and coredns_changed:
                if not new_coredns.strip():
                    raise RuntimeError("refusing to apply empty coredns override")
                kubectl, env, ns, cm, key = _coredns_commands(relay)
                # backup current ConfigMap (best effort) before mutation
                cm_backup = None
                if old_coredns:
                    bdir = Path(backup_dir)
                    if prefix:
                        runner(list(prefix) + ["install", "-d", "-m", "0700",
                                               str(bdir)], check=True)
                    else:
                        bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    cm_backup = bdir / ("coredns-%s-%s.yaml" % (cm, stamp))
                    proc = runner(kubectl + ["-n", ns, "get", "cm", cm,
                                             "-o", "yaml"], check=False, env=env)
                    if proc.returncode == 0:
                        if prefix:
                            fd, tmp = tempfile.mkstemp(suffix=".yaml")
                            try:
                                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                                    fh.write(proc.stdout)
                                runner(list(prefix) + ["install", "-m", "0600",
                                                       tmp, str(cm_backup)],
                                       check=True)
                            finally:
                                os.unlink(tmp)
                        else:
                            Path(cm_backup).write_text(proc.stdout,
                                                       encoding="utf-8")
                            os.chmod(cm_backup, 0o600)
                    else:
                        cm_backup = None
                yaml_text = _coredns_yaml(relay, new_coredns)
                fd, yaml_path = tempfile.mkstemp(suffix=".yaml")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(yaml_text)

                    def restore_coredns():
                        if cm_backup is not None:
                            runner(kubectl + ["apply", "-f", str(cm_backup)],
                                   check=False, env=env)
                        else:
                            runner(kubectl + ["-n", ns, "delete", "cm", cm,
                                              "--ignore-not-found"], check=False,
                                   env=env)

                    # Register rollback before kubectl apply so a failed apply
                    # still invokes the restore path (no partial state change).
                    rollback.append(("coredns", restore_coredns))
                    runner(kubectl + ["apply", "-f", yaml_path], check=True,
                           env=env)
                finally:
                    try:
                        os.unlink(yaml_path)
                    except OSError:
                        pass
        except Exception:
            for _name, action in reversed(rollback):
                try:
                    action()
                except Exception as exc:  # pragma: no cover - best effort
                    out("rollback warning: %s" % exc)
            raise
    out("applied: nginx=%s coredns=%s" % (nginx_changed, coredns_changed))
    return {"mapping": mapping, "skipped": skipped,
            "nginx_changed": nginx_changed,
            "coredns_changed": coredns_changed, "applied": True}


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config")
    ap.add_argument("--repo", default=str(REPO_ROOT))
    ap.add_argument("--check", action="store_true",
                    help="dry-run diff (default)")
    ap.add_argument("--apply", action="store_true",
                    help="write/backup/validate/reload (requires lock)")
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--render-frpc", action="store_true",
                    help="render frpc.toml template to stdout only")
    args = ap.parse_args(argv)
    if args.check and args.apply:
        print("error: --check and --apply are mutually exclusive", file=sys.stderr)
        return 2
    try:
        cfg_path = resolve_config_path(args.config)
        cfg = load_config(cfg_path)
        if args.render_frpc:
            frpc = cfg.get("frpc")
            if not isinstance(frpc, dict):
                raise RuntimeError("config missing frpc section")
            tpl_path = resolve_asset(frpc.get("template",
                                              "deploy/interconnect/frpc.toml.template"),
                                     cfg_path, args.repo)
            rendered = render_frpc(frpc, Path(tpl_path).read_text(encoding="utf-8"))
            print(rendered, end="")
            return 0
        result = run_sync(cfg, apply=bool(args.apply), repo=Path(args.repo))
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.as_json:
        printable = dict(result)
        printable["mapping"] = {k: int(v) for k, v in result["mapping"].items()}
        print(json.dumps(printable, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
