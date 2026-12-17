"""node_join — register a fleet node / create a group from the CLI.

New node join is configuration-driven; nothing host-specific (SSH user, server
URL, password) is hardcoded. Prefer SSH key + passwordless sudo:

  python3 web/node_join.py add-node NAME --host HOST --user USER \\
      --identity-file ~/.ssh/id_ed25519 --server https://CONTROL:6443 --check

`--server` falls back to YATTERRA_K3S_SERVER or the current kubeconfig's
non-loopback server URL. Tokens are streamed to the node over stdin; they never
appear in local/remote argv. Local JSON files are updated only after the node
is installed, Ready and labelled.
"""
import argparse
import fcntl
import getpass
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_env_file(path=None):
    path = os.environ.get("YATTERRA_ENV_FILE") or path or str(REPO_ROOT / ".env")
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


# Loading .env into a shared interpreter (tests/importers) would leak the
# deployment's database backends into unrelated modules. Only the CLI entry
# (or an explicit caller) loads the env file; cmd_add_node also calls it when
# invoked as an imported function.
if __name__ == "__main__":
    _load_env_file()

import fleet_monitor  # noqa: E402,F401
import node_install  # noqa: E402
import siteconf  # noqa: E402

TOKEN_PATH = os.environ.get(
    "YATTERRA_K3S_TOKEN_FILE", "/var/lib/rancher/k3s/server/node-token")
READY_TIMEOUT = int(os.environ.get("YATTERRA_NODE_READY_TIMEOUT", "300"))


