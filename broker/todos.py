"""Todo files: one markdown file per project (bix-infra/todos/<project>.md).

Each item is a line `- [N] text`, with optional indented continuation lines (Why, Notes,
By) that belong to the item above. N is the state: 0 not ready, 1 ready to start,
2 in progress, 3 done, 4 dismissed. The legacy checkboxes read as `[ ]` = 0 and `[x]` = 3.
An item is rewritten to the integer form only when its state changes; everything else in
the file is kept.

Text, Why and Notes may span lines. The item line holds the text's first line (the id
hashes it) and a field line (`  **Why:** ...`) the field's first line; each later line
follows as a continuation indented four spaces, a blank one as two spaces, so the item's
block never ends early and nothing typed can start an item, heading or field (those are
anchored at column 0, or at one to three spaces for a field). Older free-form lines under
an item, indented two spaces, belong to no field and are kept as they are.

`**By:**` names the author: `Matt`, `agent:<project>/<session name>` or `ai.Bix`. A
missing or unrecognised By is Matt's.

Writes are compare-and-set: the caller names the state (and, for an edit, the text) it
saw, and a stale view is refused. Every writer (the broker, the tick, the add_todo MCP
tool, ai.Bix) holds an flock on the todos directory while it reads and replaces a file:
the directory, because an atomic replace gives the file a new inode.

Stdlib only: status_mcp.py imports this under `python3 -I`.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

STATES = {0: "not ready", 1: "ready to start", 2: "in progress", 3: "done", 4: "dismissed"}
# 0/1/2 -> 3 is Mark complete and 0/1/2 -> 4 Dismiss, both from the board; 4 -> 0 restores.
ALLOWED_MOVES = {(0, 1), (1, 0), (1, 2), (2, 1), (2, 3), (0, 3), (1, 3), (0, 4), (1, 4), (2, 4), (4, 0)}
ITEM = re.compile(r"^- \[( |x|[0-4])\] (.*)$")
LEGACY = {" ": 0, "x": 3}
SKIP_FILES = {"GUIDE.md", "ALL.md"}
PROJECT = re.compile(r"[a-z0-9_-]{1,64}")
# A continuation field: `  **Why:** text`, also without the bold (`  Why: text`). Indented
# one to three spaces or a tab, never four, so a typed continuation line can't be one.
FIELD = re.compile(r"^(?: {1,3}|\t)(?:\*\*)?(Why|Notes|By):(?:\*\*)?\s*(.*?)\s*$")
MORE = "    "         # a field's later lines
BLANK = "  "          # a blank line inside a field: indented, so the block goes on
# Line breaks other than \n that some readers split on (str.splitlines): made \n first.
BREAKS = re.compile(r"\r\n?|[\v\f\x1c-\x1e\x85\u2028\u2029]")
AGENT_BY = re.compile(r"agent:[A-Za-z0-9_.-]{1,64}/\S.{0,119}")
MATT = "Matt"
MAX_TEXT = 4000
MAX_FIELD = 10000


class TodoError(ValueError):
    """A refusal the caller can show: a stale view, an unknown item, or a move not allowed.
    Its message never quotes the todo's text, so it can go in the audit log."""


@dataclass
class Item:
    id: str
    state: int
    text: str
    section: str
    line: int          # index into the file's lines
    legacy: bool
    author: str = MATT
    why: str = ""
    notes: str = ""
    end: int = 0       # index just past the item's last continuation line
    more: str = ""     # the text's lines after the first, "\n"-joined


def author_of(by: Optional[str]) -> str:
    """The author a By value names. Missing or unclear is Matt."""
    v = (by or "").strip()
    if v.startswith("ai.Bix") and (len(v) == 6 or v[6] in " (,"):
        return "ai.Bix"   # ai.Bix may add its model and date after the name
    if AGENT_BY.fullmatch(v):
        return v
    return MATT


def _ids(texts: List[str]) -> List[str]:
    """Stable ids from the text, with a suffix when two items share one."""
    seen: Dict[str, int] = {}
    out = []
    for t in texts:
        base = hashlib.sha1(t.encode()).hexdigest()[:10]
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.append(base if n == 0 else f"{base}-{n}")
    return out


def _continuation(lines: List[str], i: int) -> int:
    """Index just past the indented lines under the item at i. An indented blank line
    belongs to the block only when more of the block follows it."""
    j = end = i + 1
    while j < len(lines) and lines[j][:1] in (" ", "\t"):
        j += 1
        if lines[j - 1].strip():
            end = j
    return end


