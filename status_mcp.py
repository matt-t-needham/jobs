#!/usr/bin/env python3
"""jobs status-card server: two MCP tools, report_status and add_todo.

Claude Code starts this as a stdio MCP server, registered at user level. The
session it acts for is the one whose pid is this process's parent
(sessions/<pid>.json), so the tools take no session id.

- report_status: the card lands in cards/<sessionId>.json, which the collector merges
  into the task (DESIGN.md §3). Its `ack: [messageId]` marks redirects from Matt that
  hook.py delivered as acknowledged, in ~/jobs/inbox/<sessionId>.jsonl (DESIGN.md §9d);
  an ack alone leaves the card untouched. `ready_for_review: true` offers Matt a fresh-eyes
  review of the session's PR on the board (DESIGN.md §9e).
- add_todo: appends a not-ready item (state 0) to ## Pending of
  <todosDir>/<project>.md, By `agent:<project>/<session name>`, under the todos lock, and
  commits it as the broker does (DESIGN.md §12). todosDir and todosRepo come from
  config/broker.json (JOBS_BROKER_CONFIG); without them the tool refuses.

Stdlib only, Python 3.9 syntax, run with `python3 -I status_mcp.py`; it imports the
broker's stdlib-only todo module from its own checkout, as tick.py does. Messages are
newline-delimited JSON-RPC on stdin/stdout; diagnostics go to stderr.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python3 -I leaves the script dir out
from broker import todos as TODOS  # noqa: E402
import inbox as INBOX  # noqa: E402

PROTOCOL = "2024-11-05"
BLOCKED_ON = ("you", "limit", "ci", "deploy", "task", "other")
MAX_STEPS = 20
MAX_TEXT = 300
MAX_ACKS = 20
CARD_FIELDS = ("goal", "steps", "now", "blocked", "ready_for_review")
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

TOOL = {
    "name": "report_status",
    "description": (
        "Report this session's status to the jobs dashboard. Call it at the start with the goal "
        "and the plan as steps, again at each step (update done), and whenever you get blocked. "
        "blocked is null when you're not blocked, otherwise {on, why}: on is 'you' when you're "
        "waiting for the person, 'limit' for a usage or rate limit, 'ci', 'deploy', 'task' "
        "(another task) or 'other'. When a message from Matt via the jobs board reaches you, "
        "acknowledge it with ack: [its id]. Set ready_for_review: true once you believe the work "
        "is finished and its pull request is open: the board then offers Matt a fresh-eyes "
        "review of that PR. Any later report without it clears it."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "The goal, in one line."},
            "steps": {
                "type": "array",
                "maxItems": MAX_STEPS,
                "items": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}, "done": {"type": "boolean"}},
                    "required": ["text", "done"],
                },
            },
            "now": {"type": "string", "description": "What you are doing right now, in one line."},
            "blocked": {
                "anyOf": [
                    {"type": "null"},
                    {
                        "type": "object",
                        "properties": {
                            "on": {"type": "string", "enum": list(BLOCKED_ON)},
                            "why": {"type": "string"},
                        },
                        "required": ["on"],
                    },
                ],
            },
            "ready_for_review": {
                "type": "boolean",
                "description": "True when the work is finished and its PR is ready for a fresh-eyes review.",
            },
            "ack": {
                "type": "array",
                "maxItems": MAX_ACKS,
                "items": {"type": "string"},
                "description": "Ids of messages from Matt via the jobs board that you have read and "
                               "are acting on. Can be sent alone, without the other fields.",
            },
        },
    },
}


ADD_TODO = {
    "name": "add_todo",
    "description": (
        "Add a todo to a project's list (bix-infra/todos/<project>.md) for Matt to look at. "
        "It is written as not ready, with this session as its author; Matt marks it ready on "
        "the jobs board before anyone starts it. Use it for follow-ups and ideas outside the "
        "current task, instead of editing the todo files by hand. project is the todo file's "
        "name without .md (lowercase letters, digits, - and _), e.g. 'jobs' or 'infra'."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "text": {"type": "string", "description": "The todo: a short first line (its title), then any detail on later lines."},
            "why": {"type": "string", "description": "Why it matters (optional)."},
            "notes": {"type": "string", "description": "Constraints or context (optional)."},
        },
        "required": ["project", "text"],
    },
}
RESERVED_PROJECTS = {"all", "guide"}   # ALL.md is generated; GUIDE.md is the spec


class CardError(ValueError):
    """The arguments don't make a card. The message goes back to the model."""


def _text(v: Any, field: str) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        raise CardError(f"{field} must be a string")
    return v[:MAX_TEXT]


