#!/usr/bin/python3
"""Generalized IPIP link + policy-routing setup (formerly /usr/local/sbin/yatterra-egip.sh).

Drives a role-specific plan from a JSON config (see deploy/interconnect/
config.example.json `ipip` section and ipip-route.example.toml):
  ip link add <link> type ipip local <local_ip> remote <remote_ip>
  ip link set <link> up mtu <mtu>
  sysctl -w net.ipv4.conf.<link>.rp_filter=<n>
  ip rule del/add ...
  ip route replace ...
  iptables -C/-I ...

Default is dry-run (--check): prints the command plan and current-state
summary without changing anything. --apply acquires a flock, snapshots the
current link/rules/routes/sysctls into backup_dir, applies commands, verifies
the resulting state, and rolls back best-effort on failure.

Usage:
  ipip_link.py --config CFG --role ROLE [--check|--apply] [--json]
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_REL = "deploy/interconnect/config.json"


def run_cmd(cmd, check=True, env=None):
    proc = subprocess.run(list(cmd), text=True, capture_output=True, env=env)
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
        raise RuntimeError("missing interconnect config: %s" % p)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("invalid interconnect config %s: %s" % (p, exc))
    if not isinstance(cfg, dict) or not isinstance(cfg.get("ipip"), dict):
        raise RuntimeError("config missing ipip section")
    cfg["_path"] = str(p)
    return cfg


def get_role_config(config, role):
    ipip = config.get("ipip") or {}
    roles = ipip.get("roles")
    if not isinstance(roles, dict) or not roles:
        raise RuntimeError("ipip.roles must be a non-empty object")
    if role not in roles:
        raise RuntimeError("unknown ipip role %r (available: %s)" % (
            role, ", ".join(sorted(roles))))
    rc = roles[role]
    if not isinstance(rc, dict):
        raise RuntimeError("ipip role %s must be an object" % role)
    for key in ("link", "local_ip", "remote_ip"):
        if not rc.get(key):
            raise RuntimeError("ipip role %s missing %s" % (role, key))
    return rc


def _cmd_list(value, default):
    if value is None:
        return list(default)
    if isinstance(value, str):
        return value.split()
    return list(value)


def _ip(ipip, *args):
    return _cmd_list(ipip.get("ip_cmd"), ["ip"]) + [str(a) for a in args]


def _sysctl(ipip, *args):
    return _cmd_list(ipip.get("sysctl_cmd"), ["sysctl"]) + [str(a) for a in args]


def _iptables(ipip, *args):
    return _cmd_list(ipip.get("iptables_cmd"), ["iptables"]) + [str(a) for a in args]


def _args(label, args):
    return " ".join(str(a) for a in args)


def parse_link_state(text):
    """Extract local/remote/mtu/up from `ip -d link show <link>` output."""
    info = {"local": None, "remote": None, "mtu": None, "exists": False,
            "up": False}
    if not text or not text.strip():
        return info
    info["exists"] = True
    m = __import__("re").search(r"local\s+(\S+)", text)
    if m:
        info["local"] = m.group(1)
    m = __import__("re").search(r"remote\s+(\S+)", text)
    if m:
        info["remote"] = m.group(1)
    m = __import__("re").search(r"\bmtu\s+(\d+)", text)
    if m:
        info["mtu"] = int(m.group(1))
    info["up"] = bool(__import__("re").search(r"<[^>]*\bUP\b[^>]*>", text)
                      or "state UP" in text)
    return info


def rule_spec_args(rule):
    args = []
    if rule.get("src"):
        args += ["from", rule["src"]]
    if rule.get("dst"):
        args += ["to", rule["dst"]]
    if rule.get("fwmark"):
        args += ["fwmark", str(rule["fwmark"])]
    if rule.get("table") is None:
        raise RuntimeError("ip rule requires table")
    args += ["table", str(rule["table"])]
    if rule.get("priority") is not None:
        args += ["priority", str(rule["priority"])]
    return args


def _rule_matches_summary(rule, rules_text):
    """Best-effort check whether an `ip rule` line already matches."""
    src = rule.get("src")
    table = rule.get("table")
    prio = rule.get("priority")
    for line in (rules_text or "").splitlines():
        if prio is not None and ("%s:" % prio) not in line:
            continue
        if src and ("from %s" % src) not in line:
            continue
        if table is not None and ("lookup %s" % table) not in line:
            continue
        if table is not None and ("lookup %s" % table) not in line:
            continue
        return True
    return False


def route_cmd_args(route, link):
    if not route.get("dst"):
        raise RuntimeError("ip route requires dst")
    args = ["replace", route["dst"]]
    dev = route.get("dev", link)
    if dev:
        args += ["dev", dev]
    if route.get("table") is not None:
        args += ["table", str(route["table"])]
    if route.get("metric") is not None:
        args += ["metric", str(route["metric"])]
    return args


def _route_present(route, route_text, link):
    dst = route["dst"]
    dev = route.get("dev", link)
    for line in (route_text or "").splitlines():
        parts = line.split()
        if not parts or parts[0] != dst:
            continue
        if dev and ("dev %s" % dev) not in line:
            continue
        return True
    return False


def iptables_rule_args(spec, include_target=True):
    if not spec.get("chain"):
        raise RuntimeError("iptables spec requires chain")
    chain = spec["chain"]
    match = []
    if spec.get("proto"):
        match += ["-p", str(spec["proto"])]
    if spec.get("source"):
        match += ["-s", str(spec["source"])]
    if spec.get("destination"):
        match += ["-d", str(spec["destination"])]
    if spec.get("in_interface"):
        match += ["-i", str(spec["in_interface"])]
    if spec.get("out_interface"):
        match += ["-o", str(spec["out_interface"])]
    if spec.get("extra"):
        match += [str(x) for x in spec["extra"]]
    target = spec.get("target", "")
    if include_target and target:
        match += target.split()
    return chain, match


def build_plan(config, role, runner=run_cmd):
    """Return (plan, state) where plan is list of dicts {cmd, undo, desc}."""
    ipip = config["ipip"]
    rc = get_role_config(config, role)
    link = rc["link"]
    local_ip = rc["local_ip"]
    remote_ip = rc["remote_ip"]
    mtu = int(rc.get("mtu", 1480))
    rp_filter = rc.get("rp_filter")
    plan = []
    state = {}

    cur_proc = runner(_ip(ipip, "-d", "link", "show", link), check=False)
    cur_text = cur_proc.stdout or ""
    state["link_before"] = cur_text.strip()
    cur = parse_link_state(cur_text)

    # Undo for link: restore previous link or remove a newly created one.
    if cur["exists"] and cur["local"] and cur["remote"]:
        old_add = _ip(ipip, "link", "add", link, "type", "ipip",
                      "local", cur["local"], "remote", cur["remote"])
        old_mtu = cur["mtu"] or 1480

        def link_restore():
            return [
                _ip(ipip, "link", "del", link),
                old_add,
                _ip(ipip, "link", "set", link, "up", "mtu", old_mtu),
            ]
    else:
        def link_restore():
            return [_ip(ipip, "link", "del", link)]

    link_matches = (cur["exists"] and cur["local"] == local_ip
                    and cur["remote"] == remote_ip)
    if not link_matches:
        plan.append({"cmd": _ip(ipip, "link", "del", link), "check": False,
                     "undo": None, "desc": "remove mismatched link"})
        plan.append({"cmd": _ip(ipip, "link", "add", link, "type", "ipip",
                                "local", local_ip, "remote", remote_ip),
                     "undo": link_restore, "desc": "create ipip link"})
    if not link_matches or cur["mtu"] != mtu or not cur["up"]:
        plan.append({"cmd": _ip(ipip, "link", "set", link, "up", "mtu", mtu),
                     "undo": (link_restore if not link_matches else None),
                     "desc": "bring link up and set mtu"})
    if not link_matches:
        # ensure undo attached once even if only link add happened
        for item in plan:
            if item["desc"] == "create ipip link":
                item["undo"] = link_restore

    # sysctls
    state["sysctl_before"] = {}
    if rp_filter is not None:
        for key in ("net.ipv4.conf.%s.rp_filter" % link,
                    "net.ipv4.conf.all.rp_filter"):
            cur_val_proc = runner(_sysctl(ipip, "-n", key), check=False)
            cur_val = (cur_val_proc.stdout or "").strip()
            state["sysctl_before"][key] = cur_val
            if cur_val != str(rp_filter):
                def make_undo(k=key, v=cur_val):
                    return lambda: [_sysctl(ipip, "-w", "%s=%s" % (k, v))] if v else []
                plan.append({
                    "cmd": _sysctl(ipip, "-w", "%s=%s" % (key, rp_filter)),
                    "undo": make_undo(), "desc": "set sysctl %s" % key})

    # rules
    rules_proc = runner(_ip(ipip, "rule", "show"), check=False)
    state["rules_before"] = (rules_proc.stdout or "").strip()
    for rule in rc.get("rules") or []:
        action = rule.get("action", "replace")
        args = rule_spec_args(rule)
        exists = _rule_matches_summary(rule, state["rules_before"])
        del_cmd = _ip(ipip, "rule", "del", *args)
        add_cmd = _ip(ipip, "rule", "add", *args)
        if action == "del":
            if exists:
                plan.append({"cmd": del_cmd, "check": False,
                             "undo": lambda c=add_cmd: [c], "desc": "delete policy rule"})
        elif action == "add":
            if not exists:
                plan.append({"cmd": add_cmd,
                             "undo": lambda c=del_cmd: [c],
                             "desc": "add policy rule"})
        else:  # replace
            if not exists:
                plan.append({"cmd": del_cmd, "check": False, "undo": None,
                             "desc": "clear stale policy rule"})
                plan.append({"cmd": add_cmd,
                             "undo": lambda c=del_cmd: [c],
                             "desc": "add policy rule"})

    # routes
    tables = sorted({str(r.get("table")) for r in (rc.get("routes") or [])
                     if r.get("table") is not None})
    state["routes_before"] = {}
    for table in tables:
        proc = runner(_ip(ipip, "route", "show", "table", table), check=False)
        state["routes_before"][table] = (proc.stdout or "").strip()
    default_routes_proc = runner(_ip(ipip, "route", "show"), check=False)
    state["routes_before"]["main"] = (default_routes_proc.stdout or "").strip()

    for route in rc.get("routes") or []:
        table = str(route["table"]) if route.get("table") is not None else "main"
        text = state["routes_before"].get(table, "")
        if _route_present(route, text, link):
            continue
        args = route_cmd_args(route, link)
        add_cmd = _ip(ipip, "route", *args)
        # Undo: delete the route we add (replace overwrites; keep simple).
        del_args = ["del", route["dst"]]
        if route.get("table") is not None:
            del_args += ["table", str(route["table"])]
        del_cmd = _ip(ipip, "route", *del_args)
        plan.append({"cmd": add_cmd, "undo": lambda c=del_cmd: [c],
                     "desc": "replace route %s" % route["dst"]})

    # iptables
    state["iptables_before"] = {}
    for spec in rc.get("iptables") or []:
        chain, match = iptables_rule_args(spec, include_target=True)
        chain2, match_no_target = iptables_rule_args(spec, include_target=False)
        check_cmd = _iptables(ipip, "-C", chain, *match)
        proc = runner(check_cmd, check=False)
        if proc.returncode == 0:
            continue
        pos = str(spec.get("position", 1))
        add_cmd = _iptables(ipip, "-I", chain, pos, *match)
        del_cmd = _iptables(ipip, "-D", chain, *match)
        plan.append({"cmd": add_cmd, "undo": lambda c=del_cmd: [c],
                     "desc": "insert iptables rule in %s" % chain})
    return plan, state


def _run_plan_item(ipip, item, runner, apply=True):
    if item.get("check", True) is False and not apply:
        return
    return runner(item["cmd"], check=item.get("check", True))


def verify_state(config, role, runner=run_cmd):
    """Read-only verification of the applied role state."""
    ipip = config["ipip"]
    rc = get_role_config(config, role)
    link = rc["link"]
    problems = []
    link_proc = runner(_ip(ipip, "-d", "link", "show", link), check=False)
    info = parse_link_state(link_proc.stdout or "")
    if not info["exists"]:
        problems.append("link %s missing" % link)
    else:
        if info["local"] != rc["local_ip"]:
            problems.append("link local %r != %r" % (info["local"], rc["local_ip"]))
        if info["remote"] != rc["remote_ip"]:
            problems.append("link remote %r != %r" % (info["remote"], rc["remote_ip"]))
        if rc.get("mtu") is not None and info["mtu"] != int(rc["mtu"]):
            problems.append("link mtu %r != %r" % (info["mtu"], rc["mtu"]))
        if not info["up"]:
            problems.append("link %s is not up" % link)
    if rc.get("rp_filter") is not None:
        for key in ("net.ipv4.conf.%s.rp_filter" % link,
                    "net.ipv4.conf.all.rp_filter"):
            proc = runner(_sysctl(ipip, "-n", key), check=False)
            if (proc.stdout or "").strip() != str(rc["rp_filter"]):
                problems.append("sysctl %s != %s" % (key, rc["rp_filter"]))
    rules_proc = runner(_ip(ipip, "rule", "show"), check=False)
    rules_text = rules_proc.stdout or ""
    for rule in rc.get("rules") or []:
        if rule.get("action") == "del":
            continue
        if not _rule_matches_summary(rule, rules_text):
            problems.append("rule missing: %s" % rule_spec_args(rule))
    for route in rc.get("routes") or []:
        if route.get("table") is not None:
            proc = runner(_ip(ipip, "route", "show", "table",
                              str(route["table"])), check=False)
            text = proc.stdout or ""
        else:
            proc = runner(_ip(ipip, "route", "show"), check=False)
            text = proc.stdout or ""
        if not _route_present(route, text, link):
            problems.append("route missing: %s" % route["dst"])
    for spec in rc.get("iptables") or []:
        chain, match = iptables_rule_args(spec, include_target=True)
        proc = runner(_iptables(ipip, "-C", chain, *match), check=False)
        if proc.returncode != 0:
            problems.append("iptables rule missing in %s" % chain)
    return problems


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


def run_apply(config, role, runner=run_cmd, out=print):
    ipip = config["ipip"]
    rc = get_role_config(config, role)
    ip_cmd = _cmd_list(ipip.get("ip_cmd"), ["ip"])
    modprobe = _cmd_list(ipip.get("modprobe_cmd"), ["modprobe"])
    module = ipip.get("module", "ipip")

    plan, state = build_plan(config, role, runner)
    out("role %s (%s): %d planned command(s)" % (
        role, rc.get("description", rc["link"]), len(plan)))
    for item in plan:
        out("  %s" % _args(item["desc"], item["cmd"]))
    if not plan:
        out("already converged")
        return {"role": role, "planned": 0, "applied": False, "rolled_back": False}

    lock_path = ipip.get("lock_file") or "/run/lock/yatterra-ipip.lock"
    backup_dir = ipip.get("backup_dir") or "/var/backups/yatterra-interconnect/ipip"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    with Lock(lock_path):
        bdir = Path(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        snap = bdir / ("%s-%s-%s.json" % (role, rc["link"], stamp))
        snap.write_text(json.dumps({
            "role": role, "ts": stamp, "config": rc,
            "link_before": state.get("link_before", ""),
            "rules_before": state.get("rules_before", ""),
            "routes_before": state.get("routes_before", {}),
            "sysctl_before": state.get("sysctl_before", {}),
            "plan": [_args(i["desc"], i["cmd"]) for i in plan],
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(snap, 0o600)

        executed = []
        try:
            if module:
                runner(modprobe + [str(module)], check=False)
            for item in plan:
                if item.get("check", True) is False:
                    runner(item["cmd"], check=False)
                else:
                    runner(item["cmd"], check=True)
                executed.append(item)
            problems = verify_state(config, role, runner)
            if problems:
                raise RuntimeError("verification failed: %s" % "; ".join(problems))
        except Exception:
            # best-effort rollback in reverse order
            for item in reversed(executed):
                undo = item.get("undo")
                if not undo:
                    continue
                try:
                    undo_cmds = undo() if callable(undo) else list(undo)
                    for cmd in undo_cmds:
                        runner(cmd, check=False)
                except Exception as exc:  # pragma: no cover
                    out("rollback warning: %s" % exc)
            raise
    out("applied %d command(s) for role %s" % (len(executed), role))
    return {"role": role, "planned": len(plan), "applied": True,
            "rolled_back": False, "backup": str(snap)}


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:] if __name__ == "__main__" else []
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config")
    ap.add_argument("--role", required=True)
    ap.add_argument("--check", action="store_true", help="dry-run (default)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)
    if args.check and args.apply:
        print("error: --check and --apply are mutually exclusive", file=sys.stderr)
        return 2
    try:
        cfg = load_config(resolve_config_path(args.config))
        get_role_config(cfg, args.role)
        if not args.apply:
            plan, _state = build_plan(cfg, args.role)
            print("role %s: %d planned command(s)" % (args.role, len(plan)))
            for item in plan:
                print("  would run: %s" % _args(item["desc"], item["cmd"]))
            if not plan:
                print("already converged")
            result = {"role": args.role, "planned": len(plan),
                      "applied": False,
                      "commands": [_args(i["desc"], i["cmd"]) for i in plan]}
        else:
            result = run_apply(cfg, args.role)
    except (RuntimeError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
