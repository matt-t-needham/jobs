"""Project todos in SQLite (DESIGN.md §12). Not wired in yet: the broker, tick and
status_mcp still use todos.py, the markdown files. import_md.py moves the files in.

One row per todo. The state numbers, allowed moves, project names and length limits are
todos.py's, imported from there so the two can't disagree. An id is 10 hex characters,
random at creation, and never changes: an edit keeps it. Items imported from the markdown
keep their text-hash id, so old links and `todo-<id>` branches still resolve.

Writes are compare-and-set, as in todos.py: set_state names the state the caller saw, edit
names the `updated_at` it saw, and a stale view is refused with a TodoError. Every write
runs inside BEGIN IMMEDIATE, so SQLite's lock stands in for the todos directory's flock.
There is no history: `updated_at` and `updated_by` record the last change. A refusal's
message never quotes a todo's text, so it can go in the audit log.

Stdlib only, run under `python3 -I` like the rest of broker/.
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

from broker.todos import (ALLOWED_MOVES, MAX_FIELD, MAX_TEXT, PROJECT, STATES, TodoError,
                          author_of, multi_line)

SOURCES = ("matt", "agent", "ai.bix")
OPEN_STATES = (0, 1, 2)
MAX_BY = 200

# Each entry brings the database from version i to i + 1 (PRAGMA user_version).
MIGRATIONS: List[List[str]] = [
    [
        f"""CREATE TABLE todos (
            id TEXT PRIMARY KEY,
            project TEXT NOT NULL,
            state INTEGER NOT NULL CHECK (state BETWEEN 0 AND 4),
            text TEXT NOT NULL,
            why TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            by TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN {SOURCES!r}),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL,
            done_at TEXT
        )""",
        "CREATE INDEX todos_project_state ON todos (project, state)",
    ],
]
COLUMNS = ("id", "project", "state", "text", "why", "notes", "by", "source",
           "created_at", "updated_at", "updated_by", "done_at")


@dataclass(frozen=True)
class Todo:
    id: str
    project: str
    state: int
    text: str
    why: str
    notes: str
    by: str
    source: str
    created_at: str
    updated_at: str
    updated_by: str
    done_at: Optional[str]


def now() -> str:
    """The one clock, ISO-8601 UTC to the microsecond. Tests replace it."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def connect(path: Path) -> sqlite3.Connection:
    """Open the database, creating and migrating it as needed. The connection is in
    autocommit mode: every write here opens its own BEGIN IMMEDIATE."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    with _write(conn):
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError(f"todos.db is schema {version}; this code reads up to {len(MIGRATIONS)}")
        for statements in MIGRATIONS[version:]:
            for statement in statements:
                conn.execute(statement)
        if version != len(MIGRATIONS):
            conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")


@contextmanager
def _write(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, taken before the first read so a compare-and-set can't race."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _row(row: sqlite3.Row) -> Todo:
    return Todo(**{k: row[k] for k in COLUMNS})


def _project(project: object) -> str:
    if not isinstance(project, str) or not PROJECT.fullmatch(project):
        raise TodoError("project must be 1-64 of a-z, 0-9, _ and -")
    return project


def _by(by: object) -> str:
    if not isinstance(by, str) or not by.strip() or "\n" in by or len(by) > MAX_BY:
        raise TodoError(f"by must be one line of 1-{MAX_BY} characters")
    return by.strip()


def source_of(by: str) -> str:
    """Who a By value names, as a source: an `agent:` prefix, ai.Bix, or else Matt."""
    if by.startswith("agent:"):
        return "agent"
    return "ai.bix" if author_of(by) == "ai.Bix" else "matt"


def _get(conn: sqlite3.Connection, todo_id: str) -> Todo:
    row = conn.execute("SELECT * FROM todos WHERE id = ?", (todo_id,)).fetchone()
    if row is None:
        raise TodoError("no such todo; reload and try again")
    return _row(row)


def get(conn: sqlite3.Connection, todo_id: str) -> Todo:
    return _get(conn, todo_id)


def list_todos(conn: sqlite3.Connection, project: Optional[str] = None,
               open_only: bool = True) -> List[Todo]:
    """Todos in the order they were added (imported ones in file order), optionally one
    project's, and by default only the open ones (states 0-2)."""
    where, args = [], []
    if project is not None:
        where.append("project = ?")
        args.append(_project(project))
    if open_only:
        where.append(f"state IN ({', '.join('?' * len(OPEN_STATES))})")
        args.extend(OPEN_STATES)
    sql = "SELECT * FROM todos" + (" WHERE " + " AND ".join(where) if where else "")
    return [_row(r) for r in conn.execute(sql + " ORDER BY project, rowid", args)]


