"""node_join — 一条命令加节点 / 建组的 CLI(类似 tailscale join 的体验)。

用法(root 运行,因为要写 remote_hosts.json / nodes.json 和读 k3s node-token):

  sudo python3 /opt/yatterra/web/node_join.py add-node NAME \\
      --host 172.16.156.13 [--port 22] [--user sse] [--password P] \\
      [--kind auto|cpu|gpu|unified] [--arch auto] [--mounts /,/data] \\
      [--no-taint] [--server https://IP:6443] [--check]

  sudo python3 /opt/yatterra/web/node_join.py add-group NAME \\
      [--node auto|wz8|spark|...] [--gpus 0,1] [--cpu 8] [--mem 16] \\
      [--storage 100] [--image IMG] [--type cpu|gpu] [--creator mony] [--check]

add-node 做的事(apply 模式):
  1. SSH 探测(uname/nvidia-smi)→ 确定 arch 与实际 GPU 数;
  2. remote_hosts.json 追加同名条目(fleet 采样 15s 内自动跟进);
  3. nodes.json 写入 profile(arch/gpu_ids/ssh_host/disk_mounts);
  4. 远端安装 k3s agent 并加入本集群(--node-name NAME);
  5. 等 Ready 后打 yatterra/node=NAME 标签 + yatterra/dedicated 污点;
  6. 之后 node_label_sync 每 5 分钟自动维护 gpu.count 标签与 gpu_ids。

--check 只打印计划,不改任何东西。GPU 库存不用手填:探测几分钟后
label-sync 会把注入用的 gpu_ids 对齐到真实卡数。
"""
import argparse
import json
import os
import subprocess
import sys
import time

import fleet_monitor
import node_install
import siteconf

# 平台节点对 agent 暴露的 API 地址(kubectl config 里是 127.0.0.1,远端不可达)。
DEFAULT_SERVER = "https://172.16.156.28:6443"
TOKEN_PATH = "/var/lib/rancher/k3s/server/node-token"
READY_TIMEOUT = 300


