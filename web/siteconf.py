"""Central site configuration — every deployment-specific value in one place.

All values are read from environment variables. The defaults are **generic
placeholders** (``example.com``, ``/srv/yatterra``, …) so that no real
deployment's topology is baked into the source. A real deployment must set the
values it cares about in the systemd ``EnvironmentFile``
(``<platform root>/.env``) — see ``.env.example`` for the full list.

Nothing secret is hardcoded here: credentials (OAuth secrets, frpc admin
password, DB/MinIO keys) have **empty** defaults and must come from the
environment.
"""
import json
import os


def _env(name, default=""):
    """Read an env var; treat empty string as unset so defaults apply."""
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _int(name, default):
    try:
        return int(_env(name, default))
    except (TypeError, ValueError):
        return default


def _list(name, default):
    raw = _env(name, "")
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _json_port_map(name):
    """Parse a JSON object of name -> valid TCP port from env (empty on error)."""
    raw = _env(name, "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key or len(key) > 48:
            continue
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            out[key] = port
    return out


# --------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------- #
DEFAULT_ROOT = "/srv/yatterra"
# Historical install root; only consulted as a backward-compatible fallback
# while YATTERRA_ROOT is unset (so old deployments/tests keep working).
LEGACY_ROOT = "/opt/yatterra"
ROOT = _env("YATTERRA_ROOT", DEFAULT_ROOT)
_WEB_DIR_ENV = _env("YATTERRA_WEB_DIR", "")
WEB_DIR = _WEB_DIR_ENV or os.path.join(ROOT, "web")


def path(*parts):
    """Path under the platform root (state files, configs, logs)."""
    return os.path.join(ROOT, *parts)


def web_path(*parts):
    """Path under the platform web directory."""
    base = WEB_DIR
    if not _WEB_DIR_ENV:
        try:
            root_abs = os.path.abspath(ROOT)
            if (ROOT != DEFAULT_ROOT
                    and not os.path.abspath(WEB_DIR).startswith(root_abs + os.sep)):
                base = os.path.join(root_abs, "web")
        except (TypeError, ValueError):
            base = os.path.join(ROOT, "web")
    return os.path.join(base, *parts)


def platform_roots():
    """Root directories that belong to this platform installation.

    Always follows ``ROOT``. When no explicit ``YATTERRA_ROOT`` is configured
    and ROOT still holds the generic placeholder, the historical install root
    is included for backward compatibility.
    """
    roots = []
    raw = ROOT
    if isinstance(raw, str) and raw.strip():
        roots.append(os.path.abspath(raw))
    if (raw == DEFAULT_ROOT and not os.environ.get("YATTERRA_ROOT")
            and isinstance(LEGACY_ROOT, str) and LEGACY_ROOT):
        legacy = os.path.abspath(LEGACY_ROOT)
        if legacy not in roots:
            roots.append(legacy)
    return roots


def is_platform_path(value):
    """True when *value* resolves under one of :func:`platform_roots`."""
    if not isinstance(value, str) or not value:
        return False
    try:
        norm = os.path.abspath(value)
    except (TypeError, ValueError):
        return False
    for root in platform_roots():
        if norm == root or norm.startswith(root + os.sep):
            return True
    return False


def platform_secret_markers():
    """Root-derived secret file markers used by read/deny rules."""
    markers = []
    for root in platform_roots():
        markers.extend([
            os.path.join(root, ".env"),
            os.path.join(root, "web", ".env"),
            os.path.join(root, "llm.conf"),
            os.path.join(root, "db.conf"),
            os.path.join(root, "agent.conf"),
        ])
    return tuple(dict.fromkeys(markers))


def default_install_path(*parts):
    """Path with a legacy fallback while YATTERRA_ROOT is not configured."""
    if ROOT == DEFAULT_ROOT and not os.environ.get("YATTERRA_ROOT"):
        return os.path.join(LEGACY_ROOT, *parts)
    return path(*parts)


def default_install_web_path():
    """Default web root for maintenance/patch tooling (legacy compatible)."""
    default_web = os.path.join(DEFAULT_ROOT, "web")
    if (ROOT == DEFAULT_ROOT and not os.environ.get("YATTERRA_ROOT")
            and not _WEB_DIR_ENV and WEB_DIR == default_web):
        return os.path.join(LEGACY_ROOT, "web")
    if _WEB_DIR_ENV:
        return _WEB_DIR_ENV
    if ROOT == DEFAULT_ROOT and isinstance(WEB_DIR, str) and WEB_DIR:
        return WEB_DIR
    if isinstance(WEB_DIR, str) and WEB_DIR:
        try:
            if os.path.abspath(WEB_DIR).startswith(os.path.abspath(ROOT) + os.sep):
                return WEB_DIR
        except (TypeError, ValueError):
            pass
    return os.path.join(ROOT, "web")


def lock_path(name="scan"):
    """Advisory cross-process lock file path under the platform root."""
    safe = "".join(ch for ch in str(name or "lock")
                   if ch.isalnum() or ch in "-_.")[:80] or "lock"
    return path(".locks", safe + ".lock")


def acquire_file_lock(name="scan", blocking=False):
    """Acquire an advisory file lock; returns an fd the caller must release.

    Raises ``BlockingIOError`` when non-blocking and already held, and
    ``OSError`` when the lock directory is unavailable.
    """
    import fcntl
    lock_file = lock_path(name)
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, flags)
    except Exception:
        os.close(fd)
        raise
    return fd