def _fields(block: List[str]) -> Tuple[Dict[str, List[str]], List[bool]]:
    """The item's continuation lines read into fields: "text" (the text's later lines), Why,
    Notes and By, each a list of lines; and for each line, whether it belongs to Why or
    Notes or to the text (what an edit replaces). A four-space or blank line continues the
    line before it; any other line (a second Why, a free-form note) belongs to no field."""
    fields: Dict[str, List[str]] = {"text": []}
    owned: List[bool] = []
    cur: Optional[str] = "text"
    for ln in block:
        f = FIELD.match(ln)
        if f:
            cur = f.group(1) if f.group(1) not in fields else None
            if cur:
                fields[cur] = [f.group(2)]
        elif ln.startswith(MORE) or not ln.strip():
            if cur:
                fields[cur].append(ln[len(MORE):].rstrip() if ln.strip() else "")
        else:
            cur = None
        owned.append(cur in ("text", "Why", "Notes"))
    return fields, owned


def parse(text: str) -> List[Item]:
    lines = text.split("\n")
    found: List[Item] = []
    section = ""
    for i, line in enumerate(lines):
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        m = ITEM.match(line)
        if not m:
            continue
        tag, body = m.group(1), m.group(2).strip()
        legacy = tag in LEGACY
        end = _continuation(lines, i)
        raw, _ = _fields(lines[i + 1:end])
        fields = {k: "\n".join(v) for k, v in raw.items()}
        found.append(Item(id="", state=LEGACY[tag] if legacy else int(tag), text=body,
                          section=section, line=i, legacy=legacy,
                          author=author_of(raw["By"][0] if "By" in raw else None),
                          why=fields.get("Why", ""), notes=fields.get("Notes", ""), end=end,
                          more=fields["text"]))
    for it, item_id in zip(found, _ids([it.text for it in found])):
        it.id = item_id
    return found


def _find(text: str, item_id: str) -> Item:
    for it in parse(text):
        if it.id == item_id:
            return it
    raise TodoError("no such todo (it may have been edited or moved); reload and try again")


def set_state(text: str, item_id: str, expected: int, to: int) -> str:
    """The file with one item moved from `expected` to `to`. Raises TodoError otherwise."""
    if to not in STATES or expected not in STATES:
        raise TodoError("states must be one of 0, 1, 2, 3")
    item = _find(text, item_id)
    if item.state != expected:
        raise TodoError(f"that todo is marked {STATES[item.state]!r}, not {STATES[expected]!r}; reload and try again")
    if (expected, to) not in ALLOWED_MOVES:
        raise TodoError(f"a todo can't go from {STATES[expected]} to {STATES[to]}")
    lines = text.split("\n")
    m = ITEM.match(lines[item.line])
    lines[item.line] = f"- [{to}] {m.group(2)}"
    return "\n".join(lines)


def multi_line(value: object, field: str, limit: int, required: bool = False) -> str:
    """A field as typed, made safe to store: any line break becomes \\n, each line loses its
    trailing whitespace, and leading and trailing blank lines go (and the first line's
    indent, which the field line can't hold). Takes any request value: a non-string is
    refused here."""
    if value is not None and not isinstance(value, str):
        raise TodoError(f"{field} must be a string")
    v = "\n".join(ln.rstrip() for ln in BREAKS.sub("\n", value or "").split("\n")).strip()
    if required and not v:
        raise TodoError(f"{field} is required")
    if len(v) > limit:
        raise TodoError(f"{field} is {len(v)} characters; the limit is {limit}")
    return v


def _field_lines(first: str, value: str) -> List[str]:
    """`first` + the value's first line, then its later lines as continuations."""
    head, *rest = value.split("\n")
    return [first + head] + [MORE + ln if ln else BLANK for ln in rest]


def _hard_breaks(block: List[str]) -> List[str]:
    """GUIDE.md's form: two trailing spaces break the line in rendered markdown, on every
    line of the block but the last. A blank line stays two spaces."""
    out = [ln.rstrip() for ln in block]
    return [ln + "  " if ln.strip() else BLANK for ln in out[:-1]] + out[-1:]


