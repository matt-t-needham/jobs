"""jobs server: serves the snapshot, pushes changes over SSE, and serves the UI.

It never reads ~/.claude. In the split shape (bix) it follows the snapshot file
the host collector writes; in the single-process shape it runs the collector in
a thread. See DESIGN.md §3–4.
"""
import asyncio
import json
import logging
import os
import re
import socket
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

import auth
import collector
import config
from broker import reviews as REVIEWS
from broker import summarize

log = logging.getLogger("jobs")
STATIC = Path(__file__).parent / "static"
SNAPSHOT_KEYS = ("version", "machine", "site", "generatedAt", "claudeVersions", "projects", "tasks", "warnings")
KEEPALIVE_SECONDS = 15
# What the web joins onto each task and onto the view (DESIGN.md §9b).
TASK_JOIN_KEYS = ("summary", "prs", "inbox", "reviews")
VIEW_JOIN_KEYS = ("cards", "prsError", "queue", "inboxError", "reviewsError")
BROKER_CACHE_S = 60      # how long the broker's PR and todo lists are reused
INBOX_CACHE_S = 3        # redirect states move on a session's tool calls, so look often
REVIEWS_CACHE_S = 5      # a review's state changes when its process ends
SUMMARY_RELOAD_S = 2     # how often the summaries directory is looked at again
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SESSION_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
INBOX_MAX_SESSIONS = 300   # the broker's own cap (broker.INBOX_MAX_SESSIONS)
REVIEWS_MAX_KEYS = 300     # the broker's own cap (broker.REVIEWS_MAX_KEYS)

CSP = "; ".join([
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' https://bix.computer",
    "img-src https://bix.computer",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
])


