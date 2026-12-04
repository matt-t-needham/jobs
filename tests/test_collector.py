import dataclasses
import json
import os
import re
import time
from pathlib import Path

import pytest

import collector
from broker import summarize
from collector import Collector, load_config

NOW = int(time.time() * 1000)
MIN = 60_000
DEAD_PID = 999_999_999  # beyond any pid_max


def own_start():
    return collector.proc_start(os.getpid())


@pytest.fixture
def env(tmp_path):
    claude = tmp_path / "claude"
    for d in ("sessions", "jobs", "projects"):
        (claude / d).mkdir(parents=True)
    spool = tmp_path / "spool"
    spool.mkdir()
    home = tmp_path / "home"
    (home / "apps" / "health").mkdir(parents=True)
    (home / "work" / "repo" / ".git").mkdir(parents=True)
    (home / "work" / "repo" / "src").mkdir()
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({
        "machine": {"id": "m1", "label": "Machine"},
        "claudeDir": str(claude),
        "spoolDir": str(spool),
        "projects": [
            {"match": str(home / "apps"), "id": "bix", "name": "bix", "repo": "first-dir"},
            {"match": str(home / "work"), "name": "Work"},
        ],
    }))
    return {"claude": claude, "spool": spool, "home": home, "cfg": load_config(cfg)}


def session(env, pid, sid, cwd, status="idle", kind="interactive", **extra):
    d = {"pid": pid, "sessionId": sid, "cwd": str(cwd), "kind": kind, "name": f"name-{sid}",
         "status": status, "statusUpdatedAt": NOW - MIN, "updatedAt": NOW - MIN,
         "startedAt": NOW - 10 * MIN, "version": "2.1.327",
         "procStart": own_start() if pid == os.getpid() else "1"}
    d.update(extra)
    (env["claude"] / "sessions" / f"{pid}.json").write_text(json.dumps(d))


def job(env, jid, sid, cwd, state, updated_ms=None, **extra):
    d = {"sessionId": sid, "cwd": str(cwd), "state": state, "name": f"job {jid}",
         "detail": "doing a thing", "needs": None, "tokens": 1234,
         "createdAt": iso(NOW - 30 * MIN), "updatedAt": iso(updated_ms or NOW - MIN),
         "cliVersion": "2.1.327",
         "providerEnv": {"ANTHROPIC_API_KEY": "sk-secret-value"}, "suggestedReply": "yes do it"}
    d.update(extra)
    (env["claude"] / "jobs" / jid).mkdir()
    (env["claude"] / "jobs" / jid / "state.json").write_text(json.dumps(d))


def iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + ".000Z"


def tasks(snap):
    return {t["id"]: t for t in snap["tasks"]}


def test_live_session_maps_to_project_and_repo(env):
    session(env, os.getpid(), "s1", env["home"] / "apps" / "health" / "relay", status="busy")
    t = tasks(Collector(env["cfg"]).snapshot())["s1"]
    assert t["projectId"] == "bix"
    assert t["repo"] == "health"
    assert t["folder"] == "health/relay"
    assert t["status"] == "working"
    assert t["alive"] is True
    assert t["machineId"] == "m1"


def test_git_rule_labels_repo_by_git_root(env):
    session(env, os.getpid(), "s1", env["home"] / "work" / "repo" / "src")
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["repo"] == "repo"


def test_unmatched_cwd_is_ignored(env):
    session(env, os.getpid(), "s1", env["home"] / "elsewhere")
    assert Collector(env["cfg"]).snapshot()["tasks"] == []


def test_prefix_without_separator_does_not_match(env):
    session(env, os.getpid(), "s1", str(env["home"] / "apps") + "-old")
    assert Collector(env["cfg"]).snapshot()["tasks"] == []


def test_dead_pid_is_dead_then_done(env):
    session(env, DEAD_PID, "s1", env["home"] / "apps")
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "dead"
    session(env, DEAD_PID, "s1", env["home"] / "apps", statusUpdatedAt=NOW - 120 * MIN,
            updatedAt=NOW - 120 * MIN)
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "done"


def test_reused_pid_with_other_start_time_is_dead(env):
    if collector.proc_start(os.getpid()) is None:
        pytest.skip("needs /proc")
    session(env, os.getpid(), "s1", env["home"] / "apps", procStart="12345")
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "dead"


