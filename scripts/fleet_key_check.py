#!/usr/bin/env python3
"""Verify every remote_hosts.json entry authenticates for the platform.

Run this right after a key rotation. It uses the *exact* ssh path the platform
uses — the entry's ``identity_file`` with ``IdentitiesOnly=yes`` +
``BatchMode=yes``, then ``sudo -n`` (see remote_hosts.run_remote) — so a host
that only answers an interactive ssh because your ssh-agent still holds an old
key is reported as failing here, instead of surfacing later as a
``Permission denied (publickey)`` in the middle of a group delete.

    python3 scripts/fleet_key_check.py

Exit status is non-zero when any host fails, so it is usable as a gate.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

# The platform root is normally supplied by systemd's EnvironmentFile; a manual
# run has none, so seed it from .env first — otherwise siteconf defaults to
# /srv/yatterra and every path (remote_hosts.json included) reads empty.
_ROOT = os.environ.get("YATTERRA_ROOT") or "/opt/yatterra"
_env_path = os.environ.get("YATTERRA_ENV_FILE") or str(Path(_ROOT) / ".env")
try:
    for _line in Path(_env_path).read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())
except OSError:
    pass

WEB = os.environ.get("YATTERRA_WEB_DIR") or "/opt/yatterra/web"
if WEB not in sys.path:
    sys.path.insert(0, WEB)

import remote_hosts  # noqa: E402


def main() -> int:
    hosts = remote_hosts.load()
    if not hosts:
        print(f"remote_hosts.json 没有条目（{remote_hosts._CONF}）")
        return 0
    width = max(len(h.get("name", "")) for h in hosts)
    bad = 0
    for h in hosts:
        name = h.get("name", "?")
        ident = h.get("identity_file") or "(密码)"
        ok, out = remote_hosts.run_remote(name, "hostname; id -un",
                                          sudo=True, timeout=25)
        lines = [ln for ln in (out or "").splitlines()
                 if ln and not ln.startswith("[exit=")]
        who = lines[-1] if lines else "?"
        good = ok and who == "root"
        if not good:
            bad += 1
        print(f"[{'OK ' if good else 'FAIL'}] {name:<{width}}  key={ident}  -> {who}"
              + ("" if good else f"   {(out or '').strip()[:180]}"))
    print()
    print("全部通过" if not bad else f"{bad} 个节点失败")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
