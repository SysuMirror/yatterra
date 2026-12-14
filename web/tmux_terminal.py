"""Safe argv-only tmux transport over kubectl PTYs.

User-controlled values are positional parameters to a fixed shell script,
never interpolated into shell source.  Commands without a PTY use the existing
groups.kubectl; attachment uses Popen with stdin/stdout connected to a PTY.
"""
import codecs
import os
import pty
import re
import subprocess
import threading
import time

import groups
from terminal_registry import TerminalError

TMUX_DIR = "/home/cloud/.local/share/yatterra/tmux"
INSTALL_HINT = "apt-get update && apt-get install -y tmux"
_NAME_RE = re.compile(r"^yt_t_[0-9a-f]{32}$")
_SOCK_RE = re.compile(r"^(shared\.sock|u-[0-9a-f]{24}\.sock)$")


def validate_tmux_name(name):
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise TerminalError("BAD_TERMINAL", "非法 tmux 会话名")
    return name


def validate_socket(key):
    if not isinstance(key, str) or not _SOCK_RE.fullmatch(key):
        raise TerminalError("BAD_TERMINAL", "非法 tmux socket")
    return key


def _check_row(row):
    validate_tmux_name(row["tmux_name"])
    validate_socket(row["socket_key"])
    if row["scope"] not in ("personal", "shared"):
        raise TerminalError("BAD_TERMINAL", "非法 scope")