def add(conn: sqlite3.Connection, project: str, text: object, by: str, why: object = "",
        notes: object = "", source: Optional[str] = None) -> Todo:
    """A new todo at state 0 (not ready). The source is inferred from `by` unless given."""
    project = _project(project)
    by = _by(by)
    source = source_of(by) if source is None else source
    if source not in SOURCES:
        raise TodoError(f"source must be one of {', '.join(SOURCES)}")
    text = multi_line(text, "text", MAX_TEXT, required=True)
    why = multi_line(why, "why", MAX_FIELD)
    notes = multi_line(notes, "notes", MAX_FIELD)
    at = now()
    with _write(conn):
        while True:
            todo_id = secrets.token_hex(5)
            if conn.execute("SELECT 1 FROM todos WHERE id = ?", (todo_id,)).fetchone() is None:
                break
        conn.execute(
            "INSERT INTO todos (id, project, state, text, why, notes, by, source, created_at,"
            " updated_at, updated_by, done_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (todo_id, project, text, why, notes, by, source, at, at, by))
        return _get(conn, todo_id)


def set_state(conn: sqlite3.Connection, todo_id: str, expected_state: int, new_state: int,
              by: str) -> Todo:
    """Move one todo from the state the caller saw to another. Refuses a stale view or a
    move outside ALLOWED_MOVES. done_at is set on reaching 3 and cleared on leaving it."""
    by = _by(by)
    if expected_state not in STATES or new_state not in STATES:
        raise TodoError(f"states must be one of {', '.join(map(str, STATES))}")
    with _write(conn):
        todo = _get(conn, todo_id)
        if todo.state != expected_state:
            raise TodoError(f"that todo is marked {STATES[todo.state]!r}, not "
                            f"{STATES[expected_state]!r}; reload and try again")
        if (expected_state, new_state) not in ALLOWED_MOVES:
            raise TodoError(f"a todo can't go from {STATES[expected_state]} to {STATES[new_state]}")
        at = now()
        done_at = at if new_state == 3 else None
        conn.execute("UPDATE todos SET state = ?, updated_at = ?, updated_by = ?, done_at = ?"
                     " WHERE id = ?", (new_state, at, by, done_at, todo_id))
        return _get(conn, todo_id)


def edit(conn: sqlite3.Connection, todo_id: str, expected_updated_at: str, by: str,
         text: object, why: object, notes: object) -> Todo:
    """Replace one todo's text, Why and Notes. The caller names the `updated_at` it saw;
    any change since is refused. An empty Why or Notes clears it. The id stays."""
    by = _by(by)
    text = multi_line(text, "text", MAX_TEXT, required=True)
    why = multi_line(why, "why", MAX_FIELD)
    notes = multi_line(notes, "notes", MAX_FIELD)
    with _write(conn):
        todo = _get(conn, todo_id)
        if todo.updated_at != expected_updated_at:
            raise TodoError("that todo has changed since you opened it; reload and try again")
        conn.execute("UPDATE todos SET text = ?, why = ?, notes = ?, updated_at = ?,"
                     " updated_by = ? WHERE id = ?", (text, why, notes, now(), by, todo_id))
        return _get(conn, todo_id)


def import_all(conn: sqlite3.Connection, todos: Iterable[Todo]) -> int:
    """Insert migrated todos as they are (id, state, dates), in one transaction. Refuses,
    changing nothing, if any of their projects already has rows: an import runs once.
    Returns how many were inserted. Only import_md.py calls this."""
    todos = list(todos)
    for t in todos:
        _project(t.project)
        if t.state not in STATES or t.source not in SOURCES:
            raise TodoError(f"todo {t.id}: bad state or source")
    with _write(conn):
        for project in sorted({t.project for t in todos}):
            if conn.execute("SELECT 1 FROM todos WHERE project = ? LIMIT 1", (project,)).fetchone():
                raise TodoError(f"project {project} already has todos in the database; "
                                "refusing to import it twice")
        conn.executemany(
            f"INSERT INTO todos ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
            [tuple(getattr(t, k) for k in COLUMNS) for t in todos])
    return len(todos)


def export_json(conn: sqlite3.Connection, path: Path) -> None:
    """Every todo, all states, to one JSON file, replaced in one step so a reader never
    sees half of it."""
    todos = list_todos(conn, open_only=False)
    body = json.dumps({"v": 1, "generated_at": now(), "todos": [asdict(t) for t in todos]},
                      ensure_ascii=False, indent=1)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(body + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
