"""relay_nginx — 中继 nginx 托管段同步(通用 + 鲁棒)。

从 groups.py 抽出的通用层:不假设「组/23xxx」的业务语义。调用方提供
entry 列表(端口/上游/认证/兜底页)+ 目标主机配置,本模块负责:

  1. 冲突探测:跑 ``nginx -T`` 扫**全部** include 的 listen 端口,
     托管文件以外的占用块(如 conf.d 手工块)自动跳过并报告,
     不再依赖手维护的 YATTERRA_NGINX_SKIP_WEB_PORTS(仍保留为显式覆盖)。
  2. 生成:entry → server 块模板(TLS profile 可配)。
  3. 幂等剥离:managed 段 + 同 listen 段的旧块,用花括号平衡解析,
     不用 ``[^}]*?`` 正则(嵌套 location 的非缩进闭合会截断匹配)。
  4. 原子应用:tar/base64 过 stdin → 远端 ``nginx -t`` 失败即回滚,
     ``cat >`` 保 inode(bind-mount 的文件换 inode 不生效)。
  5. 瞬断重试:SSH 读写各重试一次。

所有入口返回 (ok, msg),从不 raise;msg 保留远端输出尾部便于报告。
"""

import os
import re
import time

# ── 托管段标记 ─────────────────────────────────────────────────
MARK_BEGIN = "# >>> yatterra web-ssl managed >>>"
MARK_END = "# <<< yatterra web-ssl managed <<<"

# 显式跳过的端口(手写块全权负责;与自动探测叠加)
SKIP_PORTS = frozenset(
    int(x) for x in os.environ.get("YATTERRA_NGINX_SKIP_WEB_PORTS", "").split(",")
    if x.strip().isdigit())

# ── TLS profile:与 2026-12-09 PQC 部署对齐(TLS1.3-only+MLKEM768)──
TLS_PROFILE = {
    "protocols": "TLSv1.3",
    "ecdh_curve": "X25519MLKEM768:X25519:secp256r1:secp384r1",
    "ciphers": ("ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:"
                "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:"
                "ECDHE-RSA-CHACHA20-POLY1305:ECDHE-RSA-AES128-GCM-SHA256"),
    "hsts": 'add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;',
}

# ── 配置对象(全部字段见 _default_cfg)──────────────────────────


def _default_cfg(cfg):
    c = {
        "host": None,              # remote_hosts.json 条目名
        "conf_path": None,         # 托管 server 块所在文件(会被整段重写)
        "htpasswd_path": None,     # auth_basic 用户文件
        "domain": "_",             # server_name
        "cert": None, "key": None,
        "listen_re": r"23\d{3}|24000",  # 本集群拥有的 listen 端口集(正则)
        "inner_off": None,         # 兜底页上游端口(pod-offline)
        "begin": MARK_BEGIN, "end": MARK_END,
        "tls": TLS_PROFILE,
        "ssh_retries": 1,          # SSH 瞬断重试次数
        "test_timeout": 60,
    }
    c.update(cfg or {})
    return c


# ── 解析工具 ───────────────────────────────────────────────────


def server_block_spans(conf):
    """花括号平衡地找出所有顶层 ``server { ... }`` 块的 (start, end) span。

    正则 ``server\\s*\\{[^}]*?...`` 会在嵌套 location 的非缩进 ``}`` 处截断,
    产生半截块——剥离函数留下残块,nginx -t 直接 emerg。这里逐字符走,
    跳过引号字符串内的括号,数到平衡为止。yield (start, end_exclusive)。
    """
    n = len(conf)
    i = 0
    while True:
        m = re.compile(r"(?<![\w-])server\s*\{").search(conf, i)
        if not m:
            return
        depth = 1
        j = m.end()
        while j < n and depth:
            ch = conf[j]
            if ch in "\"'":
                q = ch
                j += 1
                while j < n and conf[j] != q:
                    j += 2 if conf[j] == "\\" else 1
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            j += 1
        yield m.start(), j
        i = j


def block_listens(conf):
    """文本里出现的 listen 端口集合(任意 listen,含非 ssl)。"""
    return {int(x) for x in re.findall(r"listen\s+(?:\[::\]:)?(\d+)", conf)}


def fleet_ports(cfg):
    """配置里 listen_re 匹配的端口(int 形式)。"""
    return cfg["listen_re"]


def _is_fleet_port(port, cfg):
    return re.fullmatch(cfg["listen_re"], str(port)) is not None


