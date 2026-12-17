"""Fail-closed, text-only code/config patches for maintenance integrations.

This module never executes candidate content or generated commands. Callers must
explicitly construct PatchService with trusted roots and pass the artifact_id
issued by their approval workflow. It intentionally has no executor/API wiring.
"""
import ast
import configparser
import difflib
import hashlib
import json
import os
import re
import stat
import tempfile
# Temporary files are used only as inert validation copies, never executed.
import threading
import tomllib
from dataclasses import dataclass

import siteconf


class PatchError(ValueError):
    """Rejected or inconsistent patch request."""


def content_hash(data):
    return hashlib.sha256(data).hexdigest()


def trusted_uids_from_env():
    """Parse explicit uid grants; invalid/empty configuration grants nothing."""
    value = os.environ.get("YATTERRA_MAINTENANCE_TRUSTED_UIDS", "").strip()
    if not value:
        return set()
    try:
        return {int(item.strip()) for item in value.split(",") if item.strip()}
    except ValueError as exc:
        raise PatchError("YATTERRA_MAINTENANCE_TRUSTED_UIDS must be a comma-separated list of integer uids") from exc


_ALLOWED_SUFFIXES = {
    ".py": "python", ".json": "json", ".toml": "toml",
    ".ini": "ini", ".cfg": "ini", ".conf": "ini",
}
_ARTIFACT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True)
class PreparedPatch:
    artifact_id: str
    path: str
    base_hash: str
    new_hash: str
    diff: str