def _run(cmd, timeout=60, stdin_data=None, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           input=stdin_data, env=env)
        return r.returncode == 0, (r.stdout or ""), (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", str(exc)


def _ssh_probe(host, port, user, password):
    """远端 uname/nvidia-smi 探测。返回 (ok, {arch, gpu_count})。"""
    env = os.environ.copy()
    env["SSHPASS"] = password
    cmd = ["sshpass", "-e", "ssh", "-o", "ConnectTimeout=8",
           "-o", "StrictHostKeyChecking=accept-new", "-p", str(port),
           f"{user}@{host}",
           "printf 'ARCH=%s\\n' \"$(uname -m)\"; "
           "if command -v nvidia-smi >/dev/null 2>&1 && "
           "nvidia-smi -L >/dev/null 2>&1; then "
           "printf 'GPUS=%s\\n' \"$(nvidia-smi -L | wc -l)\"; else printf 'GPUS=0\\n'; fi"]
    ok, out, err = _run(cmd, timeout=30, env=env)
    if not ok:
        return False, {"error": err.strip()[:300] or out.strip()[:300]}
    info = {"arch": "amd64", "gpu_count": 0}
    for line in out.splitlines():
        if line.startswith("ARCH="):
            info["arch"] = {"x86_64": "amd64", "aarch64": "arm64"}.get(
                line.split("=", 1)[1].strip(), "amd64")
        elif line.startswith("GPUS="):
            try:
                info["gpu_count"] = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
    return True, info


def _write_json(path, data):
    """写 JSON,保留原文件的属主( remote_hosts.json 归 sse)。"""
    import pwd
    owner = None
    try:
        st = os.stat(path)
        owner = (st.st_uid, st.st_gid)
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    if owner:
        os.chown(tmp, *owner)
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _load_env_file(path="/opt/yatterra/.env"):
    """把 .env 的 KEY=VALUE 合进 os.environ(不覆盖已有值)。"""
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def cmd_add_node(args):
    kind = args.kind
    if kind == "auto":
        kind = "cpu"  # 先占位,探测后按卡数改判
    plan = mounts = [m for m in args.mounts.split(",") if m.strip()] or ["/"]
    plan = node_install.plan_node(args.name, kind, mounts, args.host,
                                  arch=None if args.arch == "auto" else args.arch,
                                  user=args.user, port=args.port)
    print(f"[plan] 节点 {plan['name']} @ {args.user}@{args.host}:{args.port}")

    ok, info = _ssh_probe(args.host, args.port, args.user, args.password)
    if not ok:
        print(f"[probe] SSH 探测失败: {info.get('error')}")
        return 2
    if args.kind == "auto":
        kind = "gpu" if info["gpu_count"] > 0 else "cpu"
        plan = mounts = [m for m in args.mounts.split(",") if m.strip()] or ["/"]
    plan = node_install.plan_node(args.name, kind, mounts, args.host,
                                      arch=None if args.arch == "auto" else args.arch,
                                      user=args.user, port=args.port)
    if args.arch == "auto":
        plan["profile"]["arch"] = info["arch"]
    plan["profile"]["gpu_ids"] = list(range(info["gpu_count"]))
    print(f"[probe] arch={info['arch']} gpus={info['gpu_count']} → kind={kind}")
    if args.check:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0

    # 1. remote_hosts.json
    rh_path = siteconf.path("remote_hosts.json")
    with open(rh_path) as stream:
        hosts = json.load(stream)
    if any(h.get("name") == args.name for h in hosts):
        print(f"[skip] remote_hosts.json 已有 {args.name}")
    else:
        hosts.append({"name": args.name, "desc": f"{args.name} ({args.host}) — yatterra agent",
                      "host": args.host, "port": args.port, "user": args.user,
                      "password": args.password, "sudo_password": args.sudo_password})
        _write_json(rh_path, hosts)
        print(f"[ok] remote_hosts.json += {args.name}")

    # 2. nodes.json profile
    import nodes
    nodes.update_profiles({args.name: plan["profile"]})
    print(f"[ok] nodes.json profile gpu_ids={plan['profile']['gpu_ids']}")

    # 3. k3s agent join
    try:
        token = open(TOKEN_PATH).read().strip()
    except OSError:
        print(f"[fail] 读不到 {TOKEN_PATH}(须 root 运行)")
        return 2
    join = ("curl -sfL https://get.k3s.io | sh -s - agent "
            f"--server {args.server} --token {token} --node-name {args.name}")
    print(f"[join] 在远端安装 k3s agent …")
    env = os.environ.copy()
    env["SSHPASS"] = args.password
    ok, out, err = _run(["sshpass", "-e", "ssh", "-o", "ConnectTimeout=8",
                         "-o", "StrictHostKeyChecking=accept-new", "-p", str(args.port),
                         f"{args.user}@{args.host}", join], timeout=600, env=env)
    if not ok:
        print("[fail] k3s agent 安装/加入失败(远端须能访问平台 6443 与公网):")
        print((err or out)[-800:])
        return 2
    print("[ok] agent 安装完成,等待节点 Ready …")

    # 4. 等 Ready 并打标签
    deadline = time.time() + READY_TIMEOUT
    while time.time() < deadline:
        ok, out, _ = _run(["kubectl", "get", "node", args.name,
                           "-o", "jsonpath={.status.conditions[?(@.type=='Ready')].status}"],
                          timeout=20)
        if ok and out.strip() == "True":
            break
        time.sleep(10)
    else:
        print(f"[fail] {READY_TIMEOUT}s 内 {args.name} 未 Ready;kubectl describe node {args.name} 看原因")
        return 2
    _run(["kubectl", "label", "node", args.name,
          f"yatterra/node={args.name}", "--overwrite"], timeout=20)
    if args.taint:
        _run(["kubectl", "taint", "node", args.name,
              f"yatterra/dedicated={args.name}:NoSchedule", "--overwrite"], timeout=20)
    print(f"[ok] 节点 {args.name} 已就绪并注册"
          + ("(已打 yatterra/dedicated 污点)" if args.taint else ""))
    print("[next] fleet 采样 15s 内跟进;node_label_sync 5 分钟内自动写 gpu.count/gpu_ids。")
    return 0


def cmd_add_group(args):
    _load_env_file()
    import groups
    gpus = ([int(x) for x in args.gpus.split(",") if x.strip()] if args.gpus else None)
    if args.check:
        print(f"[plan] create_group name={args.name} node={args.node} gpus={gpus} "
              f"cpu={args.cpu} mem={args.mem} storage={args.storage} type={args.type} "
              f"image={args.image or '(默认)'}")
        print(f"[plan] 可用节点: {', '.join(__import__('nodes').names())}")
        return 0
    g = groups.create_group(name=args.name, gpus=gpus, cpu=args.cpu, mem=args.mem,
                            storage=args.storage, creator=args.creator, type=args.type,
                            node=args.node, image=args.image)
    print(f"[ok] 组 {g['name']} 已创建并部署:")
    for key in ("node", "gpus", "ssh_nodeport", "web_nodeport", "ssh_public", "web_public"):
        print(f"       {key:12s} {g.get(key)}")
    print(f"       password     {g.get('password')}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    pn = sub.add_parser("add-node", help="把一台机器加入集群与 fleet")
    pn.add_argument("name")
    pn.add_argument("--host", required=True)
    pn.add_argument("--port", type=int, default=22)
    pn.add_argument("--user", default="sse")
    pn.add_argument("--password", default="041104")
    pn.add_argument("--sudo-password", dest="sudo_password", default=None)
    pn.add_argument("--kind", default="auto", choices=["auto", "cpu", "gpu", "unified"])
    pn.add_argument("--arch", default="auto")
    pn.add_argument("--mounts", default="/")
    pn.add_argument("--taint", dest="taint", action=argparse.BooleanOptionalAction, default=True)
    pn.add_argument("--server", default=DEFAULT_SERVER)
    pn.add_argument("--check", action="store_true")
    pn.set_defaults(func=cmd_add_node)

    pg = sub.add_parser("add-group", help="在平台上建一个新组(包装 create_group)")
    pg.add_argument("name")
    pg.add_argument("--node", default="auto")
    pg.add_argument("--gpus", default=None, help="如 0,1")
    pg.add_argument("--cpu", type=int, default=None)
    pg.add_argument("--mem", type=int, default=None)
    pg.add_argument("--storage", type=int, default=None)
    pg.add_argument("--image", default=None)
    pg.add_argument("--type", default=None)
    pg.add_argument("--creator", default=os.environ.get("USER") or "cli")
    pg.add_argument("--check", action="store_true")
    pg.set_defaults(func=cmd_add_group)

    args = parser.parse_args()
    if hasattr(args, "sudo_password"):
        args.sudo_password = args.sudo_password or args.password
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
