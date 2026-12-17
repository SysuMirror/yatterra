#!/usr/bin/env python3
"""Launch a fresh Claude process against an existing session with private hooks."""
import json
import os
import sys
import time

MODULE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_session_state.py")


def main():
    if len(sys.argv) not in (5, 6) or sys.argv[1] != "launch":
        return 2
    _, _, tid, sid, generation = sys.argv[:5]
    pod_uid = sys.argv[5] if len(sys.argv) == 6 else ""
    directory = os.path.join(os.path.dirname(os.path.abspath(__file__)), tid, generation)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    settings = os.path.join(directory, "settings.json")
    command = [sys.executable, MODULE]
    hooks = {name: [{"hooks": [{"type": "command", "command": sys.executable,
                               "args": [MODULE], "timeout": 5}]}]
             for name in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
                          "PostToolUseFailure", "Stop", "StopFailure", "Notification", "SessionEnd")}
    fd = os.open(settings, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"hooks": hooks}, fh)
    os.environ["YATTERRA_CLAUDE_GENERATION"] = generation
    os.environ["YATTERRA_POD_UID"] = pod_uid
    os.environ["YATTERRA_TERMINAL_ID"] = tid
    os.environ["YATTERRA_CLAUDE_SESSION_ID"] = sid
    os.environ["YATTERRA_CLAUDE_STATE_DIR"] = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "claude-state")
    args = ["claude", "--settings", settings]
    if sid:
        args += ["--resume", sid]
    os.execvp("claude", args)


if __name__ == "__main__":
    sys.exit(main())
