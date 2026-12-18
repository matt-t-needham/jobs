#!/usr/bin/env python3
"""The project tick (workbench plan §12, DESIGN.md §12).

Cron runs this every ten minutes from 22:00 to 04:50, as matt. It acts once per
five-hour usage window: at the first run after the window begins, when that window began
after 22:00 local time. It remembers when the last window it saw resets (tick.json) and
does nothing, not even the usage call, until that time has passed. Then, in order:

  1. Checks the subscription usage (`claude -p /usage`). It starts nothing if the week is at
     or above WEEK_LIMIT_PCT, or the current 5-hour session is at or above SESSION_LIMIT_PCT
     (it must be below 80%), or the usage can't be read.
  2. Closes out in-progress todos whose PR has merged (2 -> 3).
  3. Starts a project agent on the oldest ready-to-start todo of up to PROJECTS_PER_TICK
     projects (1 -> 2). A project with an item already in progress is skipped. At most
     MAX_RUNNING agents started by the tick or by Start now are running at once; agents
     started by hand don't count.

The board's Start now (the broker's todo_start) uses the same rules and the same code:
`usage_block(read_usage())`, then `start_ready`.

Every run, before any of that, ingests ai.Bix's todo inbox (todos_inbox.py).

An agent is `claude -p` (Opus) in its own git worktree, on branch todo-<id>. It implements
the todo, opens a draft PR and stops. It never merges. The tick's agents run in a sandbox
with no way to the TV, speakers or remotes (`sandbox`): nobody is awake to notice. Todos live in todos.db (todos_db.py);
each state change is written there and the JSON export rewritten.

    python3 -I broker/tick.py --config config/broker.json

Stdlib, plus the broker's todo modules. Output is one line per action, for the cron log.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from broker import todos_db as DB  # noqa: E402
from broker import todos_inbox as TODO_INBOX  # noqa: E402

PROJECTS_PER_TICK = 3
MAX_RUNNING = 3            # agents started by the tick or Start now that are still running (not manual ones)
SESSION_LIMIT_PCT = 80     # the 5-hour "Current session": start only while it is below this
WEEK_LIMIT_PCT = 75        # "Current week (all models)": refuse above this
SESSION_WINDOW = timedelta(hours=5)
NIGHT_START_HOUR = 22      # windows must begin at or after this local hour
LOCAL_TZ: tzinfo = ZoneInfo("America/Los_Angeles")  # the timezone the CLI reports reset times in
USAGE_LINE = re.compile(r"^(Current session|Current week \(all models\)):\s*(\d+)% used(.*)$", re.MULTILINE)
RESETS = re.compile(r"resets (.+?) \(")
# What an agent may do without a person watching. Everything else is refused in -p mode.
ALLOWED_TOOLS = ",".join([
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(git:*)", "Bash(gh pr create:*)", "Bash(gh pr view:*)",
    "Bash(python3:*)", "Bash(python3 -m pytest:*)", "Bash(docker build:*)",
])
BWRAP = "/usr/bin/bwrap"
# Hidden from the tick's agents: the sockets and keys that reach the screen, the sound
# server, Steam, the desktop session, the Shield (adb) and the deploy and game-launch APIs.
HIDDEN = ["/run/user", "/run/dbus", "/tmp/.X11-unix", "~/.steam", "~/.android", "~/.config/bix"]
HIDDEN_FILES = ["~/.Xauthority"]
HANDS_OFF = (
    "Nobody is watching, and people are asleep. Don't do anything that could be seen or "
    "heard in the house: no turning on or controlling the TV, receiver, Shield, speakers, "
    "lights or e-paper screen, no playing media, no launching games, no sound. Don't call "
    "the running services that do those things, and don't use docker for anything except "
    "`docker build`. Write the code and test it with fakes. If the todo can't be done "
    "without real hardware, do the part you can and say in the pull request what still "
    "needs testing by hand.\n")


@dataclass
class Usage:
    session: int                     # percent of the current 5-hour window used
    week: int                        # percent of the week used
    session_resets: Optional[str]    # the CLI's reset time for the window, as printed, or None


def unstartable(project: str, project_dirs: Dict[str, str]) -> Optional[str]:
    """Why no agent can work in this project, or None."""
    folder = project_dirs.get(project)
    if not folder:
        return "no local folder configured (projectDirs)"
    if not (Path(os.path.expanduser(folder)) / ".git").exists():
        return "its folder is missing or isn't a git repo"
    return None


def pick(todos: List[DB.Todo], project_dirs: Dict[str, str]) -> List[DB.Todo]:
    """The oldest ready-to-start todo of each project that has none in progress, projects in
    name order, at most PROJECTS_PER_TICK of them. A project no agent can work in is
    reported and takes no place."""
    projects: Dict[str, List[DB.Todo]] = {}
    for t in todos:
        projects.setdefault(t.project, []).append(t)
    chosen: List[DB.Todo] = []
    for name in sorted(projects):
        if any(i.state == 2 for i in projects[name]):
            continue
        ready = [i for i in projects[name] if i.state == 1]
        if ready:
            why = unstartable(name, project_dirs)
            if why:
                print(f"SKIPPED {name}: {why}")
                continue
            chosen.append(ready[0])
        if len(chosen) == PROJECTS_PER_TICK:
            break
    return chosen


def parse_usage(text: str) -> Usage:
    """The usage from `claude -p /usage`. Raises if the session or week figure is missing."""
    found: Dict[str, Tuple[int, str]] = {}
    for label, pct, rest in USAGE_LINE.findall(text):
        resets = RESETS.search(rest)
        found[label] = (int(pct), resets.group(1) if resets else None)
    if "Current session" not in found or "Current week (all models)" not in found:
        raise RuntimeError("the usage output has no session and week figures")
    session_pct, session_resets = found["Current session"]
    return Usage(session=session_pct, week=found["Current week (all models)"][0],
                 session_resets=session_resets)


def parse_reset(text: str, now: datetime) -> datetime:
    """'Nov 19, 11:19am' in the CLI's timezone, as an aware datetime near `now`."""
    try:
        parsed = datetime.strptime(text.strip(), "%b %d, %I:%M%p")
    except ValueError:
        raise RuntimeError(f"cannot read the reset time {text!r}")
    dt = parsed.replace(year=now.year, tzinfo=LOCAL_TZ)
    if dt < now - timedelta(days=180):   # a December reset read in January
        dt = dt.replace(year=now.year + 1)
    elif dt > now + timedelta(days=180):
        dt = dt.replace(year=now.year - 1)
    return dt


