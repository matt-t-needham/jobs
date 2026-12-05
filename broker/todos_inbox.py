"""ai.Bix's todo suggestions: one JSON file each in the inbox, ingested into todos.db
(DESIGN.md §12; the v1 interface is fixed, and bix-ai writes to it).

This is a security boundary. The inbox is bind-mounted read-write into the ai-router
container, so whoever controls that container controls every byte, name, link and file
type in it, while this code runs as matt on the host. So:

- Each candidate is opened with O_NOFOLLOW | O_NONBLOCK relative to the inbox's own fd,
  then fstat'ed: only a regular file with one link and at most MAX_BYTES is read, and the
  bytes come from that same fd. A symlink, a hard link, a FIFO, a directory or an oversize
  file is rejected without being read. Dotfiles are in-progress writes and are left alone.
- The JSON is parsed strictly to v1: an exact key set per kind, the project pattern, the
  length limits, and ids that exist. Anything else is rejected.
- `add` becomes a state-0 todo, source `ai.bix`, by `ai.Bix (<actor>)`: whatever the file
  claims, ai.Bix can only add items the tick never starts. `complete` only records a
  suggestion for Matt (todos_db.suggest_complete); it never changes a state.
- A rejected file is renamed into inbox/rejected/ (opened O_NOFOLLOW, so a planted link
  there is never followed; if that fails the file is deleted instead) and logged as a
  WARNING naming the file and the reason, never the todo's text. An accepted file is
  deleted after its database commit.

Concurrency: the broker (on every `todos` list) and the tick both ingest. One flock, on a
lock file beside the database, serialises them, so each file is read and committed once.
The lock lives outside the inbox on purpose: anything inside it (a claim directory, a lock
file) is a path the container can replace with a link.

Stdlib only, run under `python3 -I` like the rest of broker/.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import stat
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

from broker import todos_db as DB

log = logging.getLogger("todos-inbox")

MAX_BYTES = 64 * 1024
MAX_ACTOR = 100
REJECTED = "rejected"
NAME = re.compile(r"[0-9]{1,16}-[0-9a-f]{8}\.json")
KEYS = {
    "add": ({"v", "kind", "project", "text", "actor"}, {"why", "notes"}),
    "complete": ({"v", "kind", "id", "seen_state", "actor"}, set()),
}


class Rejected(ValueError):
    """A file that isn't a valid v1 suggestion. The message names the problem, never text."""


@dataclass
class Result:
    added: int = 0
    suggested: int = 0
    rejected: List[Tuple[str, str]] = field(default_factory=list)   # (file name, reason)


def lock_path(db: Path) -> Path:
    """The ingest lock: beside the database, outside the container's reach."""
    return db.with_name(db.name + ".inbox-lock")


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)   # releases the lock


def actor_of(raw: Any) -> str:
    """The actor ai.Bix names (its model), made safe for one By line: printable only,
    whitespace collapsed, at most MAX_ACTOR characters."""
    if not isinstance(raw, str):
        raise Rejected("actor must be a string")
    clean = " ".join("".join(c if c.isprintable() else " " for c in raw).split())[:MAX_ACTOR]
    if not clean:
        raise Rejected("actor is empty")
    return clean


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse(body: bytes) -> Dict[str, Any]:
    """One file's bytes, checked against v1. Raises Rejected."""
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Rejected("not UTF-8 JSON")
    if not isinstance(doc, dict):
        raise Rejected("not a JSON object")
    if not (_int(doc.get("v")) and doc["v"] == 1):
        raise Rejected("not version 1")
    kind = doc.get("kind")
    if kind not in KEYS:
        raise Rejected("unknown kind")
    required, optional = KEYS[kind]
    keys = set(doc)
    if keys - required - optional:
        raise Rejected(f"{len(keys - required - optional)} unknown key(s) for {kind}")
    if required - keys:
        raise Rejected(f"missing key(s) for {kind}: " + ", ".join(sorted(required - keys)))
    out: Dict[str, Any] = {"kind": kind, "actor": actor_of(doc["actor"])}
    try:
        if kind == "add":
            if not isinstance(doc["project"], str) or not DB.PROJECT.fullmatch(doc["project"]):
                raise Rejected("bad project")
            out["project"] = doc["project"]
            out["text"] = DB.multi_line(doc["text"], "text", DB.MAX_TEXT, required=True)
            out["why"] = DB.multi_line(doc.get("why"), "why", DB.MAX_FIELD)
            out["notes"] = DB.multi_line(doc.get("notes"), "notes", DB.MAX_FIELD)
        else:
            if not isinstance(doc["id"], str) or not DB.TODO_ID.fullmatch(doc["id"]):
                raise Rejected("bad id")
            if not (_int(doc["seen_state"]) and doc["seen_state"] in (0, 1)):
                raise Rejected("seen_state must be 0 or 1")
            out["id"], out["seen_state"] = doc["id"], doc["seen_state"]
    except DB.TodoError as e:
        raise Rejected(str(e))
    return out


