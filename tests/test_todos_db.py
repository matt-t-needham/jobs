import json
from dataclasses import replace

import pytest

from broker import import_md as M
from broker import todos as T
from broker import todos_db as DB

FIXTURE = """# demo

Intro prose about the project.

## Pending

- [ ] Legacy open item
  **Why:** first why line
    second why line
  **Notes:** a note
  **Verified:** ran it twice
  **By:** agent:demo/some-session
- [1] Ready item
  Root cause: a shadowed variable
- [0] Same text
- [0] Same text

## Plans

### A plan
Step one of a plan.

Step two.

## Done
- [x] Shipped the thing — completed 2026-10-30
- [3] Integer done item
"""


@pytest.fixture
def db(tmp_path):
    conn = DB.connect(tmp_path / "todos.db")
    yield conn
    conn.close()


def test_importer_accounts_for_every_line(tmp_path):
    d = tmp_path / "todos"
    d.mkdir()
    (d / "demo.md").write_text(FIXTURE)
    (d / "GUIDE.md").write_text("- [0] not a todo\n")
    [rep] = M.read_dir(d, "2026-12-04T00:00:00.000000Z")
    lines = FIXTURE.rstrip("\n").split("\n")
    left = {n for b in rep.leftover for n in range(b.start, b.end + 1)}
    parts = [set(rep.item_lines), left, set(rep.blank), set(rep.headings)]
    assert sum(len(p) for p in parts) == len(lines)          # no line counted twice
    assert set().union(*parts) == set(range(1, len(lines) + 1))  # and none missed
    assert [(b.section, b.start, b.end) for b in rep.leftover] == [
        ("(before the first section)", 3, 3), ("Plans", 20, 23)]

    by_text = {t.text: t for t in rep.todos}
    legacy = by_text["Legacy open item"]
    assert (legacy.state, legacy.source, legacy.by) == (0, "agent", "agent:demo/some-session")
    assert legacy.why == "first why line\nsecond why line"
    assert legacy.notes == "a note\n**Verified:** ran it twice"
    assert by_text["Ready item"].notes == "**Root cause:** a shadowed variable"
    same = [t.id for t in rep.todos if t.text == "Same text"]
    assert same == [same[0], same[0] + "-1"]
    assert [t.id for t in rep.todos] == [it.id for it in T.parse(FIXTURE)]
    done = by_text["Shipped the thing — completed 2026-10-30"]
    assert (done.state, done.done_at) == (3, "2026-10-30T00:00:00.000000Z")
    assert (by_text["Integer done item"].state, by_text["Integer done item"].done_at) == (3, None)


def test_reimport_of_a_project_is_refused(tmp_path, db):
    d = tmp_path / "todos"
    d.mkdir()
    (d / "demo.md").write_text(FIXTURE)
    dbpath = tmp_path / "todos.db"
    args = ["--todos-dir", str(d), "--db", str(dbpath)]
    assert M.main(args) == 0
    n = len(DB.list_todos(db, open_only=False))
    assert M.main(args) == 1
    with pytest.raises(DB.TodoError):
        DB.import_all(db, [replace(DB.list_todos(db)[0], id="0123456789")])
    assert len(DB.list_todos(db, open_only=False)) == n


def test_migrated_id_survives_a_text_edit(tmp_path, db):
    d = tmp_path / "todos"
    d.mkdir()
    (d / "demo.md").write_text(FIXTURE)
    [rep] = M.read_dir(d, DB.now())
    DB.import_all(db, rep.todos)
    old = rep.todos[0]
    edited = DB.edit(db, old.id, old.updated_at, "Matt", "Reworded", old.why, old.notes)
    assert edited.id == old.id
    assert DB.get(db, old.id).text == "Reworded"


def test_set_state_refuses_a_stale_view_and_a_disallowed_move(db):
    t = DB.add(db, "demo", "Something", "Matt")
    DB.set_state(db, t.id, 0, 1, "Matt")
    with pytest.raises(DB.TodoError, match="reload"):
        DB.set_state(db, t.id, 0, 1, "Matt")       # the caller still saw 0
    assert DB.set_state(db, t.id, 1, 3, "Matt").done_at is not None
    with pytest.raises(DB.TodoError, match="can't go"):
        DB.set_state(db, t.id, 3, 0, "Matt")       # done is final
    assert DB.get(db, t.id).state == 3


def test_edit_refuses_a_stale_updated_at(db, monkeypatch):
    t = DB.add(db, "demo", "Something", "Matt")
    monkeypatch.setattr(DB, "now", lambda: "2099-01-01T00:00:00.000000Z")
    DB.set_state(db, t.id, 0, 1, "Matt")
    with pytest.raises(DB.TodoError, match="changed since"):
        DB.edit(db, t.id, t.updated_at, "Matt", "New text", "", "")
    assert DB.get(db, t.id).text == "Something"


def test_export_matches_the_contract_ai_bix_and_metrics_read(db, tmp_path):
    # bix-ai (workspace.list_todos) and bix-infra (generate_metrics) both refuse an
    # export whose top level isn't exactly this v1 shape.
    DB.add(db, "demo", "An item", "Matt")
    out = tmp_path / "export" / "todos.json"
    DB.export_json(db, out)
    body = json.loads(out.read_text())
    assert set(body) == {"v", "generated_at", "todos"} and body["v"] == 1
    assert set(body["todos"][0]) == {"id", "project", "state", "text", "why", "notes", "by",
                                     "source", "created_at", "updated_at", "updated_by", "done_at"}
