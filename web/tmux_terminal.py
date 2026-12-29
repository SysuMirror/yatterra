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
import pod_exec_budget
import siteconf
from terminal_registry import TerminalError

TMUX_DIR = "/home/cloud/.local/share/yatterra/tmux"
INSTALL_HINT = "apt-get update && apt-get install -y tmux"
_NAME_RE = re.compile(r"^yt_t_[0-9a-f]{32}$")
_SOCK_RE = re.compile(r"^(shared\.sock|u-[0-9a-f]{24}\.sock)$")


def recovery_enabled(pod=None):
    """Delegate to the recovery service so the Pod allowlist is honoured."""
    try:
        import terminal_recovery
        return terminal_recovery.enabled(pod)
    except Exception:
        return os.environ.get("YATTERRA_TERMINAL_RECOVERY_ENABLED", "0").lower() in {"1", "true", "yes", "on"}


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



def _capture_env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _capture_shell_body(history_lines=10000, tail_bytes=262144):
    """Shell fragment: geometry + visible pane + bounded scrollback."""
    history_lines = max(1, int(history_lines))
    tail_bytes = max(4096, int(tail_bytes))
    return (
        "geometry=$(tmux -S \"$1\" display-message -p -t \"$2\" \"#{cursor_x}\t#{cursor_y}\t#{alternate_on}\t#{pane_height}\") || exit $?; "
        "printf \"%s\n\" \"$geometry\"; "
        "case \"$geometry\" in *\"\t1\t\"*) flag=-a;; *) flag=;; esac; "
        "tmux -S \"$1\" capture-pane -p -e $flag -t \"$2\" || exit $?; "
        "printf \"\036\"; "
        f"tmux -S \"$1\" capture-pane -p -e -S -{history_lines} -t \"$2\" | tail -c {tail_bytes}")


def _capture_shell_adaptive_body():
    """Shrink scrollback capture when tmux history is huge (e.g. Claude streaming)."""
    return (
        "hist=$(tmux -S \"$1\" display-message -p -t \"$2\" \"#{history_size}\" 2>/dev/null) || hist=0; "
        "hist=${hist:-0}; "
        "cap_lines=10000; cap_tail=262144; "
        "if [ \"$hist\" -gt 6000 ] 2>/dev/null; then cap_lines=800; cap_tail=65536; "
        "elif [ \"$hist\" -gt 3000 ] 2>/dev/null; then cap_lines=2000; cap_tail=131072; "
        "elif [ \"$hist\" -gt 1500 ] 2>/dev/null; then cap_lines=4000; cap_tail=196608; fi; "
        "geometry=$(tmux -S \"$1\" display-message -p -t \"$2\" \"#{cursor_x}\t#{cursor_y}\t#{alternate_on}\t#{pane_height}\") || exit $?; "
        "printf \"%s\n\" \"$geometry\"; "
        "case \"$geometry\" in *\"\t1\t\"*) flag=-a;; *) flag=;; esac; "
        "tmux -S \"$1\" capture-pane -p -e $flag -t \"$2\" || exit $?; "
        "printf \"\036\"; "
        "tmux -S \"$1\" capture-pane -p -e -S -\"${cap_lines}\" -t \"$2\" | tail -c \"${cap_tail}\"")


def _light_capture_params():
    lines = _capture_env_int("YATTERRA_TERMINAL_CAPTURE_LIGHT_LINES", 400)
    tail = _capture_env_int("YATTERRA_TERMINAL_CAPTURE_LIGHT_TAIL", 65536)
    return lines, tail