class PatchService:
    """Prepared artifacts live in a private directory under an authorized root.

    ``allowed_roots`` defaults to ``[root]``; there is no implicit global access.
    Both source and artifact directories are opened component-by-component with
    O_NOFOLLOW. A target must already be a regular, non-symlink text file.
    """

    def __init__(self, root=None, *, allowed_roots=None, artifact_dir=None,
                 trusted_uids=None, max_bytes=1024 * 1024):
        if root is None:
            root = siteconf.default_install_web_path()
        # Production services (notably root) must explicitly trust an sse-owned
        # tree. Never infer trust from ownership alone or accept every uid.
        if trusted_uids is None:
            trusted_uids = trusted_uids_from_env()
        if isinstance(trusted_uids, (str, bytes)):
            raise PatchError("trusted_uids must be an iterable of integer uids")
        try:
            self.trusted_uids = {0, os.geteuid(), *(int(uid) for uid in trusted_uids)}
        except (TypeError, ValueError) as exc:
            raise PatchError("trusted_uids must contain integer uids") from exc
        if not root or not os.path.isabs(root):
            raise PatchError("root must be an absolute path")
        self.root = os.path.realpath(root)
        roots = allowed_roots if allowed_roots is not None else [self.root]
        self.allowed_roots = []
        for item in roots:
            if not item or not os.path.isabs(item):
                raise PatchError("allowed roots must be absolute")
            resolved = os.path.realpath(item)
            # Do not silently turn a symlink authorization into a wider one.
            if resolved != os.path.abspath(item):
                raise PatchError("symlink roots are not allowed")
            self.allowed_roots.append(resolved)
        if self.root not in self.allowed_roots:
            raise PatchError("root must be explicitly authorized")
        if not isinstance(max_bytes, int) or not 1 <= max_bytes <= 16 * 1024 * 1024:
            raise PatchError("invalid max_bytes")
        self.max_bytes = max_bytes
        self.artifact_dir = os.path.abspath(artifact_dir or os.path.join(self.root, ".maintenance-patches"))
        if not any(os.path.commonpath([self.artifact_dir, r]) == r for r in self.allowed_roots):
            raise PatchError("artifact directory outside authorized roots")
        self._lock = threading.RLock()
        self._ensure_artifact_dir()

    def _ensure_artifact_dir(self):
        parent = os.path.dirname(self.artifact_dir)
        dfd = self._open_dir(parent)
        try:
            try:
                os.mkdir(os.path.basename(self.artifact_dir), 0o700, dir_fd=dfd)
            except FileExistsError:
                pass
        finally:
            os.close(dfd)
        dfd = self._open_dir(self.artifact_dir)
        try:
            # The directory itself must satisfy the same trust rules as parents.
            self._trusted_directory(os.fstat(dfd))
        finally:
            os.close(dfd)

    @staticmethod
    def _inside(path, root):
        return os.path.commonpath([path, root]) == root

    def _trusted_directory(self, st):
        # Check both ownership and permissions: root-owned is not sufficient when
        # group/other can write, and caller-owned is not sufficient in a sticky
        # shared directory. This is deliberately fail closed on unknown states.
        if st.st_uid not in self.trusted_uids:
            raise PatchError("directory owner is not trusted; set YATTERRA_MAINTENANCE_TRUSTED_UIDS to explicitly allow the owner uid")
        if st.st_mode & 0o022:
            raise PatchError("directory is group/world writable")

    def _open_dir(self, path):
        """Open a directory beneath an authorized root, checking every hop.

        The authorized root is the trust anchor (its ancestors are supplied by
        the caller). Every component from that anchor down must be root/service
        owned and not group/world writable. O_NOFOLLOW rejects link substitution;
        the returned fd pins the checked inode for subsequent relative operations.
        """
        path = os.path.abspath(path)
        anchors = [r for r in self.allowed_roots
                   if self._inside(path, r) or self._inside(r, path)]
        if len(anchors) != 1:
            raise PatchError("directory is not beneath exactly one authorized root")
        anchor = anchors[0]
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            parts = [part for part in anchor.split(os.sep) if part]
            relative = os.path.relpath(path, anchor)
            if relative != ".":
                parts += [part for part in relative.split(os.sep) if part not in ("", ".")]
            anchor_depth = len([part for part in anchor.split(os.sep) if part])
            for index, part in enumerate(parts):
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                if index >= anchor_depth - 1:
                    self._trusted_directory(os.fstat(nxt))
                os.close(fd)
                fd = nxt
            return fd
        except OSError as exc:
            os.close(fd)
            raise PatchError("directory is missing or contains a symlink/non-directory") from exc

    def _read_regular(self, directory_fd, name):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except OSError as exc:
            if exc.errno == 40:  # ELOOP: a symlink component
                raise PatchError("symlink target rejected") from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > self.max_bytes:
                raise PatchError("target is not a regular file or exceeds size limit")
            chunks = []
            total = 0
            while True:
                chunk = os.read(fd, min(65536, self.max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > self.max_bytes:
                    raise PatchError("file exceeds size limit")
            data = b"".join(chunks)
            if b"\0" in data:
                raise PatchError("binary content is not allowed")
            return data, st
        finally:
            os.close(fd)

    def _write_atomic(self, directory_fd, name, data, mode=0o600):
        for _ in range(20):
            tmp_name = ".maintenance-" + os.urandom(16).hex()
            try:
                fd = os.open(tmp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory_fd)
                break
            except FileExistsError:
                continue
        else:
            raise PatchError("could not allocate temporary file")
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
        except Exception:
            try:
                os.unlink(tmp_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            raise

    def _write_new_atomic(self, directory_fd, name, data):
        """Publish a new payload with O_EXCL semantics, never replacing history."""
        tmp_name = ".maintenance-" + os.urandom(16).hex()
        fd = os.open(tmp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory_fd)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            # link() atomically fails if the destination appeared meanwhile.
            os.link(tmp_name, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                    follow_symlinks=False)
            os.fsync(directory_fd)
        finally:
            try:
                os.unlink(tmp_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass

    @staticmethod
    def _decode(data):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PatchError("content must be UTF-8 text") from exc

    def _check(self, name, data):
        suffix = os.path.splitext(name)[1].lower()
        kind = _ALLOWED_SUFFIXES.get(suffix)
        if not kind:
            raise PatchError("extension is not allowlisted")
        text = self._decode(data)
        try:
            if kind == "python":
                ast.parse(text, filename=name)
            elif kind == "json":
                json.loads(text)
            elif kind == "toml":
                tomllib.loads(text)
            else:
                parser = configparser.ConfigParser(interpolation=None, strict=True)
                parser.read_string(text)
        except (SyntaxError, ValueError, configparser.Error) as exc:
            raise PatchError(f"{kind} validation failed: {exc}") from exc
        return text

    def _target(self, path):
        if not isinstance(path, str) or not path or "\0" in path:
            raise PatchError("invalid path")
        if os.path.isabs(path):
            raise PatchError("path must be relative to an authorized root")
        normalized = os.path.normpath(path)
        if normalized in (".", "..") or normalized.startswith(".." + os.sep):
            raise PatchError("path traversal rejected")
        # Match only complete path components, not names like 'root-evil'.
        matches = [r for r in self.allowed_roots if self._inside(os.path.join(r, normalized), r)]
        if len(matches) != 1:
            raise PatchError("path must resolve inside exactly one authorized root")
        root = matches[0]
        full = os.path.join(root, normalized)
        if self._inside(full, self.artifact_dir) or self._inside(self.artifact_dir, full):
            raise PatchError("cannot patch artifact storage")
        directory, name = os.path.split(full)
        dfd = self._open_dir(directory)
        try:
            directory_st = os.fstat(dfd)
            data, st = self._read_regular(dfd, name)
        except Exception:
            os.close(dfd)
            raise
        return full, root, directory, name, data, st, dfd, directory_st

    def _artifact_paths(self, artifact_id):
        if not isinstance(artifact_id, str) or not _ARTIFACT_ID.fullmatch(artifact_id):
            raise PatchError("invalid artifact_id")
        # Payloads always end in .content and metadata always ends in .json, so
        # no valid artifact_id can make one namespace alias the other.
        return (os.path.join(self.artifact_dir, artifact_id + ".content"),
                os.path.join(self.artifact_dir, artifact_id + ".json"))

    def _save(self, artifact_id, record):
        self._artifact_paths(artifact_id)  # validate before any filesystem writes
        with self._lock:
            dfd = self._open_dir(self.artifact_dir)
            try:
                payload = (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode()
                encoded = record["new_content"].encode("utf-8")
                try:
                    existing, _ = self._read_regular(dfd, artifact_id + ".content")
                except FileNotFoundError:
                    self._write_new_atomic(dfd, artifact_id + ".content", encoded)
                else:
                    if existing != encoded:
                        raise PatchError("artifact payload is immutable")
                self._write_atomic(dfd, artifact_id + ".json", payload)
            finally:
                os.close(dfd)

    def _load(self, artifact_id):
        backup, meta = self._artifact_paths(artifact_id)
        dfd = self._open_dir(self.artifact_dir)
        try:
            raw, _ = self._read_regular(dfd, artifact_id + ".json")
            record = json.loads(raw)
            candidate, _ = self._read_regular(dfd, artifact_id + ".content")
            if (not isinstance(record, dict)
                    or record.get("artifact_id") != artifact_id
                    or record.get("new_content") != self._decode(candidate)
                    or content_hash(candidate) != record.get("new_hash")):
                raise PatchError("artifact integrity check failed")
            self._check(record["path"].split(os.sep)[-1], candidate)
            return record
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise PatchError("invalid artifact metadata") from exc
        finally:
            os.close(dfd)

    def prepare(self, artifact_id, path, base_hash, content):
        """Validate an isolated candidate and persist a non-executing artifact."""
        with self._lock:
            self._artifact_paths(artifact_id)  # validate identifier first
            if not isinstance(content, str):
                raise PatchError("content must be a string")
            candidate = content.encode("utf-8")
            if len(candidate) > self.max_bytes:
                raise PatchError("content exceeds size limit")
            full, root, directory, name, current, st, checked_fd, directory_st = self._target(path)
            os.close(checked_fd)
            if content_hash(current) != base_hash:
                raise PatchError("stale base_hash")
            old_text = self._check(name, current)
            with tempfile.TemporaryDirectory(prefix="maintenance-check-") as isolated:
                copy_path = os.path.join(isolated, name)
                with open(copy_path, "wb") as f:
                    f.write(candidate)
                with open(copy_path, "rb") as f:
                    new_text = self._check(name, f.read())
            diff = "".join(difflib.unified_diff(
                old_text.splitlines(keepends=True), new_text.splitlines(keepends=True),
                fromfile=path, tofile=path, lineterm="\n"))
            record = {
                "artifact_id": artifact_id, "path": path, "resolved_path": full,
                "root": root, "base_hash": base_hash, "new_hash": content_hash(candidate),
                "new_content": new_text, "base_content": old_text, "state": "prepared",
                "mode": st.st_mode & 0o777,
                "directory_identity": [directory_st.st_dev, directory_st.st_ino],
            }
            self._save(artifact_id, record)
            return PreparedPatch(artifact_id, path, base_hash, record["new_hash"], diff)

    def _validate_target_identity(self, record):
        full, root, directory, name, current, st, dfd, directory_st = self._target(record["path"])
        try:
            if (full != record["resolved_path"] or root != record["root"]
                    or [directory_st.st_dev, directory_st.st_ino] != record["directory_identity"]):
                raise PatchError("authorization or directory identity changed")
            check_fd = self._open_dir(directory)
            try:
                if (os.fstat(check_fd).st_dev, os.fstat(check_fd).st_ino) != (directory_st.st_dev, directory_st.st_ino):
                    raise PatchError("target directory identity changed")
            finally:
                os.close(check_fd)
            latest, _ = self._read_regular(dfd, name)
            if content_hash(latest) != content_hash(current):
                raise PatchError("production file changed before operation")
            return directory, name, current, dfd, directory_st
        except Exception:
            os.close(dfd)
            raise

    def apply(self, artifact_id, expected_hash=None):
        """Persist recovery intent before replacing production, then mark applied."""
        with self._lock:
            record = self._load(artifact_id)
            expected = expected_hash if expected_hash is not None else record["base_hash"]
            if expected != record["base_hash"]:
                raise PatchError("expected_hash does not match prepared base")
            if record["state"] not in ("prepared", "applying", "applied"):
                raise PatchError("artifact is not applyable in its current state")
            _, _, current, dfd, _ = self._validate_target_identity(record)
            try:
                if content_hash(current) != expected:
                    raise PatchError("production file changed since preparation")
                # Durable intent includes both hashes and the exact backup bytes.
                # A crash before replace leaves production untouched; a crash after
                # replace is recoverable by reconcile/rollback using these hashes.
                record.update(state="applying")
                self._save(artifact_id, record)
                try:
                    self._write_atomic(dfd, record["path"].split(os.sep)[-1],
                                       record["new_content"].encode("utf-8"), record["mode"])
                except Exception:
                    # Replace failed without a confirmed new payload: restore the
                    # saved base only if production actually changed.
                    actual, _ = self._read_regular(dfd, record["path"].split(os.sep)[-1])
                    if content_hash(actual) == record["new_hash"]:
                        self._write_atomic(dfd, record["path"].split(os.sep)[-1],
                                           record["base_content"].encode("utf-8"), record["mode"])
                        record.update(state="rolled_back", rolled_back_hash=record["base_hash"])
                    else:
                        record.update(state="prepared")
                    self._save(artifact_id, record)
                    raise
            finally:
                os.close(dfd)
            try:
                record.update(state="applied", applied_hash=record["new_hash"])
                self._save(artifact_id, record)
            except Exception:
                # Production already has the candidate. Do not leave it stranded
                # behind an applying intent when metadata publication fails.
                _, _, _, rollback_fd, _ = self._validate_target_identity(record)
                try:
                    self._write_atomic(rollback_fd, record["path"].split(os.sep)[-1],
                                       record["base_content"].encode("utf-8"), record["mode"])
                finally:
                    os.close(rollback_fd)
                record.update(state="rolled_back", rolled_back_hash=record["base_hash"])
                try:
                    self._save(artifact_id, record)
                except Exception:
                    pass
                raise
            return {"artifact_id": artifact_id, "path": record["path"], "state": "applied", "hash": record["new_hash"]}

    def rollback(self, artifact_id, expected_hash=None):
        """Restore base, or confirm an interrupted operation already restored it."""
        with self._lock:
            record = self._load(artifact_id)
            if record["state"] not in ("applied", "applying"):
                raise PatchError("only an applied or applying artifact can be rolled back")
            expected = expected_hash if expected_hash is not None else record["new_hash"]
            if expected not in (record["base_hash"], record["new_hash"]):
                raise PatchError("expected_hash does not match artifact content")
            directory, name, current, dfd, _ = self._validate_target_identity(record)
            try:
                actual = content_hash(current)
                if actual == record["base_hash"]:
                    # replace never happened, or was already reversed.
                    pass
                elif actual == expected == record["new_hash"]:
                    self._write_atomic(dfd, name, record["base_content"].encode("utf-8"), record["mode"])
                else:
                    raise PatchError("production file no longer matches artifact content")
            finally:
                os.close(dfd)
            record.update(state="rolled_back", rolled_back_hash=record["base_hash"])
            self._save(artifact_id, record)
            return {"artifact_id": artifact_id, "path": record["path"], "state": "rolled_back", "hash": record["base_hash"]}

    def reconcile(self, artifact_id):
        """Resolve applying/applied intents against actual production bytes."""
        with self._lock:
            record = self._load(artifact_id)
            if record["state"] not in ("applying", "applied"):
                raise PatchError("artifact has no interrupted operation to reconcile")
            _, _, current, dfd, _ = self._validate_target_identity(record)
            try:
                actual = content_hash(current)
                if actual == record["base_hash"]:
                    record.update(state="rolled_back", rolled_back_hash=record["base_hash"])
                elif actual == record["new_hash"]:
                    record.update(state="applied", applied_hash=record["new_hash"])
                else:
                    raise PatchError("production content matches neither artifact base nor new hash")
            finally:
                os.close(dfd)
            self._save(artifact_id, record)
            return {"artifact_id": artifact_id, "path": record["path"],
                    "state": record["state"], "hash": actual}

    def verify_artifact(self, artifact_id, expected_hash=None):
        with self._lock:
            record = self._load(artifact_id)
            default = {"prepared": record["base_hash"], "applying": None,
                       "applied": record["new_hash"], "rolled_back": record["base_hash"]}[record["state"]]
            if default is None:
                raise PatchError("applying artifact must be reconciled before verification")
            expected = expected_hash if expected_hash is not None else default
            if expected not in (record["base_hash"], record["new_hash"]):
                raise PatchError("unexpected artifact hash")
            _, _, _, _, current, _, dfd, directory_st = self._target(record["path"])
            try:
                if (directory_st.st_dev, directory_st.st_ino) != tuple(record["directory_identity"]):
                    raise PatchError("target directory identity changed")
                actual = content_hash(current)
            finally:
                os.close(dfd)
            return {"artifact_id": artifact_id, "path": record["path"],
                    "state": record["state"], "expected_hash": expected,
                    "actual_hash": actual, "ok": actual == expected}
