# gunicorn config for yatterra (role-aware; Flask-SocketIO + threading)
import os
import sys

# Load the stdlib-only runtime_config helper without importing app (no side effects).
_HERE = (os.path.dirname(os.path.abspath(__file__))
         if "__file__" in globals() else os.getcwd())
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import runtime_config

_ROLE = runtime_config.get_role()


def _env_int(name, default, minimum=0):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


bind = "127.0.0.1:8090"
worker_class = "gthread"
threads = 32           # concurrent request handling
# 4 线程时: 上游 LLM(api.ssemarket.cn) 慢/超时会一次占满所有请求线程(read timeout
# 90s x 重试), 于是连 / 和 push-to-deploy 的 webhook(GitHub 只等 10s) 一起被饿死。
# 单 worker 下把线程加到 8 留出余量 —— LLM 调用是 IO-bound, 不会互相拖慢。
timeout = 120
graceful_timeout = 120  # USR2 cutover: let old in-flight requests/terminals drain
keepalive = 5
# Give each role its own control socket; the default is shared per user.
control_socket = os.environ.get(
    "YATTERRA_GUNICORN_CONTROL_SOCKET",
    f"/run/yatterra-gunicorn-{_ROLE}.ctl",
)
preload_app = False  # background threads start in workers, never in the master

# Role-derived worker count: legacy/worker/scheduler stay single-worker;
# realtime must stay 1 (in-memory PTY/Socket.IO sessions); api may scale via env.
if _ROLE == "api":
    workers = _env_int("YATTERRA_GUNICORN_WORKERS", 2, minimum=1)
elif _ROLE == "realtime":
    workers = _env_int("YATTERRA_GUNICORN_WORKERS", 1, minimum=1)
    # Each browser page shares one WebSocket; long-lived terminal sockets and
    # concurrent attach/input events still consume a gthread per connection.
    threads = _env_int("YATTERRA_REALTIME_THREADS", 64, minimum=1)
else:
    workers = 1

# max_requests = 0: worker 回收会杀掉所有 PTY 终端会话和内存中的 AI run
# (journal 里 "Autorestarting worker" 两次都伴随终端集体掉线)。
# API role may opt into worker recycling; all other roles keep 0 by default.
if _ROLE == "api":
    max_requests = _env_int("YATTERRA_GUNICORN_MAX_REQUESTS", 0, minimum=0)
else:
    max_requests = 0

# Legacy service starts used `python -m gunicorn`. Gunicorn re-execs its
# __main__.py as a script on USR2, which otherwise puts Gunicorn's own http
# package ahead of the standard library. Keep re-exec imports deterministic.
def pre_exec(server):
    server.cfg.env_orig["PYTHONSAFEPATH"] = "1"


def post_fork(server, worker):
    os.environ["YATTERRA_WORKER_ID"] = "gunicorn:%s:%s" % (server.pid, worker.pid)


def post_worker_init(worker):
    n = getattr(worker.cfg, "workers", 1)
    if _ROLE == "legacy" and n > 1:
        worker.log.critical(
            "role=legacy with workers=%s: persistent terminals require a single "
            "gunicorn worker (Socket.IO attachment map is in-process).", n)
    if _ROLE == "realtime" and n > 1:
        try:
            import terminal_broker
            if terminal_broker.multi_worker_enabled():
                url = terminal_broker.socketio_message_queue_url()
                worker.log.info(
                    "role=realtime multi-worker: workers=%s redis_mq=%s "
                    "(native /ws/terminal recommended for browsers)",
                    n, "yes" if url else "NO")
                if not url:
                    worker.log.warning(
                        "realtime workers=%s without Socket.IO message_queue: "
                        "use native WebSocket or reachable Redis", n)
            else:
                worker.log.critical(
                    "role=realtime with workers=%s but multi-worker broker "
                    "disabled; terminal PTY ownership is not coordinated.", n)
        except Exception as exc:
            worker.log.warning("realtime multi-worker check failed: %s", exc)


def when_ready(server):
    try:
        from terminal_inspect_coalesce import verify_role_worker_count
        verify_role_worker_count(_ROLE, getattr(server.cfg, "workers", None))
    except Exception:
        pass
