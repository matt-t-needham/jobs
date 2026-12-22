import json
import os
import re
from pathlib import Path

import pytest

import status_mcp
from status_mcp import CardError, Context, handle, validate

PARENT = 4242

class AllOn:
    """Every switch on: these tests are about the tools, not the switches."""
    def check(self, tool_id):
        return True, "allowed"


OPEN = status_mcp.ToolGate(AllOn())


@pytest.fixture
def ctx(tmp_path):
    sessions = tmp_path / "sessions"
    cards = tmp_path / "cards"
    sessions.mkdir()
    cards.mkdir()
    (sessions / f"{PARENT}.json").write_text(json.dumps({"pid": PARENT, "sessionId": "abc-123"}))
    return Context(sessions, cards, PARENT, clock=lambda: 1_000, gate=OPEN,
                   usage_log=tmp_path / "usage.log")


def call(ctx, args):
    return handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "report_status", "arguments": args}}, ctx)["result"]


@pytest.mark.parametrize("args", [
    {"blocked": {"on": "the moon"}},
    {"blocked": "waiting"},
    {"steps": [{"text": "no done flag"}]},
    {"steps": [{"text": "x", "done": True}] * (status_mcp.MAX_STEPS + 1)},
    {"goal": 7},
])
def test_bad_arguments_are_refused_and_nothing_is_written(ctx, args):
    result = call(ctx, args)
    assert result["isError"] is True
    assert list(ctx.cards_dir.iterdir()) == []


def test_card_lands_for_the_session_whose_pid_is_the_parent(ctx):
    result = call(ctx, {"goal": "g", "steps": [{"text": "s", "done": False}],
                        "blocked": {"on": "limit", "why": "resets 11:30pm"}})
    assert result == {"content": [{"type": "text", "text": "Status recorded."}], "isError": False}
    body = json.loads((ctx.cards_dir / "abc-123.json").read_bytes())
    assert body == {"goal": "g", "now": None, "steps": [{"text": "s", "done": False}],
                    "blocked": {"on": "limit", "why": "resets 11:30pm"}, "readyForReview": False,
                    "sessionId": "abc-123", "updatedAt": 1_000}


def test_no_session_file_for_the_parent_is_refused(tmp_path):
    ctx = Context(tmp_path, tmp_path, 99, clock=lambda: 1, gate=OPEN, usage_log=tmp_path / "usage.log")
    result = call(ctx, {"goal": "g"})
    assert result["isError"] is True
    assert "no session file" in result["content"][0]["text"]


def test_session_file_for_another_pid_is_refused(tmp_path):
    (tmp_path / "99.json").write_text(json.dumps({"pid": 1, "sessionId": "x"}))
    with pytest.raises(CardError):
        status_mcp.session_for_parent(tmp_path, 99)


def test_protocol_answers_initialize_and_lists_the_tools(ctx):
    init = handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}, ctx)
    assert init["result"]["serverInfo"]["name"] == "jobs-status"
    tools = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ctx)["result"]["tools"]
    assert [t["name"] for t in tools] == ["report_status", "add_todo", "list_todos"]


def test_notifications_get_no_reply_and_unknown_methods_get_an_error(ctx):
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, ctx) is None
    err = handle({"jsonrpc": "2.0", "id": 5, "method": "resources/list"}, ctx)
    assert err["error"]["code"] == -32601