class TmuxBackend:
    # Remote hosts can override the execution context without duplicating the
    # tmux command implementations below.
    run_as = "runuser -u cloud -- "
    home = "/home/cloud"

    def __init__(self, runner=None, uid_getter=None, status_getter=None,
                 popen=None, capability_ttl=60, list_ttl=2):
        self.runner = runner or groups.kubectl
        self.uid_getter = uid_getter or self._pod_uid
        self.status_getter = status_getter or groups.pod_status
        self.popen = popen or subprocess.Popen
        self.capability_ttl = capability_ttl
        self.list_ttl = list_ttl
        self._cap = {}
        self._lists = {}
        self._pod_cache = {}
        self._pod_names = {}
        self._lock = threading.Lock()

    def _pod(self, pod):
        now = time.monotonic()
        with self._lock:
            hit = self._pod_names.get(pod)
            if hit and now - hit[0] < 5:
                return hit[1]
        r = self.runner("get", "pod", "-l", f"app=group-{pod}",
                        "-o", "jsonpath={.items[0].metadata.name}", check=False)
        if r.returncode or not r.stdout.strip():
            raise TerminalError("POD_NOT_RUNNING", "Pod 未运行或不存在", 409)
        name = r.stdout.strip()
        with self._lock:
            self._pod_names[pod] = (now, name)
        return name

    def _pod_uid(self, pod):
        # Resolve name and UID in one API call and briefly reuse the result.
        # Pod UID changes on recreation, so this cache is deliberately short.
        now = time.monotonic()
        with self._lock:
            hit = self._pod_cache.get(pod)
            if hit and now - hit[0] < 5:
                return hit[1]
        r = self.runner("get", "pod", "-l", f"app=group-{pod}",
                        '-o', 'jsonpath={.items[0].metadata.name}{"\\t"}{.items[0].metadata.uid}',
                        check=False)
        value = r.stdout.strip() if r.returncode == 0 else ""
        if "\t" not in value:
            raise TerminalError("POD_NOT_RUNNING", "Pod 未运行或不存在", 409)
        name, value = value.rsplit("\t", 1)
        with self._lock:
            self._pod_cache[pod] = (now, value)
            self._pod_names[pod] = (now, name)
        return value

    def pod_uid(self, pod):
        # The UID lookup itself proves the Pod exists; a separate batch status
        # query adds a full kubectl round-trip without improving that check.
        return self.uid_getter(pod)

    def _argv(self, pod, row, script, *params, tty=False):
        _check_row(row)
        name = self._pod(pod)
        args = ["kubectl", "-n", groups.NS, "exec"]
        if tty:
            args += ["-i", "-t"]
        # sh -c receives the socket and name as $1/$2; even malicious values
        # cannot become shell grammar.  exec avoids an extra shell in the chain.
        args += [name, "--", "env", "TERM=xterm-256color", "COLORTERM=truecolor",
                 "LANG=C.UTF-8", "LC_ALL=C.UTF-8",
                 "sh", "-c", script, "yt-tmux", row["socket_key"], row["tmux_name"], *params]
        return args

    def _fixed(self, pod, row, command, *params, tty=False):
        configure_body = (
            "tmux -S \"$1\" "
            "set-option -t \"$2\" status off \\; "
            "set-option -t \"$2\" focus-events on \\; "
            "set-option -t \"$2\" extended-keys on \\; "
            "set-option -t \"$2\" base-index 1 \\; "
            "set-option -t \"$2\" mouse off \\; "
            "set-option -t \"$2\" automatic-rename off \\; "
            "set-option -t \"$2\" visual-bell off \\; "
            "set-option -t \"$2\" remain-on-exit off \\; "
            "set-option -w -t \"$2\" history-limit 10000 \\; "
            "set-option -w -t \"$2\" pane-base-index 1 \\; "
            "set-option -t \"$2\" set-clipboard on \\; "
            "set-option -t \"$2\" allow-passthrough on")
        capture_body = (
            "geometry=$(tmux -S \"$1\" display-message -p -t \"$2\" \"#{cursor_x}\\t#{cursor_y}\\t#{alternate_on}\\t#{pane_height}\") || exit $?; "
            "printf \"%s\\n\" \"$geometry\"; "
            "case \"$geometry\" in *\"\\t1\\t\"*) flag=-a;; *) flag=;; esac; "
            "tmux -S \"$1\" capture-pane -p -e $flag -t \"$2\" || exit $?; "
            "printf \"\\036\"; tmux -S \"$1\" capture-pane -p -e -S -10000 -t \"$2\"")
        scripts = {
            "ensure": "exec runuser -u cloud -- mkdir -p " + TMUX_DIR + " && exec runuser -u cloud -- chmod 700 " + TMUX_DIR,
            "cap": "exec runuser -u cloud -- tmux -V",
            "has": "exec runuser -u cloud -- tmux -S \"$1\" has-session -t \"$2\"",
            "list": "exec runuser -u cloud -- tmux -S \"$1\" list-sessions -F \"#{session_id}\t#{session_name}\t#{session_created}\t#{session_attached}\"",
            "new": "exec runuser -u cloud -- sh -c '"
                "tmux -S \"$1\" new-session -d -s \"$2\" -c /home/cloud -x 80 -y 24 -e LANG=C.UTF-8 -e LC_ALL=C.UTF-8 && "
                "tmux -S \"$1\" set-option -t \"$2\" status off' yt-new \"$1\" \"$2\"",
            "prepare": "exec runuser -u cloud -- sh -c '"
                "mkdir -p " + TMUX_DIR + " && chmod 700 " + TMUX_DIR + " && tmux -V >/dev/null || exit $?; "
                "tmux -S \"$1\" new-session -d -s \"$2\" -c /home/cloud -x 80 -y 24 -e LANG=C.UTF-8 -e LC_ALL=C.UTF-8 || exit $?; " +
                configure_body + "' yt-prepare \"$1\" \"$2\"",
            "configure": "exec runuser -u cloud -- sh -c '" + configure_body + "' yt-configure \"$1\" \"$2\"",
            "hide_status": "exec runuser -u cloud -- tmux -S \"$1\" set-option -t \"$2\" status off",
            "rename": "exec runuser -u cloud -- tmux -S \"$1\" rename-session -t \"$2\" \"$3\"",
            "kill": "exec runuser -u cloud -- tmux -S \"$1\" kill-session -t \"$2\"",
            # Capture screen geometry and both screen buffers.  A plain text
            # capture cannot restore fullscreen TUIs: they rely on absolute
            # cursor positioning and the alternate screen, not sequential text.
            "capture": "exec runuser -u cloud -- sh -c '" + capture_body + "' yt-screen \"$1\" \"$2\"",
            "restore": "exec runuser -u cloud -- sh -c '" + configure_body + "; " + capture_body + "' yt-restore \"$1\" \"$2\"",
            "attach": "exec runuser -u cloud -- sh -c '"
                "tmux -S \"$1\" set-option -t \"$2\" status off && "
                "exec tmux -S \"$1\" attach-session -t \"$2\"' yt-attach \"$1\" \"$2\"",
            "resize": "exec runuser -u cloud -- tmux -S \"$1\" resize-window -t \"$2\" -x \"$3\" -y \"$4\"",
        }
        scripts = {key: value.replace("runuser -u cloud -- ", self.run_as).replace("/home/cloud", self.home)
                   for key, value in scripts.items()}
        # Nested sh -c scripts have their own $1/$2.  Expand the path only
        # in the outer positional arguments, never inside the inner script.
        nested = {"new": "yt-new", "configure": "yt-configure", "capture": "yt-screen",
                  "attach": "yt-attach", "prepare": "yt-prepare", "restore": "yt-restore"}
        if command in nested:
            marker = nested[command] + ' "$1" "$2"'
            scripts[command] = scripts[command].replace(marker, nested[command] + ' "' + TMUX_DIR + '/$1" "$2"')
        elif command != "ensure" and command != "cap":
            scripts[command] = scripts[command].replace('"$1"', '"' + TMUX_DIR + '/$1"')
        return self._argv(pod, row, scripts[command], *params, tty=tty)

    def _exec_args(self, args):
        return args[3:]

    def _remote(self, pod, row, command, *params, timeout=10):
        try:
            # Read-only probes tolerate one transient kubectl/API hiccup. Never
            # retry mutations: a lost response does not prove they did not run.
            attempts = 2 if command in {"cap", "list", "has", "capture", "restore"} else 1
            for attempt in range(attempts):
                result = self.runner(*self._exec_args(self._fixed(pod, row, command, *params)), check=False, timeout=timeout)
                if result.returncode == 0 or attempt + 1 == attempts:
                    return result
                time.sleep(0.15)
        except TerminalError:
            raise
        except Exception as exc:
            raise TerminalError("ATTACH_FAILED", "tmux 命令执行失败", 502) from exc

    def capabilities(self, pod):
        now = time.monotonic()
        with self._lock:
            cached = self._cap.get(pod)
            if cached and now - cached[0] < self.capability_ttl:
                return dict(cached[1])
        # Capability needs only a socket; use a server-derived dummy row.
        row = {"socket_key": "shared.sock", "tmux_name": "yt_t_" + "0" * 32, "scope": "shared"}
        try:
            if self.status_getter(pod) != "Running":
                raise TerminalError("POD_NOT_RUNNING", "Pod 未运行", 409)
            r = self._remote(pod, row, "cap", timeout=6)
            installed = r.returncode == 0
            result = {"installed": installed, "version": r.stdout.strip() if installed else "",
                      "installHint": "" if installed else INSTALL_HINT}
        except TerminalError:
            raise
        except Exception:
            result = {"installed": False, "version": "", "installHint": INSTALL_HINT}
        with self._lock:
            self._cap[pod] = (now, result)
        return dict(result)

    def ensure_capability(self, pod):
        cap = self.capabilities(pod)
        if not cap["installed"]:
            raise TerminalError("TMUX_NOT_INSTALLED", "Pod 内未安装 tmux；" + INSTALL_HINT, 409)

    def create(self, pod, row):
        _check_row(row)
        # One PTY performs directory setup, capability check, creation and policy.
        r = self._remote(pod, row, "prepare", timeout=15)
        if r.returncode:
            raise TerminalError("ATTACH_FAILED", "创建 tmux 会话失败", 502)

    def describe(self, pod, row):
        _check_row(row)
        uid = self.pod_uid(pod)
        if uid != row["pod_uid"]:
            return {"state": "lost", "tmuxInstalled": False}
        # Batch describe is implemented below by list_terminals; single calls
        # retain a short cache for compatibility.
        sessions = self._session_list(pod, row)
        found = sessions.get(row["tmux_name"])
        return {"state": "attached" if found and found["attached"] else ("alive" if found else "gone"),
                "tmuxInstalled": self.capabilities(pod)["installed"],
                "created": found["created"] if found else None,
                "attached_count": found["attached"] if found else 0}

    def list_terminals(self, pod, rows):
        """One UID lookup + one list-sessions for the entire list."""
        if not rows:
            return {}
        uid = self.pod_uid(pod)
        if any(uid != r["pod_uid"] for r in rows):
            return {r["id"]: {"state": "lost", "tmuxInstalled": False} for r in rows}
        sessions = self._session_list(pod, rows[0])
        return {r["id"]: {"state": "alive" if r["tmux_name"] in sessions else "gone",
                          "tmuxInstalled": self.capabilities(pod)["installed"]}
                for r in rows}

    def _session_list(self, pod, row):
        key = (pod, row["socket_key"])
        now = time.monotonic()
        with self._lock:
            hit = self._lists.get(key)
            if hit and now - hit[0] < self.list_ttl:
                return hit[1]
        r = self._remote(pod, row, "list")
        sessions = {}
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) == 4 and _NAME_RE.fullmatch(parts[1]):
                    sessions[parts[1]] = {"id": parts[0], "created": parts[2], "attached": parts[3]}
        with self._lock:
            self._lists[key] = (now, sessions)
        return sessions

    def rename(self, pod, row, name):
        # Display name is metadata only; tmux name/ID never change.
        self.ensure_capability(pod)

    def kill(self, pod, row):
        result = self._remote(pod, row, "kill")
        # Deleting an already-gone session is idempotent: the UI must still be
        # able to remove its stale registry row and tab.
        if result.returncode and "can't find session" not in (result.stderr or ""):
            raise TerminalError("KILL_FAILED", "结束 tmux 会话失败", 502)

    def snapshot(self, pod, row):
        # Apply policy and capture in the same PTY: restore must not pay for a
        # separate kubectl configuration round-trip before every attachment.
        r = self._remote(pod, row, "restore", timeout=10)
        if r.returncode:
            raise TerminalError("SESSION_GONE", "tmux 会话已结束", 409)
        text = r.stdout
        # Hard cap even if a malicious/broken pane emits unbounded output.
        raw = text.encode("utf-8", "replace")[-256 * 1024:]
        # Drop an incomplete character at either truncation boundary instead
        # of turning a packet/capture limit into a visible replacement glyph.
        while raw and raw[0] & 0xC0 == 0x80:
            raw = raw[1:]
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        raw = decoder.decode(raw, final=False).encode("utf-8")
        parts = raw.split(b"\n", 1)
        header, payload = parts if len(parts) == 2 else (b"", b"")
        try:
            if b"\x1e" not in payload:
                raise ValueError("legacy capture")
            x, y, alt, height = map(int, header.split())
            screen, history = payload.split(b"\x1e", 1)
        except (ValueError, TypeError):
            # Compatibility with an older tmux/transport: still prefer a
            # bounded readable screen over failing the entire attachment.
            screen = raw
            history = b""
            x = y = 0
            alt = height = 0
        screen_lines = screen.splitlines()[-300:]
        if height > 0 and not alt and history:
            history = b"\n".join(history.splitlines()[:-height])
        history_lines = history.splitlines()[-10000:]
        if alt:
            history_lines = []
        out = bytearray(b"\x1b[?1049l")
        if alt:
            out += b"\x1b[?1049h"
        if history_lines:
            out += b"\n".join(history_lines[-10000:]) + b"\n"
        # Absolute positioning avoids scrolling/line-wrapping differences for
        # wide glyphs, box drawing and fullscreen TUIs.  EL clears stale cells.
        for index, line in enumerate(screen_lines):
            out += f"\x1b[{index + 1};1H".encode() + line + b"\x1b[K"
        out += f"\x1b[{y + 1};{x + 1}H".encode()
        capped = bytes(out[-256 * 1024:])
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        return decoder.decode(capped, final=False)

    def resize(self, pod, row, cols, rows):
        self._remote(pod, row, "resize", str(cols), str(rows), timeout=5)

    def attach(self, pod, row, cols, rows, child_setup):
        """Return (master_fd, Popen).  The caller owns both and must close/kill
        only the attachment process, never the tmux server/session."""
        _check_row(row)
        master, slave = pty.openpty()
        try:
            import fcntl, struct, termios
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            args = self._fixed(pod, row, "attach", tty=True)
            proc = self.popen(args,
                              stdin=slave, stdout=slave, stderr=slave,
                              close_fds=True, preexec_fn=lambda: child_setup(slave))
        finally:
            os.close(slave)
        return master, proc