def release_file_lock(fd):
    """Release a lock fd returned by :func:`acquire_file_lock`."""
    if fd is None:
        return
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def file_lock_held(name="scan"):
    """Best-effort probe: is the named advisory lock currently held?"""
    try:
        fd = acquire_file_lock(name, blocking=False)
    except BlockingIOError:
        return True
    except Exception:
        return False
    release_file_lock(fd)
    return False


# --------------------------------------------------------------------------- #
# Kubernetes namespaces
# --------------------------------------------------------------------------- #
# GROUP_NS holds the per-group work containers ("groups" in the UI).
GROUP_NS = _env("YATTERRA_GROUP_NS", "clouds")
INFRA_NS = _env("YATTERRA_INFRA_NS", "platform-infra")
# Node that hosts the stateful infra workloads (hostPath data). No real node
# name is baked in; deployments must set YATTERRA_INFRA_NODE / DEFAULT_NODE.
INFRA_NODE = _env("YATTERRA_INFRA_NODE", "")
DEFAULT_NODE = _env("YATTERRA_DEFAULT_NODE", INFRA_NODE)

# In-cluster service endpoints (depend on the namespaces above).
MYSQL_SERVICE = _env("YATTERRA_MYSQL_SERVICE",
                     f"mysql.{INFRA_NS}.svc.cluster.local")
REDIS_SERVICE = _env("YATTERRA_REDIS_SERVICE",
                     f"redis.{INFRA_NS}.svc.cluster.local")
QDRANT_SERVICE = _env("YATTERRA_QDRANT_SERVICE",
                      f"qdrant.{INFRA_NS}.svc.cluster.local")
MINIO_SERVICE = _env("YATTERRA_MINIO_SERVICE",
                     f"minio.{INFRA_NS}.svc.cluster.local")
POSTGRES_SERVICE = _env("YATTERRA_POSTGRES_SERVICE",
                        f"postgres.{INFRA_NS}.svc.cluster.local")
CLICKHOUSE_SERVICE = _env("YATTERRA_CLICKHOUSE_SERVICE",
                          f"langfuse-clickhouse.{INFRA_NS}.svc.cluster.local")
KAFKA_SERVICE = _env("YATTERRA_KAFKA_SERVICE",
                     f"kafka.{INFRA_NS}.svc.cluster.local")

# Default service ports (shared by API projections / manifests).
MYSQL_HOST = _env("YATTERRA_MYSQL_HOST", "")
MYSQL_PORT = _int("YATTERRA_MYSQL_PORT", 3306)
REDIS_PORT = _int("YATTERRA_REDIS_PORT", 6379)
QDRANT_PORT = _int("YATTERRA_QDRANT_PORT", 6333)
MINIO_PORT = _int("YATTERRA_MINIO_PORT", 9000)
MINIO_CONSOLE_NODEPORT = _int("YATTERRA_MINIO_CONSOLE_NODEPORT", 30091)
MINIO_CONSOLE_PUBLIC = _int("YATTERRA_MINIO_CONSOLE_PUBLIC", 24001)
POSTGRES_PORT = _int("YATTERRA_POSTGRES_PORT", 5432)
QDRANT_GRPC_PORT = _int("YATTERRA_QDRANT_GRPC_PORT", 6334)
CLICKHOUSE_HTTP_PORT = _int("YATTERRA_CLICKHOUSE_HTTP_PORT", 8123)
CLICKHOUSE_NATIVE_PORT = _int("YATTERRA_CLICKHOUSE_NATIVE_PORT", 9000)
KAFKA_PORT = _int("YATTERRA_KAFKA_PORT", 9092)

