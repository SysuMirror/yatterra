"""Object-store helpers for terminal screen snapshots (local + optional MinIO)."""
import hashlib
import logging
import os
import re

log = logging.getLogger("terminal.snapshots.store")

ID_TAIL = re.compile(r"^[0-9]+\.[0-9]+\.ans$")


def object_store_mode():
    return os.environ.get("YATTERRA_TERMINAL_SNAPSHOT_OBJECT_STORE", "local").strip().lower()


def minio_bucket():
    return os.environ.get(
        "YATTERRA_TERMINAL_SNAPSHOT_MINIO_BUCKET", "yatterra-terminal-snapshots")


def minio_key(tid, captured_at):
    return "%s/%s.ans" % (tid, ("%.6f" % float(captured_at)))


def encode_ref(tid, captured_at, use_minio):
    if use_minio:
        return "minio:%s/%s" % (minio_bucket(), minio_key(tid, captured_at))
    return os.path.join(tid, "%.6f.ans" % float(captured_at))


def _parse_minio_ref(ref):
    if not ref.startswith("minio:"):
        return None
    rest = ref[6:]
    if "/" not in rest:
        return None
    bucket, key = rest.split("/", 1)
    return bucket, key


def put_payload(ref, payload: bytes):
    parsed = _parse_minio_ref(ref)
    if not parsed:
        return False
    import minio_svc
    bucket, key = parsed
    minio_svc.put_object(bucket, key, payload, content_type="text/plain; charset=utf-8")
    return True


def load_payload(ref, local_root, tid, meta, max_size):
    parsed = _parse_minio_ref(ref)
    if parsed:
        import minio_svc
        bucket, key = parsed
        resp, stat = minio_svc.get_object(bucket, key)
        try:
            payload = resp.read(max_size + 1)
        finally:
            try:
                resp.close()
                resp.release_conn()
            except Exception:
                pass
        if len(payload) > max_size:
            return None
        if stat.size and len(payload) != stat.size:
            return None
        if hashlib.sha256(payload).hexdigest() != meta["payload_sha256"]:
            return None
        return payload.decode("utf-8")
    if os.path.dirname(ref) != tid or not ref.endswith(".ans"):
        name = os.path.basename(ref)
        if not ID_TAIL.match(name):
            return None
    path = os.path.join(local_root, ref)
    with open(path, "rb") as fh:
        payload = fh.read(max_size + 1)
    if len(payload) > max_size:
        return None
    if hashlib.sha256(payload).hexdigest() != meta["payload_sha256"]:
        return None
    if len(payload) != meta["payload_size"]:
        return None
    return payload.decode("utf-8")