class RemoteTmuxBackend(TmuxBackend):
    """Tmux running on the actual host, not inside a jump Pod.

    SSH ControlMaster keeps one authenticated connection alive, so snapshot
    and attach share a handshake instead of paying kubectl + nested SSH each
    time.  Existing terminal rows keep their generated tmux names.
    """
    run_as = ""
    home = "/root"

    def __init__(self, host="ssemarket.cn", user="root", port=22, key=None):
        if not key:
            raise ValueError("remote tmux requires an SSH identity")
        self.host, self.user, self.port, self.key = host, user, port, key
        super().__init__(runner=self._run, uid_getter=self._host_uid,
                         status_getter=lambda pod: "Running")

    def _ssh(self):
        return ["ssh", "-T", "-p", str(self.port), "-i", self.key,
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "ConnectTimeout=4", "-o", "ConnectionAttempts=1",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                "-o", "ControlMaster=auto", "-o", "ControlPersist=300",
                "-o", "ControlPath=/tmp/yatterra-ssh-%C",
                f"{self.user}@{self.host}"]

    def _run(self, *args, **kwargs):
        return subprocess.run(list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=kwargs.get("timeout", 30))

    def _pod(self, pod):
        return f"remote-{pod}"

    def _host_uid(self, pod):
        return f"remote:{self.host}:{self.port}"

    def _argv(self, pod, row, script, *params, tty=False):
        _check_row(row)
        command = ["env", "TERM=xterm-256color", "COLORTERM=truecolor",
                   "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "sh", "-c", script,
                   "yt-tmux", row["socket_key"], row["tmux_name"], *params]
        return self._ssh() + (["-t"] if tty else []) + command

    def _exec_args(self, args):
        return args

    def attach(self, pod, row, cols, rows, child_setup):
        master, slave = pty.openpty()
        try:
            import fcntl, struct, termios
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            proc = self.popen(self._fixed(pod, row, "attach", tty=True),
                              stdin=slave, stdout=slave, stderr=slave,
                              close_fds=True, preexec_fn=lambda: child_setup(slave))
        finally:
            os.close(slave)
        return master, proc


