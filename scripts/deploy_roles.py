#!/usr/bin/python3
"""Idempotently install, activate, or roll back Yatterra role-separated units.

Source of truth lives in this repository:
  systemd/yatterra-*.service.template
  deploy/distributed/router.conf.template
  deploy/distributed/config.example.json

A host-specific deploy/distributed/config.json (gitignored) overrides the
example. All paths and loopback ports are rendered into /etc/systemd/system
and <rendered_dir>/router.conf; nothing host-specific is baked into source.

Usage:
  deploy_roles.py install   # render + install units/config, daemon-reload
  deploy_roles.py activate  # install, stop legacy, enable/start new roles
  deploy_roles.py rollback  # stop new roles, restore legacy yatterra-web
  deploy_roles.py status
"""
import argparse
import json
import os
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


def run(args, check=True):
    proc = subprocess.run(args, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError("command failed: %s\n%s\n%s" % (
            " ".join(args), proc.stdout.strip(), proc.stderr.strip()))
    return proc


def load_config(repo, explicit=None):
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env_cfg = os.environ.get("YATTERRA_DEPLOY_CONFIG")
    if env_cfg:
        candidates.append(Path(env_cfg))
    candidates.append(repo / "deploy" / "distributed" / "config.json")
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        raise RuntimeError(
            "missing deploy config: copy deploy/distributed/config.example.json to "
            "deploy/distributed/config.json and edit host paths/ports")
    cfg = json.loads(path.read_text())
    cfg["_path"] = str(path)
    return cfg


def render_context(cfg):
    router = cfg.get("router") or {}
    api = cfg.get("api") or {}
    root = str(cfg["root"]).rstrip("/")
    values = {
        "ROOT": root,
        "PYTHON": cfg.get("python", "/usr/bin/python3"),
        "GUNICORN": cfg.get("gunicorn", "/usr/local/bin/gunicorn"),
        "NGINX": cfg.get("nginx", "/usr/sbin/nginx"),
        "KUBECONFIG": cfg.get("kubeconfig", "/etc/rancher/k3s/k3s.yaml"),
        "ENV_FILE": cfg.get("env_file", root + "/.env"),
        "RENDERED_DIR": str(cfg.get("rendered_dir", "/etc/yatterra")).rstrip("/"),
        "API_WORKERS": api.get("workers", 2),
        "API_MAX_REQUESTS": api.get("max_requests", 5000),
        "API_BIND": router.get("api_bind", "127.0.0.1:8092"),
        "REALTIME_BIND": router.get("realtime_bind", "127.0.0.1:8091"),
        "ROUTER_LISTEN": router.get("listen", "127.0.0.1:8090"),
        "ROUTER_PID_FILE": router.get("pid_file", "/run/yatterra-router.pid"),
        "ROUTER_LOG_DIR": str(router.get("log_dir", root)).rstrip("/"),
    }
    return {k: str(v) for k, v in values.items()}


def render_text(text, values):
    out = text
    for key, value in values.items():
        out = out.replace("@" + key + "@", value)
    if "@" in out and any(token in out for token in ("@ROOT@", "@API_", "@REALTIME_", "@ROUTER_", "@NGINX@")):
        raise RuntimeError("unresolved template placeholder")
    return out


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


def install(repo, unit_dir, cfg):
    if os.geteuid() != 0:
        raise RuntimeError("install/activate must run as root")
    values = render_context(cfg)
    for name in UNIT_NAMES:
        src = repo / "systemd" / (name + ".template")
        if not src.is_file():
            raise RuntimeError("missing unit template: %s" % src)
        dst = unit_dir / name
        rendered = render_text(src.read_text(), values)
        if not dst.exists() or dst.read_text() != rendered:
            dst.write_text(rendered)
            os.chmod(dst, 0o644)
    router_conf = render_router(repo, cfg)
    run(["systemctl", "daemon-reload"])
    print("installed %d units; router=%s; config=%s" % (
        len(UNIT_NAMES), router_conf, cfg["_path"]))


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


def status():
    for unit in (*ROLE_UNITS, LEGACY_UNIT, "yatterra-state-backup.timer"):
        p = run(["systemctl", "is-active", unit], check=False)
        print("%-34s %s" % (unit, p.stdout.strip() or "inactive"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("install", "activate", "rollback", "status"))
    ap.add_argument("--repo", default=os.environ.get("YATTERRA_ROOT") or str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--unit-dir", default="/etc/systemd/system")
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    repo = Path(args.repo).resolve()
    unit_dir = Path(args.unit_dir).resolve()
    try:
        if args.command == "status":
            status()
            return 0
        cfg = load_config(repo, args.config)
        if args.command == "install":
            install(repo, unit_dir, cfg)
        elif args.command == "activate":
            activate(repo, unit_dir, cfg)
        elif args.command == "rollback":
            rollback(repo, unit_dir, cfg)
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