def strip_managed(conf, cfg):
    """幂等清场:删 managed 标记段 + 所有 listen 落在集群端口域的 server 块。

    返回 (new_conf, removed_count)。"""
    begin, end = cfg["begin"], cfg["end"]
    if begin in conf and end in conf:
        conf = conf.split(begin)[0].rstrip() + "\n\n" + conf.split(end, 1)[1].lstrip("\n")
    out = []
    removed = 0
    last = 0
    for start, stop in server_block_spans(conf):
        block = conf[start:stop]
        if any(_is_fleet_port(p, cfg) for p in block_listens(block)):
            out.append(conf[last:start])
            last = stop
            removed += 1
    out.append(conf[last:])
    return "".join(out).rstrip() + "\n", removed


# ── 生成 ───────────────────────────────────────────────────────


def render_server_block(entry, cfg):
    """entry → server 块。

    entry: {port:int, inner:int, auth_user:str|None, group:str|None}
      - port   公网 listen 端口
      - inner  中继本地上游端口(proxy_pass 127.0.0.1:<inner>)
      - auth_user  非空 → auth_basic(htpasswd 里须有同名条目)
      - group  非空 → 502/503/504 时兜底到 /pod-offline?g=<group>
    """
    import urllib.parse
    cfg = _default_cfg(cfg)
    port, inner = int(entry["port"]), int(entry["inner"])
    tls = cfg["tls"]
    auth = ""
    if entry.get("auth_user"):
        auth = (f'        auth_basic "yatterra ({entry["auth_user"]})";\n'
                f'        auth_basic_user_file {cfg["htpasswd_path"]};\n')
    off_err, off_loc = "", ""
    if entry.get("group"):
        off_err = ("        proxy_intercept_errors on;\n"
                   "        error_page 502 503 504 = /__yatterra_off;\n")
        gq = urllib.parse.quote(str(entry["group"]), safe="")
        # NB: prefix location(= /…)可带 URI+query;named location 不行。
        # proxy_method GET 让 POST 落兜底页时不 405。
        off_loc = f"""
    location = /__yatterra_off {{
        proxy_method GET;
        proxy_pass http://127.0.0.1:{cfg['inner_off']}/pod-offline?g={gq};
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }}"""
    return f"""server {{
    listen {port} ssl;
    listen [::]:{port} ssl;
    server_name {cfg['domain']};
    ssl_certificate     {cfg['cert']};
    ssl_certificate_key {cfg['key']};
    ssl_protocols {tls['protocols']};
    ssl_ecdh_curve {tls['ecdh_curve']};
    ssl_ciphers {tls['ciphers']};
    {tls['hsts']}
    ssl_session_cache shared:SSL:10m;
    location / {{
{auth}{off_err}        proxy_pass http://127.0.0.1:{inner};
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }}{off_loc}
}}"""


def managed_section(entries, cfg):
    return "\n\n".join([cfg["begin"]] +
                       [render_server_block(e, cfg) for e in entries] +
                       [cfg["end"]])


def normalize_entries(entries, cfg, occupied):
    """去重 + 校验 + 冲突过滤。

    返回 (kept, problems:[str])。端口重复(状态文件脏)时先到先得,
    冲突端口(托管文件以外被手写块占用)跳过——跳过优于整场回滚:
    其余组照常上线,问题留在 msg 里可见。
    """
    seen = {}
    problems = []
    for e in entries:
        try:
            port = int(e["port"])
        except (TypeError, ValueError):
            problems.append(f"非法端口 {e.get('port')!r}({e.get('group', e)})")
            continue
        if not _is_fleet_port(port, cfg):
            problems.append(f"端口 {port} 不在托管域 {cfg['listen_re']}")
            continue
        if port in seen:
            problems.append(f"端口 {port} 重复({seen[port]['group']} 与 {e.get('group')})")
            continue
        if port in SKIP_PORTS or port in occupied:
            problems.append(f"端口 {port} 被占用,跳过({e.get('group')})")
            continue
        seen[port] = e
    return list(seen.values()), problems


# ── 远端探测/应用 ──────────────────────────────────────────────


def _run_retry(host, command, cfg, **kw):
    """remote_hosts.run_remote + 瞬断重试。返回 (ok, out)。"""
    import remote_hosts
    attempts = 1 + int(cfg.get("ssh_retries", 1))
    last = ""
    for i in range(attempts):
        try:
            ok, out = remote_hosts.run_remote(host, command, **kw)
            if ok:
                return True, out
            last = out
        except Exception as e:
            last = f"[远程执行异常: {e!r}]"
        if i + 1 < attempts:
            time.sleep(1.5)
    return False, last


