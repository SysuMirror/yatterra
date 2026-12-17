#!/usr/bin/env python3
"""API role entrypoint.

Expose the Flask application for Gunicorn (``run_api:app``).  Running this
module directly defaults ``YATTERRA_ROLE`` to ``api`` so API workers never
start scheduler/background loops.
"""
import os

os.environ.setdefault("YATTERRA_ROLE", "api")

from app import app  # noqa: E402

__all__ = ["app"]
