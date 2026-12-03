import json
import os
import signal
import subprocess
import sys
import time

import pytest

from broker import broker as B
from broker import reviews as R
from broker import tick as TICK

TOKEN = "good"
SID = "0b6c3a52-2f4e-4c1e-9d47-5d1c9a7e8f01"
URL = "https://github.com/owner/jobs/pull/7"
KEY = "owner/jobs#7"


OTHER = "https://github.com/owner/jobs/pull/8"   # open, but no PR of this session's


@pytest.fixture
def env(tmp_path, monkeypatch):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = tmp_path / "jobs"
    project.mkdir()
    projects = tmp_path / "projects" / "-x"
    projects.mkdir(parents=True)
    (projects / f"{SID}.jsonl").write_text(
        json.dumps({"type": "user", "cwd": str(worktree), "gitBranch": "p7-x"}) + "\n")
    cards = tmp_path / "cards"
    cards.mkdir()
    state = tmp_path / "state"
    cfg = B.Settings(socket_path=state / "b.sock", state_dir=state, aud="aud", team="team",
                     repos={"jobs": "owner/jobs"}, project_dirs={"jobs": str(project)},
                     cards_dir=cards, projects_dir=tmp_path / "projects", reviews_dir=tmp_path / "reviews",
                     snapshot_file=tmp_path / "snapshot.json")
    b = B.Broker(cfg, verify=lambda t: t == TOKEN,
                 usage=lambda: TICK.Usage(session=0, week=0, session_resets=None))

    def gh(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:   # the session's branch: no PR from it
            assert "p7-x" in cmd and kw["cwd"] == worktree
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        assert cmd[:3] == ["gh", "pr", "view"] and "owner/jobs" in cmd
        n = cmd[3]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(
            {"state": "OPEN", "url": f"https://github.com/owner/jobs/pull/{n}"}), "")

    monkeypatch.setattr(B.subprocess, "run", gh)

    def checkout(reviews_dir, key, local, now):
        # A stand-in for the clone + fetch (git and GitHub): a directory where the real one goes.
        assert local == project
        dest = R.src_dir(reviews_dir) / f"{key.replace('/', '_').replace('#', '_')}-{now}"
        dest.mkdir(parents=True)
        (dest / "README").write_text("x")
        return dest

    b.review_checkout = checkout
    # The PR was opened by one of the session's subagents: the collector put it in prUrls.
    cfg.snapshot_file.write_text(json.dumps({"tasks": [{"id": SID, "prUrls": [URL]}]}))
    return b


def card(b, **fields):
    (b.cfg.cards_dir / f"{SID}.json").write_text(json.dumps(dict({"sessionId": SID, "updatedAt": 1}, **fields)))


def stand_in(output):
    """A review that prints `output` (the CLI's --output-format json) and exits."""
    return lambda url: [sys.executable, "-c", f"print({output!r})"]


def wait_exit(b):
    pid = R.read(b.cfg.reviews_dir, KEY)["pid"]
    for _ in range(200):
        if R.proc_start(pid) is None:
            return
        time.sleep(0.05)
    raise AssertionError("the stand-in review didn't exit")


def review(b, pr=KEY):
    return b.dispatch({"action": "review", "token": TOKEN, "sessionId": SID, "pr": pr})


def test_the_broker_refuses_unless_the_sessions_own_card_says_ready(env):
    card(env, goal="done", readyForReview=False)
    env.review_command = stand_in("")
    r = review(env)
    assert r["status"] == 409 and "ready for review" in r["error"]
    assert not env.cfg.reviews_dir.exists() or not list(env.cfg.reviews_dir.glob("*.json"))


def test_once_per_pr_running_and_done_refuse_a_failed_review_may_run_again(env):
    card(env, readyForReview=True)
    result = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                         "result": "Staff: ship it.\n\n| nit | why |"})

    # A run that dies without a result is failed, and offers a retry.
    env.review_command = stand_in("")
    assert review(env)["review"]["state"] == "running"
    wait_exit(env)
    assert R.finalise_all(env.cfg.reviews_dir) == (0, 0, 1)
    assert R.read(env.cfg.reviews_dir, KEY)["error"] == "the review process ended without a result"

    env.review_command = lambda url: [sys.executable, "-c", "import time; time.sleep(30)"]
    assert review(env)["review"]["state"] == "running"
    rec = R.read(env.cfg.reviews_dir, KEY)
    try:
        again = review(env)
        assert again["status"] == 409 and "already running" in again["error"]
    finally:
        os.kill(rec["pid"], signal.SIGTERM)
    wait_exit(env)
    # The killed run left no result: failed, so it may run once more, and this one finishes.
    env.review_command = stand_in(result)
    assert review(env)["ok"]
    wait_exit(env)
    got = env.dispatch({"action": "reviews", "token": TOKEN, "prKeys": [KEY]})["reviews"]
    assert [(g["state"], g["findings"]) for g in got] == [("done", "Staff: ship it.\n\n| nit | why |")]
    done = review(env)
    assert done["status"] == 409 and "once per PR" in done["error"]


def test_the_broker_refuses_a_pr_that_is_not_one_of_the_sessions(env):
    """The page names the PR, but the broker re-derives the session's own: an open PR it
    didn't open (and whose head isn't its branch) is refused, and nothing is checked out."""
    card(env, readyForReview=True)
    env.review_command = stand_in("")
    r = review(env, "owner/jobs#8")
    assert r["status"] == 409 and "isn't one of this session's PRs" in r["error"]
    assert not (env.cfg.reviews_dir / "src").exists() or not list(R.src_dir(env.cfg.reviews_dir).iterdir())
    assert R.read(env.cfg.reviews_dir, "owner/jobs#8") is None


def test_the_review_runs_in_its_own_checkout_which_goes_when_the_record_finishes(env):
    card(env, readyForReview=True)
    env.review_command = lambda url: [sys.executable, "-c", "import os; print(os.listdir('.'))"]
    assert review(env)["ok"]
    rec = R.read(env.cfg.reviews_dir, KEY)
    src = R.src_dir(env.cfg.reviews_dir)
    assert rec["checkout"] and os.path.dirname(rec["checkout"]) == str(src) and os.path.isdir(rec["checkout"])
    wait_exit(env)
    assert "README" in R.log_path(env.cfg.reviews_dir, KEY).read_text()   # it ran in the checkout
    assert R.finalise_all(env.cfg.reviews_dir) == (0, 0, 1)
    assert list(src.iterdir()) == []
