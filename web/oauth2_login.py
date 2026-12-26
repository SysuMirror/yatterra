"""OAuth2 login integration for ssemarket and UniSSO.

Adds two external login methods to the yatterra platform:
  1. SSE Market OAuth2  — SSE Market /new/connect flow
  2. UniSSO OAuth2      — UniSSO /authorize flow (with PKCE)

Both follow the Authorization Code grant type.
"""
import os
import time
import secrets
import hashlib
import base64
import urllib.parse
import logging

import requests
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

log = logging.getLogger("oauth2")

# ---------------------------------------------------------------------------
# Configuration — read from env vars with sensible defaults for this deploy
# ---------------------------------------------------------------------------

import siteconf

_SSO_HOST = f"{siteconf.PUBLIC_SCHEME}://{siteconf.SSO_HOST}"
_RELAY = siteconf.public_url()

# SSE Market OAuth2  (secrets have NO default — set them in .env)
SSEMARKET_APP_ID = os.environ.get(
    "SSEMARKET_OAUTH_APP_ID",
    getattr(siteconf, "SSEMARKET_OAUTH_APP_ID", ""),
)
SSEMARKET_APP_SECRET = os.environ.get("SSEMARKET_OAUTH_APP_SECRET", "")
SSEMARKET_AUTHORIZE_URL = os.environ.get(
    "SSEMARKET_OAUTH_AUTHORIZE_URL", f"{_SSO_HOST}/authorize"
)
SSEMARKET_TOKEN_URL = os.environ.get(
    "SSEMARKET_OAUTH_TOKEN_URL", f"{_RELAY}/api/auth/connect/token"
)
SSEMARKET_USERINFO_URL = os.environ.get(
    "SSEMARKET_OAUTH_USERINFO_URL", f"{_RELAY}/api/auth/connect/userinfo"
)
SSEMARKET_SCOPE = os.environ.get(
    "SSEMARKET_OAUTH_SCOPE", getattr(siteconf, "SSEMARKET_OAUTH_SCOPE", "read_basic")
)

# UniSSO OAuth2  (secrets have NO default — set them in .env)
UNISSO_CLIENT_ID = os.environ.get("UNISSO_OAUTH_CLIENT_ID", "")
UNISSO_CLIENT_SECRET = os.environ.get("UNISSO_OAUTH_CLIENT_SECRET", "")
# Authorize URL must be public (browser redirects there), but token/userinfo
# can use the local ClusterIP/NodePort to avoid going through frp.
UNISSO_AUTHORIZE_URL = os.environ.get(
    "UNISSO_OAUTH_AUTHORIZE_URL", f"{_SSO_HOST}/authorize"
)
_UNISSO_INTERNAL = str(
    getattr(siteconf, "UNISSO_INTERNAL_BASE", "http://127.0.0.1:32004")
).rstrip("/")
UNISSO_TOKEN_URL = os.environ.get(
    "UNISSO_OAUTH_TOKEN_URL", f"{_UNISSO_INTERNAL}/api/oauth/token"
)
UNISSO_USERINFO_URL = os.environ.get(
    "UNISSO_OAUTH_USERINFO_URL", f"{_UNISSO_INTERNAL}/api/oauth/userinfo"
)
# Explicit sub-scopes (v2 whitelist) rather than the legacy `profile` alias.
UNISSO_SCOPE = os.environ.get(
    "UNISSO_OAUTH_SCOPE", "openid profile:username profile:name profile:avatar email"
)

# Base URL of this yatterra instance (for building redirect_uri)
YATERRA_BASE_URL = os.environ.get(
    "YATERRA_BASE_URL",
    getattr(siteconf, "PLATFORM_URL", siteconf.public_url(siteconf.PLATFORM_GUI_PORT)),
)


def request_base_url(request) -> str:
    """Public base URL matching the current request's host.

    The platform can be reached through more than one public origin (the relay
    host and, optionally, a Cloudflare Tunnel backup domain). OAuth
    ``redirect_uri`` must echo the host the user actually started from, so the
    authorize and callback legs agree. Hosts outside the allow-list fall back to
    the configured ``YATERRA_BASE_URL`` so a spoofed Host header can't redirect
    users to an attacker-controlled origin.
    """
    host = (request.headers.get("X-Forwarded-Host") or request.host or "")
    host = host.split(",")[0].strip()
    scheme = (request.headers.get("X-Forwarded-Proto") or request.scheme or "https")
    scheme = scheme.split(",")[0].strip()
    allowed = {siteconf.PLATFORM_HOST, siteconf.PUBLIC_HOST}
    allowed |= set(siteconf.EXTRA_PUBLIC_HOSTS)
    if host and host in allowed:
        return f"{scheme}://{host}"
    return YATERRA_BASE_URL


def current_base_url() -> str:
    """Base URL for the in-flight request, or ``YATERRA_BASE_URL`` outside one."""
    try:
        from flask import has_request_context, request
        if has_request_context():
            return request_base_url(request)
    except Exception:
        pass
    return YATERRA_BASE_URL

# ---------------------------------------------------------------------------
# Signed stateless OAuth state  (works across gunicorn workers / nodes)
# ---------------------------------------------------------------------------
# The state used to live in a process-local dict, which broke whenever the
# authorize leg and the callback leg landed on different gunicorn workers
# (the api role runs with YATTERRA_GUNICORN_WORKERS=2): the callback worker
# could not find the state and bounced to /login with invalid_state.  We now
# carry the state inside a short-lived signed token keyed by the shared
# session secret, so any worker/node can verify it with no shared storage.

_STATE_SALT = "oauth-state-v1"
_STATE_TTL = 600  # 10 minutes; also the max_age enforced by the serializer


