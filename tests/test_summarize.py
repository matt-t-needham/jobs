import json

import pytest

import collector
from broker import summarize


def setup(tmp_path):
    ctx, out = tmp_path / "context", tmp_path / "summaries"
    ctx.mkdir()
    snap = tmp_path / "state.json"
    snap.write_text(json.dumps({"tasks": [
        {"id": "s1", "projectId": "bix", "repo": "jobs", "name": "cards", "status": "working"}]}))
    cfg = summarize.Settings(claude_bin="unused", context_dir=ctx, summaries_dir=out, snapshot_file=snap)
    return cfg, ctx, out


def slice_(ctx, sid, text, updated=1):
    turns = [{"role": "user", "at": 1, "text": text}]
    (ctx / f"{sid}.json").write_text(json.dumps({"sessionId": sid, "updatedAt": updated, "turns": turns}))
    return turns


def test_a_session_is_summarised_again_only_when_its_slice_changed(tmp_path):
    cfg, ctx, out = setup(tmp_path)
    calls = []

    def call(system, prompt):
        calls.append(system)
        return f"summary {len(calls)}"

    turns = slice_(ctx, "s1", "first")
    assert summarize.run(cfg, call) == 0
    rec = json.loads((out / "s1.json").read_text())
    assert rec["ok"] and rec["sourceHash"] == collector.slice_hash(turns)
    assert calls == [summarize.SESSION_SYSTEM, summarize.PROJECT_SYSTEM]

    # The collector rewrites the slice when the transcript changes, often with the same
    # turns (tool calls carry no text): same turns, no new call, and no new roll-up.
    slice_(ctx, "s1", "first", updated=2)
    summarize.run(cfg, call)
    assert len(calls) == 2

    slice_(ctx, "s1", "second", updated=3)
    summarize.run(cfg, call)
    assert calls[2:] == [summarize.SESSION_SYSTEM, summarize.PROJECT_SYSTEM]
    assert json.loads((out / "s1.json").read_text())["summary"] == "summary 3"


def test_a_failed_summary_keeps_the_old_text_only_as_last_good(tmp_path):
    cfg, ctx, out = setup(tmp_path)
    slice_(ctx, "s1", "first")
    summarize.run(cfg, lambda s, p: "the good one")
    slice_(ctx, "s1", "second", updated=2)

    def fail(system, prompt):
        raise summarize.SummaryError("claude exited 1")

    assert summarize.run(cfg, fail) == 1
    rec = json.loads((out / "s1.json").read_text())
    assert rec["ok"] is False and rec["summary"] is None and rec["error"] == "claude exited 1"
    assert rec["lastGood"]["summary"] == "the good one"


def blocked_on_you(cfg, needs):
    cfg.snapshot_file.write_text(json.dumps({"tasks": [
        {"id": "s1", "projectId": "bix", "repo": "jobs", "name": "cards", "status": "needs-you",
         "needs": needs, "blocked": {"on": "you", "why": needs}}]}))


def test_a_blocked_task_is_sorted_again_only_when_its_needs_text_changes(tmp_path):
    cfg, ctx, out = setup(tmp_path)
    sorts = []

    def call(system, prompt):
        assert system == summarize.SORT_SYSTEM   # no slices, so no summaries
        sorts.append(prompt)
        return "sign-off"

    blocked_on_you(cfg, "Merge the release PR?")
    summarize.run(cfg, call)
    summarize.run(cfg, call)
    assert len(sorts) == 1
    rec = json.loads((out / "sorts" / "s1.json").read_text())
    assert rec["ok"] and rec["group"] == "sign-off"
    assert rec["sourceHash"] == summarize.needs_hash("Merge the release PR?")

    blocked_on_you(cfg, "Send the email?")
    summarize.run(cfg, call)
    assert len(sorts) == 2 and "Send the email?" in sorts[1]


@pytest.mark.parametrize("reply", ["taste, I think", "hands-on or sign-off", "design"])
def test_a_sort_answer_outside_the_four_groups_is_a_failure(tmp_path, reply):
    cfg, ctx, out = setup(tmp_path)
    blocked_on_you(cfg, "Which colour?")
    assert summarize.run(cfg, lambda s, p: reply) == 1
    rec = json.loads((out / "sorts" / "s1.json").read_text())
    assert rec["ok"] is False and rec["group"] is None
    assert reply not in rec["error"]   # model text stays out of errors and logs