# ARTEX 自主渗透平台（group-artex pod 的 Go 单体后端）。安全巡检板通过它的
# HTTP API 驱动端到端渗透测试：yatterra 侧不需要它的管理员口令——直接读它的
# HS256 签名密钥(jwt.key)自签一枚 JWT 调用 /api/*（见 artex_svc.py）。
ARTEX_URL = _env("YATTERRA_ARTEX_URL", "")
ARTEX_KEY_FILE = _env("YATTERRA_ARTEX_KEY_FILE",
                      os.path.join(ROOT, "artex", "jwt.key"))
# ARTEX AI 工作台：本地标签/队列库、调度参数、仓库映射与 GitHub issue。
ARTEX_AI_DB = _env("YATTERRA_ARTEX_AI_DB", "")
ARTEX_AI_INTERVAL_S = _int("YATTERRA_ARTEX_AI_INTERVAL_S", 300)
ARTEX_AI_BATCH_SIZE = _int("YATTERRA_ARTEX_AI_BATCH", 8)
ARTEX_AI_CONCURRENCY = _int("YATTERRA_ARTEX_AI_CONCURRENCY", 3)
ARTEX_AI_TICK_CAP = _int("YATTERRA_ARTEX_AI_TICK_CAP", 60)
ARTEX_AI_AUTO = _env("YATTERRA_ARTEX_AI_AUTO", "1") not in (
    "0", "false", "off", "no", "False")
ARTEX_PUBLIC_URL = _env("YATTERRA_ARTEX_PUBLIC_URL", "")
GITHUB_GH_HOSTS_FILE = _env(
    "YATTERRA_GH_HOSTS_FILE",
    os.path.join(os.path.expanduser("~"), ".config", "gh", "hosts.yml"))

# --------------------------------------------------------------------------- #
# Public entry (relay domain + port scheme)
# --------------------------------------------------------------------------- #
DOMAIN = _env("YATTERRA_DOMAIN", "example.com")
PUBLIC_HOST = _env("YATTERRA_PUBLIC_HOST", DOMAIN)
PUBLIC_SCHEME = _env("YATTERRA_PUBLIC_SCHEME", "https")
# Display label for the relay host in the UI (defaults to the public host).
RELAY_DISPLAY_HOST = _env("YATTERRA_RELAY_DISPLAY_HOST", PUBLIC_HOST)
# Optional mapping of relay-local service tunnel ports (JSON object in env).
RELAY_PORTS = _json_port_map("YATTERRA_RELAY_PORTS")

# Public port bases: group index i → SSH 22000+i, web 23000+i.
SSH_PUBLIC_BASE = _int("YATTERRA_SSH_PUBLIC_BASE", 22000)
WEB_PUBLIC_BASE = _int("YATTERRA_WEB_PUBLIC_BASE", 23000)
RELAY_PORT_BASE = _int("YATTERRA_RELAY_PORT_BASE", WEB_PUBLIC_BASE)
PLATFORM_GUI_PORT = _int("YATTERRA_GUI_PORT", 24000)
# frpc maps public relay ports onto internal ports by this offset (e.g.
# 23000 -> 13000). Configurable for non-default relay layouts.
FRPC_INTERNAL_PORT_OFFSET = _int("YATTERRA_FRPC_INTERNAL_PORT_OFFSET", 10000)
RELAY_LISTEN_RE = _env(
    "YATTERRA_RELAY_LISTEN_RE",
    rf"{WEB_PUBLIC_BASE // 1000}\d{{3}}|{PLATFORM_GUI_PORT}")


