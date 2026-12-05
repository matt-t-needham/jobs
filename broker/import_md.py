"""One-off migration: the markdown todo files into todos.db (DESIGN.md §12).

    python3 -I broker/import_md.py --todos-dir DIR --db PATH [--dry-run]

Items are read with todos.py's parser (the old board's, kept read-only for this).
Each keeps its id (the text hash, with any -n suffix) and its state; `[ ]` reads as 0 and
`[x]` as 3. A done item's done_at comes from "completed YYYY-MM-DD" in its text, or from a
`**Done:** YYYY-MM-DD` line under it. Every continuation line under an item that isn't the
text, Why, Notes or By (other labels such as Verified or Status, a repeated field, free-form
lines) is folded into notes, labels as `**Label:** value`, so nothing under an item is lost.

Every other line is either blank, a `#`/`##` heading, or leftover: prose, plans and journal
sections, which are not imported. Leftovers are reported by file and section with line
ranges, for sorting into plans/ by hand.

--dry-run writes nothing. Otherwise every file goes in one transaction, refused as a whole
if any project already has rows. Output is this report on stdout only; nothing is logged.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # python3 -I leaves it out

from broker import todos as T  # noqa: E402
from broker import todos_db as DB  # noqa: E402

IMPORTED_BY = "import_md"
COMPLETED = re.compile(r"\bcompleted (\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
DONE_LABEL = re.compile(r"^\*\*Done:\*\* (\d{4}-\d{2}-\d{2})\b")
# A label line under an item: `**Label:** value`, `**Label**: value`, or a short capitalised
# `Label: value` (real files have `Root cause: ...`). Anything else is kept as written.
LABEL = re.compile(r"^(?:\*\*([^*\n]{1,60}?):\*\*|\*\*([^*\n]{1,60}?)\*\*:|([A-Z][A-Za-z0-9 ()-]{0,40}):)\s+(.*)$")
TOP = "(before the first section)"


@dataclass
class Block:
    section: str
    start: int   # 1-based, inclusive
    end: int

    @property
    def lines(self) -> int:
        return self.end - self.start + 1


@dataclass
class FileReport:
    project: str
    todos: List[DB.Todo] = field(default_factory=list)
    item_lines: List[int] = field(default_factory=list)     # 1-based, every line an item took
    leftover: List[Block] = field(default_factory=list)
    blank: List[int] = field(default_factory=list)
    headings: List[int] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)       # by id, never quoting text


def _dedent(line: str) -> str:
    """A continuation line without the item's own two-space (or tab) indent."""
    if line.startswith("\t"):
        return line[1:].rstrip()
    return (line[2:] if line.startswith("  ") else line.lstrip(" ")).rstrip()


def _label(line: str) -> str:
    m = LABEL.match(line)
    if not m:
        return line
    name = m.group(1) or m.group(2) or m.group(3)
    return f"**{name.strip()}:** {m.group(4)}"


def extras(block: List[str]) -> List[str]:
    """The continuation lines todos.parse keeps in no field, in order, ready for notes.
    Mirrors todos._fields: a field line starts a field (a repeat starts none), a four-space
    or blank line continues the line before, any other line belongs to no field. By's own
    later lines are kept here too, since parse reads only its first."""
    out: List[str] = []
    seen = {"text"}
    cur: Optional[str] = "text"
    for ln in block:
        f = T.FIELD.match(ln)
        if f:
            name = f.group(1)
            cur = name if name not in seen else None
            seen.add(name)
            if cur is None:
                out.append(f"**{name}:** {f.group(2)}")
            continue
        if ln.startswith(T.MORE) or not ln.strip():
            if cur in ("text", "Why", "Notes"):
                continue
            out.append(_dedent(ln) if cur is None else ln[len(T.MORE):].rstrip())
            continue
        cur = None
        out.append(_label(_dedent(ln)))
    return out


def _done_at(text: str, extra: List[str]) -> Optional[str]:
    m = COMPLETED.search(text) or next(filter(None, (DONE_LABEL.match(x) for x in extra)), None)
    return f"{m.group(1)}T00:00:00.000000Z" if m else None