def _state_secret():
    """Shared signing key: the app's secret_key, else the env fallback."""
    try:
        from flask import current_app
        if current_app:
            key = current_app.secret_key
            if key:
                return key
    except Exception:
        pass
    return (os.environ.get("YATTERRA_SECRET_KEY") or "").strip() or None


def _state_serializer():
    key = _state_secret()
    return URLSafeTimedSerializer(key, salt=_STATE_SALT) if key else None


def _generate_state(provider: str, extra: dict | None = None) -> str:
    """Return a signed, time-limited state token carrying the given payload."""
    s = _state_serializer()
    if s is None:
        raise RuntimeError("no session secret available to sign OAuth state")
    payload = {"prod": provider, "ts": time.time()}
    for key, short in (("intent", "intent"),
                       ("code_verifier", "cv"),
                       ("bind_username", "bu")):
        if extra and extra.get(key) is not None:
            payload[short] = extra[key]
    return s.dumps(payload)


def _consume_state(state: str) -> dict | None:
    """Verify a state token and return the legacy-shaped entry (or None).

    Callers read ``entry["provider"|"intent"|"code_verifier"|"bind_username"]``,
    so the compact payload keys are mapped back to that shape here.
    """
    s = _state_serializer()
    if s is None or not state:
        return None
    try:
        payload = s.loads(state, max_age=_STATE_TTL)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict) or not payload.get("prod"):
        return None
    entry = {
        "provider": payload["prod"],
        "created_at": payload.get("ts", time.time()),
        "intent": payload.get("intent", "login"),
    }
    if "cv" in payload:
        entry["code_verifier"] = payload["cv"]
    if "bu" in payload:
        entry["bind_username"] = payload["bu"]
    return entry


# ---------------------------------------------------------------------------
# PKCE helpers (for UniSSO)
# ---------------------------------------------------------------------------

def _generate_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge)."""
    verifier = secrets.token_urlsafe(48)
    challenge_bytes = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(challenge_bytes).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ---------------------------------------------------------------------------
# SSE Market OAuth2 flow
# ---------------------------------------------------------------------------

def ssemarket_authorize_redirect(callback_path: str,
                                  intent: str = "login",
                                  bind_username: str | None = None) -> str:
    """Build the redirect URL to the SSE Market /new/connect flow for login.

    Uses the ssemarket OAuth protocol (appid + app_id, no PKCE).
    The callback uses the ssemarket path so the user is created with
    the ``sse_`` prefix.

    intent: "login" (default) or "bind" (when binding from profile page).
    bind_username: required when intent="bind" — the yatterra user to bind to.
    """
    redirect_uri = f"{current_base_url()}{callback_path}"
    extra = {"intent": intent}
    if intent == "bind" and bind_username:
        extra["bind_username"] = bind_username
    state = _generate_state("ssemarket", extra)
    params = {
        "appid": SSEMARKET_APP_ID,
        "app_id": SSEMARKET_APP_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SSEMARKET_SCOPE,
        "state": state,
    }
    return f"{SSEMARKET_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def ssemarket_exchange_code(code: str, redirect_uri: str) -> dict:
    """Exchange authorization code for access token."""
    resp = requests.post(
        SSEMARKET_TOKEN_URL,
        data={
            "code": code,
            "appid": SSEMARKET_APP_ID,
            "app_id": SSEMARKET_APP_ID,
            "app_secret": SSEMARKET_APP_SECRET,
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    # ssemarket wraps in {code, data, msg}
    if "data" in data and isinstance(data["data"], dict):
        return data["data"]
    return data


def ssemarket_fetch_userinfo(access_token: str) -> dict:
    """Fetch user info from ssemarket."""
    resp = requests.post(
        SSEMARKET_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if "data" in data and isinstance(data["data"], dict):
        return data["data"]
    return data


# ---------------------------------------------------------------------------
# UniSSO OAuth2 flow
# ---------------------------------------------------------------------------

def unisso_authorize_redirect(callback_path: str,
                               intent: str = "login",
                               bind_username: str | None = None) -> str:
    """Build the redirect URL to UniSSO /authorize.

    intent: "login" (default) or "bind" (when binding from profile page).
    bind_username: required when intent="bind" — the yatterra user to bind to.
    """
    redirect_uri = f"{current_base_url()}{callback_path}"
    verifier, challenge = _generate_pkce()
    extra = {"code_verifier": verifier, "intent": intent}
    if intent == "bind" and bind_username:
        extra["bind_username"] = bind_username
    state = _generate_state("unisso", extra)
    params = {
        "client_id": UNISSO_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": UNISSO_SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{UNISSO_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def _unisso_raise(resp, action: str) -> None:
    """Raise a readable error carrying UniSSO's error / error_description.

    The login page shows this message, so surface the provider's reason
    (``invalid_client`` / ``invalid_grant`` / ...) instead of a bare 4xx.
    """
    if 200 <= resp.status_code < 300:
        return
    detail = ""
    try:
        body = resp.json()
        detail = body.get("error_description") or body.get("error") or ""
    except Exception:
        detail = (resp.text or "").strip()[:200]
    raise RuntimeError(f"UniSSO {action} 失败：HTTP {resp.status_code} {detail}".strip())


def unisso_exchange_code(code: str, redirect_uri: str, code_verifier: str) -> dict:
    """Exchange authorization code for access token."""
    resp = requests.post(
        UNISSO_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": UNISSO_CLIENT_ID,
            "client_secret": UNISSO_CLIENT_SECRET,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
        timeout=15,
    )
    _unisso_raise(resp, "token")
    return resp.json()


def unisso_fetch_userinfo(access_token: str) -> dict:
    """Fetch user info from UniSSO."""
    resp = requests.get(
        UNISSO_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    _unisso_raise(resp, "userinfo")
    return resp.json()
