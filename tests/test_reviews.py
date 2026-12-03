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


@pytest.fixture
def env(tmp_path, monkeypatch):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    projects = tmp_path / "projects" / "-x"
    projects.mkdir(parents=True)
    (projects / f"{SID}.jsonl").write_text(
        json.dumps({"type": "user", "cwd": str(worktree), "gitBranch": "p7-x"}) + "\n")
    cards = tmp_path / "cards"
    cards.mkdir()
    state = tmp_path / "state"
    cfg = B.Settings(socket_path=state / "b.sock", state_dir=state, aud="aud", team="team",
                     cards_dir=cards, projects_dir=tmp_path / "projects", reviews_dir=tmp_path / "reviews")
    b = B.Broker(cfg, verify=lambda t: t == TOKEN,
                 usage=lambda: TICK.Usage(session=0, week=0, session_resets=None))

    def gh(cmd, **kw):
        assert cmd[:3] == ["gh", "pr", "list"] and "p7-x" in cmd and kw["cwd"] == worktree
        return subprocess.CompletedProcess(cmd, 0, json.dumps([{"number": 7, "url": URL}]), "")

    monkeypatch.setattr(B.subprocess, "run", gh)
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


def review(b):
    return b.dispatch({"action": "review", "token": TOKEN, "sessionId": SID})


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
