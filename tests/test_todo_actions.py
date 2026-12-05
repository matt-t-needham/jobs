import json
import subprocess
import time

import pytest

from broker import broker as B
from broker import todos_db as DB

TOKEN = "good"


@pytest.fixture
def broker(tmp_path):
    root = tmp_path / "jobs"
    state = tmp_path / "state"
    cfg = B.Settings(socket_path=state / "b.sock", state_dir=state, aud="aud", team="team",
                     todos_db=root / "todos.db", todos_inbox=root / "todos" / "inbox",
                     todos_export=root / "todos" / "export" / "todos.json",
                     repos={"jobs": "owner/jobs"})
    return B.Broker(cfg, verify=lambda t: t == TOKEN)


def call(b, **req):
    return b.dispatch(dict(req, token=TOKEN))


def items(b, project="jobs"):
    return next(p["items"] for p in call(b, action="todos")["projects"] if p["name"] == project)


def test_add_set_state_and_export_through_the_broker(broker):
    """The board's path end to end: the broker's actions write the database, and every
    write leaves an export that matches the v1 contract ai.Bix and the metrics read."""
    assert broker.cfg.todos_inbox.is_dir()    # made at startup, for ai-router's bind mount
    added = call(broker, action="todo_add", project="jobs", text="Fix sync\nwith backoff", why="flaky")
    assert added["ok"] and added["state"] == 0
    r = call(broker, action="todo_set", project="jobs", todoId=added["todoId"], expected=0, to=1)
    assert r["ok"] and r["state"] == 1
    body = json.loads(broker.cfg.todos_export.read_text())
    assert set(body) == {"v", "generated_at", "todos"} and body["v"] == 1
    [t] = body["todos"]
    assert set(t) == {"id", "project", "state", "text", "why", "notes", "by", "source",
                      "created_at", "updated_at", "updated_by", "done_at"}
    assert (t["id"], t["project"], t["state"], t["text"], t["why"], t["by"], t["source"]) == (
        added["todoId"], "jobs", 1, "Fix sync\nwith backoff", "flaky", "Matt", "matt")
    [listed] = items(broker)
    assert (listed["text"], listed["more"], listed["author"]) == ("Fix sync", "with backoff", "Matt")
    again = call(broker, action="todo_set", project="jobs", todoId=added["todoId"], expected=0, to=1)
    assert again["status"] == 409   # the stale view: it is ready already


def test_a_todo_named_under_another_project_is_not_found(broker):
    added = call(broker, action="todo_add", project="jobs", text="x")
    r = call(broker, action="todo_set", project="infra", todoId=added["todoId"], expected=0, to=1)
    assert r["status"] == 404
    assert items(broker)[0]["state"] == 0


def test_todos_are_off_without_a_database(tmp_path):
    cfg = B.Settings(socket_path=tmp_path / "b.sock", state_dir=tmp_path, aud="a", team="t")
    b = B.Broker(cfg, verify=lambda t: t == TOKEN)
    for action in ("todos", "todo_add"):
        r = call(b, action=action, project="jobs", text="x")
        assert r["status"] == 503 and "todosDb" in r["error"]


def test_pr_list_hides_old_merges_keeps_github_links_and_shows_errors(broker, monkeypatch):
    now = time.time()
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400))
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 40 * 86400))
    rows = [
        {"number": 1, "title": "open", "url": "https://github.com/owner/jobs/pull/1", "state": "OPEN",
         "isDraft": True, "headRefName": "a", "updatedAt": fresh, "mergedAt": None},
        {"number": 2, "title": "merged long ago", "url": "https://github.com/owner/jobs/pull/2",
         "state": "MERGED", "isDraft": False, "headRefName": "b", "updatedAt": old, "mergedAt": old},
        {"number": 3, "title": "bad link", "url": "https://evil.example/3", "state": "OPEN",
         "isDraft": False, "headRefName": "c", "updatedAt": fresh, "mergedAt": None},
    ]

    def fake_run(cmd, **kw):
        assert cmd[:3] == ["gh", "pr", "list"] and "owner/jobs" in cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), "")

    monkeypatch.setattr(B.subprocess, "run", fake_run)
    repo = call(broker, action="prs")["repos"][0]
    assert repo["error"] is None
    assert [p["number"] for p in repo["prs"]] == [1, 3]
    assert [p["url"] for p in repo["prs"]] == ["https://github.com/owner/jobs/pull/1", None]

    def failing(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "HTTP 401: bad credentials\nmore")

    broker.pr_cache.clear()
    monkeypatch.setattr(B.subprocess, "run", failing)
    repo = call(broker, action="prs")["repos"][0]
    assert repo["prs"] == [] and repo["error"] == "HTTP 401: bad credentials"


def test_an_edit_from_a_stale_view_is_refused(broker):
    added = call(broker, action="todo_add", project="jobs", text="Fix sync")
    seen = items(broker)[0]["updatedAt"]
    first = call(broker, action="todo_edit", project="jobs", todoId=added["todoId"],
                 expectedUpdatedAt=seen, text="Fix sync retries", why="", notes="")
    assert first["ok"] and first["todoId"] == added["todoId"]   # the id survives an edit
    # A second tab that opened the todo before the first edit: refused, the first stands.
    again = call(broker, action="todo_edit", project="jobs", todoId=added["todoId"],
                 expectedUpdatedAt=seen, text="Something else", why="", notes="")
    assert again["status"] == 409
    assert items(broker)[0]["text"] == "Fix sync retries"


def test_the_list_ingests_the_inbox_and_carries_a_suggestion_to_accept(broker):
    added = call(broker, action="todo_add", project="jobs", text="Rotate logs")
    (broker.cfg.todos_inbox / "1700000000000-0123abcd.json").write_text(json.dumps(
        {"v": 1, "kind": "complete", "id": added["todoId"], "seen_state": 0, "actor": "local:x"}))
    [it] = items(broker)
    assert it["suggestion"]["actor"] == "local:x" and it["state"] == 0
    r = call(broker, action="todo_suggestion_done", suggestionId=it["suggestion"]["id"])
    assert r["ok"] and r["state"] == 3
    assert items(broker)[0]["suggestion"] is None
    assert json.loads(broker.cfg.todos_export.read_text())["todos"][0]["state"] == 3


def test_start_now_refuses_when_the_project_already_has_an_item_in_progress(tmp_path):
    from broker import tick as TICK
    db = tmp_path / "todos.db"
    conn = DB.connect(db)
    busy = DB.add(conn, "jobs", "Being worked", DB.MATT)
    ready = DB.add(conn, "jobs", "Ready one", DB.MATT)
    for t in (busy, ready):
        DB.set_state(conn, t.id, 0, 1, DB.MATT)
    DB.set_state(conn, busy.id, 1, 2, DB.MATT)
    state = tmp_path / "state"
    cfg = B.Settings(socket_path=state / "b.sock", state_dir=state, aud="aud", team="team",
                     todos_db=db, project_dirs={"jobs": str(tmp_path)})
    b = B.Broker(cfg, verify=lambda t: t == TOKEN,
                 usage=lambda: TICK.Usage(session=0, week=0, session_resets=None))
    r = call(b, action="todo_start", project="jobs", todoId=ready.id)
    assert r["status"] == 409 and "already has an item in progress" in r["error"]
    assert DB.get(conn, ready.id).state == 1
    assert not (state / "agents.json").exists()
    conn.close()
