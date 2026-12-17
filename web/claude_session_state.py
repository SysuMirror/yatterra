"""Claude Code session metadata and conservative auto-continue coordination."""
import json
import logging
import os
import re
import time
import uuid

log = logging.getLogger("terminal.claude")
SESSION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EVENT_STATES = {
    "UserPromptSubmit": "working", "PreToolUse": "working",
    "PostToolUse": "working", "PostToolUseFailure": "working",
    "Stop": "completed", "StopFailure": "unknown", "SessionEnd": "exited",
}
WAITING_NOTIFICATIONS = {"permission_prompt", "elicitation_dialog", "agent_needs_input"}
MAX_JSON = 64 * 1024


def enabled():
    return os.environ.get("YATTERRA_TERMINAL_CLAUDE_RECOVERY_ENABLED", "0").lower() in {"1", "true", "yes", "on"}


def auto_continue():
    return os.environ.get("YATTERRA_TERMINAL_CLAUDE_AUTO_CONTINUE", "1").lower() in {"1", "true", "yes", "on"}


def reduce_event(previous, event):
    """Return metadata only; prompts and transcript content are never retained."""
    if not isinstance(event, dict):
        return previous
    name = event.get("hook_event_name")
    session = event.get("session_id")
    if name not in EVENT_STATES and name not in {"SessionStart", "Notification"}:
        return previous
    if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
        return previous
    state = EVENT_STATES.get(name)
    if name == "Notification":
        if event.get("notification_type") not in WAITING_NOTIFICATIONS:
            return previous
        state = "waiting_user"
    if name == "SessionStart":
        state = "starting"
    # SubagentStop deliberately has no mapping and cannot complete the main turn.
    return {"session_id": session, "state": state, "last_event": name,
            "event_at": time.time(), "event_id": str(uuid.uuid4())}


def should_continue(meta, now=None, max_age=600):
    if not auto_continue() or not isinstance(meta, dict):
        return False
    if meta.get("state") != "working" or meta.get("continue_result") in {"sending", "sent", "unknown"}:
        return False
    session = meta.get("session_id")
    if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
        return False
    try:
        return (now or time.time()) - float(meta["event_at"]) <= max_age
    except (KeyError, TypeError, ValueError):
        return False


def hook_main():
    """Pod-side hook entrypoint. Fail-open: never interfere with Claude Code."""
    import sys
    import tempfile
    try:
        raw = sys.stdin.buffer.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            return
        event = json.loads(raw)
        directory = os.environ["YATTERRA_CLAUDE_STATE_DIR"]
        uid = os.environ["YATTERRA_POD_UID"]
        tid = os.environ["YATTERRA_TERMINAL_ID"]
        if not re.fullmatch(r"t_[0-9a-f]{32}", tid) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid):
            return
        meta = reduce_event(None, event)
        expected = os.environ.get("YATTERRA_CLAUDE_SESSION_ID")
        if expected and meta["session_id"] != expected:
            return
        generation = os.environ.get("YATTERRA_CLAUDE_GENERATION", "")
        if not re.fullmatch(r"[0-9a-f]{32}", generation):
            return
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
        path = os.path.join(directory, tid + ".json")
        fd, tmp = tempfile.mkstemp(prefix=".hook-", dir=directory)
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump({"terminal_id": tid, "pod_uid": uid, "generation": generation, **meta}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        pass


if __name__ == "__main__":
    hook_main()