def window_start(usage: Usage, now: datetime) -> datetime:
    """When the current 5-hour window began. With no window running, it begins now."""
    if usage.session_resets is None:
        return now
    return parse_reset(usage.session_resets, now) - SESSION_WINDOW


def due(start: datetime, now: datetime, last_handled: Optional[int]) -> bool:
    """True for the first run of a window that began after NIGHT_START_HOUR, while it has begun
    and not been handled yet."""
    night = now.replace(hour=NIGHT_START_HOUR, minute=0, second=0, microsecond=0)
    if night > now:
        night -= timedelta(days=1)
    return start >= night and start <= now and int(start.timestamp()) != last_handled


def reset_passed(resets: Any, now: datetime) -> bool:
    """True when the cached end of the last window seen has passed, or there's none. A value
    further ahead than one window can't be a window's end, so it doesn't count."""
    if not isinstance(resets, int) or isinstance(resets, bool):
        return True
    ts = now.timestamp()
    return not (ts < resets <= ts + SESSION_WINDOW.total_seconds())


def usage_block(usage: Usage) -> Optional[str]:
    """Why no agent may start, or None when both figures are under their limits."""
    if usage.week > WEEK_LIMIT_PCT:
        return f"the week is at {usage.week}% (limit {WEEK_LIMIT_PCT}%)"
    if usage.session >= SESSION_LIMIT_PCT:
        return f"the current session is at {usage.session}% (it must be below {SESSION_LIMIT_PCT}%)"
    return None