def test_other_pid_domain_is_skipped(env):
    session(env, DEAD_PID, "s1", env["home"] / "apps", pidDomain="linux:other:pid:[1]")
    c = Collector(env["cfg"])
    c.pid_domain = "linux:mine:pid:[2]"
    assert c.snapshot()["tasks"] == []


def test_blocked_job_needs_you_with_needs_line(env):
    job(env, "j1", "s1", env["home"] / "apps", "blocked", needs="Should I merge?")
    t = tasks(Collector(env["cfg"]).snapshot())["s1"]
    assert t["status"] == "needs-you"
    assert t["needs"] == "Should I merge?"
    assert t["kind"] == "bg"
    assert t["name"] == "job j1"
    assert t["tokens"] == 1234


def test_job_overrides_session_status(env):
    session(env, os.getpid(), "s1", env["home"] / "apps", status="busy", kind="bg")
    job(env, "j1", "s1", env["home"] / "apps", "blocked", needs="?")
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "needs-you"


def test_old_jobs_are_hidden(env):
    # Job files stay for months, still saying working.
    job(env, "j1", "s1", env["home"] / "apps", "working", updated_ms=NOW - collector.RETENTION_MS - MIN)
    assert Collector(env["cfg"]).snapshot()["tasks"] == []


def test_resumed_session_keeps_its_job_by_job_id(env):
    session(env, os.getpid(), "s-new", env["home"] / "apps", status="busy", kind="bg", jobId="j1")
    job(env, "j1", "s-old", env["home"] / "apps", "blocked", needs="Merge it?")
    snap = tasks(Collector(env["cfg"]).snapshot())
    assert set(snap) == {"s-new"}
    assert snap["s-new"]["name"] == "job j1"
    assert snap["s-new"]["status"] == "needs-you"


def test_done_job_does_not_hide_a_live_working_session(env):
    session(env, os.getpid(), "s1", env["home"] / "apps", status="busy", kind="bg", jobId="j1")
    job(env, "j1", "s1", env["home"] / "apps", "done")
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "working"


def test_working_without_activity_is_stalled(env):
    job(env, "j1", "s1", env["home"] / "apps", "working", updated_ms=NOW - 30 * MIN)
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "stalled"


def ended_transcript(env, sid, entrypoint, age_ms):
    cwd = env["home"] / "apps" / "health"
    tdir = env["claude"] / "projects" / str(cwd).replace("/", "-")
    tdir.mkdir(exist_ok=True)
    p = tdir / f"{sid}.jsonl"
    p.write_text(json.dumps({"type": "mode"}) + "\n"
                 + json.dumps({"type": "system", "entrypoint": entrypoint, "cwd": str(cwd)}) + "\n")
    t = (NOW - age_ms) / 1000
    os.utime(p, (t, t))


def test_ended_terminal_sessions_listed_for_14_days_and_never_claude_p(env):
    ended_transcript(env, "under", "cli", collector.RETENTION_MS - MIN)
    ended_transcript(env, "over", "cli", collector.RETENTION_MS + MIN)
    ended_transcript(env, "print", "sdk-cli", MIN)
    snap = tasks(Collector(env["cfg"]).snapshot())
    assert set(snap) == {"under"}
    assert snap["under"]["status"] == "done"
    assert snap["under"]["repo"] == "health"


def test_job_dropped_for_age_does_not_hide_its_newer_transcript(env):
    job(env, "j1", "s1", env["home"] / "apps", "done", updated_ms=NOW - collector.RETENTION_MS - MIN)
    ended_transcript(env, "s1", "cli", MIN)
    assert set(tasks(Collector(env["cfg"]).snapshot())) == {"s1"}


def test_snapshot_never_carries_unlisted_fields(env):
    job(env, "j1", "s1", env["home"] / "apps", "blocked", needs="x")
    session(env, os.getpid(), "s2", env["home"] / "apps", messagingSocketPath="/tmp/sock")
    snap = Collector(env["cfg"]).snapshot()
    raw = json.dumps(snap)
    assert "sk-secret-value" not in raw
    assert "yes do it" not in raw
    assert "/tmp/sock" not in raw
    for t in snap["tasks"]:
        assert tuple(t) == collector.TASK_KEYS


def test_format_change_is_a_warning_not_a_tile(env):
    (env["claude"] / "sessions" / "1.json").write_text(json.dumps({"pid": 1, "version": "9.9.9"}))
    snap = Collector(env["cfg"]).snapshot()
    assert snap["tasks"] == []
    assert any("format changed" in w and "9.9.9" in w for w in snap["warnings"])