def public_url(port=None):
    """Public URL for this relay host, optionally with an explicit port."""
    base = f"{PUBLIC_SCHEME}://{PUBLIC_HOST}"
    return f"{base}:{port}" if port else base


PLATFORM_URL = _env("YATTERRA_PLATFORM_URL", public_url(PLATFORM_GUI_PORT))

# Host the platform console is served under. The console has exactly ONE public
# origin: cookies are scoped per host, so serving it on both `cloud.<domain>`
# (443, via the nginx_proxy container) and `<domain>:24000` (via https-web.conf)
# would split sessions — a login on one entry looks logged-out on the other.
# Everything (OAuth redirect_uri, deploy REPORT_URL, PWA start_url) must agree.
PLATFORM_HOST = _env("YATTERRA_PLATFORM_HOST", f"cloud.{DOMAIN}")
SSO_HOST = _env("YATTERRA_SSO_HOST", f"sso.{DOMAIN}")

# Canonical console URL — single origin, no explicit port.
PLATFORM_CONSOLE_URL = _env("YATTERRA_PLATFORM_CONSOLE_URL",
                            f"{PUBLIC_SCHEME}://{PLATFORM_HOST}")

# --------------------------------------------------------------------------- #
# Host data roots (hostPath volumes)
# --------------------------------------------------------------------------- #
GROUP_DATA_ROOT = _env("YATTERRA_GROUP_DATA_ROOT", "/srv/data/groups")
# Cross-node read-write sync disk. Same path on every node: local dir on the
# platform node, NFS mount (from the platform node) on remote nodes. Mounted
# into every group pod at /interop.
INTEROP_ROOT = _env("YATTERRA_INTEROP_ROOT", os.path.join(ROOT, "interop"))
SHARED_ROOT = _env("YATTERRA_SHARED_ROOT", "/srv/data/shared")
DB_DATA_ROOT = _env("YATTERRA_DB_DATA_ROOT", "/srv/data/db")
MINIO_DATA_ROOT = _env("YATTERRA_MINIO_DATA_ROOT", "/srv/data/minio")
HONEYPOT_DIR = _env("YATTERRA_HONEYPOT_DIR", "/srv/data/honeypot")
PRESSURE_DIR = _env("YATTERRA_PRESSURE_DIR",
                    os.path.join(SHARED_ROOT, "pressure"))
DISK_MOUNTS = _list("YATTERRA_DISK_MOUNTS", ["/", "/srv/data"])

# --------------------------------------------------------------------------- #
# frp — frpc admin API (used to reload tunnels)
# --------------------------------------------------------------------------- #
FRPC_FILE = _env("YATTERRA_FRPC_FILE", "/etc/frp/frpc.toml")
PLATFORM_LOCAL_PORT = _int("YATTERRA_PLATFORM_LOCAL_PORT", 8090)
FRPC_ADMIN_HOST = _env("FRPC_ADMIN_HOST", "127.0.0.1")
FRPC_ADMIN_PORT = _int("FRPC_ADMIN_PORT", 7500)
FRPC_ADMIN_URL = _env("FRPC_ADMIN_URL",
                      f"http://{FRPC_ADMIN_HOST}:{FRPC_ADMIN_PORT}")
FRPC_ADMIN_USER = _env("FRPC_ADMIN_USER", "admin")
FRPC_ADMIN_PASS = _env("FRPC_ADMIN_PASS", "")   # required; set in .env

# --------------------------------------------------------------------------- #
# Public relay server (managed over SSH via remote_hosts.json)
# --------------------------------------------------------------------------- #
RELAY_HOST_NAME = _env("YATTERRA_RELAY_HOST", "relay")


def relay_probe_host():
    """Reachable host to probe relay listeners (never a remote_hosts entry
    name unless explicitly configured that way)."""
    return (_env("YATTERRA_RELAY_CONNECT_HOST", "")
            or _env("YATTERRA_RELAY_HOST", "")
            or _env("YATTERRA_PUBLIC_HOST", "")
            or PUBLIC_HOST or DOMAIN)


NGINX_PROXY_CONF = _env("YATTERRA_NGINX_PROXY_CONF",
                        "/etc/nginx/conf.d/relay-proxy.conf")
NGINX_PROXY_CONTAINER = _env("YATTERRA_NGINX_PROXY_CONTAINER",
                             "nginx-proxy")