class TmuxBackend:
    # Remote hosts can override the execution context without duplicating the
    # tmux command implementations below.
    run_as = "runuser -u cloud -- "
    home = "/home/cloud"

    def __init__(self, runner=None, uid_getter=None, status_getter=None,
                 popen=None, capability_ttl=60, list_ttl=2, exec_budget=None):
        self.runner = runner or groups.kubectl
        self.uid_getter = uid_getter or self._pod_uid
        self.status_getter = status_getter or groups.pod_status
        self.popen = popen or subprocess.Popen
        self.capability_ttl = capability_ttl
        self.list_ttl = list_ttl
        if exec_budget is False:
            self._exec_budget = None
        elif exec_budget is None:
            self._exec_budget = pod_exec_budget.shared_budget()
        else:
            self._exec_budget = exec_budget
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

    def pod_identity(self, pod, fresh=False):
        """Resolve name, UID and phase from one API response."""
        if isinstance(self, RemoteTmuxBackend):
            return {"name": self._pod(pod), "uid": self._host_uid(pod), "phase": "Running"}
        now = time.monotonic()
        with self._lock:
            hit = self._pod_cache.get(pod)
            if not fresh and hit and now - hit[0] < 5 and len(hit) == 4:
                return {"name": hit[2], "uid": hit[1], "phase": hit[3]}
        r = self.runner("get", "pod", "-l", f"app=group-{pod}",
                        '-o', 'jsonpath={.items[0].metadata.name}{"\\t"}{.items[0].metadata.uid}{"\\t"}{.items[0].status.phase}',
                        check=False)
        value = r.stdout.strip() if r.returncode == 0 else ""
        parts = value.split("\t")
        if len(parts) != 3 or not all(parts):
            raise TerminalError("POD_NOT_RUNNING", "Pod 未运行或暂时不可用", 409)
        name, uid, phase = parts
        with self._lock:
            self._pod_cache[pod] = (now, uid, name, phase)
            self._pod_names[pod] = (now, name)
        return {"name": name, "uid": uid, "phase": phase}

    def ensure_session(self, pod, row):
        """Idempotently create a named session without replacing a live one."""
        _check_row(row)
        r = self._remote(pod, row, "has")
        if r.returncode == 0:
            self._remote(pod, row, "configure")
            return False
        r = self._remote(pod, row, "new", timeout=15)
        if r.returncode:
            raise TerminalError("RESTORE_FAILED", "无法创建恢复终端", 502)
        return True

    def probe_session(self, pod, row):
        _check_row(row)
        return self._remote(pod, row, "has").returncode == 0

    def launch_claude(self, pod, row, session_id, generation, pod_uid):
        """Install private hooks/launcher, then start Claude through the PTY."""
        return self._launch_claude(pod, row, session_id, generation, pod_uid)

    def _launch_claude(self, pod, row, session_id, generation, pod_uid):
        import base64
        from pathlib import Path
        if session_id:
            try:
                if str(uuid.UUID(session_id)) != session_id:
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise TerminalError("BAD_TERMINAL", "非法 Claude 恢复参数")
        elif not re.fullmatch(r"[0-9a-f]{32}", generation) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pod_uid):
            raise TerminalError("BAD_TERMINAL", "非法 Claude 恢复参数")
        if session_id and (not re.fullmatch(r"[0-9a-f]{32}", generation) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pod_uid)):
            raise TerminalError("BAD_TERMINAL", "非法 Claude 恢复参数")
        base = Path(__file__).resolve().parent
        payload = base64.b64encode((base / "claude_session_state.py").read_bytes()).decode()
        launcher = base64.b64encode((base / "scripts" / "claude_resume_launcher.py").read_bytes()).decode()
        r = self._remote(pod, row, "install_claude", payload, launcher, timeout=15)
        if r.returncode:
            raise TerminalError("RESTORE_FAILED", "无法安装 Claude 恢复组件", 502)
        cmd = "python3 /home/cloud/.local/share/yatterra/claude-runtime/launcher.py launch %s %s %s %s\n" % (
            row["tmux_name"], session_id, generation, pod_uid)
        self.send_terminal_text(pod, row, cmd)

    def send_terminal_text(self, pod, row, text):
        if not isinstance(text, str) or len(text.encode("utf-8")) > 4096 or "\x00" in text:
            raise TerminalError("BAD_INPUT", "非法恢复输入")
        r = self._remote(pod, row, "send_literal", text, timeout=10)
        if r.returncode:
            raise TerminalError("RESTORE_FAILED", "无法发送 Claude 恢复命令", 502)
        r = self._remote(pod, row, "send_enter", timeout=10)
        if r.returncode:
            raise TerminalError("RESTORE_FAILED", "无法提交 Claude 恢复命令", 502)

    def claude_ready(self, pod, row, session_id, generation):
        r = self._remote(pod, row, "claude_probe", session_id, generation, timeout=10)
        return r.returncode == 0 and r.stdout.strip() == "ready"

    def read_claude_state(self, pod, row, timeout=10):
        r = self._remote(pod, row, "read_claude_state", timeout=timeout)
        if r.returncode or len(r.stdout) > 65536:
            return None
        try:
            import json
            meta = json.loads(r.stdout)
            return meta if isinstance(meta, dict) else None
        except ValueError:
            return None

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
        # mouse stays off: with it on tmux grabs every drag for copy-mode and
        # paints the selection in its own mode-style (default bg=yellow), while
        # the browser/xterm paints its own blue selection on top.  The front-end
        # copy path only reads xterm's selection, so that yellow layer can never
        # be copied (Ctrl+C is forwarded to the shell instead).  With it off the
        # outer xterm owns the drag; panes whose application requests the mouse
        # (vim/htop/lazygit) still receive it, since tmux keeps forwarding the
        # app's own requests.  mode-style is pinned to the platform blue so a
        # copy-mode cursor left by the alt-screen scroll path never flashes yellow.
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
            "set-option -t \"$2\" allow-passthrough on \\; "
            "set-option -t \"$2\" mode-style \"bg=colour33,fg=colour231\"")
        capture_body = _capture_shell_body()
        light_lines, light_tail = _light_capture_params()
        capture_light_body = _capture_shell_body(light_lines, light_tail)
        # One PTY answers session liveness, optional Claude metadata and the
        # screen capture together: attachment must not pay for three execs.
        # Session options were already applied at create/restore time, so the
        # hot inspect path skips re-applying all thirteen set-options.
        inspect_probe = (
            "state=/home/cloud/.local/share/yatterra/claude-runtime/claude-state/\"$2\".json; "
            "enc=; "
            "if [ \"$3\" = 1 ] && [ -r \"$state\" ]; then enc=$(base64 \"$state\" 2>/dev/null | tr -d \"\\n\"); fi; "
            "if ! tmux -S \"$1\" has-session -t \"$2\" 2>/dev/null; then printf \"MISSING\\nC:%s\\n\" \"$enc\"; exit 0; fi; "
            "printf \"OK\\nC:%s\\n\" \"$enc\"; ")
        inspect_body = (
            inspect_probe
            + "if [ \"$4\" = 1 ]; then if [ \"$5\" = 1 ]; then "
            + _capture_shell_adaptive_body()
            + "; else " + capture_body + "; fi; fi")
        # Every attachment carries a marker with its tmux client PID.  Before
        # attaching, prune any client of this session whose marker token is not
        # in the live keep list (or has no marker at all: legacy zombies).  The
        # prune runs inside the same PTY as attach, so it costs no extra exec.
        attach_body = (
            "S=\"$1\"; T=\"$2\"; TOK=\"$3\"; KEEP=\",$4,\"; "
            "D=\"" + TMUX_DIR + "/clients\"; "
            "mkdir -p \"$D\" 2>/dev/null; chmod 700 \"$D\" 2>/dev/null; "
            "C=\"/tmp/yt-clients.$$\"; "
            "tmux -S \"$S\" list-clients -t \"$T\" -F \"#{client_pid}\t#{client_name}\" > \"$C\" 2>/dev/null || : > \"$C\"; "
            "PIDS=\" $(cut -f1 \"$C\" 2>/dev/null | tr \"\\n\" \" \") \"; "
            "while IFS=\"$(printf \"\\t\")\" read -r pid tty; do "
            "if [ -n \"$pid\" ]; then "
            "tok=\"\"; "
            "for f in \"$D\"/*.mark; do "
            "[ -f \"$f\" ] || continue; "
            "if [ \"$(cat \"$f\" 2>/dev/null)\" = \"$pid\" ]; then tok=${f##*/}; tok=${tok%.mark}; break; fi; "
            "done; "
            "keep=0; "
            "if [ -n \"$tok\" ]; then case \"$KEEP\" in *\",$tok,\"*) keep=1;; esac; fi; "
            "if [ \"$keep\" = 0 ]; then tmux -S \"$S\" detach-client -t \"$tty\" 2>/dev/null || true; fi; "
            "fi; "
            "done < \"$C\"; "
            "for f in \"$D\"/*.mark; do "
            "[ -f \"$f\" ] || continue; "
            "tok=${f##*/}; tok=${tok%.mark}; "
            "pid=$(cat \"$f\" 2>/dev/null); "
            "keep=0; "
            "case \"$KEEP\" in *\",$tok,\"*) if [ -n \"$pid\" ]; then case \"$PIDS\" in *\" $pid \"*) keep=1;; esac; fi;; esac; "
            "if [ \"$keep\" = 0 ]; then rm -f \"$f\"; fi; "
            "done; "
            "rm -f \"$C\"; "
            "printf \"%s\" \"$$\" > \"$D/$TOK.mark\"; "
            "tmux -S \"$S\" set-option -t \"$T\" status off && exec tmux -S \"$S\" attach-session -t \"$T\"")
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
            "capture_light": "exec runuser -u cloud -- sh -c '" + capture_light_body + "' yt-screen-light \"$1\" \"$2\"",
            "restore": "exec runuser -u cloud -- sh -c '" + configure_body + "; " + capture_body + "' yt-restore \"$1\" \"$2\"",
            "inspect": "exec runuser -u cloud -- sh -c '" + inspect_body + "' yt-inspect \"$1\" \"$2\" \"$3\" \"$4\" \"$5\"",
            "attach": "exec runuser -u cloud -- sh -c '" + attach_body + "' yt-attach \"$1\" \"$2\" \"$3\" \"$4\"",
            "resize": "exec runuser -u cloud -- tmux -S \"$1\" resize-window -t \"$2\" -x \"$3\" -y \"$4\"",
            "install_claude": "exec runuser -u cloud -- python3 -c '"
                "import base64,os,sys; d=\"/home/cloud/.local/share/yatterra/claude-runtime\"; "
                "os.makedirs(d,mode=0o700,exist_ok=True); os.chmod(d,0o700); "
                "open(d+\"/claude_session_state.py\",\"wb\").write(base64.b64decode(sys.argv[1])); "
                "open(d+\"/launcher.py\",\"wb\").write(base64.b64decode(sys.argv[2])); "
                "os.chmod(d+\"/claude_session_state.py\",0o600); os.chmod(d+\"/launcher.py\",0o600)' yt-install \"$3\" \"$4\"",
            "send_literal": "exec runuser -u cloud -- tmux -S \"$1\" send-keys -l -t \"$2\" -- \"$3\"",
            "send_enter": "exec runuser -u cloud -- tmux -S \"$1\" send-keys -t \"$2\" Enter",
            "copy_scroll": "exec runuser -u cloud -- sh -c '"
                "mode=$(tmux -S \"$1\" display-message -p -t \"$2\" \"#{pane_in_mode}\") || exit $?; "
                "[ \"$mode\" = 1 ] || tmux -S \"$1\" copy-mode -t \"$2\" || exit $?; "
                "exec tmux -S \"$1\" send-keys -X -t \"$2\" -N \"$3\" scroll-\"$4\"' yt-scroll \"$1\" \"$2\" \"$3\" \"$4\"",
            "read_claude_state": "exec runuser -u cloud -- cat /home/cloud/.local/share/yatterra/claude-runtime/claude-state/\"$2\".json",
            "claude_probe": "exec runuser -u cloud -- sh -c '"
                "pid=$(tmux -S \"$1\" display-message -p -t \"$2\" \"#{pane_pid}\") || exit $?; "
                "exec python3 -c 'import os,sys; pid=int(sys.argv[1]); want=sys.argv[2]; gen=sys.argv[3]; seen=set(); stack=[pid]; ok=False\n"
                "while stack:\n p=stack.pop()\n if p in seen: continue\n seen.add(p)\n try:\n  env=open(f\"/proc/{p}/environ\",\"rb\").read().split(b\"\\0\")\n  argv=open(f\"/proc/{p}/cmdline\",\"rb\").read().split(b\"\\0\")\n  if want.encode() in argv and (\"YATTERRA_CLAUDE_GENERATION=\"+gen).encode() in env: ok=True\n  kids=open(f\"/proc/{p}/task/{p}/children\").read().split(); stack.extend(map(int,kids))\n except (OSError,ValueError): pass\n"
                "print(\"ready\" if ok else \"waiting\"); sys.exit(0 if ok else 1)' yt-probe \"$pid\" \"$3\" \"$4\"' yt-claude \"$1\" \"$2\" \"$3\" \"$4\"",
        }
        scripts = {key: value.replace("runuser -u cloud -- ", self.run_as).replace("/home/cloud", self.home)
                   for key, value in scripts.items()}
        # Nested sh -c scripts have their own $1/$2.  Expand the path only
        # in the outer positional arguments, never inside the inner script.
        nested = {"new": ("yt-new", 2), "configure": ("yt-configure", 2),
                  "capture": ("yt-screen", 2), "attach": ("yt-attach", 4),
                  "prepare": ("yt-prepare", 2), "restore": ("yt-restore", 2),
                  "capture_light": ("yt-screen-light", 2),
                  "copy_scroll": ("yt-scroll", 4), "inspect": ("yt-inspect", 5)}
        if command in nested:
            marker, arg_count = nested[command]
            tail = " ".join('"$%d"' % i for i in range(2, arg_count + 1))
            scripts[command] = scripts[command].replace(
                marker + ' "$1" ' + tail,
                marker + ' "' + TMUX_DIR + '/$1" ' + tail)
        elif command != "ensure" and command != "cap":
            scripts[command] = scripts[command].replace('"$1"', '"' + TMUX_DIR + '/$1"')
        return self._argv(pod, row, scripts[command], *params, tty=tty)

    def _exec_args(self, args):
        return args[3:]

    def _remote(self, pod, row, command, *params, timeout=10):
        budget = self._exec_budget
        if budget is not None:
            if not budget.wait(pod, timeout=timeout):
                raise TerminalError("POD_BUSY", "Pod 终端探测繁忙，请稍后重试", 503)
        try:
            # Read-only probes tolerate one transient kubectl/API hiccup. Never
            # retry mutations: a lost response does not prove they did not run.
            attempts = 2 if command in {"cap", "list", "has", "capture", "capture_light", "restore", "inspect"} else 1
            for attempt in range(attempts):
                result = self.runner(*self._exec_args(self._fixed(pod, row, command, *params)), check=False, timeout=timeout)
                if result.returncode == 0 or attempt + 1 == attempts:
                    return result
                time.sleep(0.15)
        except TerminalError:
            raise
        except Exception as exc:
            raise TerminalError("ATTACH_FAILED", "tmux 命令执行失败", 502) from exc
        finally:
            if budget is not None:
                budget.release(pod)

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
        recovery = getattr(self, "recovery", None)
        if recovery and recovery_enabled(row["pod"]):
            return recovery.probe(row)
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
        recovery = getattr(self, "recovery", None)
        if recovery and recovery_enabled(rows[0]["pod"]):
            return {r["id"]: recovery.probe(r) for r in rows}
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

    def _decode_capture(self, text):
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

    def capture_screen(self, pod, row, light=False):
        """Screen capture only (no tmux set-option storm)."""
        cmd = "capture_light" if light else "capture"
        r = self._remote(pod, row, cmd, timeout=10)
        if r.returncode:
            raise TerminalError("SESSION_GONE", "tmux 会话已结束", 409)
        return self._decode_capture(r.stdout)

    def snapshot(self, pod, row, configure=False, light=False):
        # Hot path: capture (or lighter scrollback for background workers).
        # configure=True replays session options + capture (yt-restore) — use
        # only when options may be stale; ensure_session already calls configure.
        if configure:
            r = self._remote(pod, row, "restore", timeout=10)
        else:
            r = self._remote(pod, row, "capture_light" if light else "capture", timeout=10)
        if r.returncode:
            raise TerminalError("SESSION_GONE", "tmux 会话已结束", 409)
        return self._decode_capture(r.stdout)

    def inspect(self, pod, row, include_claude=False, include_screen=True, adaptive=False):
        """Session liveness + optional Claude state + optional screen capture in one PTY."""
        _check_row(row)
        r = self._remote(
            pod, row, "inspect",
            "1" if include_claude else "0",
            "1" if include_screen else "0",
            "1" if adaptive else "0",
            timeout=10)
        if r.returncode:
            raise TerminalError("ATTACH_FAILED", "tmux 检查失败", 502)
        lines = (r.stdout or "").split("\n", 2)
        status = lines[0] if lines else ""
        claude = None
        if len(lines) > 1 and lines[1].startswith("C:"):
            raw = lines[1][2:].strip()
            if raw:
                import base64
                import json
                try:
                    meta = json.loads(base64.b64decode(raw).decode("utf-8"))
                    if isinstance(meta, dict):
                        claude = meta
                except Exception:
                    claude = None
        if status == "MISSING":
            return {"exists": False, "snapshot": "", "claude": claude}
        if status != "OK":
            raise TerminalError("ATTACH_FAILED", "tmux 检查响应异常", 502)
        if not include_screen:
            return {"exists": True, "snapshot": "", "claude": claude}
        if len(lines) < 3:
            raise TerminalError("ATTACH_FAILED", "tmux 检查响应异常", 502)
        return {"exists": True, "snapshot": self._decode_capture(lines[2]), "claude": claude}

    def resize(self, pod, row, cols, rows):
        self._remote(pod, row, "resize", str(cols), str(rows), timeout=5)

    def scroll(self, pod, row, lines, direction):
        """Scroll a fullscreen pane through tmux copy-mode without sending keys
        to its application. Safe for both writers and read-only observers."""
        self._remote(pod, row, "copy_scroll", str(lines), direction, timeout=5)

    def _attach_params(self, token, keep_tokens):
        token = str(token) if token else ""
        if not re.fullmatch(r"[0-9a-f]{16,32}", token):
            token = os.urandom(8).hex()
        keep = [t for t in (keep_tokens or ())
                if isinstance(t, str) and re.fullmatch(r"[0-9a-f]{8,32}", t) and t != token]
        return token, ",".join(keep[:64])

    def attach(self, pod, row, cols, rows, child_setup, token=None, keep_tokens=()):
        """Return (master_fd, Popen).  The caller owns both and must close/kill
        only the attachment process, never the tmux server/session."""
        _check_row(row)
        token, keep_param = self._attach_params(token, keep_tokens)
        master, slave = pty.openpty()
        try:
            import fcntl, struct, termios
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            args = self._fixed(pod, row, "attach", token, keep_param, tty=True)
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

    def __init__(self, host=None, user=None, port=None, key=None):
        if not key:
            raise ValueError("remote tmux requires an SSH identity")
        if not host:
            host = (os.environ.get("YATTERRA_REMOTE_TERMINAL_HOST", "").strip()
                    or os.environ.get("YATTERRA_TENCENT_HOST", "").strip()
                    or os.environ.get("YATTERRA_PUBLIC_HOST", "").strip())
        if not host:
            try:
                host = (str(getattr(siteconf, "REMOTE_TERMINAL_HOST", "") or "").strip()
                        or str(siteconf.PUBLIC_HOST or "").strip()
                        or str(siteconf.DOMAIN or "").strip())
            except Exception:
                host = ""
        if not host:
            raise ValueError("remote tmux requires YATTERRA_REMOTE_TERMINAL_HOST or host")
        if user is None:
            user = (os.environ.get("YATTERRA_REMOTE_TERMINAL_USER", "").strip()
                    or getattr(siteconf, "REMOTE_TERMINAL_USER", "root"))
        if port is None:
            raw_port = os.environ.get("YATTERRA_REMOTE_TERMINAL_PORT", "").strip()
            try:
                port = int(raw_port) if raw_port else getattr(siteconf, "REMOTE_TERMINAL_PORT", 22)
            except (TypeError, ValueError):
                port = 22
        self.host, self.user, self.port, self.key = host, user, int(port), key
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

    def attach(self, pod, row, cols, rows, child_setup, token=None, keep_tokens=()):
        token, keep_param = self._attach_params(token, keep_tokens)
        master, slave = pty.openpty()
        try:
            import fcntl, struct, termios
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            proc = self.popen(self._fixed(pod, row, "attach", token, keep_param, tty=True),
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
    _api_cache = {}
    _api_lock = threading.Lock()

    def __init__(self):
        super().__init__(runner=self._run)
        # Warm the kubeconfig/TLS context once at startup instead of on the
        # first terminal attach after a restart.
        try:
            self._api_client()
        except Exception:
            pass

    def _run(self, *args, **kwargs):
        if len(args) >= 4 and args[0] == "get" and args[1] == "pod" and args[2] == "-l":
            return self._get_pod(args[3], args[-1] if "-o" in args else "")
        return groups.kubectl(*args, **kwargs)

    def _api_client(self):
        """Parse the kubeconfig once and reuse the TLS context across calls."""
        import base64
        import ssl
        import tempfile
        root = os.environ.get("KUBECONFIG", "/etc/rancher/k3s/k3s.yaml")
        st = os.stat(root)
        cache_key = (root, st.st_mtime_ns, st.st_size)
        with self._api_lock:
            hit = self._api_cache.get(cache_key)
            if hit:
                return hit
            import yaml
            config = yaml.safe_load(open(root))
            cluster = config["clusters"][0]["cluster"]
            user = config["users"][0]["user"]
            context = ssl.create_default_context(
                cadata=base64.b64decode(cluster["certificate-authority-data"]).decode())
            cert = tempfile.NamedTemporaryFile(delete=False)
            key = tempfile.NamedTemporaryFile(delete=False)
            try:
                cert.write(base64.b64decode(user["client-certificate-data"])); cert.close()
                key.write(base64.b64decode(user["client-key-data"])); key.close()
                context.load_cert_chain(cert.name, key.name)
            finally:
                cert.close(); key.close()
                os.unlink(cert.name); os.unlink(key.name)
            value = (cluster["server"], context)
            self._api_cache.clear()
            self._api_cache[cache_key] = value
            return value

    def _get_pod(self, selector, output):
        import json
        import urllib.parse
        import urllib.request
        try:
            server, context = self._api_client()
            url = (server + "/api/v1/namespaces/" +
                   urllib.parse.quote(groups.NS, safe="") + "/pods?" +
                   urllib.parse.urlencode({"labelSelector": selector}))
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, context=context, timeout=3) as response:
                items = json.load(response).get("items", [])
            if not items:
                return subprocess.CompletedProcess([], 1, "", "pod not found")
            if len(items) > 1:
                return subprocess.CompletedProcess([], 1, "", "multiple pods matched")
            meta = items[0]["metadata"]
            if "status.phase" in output:
                value = meta["name"] + "\t" + meta["uid"] + "\t" + items[0].get("status", {}).get("phase", "")
            elif "metadata.uid" in output:
                value = meta["name"] + "\t" + meta["uid"]
            else:
                value = meta["name"]
            return subprocess.CompletedProcess([], 0, value, "")
        except Exception:
            # API hiccups must not turn a healthy Pod into a false "not
            # running"; fall back to the established kubectl transport.
            return groups.kubectl("get", "pod", "-l", selector, "-o", output,
                                  check=False, timeout=3)
