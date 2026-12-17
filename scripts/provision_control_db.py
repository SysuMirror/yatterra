#!/usr/bin/python3
"""Idempotently provision Yatterra's PostgreSQL control-plane database.

Creates role/database inside a Kubernetes PostgreSQL pod via kubectl, adds
YATTERRA_CONTROL_DB_* to the environment file if absent (never rotating an
existing password), then runs control_db.py migrate. Deployment-specific names
come from deploy/distributed/config.json (control_db section) or env/CLI.
"""
import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path


def _load_db_config(repo, config_path=None, args=None):
    cfg_path = Path(config_path or os.environ.get("YATTERRA_DEPLOY_CONFIG")
                    or repo / "deploy" / "distributed" / "config.json")
    data = {}
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text()).get("control_db", {}) or {}
        except Exception:
            data = {}
    a = args or {}
    return {
        "namespace": a.get("pg_namespace") or os.environ.get("YATTERRA_PG_NAMESPACE")
                     or data.get("namespace") or "platform-infra",
        "deploy": a.get("pg_deploy") or os.environ.get("YATTERRA_PG_DEPLOY")
                  or data.get("deploy") or "postgres",
        "service": a.get("pg_service") or os.environ.get("YATTERRA_PG_SERVICE")
                   or data.get("service") or "postgres",
        "role": a.get("pg_role") or os.environ.get("YATTERRA_PG_ROLE")
                or data.get("role") or "yatterra_control",
        "database": a.get("pg_database") or os.environ.get("YATTERRA_PG_DATABASE")
                    or data.get("database") or "yatterra_control",
    }


def kubectl_psql(cfg, sql, check=True):
    proc = subprocess.run(
        ["kubectl", "-n", cfg["namespace"], "exec", "-i",
         "deploy/" + cfg["deploy"], "--",
         "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-q"],
        input=sql, text=True, capture_output=True)
    if check and proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout).strip())
    return proc


def service_ip(cfg):
    p = subprocess.run(
        ["kubectl", "-n", cfg["namespace"], "get", "svc", cfg["service"],
         "-o", "jsonpath={.spec.clusterIP}"],
        text=True, capture_output=True)
    if p.returncode or not p.stdout.strip():
        raise RuntimeError("cannot resolve postgres service ClusterIP")
    return p.stdout.strip()


def provision(env_path, cfg, run_kubectl=True):
    env = env_path.read_text() if env_path.exists() else ""
    role, db = cfg["role"], cfg["database"]
    password = None
    for line in env.splitlines():
        if line.startswith("YATTERRA_CONTROL_DB_PASSWORD="):
            password = line.split("=", 1)[1].strip()
            break
    if not password:
        password = secrets.token_urlsafe(32)
    if run_kubectl:
        pw = password.replace("'", "''")
        kubectl_psql(cfg,
            "DO $$ BEGIN\n"
            "  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='%s') THEN\n"
            "    CREATE ROLE %s LOGIN PASSWORD '%s';\n"
            "  ELSE\n"
            "    ALTER ROLE %s WITH LOGIN PASSWORD '%s';\n"
            "  END IF;\n"
            "END $$;\n" % (role, role, pw, role, pw))
        q = kubectl_psql(cfg, "SELECT 1 FROM pg_database WHERE datname='%s';\n" % db)
        if "1" not in q.stdout.split():
            p = subprocess.run(
                ["kubectl", "-n", cfg["namespace"], "exec",
                 "deploy/" + cfg["deploy"], "--",
                 "createdb", "-U", "postgres", "-O", role, db],
                text=True, capture_output=True)
            if p.returncode:
                raise RuntimeError((p.stderr or p.stdout).strip())
        host = service_ip(cfg)
    if "YATTERRA_CONTROL_DB_PASSWORD=" not in env:
        if env and not env.endswith("\n"):
            env += "\n"
        env += ("# Distributed control-plane PostgreSQL (role %s)\n"
                "YATTERRA_CONTROL_DB_HOST=%s\n"
                "YATTERRA_CONTROL_DB_PORT=5432\n"
                "YATTERRA_CONTROL_DB_DBNAME=%s\n"
                "YATTERRA_CONTROL_DB_USER=%s\n"
                "YATTERRA_CONTROL_DB_PASSWORD=%s\n"
                "YATTERRA_CONTROL_DB_SSLMODE=disable\n"
                % (role, host if run_kubectl else "<postgres-host>",
                   db, role, password))
        env_path.write_text(env)
        os.chmod(env_path, 0o600)
    return password


def run_migrations(repo, env_path):
    env = os.environ.copy()
    for line in env_path.read_text().splitlines():
        if line.startswith("YATTERRA_CONTROL_DB_") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    p = subprocess.run(
        [sys.executable, str(repo / "web" / "control_db.py"), "migrate"],
        cwd=str(repo / "web"), env=env, text=True, capture_output=True)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout).strip())
    return p.stdout.strip()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=os.environ.get("YATTERRA_ROOT") or str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--config")
    ap.add_argument("--skip-kubectl", action="store_true",
                    help="only ensure env/migrate; do not create role/database")
    ap.add_argument("--pg-namespace")
    ap.add_argument("--pg-deploy")
    ap.add_argument("--pg-service")
    ap.add_argument("--pg-role")
    ap.add_argument("--pg-database")
    args = ap.parse_args(argv)
    if os.geteuid() != 0 and not args.skip_kubectl:
        print("error: run as root", file=sys.stderr)
        return 1
    repo = Path(args.repo).resolve()
    env_path = repo / ".env"
    cfg = _load_db_config(repo, args.config, vars(args))
    try:
        provision(env_path, cfg, run_kubectl=not args.skip_kubectl)
        out = run_migrations(repo, env_path)
    except RuntimeError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
