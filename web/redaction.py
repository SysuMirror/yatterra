"""Redaction helpers shared by security scans and LLM ingestion."""
import hashlib
import hmac
import os
import re
import secrets
import tempfile

_BLOCK = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?-----END \1-----", re.S)
_ASSIGN = re.compile(
    r"(?i)(?:api[_-]?key|secret|password|passwd|token|access[_-]?key|private[_-]?key)"
    r"([\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{8,})")


def redact(text, limit=1200):
    """Return bounded text with PEM blocks and likely credential values removed."""
    text = _BLOCK.sub("[REDACTED PRIVATE KEY]", str(text))
    text = _ASSIGN.sub(r"\1[REDACTED]", text)
    return text[:limit]


def load_or_create_key(path):
    """Load a persistent HMAC key, creating it atomically with mode 0600."""
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, key)
            os.fsync(fd)
        finally:
            os.close(fd)
        return key
    with os.fdopen(fd, "rb") as f:
        key = f.read()
    os.chmod(path, 0o600)
    if len(key) < 32:
        raise ValueError("invalid credential identity key")
    return key


def identity(data, key):
    """Stable, non-reversible identity; raw credentials are never persisted."""
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return hmac.new(key, data, hashlib.sha256).hexdigest()
