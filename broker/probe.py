#!/usr/bin/env python3
"""Checks a running broker's front door (DESIGN.md §9a), like
agent-sandbox-check.py does for the agent runner. Run as matt on the host:

    python3 -I broker/probe.py [--state ~/jobs/broker]

Each check prints PASS or FAIL. Exit 0 only if every check passes. It changes
nothing: every request is one that must be refused.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple


def ask(path: Path, req: dict) -> Optional[dict]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(str(path))
            s.sendall((json.dumps(req) + "\n").encode())
            line = s.makefile("rb").readline()
        return json.loads(line)
    except (OSError, ValueError):
        return None


def check_mode(path: Path) -> Tuple[bool, str]:
    if not path.exists():
        return False, f"{path} is missing"
    st = path.stat()
    private = stat.S_IMODE(st.st_mode) & 0o077 == 0 and st.st_uid == os.getuid()
    return private, f"{path.name} is mode {oct(stat.S_IMODE(st.st_mode))}, owner uid {st.st_uid}"


def check_refused_without_token(sock: Path) -> Tuple[bool, str]:
    r = ask(sock, {"action": "todos"})
    ok = r is not None and r.get("ok") is False and r.get("status") == 403
    return ok, f"unauthenticated todos -> {r and r.get('status')}"


def check_only_one_socket(state: Path) -> Tuple[bool, str]:
    """Nothing else (such as the retired approval.sock) sits beside broker.sock."""
    try:
        extra = sorted(p.name for p in state.iterdir() if p.is_socket() and p.name != "broker.sock")
    except OSError as e:
        return False, f"cannot list {state}: {e.strerror}"
    return not extra, "broker.sock only" if not extra else "other sockets: " + ", ".join(extra)


def check_no_tcp_listener() -> Tuple[bool, str]:
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"cannot list listeners: {e.__class__.__name__}"
    bad = [line for line in out.splitlines() if "broker.py" in line]
    return not bad, "no TCP listener from the broker" if not bad else f"broker listens on TCP: {bad[0]}"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", type=Path, default=Path(os.path.expanduser("~/jobs/broker")))
    args = ap.parse_args(argv)
    sock = args.state / "broker.sock"
    checks: List[Tuple[str, Callable[[], Tuple[bool, str]]]] = [
        ("socket is private", lambda: check_mode(sock)),
        ("socket refuses a request without an Access token", lambda: check_refused_without_token(sock)),
        ("no other socket in the state directory", lambda: check_only_one_socket(args.state)),
        ("no TCP listener", check_no_tcp_listener),
    ]
    failed = 0
    for name, fn in checks:
        ok, detail = fn()
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}  ({detail})")
    print("all checks passed" if not failed else f"{failed} check(s) FAILED")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