def test_session_without_status_is_starting_until_it_is_old(env):
    # Claude Code writes the file at startup and adds status a moment later.
    session(env, os.getpid(), "s1", env["home"] / "apps", startedAt=NOW, version="2.1.335")
    path = env["claude"] / "sessions" / f"{os.getpid()}.json"
    d = json.loads(path.read_text())
    del d["status"]
    path.write_text(json.dumps(d))
    snap = Collector(env["cfg"]).snapshot()
    assert snap["tasks"] == [] and snap["warnings"] == []
    d["startedAt"] = NOW - collector.STARTING_MS - MIN
    path.write_text(json.dumps(d))
    snap = Collector(env["cfg"]).snapshot()
    assert any("lacks or mistypes status" in w and "2.1.335" in w for w in snap["warnings"])


def test_unknown_status_value_warns(env):
    session(env, os.getpid(), "s1", env["home"] / "apps", status="pondering")
    snap = Collector(env["cfg"]).snapshot()
    assert any("unknown session status 'pondering'" in w for w in snap["warnings"])
    assert tasks(snap)["s1"]["status"] == "idle"


def test_non_directory_in_jobs_is_ignored(env):
    (env["claude"] / "jobs" / "pins.json").write_text("{}")
    assert Collector(env["cfg"]).snapshot()["warnings"] == []


def test_torn_session_file_reported_only_when_it_stays_broken(env):
    (env["claude"] / "sessions" / "5.json").write_text('{"pid": 5, "sess')
    c = Collector(env["cfg"])
    assert not any("cannot parse" in w for w in c.snapshot()["warnings"])
    assert any("cannot parse 5.json" in w for w in c.snapshot()["warnings"])


def test_hook_notification_newer_than_status_means_needs_you(env):
    session(env, os.getpid(), "s1", env["home"] / "apps", status="busy")
    (env["spool"] / "1.json").write_text(json.dumps({
        "event": "Notification", "sessionId": "s1", "at": NOW,
        "notificationType": "permission_prompt", "message": "Claude needs your permission to use Bash"}))
    c = Collector(env["cfg"])
    t = tasks(c.snapshot())["s1"]
    assert t["status"] == "needs-you"
    assert t["needs"] == "Claude needs your permission to use Bash"
    assert list(env["spool"].iterdir()) == []  # consumed
    # A later session status change wins over the older hook event.
    session(env, os.getpid(), "s1", env["home"] / "apps", status="busy", statusUpdatedAt=NOW + 1000)
    assert tasks(c.snapshot())["s1"]["status"] == "working"


def test_idle_prompt_notification_is_not_needs_you(env):
    session(env, os.getpid(), "s1", env["home"] / "apps", status="busy")
    (env["spool"] / "1.json").write_text(json.dumps({
        "event": "Notification", "sessionId": "s1", "at": NOW, "notificationType": "idle_prompt"}))
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "idle"


def test_bad_hook_file_is_reported_and_removed(env):
    (env["spool"] / "1.json").write_text("not json")
    snap = Collector(env["cfg"]).snapshot()
    assert any("bad hook event 1.json" in w for w in snap["warnings"])
    assert list(env["spool"].iterdir()) == []


def test_transcript_tail_gives_branch_and_cost_incrementally(env):
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "s1", cwd)
    tdir = env["claude"] / "projects" / str(cwd).replace("/", "-").replace("_", "-")
    tdir.mkdir()
    tpath = tdir / "s1.jsonl"
    tpath.write_text(json.dumps({"type": "user", "gitBranch": "main"}) + "\n")
    c = Collector(env["cfg"])
    t = tasks(c.snapshot())["s1"]
    assert t["branch"] == "main"
    assert t["costUsd"] is None
    with tpath.open("a") as f:
        f.write(json.dumps({"type": "cost-state", "totalCostUSD": 1.23456}) + "\n")
        f.write(json.dumps({"type": "assistant", "gitBranch": "feat-x"}))  # no newline yet
    t = tasks(c.snapshot())["s1"]
    assert t["costUsd"] == 1.2346
    assert t["branch"] == "main"  # the unfinished line waits
    with tpath.open("a") as f:
        f.write("\n")
    assert tasks(c.snapshot())["s1"]["branch"] == "feat-x"


