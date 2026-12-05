"""The old markdown todo files (bix-infra/todos/<project>.md), read-only, for the one-time
import into todos.db (import_md.py). Nothing else reads them, and nothing writes them.

Each item is a line `- [N] text`, with optional indented continuation lines (Why, Notes,
By) that belong to the item above. N is the state; the legacy checkboxes read as `[ ]` = 0
and `[x]` = 3. The item line holds the text's first line (the id hashes it, with a `-n`
suffix when two items share one) and a field line (`  **Why:** ...`) the field's first
line; each later line follows as a continuation indented four spaces, a blank one as two
spaces. Fields are anchored at one to three spaces, so a typed continuation can't be one.
Older free-form lines under an item, indented two spaces, belong to no field.

Stdlib only.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ITEM = re.compile(r"^- \[( |x|[0-4])\] (.*)$")
LEGACY = {" ": 0, "x": 3}
SKIP_FILES = {"GUIDE.md", "ALL.md"}
# A continuation field: `  **Why:** text`, also without the bold (`  Why: text`). Indented
# one to three spaces or a tab, never four, so a typed continuation line can't be one.
FIELD = re.compile(r"^(?: {1,3}|\t)(?:\*\*)?(Why|Notes|By):(?:\*\*)?\s*(.*?)\s*$")
MORE = "    "         # a field's later lines


@dataclass
class Item:
    id: str
    state: int
    text: str          # the first line
    line: int          # index into the file's lines
    why: str = ""
    notes: str = ""
    end: int = 0       # index just past the item's last continuation line
    more: str = ""     # the text's lines after the first, "\n"-joined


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


def _fields(block: List[str]) -> Dict[str, List[str]]:
    """The item's continuation lines read into fields: "text" (the text's later lines), Why,
    Notes and By, each a list of lines. A four-space or blank line continues the line
    before it; any other line (a second Why, a free-form note) belongs to no field."""
    fields: Dict[str, List[str]] = {"text": []}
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
    return fields


def parse(text: str) -> List[Item]:
    lines = text.split("\n")
    found: List[Item] = []
    for i, line in enumerate(lines):
        m = ITEM.match(line)
        if not m:
            continue
        tag, body = m.group(1), m.group(2).strip()
        end = _continuation(lines, i)
        fields = {k: "\n".join(v) for k, v in _fields(lines[i + 1:end]).items()}
        found.append(Item(id="", state=LEGACY[tag] if tag in LEGACY else int(tag), text=body,
                          line=i, why=fields.get("Why", ""), notes=fields.get("Notes", ""),
                          end=end, more=fields["text"]))
    for it, item_id in zip(found, _ids([it.text for it in found])):
        it.id = item_id
    return found


def project_files(todos_dir: Path) -> List[Path]:
    return sorted(p for p in todos_dir.glob("*.md") if p.name not in SKIP_FILES)
