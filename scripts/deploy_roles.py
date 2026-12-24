#!/usr/bin/python3
"""Idempotently install, activate, or roll back Yatterra role-separated units.

Source of truth lives in this repository:
  systemd/yatterra-*.service.template
  systemd/**/*.conf.template          (drop-ins, opt-in)
  deploy/distributed/router.conf.template
  deploy/distributed/config.example.json

A host-specific deploy/distributed/config.json (gitignored) MUST exist; the
example is never used as a silent fallback. All paths/ports/users are rendered
into /etc/systemd/system and <rendered_dir>/router.conf.

`install` only installs the role + backup units (UNIT_NAMES) plus units
explicitly listed in config (`units` / `extra_units`). It never starts units.
`activate` starts only the authorized role units + state-backup timer and
rolls back to legacy yatterra-web on failure.

Usage:
  deploy_roles.py install   # render + install units/config, daemon-reload
  deploy_roles.py activate  # install, stop legacy, enable/start new roles
  deploy_roles.py rollback  # stop new roles, restore legacy yatterra-web
  deploy_roles.py status
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

UNIT_NAMES = (
    "yatterra-api.service",
    "yatterra-realtime.service",
    "yatterra-scheduler.service",
    "yatterra-router.service",
    "yatterra-state-backup.service",
    "yatterra-state-backup.timer",
)
ROLE_UNITS = ("yatterra-api", "yatterra-realtime", "yatterra-scheduler", "yatterra-router")
ROUTER_TEMPLATE = "deploy/distributed/router.conf.template"
LEGACY_UNIT = "yatterra-web"
PLACEHOLDER_RE = re.compile(r"@[A-Z][A-Z0-9_]*@")


def run(args, check=True):
    proc = subprocess.run(args, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError("command failed: %s\n%s\n%s" % (
            " ".join(args), proc.stdout.strip(), proc.stderr.strip()))
    return proc


def load_config(repo, explicit=None):
    """Load host config strictly. Explicit/env paths never fall back."""
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise RuntimeError("missing deploy config (--config): %s" % path)
    else:
        env_cfg = os.environ.get("YATTERRA_DEPLOY_CONFIG")
        if env_cfg:
            path = Path(env_cfg)
            if not path.is_file():
                raise RuntimeError(
                    "missing deploy config (YATTERRA_DEPLOY_CONFIG): %s" % path)
        else:
            path = Path(repo) / "deploy" / "distributed" / "config.json"
            if not path.is_file():
                raise RuntimeError(
                    "missing deploy config: copy deploy/distributed/config.example.json "
                    "to deploy/distributed/config.json and edit host paths/ports")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("invalid deploy config %s: %s" % (path, exc))
    if not isinstance(cfg, dict):
        raise RuntimeError("deploy config must be a JSON object")
    if not cfg.get("root"):
        raise RuntimeError("deploy config missing required 'root'")
    cfg["_path"] = str(path)
    if not cfg.get("web_dir"):
        # The running services resolve their code dir from YATTERRA_WEB_DIR in
        # the EnvironmentFile; make install render units that match it, so the
        # unit and the runtime never disagree about where code lives.
        cfg["web_dir"] = (os.environ.get("YATTERRA_WEB_DIR")
                          or _env_file_value(cfg, "YATTERRA_WEB_DIR"))
    return cfg


def _env_file_value(cfg, key):
    env_file = cfg.get("env_file") or (str(cfg["root"]).rstrip("/") + "/.env")
    try:
        for line in Path(env_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


def _as_str(value, default):
    return str(default if value is None else value)


def render_context(cfg):
    router = cfg.get("router") or {}
    api = cfg.get("api") or {}
    root = str(cfg["root"]).rstrip("/")
    rendered_dir = _as_str(cfg.get("rendered_dir"), "/etc/yatterra").rstrip("/")
    env_file = _as_str(cfg.get("env_file"), root + "/.env")
    kubeconfig = _as_str(cfg.get("kubeconfig"), "/etc/rancher/k3s/k3s.yaml")
    router_listen = _as_str(router.get("listen"), "127.0.0.1:8090")
    fleet = cfg.get("fleet_sampler") or {}
    billing = cfg.get("billing_settle") or {}
    maintenance = cfg.get("maintenance") or {}
    feat = cfg.get("feat_loop") or {}
    usage = cfg.get("usage_meter") or {}
    mihomo = cfg.get("mihomo") or {}
    ipip = cfg.get("ipip") or {}
    llm = cfg.get("llm") or {}

    ipip_config = _as_str(
        ipip.get("config"), rendered_dir + "/interconnect.json")
    ipip_role = ipip.get("role")
    if not ipip_role:
        roles = ipip.get("roles")
        if isinstance(roles, dict) and roles:
            ipip_role = sorted(roles)[0]
        else:
            ipip_role = "default"
    probes = maintenance.get("probes")
    if not probes:
        probes = "web=http://%s/health" % router_listen

    web_dir = _as_str(cfg.get("web_dir"), root + "/web").rstrip("/")
    values = {
        "ROOT": root,
        "WEB_DIR": web_dir,
        "CODE_DIR": os.path.dirname(web_dir),
        # scripts live next to web/ in the same checkout (CODE/scripts when the
        # deploy dir is split out, ROOT/scripts otherwise)
        "SCRIPTS_DIR": _as_str(cfg.get("scripts_dir"),
                               os.path.dirname(web_dir) + "/scripts"),
        "PYTHON": _as_str(cfg.get("python"), "/usr/bin/python3"),
        "GUNICORN": _as_str(cfg.get("gunicorn"), "/usr/local/bin/gunicorn"),
        "NGINX": _as_str(cfg.get("nginx"), "/usr/sbin/nginx"),
        "KUBECONFIG": kubeconfig,
        "ENV_FILE": env_file,
        "RENDERED_DIR": rendered_dir,
        "API_WORKERS": api.get("workers", 2),
        "API_MAX_REQUESTS": api.get("max_requests", 5000),
        "API_BIND": router.get("api_bind", "127.0.0.1:8092"),
        "REALTIME_BIND": router.get("realtime_bind", "127.0.0.1:8091"),
        "ROUTER_LISTEN": router_listen,
        "ROUTER_PID_FILE": router.get("pid_file", "/run/yatterra-router.pid"),
        "ROUTER_LOG_DIR": str(router.get("log_dir", root)).rstrip("/"),
        # Generic service/drop-in tokens.
        "SERVICE_USER": _as_str(cfg.get("service_user"), "root"),
        "SERVICE_GROUP": _as_str(cfg.get("service_group"), "root"),
        "FLEET_USER": _as_str(fleet.get("user"), "yatterra"),
        "FLEET_GROUP": _as_str(fleet.get("group"), "yatterra"),
        "FLEET_ENV_FILE": _as_str(
            fleet.get("env_file"), root + "/.runtime-fleet.env"),
        "FLEET_DB": _as_str(fleet.get("db"), root + "/web/fleet_metrics.db"),
        "FLEET_INTERVAL": _as_str(fleet.get("interval"), 15),
        "BILLING_INTERVAL": _as_str(billing.get("interval"), 3600),
        "MAINTENANCE_PROBES": _as_str(probes, ""),
        "MAINTENANCE_ENABLED": _as_str(maintenance.get("enabled"), 1),
        "MAINTENANCE_MODE": _as_str(maintenance.get("mode"), "observe"),
        "MAINTENANCE_INTERVAL": _as_str(maintenance.get("interval"), 60),
        "FEAT_INTERVAL": _as_str(feat.get("interval"), 30),
        "USAGE_INTERVAL": _as_str(usage.get("interval"), 30),
        "MIHOMO_SELECTOR": _as_str(mihomo.get("selector"), "auto"),
        "IPIP_CONFIG": ipip_config,
        "IPIP_ROLE": ipip_role,
        "LLM_MAX_CONCURRENCY": _as_str(llm.get("max_concurrency"), 4),
        "LLM_MAX_RETRIES": _as_str(llm.get("max_retries"), 4),
    }
    return {k: str(v) for k, v in values.items()}


def render_text(text, values):
    out = text
    for key, value in values.items():
        out = out.replace("@" + key + "@", value)
    left = PLACEHOLDER_RE.findall(out)
    if left:
        raise RuntimeError("unresolved template placeholders: %s"
                           % ", ".join(sorted(set(left))))
    return out


def discover_templates(repo):
    """Return {target_rel: template_path} for every systemd/**/*.template."""
    base = Path(repo) / "systemd"
    found = {}
    if not base.is_dir():
        return found
    for path in sorted(base.rglob("*.template")):
        if not path.is_file():
            continue
        rel = path.relative_to(base).as_posix()
        target_rel = rel[:-len(".template")]
        found[target_rel] = path
    return found


def configured_units(cfg):
    """Units explicitly configured for install (in addition to UNIT_NAMES)."""
    raw = []
    for key in ("units", "extra_units"):
        val = cfg.get(key)
        if val is None:
            continue
        if isinstance(val, dict):
            raw.extend(k for k, enabled in val.items() if enabled)
        elif isinstance(val, (list, tuple)):
            raw.extend(val)
        else:
            raise RuntimeError("deploy config '%s' must be a list or object" % key)
    out = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise RuntimeError("invalid configured unit entry: %r" % (item,))
        name = item.strip()
        if name.startswith("systemd/"):
            name = name[len("systemd/"):]
        if name.endswith(".template"):
            name = name[:-len(".template")]
        if name.startswith("/") or ".." in Path(name).parts:
            raise RuntimeError("unsafe configured unit path: %r" % item)
        if name not in out:
            out.append(name)
    return out


def render_all_templates(repo, cfg):
    """Render every systemd template in the repo with cfg (no writes)."""
    values = render_context(cfg)
    rendered = {}
    for target_rel, path in discover_templates(repo).items():
        rendered[target_rel] = render_text(path.read_text(encoding="utf-8"),
                                           values)
    return rendered


def _backup_existing(unit_dir, rel, cfg):
    src = Path(unit_dir) / rel
    if not src.exists():
        return None
    backup_root = cfg.get("unit_backup_dir")
    if backup_root:
        base = Path(backup_root)
    else:
        base = Path(unit_dir) / ".yatterra-backups"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dst = base / stamp / rel
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copy2(src, dst)
    return dst


def render_router(repo, cfg):
    values = render_context(cfg)
    rendered_dir = Path(values["RENDERED_DIR"])
    rendered_dir.mkdir(parents=True, exist_ok=True)
    text = render_text((repo / ROUTER_TEMPLATE).read_text(), values)
    dst = rendered_dir / "router.conf"
    tmp = dst.with_suffix(".conf.tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)
    Path(values["ROUTER_LOG_DIR"]).mkdir(parents=True, exist_ok=True)
    nginx = values["NGINX"]
    if os.path.exists(nginx):
        run([nginx, "-t", "-c", str(dst)])
    return dst


def ensure_shared_secret(repo, cfg):
    env_path = Path(cfg.get("env_file") or (str(cfg["root"]).rstrip("/") + "/.env"))
    key_path = Path(cfg["root"]) / "web" / "secret.key"
    if not env_path.exists() or not key_path.exists():
        return False
    env = env_path.read_text()
    if "YATTERRA_SECRET_KEY=" in env:
        return False
    key = key_path.read_text().strip()
    if not key:
        return False
    if not env.endswith("\n"):
        env += "\n"
    env += ("# Shared session secret for multi-worker / multi-node API roles\n"
            "YATTERRA_SECRET_KEY=%s\n" % key)
    env_path.write_text(env)
    os.chmod(env_path, 0o600)
    return True


def install(repo, unit_dir, cfg, extra_units=None):
    if os.geteuid() != 0:
        raise RuntimeError("install/activate must run as root")
    repo = Path(repo)
    unit_dir = Path(unit_dir)
    unit_dir.mkdir(parents=True, exist_ok=True)
    values = render_context(cfg)
    templates = discover_templates(repo)
    wanted = list(UNIT_NAMES) + list(configured_units(cfg))
    if extra_units:
        wanted.extend(extra_units)
    # preserve order, drop duplicates
    seen = set()
    install_list = []
    for name in wanted:
        if name not in seen:
            seen.add(name)
            install_list.append(name)

    installed = []
    for rel in install_list:
        tpl = templates.get(rel)
        if tpl is None:
            raise RuntimeError("missing unit template for %s (expected "
                               "systemd/%s.template)" % (rel, rel))
        rendered = render_text(tpl.read_text(encoding="utf-8"), values)
        dst = unit_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_text(encoding="utf-8") != rendered:
            _backup_existing(unit_dir, rel, cfg)
            tmp = dst.with_name(dst.name + ".tmp")
            tmp.write_text(rendered, encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, dst)
            installed.append(rel)
    router_conf = render_router(repo, cfg)
    run(["systemctl", "daemon-reload"])
    print("installed %d units (%d changed); router=%s; config=%s" % (
        len(install_list), len(installed), router_conf, cfg["_path"]))


def _health_url(listen, path):
    hostport = listen
    if hostport.startswith("0.0.0.0:"):
        hostport = "127.0.0.1:" + hostport.split(":", 1)[1]
    elif hostport.startswith(":"):
        hostport = "127.0.0.1" + hostport
    return "http://%s%s" % (hostport, path)


def wait_health(url, timeout=20):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception as exc:
            last = exc
        time.sleep(0.5)
    raise RuntimeError("health check failed: %s (%s)" % (url, last))


def activate(repo, unit_dir, cfg):
    install(repo, unit_dir, cfg)
    ensure_shared_secret(repo, cfg)
    legacy_was_active = (
        run(["systemctl", "is-active", LEGACY_UNIT], check=False).stdout.strip()
        == "active")
    if legacy_was_active:
        run(["systemctl", "stop", LEGACY_UNIT], check=False)
        state = run(["systemctl", "is-active", LEGACY_UNIT], check=False).stdout.strip()
        if state == "active" or state == "activating":
            raise RuntimeError(
                "legacy %s did not stop (state=%s); refusing to start new scheduler "
                "alongside it" % (LEGACY_UNIT, state))
    run(["systemctl", "disable", LEGACY_UNIT], check=False)
    started = []
    try:
        for unit in ROLE_UNITS:
            started.append(unit)
            run(["systemctl", "enable", unit])
            run(["systemctl", "start", unit])
        run(["systemctl", "enable", "--now", "yatterra-state-backup.timer"])
        # Auto-deploy is on by default where the units are configured: the
        # watcher gives event-driven deploys (~15s), the timer reconciles.
        if (unit_dir / "yatterra-autoupdate.timer").is_file():
            run(["systemctl", "enable", "--now", "yatterra-autoupdate.timer"])
        if (unit_dir / "yatterra-autowatch.service").is_file():
            run(["systemctl", "enable", "--now", "yatterra-autowatch.service"])
        # Self-heals CODE<->ROOT symlinks for git-ignored state/assets so a new
        # dependency can't silently 404 the running app.
        if (unit_dir / "yatterra-state-assets-audit.timer").is_file():
            run(["systemctl", "enable", "--now", "yatterra-state-assets-audit.timer"])
        listen = render_context(cfg)["ROUTER_LISTEN"]
        wait_health(_health_url(listen, "/healthz"))
    except Exception as exc:
        for unit in reversed(started):
            run(["systemctl", "stop", unit], check=False)
            run(["systemctl", "disable", unit], check=False)
        if legacy_was_active:
            run(["systemctl", "enable", "--now", LEGACY_UNIT], check=False)
        raise RuntimeError(
            "activation failed and was rolled back (%s): %s" % (
                "restored legacy" if legacy_was_active else "new roles stopped", exc))
    print("activated role topology")


def rollback(repo, unit_dir, cfg):
    if os.geteuid() != 0:
        raise RuntimeError("rollback must run as root")
    for unit in reversed(ROLE_UNITS):
        run(["systemctl", "stop", unit], check=False)
        run(["systemctl", "disable", unit], check=False)
    run(["systemctl", "enable", "--now", LEGACY_UNIT])
    listen = render_context(cfg)["ROUTER_LISTEN"]
    wait_health(_health_url(listen, "/health"))
    print("rolled back to yatterra-web (legacy)")


def reload_role(cfg):
    """Gated USR2 hot reload of the api role.

    ``systemctl reload`` runs the unit's ExecReload (scripts/reload_role.py),
    which proves the new generation ready before retiring the old one — so a
    healthy code update costs no dropped requests. Guarded by a router health
    check so a caller (e.g. the self-update driver) fails fast on a bad reload.
    """
    if os.geteuid() != 0:
        raise RuntimeError("reload must run as root")
    run(["systemctl", "reload", "yatterra-api"])
    listen = render_context(cfg)["ROUTER_LISTEN"]
    wait_health(_health_url(listen, "/healthz"))
    print("reloaded yatterra-api")


def status():
    for unit in (*ROLE_UNITS, LEGACY_UNIT, "yatterra-state-backup.timer"):
        p = run(["systemctl", "is-active", unit], check=False)
        print("%-34s %s" % (unit, p.stdout.strip() or "inactive"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", nargs="?",
                    choices=("install", "activate", "rollback", "reload", "status"))
    ap.add_argument("--repo", default=os.environ.get("YATTERRA_ROOT") or str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--unit-dir", default="/etc/systemd/system")
    ap.add_argument("--config")
    ap.add_argument("--render-all", action="store_true",
                    help="render every systemd template to stdout check and exit")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()
    unit_dir = Path(args.unit_dir).resolve()
    if not args.command and not args.render_all:
        ap.error("command is required (or use --render-all)")
    try:
        if args.command == "status":
            status()
            return 0
        cfg = load_config(repo, args.config)
        if args.render_all:
            rendered = render_all_templates(repo, cfg)
            print("rendered %d template(s) OK" % len(rendered))
            return 0
        if args.command == "install":
            install(repo, unit_dir, cfg)
        elif args.command == "activate":
            activate(repo, unit_dir, cfg)
        elif args.command == "rollback":
            rollback(repo, unit_dir, cfg)
        elif args.command == "reload":
            reload_role(cfg)
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