def read_usage(claude_bin: str) -> Usage:
    """The subscription's usage, from the CLI. Any failure is an error, so nothing starts."""
    try:
        out = subprocess.run([claude_bin, "-p", "/usage", "--output-format", "text"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"claude /usage could not run: {e.__class__.__name__}")
    if out.returncode != 0:
        raise RuntimeError("claude /usage failed")
    return parse_usage(out.stdout)


def pid_running(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state not in ("Z", "X")


def live_agents(agents: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {k: v for k, v in agents.items() if pid_running(int(v["pid"]))}


def run(cmd: List[str], cwd: Path) -> str:
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        first = (out.stderr.strip().splitlines() or [f"{cmd[0]} failed"])[0]
        raise RuntimeError(f"{' '.join(cmd[:3])} failed: {first[:200]}")
    return out.stdout


def default_branch(folder: Path) -> str:
    # Only a fresh `git clone` sets origin/HEAD, and nothing updates it: ask the remote.
    run(["git", "remote", "set-head", "origin", "--auto"], folder)
    ref = run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], folder).strip()
    return ref.split("/", 1)[1] if "/" in ref else ref


def sandbox() -> List[str]:
    """The command prefix that keeps an agent away from the physical world: a bare /dev (no
    sound card, IR blaster, input or display devices) and HIDDEN out of sight. It also
    disables sudo. The network (with X's abstract socket) and docker stay, because the
    agent needs its API, GitHub and `docker build`; HANDS_OFF covers those. Raises if it can't run, so nothing starts."""
    # bwrap would create a missing mount point on the real disk, so only hide what exists.
    cmd = [BWRAP, "--bind", "/", "/", "--dev", "/dev"]
    for path in map(os.path.expanduser, HIDDEN):
        if os.path.isdir(path):
            cmd += ["--tmpfs", path]
    for path in map(os.path.expanduser, HIDDEN_FILES):
        if os.path.exists(path):
            cmd += ["--ro-bind", "/dev/null", path]
    cmd.append("--")
    run(cmd + ["true"], Path("/"))
    return cmd


def prompt_for(project: str, item: DB.Todo, branch: str, unattended: bool) -> str:
    return (
        f"You are the project agent for {project}. Work this todo, and only this one:\n\n"
        f"{textwrap.indent(item.text, '    ')}\n\n"
        "1. Read this project's CLAUDE.md and follow it.\n"
        f"2. Work in this worktree, on the branch {branch}. Keep the change to the todo.\n"
        "3. Run the project's tests and make sure they pass.\n"
        "4. Commit with a short message, push the branch, and open a DRAFT pull request with "
        "`gh pr create --draft`. Never merge it, and never mark it ready.\n"
        "5. Stop when the draft is open, and print its URL.\n"
        + (f"\n{HANDS_OFF}" if unattended else "")
    )


def start_agent(project: str, item: DB.Todo, folder: Path, state_dir: Path,
                claude_bin: str, unattended: bool) -> Dict[str, Any]:
    prefix = sandbox() if unattended else []
    branch = f"todo-{item.id}"
    worktree = folder / ".claude" / "worktrees" / branch
    run(["git", "fetch", "-q", "origin"], folder)
    base = f"origin/{default_branch(folder)}"
    run(["git", "worktree", "add", str(worktree), "-b", branch, base], folder)
    log_dir = state_dir / "agents"
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = open(log_dir / f"{branch}.log", "ab")
    proc = subprocess.Popen(
        [*prefix, claude_bin, "-p", prompt_for(project, item, branch, unattended), "--model", "opus",
         "--permission-mode", "acceptEdits", "--allowedTools", ALLOWED_TOOLS],
        cwd=worktree, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True)
    return {"project": project, "todo": item.text.split("\n", 1)[0], "branch": branch, "pid": proc.pid,
            "started": int(time.time()), "worktree": str(worktree)}


class StartRefused(Exception):
    """Start now's or the tick's rules say no. Nothing was changed; the message says why."""


def _agents(state_dir: Path) -> Dict[str, Dict[str, Any]]:
    path = state_dir / "agents.json"
    return live_agents(json.loads(path.read_text())) if path.exists() else {}


def running_agents(state_dir: Path) -> int:
    return len(_agents(state_dir))


@contextmanager
def _agents_locked(state_dir: Path) -> Iterator[None]:
    """One starter at a time, across the broker's threads and the tick: an flock on a file in
    the state directory, held over the cap check, the start and the agents.json write."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state_dir / "agents.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def start_ready(project: str, item_id: str, *, db: Path, export: Optional[Path], by: str,
                state_dir: Path, claude_bin: str, project_dirs: Dict[str, str],
                unattended: bool) -> Dict[str, Any]:
    """Start the project agent on one ready-to-start item (1 -> 2): the one code path for the
    tick and for Start now. The usage check is the caller's (it runs once per tick).
    `unattended` (the tick) adds the sandbox; Start now is Matt, awake, choosing the item.

    Under the agents lock, refuses (StartRefused, nothing changed) when MAX_RUNNING agents
    are running or the project has no local folder. Then claims the item in one database
    transaction (todos_db.start: refused if the project already has an item in progress or
    the item isn't ready), starts the agent, and records it in agents.json. If the agent
    can't start, the claim is undone (2 -> 1) and RuntimeError/OSError is raised. Returns the
    agent's entry. The export is rewritten after the move; a failed export raises OSError
    after the agent is running, so the caller can say so."""
    folder_raw = project_dirs.get(project)
    folder = Path(os.path.expanduser(folder_raw)) if folder_raw else None
    with _agents_locked(state_dir):
        agents = _agents(state_dir)
        if len(agents) >= MAX_RUNNING:
            raise StartRefused(f"{len(agents)} agents are already running (the limit is {MAX_RUNNING})")
        if folder is None or not folder.is_dir():
            raise StartRefused(f"{project} has no local folder configured (projectDirs)")
        conn = DB.connect(db)
        try:
            try:
                item = DB.start(conn, item_id, project, by)
            except DB.TodoError as e:
                raise StartRefused(str(e))
            try:
                entry = start_agent(project, item, folder, state_dir, claude_bin, unattended)
            except BaseException:
                DB.set_state(conn, item.id, 2, 1, by)   # the claim is undone: nothing started
                raise
            agents[entry["branch"]] = entry
            (state_dir / "agents.json").write_text(json.dumps(agents))
            if export is not None:
                DB.export_json(conn, export)
        finally:
            conn.close()
    return entry


def close_merged(conn: sqlite3.Connection, repos: Dict[str, str], cwd: Path) -> List[str]:
    """2 -> 3 for each in-progress todo whose todo-<id> PR has merged."""
    done = []
    for it in [t for t in DB.list_todos(conn) if t.state == 2]:
        repo = repos.get(it.project)
        if not repo:
            continue
        branch = f"todo-{it.id}"
        try:
            merged = json.loads(run(["gh", "pr", "list", "--repo", repo, "--head", branch,
                                     "--state", "merged", "--json", "number"], cwd) or "[]")
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            print(f"FAILED {it.project}: cannot check PR for {branch}: {e}")
            continue
        if merged:
            try:
                DB.set_state(conn, it.id, 2, 3, "tick")
            except DB.TodoError as e:
                print(f"FAILED {it.project}: {branch} merged, but closing its todo failed: {e}")
                continue
            done.append(f"{it.project}: {branch} (PR merged)")
    return done


def ingest_inbox(conn: sqlite3.Connection, inbox: Optional[Path], db: Path) -> bool:
    """ai.Bix's suggestions into the database; True when todos were added. A failure is
    printed and the tick goes on: the inbox is retried on the next run."""
    if inbox is None:
        return False
    try:
        result = TODO_INBOX.ingest(conn, inbox, db)
    except OSError as e:
        print(f"FAILED: cannot read the todo inbox: {e.__class__.__name__}")
        return False
    if result.added or result.suggested or result.rejected:
        print(f"INBOX: {result.added} added, {result.suggested} suggested done, "
              f"{len(result.rejected)} rejected")
    return result.added > 0


def _path(raw: Dict[str, Any], key: str) -> Optional[Path]:
    v = raw.get(key)
    return Path(os.path.expanduser(v)) if isinstance(v, str) and v else None


def main(argv: Optional[List[str]] = None,
         usage: Optional[Callable[[], Usage]] = None,
         now: Optional[datetime] = None) -> int:
    ap = argparse.ArgumentParser(description="project tick")
    ap.add_argument("--config", required=True, type=Path)
    args = ap.parse_args(argv)
    raw = json.loads(args.config.read_text())
    logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                        format="%(levelname)s tick %(message)s")
    db = _path(raw, "todosDb")
    if db is None:
        print("FAILED: no todosDb in the config, so todos are off")
        return 1
    inbox, export = _path(raw, "todosInbox"), _path(raw, "todosExport")
    state_dir = Path(os.path.expanduser(raw.get("stateDir", "~/jobs/broker")))
    claude_bin = os.path.expanduser(raw.get("claudeBin", "~/.local/bin/claude"))
    usage_of = usage or (lambda: read_usage(claude_bin))
    now = now or datetime.now(LOCAL_TZ)
    repos: Dict[str, str] = raw.get("repos", {})
    dirs: Dict[str, str] = raw.get("projectDirs", {})

    conn = DB.connect(db)
    try:
        return _tick(conn, db, inbox, export, state_dir, claude_bin, usage_of, now, repos, dirs)
    finally:
        conn.close()


def _tick(conn: sqlite3.Connection, db: Path, inbox: Optional[Path], export: Optional[Path],
          state_dir: Path, claude_bin: str, usage_of: Callable[[], Usage], now: datetime,
          repos: Dict[str, str], dirs: Dict[str, str]) -> int:
    if ingest_inbox(conn, inbox, db) and export is not None:
        DB.export_json(conn, export)

    # Once per window: the window must have begun after NIGHT_START_HOUR, and not been handled.
    tick_file = state_dir / "tick.json"
    tick_state = json.loads(tick_file.read_text()) if tick_file.exists() else {}
    if not reset_passed(tick_state.get("resets"), now):
        return 0  # the last window seen hasn't ended: no usage call, nothing to do
    try:
        usage_now = usage_of()
        start = window_start(usage_now, now)
    except RuntimeError as e:
        print(f"FAILED: cannot read the usage, so nothing is started: {e}")
        return 1
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # With no window running, the one this run handles (or the agents it starts) begins now.
    tick_state["resets"] = int((start + SESSION_WINDOW).timestamp())
    is_due = due(start, now, tick_state.get("window"))
    if is_due:
        tick_state["window"] = int(start.timestamp())
    tick_file.write_text(json.dumps(tick_state))
    if not is_due:
        return 0  # not this window; quiet, because cron runs this every ten minutes
    print(f"WINDOW {start.isoformat()}: session {usage_now.session}%, week {usage_now.week}%")

    why = usage_block(usage_now)
    if why:
        print(f"NOT STARTING: {why}")
        return 0

    closed = close_merged(conn, repos, state_dir)
    for line in closed:
        print(f"CLOSED {line}")
    if closed and export is not None:
        DB.export_json(conn, export)

    running = running_agents(state_dir)
    room = MAX_RUNNING - running
    if room <= 0:
        print(f"AT THE CAP: {running} agents running; nothing started")
        return 0

    failures = 0
    for item in pick(DB.list_todos(conn), dirs)[:room]:
        name = item.project
        try:
            entry = start_ready(name, item.id, db=db, export=export, by="tick", state_dir=state_dir,
                                claude_bin=claude_bin, project_dirs=dirs, unattended=True)
        except StartRefused as e:
            print(f"FAILED {name}: not started: {e}")
            failures += 1
            continue
        except (RuntimeError, OSError, DB.TodoError) as e:
            print(f"FAILED {name}: could not start an agent, or export after it: {e}")
            failures += 1
            continue
        print(f"STARTED {name}: todo-{item.id} (branch {entry['branch']}, pid {entry['pid']})")
    return 1 if failures else 0

if __name__ == "__main__":
    sys.exit(main())