def _block(tag: str, text: str, why: str, notes: str) -> List[str]:
    """The item line and its text's later lines, then Why and Notes."""
    lines = _field_lines(f"- [{tag}] ", text)
    if why:
        lines += _field_lines("  **Why:** ", why)
    if notes:
        lines += _field_lines("  **Notes:** ", notes)
    return lines


def skeleton(project: str) -> str:
    """A new project file, as GUIDE.md lays it out."""
    return f"# {project}\n\n## Pending\n\n## Plans\n\n## Done\n"


def add_item(text: str, item_text: object, by: str, why: object = "", notes: object = "") -> Tuple[str, str]:
    """(the file with a new not-ready item at the end of ## Pending, the new item's id).
    The section is added before the first ## heading when the file has none."""
    item_text = multi_line(item_text, "text", MAX_TEXT, required=True)
    why = multi_line(why, "why", MAX_FIELD)
    notes = multi_line(notes, "notes", MAX_FIELD)
    lines = text.rstrip("\n").split("\n") if text.strip() else []
    head = next((i for i, ln in enumerate(lines) if ln.strip().lower() == "## pending"), None)
    if head is None:
        at = next((i for i, ln in enumerate(lines) if ln.startswith("## ")), None)
        if at is None:
            lines += ["", "## Pending"]
            head = len(lines) - 1
        else:
            lines[at:at] = ["## Pending", ""]
            head = at
    end = next((j for j in range(head + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
    last = end
    while last > head + 1 and not lines[last - 1].strip():
        last -= 1
    block = _hard_breaks(_block("0", item_text, why, notes) + ([f"  **By:** {by}"] if by else []))
    lines[last:end] = ["", *block, ""] if end < len(lines) else ["", *block]
    out = "\n".join(lines) + "\n"
    new = next(it for it in parse(out) if it.line == last + 1)
    return out, new.id


def edit_item(text: str, item_id: str, expected_text: str, expected_state: int,
              new_text: object, why: object, notes: object) -> Tuple[str, str]:
    """(the file with one item's text, Why and Notes replaced, the item's new id). The caller
    names the text (its first line) and state it saw; anything else is stale. An empty Why
    or Notes removes it. By and any other continuation lines stay as they are."""
    new_text = multi_line(new_text, "text", MAX_TEXT, required=True)
    why = multi_line(why, "why", MAX_FIELD)
    notes = multi_line(notes, "notes", MAX_FIELD)
    item = _find(text, item_id)
    if item.text != expected_text or item.state != expected_state:
        raise TodoError("that todo has changed since you opened it; reload and try again")
    lines = text.split("\n")
    m = ITEM.match(lines[item.line])
    tag = m.group(1)
    old = lines[item.line + 1:item.end]
    _, owned = _fields(old)
    rest = [ln for ln, mine in zip(old, owned) if not mine]
    lines[item.line:item.end] = _hard_breaks(_block(tag, new_text, why, notes) + rest)
    out = "\n".join(lines)
    new = next(it for it in parse(out) if it.line == item.line)
    return out, new.id


def read_project(path: Path) -> List[Item]:
    return parse(path.read_text())


def write_atomic(path: Path, text: str) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


@contextmanager
def locked(todos_dir: Path) -> Iterator[None]:
    """One writer at a time across processes: an flock on the todos directory, shared with
    ai.Bix's workspace.py. flock locks belong to the open file, so two threads of one
    process exclude each other too. Never nest it."""
    fd = os.open(todos_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the lock


def project_files(todos_dir: Path) -> List[Path]:
    return sorted(p for p in todos_dir.glob("*.md") if p.name not in SKIP_FILES)


class CommitError(RuntimeError):
    """A todo change was written but not committed or pushed. The caller reports it."""


def commit_file(repo: Path, path: Path, message: str) -> None:
    """Commit one todo file on the repo's current branch and push it (CLAUDE.md commit
    policy: short messages, no author mention). Only that file is staged, so other local
    changes in the checkout stay where they are. Messages never carry the todo's text."""
    rel = str(path.relative_to(repo))
    steps = [["git", "add", "--", rel],
             ["git", "commit", "-q", "-m", message, "--", rel],
             ["git", "push", "-q"]]
    for cmd in steps:
        try:
            out = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise CommitError(f"{cmd[1]} could not run: {e.__class__.__name__}")
        if out.returncode != 0:
            first = (out.stderr.strip().splitlines() or [f"{cmd[1]} failed"])[0]
            raise CommitError(f"{cmd[1]} failed: {first[:200]}")
