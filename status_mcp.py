#!/usr/bin/env python3
"""jobs status-card server: three MCP tools, report_status, add_todo and list_todos.

Claude Code starts this as a stdio MCP server, registered at user level. The
session it acts for is the one whose pid is this process's parent
(sessions/<pid>.json), so the tools take no session id.

- report_status: the card lands in cards/<sessionId>.json, which the collector merges
  into the task (DESIGN.md §3). Its `ack: [messageId]` marks redirects from Matt that
  hook.py delivered as acknowledged, in ~/jobs/inbox/<sessionId>.jsonl (DESIGN.md §9d);
  an ack alone leaves the card untouched. `ready_for_review: true` offers Matt a fresh-eyes
  review of the session's PR on the board (DESIGN.md §9e).
- add_todo: adds a not-ready todo (state 0) to todos.db, source `agent`, by
  `agent:<project>/<session name>`, then rewrites the export (DESIGN.md §12).
- list_todos: the open todos (or all, with include_done), optionally one project's: id,
  project, state, text and a shortened why. Notes stay out.
todosDb, todosExport and appsRoot come from config/broker.json (JOBS_BROKER_CONFIG);
without todosDb both todo tools refuse.

Every tool is gated by the switches on mcp.bix.computer (allowed = ceiling - toggles,
bix-infra/plans/capabilities/PLAN.md): bix-infra's stdlib-only capabilities module is
loaded by path, and its Gate is asked on every tools/call before anything happens;
tools/list leaves out what it refuses. Paths come from the config's optional
"capabilities" object (module, manifest, services, toggles; CAPABILITY_DEFAULTS). If the
module or the manifest can't be loaded, only ALLOWED_WITHOUT_GATE stays on: status cards
never stop because of the switch system (Matt, 2026-12-21).

Every call of one of these tools appends one line to the usage log (capabilities.usage_log),
for metrics.bix to count: the tool, how it went and how long it took, nothing else.

Stdlib only, Python 3.9 syntax, run with `python3 -I status_mcp.py`; it imports the
broker's stdlib-only todo module from its own checkout, as tick.py does. Messages are
newline-delimited JSON-RPC on stdin/stdout; diagnostics go to stderr.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python3 -I leaves the script dir out
from broker import todos_db as DB  # noqa: E402
import inbox as INBOX  # noqa: E402

log = logging.getLogger("status_mcp")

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
        "Add a todo to a project's list (the jobs todo database) for Matt to look at. "
        "It is written as not ready, with this session as its author; Matt marks it ready on "
        "the jobs board before anyone starts it. Use it for follow-ups and ideas outside the "
        "current task. project is the project's todo name (lowercase letters, digits, - and _), "
        "e.g. 'jobs' or 'infra'; list_todos shows the names in use."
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
LIST_TODOS = {
    "name": "list_todos",
    "description": (
        "List project todos from the jobs todo database: id, project, state (0 not ready, "
        "1 ready to start, 2 in progress, 3 done, 4 dismissed), text and why (shortened). "
        "Open todos (states 0-2) only, unless include_done is true. Read-only."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string", "description": "Only this project's todos (optional)."},
            "include_done": {"type": "boolean", "description": "Also list done and dismissed todos."},
        },
    },
}
MAX_LIST_WHY = 300

# --- The switches on mcp.bix.computer --------------------------------------------------

AGENT = "claude-code"
TOOL_IDS = {"report_status": "jobs.report_status", "add_todo": "jobs.add_todo",
            "list_todos": "jobs.list_todos"}            # tool name -> manifest id
TOOL_KINDS = {"jobs.report_status": "act", "jobs.add_todo": "act", "jobs.list_todos": "read"}
# On when the capabilities module or manifest can't be loaded at all (Matt's call).
ALLOWED_WITHOUT_GATE = frozenset({"jobs.report_status"})
CAPABILITY_DEFAULTS = {
    "module": "~/apps/bix-infra/mcp/capabilities.py",
    "manifest": "~/apps/bix-infra/capabilities.toml",
    "services": "~/apps/bix-infra/services.toml",
    "toggles": "~/mcp-data/toggles.json",
    "usage_log": "~/apps/bix-infra/logs/mcp-tools/bix-tools.log",   # shared with bix-tools
}


class Checker(Protocol):
    def check(self, tool_id: str) -> Tuple[bool, str]: ...


class ToolGate:
    """Which of this server's tools may run now. `checker` is the capabilities module's
    Gate, or None when it couldn't be loaded (`why`): then only ALLOWED_WITHOUT_GATE."""

    def __init__(self, checker: Optional[Checker], why: str = "",
                 manifest_failed: Optional[Callable[[str], str]] = None) -> None:
        self.checker = checker
        self.why = why
        # The reason the Gate gives when the manifest itself can't be read (the module's
        # decide() on no tools), so that case falls back like a missing module.
        self.manifest_failed = manifest_failed

    def _fallback(self, tool_id: str, why: str) -> Tuple[bool, str]:
        if tool_id in ALLOWED_WITHOUT_GATE:
            return True, f"allowed: kept on while the switches can't be loaded ({why})"
        return False, f"refused: the switches can't be loaded ({why})"

    def check(self, tool_id: str) -> Tuple[bool, str]:
        if self.checker is None:
            return self._fallback(tool_id, self.why)
        try:
            allowed, reason = self.checker.check(tool_id)
        except Exception as e:  # foreign code: a bug in it must not take the server down
            log.error("capabilities gate FAILED on %s: %s: %s", tool_id, e.__class__.__name__, e)
            return self._fallback(tool_id, f"the gate failed: {e.__class__.__name__}")
        if (not allowed and self.manifest_failed is not None
                and reason == self.manifest_failed(tool_id)):
            return self._fallback(tool_id, "the capabilities manifest is invalid")
        return allowed, reason


