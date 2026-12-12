"""Safe argv-only tmux transport over kubectl PTYs.

User-controlled values are positional parameters to a fixed shell script,
never interpolated into shell source.  Commands without a PTY use the existing
groups.kubectl; attachment uses Popen with stdin/stdout connected to a PTY.
"""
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
        self._lock = threading.Lock()

    def _pod(self, pod):
        r = self.runner("get", "pod", "-l", f"app=group-{pod}",
                        "-o", "jsonpath={.items[0].metadata.name}", check=False)
        if r.returncode or not r.stdout.strip():
            raise TerminalError("POD_NOT_RUNNING", "Pod 未运行或不存在", 409)
        return r.stdout.strip()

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
        value = value.rsplit("\t", 1)[1]
        with self._lock:
            self._pod_cache[pod] = (now, value)
        return value

    def pod_uid(self, pod):
        if self.status_getter(pod) != "Running":
            raise TerminalError("POD_NOT_RUNNING", "Pod 未运行", 409)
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
                 "sh", "-c", script, "yt-tmux", row["socket_key"], row["tmux_name"], *params]
        return args

    def _fixed(self, pod, row, command, *params):
        scripts = {
            "ensure": "exec runuser -u cloud -- mkdir -p " + TMUX_DIR + " && exec runuser -u cloud -- chmod 700 " + TMUX_DIR,
            "cap": "exec runuser -u cloud -- tmux -V",
            "has": "exec runuser -u cloud -- tmux -S \"$1\" has-session -t \"$2\"",
            "list": "exec runuser -u cloud -- tmux -S \"$1\" list-sessions -F \"#{session_id}\t#{session_name}\t#{session_created}\t#{session_attached}\"",
            "new": "exec runuser -u cloud -- tmux -S \"$1\" new-session -d -s \"$2\" -c /home/cloud -x 80 -y 24",
            "rename": "exec runuser -u cloud -- tmux -S \"$1\" rename-session -t \"$2\" \"$3\"",
            "kill": "exec runuser -u cloud -- tmux -S \"$1\" kill-session -t \"$2\"",
            "capture": "exec runuser -u cloud -- tmux -S \"$1\" capture-pane -p -e -S -500 -t \"$2\"",
            "attach": "exec runuser -u cloud -- tmux -S \"$1\" attach-session -t \"$2\"",
            "resize": "exec runuser -u cloud -- tmux -S \"$1\" resize-window -t \"$2\" -x \"$3\" -y \"$4\"",
        }
        # _argv supplies the socket as $1; prefix it with the fixed directory.
        if command != "ensure" and command != "cap":
            scripts[command] = scripts[command].replace('"$1"', '"' + TMUX_DIR + '/$1"')
        return self._argv(pod, row, scripts[command], *params)

    def _remote(self, pod, row, command, *params, timeout=10):
        try:
            return self.runner(*self._fixed(pod, row, command, *params)[3:], check=False, timeout=timeout)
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
        # Ensure directory 0700 before creating the socket.
        r = self.runner(*self._fixed(pod, row, "ensure")[3:], check=False)
        if r.returncode:
            raise TerminalError("ATTACH_FAILED", "无法创建 tmux 目录", 502)
        self.ensure_capability(pod)
        r = self._remote(pod, row, "new")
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
        self._remote(pod, row, "kill")

    def snapshot(self, pod, row):
        r = self._remote(pod, row, "capture", timeout=10)
        if r.returncode:
            raise TerminalError("SESSION_GONE", "tmux 会话已结束", 409)
        text = r.stdout
        # Hard cap even if a malicious/broken pane emits unbounded output.
        raw = text.encode("utf-8", "replace")[-256 * 1024:]
        lines = raw.splitlines()[-2000:]
        return (b"\n".join(lines) + (b"\n" if lines else b"")).decode("utf-8", "replace")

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
            args = self._fixed(pod, row, "attach")
            args[4:4] = ["-i", "-t"]
            proc = self.popen(args,
                              stdin=slave, stdout=slave, stderr=slave,
                              close_fds=True, preexec_fn=lambda: child_setup(slave))
        finally:
            os.close(slave)
        return master, proc