def validate(args: Any) -> Dict[str, Any]:
    if not isinstance(args, dict):
        raise CardError("arguments must be an object")
    steps: List[Dict[str, Any]] = []
    raw_steps = args.get("steps")
    if raw_steps is not None:
        if not isinstance(raw_steps, list):
            raise CardError("steps must be a list")
        if len(raw_steps) > MAX_STEPS:
            raise CardError(f"at most {MAX_STEPS} steps")
        for i, s in enumerate(raw_steps):
            if not (isinstance(s, dict) and isinstance(s.get("text"), str)
                    and isinstance(s.get("done"), bool)):
                raise CardError(f"steps[{i}] needs text (string) and done (boolean)")
            steps.append({"text": s["text"][:MAX_TEXT], "done": s["done"]})
    blocked = args.get("blocked")
    if blocked is not None:
        if not isinstance(blocked, dict) or blocked.get("on") not in BLOCKED_ON:
            raise CardError(f"blocked must be null or {{on, why}} with on one of {', '.join(BLOCKED_ON)}")
        blocked = {"on": blocked["on"], "why": _text(blocked.get("why"), "blocked.why")}
    ready = args.get("ready_for_review", False)
    if not isinstance(ready, bool):
        raise CardError("ready_for_review must be a boolean")
    return {
        "goal": _text(args.get("goal"), "goal"),
        "now": _text(args.get("now"), "now"),
        "steps": steps if raw_steps is not None else None,
        "blocked": blocked,
        "readyForReview": ready,
    }


def session_file(sessions_dir: Path, ppid: int) -> Dict[str, Any]:
    """The session file of the Claude Code process that started this server."""
    try:
        d = json.loads((sessions_dir / f"{ppid}.json").read_bytes())
    except (OSError, ValueError) as e:
        raise CardError(f"no session file for this server's parent process ({e.__class__.__name__})")
    if not isinstance(d, dict):
        raise CardError("the session file for this server's parent process isn't an object")
    sid = d.get("sessionId")
    if d.get("pid") != ppid or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
        raise CardError("the session file for this server's parent process doesn't match")
    return d


def session_for_parent(sessions_dir: Path, ppid: int) -> str:
    """The session id of the Claude Code process that started this server."""
    return session_file(sessions_dir, ppid)["sessionId"]


def author_for(session: Dict[str, Any], apps_root: Optional[Path]) -> str:
    """`agent:<project>/<session name>`: the project is the first directory under the apps
    root in the session's cwd, the name the session's name (its id's start if it has none)."""
    project = "other"
    cwd = session.get("cwd")
    if apps_root is not None and isinstance(cwd, str):
        try:
            parts = Path(cwd).relative_to(apps_root).parts
        except ValueError:
            parts = ()
        if parts:
            project = re.sub(r"[^A-Za-z0-9_.-]", "-", parts[0])[:64] or "other"
    raw = session.get("name")
    name = " ".join(raw.split())[:80] if isinstance(raw, str) else ""
    return f"agent:{project}/{name or session['sessionId'][:8]}"


