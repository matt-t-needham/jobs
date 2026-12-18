import json
import os
import signal
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from broker import tick as TICK
from broker import todos_db as DB

PROJECTS = ["alpha", "bravo", "charlie", "delta"]
NIGHT = datetime(2026, 11, 19, 22, 30, tzinfo=TICK.LOCAL_TZ)   # a cron run inside the night
OPEN_AT_NIGHT = TICK.Usage(session=0, week=10, session_resets=None)   # a fresh window, now


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Four projects with one ready-to-start todo each, real git remotes and clones (the agent's
    worktree is branched from origin), and a fake agent."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.invalid")

    def repo_with_remote(name):
        origin = tmp_path / f"{name}-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        seed = tmp_path / f"{name}-seed"
        subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
        (seed / "README.md").write_text(name)
        git(seed, "add", "README.md")
        git(seed, "commit", "-q", "-m", "init")
        git(seed, "push", "-q", "origin", "main")
        clone = tmp_path / name
        subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
        return clone

    # A docker build can't create namespaces, so the real sandbox only runs on the host.
    monkeypatch.setattr(TICK, "sandbox", lambda: [])
    folders = {p: repo_with_remote(p) for p in PROJECTS}
    (tmp_path / "inbox").mkdir()
    db = tmp_path / "todos.db"
    conn = DB.connect(db)
    for p in PROJECTS:
        DB.set_state(conn, DB.add(conn, p, f"Todo for {p}", DB.MATT).id, 0, 1, DB.MATT)

    fake = tmp_path / "fake-claude"
    fake.write_text("#!/bin/sh\nsleep 30\n")  # a live agent for the length of the test
    fake.chmod(0o755)
    cfg = tmp_path / "broker.json"
    cfg.write_text(json.dumps({
        "todosDb": str(db), "todosInbox": str(tmp_path / "inbox"),
        "todosExport": str(tmp_path / "export" / "todos.json"),
        "stateDir": str(tmp_path / "state"), "claudeBin": str(fake),
        "repos": {}, "projectDirs": {p: str(folders[p]) for p in PROJECTS},
    }))
    yield {"cfg": cfg, "conn": conn, "tmp": tmp_path, "state": tmp_path / "state"}
    conn.close()
    agents = tmp_path / "state" / "agents.json"
    if agents.exists():
        for entry in json.loads(agents.read_text()).values():
            if entry["pid"] == os.getpid():
                continue  # the cap test borrows our own pid as a "live" agent; never signal it
            try:
                os.kill(entry["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass


def run_tick(world, usage=OPEN_AT_NIGHT, now=NIGHT):
    return TICK.main(["--config", str(world["cfg"])], usage=lambda: usage, now=now)


def states(world):
    return {t.id: t.state for t in DB.list_todos(world["conn"], open_only=False)}


def test_a_tick_starts_three_projects_and_records_the_moves(world):
    assert run_tick(world) == 0
    todos = {t.id: t for t in DB.list_todos(world["conn"])}
    assert sorted(t.state for t in todos.values()) == [1, 2, 2, 2]
    agents = json.loads((world["state"] / "agents.json").read_text())
    assert sorted(agents) == sorted(f"todo-{i}" for i, t in todos.items() if t.state == 2)
    for entry in agents.values():
        assert Path(entry["worktree"]).is_dir()
    exported = json.loads((world["tmp"] / "export" / "todos.json").read_text())["todos"]
    assert sorted(t["state"] for t in exported) == [1, 2, 2, 2]


def test_an_agent_that_cannot_start_leaves_its_todo_ready(world, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("git worktree add failed")
    monkeypatch.setattr(TICK, "start_agent", broken)
    assert run_tick(world) == 1
    assert sorted(states(world).values()) == [1, 1, 1, 1]


def test_without_a_working_sandbox_the_tick_starts_nothing(world, monkeypatch):
    def no_sandbox():
        raise RuntimeError("bwrap failed")
    monkeypatch.setattr(TICK, "sandbox", no_sandbox)
    assert run_tick(world) == 1
    assert sorted(states(world).values()) == [1, 1, 1, 1]


def test_a_clone_without_origin_head_still_starts(world):
    git(world["tmp"] / "alpha", "remote", "set-head", "origin", "--delete")
    assert run_tick(world) == 0
    assert {t.project: t.state for t in DB.list_todos(world["conn"])}["alpha"] == 2


@pytest.mark.parametrize("broken", ["not configured", "not a git repo"])
def test_a_project_no_agent_can_work_in_takes_no_place(world, capsys, broken):
    cfg = json.loads(world["cfg"].read_text())
    if broken == "not configured":
        del cfg["projectDirs"]["alpha"]
    else:
        (world["tmp"] / "plain").mkdir()
        cfg["projectDirs"]["alpha"] = str(world["tmp"] / "plain")
    world["cfg"].write_text(json.dumps(cfg))
    assert run_tick(world) == 0
    assert {t.project: t.state for t in DB.list_todos(world["conn"])} == {
        "alpha": 1, "bravo": 2, "charlie": 2, "delta": 2}
    assert "SKIPPED alpha" in capsys.readouterr().out


def test_close_merged_moves_only_in_progress_todos_whose_pr_merged(world, monkeypatch):
    conn = world["conn"]
    todos = {t.project: t for t in DB.list_todos(conn)}
    for p in ("alpha", "bravo"):
        DB.set_state(conn, todos[p].id, 1, 2, DB.MATT)
    asked = []

    def fake_run(cmd, cwd):
        asked.append(cmd[cmd.index("--head") + 1])
        return "[{\"number\": 7}]" if "alpha" in cmd[cmd.index("--repo") + 1] else "[]"
    monkeypatch.setattr(TICK, "run", fake_run)
    done = TICK.close_merged(conn, {p: f"o/{p}" for p in PROJECTS}, world["tmp"])
    assert sorted(asked) == sorted(f"todo-{todos[p].id}" for p in ("alpha", "bravo"))
    assert done == [f"alpha: todo-{todos['alpha'].id} (PR merged)"]
    now = states(world)
    assert (now[todos["alpha"].id], now[todos["bravo"].id], now[todos["charlie"].id]) == (3, 2, 1)
    assert DB.get(conn, todos["alpha"].id).done_at is not None


def test_a_tick_at_the_cap_starts_nothing(world):
    state = world["state"]
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    live = {f"todo-x{n}": {"pid": os.getpid(), "project": "x", "todo": "x", "branch": f"todo-x{n}",
                           "started": 0, "worktree": ""} for n in range(TICK.MAX_RUNNING)}
    (state / "agents.json").write_text(json.dumps(live))
    before = states(world)
    assert run_tick(world) == 0
    assert states(world) == before
    assert len(json.loads((state / "agents.json").read_text())) == TICK.MAX_RUNNING


SAMPLE = """You are currently using your subscription to power your Claude Code usage

Current session: 71% used · resets Nov 19, 11:19am (America/Los_Angeles)
Current week (all models): 37% used · resets Nov 22, 10:59am (America/Los_Angeles)
"""


def test_the_usage_is_read_from_the_cli_output():
    usage = TICK.parse_usage(SAMPLE)
    assert (usage.session, usage.week, usage.session_resets) == (71, 37, "Nov 19, 11:19am")
    with pytest.raises(RuntimeError, match="no session and week"):
        TICK.parse_usage("Current session: 71% used")


@pytest.mark.parametrize("session,week,blocked", [
    (79, 75, False),   # just under the session limit, and the week at its limit: allowed
    (80, 10, True),    # the session must be below 80%
    (10, 76, True),    # the week must not be above 75%
])
def test_the_usage_limits(session, week, blocked):
    usage = TICK.Usage(session=session, week=week, session_resets=None)
    assert (TICK.usage_block(usage) is not None) == blocked


def test_a_window_starts_five_hours_before_its_reset():
    usage = TICK.parse_usage(SAMPLE)  # resets 11:19am, so the window began at 6:19am
    start = TICK.window_start(usage, datetime(2026, 11, 19, 9, 0, tzinfo=TICK.LOCAL_TZ))
    assert start == datetime(2026, 11, 19, 6, 19, tzinfo=TICK.LOCAL_TZ)


@pytest.mark.parametrize("start_hour,start_min,due_now", [
    (21, 59, False),   # a window that began before 10pm is not this night's
    (22, 0, True),     # one that began at 10pm is
])
def test_only_a_window_that_began_after_ten_is_due(start_hour, start_min, due_now):
    start = datetime(2026, 11, 19, start_hour, start_min, tzinfo=TICK.LOCAL_TZ)
    assert TICK.due(start, NIGHT, last_handled=None) is due_now


def test_a_window_is_handled_once(world):
    assert run_tick(world) == 0
    before = states(world)
    assert run_tick(world) == 0  # the same window, a later cron run
    assert states(world) == before


def test_a_tick_over_the_usage_limit_starts_nothing(world, capsys):
    before = states(world)
    assert run_tick(world, usage=TICK.Usage(session=10, week=90, session_resets=None)) == 0
    assert "NOT STARTING: the week is at 90%" in capsys.readouterr().out
    assert states(world) == before
    assert not (world["state"] / "agents.json").exists()


def test_a_tick_that_cannot_read_the_usage_starts_nothing(world, capsys):
    def broken():
        raise RuntimeError("claude /usage failed")
    before = states(world)
    assert TICK.main(["--config", str(world["cfg"])], usage=broken, now=NIGHT) == 1
    assert "FAILED: cannot read the usage" in capsys.readouterr().out
    assert states(world) == before


def test_no_usage_call_until_the_cached_reset_has_passed(world):
    """Cron runs 42 times a night and each usage check is a `claude -p` run: one per window."""
    calls = []

    def counted():
        calls.append(1)
        return TICK.Usage(session=90, week=10, session_resets=None)  # no window running; starts nothing

    def tick_at(hour, minute):
        day = 19 if hour >= 12 else 20
        now = datetime(2026, 11, day, hour, minute, tzinfo=TICK.LOCAL_TZ)
        assert TICK.main(["--config", str(world["cfg"])], usage=counted, now=now) == 0

    world["state"].mkdir(mode=0o700, parents=True, exist_ok=True)
    reset = datetime(2026, 11, 20, 1, 0, tzinfo=TICK.LOCAL_TZ)
    (world["state"] / "tick.json").write_text(json.dumps({"resets": int(reset.timestamp())}))
    tick_at(0, 59)
    assert calls == []
    tick_at(1, 0)     # the reset has passed: one check, which handles the new window
    tick_at(1, 10)
    tick_at(5, 50)
    assert calls == [1]