# Path the proxy conf is mounted at *inside* the container. The container runs
# `nginx -c <this>`, so -t/-T checks must target it explicitly (the default
# /etc/nginx/nginx.conf is the unused image default).
NGINX_PROXY_CONTAINER_CONF = _env("YATTERRA_NGINX_PROXY_CONTAINER_CONF",
                                  "/etc/nginx/custom.conf")
NGINX_WEB_CONF = _env("YATTERRA_NGINX_WEB_CONF",
                      "/etc/nginx/sites-available/https-web.conf")
NGINX_SSL_CERT = _env("YATTERRA_NGINX_SSL_CERT",
                      f"/etc/nginx/ssl/{DOMAIN}/fullchain.pem")
NGINX_SSL_KEY = _env("YATTERRA_NGINX_SSL_KEY",
                     f"/etc/nginx/ssl/{DOMAIN}/privkey.pem")
# Subdomains that the proxy manager must never hand out.
RESERVED_SUBDOMAINS = set(_list(
    "YATTERRA_RESERVED_SUBDOMAINS",
    ["www", "cloud", "sso", "admin"]))

# Extra public entry hostnames (e.g. a Cloudflare Tunnel backup domain) that the
# platform will accept as a valid origin when building OAuth redirect_uri values.
# Comma-separated. Empty by default — the primary relay host is always allowed.
EXTRA_PUBLIC_HOSTS = _list("YATTERRA_EXTRA_PUBLIC_HOSTS", [])

# Domain attribute(s) for the session cookie, comma-separated. Cookies ignore
# the port, so the registrable domain lets every console entry on the SAME
# domain share one session — e.g. `cloud.<domain>` (443, nginx_proxy) and
# `<domain>:24000` (https-web.conf) stop looking logged-out to each other.
# Origins on a DIFFERENT registrable domain (e.g. a Cloudflare Tunnel backup
# domain) still get their own session: a cookie can never span registrable
# domains, and that is deliberate. Empty = host-only cookie (previous behaviour).
SESSION_COOKIE_DOMAINS = _list("YATTERRA_SESSION_COOKIE_DOMAINS", [f".{DOMAIN}"])

# Cookie scopes the session cookie USED to live on and no longer does.  Browsers
# may still hold a stale cookie under a legacy scope (e.g. after the cookie
# moved to host-only), which would then be sent alongside the live one; the app
# evicts those on response.  Never overlaps SESSION_COOKIE_DOMAINS in practice.
SESSION_COOKIE_LEGACY_DOMAINS = _list(
    "YATTERRA_SESSION_COOKIE_LEGACY_DOMAINS", [f".{DOMAIN}"])

# --------------------------------------------------------------------------- #
# Remote terminal / defense / OAuth / DNS configuration
# --------------------------------------------------------------------------- #
# Pods routed to a remote tmux host instead of kubectl PTY. Empty defaults
# disable the remote backend gracefully; the legacy tencentcloud pod name is
# inferred only when the legacy TENCENT_HOST setting is present.
_LEGACY_REMOTE_TERMINAL_HOST = _env("YATTERRA_TENCENT_HOST", "")
REMOTE_TERMINAL_HOST = _env("YATTERRA_REMOTE_TERMINAL_HOST",
                            _LEGACY_REMOTE_TERMINAL_HOST)
_REMOTE_TERMINAL_DEFAULT_PODS = (
    ["tencentcloud"]
    if (_LEGACY_REMOTE_TERMINAL_HOST or _env("YATTERRA_REMOTE_TERMINAL_HOST", ""))
    else []
)
REMOTE_TERMINAL_PODS = _list("YATTERRA_REMOTE_TERMINAL_PODS",
                             _list("YATTERRA_REMOTE_TERMINAL_POD",
                                   _REMOTE_TERMINAL_DEFAULT_PODS))
REMOTE_TERMINAL_USER = _env("YATTERRA_REMOTE_TERMINAL_USER", "root")
REMOTE_TERMINAL_PORT = _int("YATTERRA_REMOTE_TERMINAL_PORT", 22)
REMOTE_TERMINAL_KEY = _env(
    "YATTERRA_REMOTE_TERMINAL_KEY",
    _env("YATTERRA_TENCENT_KEY", path(".ssh", "tencentcloud_ed25519")))