def read_file(path: Path, at: str) -> FileReport:
    """Every line of one file accounted for: an item's, blank, a heading, or leftover."""
    project = path.stem
    rep = FileReport(project)
    if not DB.PROJECT.fullmatch(project):
        rep.problems.append(f"file name {path.name} is not a valid project name")
    text = path.read_text()
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()   # the file's final newline, not a line
    owned = set()
    for it in T.parse(text):
        owned.update(range(it.line, it.end))
        rep.item_lines.extend(range(it.line + 1, it.end + 1))
        extra = extras(lines[it.line + 1:it.end])
        body = it.text + ("\n" + it.more if it.more else "")
        notes = "\n".join([it.notes] + extra if it.notes else extra)
        by = _raw_by(lines[it.line + 1:it.end]) or DB.MATT   # as written: ai.Bix's model and date stay
        try:
            fields = (DB.multi_line(body, "text", DB.MAX_TEXT, required=True),
                      DB.multi_line(it.why, "why", DB.MAX_FIELD),
                      DB.multi_line(notes, "notes", DB.MAX_FIELD))
        except DB.TodoError as e:
            rep.problems.append(f"{it.id} (line {it.line + 1}): {e}")
            continue
        rep.todos.append(DB.Todo(
            id=it.id, project=project, state=it.state, text=fields[0], why=fields[1],
            notes=fields[2], by=by, source=DB.source_of(by), created_at=at, updated_at=at,
            updated_by=IMPORTED_BY, done_at=_done_at(body, extra) if it.state == 3 else None))
    section = TOP
    run: List[int] = []

    def flush() -> None:
        while run and not lines[run[-1]].strip():
            run.pop()
        if run:
            rep.leftover.append(Block(section, run[0] + 1, run[-1] + 1))
        run.clear()

    for i, ln in enumerate(lines):
        if i in owned:
            flush()
        elif re.match(r"#{1,2} ", ln):
            flush()
            rep.headings.append(i + 1)
            if ln.startswith("## "):
                section = ln[3:].strip()
        elif ln.strip() or run:
            run.append(i)
    flush()
    # Blank lines inside a leftover block belong to it; the ones around blocks don't.
    in_blocks = {n for b in rep.leftover for n in range(b.start, b.end + 1)}
    rep.blank = [i + 1 for i, ln in enumerate(lines)
                 if not ln.strip() and i not in owned and i + 1 not in in_blocks]
    return rep


def _raw_by(block: List[str]) -> Optional[str]:
    for ln in block:
        f = T.FIELD.match(ln)
        if f and f.group(1) == "By":
            return f.group(2) or None
    return None


def read_dir(todos_dir: Path, at: str) -> List[FileReport]:
    reports = [read_file(p, at) for p in T.project_files(todos_dir)]
    owner: Dict[str, str] = {}
    for rep in reports:
        for t in rep.todos:
            if t.id in owner:
                rep.problems.append(f"{t.id}: id also used in {owner[t.id]}.md")
            owner.setdefault(t.id, rep.project)
    return reports


def existing_projects(db: Path) -> set:
    """Projects that already have rows, read without creating or changing the file."""
    if not db.exists():
        return set()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'todos'").fetchone():
            return set()
        return {r[0] for r in conn.execute("SELECT DISTINCT project FROM todos")}
    finally:
        conn.close()


def report(reports: List[FileReport], taken: set) -> str:
    out: List[str] = []
    total = [0] * 5
    for rep in reports:
        counts = [sum(1 for t in rep.todos if t.state == s) for s in range(5)]
        total = [a + b for a, b in zip(total, counts)]
        left = sum(b.lines for b in rep.leftover)
        no_date = sum(1 for t in rep.todos if t.state == 3 and t.done_at is None)
        out.append(f"{rep.project}.md: {len(rep.todos)} items "
                   f"(" + " ".join(f"{s}:{n}" for s, n in enumerate(counts)) + f"), "
                   f"{no_date} done without a date, leftover {len(rep.leftover)} blocks / {left} lines")
        if rep.project in taken:
            out.append("  REFUSED: the database already has todos for this project")
        for p in rep.problems:
            out.append(f"  PROBLEM: {p}")
        for b in rep.leftover:
            out.append(f"  leftover  {b.section}  L{b.start}-L{b.end} ({b.lines} lines)")
    out.append(f"total: {sum(total)} items (" + " ".join(f"{s}:{n}" for s, n in enumerate(total))
               + f"), {sum(len(r.leftover) for r in reports)} leftover blocks / "
               f"{sum(b.lines for r in reports for b in r.leftover)} lines")
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--todos-dir", type=Path, required=True)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    reports = read_dir(args.todos_dir, DB.now())
    taken = existing_projects(args.db) & {r.project for r in reports}
    print(report(reports, taken))
    if any(r.problems for r in reports) or taken:
        print("not imported: fix the problems above first", file=sys.stderr)
        return 1
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    conn = DB.connect(args.db)
    try:
        n = DB.import_all(conn, [t for r in reports for t in r.todos])
    except DB.TodoError as e:
        print(f"not imported: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"imported {n} todos into {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
