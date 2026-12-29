"""Native WebSocket entry for persistent terminals: ``/ws/terminal/<id>``.

Frames are JSON objects with an ``op`` field mirroring Socket.IO events
(``attach``, ``input``, ``resize``, ``scroll``, ``detach``). Server replies
with ``{"event": "<name>", ...}`` — the same payloads as ``terminal_*`` emits.
"""
import json
import logging
import secrets

from flask import request
from simple_websocket import ConnectionClosed, Server

import runtime_config
import terminal_broker
from terminal_registry import TerminalError, authorize

log = logging.getLogger("terminal.ws")


def _login_ok():
    import app as app_mod
    return not app_mod.login_required()


def register_terminal_ws(app, terminal_socket):
    if runtime_config.get_role() not in ("legacy", "realtime"):
        return

    @app.route("/ws/terminal/<terminal_id>")
    def terminal_ws(terminal_id):
        if not _login_ok():
            return "", 403
        row = terminal_socket.registry.get(terminal_id)
        try:
            authorize(row["pod"])
        except TerminalError as exc:
            return exc.message, exc.status
        ws = Server(request.environ)
        sid = secrets.token_hex(16)

        def emit(event, payload):
            body = dict(payload) if isinstance(payload, dict) else {"data": payload}
            body["event"] = event
            ws.send(json.dumps(body, ensure_ascii=False))

        terminal_socket._ws_emit[sid] = emit
        terminal_broker.register_connection(sid, terminal_id)
        try:
            while True:
                try:
                    raw = ws.receive()
                except ConnectionClosed:
                    break
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    emit("terminal_error", {"code": "BAD_FRAME", "error": "无效 JSON"})
                    continue
                op = msg.get("op")
                data = msg if isinstance(msg, dict) else {}
                data.setdefault("terminal_id", terminal_id)
                with terminal_socket.bind_sid(sid):
                    try:
                        if op == "attach":
                            terminal_socket.attach(data)
                        elif op == "input":
                            terminal_socket.input(data)
                        elif op == "resize":
                            terminal_socket.resize(data)
                        elif op == "scroll":
                            terminal_socket.scroll(data)
                        elif op == "detach":
                            terminal_socket.detach(data)
                        elif op == "ping":
                            emit("pong", {})
                        else:
                            emit("terminal_error", {"code": "BAD_OP", "error": "未知 op"})
                    except TerminalError as exc:
                        emit("terminal_error", {
                            "code": exc.code, "error": exc.message,
                            "terminal_id": terminal_id,
                            "connection_id": data.get("connection_id", ""),
                        })
        finally:
            terminal_socket._ws_emit.pop(sid, None)
            with terminal_socket.bind_sid(sid):
                terminal_socket.disconnect("transport close")
            # disconnect() unregisters the conn mapping
        return ""