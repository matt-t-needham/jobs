"""ai.Bix's inbox is written by a container that may be compromised; the ingester runs as
matt. These pin what it refuses, what an accepted file can become, and that it runs once."""
import json
import os
import threading

import pytest

from broker import todos_db as DB
from broker import todos_inbox as I

ADD = {"v": 1, "kind": "add", "project": "jobs", "text": "Rotate logs", "actor": "local:gemma4:26b"}


@pytest.fixture
def env(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    db = tmp_path / "todos.db"
    conn = DB.connect(db)
    yield inbox, db, conn
    conn.close()


def drop(inbox, name, body):
    (inbox / name).write_bytes(body if isinstance(body, bytes) else json.dumps(body).encode())
    return inbox / name


def rejected(inbox):
    return sorted(p.name for p in (inbox / "rejected").iterdir()) if (inbox / "rejected").exists() else []


def test_an_add_is_state_0_from_ai_bix_and_its_file_goes(env):
    inbox, db, conn = env
    drop(inbox, "1700000000000-0123abcd.json", dict(ADD, why="disk fills"))
    drop(inbox, ".1700000000001-0123abcd.json.tmp", ADD)     # still being written: left alone
    r = I.ingest(conn, inbox, db)
    [t] = DB.list_todos(conn)
    assert (t.state, t.source, t.by, t.why) == (0, "ai.bix", "ai.Bix (local:gemma4:26b)", "disk fills")
    assert (r.added, r.rejected) == (1, [])
    assert sorted(p.name for p in inbox.iterdir()) == [".1700000000001-0123abcd.json.tmp"]


def test_a_symlink_is_rejected_without_being_followed(env, tmp_path):
    inbox, db, conn = env
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps(ADD))
    (inbox / "1700000000000-0123abcd.json").symlink_to(secret)
    r = I.ingest(conn, inbox, db)
    assert DB.list_todos(conn) == [] and len(r.rejected) == 1
    assert rejected(inbox) == ["1700000000000-0123abcd.json"]
    assert (inbox / "rejected" / "1700000000000-0123abcd.json").is_symlink()   # moved, not read
    assert secret.read_text() == json.dumps(ADD)


def test_a_hard_link_is_rejected(env, tmp_path):
    inbox, db, conn = env
    other = tmp_path / "elsewhere.json"
    other.write_text(json.dumps(ADD))
    os.link(other, inbox / "1700000000000-0123abcd.json")
    I.ingest(conn, inbox, db)
    assert DB.list_todos(conn) == []
    assert rejected(inbox) == ["1700000000000-0123abcd.json"]


def test_a_planted_rejected_link_is_not_followed(env, tmp_path):
    inbox, db, conn = env
    target = tmp_path / "target"
    target.mkdir()
    (inbox / "rejected").symlink_to(target)
    drop(inbox, "1700000000000-0123abcd.json", b"not json")
    I.ingest(conn, inbox, db)
    assert list(target.iterdir()) == []
    assert not (inbox / "1700000000000-0123abcd.json").exists()   # deleted instead


@pytest.mark.parametrize("name,body", [
    ("1700000000000-0123abcd.json", dict(ADD, text="x" * (I.MAX_BYTES + 1))),   # oversize
    ("1700000000000-0123abcd.json", dict(ADD, state=1)),       # a key v1 doesn't have
    ("1700000000000-0123abcd.json", dict(ADD, source="matt")),
    ("1700000000000-0123abcd.json", dict(ADD, v=True)),        # True == 1 in Python
    ("1700000000000-0123abcd.json", dict(ADD, project="../etc")),
    ("notes.json", ADD),                                       # not a v1 file name
])
def test_bad_files_are_rejected_and_add_nothing(env, name, body):
    inbox, db, conn = env
    drop(inbox, name, body)
    r = I.ingest(conn, inbox, db)
    assert DB.list_todos(conn) == [] and len(r.rejected) == 1
    assert rejected(inbox) == [name]


def test_complete_only_suggests_and_only_for_a_todo_not_yet_in_progress(env):
    inbox, db, conn = env
    open_one = DB.add(conn, "jobs", "Open", DB.MATT)
    busy = DB.add(conn, "jobs", "Busy", DB.MATT)
    DB.set_state(conn, busy.id, 0, 1, DB.MATT)
    DB.set_state(conn, busy.id, 1, 2, DB.MATT)
    done = {"v": 1, "kind": "complete", "seen_state": 0, "actor": "x"}
    drop(inbox, "1700000000000-0000000a.json", dict(done, id=open_one.id))
    drop(inbox, "1700000000000-0000000b.json", dict(done, id=busy.id, seen_state=1))
    r = I.ingest(conn, inbox, db)
    assert (r.suggested, len(r.rejected)) == (1, 1)
    assert rejected(inbox) == ["1700000000000-0000000b.json"]
    assert list(DB.suggestions(conn)) == [open_one.id]
    assert DB.get(conn, open_one.id).state == 0 and DB.get(conn, busy.id).state == 2


def test_two_ingests_at_once_import_a_file_once(env):
    inbox, db, conn = env
    for n in range(100):
        drop(inbox, f"17000000000{n:02d}-0123abcd.json", dict(ADD, text=f"item {n}"))
    errors = []
    together = threading.Barrier(2)

    def run():
        c = DB.connect(db)
        together.wait()
        try:
            I.ingest(c, inbox, db)
        except Exception as e:   # surfaced below
            errors.append(e)
        finally:
            c.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(t.text for t in DB.list_todos(conn)) == sorted(f"item {n}" for n in range(100))