def test_add_todo_always_writes_not_ready_with_the_calling_sessions_author(tmp_path):
    apps = tmp_path / "apps"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / f"{PARENT}.json").write_text(json.dumps({
        "pid": PARENT, "sessionId": "abc-123", "name": "fix roster sync",
        "cwd": str(apps / "jobs" / ".claude" / "worktrees" / "p3")}))
    db, export = tmp_path / "todos.db", tmp_path / "export" / "todos.json"
    ctx = Context(sessions, tmp_path, PARENT, todos_db=db, todos_export=export, apps_root=apps,
                  gate=OPEN, usage_log=tmp_path / "usage.log")
    # A caller can't choose the state, the author or the source: no field the tool reads.
    result = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "add_todo", "arguments": {"project": "infra", "text": "Rotate logs", "why": "disk",
                                           "state": 1, "by": "Matt", "source": "matt"}}}, ctx)["result"]
    assert result["isError"] is False
    conn = status_mcp.DB.connect(db)
    [item] = status_mcp.DB.list_todos(conn)
    conn.close()
    assert (item.project, item.state, item.text, item.why) == ("infra", 0, "Rotate logs", "disk")
    assert (item.by, item.source) == ("agent:jobs/fix roster sync", "agent")
    assert json.loads(export.read_text())["todos"][0]["id"] == item.id
    listed = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "list_todos", "arguments": {"project": "infra"}}}, ctx)["result"]
    assert json.loads(listed["content"][0]["text"]) == [
        {"id": item.id, "project": "infra", "state": 0, "text": "Rotate logs", "why": "disk"}]


@pytest.mark.parametrize("tool", ["add_todo", "list_todos"])
def test_the_todo_tools_refuse_without_a_database(ctx, tool):
    result = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": tool, "arguments": {"project": "jobs", "text": "x"}}}, ctx)["result"]
    assert result["isError"] is True and "todosDb" in result["content"][0]["text"]


@pytest.mark.parametrize("project", ["../etc", "Jobs", ""])
def test_add_todo_refuses_unsafe_project_names(tmp_path, ctx, project):
    ctx.todos_db = tmp_path / "todos.db"
    result = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "add_todo", "arguments": {"project": project, "text": "x"}}}, ctx)["result"]
    assert result["isError"] is True
    assert not ctx.todos_db.exists()


# --- The usage log -------------------------------------------------------------------------

class TodosOff:
    def check(self, tool_id):
        return tool_id != "jobs.add_todo", "off"


def test_each_call_logs_how_it_went_and_nothing_it_was_given(ctx):
    ctx.gate = status_mcp.ToolGate(TodosOff())
    secret = "SECRET-ARGUMENT"

    def run(name, args):
        handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": args}}, ctx)

    run("report_status", {"goal": secret})
    run("add_todo", {"project": "jobs", "text": secret})
    run("report_status", {"goal": "g", "blocked": secret})
    run("list_todos", {})                  # no todosDb on this context
    run("report_status", {"ack": [secret]})   # "abc-123" is no inbox id: not the arguments' fault
    run(secret, {})                        # not one of our tools: no line
    lines = re.sub(r"ms=\d+\n", "ms=N\n", ctx.usage_log.read_text())
    assert lines == "".join(
        f"1970-01-01T00:00:01Z {level} jobs-status tool call agent=claude-code tool={tool} "
        f"result={result} ms=N\n" for level, tool, result in (
            ("INFO", "jobs.report_status", "ok"),
            ("WARNING", "jobs.add_todo", "refused"),
            ("INFO", "jobs.report_status", "bad_input"),
            ("WARNING", "jobs.list_todos", "unavailable"),
            ("WARNING", "jobs.report_status", "error")))


def test_an_unwritable_usage_log_warns_once_and_the_calls_still_work(ctx, tmp_path, caplog):
    ctx.usage_log = tmp_path / "no-such-dir" / "usage.log"
    for _ in range(2):
        assert call(ctx, {"goal": "g"})["isError"] is False
    assert [r.levelname for r in caplog.records if "usage log" in r.getMessage()] == ["WARNING"]


# --- The switches on mcp.bix.computer (bix-infra's capabilities module, by path) ---------

CAPABILITIES = Path(os.environ.get("JOBS_CAPABILITIES_MODULE",
                                   os.path.expanduser(status_mcp.CAPABILITY_DEFAULTS["module"])))
needs_module = pytest.mark.skipif(not CAPABILITIES.is_file(),
                                  reason=f"no capabilities module at {CAPABILITIES}")
MANIFEST = """
[[tool]]
id = "jobs.report_status"
service = "jobs"
kind = "act"
agents = ["claude-code"]
keep_on_without_toggles = true
summary = "status cards"

[[tool]]
id = "jobs.add_todo"
service = "jobs"
kind = "act"
agents = ["claude-code"]
summary = "add a todo"

[[tool]]
id = "jobs.list_todos"
service = "jobs"
kind = "read"
agents = ["claude-code"]
summary = "list todos"
"""


