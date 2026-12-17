#!/usr/bin/env python3
"""Realtime role entrypoint (single-worker Socket.IO / terminal process).

Exposes both the Flask ``app`` and the Flask-SocketIO ``socketio`` instance.
Running this module directly serves the Socket.IO application on the local
bind address.
"""
import os

os.environ.setdefault("YATTERRA_ROLE", "realtime")

from app import app, socketio  # noqa: E402

__all__ = ["app", "socketio"]


if __name__ == "__main__":
    host = os.environ.get("YATTERRA_REALTIME_HOST", "127.0.0.1")
    port = int(os.environ.get("YATTERRA_REALTIME_PORT", "8090"))
    socketio.run(app, host=host, port=port, allow_unsafe_werkzeug=True)