def _load_module(path: Path) -> ModuleType:
    """bix-infra's capabilities module, by explicit path (no sys.path into the apps tree)."""
    name = "bix_capabilities"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no module loader for {path.name}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod   # dataclasses look their module up while it executes
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        del sys.modules[name]
        raise
    for attr in ("Gate", "check_implemented", "decide"):
        if not hasattr(mod, attr):
            raise ImportError(f"{path.name} has no {attr}")
    return mod


def load_gate(paths: Dict[str, Path]) -> ToolGate:
    """The gate for this server's tools, after the startup check of TOOL_KINDS against the
    manifest. Every problem is an ERROR line on stderr; nothing here stops the server."""
    missing = [f"{k} {paths[k]}" for k in ("module", "manifest", "services") if not paths[k].is_file()]
    if missing:
        why = "missing: " + ", ".join(missing)
        log.error("capabilities FAILED, only %s stays on: %s", ", ".join(sorted(ALLOWED_WITHOUT_GATE)), why)
        return ToolGate(None, why)
    try:
        mod = _load_module(paths["module"])
        problems = mod.check_implemented(AGENT, TOOL_KINDS, paths["manifest"], paths["services"])
        checker = mod.Gate(AGENT, paths["manifest"], paths["services"], paths["toggles"])
    except Exception as e:  # foreign code, loaded by path: any failure means no gate
        why = f"module failed to load: {e.__class__.__name__}: {e}"
        log.error("capabilities FAILED, only %s stays on: %s", ", ".join(sorted(ALLOWED_WITHOUT_GATE)), why)
        return ToolGate(None, why)
    for p in problems:
        log.error("capabilities manifest check FAILED: %s", p)
    decide = mod.decide
    return ToolGate(checker, manifest_failed=lambda tid: decide(None, None, AGENT, tid)[1])


class CardError(ValueError):
    """A call that can't be done; the message goes back to the model. `result` is what the
    usage log says of it: CardError itself means the arguments were rejected."""
    result = "bad_input"


class SwitchedOff(CardError):
    result = "refused"


class Unavailable(CardError):
    result = "unavailable"


