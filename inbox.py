"""Redirect inboxes: Matt's messages to one session, and what became of them (DESIGN.md §9d).

One append-only file per session, `<inboxDir>/<sessionId>.jsonl` (dir 0700, files 0600,
matt's, never mounted into a container). Three kinds of record:

    {"kind": "message",   "id": <uuid4>, "at": ms, "text": ...}     the broker (`redirect`)
    {"kind": "delivered", "id": ..., "at": ms, "via": "PostToolUse|Stop"}   hook.py
    {"kind": "acked",     "id": ..., "at": ms}                       status_mcp (`ack`)

A message's state is folded from them: queued, then delivered, then acknowledged. Every
append and every read-then-append holds an exclusive flock on the file itself, so the
broker, the hook and the MCP server never interleave.

Stdlib only, Python 3.9 syntax: hook.py and status_mcp.py import it under `python3 -I`.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Dict, Iterator, List, Optional, Tuple

MAX_TEXT = 2000
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
VIA = ("PostToolUse", "Stop")
QUEUED, DELIVERED, ACKNOWLEDGED = "queued", "delivered", "acknowledged"


def default_dir() -> Path:
    return Path(os.path.expanduser("~/jobs/inbox"))


def path_for(inbox_dir: Path, sid: str) -> Path:
    if not SESSION_ID.fullmatch(sid):
        raise ValueError("bad session id")
    return inbox_dir / f"{sid}.jsonl"


@contextmanager
def locked(path: Path, create: bool = False) -> Iterator[IO[str]]:
    """The inbox file, open for reading and appending, under an exclusive flock.
    Without `create`, a missing file raises FileNotFoundError (nothing for this session)."""
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_APPEND | (os.O_CREAT if create else 0) | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "r+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield f   # closing the file releases the lock


def records(f: IO[str]) -> Tuple[List[Dict[str, Any]], int]:
    """Every well-formed record, and how many lines were not (a torn write, say)."""
    f.seek(0)
    out, bad = [], 0
    for line in f:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(rec, dict) and isinstance(rec.get("id"), str) and rec.get("kind") in ("message", "delivered", "acked"):
            out.append(rec)
        else:
            bad += 1
    return out, bad


def fold(recs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The messages in the order they were sent, each with its state and times."""
    msgs: Dict[str, Dict[str, Any]] = {}
    for r in recs:
        mid = r["id"]
        if r["kind"] == "message" and isinstance(r.get("text"), str) and mid not in msgs:
            msgs[mid] = {"id": mid, "at": r.get("at"), "text": r["text"], "state": QUEUED,
                         "deliveredAt": None, "via": None, "ackedAt": None}
        elif mid in msgs:
            m = msgs[mid]
            if r["kind"] == "delivered" and m["deliveredAt"] is None:
                m["deliveredAt"], m["via"] = r.get("at"), r.get("via")
                if m["state"] == QUEUED:
                    m["state"] = DELIVERED
            elif r["kind"] == "acked" and m["ackedAt"] is None:
                m["ackedAt"], m["state"] = r.get("at"), ACKNOWLEDGED
    return list(msgs.values())


def append(f: IO[str], *recs: Dict[str, Any]) -> None:
    f.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in recs))
    f.flush()
    os.fsync(f.fileno())


def now_ms() -> int:
    return int(time.time() * 1000)


def add_message(inbox_dir: Path, sid: str, text: str, at: Optional[int] = None) -> Dict[str, Any]:
    """Queue one message for a session (the broker's `redirect`)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("the message is empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"the message is longer than {MAX_TEXT} characters")
    rec = {"kind": "message", "id": str(uuid.uuid4()), "at": at if at is not None else now_ms(), "text": text}
    with locked(path_for(inbox_dir, sid), create=True) as f:
        append(f, rec)
    return rec


def messages(inbox_dir: Path, sid: str) -> Tuple[List[Dict[str, Any]], int]:
    """A session's messages and the count of unreadable lines; none when it has no inbox."""
    try:
        with locked(path_for(inbox_dir, sid)) as f:
            recs, bad = records(f)
    except FileNotFoundError:
        return [], 0
    return fold(recs), bad


def ack(inbox_dir: Path, sid: str, ids: List[str], at: Optional[int] = None) -> Tuple[List[str], List[str]]:
    """Mark messages acknowledged. Returns (acked, unknown): an id that isn't a message in
    this session's inbox is left alone. Acking twice is harmless."""
    try:
        with locked(path_for(inbox_dir, sid)) as f:
            recs, _ = records(f)
            known = {m["id"]: m for m in fold(recs)}
            done, unknown = [], []
            for mid in ids:
                if mid not in known:
                    unknown.append(mid)
                    continue
                if known[mid]["state"] != ACKNOWLEDGED:
                    append(f, {"kind": "acked", "id": mid, "at": at if at is not None else now_ms()})
                done.append(mid)
            return done, unknown
    except FileNotFoundError:
        return [], list(ids)


def wrap(msgs: List[Dict[str, Any]]) -> str:
    """What the session reads: each message marked as Matt's, from the jobs board, with its id."""
    parts = []
    for m in msgs:
        parts.append(f"Message from Matt via the jobs board (id {m['id']}):\n{m['text']}")
    ids = ", ".join(f'"{m["id"]}"' for m in msgs)
    parts.append("Matt sent this while you were working. Act on it now, adjusting your plan as it "
                 f"asks, and acknowledge it with the report_status tool: ack: [{ids}].")
    return "\n\n".join(parts)
