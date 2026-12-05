"""The todo rules the board relies on, against the database: the moves Matt makes, the
author a By value names, how typed text is stored, and the ai.Bix suggestion's life."""
import pytest

from broker import todos_db as DB


@pytest.fixture
def db(tmp_path):
    conn = DB.connect(tmp_path / "todos.db")
    yield conn
    conn.close()


def at(db, state):
    t = DB.add(db, "jobs", f"Item at {state}", DB.MATT)
    path = {0: [], 1: [1], 2: [1, 2], 4: [4]}[state]
    seen = 0
    for s in path:
        DB.set_state(db, t.id, seen, s, DB.MATT)
        seen = s
    return DB.get(db, t.id)


@pytest.mark.parametrize("start,to", [(0, 3), (1, 3), (2, 3), (0, 4), (1, 4), (2, 4), (4, 0)])
def test_the_board_can_complete_dismiss_and_restore(db, start, to):
    t = at(db, start)
    assert DB.set_state(db, t.id, start, to, DB.MATT).state == to


@pytest.mark.parametrize("start,to", [(0, 2), (4, 1)])   # done is final: test_todos_db
def test_moves_outside_the_allowed_set_are_refused(db, start, to):
    t = at(db, start)
    with pytest.raises(DB.TodoError, match="can't go from"):
        DB.set_state(db, t.id, start, to, DB.MATT)


@pytest.mark.parametrize("by,author", [
    ("Matt", "Matt"),
    ("Kass", "Matt"),                                  # someone it doesn't know
    ("agent:", "Matt"),                                # an agent with no project or session
    ("agent:jobs/fix roster sync", "agent:jobs/fix roster sync"),
    ("ai.Bix (local:gemma4:26b), 2026-12-03", "ai.Bix"),
    ("ai.Bixby", "Matt"),                              # not ai.Bix, just starts like it
])
def test_an_unclear_by_is_matts(by, author):
    assert DB.author_of(by) == author


def test_carriage_returns_and_trailing_spaces_are_normalised(db):
    t = DB.add(db, "jobs", "Title  \r\nsecond\rthird  fourth", DB.MATT, why="  why  \r\n")
    assert (t.text, t.why) == ("Title\nsecond\nthird\nfourth", "why")


def test_a_suggestion_goes_when_its_todo_changes_state(db):
    t = at(db, 0)
    DB.suggest_complete(db, t.id, 0, "local:gemma4:26b")
    [sug] = DB.suggestions(db).values()
    DB.set_state(db, t.id, 0, 1, DB.MATT)          # Matt marked it ready meanwhile
    assert DB.suggestions(db) == {}
    with pytest.raises(DB.TodoError, match="no such suggestion"):
        DB.accept_suggestion(db, sug.id, DB.MATT)
    assert DB.get(db, t.id).state == 1


def test_accepting_a_suggestion_marks_done_and_keep_open_changes_nothing(db):
    done, kept = at(db, 0), at(db, 1)
    DB.suggest_complete(db, done.id, 0, "x")
    DB.suggest_complete(db, kept.id, 1, "x")
    sugs = DB.suggestions(db)
    assert DB.accept_suggestion(db, sugs[done.id].id, DB.MATT).state == 3
    DB.dismiss_suggestion(db, sugs[kept.id].id)
    assert DB.suggestions(db) == {}
    assert DB.get(db, kept.id) == kept