def setup_logging() -> None:
    logging.Formatter.converter = time.gmtime
    fmt = logging.Formatter("%(asctime)s %(levelname)s jobs %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if config.LOG_DIR is not None:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(config.LOG_DIR / "app.log", maxBytes=10_000_000, backupCount=3)
        fh.setFormatter(fmt)
        root.addHandler(fh)


class Store:
    """The latest snapshot, shared between the source thread and requests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snap: Optional[Dict[str, Any]] = None

    def set(self, snap: Dict[str, Any]) -> None:
        with self._lock:
            self._snap = snap

    def get(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._snap


def valid_snapshot(snap: Any) -> bool:
    return (isinstance(snap, dict) and isinstance(snap.get("tasks"), list)
            and isinstance(snap.get("generatedAt"), int) and snap.get("version") == collector.SNAPSHOT_VERSION)


def view(snap: Optional[Dict[str, Any]], now: float) -> Dict[str, Any]:
    """What the API returns: the snapshot cut down to known keys (defence in
    depth: the collector already copies by name), plus a staleness warning."""
    if snap is None:
        return {"version": collector.SNAPSHOT_VERSION, "machine": None, "site": None, "generatedAt": None,
                "claudeVersions": [], "projects": [], "tasks": [],
                "warnings": ["Waiting for the collector's first snapshot."]}
    out = {k: snap.get(k) for k in SNAPSHOT_KEYS}
    out["tasks"] = [{k: t.get(k) for k in collector.TASK_KEYS}
                    for t in snap.get("tasks", []) if isinstance(t, dict)]
    warnings = [w for w in (snap.get("warnings") or []) if isinstance(w, str)]
    age = now - snap["generatedAt"] / 1000
    if age > config.STALE_SECONDS:
        warnings.insert(0, f"The collector hasn't reported for {int(age // 60)} min, so tiles may be out of date.")
    out["warnings"] = warnings
    return out


def follow_file(store: Store, path: Path, interval: float = 1.0,
                stop: Optional[Callable[[], bool]] = None) -> None:
    """Reload the snapshot whenever the collector replaces it."""
    last_key = None
    problem: Optional[str] = None
    while not (stop and stop()):
        try:
            st = path.stat()
            key = (st.st_ino, st.st_mtime_ns, st.st_size)
            if key != last_key:
                snap = json.loads(path.read_bytes())
                if not valid_snapshot(snap):
                    raise ValueError("not a jobs snapshot (version or fields)")
                store.set(snap)
                last_key = key
            if problem:
                log.info("snapshot readable again")
                problem = None
        except (OSError, ValueError) as e:
            msg = f"snapshot read FAILED: {e}"
            if msg != problem:
                log.error("%s", msg)
                problem = msg
        time.sleep(interval)


def run_collector(store: Store, cfg_path: Path) -> None:
    try:
        cfg = collector.load_config(cfg_path)
    except collector.ConfigError as e:
        log.critical("collector config FAILED: %s", e)
        return
    collector.run_forever(cfg, store.set)


async def event_stream(body: Callable[[], str], disconnected: Callable[[], Awaitable[bool]],
                       sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> AsyncIterator[str]:
    """SSE frames: the full view whenever it changes, a comment as keepalive."""
    last, last_sent = None, time.monotonic()
    while not await disconnected():
        current = body()
        if current != last:
            yield f"data: {current}\n\n"
            last, last_sent = current, time.monotonic()
        elif time.monotonic() - last_sent >= KEEPALIVE_SECONDS:
            yield ": keepalive\n\n"
            last_sent = time.monotonic()
        await sleep(1)


# ---------------------------------------------------------------- joins
# The snapshot carries no transcript text and nothing from the network. The web adds the
# Haiku summaries (files from broker/summarize.py) and the PRs (the broker's `prs` action).


class SummaryFiles:
    """The summaries directory, looked at again at most every SUMMARY_RELOAD_S, and each
    file re-read only when it changed. Session summaries by id, project roll-ups by key."""

    def __init__(self, path: Optional[Path], missing_ok: bool = False) -> None:
        self.path = path
        self.missing_ok = missing_ok   # a directory summarize.py hasn't made yet is empty
        self._lock = threading.Lock()
        self._files: Dict[str, Tuple[int, int, Optional[Dict[str, Any]]]] = {}
        self._loaded = float("-inf")
        self._problem: Optional[str] = None

    def load(self) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        if self.path is None:
            return {}, {}
        with self._lock:
            if time.monotonic() - self._loaded >= SUMMARY_RELOAD_S:
                self._reload()
                self._loaded = time.monotonic()
            sessions: Dict[str, Dict[str, Any]] = {}
            projects: Dict[str, Dict[str, Any]] = {}
            for name, (_, _, rec) in self._files.items():
                if rec is None:
                    continue
                if name.startswith(summarize.PROJECT_PREFIX):
                    projects[name[len(summarize.PROJECT_PREFIX):-5]] = rec
                else:
                    sessions[name[:-5]] = rec
            return sessions, projects

    def _reload(self) -> None:
        assert self.path is not None
        problem: Optional[str] = None
        try:
            names = [n for n in os.listdir(self.path) if n.endswith(".json") and not n.startswith(".")]
        except FileNotFoundError as e:
            names = []
            if not self.missing_ok:
                problem = f"summaries directory unreadable: {e.strerror}"
        except OSError as e:
            names, problem = [], f"summaries directory unreadable: {e.strerror}"
        kept: Dict[str, Tuple[int, int, Optional[Dict[str, Any]]]] = {}
        for n in names:
            try:
                st = (self.path / n).stat()
            except OSError:
                continue  # replaced between the listing and the stat; next reload
            hit = self._files.get(n)
            if hit and hit[:2] == (st.st_mtime_ns, st.st_size):
                kept[n] = hit
                continue
            try:
                raw = json.loads((self.path / n).read_bytes())
            except (OSError, ValueError) as e:
                problem, raw = f"a summary file is unreadable: {e.__class__.__name__}", None
            kept[n] = (st.st_mtime_ns, st.st_size, raw if isinstance(raw, dict) else None)
        self._files = kept
        if problem != self._problem:
            if problem:
                log.error("summaries read FAILED: %s", problem)
            self._problem = problem


def _ms(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def summary_view(rec: Optional[Dict[str, Any]], current: Optional[str]) -> Dict[str, Any]:
    """What a card shows. `current` is the hash of what the summary should be of (the
    task's contextHash, or rollup_hash of a project's good session summaries). Only a good
    summary of exactly that is "current"; a good one of anything else is "out-of-date"; a
    failure is "failed", and the last good summary comes only as `earlier`, never as `text`."""
    out: Dict[str, Any] = {"state": "none", "text": None, "at": None, "error": None, "earlier": None}
    if rec is None:
        return out
    out["at"] = _ms(rec.get("at"))
    if rec.get("ok") is not True or not isinstance(rec.get("summary"), str):
        out["state"] = "failed"
        out["error"] = str(rec.get("error") or "the summary is unreadable")[:200]
        lg = rec.get("lastGood")
        if isinstance(lg, dict) and isinstance(lg.get("summary"), str):
            out["earlier"] = {"text": lg["summary"][:summarize.SUMMARY_CHARS], "at": _ms(lg.get("at"))}
        return out
    out["text"] = rec["summary"][:summarize.SUMMARY_CHARS]
    out["state"] = "current" if current is not None and rec.get("sourceHash") == current else "out-of-date"
    return out


class BrokerList:
    """One of the broker's lists (`prs` → repos, `todos` → projects), reused for
    BROKER_CACHE_S. The broker checks the Access JWT on every action, so a refresh carries
    the token of the request that triggered it. `loaded` is False until the first answer,
    so nothing is shown as empty before the broker was asked."""

    def __init__(self, socket_path: str, action: str, key: str) -> None:
        self.socket_path, self.action, self.key = socket_path, action, key
        self.items: List[Dict[str, Any]] = []
        self.error: Optional[str] = None
        self.loaded = False
        self._at = float("-inf")
        self._busy = False

    def expire(self) -> None:
        """Ask again on the next request (after a write that changed the list)."""
        self._at = float("-inf")

    async def ensure(self, token: str) -> None:
        if not self.socket_path or self._busy or time.monotonic() - self._at < BROKER_CACHE_S:
            return
        self._busy = True
        try:
            resp = await asyncio.to_thread(broker_call, self.socket_path, {"action": self.action, "token": token})
        finally:
            self._busy = False
        self._at = time.monotonic()
        self.loaded = True
        items = resp.get(self.key)
        if resp.get("ok") and isinstance(items, list):
            self.items, self.error = [r for r in items if isinstance(r, dict)], None
        else:
            # No list at all: say why, rather than showing an empty list as if there were none.
            self.items, self.error = [], str(resp.get("error") or f"the broker sent no {self.action} list")[:200]


class BrokerLookup:
    """Per-item records the web asks the broker for itself, for what's on the board: the
    redirect inboxes (`inbox`, by session id) and the fresh-eyes reviews (`reviews`, by PR
    key). Reused for `cache_s` and asked again at once after a write (`expire`). A failed
    ask keeps the last answer on show, with `error` saying it may be stale."""

    def __init__(self, socket_path: str, action: str, ask: str, reply: str, id_field: str,
                 cache_s: float, limit: int) -> None:
        self.socket_path, self.action, self.ask, self.reply = socket_path, action, ask, reply
        self.id_field, self.cache_s, self.limit = id_field, cache_s, limit
        self.by_id: Dict[str, Dict[str, Any]] = {}
        self.error: Optional[str] = None
        self._at = float("-inf")
        self._busy = False

    def expire(self) -> None:
        self._at = float("-inf")

    async def ensure(self, token: str, ids: List[str]) -> None:
        if not self.socket_path or self._busy or time.monotonic() - self._at < self.cache_s:
            return
        if not ids:
            self.by_id, self.error = {}, None
            return
        self._busy = True
        try:
            resp = await asyncio.to_thread(broker_call, self.socket_path, {
                "action": self.action, "token": token, self.ask: ids[:self.limit]})
        finally:
            self._busy = False
        self._at = time.monotonic()
        rows = resp.get(self.reply)
        if resp.get("ok") and isinstance(rows, list):
            self.by_id = {r[self.id_field]: r for r in rows
                          if isinstance(r, dict) and isinstance(r.get(self.id_field), str)}
            self.error = None
        else:
            # Never an empty answer passed off as one where there's nothing to show.
            self.error = str(resp.get("error") or f"the broker sent no {self.action} list")[:200]


def inboxes_lookup(socket_path: str) -> BrokerLookup:
    return BrokerLookup(socket_path, "inbox", "sessionIds", "sessions", "sessionId", INBOX_CACHE_S, INBOX_MAX_SESSIONS)


def reviews_lookup(socket_path: str) -> BrokerLookup:
    return BrokerLookup(socket_path, "reviews", "prKeys", "reviews", "key", REVIEWS_CACHE_S, REVIEWS_MAX_KEYS)


def inbox_view(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rec:
        return None
    msgs = []
    for m in rec.get("messages") or []:
        if isinstance(m, dict) and isinstance(m.get("id"), str) and isinstance(m.get("text"), str):
            msgs.append({k: m.get(k) for k in ("id", "at", "text", "state", "deliveredAt", "via", "ackedAt")})
    return {"messages": msgs, "error": rec.get("error") if isinstance(rec.get("error"), str) else None}


def pr_keys(task: Dict[str, Any]) -> List[str]:
    """`owner/repo#n` of each of the session's PRs, as its card shows them."""
    items = (task.get("prs") or {}).get("items") or []
    return [k for k in (REVIEWS.key_of(p["url"]) for p in items if isinstance(p.get("url"), str)) if k]


def _by_folder(prs: "BrokerList") -> Dict[str, Dict[str, Any]]:
    return {r["folder"]: r for r in prs.items if isinstance(r.get("folder"), str)}


def _by_key(prs: "BrokerList") -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """Every listed PR by its lower-cased `owner/repo#n`, with its repo."""
    out: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for r in prs.items:
        repo = r.get("repo")
        for p in r.get("prs") if isinstance(r.get("prs"), list) else []:
            if isinstance(repo, str) and isinstance(p, dict) and isinstance(p.get("number"), int):
                out[f"{repo}#{p['number']}".lower()] = (repo, p)
    return out


def board_pr_keys(tasks: List[Dict[str, Any]], prs: "BrokerList") -> List[str]:
    """The PRs on the board: each session's, as its card shows them."""
    by_folder, by_key = _by_folder(prs), _by_key(prs)
    keys: List[str] = []
    for t in tasks:
        entry = by_folder.get(t["repo"]) if isinstance(t.get("repo"), str) else None
        keys.extend(pr_keys({"prs": session_prs(t, entry, by_key)}))
    return list(dict.fromkeys(keys))


def reviews_view(task: Dict[str, Any], records: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The fresh-eyes review block of a session card (DESIGN.md §9e): one entry per PR of
    the session that has a review or offers one. `action` is what the card offers for that
    PR: "run" only when the session said it's ready for review, the PR is open and has no
    review; "retry" in the same case when its review failed (a failed run produced no
    review). A running or done review offers nothing: once per PR. A PR whose state isn't
    known (not in the broker's list) offers nothing either."""
    out = []
    for p in (task.get("prs") or {}).get("items") or []:
        key = REVIEWS.key_of(p["url"]) if isinstance(p.get("url"), str) else None
        if key is None:
            continue
        rec = records.get(key)
        action = None
        if task.get("readyForReview") is True and p.get("state") == "OPEN":
            if rec is None:
                action = "run"
            elif rec.get("state") == REVIEWS.FAILED:
                action = "retry"
        if rec is None and action is None:
            continue
        entry: Dict[str, Any] = {"key": key, "pr": p.get("number"), "url": p["url"], "action": action,
                                 "state": None, "startedAt": None, "finishedAt": None, "findings": None,
                                 "error": None}
        if rec is not None:
            entry.update(state=rec.get("state") if rec.get("state") in REVIEWS.STATES else None,
                         startedAt=_ms(rec.get("startedAt")), finishedAt=_ms(rec.get("finishedAt")),
                         findings=rec.get("findings") if isinstance(rec.get("findings"), str) else None,
                         error=str(rec["error"])[:300] if rec.get("error") else None)
        out.append(entry)
    return out


def _repo_url(entry: Optional[Dict[str, Any]]) -> Optional[str]:
    repo = entry.get("repo") if entry else None
    return f"https://github.com/{repo}" if isinstance(repo, str) and REPO_RE.fullmatch(repo) else None


def _pr(pr: Dict[str, Any], repo: Any) -> Dict[str, Any]:
    url = pr.get("url")
    return {"number": pr.get("number") if isinstance(pr.get("number"), int) else None,
            "title": str(pr.get("title") or "")[:200],
            "url": url if isinstance(url, str) and url.startswith("https://github.com/") else None,
            "state": pr.get("state") if pr.get("state") in ("OPEN", "MERGED", "CLOSED") else None,
            "draft": pr.get("draft") is True, "branch": str(pr.get("branch") or "")[:120],
            "updatedAt": _ms(pr.get("updatedAt")),
            "repo": repo if isinstance(repo, str) and REPO_RE.fullmatch(repo) else None}


def session_prs(task: Dict[str, Any], entry: Optional[Dict[str, Any]],
                by_key: Dict[str, Tuple[str, Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """The session's repo and its PRs (DESIGN.md §9b): those of its folder's repo whose head
    branch is the session's branch, then those it or its subagents opened (`prUrls`, newest
    first), in any repo. Open and merged alike: a merged PR keeps its card. A PR the
    broker's list doesn't have (a repo that isn't configured, or one merged long ago) is
    still shown, as a link whose state isn't known. None when the folder has no repo and
    the session opened no PR."""
    items: List[Dict[str, Any]] = []
    seen = set()
    branch = task.get("branch")
    if entry is not None and branch:
        for p in entry.get("prs") if isinstance(entry.get("prs"), list) else []:
            if isinstance(p, dict) and p.get("branch") == branch:
                items.append(_pr(p, entry.get("repo")))
    for it in items:
        key = REVIEWS.key_of(it["url"]) if it["url"] else None
        if key:
            seen.add(key.lower())
    urls = task.get("prUrls") if isinstance(task.get("prUrls"), list) else []
    for url in reversed(urls):
        key = REVIEWS.key_of(url) if isinstance(url, str) else None
        if key is None or key.lower() in seen:
            continue
        seen.add(key.lower())
        hit = by_key.get(key.lower())
        if hit is not None:
            items.append(_pr(hit[1], hit[0]))
        else:
            repo, number = key.rsplit("#", 1)
            items.append(_pr({"number": int(number), "url": url}, repo))
    if entry is None and not items:
        return None
    return {"repo": entry.get("repo") if entry else None, "url": _repo_url(entry),
            "error": str(entry["error"])[:200] if entry and entry.get("error") else None, "items": items}


def queue_view(tasks: List[Dict[str, Any]], sorts: Dict[str, Dict[str, Any]],
               todos: Optional[BrokerList]) -> Dict[str, Any]:
    """The "Needs you" queue (DESIGN.md §9c): every task blocked on Matt, in the group
    summarize.py sorted it into, every todo ai.Bix thinks is done (waiting for Matt to agree),
    and every not-ready todo. A task with no sort of its
    current needs text, or a failed one, is still listed: in "question", marked
    `unsorted` or `failed`, never dropped."""
    blocked = []
    for t in tasks:
        if not summarize.waits_on_you(t):
            continue
        needs = summarize.needs_text(t)
        rec = sorts.get(t.get("id"))
        group, sort, error = "question", "unsorted", None
        if rec is not None and rec.get("sourceHash") == summarize.needs_hash(needs):
            if rec.get("ok") is True and rec.get("group") in summarize.GROUPS:
                group, sort = rec["group"], "sorted"
            else:
                sort, error = "failed", str(rec.get("error") or "the sort is unreadable")[:200]
        blocked.append({"id": t.get("id"), "name": t.get("name"), "needs": needs,
                        "since": t.get("lastActivityAt"), "group": group, "sort": sort, "error": error})
    blocked.sort(key=lambda b: b["since"] or 0)   # oldest wait first
    out: Dict[str, Any] = {"blocked": blocked, "todos": None, "suggestions": None, "todosError": None}
    if todos is not None and todos.loaded:
        if todos.error:
            out["todosError"] = todos.error
        else:
            items, suggested, errors = [], [], []
            for p in todos.items:
                name = p.get("name")
                if p.get("error"):
                    errors.append(f"{name}: {str(p['error'])[:200]}")
                for it in p.get("items") or []:
                    if not isinstance(it, dict):
                        continue
                    if it.get("state") == 0:
                        items.append({"project": name, "id": it.get("id"), "text": it.get("text"),
                                      "author": it.get("author")})
                    sug = it.get("suggestion")
                    if isinstance(sug, dict):
                        suggested.append({"project": name, "id": it.get("id"), "text": it.get("text"),
                                          "suggestionId": sug.get("id"), "actor": sug.get("actor"),
                                          "at": sug.get("at")})
            out["todos"] = items
            out["suggestions"] = suggested
            out["todosError"] = "; ".join(errors) or None
    return out


def joined(base: Dict[str, Any], sessions: Dict[str, Dict[str, Any]],
           projects: Dict[str, Dict[str, Any]], prs: BrokerList,
           sorts: Optional[Dict[str, Dict[str, Any]]] = None,
           todos: Optional[BrokerList] = None, inboxes: Optional[BrokerLookup] = None,
           reviews: Optional[BrokerLookup] = None) -> Dict[str, Any]:
    """The view plus each task's summary, PRs, redirects and review, one card per project,
    and the queue."""
    by_folder, by_key = _by_folder(prs), _by_key(prs)
    tasks = []
    cards: Dict[str, Dict[str, Any]] = {}
    for t in base["tasks"]:
        entry = by_folder.get(t["repo"]) if isinstance(t.get("repo"), str) else None
        t = dict(t, summary=summary_view(sessions.get(t.get("id")), t.get("contextHash")),
                 prs=session_prs(t, entry, by_key),
                 inbox=inbox_view(inboxes.by_id.get(t.get("id"))) if inboxes else None)
        t["reviews"] = reviews_view(t, reviews.by_id if reviews else {})
        tasks.append(t)
        key = summarize.project_key(t)
        if key is None:
            continue
        if key not in cards:
            ok_list = entry is not None and not entry.get("error") and isinstance(entry.get("prs"), list)
            cards[key] = {
                "key": key, "projectId": t.get("projectId"), "name": t.get("repo") or t.get("projectId"),
                "repo": entry.get("repo") if entry else None, "repoUrl": _repo_url(entry),
                "openPrs": sum(1 for p in entry["prs"] if isinstance(p, dict) and p.get("state") == "OPEN")
                if ok_list else None,
                "prsError": str(entry["error"])[:200] if entry and entry.get("error") else None,
                "sessions": [], "summary": None}
        cards[key]["sessions"].append(t["id"])
    for key, card in cards.items():
        good = {sid: sessions[sid] for sid in card["sessions"]
                if sid in sessions and sessions[sid].get("ok") is True}
        card["summary"] = summary_view(projects.get(key), summarize.rollup_hash(good) if good else None)
    return dict(base, tasks=tasks, cards=list(cards.values()), prsError=prs.error,
                queue=queue_view(tasks, sorts or {}, todos),
                inboxError=inboxes.error if inboxes else None,
                reviewsError=reviews.error if reviews else None)


# What the page may ask the broker, and the request fields that go through. A new
# broker action is added here and in the broker's own dispatch table.
# `inbox` and `reviews` aren't here: the web asks for them itself, for what's on the board.
BROKER_ACTIONS = ("todos", "todo_set", "todo_add", "todo_edit", "todo_start", "todo_suggestion_done",
                  "todo_suggestion_keep", "prs", "redirect", "review")
BROKER_FIELDS = ("project", "todoId", "expected", "to", "expectedUpdatedAt", "suggestionId", "text", "why",
                 "notes", "sessionId", "pr")


def broker_call(socket_path: str, req: Dict[str, Any]) -> Dict[str, Any]:
    """One request to the broker's socket. A missing or failed broker is a 503 the page can show."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(30)
            s.connect(socket_path)
            s.sendall((json.dumps(req) + "\n").encode())
            line = s.makefile("rb").readline()
    except OSError as e:
        log.error("broker call FAILED: %s", e.strerror or e.__class__.__name__)
        return {"ok": False, "status": 503, "error": "the broker isn't reachable"}
    try:
        resp = json.loads(line)
    except ValueError:
        log.error("broker reply FAILED: not JSON")
        return {"ok": False, "status": 502, "error": "the broker sent an unreadable reply"}
    return resp if isinstance(resp, dict) else {"ok": False, "status": 502, "error": "the broker sent an unexpected reply"}


def create_app(store: Store) -> FastAPI:
    app = FastAPI(title="jobs", docs_url=None, redoc_url=None, openapi_url=None)
    if config.LOCAL_ONLY:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    summaries = SummaryFiles(config.SUMMARIES_DIR)
    sort_files = SummaryFiles(config.SUMMARIES_DIR / summarize.SORTS_DIR if config.SUMMARIES_DIR else None,
                              missing_ok=True)
    prs = BrokerList(config.BROKER_SOCKET, "prs", "repos")
    todos = BrokerList(config.BROKER_SOCKET, "todos", "projects")
    inboxes = inboxes_lookup(config.BROKER_SOCKET)
    reviews = reviews_lookup(config.BROKER_SOCKET)

    def current() -> Dict[str, Any]:
        sessions, projects = summaries.load()
        sorts, _ = sort_files.load()
        return joined(view(store.get(), time.time()), sessions, projects, prs, sorts, todos, inboxes, reviews)

    async def refresh(visitor: str) -> None:
        await prs.ensure(visitor)
        await todos.ensure(visitor)
        # The broker refuses a list with anything but session UUIDs in it.
        ids = [t["id"] for t in view(store.get(), time.time())["tasks"]
               if isinstance(t.get("id"), str) and SESSION_UUID.fullmatch(t["id"])]
        await inboxes.ensure(visitor, ids)
        await reviews.ensure(visitor, board_pr_keys(view(store.get(), time.time())["tasks"], prs))

    def token(request: Request) -> str:
        return request.headers.get("cf-access-jwt-assertion", "")

    @app.get("/healthz")
    def healthz():
        snap = store.get()
        if snap is None:
            return JSONResponse({"ok": False, "reason": "no snapshot yet"}, status_code=503)
        age = time.time() - snap["generatedAt"] / 1000
        if age > config.STALE_SECONDS:
            return JSONResponse({"ok": False, "reason": f"snapshot {int(age)} s old"}, status_code=503)
        return {"ok": True}

    gated = [Depends(auth.require_access)]

    @app.get("/", dependencies=gated)
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/static/app.js", dependencies=gated)
    def app_js():
        return FileResponse(STATIC / "app.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/static/app.css", dependencies=gated)
    def app_css():
        return FileResponse(STATIC / "app.css", media_type="text/css", headers={"Cache-Control": "no-cache"})

    @app.get("/api/state", dependencies=gated)
    async def state(request: Request):
        await refresh(token(request))
        return JSONResponse(current(), headers={"Cache-Control": "no-store"})

    @app.post("/api/broker/{action}", dependencies=gated)
    async def broker(action: str, request: Request):
        """Forwards one action to the broker. The broker checks the Access JWT
        itself, so this passes the visitor's token along and nothing else from
        the headers. Only BROKER_FIELDS go through."""
        if not config.BROKER_SOCKET or action not in BROKER_ACTIONS:
            raise HTTPException(status_code=404, detail="not found")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="not JSON")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="not an object")
        req = {k: body[k] for k in BROKER_FIELDS if k in body}
        req["action"] = action
        req["token"] = token(request)
        resp = await asyncio.to_thread(broker_call, config.BROKER_SOCKET, req)
        if action.startswith("todo_"):
            todos.expire()   # the queue's not-ready todos follow a write at once
        if action == "redirect":
            inboxes.expire()   # the card shows the new message as queued on the next push
        if action == "review":
            reviews.expire()   # and a started review as running
        status = resp.pop("status", 200) if not resp.get("ok") else 200
        return JSONResponse(resp, status_code=status, headers={"Cache-Control": "no-store"})

    @app.get("/api/events", dependencies=gated)
    async def events(request: Request):
        visitor = token(request)

        def body() -> str:
            return json.dumps(current(), separators=(",", ":"))

        async def disconnected() -> bool:
            # Once a second: also when the PR and todo lists are refreshed, if due.
            await refresh(visitor)
            return await request.is_disconnected()
        return StreamingResponse(
            event_stream(body, disconnected), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return app


def main_app() -> FastAPI:
    setup_logging()
    store = Store()
    if config.SNAPSHOT:
        target, args, mode = follow_file, (store, Path(config.SNAPSHOT)), f"following {config.SNAPSHOT}"
    elif config.COLLECTOR_CONFIG:
        target, args, mode = run_collector, (store, Path(config.COLLECTOR_CONFIG)), "running the collector"
    else:
        raise SystemExit("set JOBS_SNAPSHOT (split) or JOBS_CONFIG (single process)")
    if config.LOCAL_ONLY:
        log.info("local-only: no Access check; serve on 127.0.0.1 only")
    elif not config.ACCESS_AUD:
        log.warning("ACCESS_AUD unset: every request is refused until it is set")
    threading.Thread(target=target, args=args, daemon=True, name="source").start()
    log.info("jobs server started, %s", mode)
    return create_app(store)