def discover_occupied(cfg):
    """``nginx -T`` 扫全量配置,找托管文件以外占用的集群端口。

    这是通用冲突探测:手写 conf.d 块(如 word-garden-23074)不需要登记
    到任何 skip 列表。两个坑都在远端脚本里处理:

    * ``nginx -T`` 报的是**加载路径**(sites-enabled 符号链接),与配置里
      的 sites-available 字符串不等——不 resolve 成真实路径,自己的托管
      块会被误判成"占用"。脚本顺带 ``readlink -f`` 每个 include 文件;
    * belt-and-suspenders:全量 dump 先剥掉 managed 标记段再数端口。

    ``nginx -T`` 失败(权限/未装)→ 退回只扫托管文件自身,探测降级但
    同步照常。返回 (occupied:set[int], degraded:bool)。
    """
    import shlex
    own = str(cfg["conf_path"])
    script = f"""T=/tmp/.yt-ngxt-$; nginx -T > $T 2>&1 || {{ echo NGINXTFAIL; tail -5 $T; rm -f $T; exit 0; }}
cat $T
echo '##YTPATHS##'
readlink -f {shlex.quote(own)}
sed -n 's/^# configuration file \\(.*\\):$/\\1/p' $T | sort -u | while read p; do
  echo "$p -> $(readlink -f "$p")"
done
rm -f $T"""
    ok, out = _run_retry(cfg["host"], script, cfg, sudo=True,
                         timeout=cfg.get("test_timeout"))
    occupied = set()
    if not ok or "NGINXTFAIL" in out or "##YTPATHS##" not in out:
        # 降级:至少把托管文件里非托管块的 listen 找出来
        ok2, conf = _run_retry(cfg["host"], f"cat {own}", cfg, sudo=True, timeout=20)
        if ok2:
            stripped, _ = strip_managed(conf, cfg)
            occupied = {p for p in block_listens(stripped) if _is_fleet_port(p, cfg)}
        return occupied, True
    dump, _sep, paths = out.partition("##YTPATHS##")
    lines = [l.strip() for l in paths.splitlines() if "->" in l]
    real = dict(tuple(l.split("->", 1)) for l in lines)
    # 里面没有符号链接歧义时映射退化为恒等,不影响
    real.setdefault(own, own)
    real[own] = real.get(own, own).strip()
    # belt-and-suspenders:先剥 managed 标记段(只可能出现在托管文件里)
    if cfg["begin"] in dump and cfg["end"] in dump:
        dump = (dump.split(cfg["begin"])[0]
                + "/* managed-stripped */"
                + dump.split(cfg["end"], 1)[1])
    for chunk in dump.split("# configuration file ")[1:]:
        path = chunk.split(":", 1)[0].strip()
        # 配置里给的可能就是真实路径;readlink 表里有的用真实路径比
        if real.get(path, path).strip() == real[own]:
            continue
        occupied |= {p for p in block_listens(chunk) if _is_fleet_port(p, cfg)}
    return occupied, False


_APPLY_SCRIPT = r"""set -u
TB=__BASE__
D=__BASE__.d
rm -rf "$D"; mkdir -p "$D" || { echo MKDIRFAIL; exit 2; }
tar xzf "$TB.tgz" -C "$D" || { echo TARFAIL; rm -rf "$D" "$TB.tgz"; exit 2; }
CONF=__CONF__
HP=__HP__
cp -a "$CONF" "$D/old.conf" || { echo BACKUPFAIL; rm -rf "$D" "$TB.tgz"; exit 2; }
pre_ok=0
nginx -t > "$D/pre.log" 2>&1 || pre_ok=1
if [ -f "$D/htpasswd" ]; then
  if [ -f "$HP" ]; then cp -a "$HP" "$D/old.htpasswd"; fi
  cat "$D/htpasswd" > "$HP"
fi
cat "$D/https-web.conf" > "$CONF"
restore() {
  cat "$D/old.conf" > "$CONF"
  if [ -f "$D/old.htpasswd" ]; then cat "$D/old.htpasswd" > "$HP"; fi
}
if nginx -t > "$D/t.log" 2>&1; then
  if nginx -s reload > "$D/r.log" 2>&1; then
    rm -rf "$D" "$TB.tgz"
    echo "APPLIED conf=$(wc -c < "$CONF") hp=$(wc -c < "$HP" 2>/dev/null || echo 0)"
    exit 0
  fi
  restore
  nginx -t >/dev/null 2>&1
  echo RELOADFAIL
  tail -n 8 "$D/r.log"
  rm -rf "$D" "$TB.tgz"
  exit 3
fi
restore
nginx -t >/dev/null 2>&1
echo "TESTFAIL pre_test_failed=$pre_ok"
tail -n 20 "$D/t.log"
rm -rf "$D" "$TB.tgz"
exit 1
"""