def _read(dir_fd: int, name: str) -> bytes:
    """The file's bytes, only if it is a plain file of its own: never through a link, never
    a FIFO or device, never a second name for some other file."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as e:
        raise Rejected(f"cannot open ({e.__class__.__name__}): a link or not a file")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Rejected("not a regular file")
        if st.st_nlink != 1:
            raise Rejected(f"has {st.st_nlink} links")
        if st.st_size > MAX_BYTES:
            raise Rejected(f"{st.st_size} bytes; the limit is {MAX_BYTES}")
        body = b""
        while len(body) <= MAX_BYTES:
            chunk = os.read(fd, MAX_BYTES + 1 - len(body))
            if not chunk:
                break
            body += chunk
        if len(body) > MAX_BYTES:
            raise Rejected("grew past the size limit while being read")
        return body
    finally:
        os.close(fd)


def _apply(conn: sqlite3.Connection, s: Dict[str, Any], result: Result) -> None:
    try:
        if s["kind"] == "add":
            DB.add(conn, s["project"], s["text"], f"ai.Bix ({s['actor']})", why=s["why"],
                   notes=s["notes"], source="ai.bix")
            result.added += 1
        else:
            DB.suggest_complete(conn, s["id"], s["seen_state"], s["actor"])
            result.suggested += 1
    except DB.TodoError as e:
        raise Rejected(str(e))


def _reject(dir_fd: int, name: str, reason: str, result: Result) -> None:
    shown = repr(name)[:80]
    result.rejected.append((name, reason))
    try:
        try:
            os.mkdir(REJECTED, 0o755, dir_fd=dir_fd)
        except FileExistsError:
            pass
        rfd = os.open(REJECTED, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            os.rename(name, name, src_dir_fd=dir_fd, dst_dir_fd=rfd)
        finally:
            os.close(rfd)
    except OSError as e:
        # rejected/ is missing, a link or full: don't leave the file to be tried again.
        log.warning("todo inbox file %s REJECTED (%s); could not move it to %s/ (%s), deleting it",
                    shown, reason, REJECTED, e.__class__.__name__)
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError as e2:
            log.error("todo inbox file %s: delete FAILED too (%s)", shown, e2.__class__.__name__)
        return
    log.warning("todo inbox file %s REJECTED: %s; moved to %s/", shown, reason, REJECTED)


def ingest(conn: sqlite3.Connection, inbox: Path, db: Path) -> Result:
    """Every waiting suggestion in the inbox into the database, once. Returns what happened;
    the caller exports when anything was added. Raises OSError if the inbox can't be opened."""
    result = Result()
    with _locked(lock_path(db)):
        dir_fd = os.open(inbox, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for name in sorted(os.listdir(dir_fd)):
                if name.startswith(".") or name == REJECTED:
                    continue
                try:
                    if not NAME.fullmatch(name):
                        raise Rejected("name is not <unix_ms>-<8 hex>.json")
                    _apply(conn, parse(_read(dir_fd, name)), result)
                except Rejected as e:
                    _reject(dir_fd, name, str(e), result)
                    continue
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except OSError as e:
                    # Committed but still there: the next ingest would add it twice. Say so.
                    log.error("todo inbox file %s ingested but its delete FAILED (%s)",
                              repr(name)[:80], e.__class__.__name__)
        finally:
            os.close(dir_fd)
    return result