class KubeApiTmuxBackend(TmuxBackend):
    """Resolve Pod identity through the in-cluster API, not a kubectl process.

    Only `get pod -l ...` is handled here. Exec/attach intentionally retain the
    audited argv-only kubectl path.
    """
    def __init__(self):
        super().__init__(runner=self._run)

    def _run(self, *args, **kwargs):
        if len(args) >= 4 and args[0] == "get" and args[1] == "pod" and args[2] == "-l":
            return self._get_pod(args[3], args[-1] if "-o" in args else "")
        return groups.kubectl(*args, **kwargs)

    def _get_pod(self, selector, output):
        import base64
        import json
        import ssl
        import urllib.parse
        import urllib.request
        root = os.environ.get("KUBECONFIG", "/etc/rancher/k3s/k3s.yaml")
        try:
            import yaml
            config = yaml.safe_load(open(root))
            cluster = config["clusters"][0]["cluster"]
            user = config["users"][0]["user"]
            context = ssl.create_default_context(cadata=base64.b64decode(cluster["certificate-authority-data"]).decode())
            import tempfile
            cert = tempfile.NamedTemporaryFile(delete=False)
            key = tempfile.NamedTemporaryFile(delete=False)
            try:
                cert.write(base64.b64decode(user["client-certificate-data"])); cert.close()
                key.write(base64.b64decode(user["client-key-data"])); key.close()
                context.load_cert_chain(cert.name, key.name)
                server = cluster["server"]
            finally:
                cert.close(); key.close()
                os.unlink(cert.name); os.unlink(key.name)
            url = (server + "/api/v1/namespaces/" +
                   urllib.parse.quote(groups.NS, safe="") + "/pods?" +
                   urllib.parse.urlencode({"labelSelector": selector}))
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, context=context, timeout=3) as response:
                items = json.load(response).get("items", [])
            if not items:
                return subprocess.CompletedProcess([], 1, "", "pod not found")
            meta = items[0]["metadata"]
            if "metadata.uid" in output:
                value = meta["name"] + "\t" + meta["uid"]
            else:
                value = meta["name"]
            return subprocess.CompletedProcess([], 0, value, "")
        except Exception:
            # API hiccups must not turn a healthy Pod into a false "not
            # running"; fall back to the established kubectl transport.
            return groups.kubectl("get", "pod", "-l", selector, "-o", output,
                                  check=False, timeout=3)