class CallFailed(CardError):
    result = "error"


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
        raise CallFailed(f"no session file for this server's parent process ({e.__class__.__name__})")
    if not isinstance(d, dict):
        raise CallFailed("the session file for this server's parent process isn't an object")
    sid = d.get("sessionId")
    if d.get("pid") != ppid or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
        raise CallFailed("the session file for this server's parent process doesn't match")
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
                 todos_db: Optional[Path] = None, todos_export: Optional[Path] = None,
                 apps_root: Optional[Path] = None, inbox_dir: Optional[Path] = None,
                 *, gate: ToolGate, usage_log: Path) -> None:
        self.gate = gate                  # the switches on mcp.bix.computer
        self.usage_log = usage_log        # no default: nothing writes the real log by accident
        self.usage_warned = False         # one warning per process when it can't be written
        self.inbox_dir = inbox_dir if inbox_dir is not None else INBOX.default_dir()
        self.sessions_dir = sessions_dir
        self.cards_dir = cards_dir
        self.ppid = ppid
        self.clock = clock
        self.todos_db = todos_db          # None: the todo tools refuse (no broker config here)
        self.todos_export = todos_export  # None: written, no export
        self.apps_root = apps_root      # where a session's project folder is found


def _text_result(text: str, error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _todos_db(ctx: Context) -> Path:
    if ctx.todos_db is None:
        raise Unavailable("todos are off on this machine: config/broker.json has no todosDb")
    return ctx.todos_db


def add_todo(args: Any, ctx: Context) -> Dict[str, Any]:
    if not isinstance(args, dict):
        raise CardError("arguments must be an object")
    project = args.get("project")
    if not isinstance(project, str) or not DB.PROJECT.fullmatch(project):
        raise CardError("project must be lowercase letters, digits, - and _ (1-64 of them)")
    db = _todos_db(ctx)
    by = author_for(session_file(ctx.sessions_dir, ctx.ppid), ctx.apps_root)
    conn = DB.connect(db)
    try:
        try:
            DB.add(conn, project, args.get("text"), by, args.get("why"), args.get("notes"),
                   source="agent")
        except DB.TodoError as e:
            raise CardError(str(e))
        if ctx.todos_export is not None:
            try:
                DB.export_json(conn, ctx.todos_export)
            except OSError as e:
                print(f"status_mcp: todos export FAILED: {e.strerror}", file=sys.stderr, flush=True)
                return _text_result(f"Added to {project}, but the export failed: {e.strerror}", error=True)
    finally:
        conn.close()
    return _text_result(f"Added to {project} as not ready; Matt marks it ready on the board.")


def list_todos(args: Any, ctx: Context) -> Dict[str, Any]:
    if not isinstance(args, dict):
        raise CardError("arguments must be an object")
    project = args.get("project")
    if project is not None and (not isinstance(project, str) or not DB.PROJECT.fullmatch(project)):
        raise CardError("project must be lowercase letters, digits, - and _ (1-64 of them)")
    include_done = args.get("include_done", False)
    if not isinstance(include_done, bool):
        raise CardError("include_done must be a boolean")
    conn = DB.connect(_todos_db(ctx))
    try:
        todos = DB.list_todos(conn, project, open_only=not include_done)
    finally:
        conn.close()
    out = [{"id": t.id, "project": t.project, "state": t.state, "text": t.text,
            "why": t.why if len(t.why) <= MAX_LIST_WHY else t.why[:MAX_LIST_WHY] + "…"}
           for t in todos]
    return _text_result(json.dumps(out, ensure_ascii=False))


def log_usage(ctx: Context, tool_id: str, result: str, ms: int) -> None:
    """One line per call for metrics.bix. Never arguments, output or session ids."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ctx.clock() // 1000))
    level = "INFO" if result in ("ok", "bad_input") else "WARNING"   # as bix-tools does
    line = f"{stamp} {level} jobs-status tool call agent={AGENT} tool={tool_id} result={result} ms={ms}\n"
    try:
        with open(ctx.usage_log, "a", encoding="utf-8") as f:   # opened per line: rotation works
            f.write(line)
    except OSError as e:
        # Deliberate best-effort: counting a call must never fail it. Said once per process.
        if not ctx.usage_warned:
            ctx.usage_warned = True
            log.warning("usage log not written, calls aren't being counted: %s", e.strerror)


def call_tool(params: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    name = params.get("name")
    tool_id = TOOL_IDS.get(name) if isinstance(name, str) else None
    if tool_id is None:
        raise CardError(f"unknown tool {name!r}")   # not one of ours: no usage line
    start = time.monotonic()
    result = "error"   # what stands if something unexpected is raised
    try:
        out = _run_tool(name, tool_id, params, ctx)
        result = "error" if out["isError"] else "ok"
        return out
    except CardError as e:
        result = e.result
        raise
    except (OSError, sqlite3.Error):
        if (tool_id != "jobs.report_status" and ctx.todos_db is not None
                and not os.path.exists(ctx.todos_db)):
            result = "unavailable"   # no todo database, and it couldn't be made
        raise
    finally:
        log_usage(ctx, tool_id, result, int((time.monotonic() - start) * 1000))


def _run_tool(name: str, tool_id: str, params: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    allowed, reason = ctx.gate.check(tool_id)   # at call time, before anything else
    if not allowed:
        raise SwitchedOff(f"{name} is switched off on mcp.bix.computer ({reason}).")
    if name == ADD_TODO["name"]:
        return add_todo(params.get("arguments") or {}, ctx)
    if name == LIST_TODOS["name"]:
        return list_todos(params.get("arguments") or {}, ctx)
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
            raise CallFailed(f"cannot acknowledge: {e}")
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
        # A courtesy to the model: the real check is on the call.
        result = {"tools": [t for t in (TOOL, ADD_TODO, LIST_TODOS)
                            if ctx.gate.check(TOOL_IDS[t["name"]])[0]]}
    elif method == "tools/call":
        try:
            result = call_tool(msg.get("params") or {}, ctx)
        except CardError as e:
            print(f"status_mcp: call refused: {e}", file=sys.stderr, flush=True)
            result = _text_result(str(e), error=True)
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _broker_config() -> Any:
    """config/broker.json (JOBS_BROKER_CONFIG) parsed, or None if it's missing or unreadable."""
    default = Path(__file__).resolve().parent / "config" / "broker.json"
    path = Path(os.environ.get("JOBS_BROKER_CONFIG", str(default)))
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.error("broker config unreadable, the todo tools are off and the switches use "
                  "their default paths: %s", e.__class__.__name__)
        return None


def capability_paths(raw: Any) -> Dict[str, Path]:
    """The config's optional "capabilities" object over CAPABILITY_DEFAULTS."""
    cfg = raw.get("capabilities") if isinstance(raw, dict) else None
    if cfg is not None and not isinstance(cfg, dict):
        log.error("broker config: capabilities is not an object, using the default paths")
        cfg = None
    out: Dict[str, Path] = {}
    for k, default in CAPABILITY_DEFAULTS.items():
        v = cfg.get(k) if cfg is not None else None
        if v is not None and not (isinstance(v, str) and v):
            log.error("broker config: capabilities.%s is not a path, using the default", k)
            v = None
        out[k] = Path(os.path.expanduser(v or default))
    return out


def todo_settings(raw: Any) -> Dict[str, Optional[Path]]:
    """todosDb, todosExport and appsRoot from the broker's config, as the broker and tick
    read them. Without todosDb there are no todo tools."""
    keys = {"db": "todosDb", "export": "todosExport", "apps": "appsRoot"}
    out: Dict[str, Optional[Path]] = {}
    for k, key in keys.items():
        v = raw.get(key) if isinstance(raw, dict) else None
        out[k] = Path(os.path.expanduser(v)) if isinstance(v, str) and v else None
    return out


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(name)s: %(levelname)s %(message)s")
    home = Path(os.path.expanduser("~"))
    raw = _broker_config()
    todo = todo_settings(raw)
    paths = capability_paths(raw)
    gate = load_gate(paths)
    ctx = Context(
        sessions_dir=home / ".claude" / "sessions",
        cards_dir=Path(os.environ.get("JOBS_CARDS", str(home / "jobs" / "cards"))),
        ppid=os.getppid(),
        todos_db=todo["db"], todos_export=todo["export"],
        apps_root=todo["apps"],   # where a session's project folder is found, for By
        gate=gate, usage_log=paths["usage_log"],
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
        except (OSError, sqlite3.Error) as e:
            why = e.strerror if isinstance(e, OSError) else f"database error ({e.__class__.__name__})"
            print(f"status_mcp: write FAILED: {why}", file=sys.stderr, flush=True)
            resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                    "result": _text_result(f"Could not write: {why}", error=True)}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