def _run(cmd, timeout=60, stdin_data=None, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           input=stdin_data, env=env)
        return r.returncode == 0, (r.stdout or ""), (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", str(exc)


def _resolve_auth(args):
    if args.identity_file:
        key = os.path.expanduser(args.identity_file)
        if not os.path.isfile(key):
            raise RuntimeError("SSH identity file not found: %s" % key)
        return key, None
    password = None
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    elif sys.stdin.isatty():
        password = getpass.getpass("SSH password for %s@%s: " % (args.user, args.host))
    if not password:
        raise RuntimeError(
            "SSH authentication required: use --identity-file or --password-stdin "
            "(password is never accepted on argv)")
    return None, password


def _ssh_cmd(args, remote_cmd, identity_file, password):
    cmd = ["ssh", "-o", "ConnectTimeout=8",
           "-o", "StrictHostKeyChecking=accept-new",
           "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
    if identity_file:
        cmd += ["-i", identity_file, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"]
    else:
        cmd = ["sshpass", "-e"] + cmd
    cmd += ["-p", str(args.port), "%s@%s" % (args.user, args.host), remote_cmd]
    env = os.environ.copy()
    if password:
        env["SSHPASS"] = password
    return cmd, env


def _remote_run(args, remote_cmd, identity_file, password, timeout=60, stdin_data=None):
    cmd, env = _ssh_cmd(args, remote_cmd, identity_file, password)
    return _run(cmd, timeout=timeout, stdin_data=stdin_data, env=env)


def _ssh_probe(args, identity_file, password):
    remote = (
        "printf 'ARCH=%s\\n' \"$(uname -m)\"; "
        "if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then "
        "printf 'GPUS=%s\\n' \"$(nvidia-smi -L | wc -l)\"; else printf 'GPUS=0\\n'; fi; "
        "if sudo -n true >/dev/null 2>&1; then echo SUDO_NOPASSWD=1; else echo SUDO_NOPASSWD=0; fi"
    )
    ok, out, err = _remote_run(args, remote, identity_file, password, timeout=30)
    if not ok:
        return False, {"error": (err.strip() or out.strip())[:300] or "SSH failed"}
    info = {"arch": "amd64", "gpu_count": 0, "sudo_nopasswd": False}
    for line in out.splitlines():
        if line.startswith("ARCH="):
            info["arch"] = {"x86_64": "amd64", "aarch64": "arm64"}.get(
                line.split("=", 1)[1].strip(), "amd64")
        elif line.startswith("GPUS="):
            try:
                info["gpu_count"] = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("SUDO_NOPASSWD="):
            info["sudo_nopasswd"] = line.split("=", 1)[1].strip() == "1"
    return True, info


def _resolve_server(args):
    explicit = (args.server or os.environ.get("YATTERRA_K3S_SERVER") or "").strip()
    if explicit:
        return explicit
    ok, out, _ = _run(
        ["kubectl", "config", "view", "--minify",
         "-o", "jsonpath={.clusters[0].cluster.server}"], timeout=15)
    server = out.strip() if ok else ""
    if not server:
        raise RuntimeError(
            "k3s API server not configured: pass --server or set YATTERRA_K3S_SERVER")
    host = server.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    if host in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(
            "kubeconfig server %r is local-only; pass --server with an address "
            "reachable from the new node or set YATTERRA_K3S_SERVER" % server)
    return server


def _locked_update_json(path, mutate):
    """Atomic locked JSON read-modify-write; preserves mode/owner."""
    path = str(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock_path = path + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(path, encoding="utf-8") as stream:
                    data = json.load(stream)
            except FileNotFoundError:
                data = None
            except ValueError as exc:
                raise RuntimeError("refusing to overwrite corrupt JSON: %s" % path) from exc
            updated = mutate(data)
            st = os.stat(path) if os.path.exists(path) else None
            mode = (st.st_mode & 0o777) if st else 0o600
            fd, tmp = tempfile.mkstemp(prefix=".%s." % os.path.basename(path),
                                       suffix=".tmp", dir=os.path.dirname(path) or ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(updated, stream, indent=2, ensure_ascii=False)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(tmp, mode)
                if st:
                    try:
                        os.chown(tmp, st.st_uid, st.st_gid)
                    except OSError:
                        pass
                os.replace(tmp, path)
                return updated
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _remote_join(args, server, token, identity_file, password):
    remote = (
        "set -eu; umask 077; "
        "tmp=$(mktemp /tmp/yatterra-k3s-join.XXXXXX); "
        "trap 'rm -f \"$tmp\"; sudo -n rm -f /etc/rancher/k3s/join-token 2>/dev/null || true' EXIT; "
        "cat > \"$tmp\"; "
        "sudo -n install -m 600 \"$tmp\" /etc/rancher/k3s/join-token; "
        "curl -sfL https://get.k3s.io | sudo -n sh -s - agent "
        "--server %s --token-file /etc/rancher/k3s/join-token --node-name %s"
        % (shlex.quote(server), shlex.quote(args.name))
    )
    return _remote_run(args, remote, identity_file, password, timeout=600,
                       stdin_data=token + "\n")


def _prepare_host(args, identity_file, password):
    paths = [siteconf.GROUP_DATA_ROOT, siteconf.SHARED_ROOT, siteconf.INTEROP_ROOT]
    uid = int(siteconf.CLOUD_UID)
    quoted = " ".join(shlex.quote(p) for p in paths)
    remote = (
        "sudo -n mkdir -p %s && sudo -n chown %s:%s %s && "
        "for p in %s; do test -d \"$p\" || exit 5; echo PREPARED=$p; done"
        % (quoted, uid, uid, quoted, quoted)
    )
    return _remote_run(args, remote, identity_file, password, timeout=60)


def _wait_ready(name, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        ok, out, _ = _run(
            ["kubectl", "get", "node", name,
             "-o", "jsonpath={.status.conditions[?(@.type=='Ready')].status}"],
            timeout=20)
        if ok and out.strip() == "True":
            return True
        time.sleep(10)
    return False


def cmd_add_node(args):
    _load_env_file()
    mounts = [m for m in args.mounts.split(",") if m.strip()] or ["/"]
    try:
        if args.kind == "auto":
            kind = "cpu"
        else:
            kind = args.kind
        plan = node_install.plan_node(
            args.name, kind, mounts, args.host,
            arch=None if args.arch == "auto" else args.arch,
            user=args.user, port=args.port)
        print("[plan] node %s @ %s@%s:%s" % (args.name, args.user, args.host, args.port))
        identity_file, password = _resolve_auth(args)
        ok, info = _ssh_probe(args, identity_file, password)
        if not ok:
            print("[probe] SSH probe failed: %s" % info.get("error"))
            return 2
        if args.kind == "auto":
            kind = "gpu" if info["gpu_count"] > 0 else "cpu"
            plan = node_install.plan_node(
                args.name, kind, mounts, args.host,
                arch=None if args.arch == "auto" else args.arch,
                user=args.user, port=args.port)
        if args.arch == "auto":
            plan["profile"]["arch"] = info["arch"]
        plan["profile"]["gpu_ids"] = list(range(info["gpu_count"]))
        server = _resolve_server(args)
        print("[probe] arch=%s gpus=%s sudo_nopasswd=%s -> kind=%s server=%s" % (
            info["arch"], info["gpu_count"], info["sudo_nopasswd"], kind, server))
        if args.check:
            print(json.dumps(dict(plan, k3s_server=server), indent=2, ensure_ascii=False))
            return 0
        if not info["sudo_nopasswd"]:
            print("[fail] remote user lacks passwordless sudo; configure NOPASSWD "
                  "for the deploy user before joining (credentials are not passed on argv)")
            return 2
        try:
            token = open(TOKEN_PATH, encoding="utf-8").read().strip()
        except OSError:
            print("[fail] cannot read k3s join token: %s (run on the control-plane "
                  "host as root or set YATTERRA_K3S_TOKEN_FILE)" % TOKEN_PATH)
            return 2
        if not token:
            print("[fail] k3s join token is empty: %s" % TOKEN_PATH)
            return 2
        print("[join] installing k3s agent on %s ..." % args.name)
        ok, out, err = _remote_join(args, server, token, identity_file, password)
        if not ok:
            print("[fail] k3s agent install/join failed:")
            print((err or out)[-800:])
            print("[recover] verify/remove partial install on the node with "
                  "`sudo /usr/local/bin/k3s-agent-uninstall.sh && kubectl delete node %s`"
                  % args.name)
            return 2
        if not _wait_ready(args.name, args.ready_timeout):
            print("[fail] %ss timeout waiting for node Ready; node %s was not registered locally"
                  % (args.ready_timeout, args.name))
            return 2
        ok, out, err = _run(
            ["kubectl", "label", "node", args.name,
             "yatterra/node=%s" % args.name, "--overwrite"], timeout=20)
        if not ok:
            print("[fail] label update failed: %s" % ((err or out).strip()[:300]))
            return 2
        if args.taint:
            ok, out, err = _run(
                ["kubectl", "taint", "node", args.name,
                 "yatterra/dedicated=%s:NoSchedule" % args.name, "--overwrite"], timeout=20)
            if not ok:
                print("[fail] taint update failed: %s" % ((err or out).strip()[:300]))
                return 2
        ok, out, _ = _run(
            ["kubectl", "get", "node", args.name,
             "-o", "jsonpath={.metadata.labels.yatterra/node}"], timeout=20)
        if not ok or out.strip() != args.name:
            print("[fail] label verification failed for node %s" % args.name)
            return 2
        if args.prepare_host:
            ok, out, err = _prepare_host(args, identity_file, password)
            if not ok:
                print("[fail] host directory preparation failed: %s" % ((err or out).strip()[:500]))
                return 2
            print(out.strip())
        entry = {
            "name": args.name,
            "desc": "%s (%s) - yatterra agent" % (args.name, args.host),
            "host": args.host, "port": args.port, "user": args.user,
            "sudo_nopasswd": True,
        }
        if identity_file:
            entry["identity_file"] = identity_file
        elif args.store_password:
            entry["password"] = password
            entry["sudo_password"] = password
        else:
            print("[warn] password auth used without --store-password; remote_hosts.json "
                  "will contain no reusable credential. Configure an SSH key for fleet sampling.")
        rh_path = siteconf.path("remote_hosts.json")

        def _mut_hosts(data):
            hosts = data if isinstance(data, list) else []
            if any(isinstance(h, dict) and h.get("name") == args.name for h in hosts):
                print("[skip] remote_hosts.json already has %s (left unchanged)" % args.name)
                return hosts
            hosts.append(entry)
            return hosts

        _locked_update_json(rh_path, _mut_hosts)
        import nodes
        nodes.update_profiles({args.name: plan["profile"]})
        print("[ok] node %s ready and registered" % args.name)
        print("[next] fleet sampling follows within 15s; node_label_sync reconciles GPU labels.")
        return 0
    except (RuntimeError, node_install.PlanError) as exc:
        print("[fail] %s" % exc)
        return 2


def cmd_add_group(args):
    _load_env_file()
    import groups
    gpus = ([int(x) for x in args.gpus.split(",") if x.strip()] if args.gpus else None)
    if args.check:
        print(f"[plan] create_group name={args.name} node={args.node} gpus={gpus} "
              f"cpu={args.cpu} mem={args.mem} storage={args.storage} type={args.type} "
              f"image={args.image or '(default)'}")
        print(f"[plan] available nodes: {', '.join(__import__('nodes').names())}")
        return 0
    g = groups.create_group(name=args.name, gpus=gpus, cpu=args.cpu, mem=args.mem,
                            storage=args.storage, creator=args.creator, type=args.type,
                            node=args.node, image=args.image)
    print(f"[ok] group {g['name']} created and deployed:")
    for key in ("node", "gpus", "ssh_nodeport", "web_nodeport", "ssh_public", "web_public"):
        print(f"       {key:12s} {g.get(key)}")
    print(f"       password     {g.get('password')}")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    pn = sub.add_parser("add-node", help="join a machine to the cluster and fleet")
    pn.add_argument("name")
    pn.add_argument("--host", required=True)
    pn.add_argument("--port", type=int, default=22)
    pn.add_argument("--user", default=os.environ.get("YATTERRA_NODE_SSH_USER")
                    or getpass.getuser())
    pn.add_argument("--identity-file", help="SSH private key (recommended)")
    pn.add_argument("--password-stdin", action="store_true",
                    help="read SSH password from stdin; never stored unless --store-password")
    pn.add_argument("--store-password", action="store_true",
                    help="explicitly persist password into remote_hosts.json (legacy)")
    pn.add_argument("--kind", default="auto", choices=["auto", "cpu", "gpu", "unified"])
    pn.add_argument("--arch", default="auto")
    pn.add_argument("--mounts", default="/")
    pn.add_argument("--taint", dest="taint", action=argparse.BooleanOptionalAction, default=True)
    pn.add_argument("--server", default=None,
                    help="k3s API server URL reachable from the new node")
    pn.add_argument("--prepare-host", dest="prepare_host",
                    action=argparse.BooleanOptionalAction, default=True,
                    help="create configured group/shared/interop roots on the node")
    pn.add_argument("--ready-timeout", type=int, default=READY_TIMEOUT)
    pn.add_argument("--check", action="store_true")
    pn.set_defaults(func=cmd_add_node)

    pg = sub.add_parser("add-group", help="create a group")
    pg.add_argument("name")
    pg.add_argument("--node", default="auto")
    pg.add_argument("--gpus", default=None, help="e.g. 0,1")
    pg.add_argument("--cpu", type=int, default=None)
    pg.add_argument("--mem", type=int, default=None)
    pg.add_argument("--storage", type=int, default=None)
    pg.add_argument("--image", default=None)
    pg.add_argument("--type", default=None)
    pg.add_argument("--creator", default=os.environ.get("USER") or "cli")
    pg.add_argument("--check", action="store_true")
    pg.set_defaults(func=cmd_add_group)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
