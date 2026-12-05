import asyncio
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import collector
import config
import web
from broker import summarize


def snap(**over):
    s = {
        "version": 1, "machine": {"id": "bix", "label": "bix"},
        "site": {"name": "bix.computer", "url": "https://bix.computer/"},
        "generatedAt": int(time.time() * 1000), "claudeVersions": ["2.1.327"],
        "projects": [{"id": "bix", "name": "bix"}],
        "tasks": [{k: None for k in collector.TASK_KEYS} | {"id": "s1", "status": "working", "extra": "x"}],
        "warnings": [], "unknownTop": 1,
    }
    s.update(over)
    return s


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_ONLY", True)
    monkeypatch.setattr(config, "ACCESS_AUD", "")


def client(store, host="127.0.0.1"):
    return TestClient(web.create_app(store), base_url=f"http://{host}")


def test_no_aud_refuses_everything_but_healthz(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_ONLY", False)
    monkeypatch.setattr(config, "ACCESS_AUD", "")
    store = web.Store()
    store.set(snap())
    c = client(store, "jobs.bix.computer")
    for path in ("/", "/api/state", "/api/events", "/static/app.js", "/static/app.css"):
        assert c.get(path).status_code == 403, path
    assert c.get("/healthz").status_code == 200


def test_missing_jwt_refused_when_aud_set(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_ONLY", False)
    monkeypatch.setattr(config, "ACCESS_AUD", "a" * 64)
    assert client(web.Store(), "jobs.bix.computer").get("/api/state").status_code == 403


def test_bad_jwt_refused(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_ONLY", False)
    monkeypatch.setattr(config, "ACCESS_AUD", "a" * 64)
    r = client(web.Store(), "jobs.bix.computer").get(
        "/api/state", headers={"cf-access-jwt-assertion": "not.a.jwt"})
    assert r.status_code == 403


def test_local_only_rejects_foreign_host(local):
    assert client(web.Store(), "evil.example").get("/api/state").status_code == 400


def test_state_filters_unknown_keys(local):
    store = web.Store()
    store.set(snap())
    body = client(store).get("/api/state").json()
    assert set(body) == set(web.SNAPSHOT_KEYS + web.VIEW_JOIN_KEYS)
    assert tuple(body["tasks"][0]) == collector.TASK_KEYS + web.TASK_JOIN_KEYS
    assert body["warnings"] == []


def test_stale_snapshot_warns_and_fails_healthz(local, monkeypatch):
    monkeypatch.setattr(config, "STALE_SECONDS", 60)
    store = web.Store()
    store.set(snap(generatedAt=int((time.time() - 600) * 1000)))
    c = client(store)
    assert c.get("/api/state").json()["warnings"][0].startswith("The collector hasn't reported for 10 min")
    assert c.get("/healthz").status_code == 503


def task(**over):
    return {k: None for k in collector.TASK_KEYS} | {"status": "idle", "projectId": "bix"} | over


def test_a_failed_summary_is_shown_failed_and_an_old_one_never_as_current(local, monkeypatch, tmp_path):
    # s1: the last attempt failed; its good summary survives only as `earlier`.
    # s2: a good summary of an older slice: out of date, not current.
    (tmp_path / "s1.json").write_text(json.dumps({
        "summary": None, "at": 2000, "sourceHash": "h1", "ok": False, "error": "claude exited 1",
        "lastGood": {"summary": "old words", "at": 1000}}))
    (tmp_path / "s2.json").write_text(json.dumps({
        "summary": "about the old slice", "at": 1000, "sourceHash": "h-old", "ok": True, "error": None}))
    (tmp_path / "s3.json").write_text(json.dumps({
        "summary": "about this slice", "at": 1000, "sourceHash": "h3", "ok": True, "error": None}))
    monkeypatch.setattr(config, "SUMMARIES_DIR", tmp_path)
    store = web.Store()
    store.set(snap(tasks=[task(id="s1", contextHash="h1"), task(id="s2", contextHash="h2"),
                          task(id="s3", contextHash="h3")]))
    got = {t["id"]: t["summary"] for t in client(store).get("/api/state").json()["tasks"]}
    assert got["s1"]["state"] == "failed" and got["s1"]["text"] is None
    assert got["s1"]["error"] == "claude exited 1"
    assert got["s1"]["earlier"] == {"text": "old words", "at": 1000}
    assert got["s2"]["state"] == "out-of-date"
    assert got["s3"] == {"state": "current", "text": "about this slice", "at": 1000, "error": None, "earlier": None}


def test_needs_you_queue_never_drops_an_unsorted_or_failed_task(local, monkeypatch, tmp_path):
    sorts = tmp_path / summarize.SORTS_DIR
    sorts.mkdir()
    h = summarize.needs_hash
    (sorts / "sorted.json").write_text(json.dumps({"group": "taste", "ok": True, "sourceHash": h("pick a font")}))
    (sorts / "failed.json").write_text(json.dumps({"group": None, "ok": False, "error": "claude exited 1",
                                                   "sourceHash": h("deploy?")}))
    # A sort of an earlier request doesn't file the new one.
    (sorts / "stale.json").write_text(json.dumps({"group": "hands-on", "ok": True, "sourceHash": h("old ask")}))
    monkeypatch.setattr(config, "SUMMARIES_DIR", tmp_path)
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")
    monkeypatch.setattr(web, "broker_call", lambda path, req: (
        {"ok": False, "error": "the broker isn't reachable"} if req["action"] == "todos" else {"ok": True, "repos": []}))

    def blocked(sid, why):
        return task(id=sid, status="needs-you", needs=why, blocked={"on": "you", "why": why})

    store = web.Store()
    store.set(snap(tasks=[blocked("sorted", "pick a font"), blocked("failed", "deploy?"),
                          blocked("stale", "new ask"), blocked("unsorted", "which?"),
                          task(id="limit", status="needs-you", blocked={"on": "limit", "why": "usage limit"})]))
    q = client(store).get("/api/state").json()["queue"]
    got = {b["id"]: (b["group"], b["sort"]) for b in q["blocked"]}
    assert got == {"sorted": ("taste", "sorted"), "failed": ("question", "failed"),
                   "stale": ("question", "unsorted"), "unsorted": ("question", "unsorted")}
    assert q["todos"] is None and q["todosError"] == "the broker isn't reachable"


def test_a_suggestion_and_a_suggestion_answer_reach_the_queue(local, monkeypatch):
    """ai.Bix's done suggestions ride on the broker's todo list into the queue, and an answer
    from the page asks for the list again, so the row goes on the next state."""
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")
    sug = {"id": 5, "kind": "complete", "seenState": 1, "actor": "local:x", "at": "t"}
    answered = []

    def fake(socket_path, req):
        if req["action"] == "todo_suggestion_keep":
            assert req["suggestionId"] == 5
            answered.append(1)
            return {"ok": True, "suggestionId": 5}
        if req["action"] == "todos":
            return {"ok": True, "projects": [{"name": "jobs", "error": None, "items": [
                {"id": "0123456789", "state": 1, "text": "Rotate logs", "author": "Matt",
                 "suggestion": None if answered else sug}]}]}
        return {"ok": True, "repos": [], "reviews": []}

    monkeypatch.setattr(web, "broker_call", fake)
    store = web.Store()
    store.set(snap())
    c = client(store)
    assert c.get("/api/state").json()["queue"]["suggestions"] == [
        {"project": "jobs", "id": "0123456789", "text": "Rotate logs", "suggestionId": 5,
         "actor": "local:x", "at": "t"}]
    assert c.post("/api/broker/todo_suggestion_keep", json={"suggestionId": 5}).status_code == 200
    assert c.get("/api/state").json()["queue"]["suggestions"] == []


def test_prs_attach_to_a_session_by_head_branch_in_its_folders_repo(local, monkeypatch):
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")

    def fake(socket_path, req):
        if req["action"] == "todos":
            return {"ok": True, "projects": []}
        if req["action"] == "reviews":
            return {"ok": True, "reviews": []}
        assert req == {"action": "prs", "token": "visitor-jwt"}
        pr = {"title": "t", "url": "https://github.com/o/jobs/pull/1", "draft": False, "updatedAt": 1}
        return {"ok": True, "repos": [
            {"project": "jobs", "repo": "o/jobs", "folder": "jobs", "error": None, "prs": [
                pr | {"number": 1, "state": "MERGED", "branch": "p4-cards"},
                pr | {"number": 2, "state": "OPEN", "branch": "other"}]},
            {"project": "infra", "repo": "o/bix-infra", "folder": "bix-infra", "error": None, "prs": [
                pr | {"number": 9, "state": "OPEN", "branch": "p4-cards"}]},
            {"project": "watch", "repo": "o/watch", "folder": "materialious", "error": "HTTP 401", "prs": []},
        ]}

    monkeypatch.setattr(web, "broker_call", fake)
    store = web.Store()
    store.set(snap(tasks=[task(id="s1", repo="jobs", branch="p4-cards"),
                          task(id="s2", repo="jobs", branch=None),
                          task(id="s3", repo="materialious", branch="p4-cards"),
                          task(id="s4", repo="health", branch="p4-cards"),
                          # Opened by its subagents: one PR in a listed repo, one in no listed repo.
                          task(id="s5", repo=None, branch="main",
                               prUrls=["https://github.com/o/bix-infra/pull/9",
                                       "https://github.com/o/elsewhere/pull/3"])]))
    body = client(store).get("/api/state", headers={"cf-access-jwt-assertion": "visitor-jwt"}).json()
    got = {t["id"]: t["prs"] for t in body["tasks"]}
    assert [p["number"] for p in got["s1"]["items"]] == [1]       # merged stays; not bix-infra's #9
    assert got["s1"]["url"] == "https://github.com/o/jobs"
    assert got["s2"]["items"] == []                                # no branch, no PRs
    assert got["s3"]["error"] == "HTTP 401" and got["s3"]["items"] == []
    assert got["s4"] is None                                       # no repo for this folder
    # Joined to the list by repo + number for state; a URL the list lacks is kept, state unknown.
    assert [(p["repo"], p["number"], p["state"]) for p in got["s5"]["items"]] == [
        ("o/elsewhere", 3, None), ("o/bix-infra", 9, "OPEN")]
    assert got["s5"]["items"][0]["url"] == "https://github.com/o/elsewhere/pull/3"
    cards = {c["name"]: c for c in body["cards"]}
    assert cards["jobs"]["openPrs"] == 1 and cards["jobs"]["sessions"] == ["s1", "s2"]
    assert cards["materialious"]["openPrs"] is None and cards["materialious"]["prsError"] == "HTTP 401"


def test_broker_proxy_is_off_without_a_broker_socket(local, monkeypatch):
    monkeypatch.setattr(config, "BROKER_SOCKET", "")
    r = client(web.Store()).post("/api/broker/todos", json={})
    assert r.status_code == 404


def test_broker_proxy_forwards_only_known_fields_and_the_visitors_token(local, monkeypatch):
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")
    seen = {}

    def fake(socket_path, req):
        seen.update(req)
        return {"ok": False, "status": 409, "error": "stale"}

    monkeypatch.setattr(web, "broker_call", fake)
    r = client(web.Store()).post(
        "/api/broker/todo_set",
        json={"project": "jobs", "todoId": "a", "expected": 0, "to": 1, "cwd": "/etc", "token": "mine"},
        headers={"cf-access-jwt-assertion": "visitor-jwt"})
    assert r.status_code == 409 and r.json()["error"] == "stale"
    assert seen == {"action": "todo_set", "token": "visitor-jwt",
                    "project": "jobs", "todoId": "a", "expected": 0, "to": 1}


def test_broker_proxy_refuses_actions_it_doesnt_forward(local, monkeypatch):
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")
    c = client(web.Store())
    for action in ("send", "take_over", "approval_request", "inbox"):
        assert c.post(f"/api/broker/{action}", json={}).status_code == 404


def test_a_redirect_shows_on_its_session_at_once(local, monkeypatch):
    """The inbox list is cached, but a redirect through the page asks again, so the card
    shows the new message as queued on the very next state."""
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")
    sid = "0b6c3a52-2f4e-4c1e-9d47-5d1c9a7e8f01"
    queued = []

    def fake(socket_path, req):
        if req["action"] == "redirect":
            queued.append({"id": "m1", "at": 1, "text": req["text"], "state": "queued",
                           "deliveredAt": None, "via": None, "ackedAt": None})
            return {"ok": True, "messageId": "m1", "state": "queued"}
        if req["action"] == "inbox":
            assert req["sessionIds"] == [sid]
            return {"ok": True, "sessions": [{"sessionId": sid, "messages": list(queued), "error": None}]
                    if queued else []}
        return {"ok": True, "repos": [], "projects": []}

    monkeypatch.setattr(web, "broker_call", fake)
    store = web.Store()
    store.set(snap(tasks=[{k: None for k in collector.TASK_KEYS} | {"id": sid, "status": "idle"}]))
    c = client(store)
    assert c.get("/api/state").json()["tasks"][0]["inbox"] is None
    r = c.post("/api/broker/redirect", json={"sessionId": sid, "text": "switch to plan B"})
    assert r.status_code == 200
    inbox = c.get("/api/state").json()["tasks"][0]["inbox"]
    assert [(m["text"], m["state"]) for m in inbox["messages"]] == [("switch to plan B", "queued")]


def test_no_snapshot_yet(local):
    c = client(web.Store())
    assert c.get("/api/state").json()["warnings"] == ["Waiting for the collector's first snapshot."]
    assert c.get("/healthz").status_code == 503


def test_security_headers_and_static(local):
    c = client(web.Store())
    r = c.get("/")
    assert r.status_code == 200
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/static/app.js").headers["content-type"].startswith("text/javascript")


def test_ui_never_uses_innerhtml():
    js = (web.STATIC / "app.js").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js


def test_event_stream_sends_changes_and_keepalives(monkeypatch):
    monkeypatch.setattr(web, "KEEPALIVE_SECONDS", 0)
    bodies = iter(["a", "a", "b"])
    calls = {"n": 0}

    async def disconnected():
        calls["n"] += 1
        return calls["n"] > 3

    async def nosleep(_):
        return None

    async def collect():
        return [f async for f in web.event_stream(lambda: next(bodies), disconnected, nosleep)]

    assert asyncio.run(collect()) == ["data: a\n\n", ": keepalive\n\n", "data: b\n\n"]


def test_follow_file_loads_and_survives_bad_file(tmp_path, caplog):
    path = tmp_path / "state.json"
    store = web.Store()
    stop = threading.Event()
    t = threading.Thread(target=web.follow_file, args=(store, path, 0.05, stop.is_set), daemon=True)
    t.start()
    try:
        time.sleep(0.15)
        assert store.get() is None
        assert any("snapshot read FAILED" in r.message for r in caplog.records)
        collector.write_snapshot(path, snap())
        _wait(lambda: store.get() is not None)
        good = store.get()
        path.write_text("{broken")
        time.sleep(0.15)
        assert store.get() is good  # keeps the last good snapshot
        collector.write_snapshot(path, snap(warnings=["w"]))
        _wait(lambda: store.get()["warnings"] == ["w"])
    finally:
        stop.set()
        t.join(2)


def _wait(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met")


def test_review_button_only_with_the_flag_and_only_once_per_pr(local, monkeypatch):
    """Run is offered when the session says it's ready and its open PR has no review; a
    running or done review offers nothing; a failed one offers a retry."""
    monkeypatch.setattr(config, "BROKER_SOCKET", "/nonexistent.sock")
    pr = {"title": "t", "draft": False, "updatedAt": 1, "state": "OPEN"}
    records = {"o/jobs#2": {"key": "o/jobs#2", "state": "running", "startedAt": 1},
               "o/jobs#3": {"key": "o/jobs#3", "state": "done", "findings": "ship it\nnits: none"},
               "o/jobs#4": {"key": "o/jobs#4", "state": "failed", "error": "ended without a result"}}
    asked = []

    def fake(socket_path, req):
        if req["action"] == "reviews":
            asked.append(sorted(req["prKeys"]))
            return {"ok": True, "reviews": [records[k] for k in req["prKeys"] if k in records]}
        if req["action"] == "prs":
            return {"ok": True, "repos": [{"project": "jobs", "repo": "o/jobs", "folder": "jobs", "error": None,
                                           "prs": [pr | {"number": n, "branch": f"b{n}",
                                                         "url": f"https://github.com/o/jobs/pull/{n}"}
                                                   for n in (1, 2, 3, 4)]}]}
        return {"ok": True, "projects": [], "sessions": []}

    monkeypatch.setattr(web, "broker_call", fake)
    store = web.Store()
    store.set(snap(tasks=[task(id="unflagged", repo="jobs", branch="b1"),
                          task(id="fresh", repo="jobs", branch="b1", readyForReview=True),
                          task(id="nopr", repo="jobs", branch="none", readyForReview=True),
                          task(id="running", repo="jobs", branch="b2", readyForReview=True),
                          task(id="done", repo="jobs", branch="b3", readyForReview=True),
                          task(id="failed", repo="jobs", branch="b4", readyForReview=True),
                          task(id="both", repo="jobs", branch="b1", readyForReview=True,
                               prUrls=["https://github.com/o/jobs/pull/4"])]))
    body = client(store).get("/api/state").json()
    got = {t["id"]: t["reviews"] for t in body["tasks"]}
    assert asked == [["o/jobs#1", "o/jobs#2", "o/jobs#3", "o/jobs#4"]]
    assert got["unflagged"] == [] and got["nopr"] == []
    assert [(r["key"], r["action"], r["state"]) for r in got["fresh"]] == [("o/jobs#1", "run", None)]
    assert got["running"][0]["action"] is None and got["running"][0]["state"] == "running"
    assert got["done"][0]["action"] is None and got["done"][0]["findings"] == "ship it\nnits: none"
    assert got["failed"][0]["action"] == "retry"
    # One button per open PR without a review: the session's branch PR and the one it opened.
    assert [(r["key"], r["action"]) for r in got["both"]] == [("o/jobs#1", "run"), ("o/jobs#4", "retry")]