def _apply_script(base, conf_path, hp_path):
    import shlex
    return (_APPLY_SCRIPT
            .replace("__BASE__", shlex.quote(base))
            .replace("__CONF__", shlex.quote(conf_path))
            .replace("__HP__", shlex.quote(hp_path)))


_SPLIT_MARK = "#__yatterra_conf_split__#"


def sync(entries, cfg, htpasswd=""):
    """全流程:探测冲突 → 归一 entries → 生成 → diff 快路径 → 原子应用。

    返回 (ok, msg)。ok=False 时远端配置保证未动(或已回滚);
    有端口被跳过时 ok 仍为 True,msg 里列出(其余端口须照常上线)。
    """
    import base64
    import io
    import secrets
    import tarfile
    import remote_hosts

    cfg = _default_cfg(cfg)
    occupied, degraded = discover_occupied(cfg)
    kept, problems = normalize_entries(entries, cfg, occupied)
    if not kept:
        return False, "没有可生成的条目: " + "; ".join(problems) if problems \
            else "没有可生成的条目"

    section = managed_section(kept, cfg)

    ok, out = _run_retry(
        cfg["host"],
        # NB: 标记要加引号——以 '#' 开头,不加引号是 shell 注释,
        # split 永远不发生(htpasswd 读回恒空,每次都全量重放)。
        f"cat {cfg['conf_path']}; echo '{_SPLIT_MARK}'; cat {cfg['htpasswd_path']} 2>/dev/null; :",
        cfg, sudo=True, timeout=20)
    if not ok:
        return False, f"读远程 nginx 配置失败: {out.strip()[-400:]}"
    pre, _sep, post = out.partition(_SPLIT_MARK)
    old = pre
    old_hp = post[1:] if post.startswith("\n") else post

    new, removed = strip_managed(old, cfg)
    m = re.search(r"^\s*server\s*\{", new, re.MULTILINE)
    if m:
        new = new[:m.start()] + section + "\n\n" + new[m.start():]
    else:
        new = new.rstrip() + "\n\n" + section + "\n"

    if new == old and htpasswd == old_hp:
        msg = "无变化"
        if problems:
            msg += ";跳过: " + "; ".join(problems)
        return True, msg

    # 一个 tar.gz,base64 过 stdin:放命令行会在几百组后撞 MAX_ARG_STRLEN;
    # sudo 占用 stdin(喂密码),payload 也不能直接当 stdin。
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for fname, text in (("https-web.conf", new), ("htpasswd", htpasswd)):
            if not text:
                continue
            data = text.encode()
            ti = tarfile.TarInfo(fname)
            ti.size = len(data)
            ti.mode = 0o644
            ti.mtime = int(time.time())
            tf.addfile(ti, io.BytesIO(data))
    payload = base64.b64encode(buf.getvalue()).decode()
    base = "/tmp/.yt-ngx-" + secrets.token_hex(8)

    try:
        ok, out = _run_retry(cfg["host"], f"umask 077; base64 -d > {base}.tgz",
                             cfg, sudo=False, timeout=30, stdin_data=payload)
        if not ok:
            return False, f"推送 nginx 配置失败: {out.strip()[-400:]}"
        ok, out = _run_retry(cfg["host"],
                             _apply_script(base, cfg["conf_path"], cfg["htpasswd_path"]),
                             cfg, sudo=True, timeout=cfg["test_timeout"])
    except Exception as e:
        return False, f"同步远程 nginx 配置异常: {e}"

    body = (out or "").strip()
    tail_note = (";跳过: " + "; ".join(problems)) if problems else ""
    if degraded:
        tail_note += ";冲突探测降级(nginx -T 不可用)"
    if ok and "APPLIED" in body:
        detail = next((l for l in body.splitlines() if l.startswith("APPLIED")), "APPLIED")
        return True, f"已应用并 reload({detail}{tail_note})"
    remote_hosts.run_remote(cfg["host"], f"rm -f {base}.tgz", sudo=False, timeout=10)
    if "TESTFAIL" in body:
        return False, f"nginx -t 失败,已回滚: {body[-500:]}"
    if "RELOADFAIL" in body:
        return False, f"nginx reload 失败,已回滚: {body[-500:]}"
    return False, f"nginx 同步失败: {body[-500:] or '无输出'}"