def write_card(cards_dir: Path, sid: str, card: Dict[str, Any], now_ms: int) -> None:
    """Atomic and private, like the collector's own files."""
    path = cards_dir / f"{sid}.json"
    tmp = cards_dir / f".{sid}.{os.getpid()}.tmp"
    body = dict(card, sessionId=sid, updatedAt=now_ms)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(body, f, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


class Context:
    def __init__(self, sessions_dir: Path, cards_dir: Path, ppid: int,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 todos_dir: Optional[Path] = None, todos_repo: Optional[Path] = None,
                 apps_root: Optional[Path] = None, inbox_dir: Optional[Path] = None) -> None:
        self.inbox_dir = inbox_dir if inbox_dir is not None else INBOX.default_dir()
        self.sessions_dir = sessions_dir
        self.cards_dir = cards_dir
        self.ppid = ppid
        self.clock = clock
        self.todos_dir = todos_dir      # None: add_todo refuses (no broker config here)
        self.todos_repo = todos_repo    # None: written but not committed
        self.apps_root = apps_root      # where a session's project folder is found


def _text_result(text: str, error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def add_todo(args: Any, ctx: Context) -> Dict[str, Any]:
    if not isinstance(args, dict):
        raise CardError("arguments must be an object")
    project = args.get("project")
    if not isinstance(project, str) or not TODOS.PROJECT.fullmatch(project) or project in RESERVED_PROJECTS:
        raise CardError("project must be a todo file's name without .md: lowercase letters, digits, - and _ "
                        "(not all or guide)")
    if ctx.todos_dir is None or not ctx.todos_dir.is_dir():
        raise CardError("no todos directory is configured on this machine")
    by = author_for(session_file(ctx.sessions_dir, ctx.ppid), ctx.apps_root)
    path = ctx.todos_dir / f"{project}.md"
    if path.is_symlink():
        raise CardError(f"{project}.md is a symlink; refusing to write through it")
    with TODOS.locked(ctx.todos_dir):
        text = path.read_text() if path.exists() else TODOS.skeleton(project)
        try:
            updated, _ = TODOS.add_item(text, args.get("text"), by, args.get("why"), args.get("notes"))
        except TODOS.TodoError as e:
            raise CardError(str(e))
        TODOS.write_atomic(path, updated)
        if ctx.todos_repo is not None:
            try:
                TODOS.commit_file(ctx.todos_repo, path, f"todos: {project} + new item")
            except TODOS.CommitError as e:
                print(f"status_mcp: add_todo commit FAILED: {e}", file=sys.stderr, flush=True)
                return _text_result(f"Added to {project}.md, but not committed: {e}", error=True)
    return _text_result(f"Added to {project}.md as not ready; Matt marks it ready on the board.")


def call_tool(params: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    name = params.get("name")
    if name == ADD_TODO["name"]:
        return add_todo(params.get("arguments") or {}, ctx)
    if name != TOOL["name"]:
        raise CardError(f"unknown tool {name!r}")
    args = params.get("arguments") or {}
    card = validate(args)
    ids = _ack_ids(args.get("ack"))
    sid = session_for_parent(ctx.sessions_dir, ctx.ppid)
    said = []
    # An ack alone leaves the card as it was; any card field replaces it, as before.
    if ids is None or any(k in args for k in CARD_FIELDS):
        write_card(ctx.cards_dir, sid, card, ctx.clock())
        said.append("Status recorded.")
    if ids:
        try:
            done, unknown = INBOX.ack(ctx.inbox_dir, sid, ids, ctx.clock())
        except ValueError as e:   # a session id the inbox can't name (not a UUID)
            raise CardError(f"cannot acknowledge: {e}")
        if done:
            said.append(f"Acknowledged {len(done)} message(s).")
        if unknown:
            said.append("Not acknowledged, no such message for this session: " + ", ".join(unknown) + ".")
    return _text_result(" ".join(said) or "Nothing to record.")


def _ack_ids(v: Any) -> Optional[List[str]]:
    if v is None:
        return None
    if not isinstance(v, list) or not all(isinstance(i, str) for i in v):
        raise CardError("ack must be a list of message ids")
    if len(v) > MAX_ACKS:
        raise CardError(f"at most {MAX_ACKS} ids in ack")
    return [i[:64] for i in v]


def handle(msg: Dict[str, Any], ctx: Context) -> Optional[Dict[str, Any]]:
    """The JSON-RPC response for one message, or None for a notification."""
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None:
        return None  # notifications such as notifications/initialized
    if method == "initialize":
        result: Any = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                       "serverInfo": {"name": "jobs-status", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL, ADD_TODO]}
    elif method == "tools/call":
        try:
            result = call_tool(msg.get("params") or {}, ctx)
        except CardError as e:
            print(f"status_mcp: call refused: {e}", file=sys.stderr, flush=True)
            result = _text_result(str(e), error=True)
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def todo_settings() -> Tuple[Optional[Path], Optional[Path]]:
    """todosDir and todosRepo from the broker's config, as the broker and tick read them.
    A machine without them (the laptop) gets no add_todo writes."""
    default = Path(__file__).resolve().parent / "config" / "broker.json"
    path = Path(os.environ.get("JOBS_BROKER_CONFIG", str(default)))
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as e:
        print(f"status_mcp: broker config unreadable, add_todo is off: {e.__class__.__name__}",
              file=sys.stderr, flush=True)
        return None, None
    d, r = raw.get("todosDir"), raw.get("todosRepo")
    return (Path(os.path.expanduser(d)) if isinstance(d, str) and d else None,
            Path(os.path.expanduser(r)) if isinstance(r, str) and r else None)


def main(argv: Optional[List[str]] = None) -> int:
    home = Path(os.path.expanduser("~"))
    todos_dir, todos_repo = todo_settings()
    ctx = Context(
        sessions_dir=home / ".claude" / "sessions",
        cards_dir=Path(os.environ.get("JOBS_CARDS", str(home / "jobs" / "cards"))),
        ppid=os.getppid(),
        todos_dir=todos_dir, todos_repo=todos_repo,
        # The apps tree holds the todos checkout: ~/apps/bix-infra -> ~/apps.
        apps_root=todos_repo.parent if todos_repo is not None else None,
    )
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            print("status_mcp: not a JSON-RPC message", file=sys.stderr, flush=True)
            continue
        if not isinstance(msg, dict):
            continue
        try:
            resp = handle(msg, ctx)
        except OSError as e:
            print(f"status_mcp: write FAILED: {e.strerror}", file=sys.stderr, flush=True)
            resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                    "result": _text_result(f"Could not write: {e.strerror}", error=True)}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