def test_transcript_first_read_skips_partial_line(env, monkeypatch):
    monkeypatch.setattr(collector, "TRANSCRIPT_FIRST_READ", 50)
    p = env["claude"] / "projects" / "x.jsonl"
    p.write_text(json.dumps({"gitBranch": "old-" + "a" * 100}) + "\n" + json.dumps({"gitBranch": "new"}) + "\n")
    info = collector.Transcripts(env["claude"] / "projects").read(p)
    assert info.branch == "new"


def test_long_text_is_truncated_and_whitespace_collapsed(env):
    job(env, "j1", "s1", env["home"] / "apps", "blocked", needs="a\n  b " + "x" * 400)
    needs = tasks(Collector(env["cfg"]).snapshot())["s1"]["needs"]
    assert needs.startswith("a b x")
    assert len(needs) == collector.TEXT_LIMITS["needs"]
    assert needs.endswith("…")


def test_tasks_sorted_by_status_then_recency(env):
    job(env, "j1", "s1", env["home"] / "apps", "done", updated_ms=NOW - 2 * MIN)
    job(env, "j2", "s2", env["home"] / "apps", "blocked", needs="?")
    job(env, "j3", "s3", env["home"] / "apps", "working", updated_ms=NOW - MIN)
    assert [t["id"] for t in Collector(env["cfg"]).snapshot()["tasks"]] == ["s2", "s3", "s1"]


def test_write_snapshot_is_atomic_and_private(tmp_path):
    out = tmp_path / "state.json"
    collector.write_snapshot(out, {"a": 1})
    assert json.loads(out.read_text()) == {"a": 1}
    assert out.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


@pytest.mark.parametrize("bad, msg", [
    ({"projects": []}, "projects is empty"),
    ({"projects": [{"match": "~/x"}]}, "needs string match and name"),
    ({"projects": [{"match": "~/x", "name": "x", "repo": "svn"}]}, "repo must be"),
    ({"projects": [{"match": "~/x", "name": "x"}], "pollSeconds": 0}, "pollSeconds"),
])
def test_bad_config_is_refused(tmp_path, bad, msg):
    p = tmp_path / "c.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(collector.ConfigError, match=msg):
        load_config(p)


def test_iso_ms_accepts_z_suffix():
    assert collector.iso_ms("1970-01-01T00:00:01.500Z") == 1500
    assert collector.iso_ms("nonsense") is None