DEFENSE_HOST = _env("YATTERRA_DEFENSE_HOST", RELAY_HOST_NAME)
DEFENSE_JAILS = _list("YATTERRA_DEFENSE_JAILS",
                      ["frp-ssh", "honeypot-connect", "sshd"])

SSEMARKET_OAUTH_APP_ID = _env("SSEMARKET_OAUTH_APP_ID", "")
SSEMARKET_OAUTH_SCOPE = _env("SSEMARKET_OAUTH_SCOPE", "read_basic")
# In-cluster UniSSO endpoint for token/userinfo (browser authorize is public).
UNISSO_INTERNAL_BASE = _env("UNISSO_OAUTH_INTERNAL_BASE",
                            "http://127.0.0.1:32004")

# DNS servers injected into Windows VM groups (dnsmasq upstream).
CLUSTER_DNS_SERVER = _env("YATTERRA_CLUSTER_DNS_SERVER", "10.43.0.10")
PUBLIC_DNS_SERVERS = _list("YATTERRA_PUBLIC_DNS_SERVERS", ["223.5.5.5"])
DNS_SERVERS = _list("YATTERRA_DNS_SERVERS", [])


def dns_servers():
    """Return the DNS server list for guest/Windows VMs (env-overridable)."""
    raw = _env("YATTERRA_DNS_SERVERS", "")
    if raw:
        return [item.strip() for item in raw.split(",") if item.strip()]
    if DNS_SERVERS:
        return list(DNS_SERVERS)
    cluster = _env("YATTERRA_CLUSTER_DNS_SERVER", CLUSTER_DNS_SERVER)
    public = _list("YATTERRA_PUBLIC_DNS_SERVERS", PUBLIC_DNS_SERVERS)
    out = [cluster] if cluster else []
    out.extend(public)
    return out


# Script invoked after a matching sseapi push webhook (optional hook).
SSEAPI_MIRROR_SYNC = _env("YATTERRA_SSEAPI_MIRROR_SYNC",
                          path("scripts", "sseapi-mirror-sync.sh"))

# --------------------------------------------------------------------------- #
# Agent harnesses (per-user orchestration DAGs)
# --------------------------------------------------------------------------- #
HARNESSES_DIR = _env("YATTERRA_HARNESSES_DIR", os.path.join(ROOT, "harnesses"))
HARNESSES_PUBLIC_DIR = _env("YATTERRA_HARNESSES_PUBLIC_DIR",
                            os.path.join(ROOT, "harnesses_public"))

# --------------------------------------------------------------------------- #
# Group work container
# --------------------------------------------------------------------------- #
GPU_COUNT = _int("YATTERRA_GPU_COUNT", 3)
# Container name inside the pod, and the unprivileged login user inside it.
GROUP_CONTAINER = _env("YATTERRA_GROUP_CONTAINER", "ubuntu")
CLOUD_USER = _env("YATTERRA_CLOUD_USER", "cloud")
CLOUD_UID = _int("YATTERRA_CLOUD_UID", 1000)
# Env var the container entrypoint reads to set the login password.
PASSWORD_ENV = _env("YATTERRA_PASSWORD_ENV", "CLOUD_PASSWORD")

# --------------------------------------------------------------------------- #
# Default outbound proxy for group pods
# --------------------------------------------------------------------------- #
# Every pod (container env + supervised programs) points at the host's mihomo
# core. Routing policy lives on the proxy (mode: rule = CN direct / foreign
# proxied), so pods need no policy of their own — they only need to point here.
# A group can override any of these via its custom env vars.
def _guess_lan_ip():
    """Best-effort local address of the default route (no packet is sent).

    Falls back to hostname resolution; deployments should set
    YATTERRA_PROXY_HOST explicitly when the route source is ambiguous.
    """
    import socket
    probe_ip = _env("YATTERRA_ROUTE_PROBE_IP", "1.1.1.1")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((probe_ip, 80))
        addr = s.getsockname()[0]
        if addr and not addr.startswith("127."):
            return addr
    except Exception:
        pass
    finally:
        s.close()
    try:
        for addr in socket.gethostbyname_ex(socket.gethostname())[2]:
            if addr and not addr.startswith("127."):
                return addr
    except Exception:
        pass
    return ""

