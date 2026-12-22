"""Redirects: queued -> delivered (hook.py) -> acknowledged (report_status ack)."""
import io
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import hook
import inbox as INBOX
import status_mcp
from broker import broker as B

HOOK = str(Path(__file__).resolve().parent.parent / "hook.py")
SID = "0b6c3a52-2f4e-4c1e-9d47-5d1c9a7e8f01"
PARENT = 4242

class AllOn:
    """Every switch on: these tests are about the tools, not the switches."""
    def check(self, tool_id):
        return True, "allowed"


OPEN = status_mcp.ToolGate(AllOn())


@pytest.fixture
def dirs(tmp_path):
    spool, box = tmp_path / "spool", tmp_path / "inbox"
    spool.mkdir()
    return spool, box   # the inbox is the spool's sibling, as hook.py finds it


def run_hook(spool, event, **extra):
    stdin = json.dumps(dict({"hook_event_name": event, "session_id": SID}, **extra))
    return subprocess.run([sys.executable, "-I", HOOK, "--spool", str(spool)],
                          input=stdin, capture_output=True, text=True, timeout=10)


def states(box):
    return [m["state"] for m in INBOX.messages(box, SID)[0]]


def test_post_tool_use_delivers_once_as_additional_context(dirs):
    spool, box = dirs
    m = INBOX.add_message(box, SID, "Stop the refactor\nand fix the CI first")
    r = run_hook(spool, "PostToolUse", tool_name="Bash")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    assert "Stop the refactor\nand fix the CI first" in out["additionalContext"]
    assert m["id"] in out["additionalContext"]
    assert "Stop the refactor" not in r.stderr
    assert [x["via"] for x in INBOX.messages(box, SID)[0]] == ["PostToolUse"]
    assert stat.S_IMODE((box / f"{SID}.jsonl").stat().st_mode) == 0o600
    assert len(list(spool.iterdir())) == 1        # the spool event is still written
    again = run_hook(spool, "PostToolUse")
    assert again.returncode == 0 and again.stdout == ""


def test_stop_blocks_with_the_message_as_reason(dirs):
    spool, box = dirs
    INBOX.add_message(box, SID, "Use the other branch")
    r = run_hook(spool, "Stop", stop_hook_active=False)
    assert r.returncode == 0, r.stderr
    body = json.loads(r.stdout)
    assert body["decision"] == "block" and "Use the other branch" in body["reason"]
    assert states(box) == ["delivered"]


def test_stop_with_nothing_queued_does_not_block(dirs):
    spool, box = dirs
    INBOX.add_message(box, SID, "already handed over")
    run_hook(spool, "Stop")
    # The block above made the session continue; its next stop has nothing queued.
    r = run_hook(spool, "Stop", stop_hook_active=True)
    assert r.returncode == 0 and r.stdout == ""


def test_a_subagent_hook_delivers_nothing(dirs):
    spool, box = dirs
    INBOX.add_message(box, SID, "for the main thread")
    r = run_hook(spool, "PostToolUse", agent_id="a1")
    assert r.returncode == 0 and r.stdout == ""
    assert states(box) == ["queued"]


class BrokenStdout(io.StringIO):
    def write(self, s):
        raise BrokenPipeError(32, "Broken pipe")


def test_a_failed_write_keeps_the_message_queued(dirs, monkeypatch, capsys):
    spool, box = dirs
    INBOX.add_message(box, SID, "do not lose me")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "PostToolUse", "session_id": SID})))
    rc = hook.main(["--spool", str(spool)], out=BrokenStdout())
    assert rc == 1      # non-blocking: never 2
    assert states(box) == ["queued"]
    assert "do not lose me" not in capsys.readouterr().err


@pytest.fixture
def ctx(tmp_path):
    sessions, cards = tmp_path / "sessions", tmp_path / "cards"
    sessions.mkdir()
    cards.mkdir()
    (sessions / f"{PARENT}.json").write_text(json.dumps({"pid": PARENT, "sessionId": SID}))
    return status_mcp.Context(sessions, cards, PARENT, clock=lambda: 5, inbox_dir=tmp_path / "inbox",
                              gate=OPEN, usage_log=tmp_path / "usage.log")


def report(ctx, args):
    return status_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "report_status", "arguments": args}}, ctx)["result"]


def test_ack_acknowledges_known_ids_only_and_leaves_the_card(ctx):
    report(ctx, {"goal": "the goal"})
    m = INBOX.add_message(ctx.inbox_dir, SID, "change course")
    result = report(ctx, {"ack": [m["id"], "not-a-message"]})
    text = result["content"][0]["text"]
    assert "Acknowledged 1" in text and "not-a-message" in text
    msgs, _ = INBOX.messages(ctx.inbox_dir, SID)
    assert [(x["state"], x["ackedAt"]) for x in msgs] == [("acknowledged", 5)]
    assert len((ctx.inbox_dir / f"{SID}.jsonl").read_text().splitlines()) == 2   # message + its ack
    card = json.loads((ctx.cards_dir / f"{SID}.json").read_text())
    assert card["goal"] == "the goal"     # an ack alone doesn't blank the card


def test_broker_redirect_queues_and_never_audits_the_text(tmp_path):
    state = tmp_path / "state"
    cfg = B.Settings(socket_path=state / "s.sock", state_dir=state, aud="a", team="t",
                     inbox_dir=tmp_path / "inbox")
    broker = B.Broker(cfg, verify=lambda tok: tok == "good")
    r = broker.dispatch({"action": "redirect", "token": "good", "sessionId": SID, "text": "SECRET-REDIRECT-99"})
    assert r["ok"] and r["state"] == "queued"
    too_long = broker.dispatch({"action": "redirect", "token": "good", "sessionId": SID,
                                "text": "x" * (INBOX.MAX_TEXT + 1)})
    assert too_long["status"] == 400
    got = broker.dispatch({"action": "inbox", "token": "good", "sessionIds": [SID, "1" * 8 + "-1111-1111-1111-" + "1" * 12]})
    assert [(s["sessionId"], [(m["text"], m["state"]) for m in s["messages"]]) for s in got["sessions"]] == \
        [(SID, [("SECRET-REDIRECT-99", "queued")])]
    assert stat.S_IMODE((tmp_path / "inbox").stat().st_mode) == 0o700
    log = (state / "audit.log").read_text()
    assert "redirect" in log and "SECRET-REDIRECT" not in log