def write_toggles(path, off):
    path.write_text(json.dumps({"version": 1, "agents": {
        "claude-code": {"all_off": False, "off": off}}}))


@pytest.fixture
def switched(tmp_path):
    """A server with todos and real switches: (ctx, toggles path)."""
    (tmp_path / "capabilities.toml").write_text(MANIFEST)
    (tmp_path / "services.toml").write_text('[[service]]\nid = "jobs"\n')
    toggles = tmp_path / "toggles.json"
    write_toggles(toggles, [])
    gate = status_mcp.load_gate({"module": CAPABILITIES, "manifest": tmp_path / "capabilities.toml",
                                 "services": tmp_path / "services.toml", "toggles": toggles})
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / f"{PARENT}.json").write_text(json.dumps({"pid": PARENT, "sessionId": "abc-123"}))
    cards = tmp_path / "cards"
    cards.mkdir()
    ctx = Context(sessions, cards, PARENT, clock=lambda: 1_000, todos_db=tmp_path / "todos.db", gate=gate,
                  usage_log=tmp_path / "usage.log")
    return ctx, toggles


def tool_call(ctx, name, args):
    return handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": args}}, ctx)["result"]


def todo_count(ctx):
    if not ctx.todos_db.exists():
        return 0
    conn = status_mcp.DB.connect(ctx.todos_db)
    try:
        return len(status_mcp.DB.list_todos(conn))
    finally:
        conn.close()


def listed(ctx):
    return [t["name"] for t in handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, ctx)["result"]["tools"]]


@needs_module
def test_a_switch_flipped_between_calls_applies_to_the_next_call(switched):
    ctx, toggles = switched
    write_toggles(toggles, ["jobs.add_todo"])
    refused = tool_call(ctx, "add_todo", {"project": "jobs", "text": "x"})
    assert refused == {"isError": True, "content": [{"type": "text", "text":
        "add_todo is switched off on mcp.bix.computer "
        "(refused: jobs.add_todo is switched off for claude-code)."}]}
    assert todo_count(ctx) == 0
    assert listed(ctx) == ["report_status", "list_todos"]
    write_toggles(toggles, [])
    assert tool_call(ctx, "add_todo", {"project": "jobs", "text": "x"})["isError"] is False
    assert todo_count(ctx) == 1
    assert listed(ctx) == ["report_status", "add_todo", "list_todos"]


@needs_module
def test_without_the_toggles_file_act_tools_are_off_but_status_cards_and_reads_stay(switched):
    ctx, toggles = switched
    toggles.unlink()
    assert tool_call(ctx, "list_todos", {})["isError"] is False
    refused = tool_call(ctx, "add_todo", {"project": "jobs", "text": "x"})
    assert refused["isError"] is True and "switches unreadable" in refused["content"][0]["text"]
    assert todo_count(ctx) == 0
    assert tool_call(ctx, "report_status", {"goal": "g"})["isError"] is False


def test_without_the_capabilities_module_only_status_cards_stay_on(tmp_path):
    gate = status_mcp.load_gate({k: tmp_path / "missing" for k in status_mcp.CAPABILITY_DEFAULTS})
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / f"{PARENT}.json").write_text(json.dumps({"pid": PARENT, "sessionId": "abc-123"}))
    ctx = Context(sessions, tmp_path, PARENT, clock=lambda: 1, todos_db=tmp_path / "todos.db", gate=gate,
                  usage_log=tmp_path / "usage.log")
    assert listed(ctx) == ["report_status"]
    assert tool_call(ctx, "report_status", {"goal": "g"})["isError"] is False
    for name in ("add_todo", "list_todos"):
        refused = tool_call(ctx, name, {"project": "jobs", "text": "x"})
        assert refused["isError"] is True
        assert "switched off on mcp.bix.computer" in refused["content"][0]["text"]
        assert "can't be loaded" in refused["content"][0]["text"]
    assert not ctx.todos_db.exists()
