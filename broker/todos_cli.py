#!/usr/bin/env python3
"""Project todos from the terminal (DESIGN.md §12): the same database the board writes.

    python3 -I broker/todos_cli.py list [--project P] [--all]
    python3 -I broker/todos_cli.py show ID
    python3 -I broker/todos_cli.py add PROJECT TEXT [--why WHY] [--notes NOTES]

`add` writes a not-ready todo by Matt and rewrites the export. Paths come from
config/broker.json (or JOBS_BROKER_CONFIG, or --config). Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # python3 -I leaves it out
from broker import todos_db as DB  # noqa: E402

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "broker.json"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="jobs project todos")
    ap.add_argument("--config", type=Path,
                    default=Path(os.environ.get("JOBS_BROKER_CONFIG", str(DEFAULT_CONFIG))))
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="open todos (states 0-2), or all with --all")
    ls.add_argument("--project")
    ls.add_argument("--all", action="store_true")
    show = sub.add_parser("show", help="one todo in full")
    show.add_argument("id")
    add = sub.add_parser("add", help="a new not-ready todo, by Matt")
    add.add_argument("project")
    add.add_argument("text")
    add.add_argument("--why", default="")
    add.add_argument("--notes", default="")
    args = ap.parse_args(argv)

    raw = json.loads(args.config.read_text())
    if not raw.get("todosDb"):
        print(f"todos are off: {args.config} has no todosDb", file=sys.stderr)
        return 1
    conn = DB.connect(Path(os.path.expanduser(raw["todosDb"])))
    try:
        if args.cmd == "list":
            for t in DB.list_todos(conn, args.project, open_only=not args.all):
                print(f"{t.id}  {t.project}  [{t.state}] {t.text.splitlines()[0]}")
        elif args.cmd == "show":
            t = DB.get(conn, args.id)
            print(f"{t.id}  {t.project}  [{t.state}] {DB.STATES[t.state]}\n\n{t.text}")
            for label, value in (("Why", t.why), ("Notes", t.notes)):
                if value:
                    print(f"\n{label}:\n{value}")
            print(f"\nby {t.by} ({t.source}), created {t.created_at}, "
                  f"updated {t.updated_at} by {t.updated_by}"
                  + (f", done {t.done_at}" if t.done_at else ""))
        else:
            t = DB.add(conn, args.project, args.text, DB.MATT, why=args.why, notes=args.notes,
                       source="matt")
            if raw.get("todosExport"):
                DB.export_json(conn, Path(os.path.expanduser(raw["todosExport"])))
            print(f"added {t.id} to {t.project} as not ready")
    except DB.TodoError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