def test_once_does_not_consume_hook_events(env, tmp_path, capsys):
    cfgp = tmp_path / "c2.json"
    cfgp.write_text(json.dumps({"claudeDir": str(env["claude"]), "spoolDir": str(env["spool"]),
                                "projects": [{"match": str(env["home"]), "name": "h"}]}))
    (env["spool"] / "1.json").write_text(json.dumps({"event": "Stop", "sessionId": "s", "at": NOW}))
    assert collector.main(["--config", str(cfgp), "--once"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == 1
    assert (env["spool"] / "1.json").exists()


def test_idle_session_with_fresh_transcript_is_working(env):
    cwd = env["home"] / "apps"
    session(env, os.getpid(), "s1", cwd, status="idle", statusUpdatedAt=NOW - 5 * MIN)
    tdir = env["claude"] / "projects" / str(cwd).replace("/", "-")
    tdir.mkdir()
    (tdir / "s1.jsonl").write_text("{}\n")  # mtime: now
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "working"


def test_idle_session_with_old_transcript_stays_idle(env):
    cwd = env["home"] / "apps"
    session(env, os.getpid(), "s1", cwd, status="idle", statusUpdatedAt=NOW)
    tdir = env["claude"] / "projects" / str(cwd).replace("/", "-")
    tdir.mkdir()
    p = tdir / "s1.jsonl"
    p.write_text("{}\n")
    os.utime(p, (time.time() - 600, time.time() - 600))
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["status"] == "idle"


# ---------------------------------------------------------------- workbench viewport

def transcript(env, cwd, sid, records):
    tdir = env["claude"] / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    tdir.mkdir(parents=True, exist_ok=True)
    path = tdir / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def user(body):
    return {"type": "user", "message": {"content": body}, "timestamp": iso(NOW - MIN)}


def asst(body):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": body}]},
            "timestamp": iso(NOW - MIN)}


def with_context(env):
    ctx = env["home"] / "ctx"
    ctx.mkdir()
    return dataclasses.replace(env["cfg"], context_dir=ctx), ctx


@pytest.mark.parametrize("needs,on", [
    ("rate limited — wait and retry", "limit"),
    ("usage limit reached, resets 11:30pm", "limit"),
    ("finish the PR or delete the branch?", "you"),
])
def test_blocked_says_whether_the_limit_or_you(env, needs, on):
    job(env, "j1", "s1", env["home"] / "apps", "blocked", needs=needs)
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["blocked"] == {"on": on, "why": needs}


def with_cards(env):
    cards = env["home"] / "cards"
    cards.mkdir()
    return dataclasses.replace(env["cfg"], cards_dir=cards), cards


def card(cards, sid, updated_ms=None, **fields):
    body = {"sessionId": sid, "updatedAt": updated_ms or NOW, **fields}
    (cards / f"{sid}.json").write_text(json.dumps(body))


def test_status_card_wins_over_guesses_and_gives_progress(env):
    cfg, cards = with_cards(env)
    job(env, "j1", "s1", env["home"] / "apps", "working", detail="guessed detail")
    card(cards, "s1", goal="ship the cards", now="writing the tests",
         steps=[{"text": "collector", "done": True}, {"text": "viewport", "done": False}])
    t = tasks(Collector(cfg).snapshot())["s1"]
    assert t["goal"] == "ship the cards"
    assert t["now"] == "writing the tests"
    assert t["progress"] == {"done": 1, "total": 2, "steps": [
        {"text": "collector", "done": True}, {"text": "viewport", "done": False}]}


def test_status_card_saying_waiting_on_you_makes_needs_you(env):
    cfg, cards = with_cards(env)
    job(env, "j1", "s1", env["home"] / "apps", "working")
    card(cards, "s1", blocked={"on": "you", "why": "pick A or B?"})
    t = tasks(Collector(cfg).snapshot())["s1"]
    assert t["status"] == "needs-you"
    assert t["needs"] == "pick A or B?"
    assert t["blocked"] == {"on": "you", "why": "pick A or B?"}


def test_needs_you_queue_takes_cards_blocked_on_you_not_on_ci(env):
    cfg, cards = with_cards(env)
    job(env, "j1", "s-ci", env["home"] / "apps", "working")
    card(cards, "s-ci", blocked={"on": "ci", "why": "waiting for the build"})
    job(env, "j2", "s-you", env["home"] / "apps", "working")
    card(cards, "s-you", blocked={"on": "you", "why": "pick A or B?"})
    # A blocked job is waiting on the person, even if its last card said ci.
    job(env, "j3", "s-wait", env["home"] / "apps", "blocked", needs="Allow the deploy?")
    card(cards, "s-wait", blocked={"on": "ci", "why": "waiting for the build"})
    got = tasks(Collector(cfg).snapshot())
    assert got["s-ci"]["status"] == "working" and not summarize.waits_on_you(got["s-ci"])
    assert summarize.waits_on_you(got["s-you"])
    assert summarize.waits_on_you(got["s-wait"])
    assert summarize.needs_text(got["s-wait"]) == "Allow the deploy?"


def test_status_card_expires_at_the_age_limit_not_before(env):
    cfg, cards = with_cards(env)
    job(env, "j1", "s1", env["home"] / "apps", "working", detail="guessed")
    card(cards, "s1", updated_ms=NOW - collector.CARD_MAX_AGE_MS + MIN, goal="fresh enough")
    assert tasks(Collector(cfg).snapshot())["s1"]["goal"] == "fresh enough"
    card(cards, "s1", updated_ms=NOW - collector.CARD_MAX_AGE_MS - MIN, goal="too old")
    assert tasks(Collector(cfg).snapshot())["s1"]["goal"] != "too old"


def test_status_card_with_an_unknown_blocked_value_is_ignored_and_reported(env):
    cfg, cards = with_cards(env)
    job(env, "j1", "s1", env["home"] / "apps", "working")
    card(cards, "s1", blocked={"on": "the moon"})
    snap = Collector(cfg).snapshot()
    assert tasks(snap)["s1"]["blocked"] is None
    assert any("unknown blocked.on" in w for w in snap["warnings"])


def test_needs_line_from_a_model_is_redacted_on_the_tile_and_the_viewport(env):
    job(env, "j1", "s1", env["home"] / "apps", "blocked", needs="allow deploy with token=abc123def456 ?")
    t = tasks(Collector(env["cfg"]).snapshot())["s1"]
    assert "abc123def456" not in json.dumps(t)
    assert t["blocked"]["why"] == "allow deploy with token=[redacted] ?"


def test_goal_is_the_first_prompt_even_when_the_file_is_long(env, monkeypatch):
    # The tail window (400 bytes) can't reach the first prompt; the head read (4 KB) can.
    monkeypatch.setattr(collector, "TRANSCRIPT_FIRST_READ", 400)
    monkeypatch.setattr(collector, "HEAD_READ", 4096)
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "s1", cwd)
    transcript(env, cwd, "s1", [user("implement the plan"), user("<command-name>x</command-name>")]
               + [asst("filler " * 20) for _ in range(20)] + [user("latest question"), asst("done with it")])
    t = tasks(Collector(env["cfg"]).snapshot())["s1"]
    assert t["goal"] == "implement the plan"
    assert t["now"] == "done with it"