PROXY_HOST = _env("YATTERRA_PROXY_HOST", _guess_lan_ip())
PROXY_PORT = _env("YATTERRA_PROXY_PORT", "7890")
PROXY_URL = _env("YATTERRA_PROXY_URL", f"http://{PROXY_HOST}:{PROXY_PORT}" if PROXY_HOST else "")
EXTRA_NO_PROXY = _list("YATTERRA_EXTRA_NO_PROXY", [])
# Never proxied: loopback, RFC1918 + cluster CIDRs, cluster DNS suffixes, own domains.
NO_PROXY = _env("YATTERRA_NO_PROXY", ",".join([
    "localhost", "127.0.0.1", "::1", "0.0.0.0",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "10.42.0.0/16", "10.43.0.0/16",
    ".svc", ".svc.cluster.local", ".cluster.local", ".local",
    DOMAIN, f".{DOMAIN}", f"cloud.{DOMAIN}", f"api.{DOMAIN}",
    *EXTRA_NO_PROXY,
]))


def public_config():
    """Non-secret site display configuration for the UI.

    Only hostnames/namespaces/port bases meant for display are returned; no
    credentials, internal DB addresses, or SSH hosts.
    """
    return {
        "domain": DOMAIN,
        "public_host": PUBLIC_HOST,
        "public_scheme": PUBLIC_SCHEME,
        "platform_host": PLATFORM_HOST,
        "infra_ns": INFRA_NS,
        "group_ns": GROUP_NS,
        "services": {
            "minio": MINIO_SERVICE,
            "mysql": MYSQL_SERVICE,
            "redis": REDIS_SERVICE,
            "qdrant": QDRANT_SERVICE,
            "postgres": POSTGRES_SERVICE,
            "clickhouse": CLICKHOUSE_SERVICE,
            "kafka": KAFKA_SERVICE,
        },
        "ports": {
            "minio": MINIO_PORT,
            "mysql": MYSQL_PORT,
            "redis": REDIS_PORT,
            "qdrant": QDRANT_PORT,
            "qdrant_grpc": QDRANT_GRPC_PORT,
            "postgres": POSTGRES_PORT,
            "clickhouse": CLICKHOUSE_HTTP_PORT,
            "clickhouse_native": CLICKHOUSE_NATIVE_PORT,
            "kafka": KAFKA_PORT,
        },
        "default_node": DEFAULT_NODE,
        "relay_host": _env("YATTERRA_RELAY_DISPLAY_HOST", RELAY_DISPLAY_HOST),
        "relay_port_base": RELAY_PORT_BASE,
        "relay_ports": _json_port_map("YATTERRA_RELAY_PORTS") or dict(RELAY_PORTS),
        "ssh_port_base": SSH_PUBLIC_BASE,
        "gui_port": PLATFORM_GUI_PORT,
        "reserved_subdomains": sorted(RESERVED_SUBDOMAINS),
    }


def proxy_env_defaults():
    """Proxy env for one group. Empty if no proxy host is known, so a missing
    proxy degrades to the previous (direct) behaviour instead of breaking pods."""
    if not PROXY_URL:
        return {}
    return {
        "HTTP_PROXY": PROXY_URL, "HTTPS_PROXY": PROXY_URL, "ALL_PROXY": PROXY_URL,
        "NO_PROXY": NO_PROXY,
        "http_proxy": PROXY_URL, "https_proxy": PROXY_URL, "all_proxy": PROXY_URL,
        "no_proxy": NO_PROXY,
    }


def proxy_auto_enabled(group_env):
    """Whether a group wants the default outbound proxy injected into the Pod.

    A group can opt out by setting ``YATTERRA_PROXY_MODE`` in its custom env to
    off / manual / 0 / false / no (case-insensitive). The Pod then starts with
    **no** proxy env and reaches the internet only after the interactive
    ``proxy on`` command (the opt-in shell helper sourced from ~/.bashrc).
    Anything else, or unset, keeps the historical always-on default."""
    mode = str((group_env or {}).get("YATTERRA_PROXY_MODE", "auto")).strip().lower()
    return mode not in ("off", "manual", "0", "false", "no")