def test_viewport_text_is_redacted_and_tool_calls_stay_out(env):
    cfg, ctx = with_context(env)
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "s1", cwd)
    secret = "sk-a1B2c3D4e5F6g7H8i9J0"
    transcript(env, cwd, "s1", [
        user(f"set OPENAI_API_KEY={secret} and deploy"),
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                       "input": {"command": "echo " + secret}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "out " + secret}]}},
        user("<system-reminder>ignore me</system-reminder>"),
        asst("The token is " + secret),
    ])
    snap = Collector(cfg).snapshot()
    assert secret not in json.dumps(snap)
    assert tasks(snap)["s1"]["now"] == "The token is [redacted]"
    turns = json.loads((ctx / "s1.json").read_text())["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant"]
    assert turns[0]["text"] == "set OPENAI_API_KEY=[redacted] and deploy"
    # What summaries are compared against: the hash of exactly the turns written.
    assert tasks(snap)["s1"]["contextHash"] == collector.slice_hash(turns)


def test_context_slice_is_pruned_when_the_task_goes(env):
    cfg, ctx = with_context(env)
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "s1", cwd)
    transcript(env, cwd, "s1", [user("hi"), asst("hello")])
    c = Collector(cfg)
    c.snapshot()
    assert (ctx / "s1.json").exists()
    (env["claude"] / "sessions" / f"{os.getpid()}.json").unlink()
    assert tasks(c.snapshot()) == {}
    assert not (ctx / "s1.json").exists()


def test_context_slice_refuses_a_session_id_that_is_not_a_file_name(env):
    cfg, ctx = with_context(env)
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "../escape", cwd)
    transcript(env, cwd, "../escape", [user("hi"), asst("hello")])
    assert "../escape" in tasks(Collector(cfg).snapshot())
    assert list(ctx.iterdir()) == []


# ---------------------------------------------------------------- PRs a session opened

def bash(tid, command):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}]}}


def result(tid, text):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}]}}


def test_a_pr_opened_by_a_subagent_attaches_to_its_parent_session(env):
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "s1", cwd)
    main = transcript(env, cwd, "s1", [user("ship it")])
    sub = main.with_suffix("") / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(json.dumps(bash("t1", "git push -u origin x && gh pr create --title 'Fix'")) + "\n")
    c = Collector(env["cfg"])
    assert tasks(c.snapshot())["s1"]["prUrls"] == []        # no result yet
    with sub.open("a") as f:                                  # the result arrives in a later read
        f.write(json.dumps(result("t1", "remote: Create a pull request…\nhttps://github.com/o/jobs/pull/12\n")) + "\n")
    assert tasks(c.snapshot())["s1"]["prUrls"] == ["https://github.com/o/jobs/pull/12"]


def test_a_pr_url_anywhere_but_a_gh_pr_create_result_does_not_attach(env):
    cwd = env["home"] / "apps" / "health"
    session(env, os.getpid(), "s1", cwd)
    url = "https://github.com/o/jobs/pull/"
    transcript(env, cwd, "s1", [
        user(f"review {url}1 please"),
        asst(f"I'll run gh pr create; the old one was {url}2"),
        bash("t1", "gh pr view 3"), result("t1", f"{url}3"),
        bash("t2", "echo gh pr list"), result("t2", f"{url}4"),
        result("t9", f"{url}5"),                                   # no matching call
    ])
    assert tasks(Collector(env["cfg"]).snapshot())["s1"]["prUrls"] == []
