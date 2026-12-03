#!/usr/bin/env python3
"""jobs broker: Jobs' one path for writing to the host (DESIGN.md §9a).

Runs on the host as matt, because what it changes (the todo files and their
commits, the redirect inboxes, and new sessions) is matt's. Its only door is one
unix socket: no TCP listener. Every action carries the visitor's Access JWT,
which the broker verifies itself (signature, audience, expiry), so it doesn't
trust the container. Every action is audited, without its text.

Adding an action: a handler `_name(req)` here, its name in `Broker.ACTIONS`, and
its name and request fields in web.py's BROKER_ACTIONS / BROKER_FIELDS.

Run: python3 -I broker/broker.py --config <path>    (see jobs/CLAUDE.md).
Stdlib plus PyJWT, which the host already has.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socketserver
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # collector.py: iso_ms()
import collector  # noqa: E402
from broker import todos as TODOS  # noqa: E402  (the package is importable from the repo root inserted above)
from broker import tick as TICK  # noqa: E402
from broker import reviews as REVIEWS  # noqa: E402
import inbox as INBOX  # noqa: E402

log = logging.getLogger("broker")

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MAX_REQUEST = 64 * 1024
PR_CACHE_S = 60             # how long a repo's PR list is reused
PR_MERGED_DAYS = 14         # merged PRs older than this leave the board
INBOX_MAX_SESSIONS = 300    # sessions one `inbox` call may ask about
REVIEWS_MAX_KEYS = 300      # PRs one `reviews` call may ask about


class BrokerError(Exception):
    """A refusal the web can show. `status` is an HTTP-style code for the proxy."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Settings:
    socket_path: Path
    state_dir: Path
    aud: str
    team: str
    todos_dir: Optional[Path] = None   # bix-infra/todos: one <project>.md per project
    repos: Dict[str, str] = field(default_factory=dict)  # project name -> GitHub owner/repo
    todos_repo: Optional[Path] = None  # the checkout that holds todosDir; changes are committed here
    project_dirs: Dict[str, str] = field(default_factory=dict)  # project name -> local folder
    claude_bin: str = "claude"         # for Start now: the usage check and the agent
    # Redirects: one <sessionId>.jsonl each. hook.py finds it as its spool's sibling, so the
    # two agree only while this stays ~/jobs/inbox beside ~/jobs/spool.
    inbox_dir: Path = field(default_factory=INBOX.default_dir)
    # Fresh-eyes reviews (DESIGN.md §9e): the status cards that offer them, the transcripts
    # that say where a session works, and the review records.
    cards_dir: Path = field(default_factory=lambda: Path(os.path.expanduser("~/jobs/cards")))
    projects_dir: Path = field(default_factory=lambda: Path(os.path.expanduser("~/.claude/projects")))
    reviews_dir: Path = field(default_factory=REVIEWS.default_dir)
    # The collector's snapshot: which PRs each session opened (`prUrls`).
    snapshot_file: Optional[Path] = None


class Broker:
    ACTIONS = ("todos", "todo_set", "todo_add", "todo_edit", "todo_start", "prs", "redirect", "inbox",
               "review", "reviews")

    def __init__(self, cfg: Settings, verify: Callable[[str], bool],
                 usage: Optional[Callable[[], "TICK.Usage"]] = None) -> None:
        cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cfg = cfg
        self.verify = verify
        # Start now's usage check: the tick's own (`claude -p /usage`), unless a test passes one.
        self.usage = usage or (lambda: TICK.read_usage(cfg.claude_bin))
        self.pr_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        # What a review runs, and where; the launch check swaps in cheap stand-ins.
        self.review_command: Callable[[str], List[str]] = lambda url: REVIEWS.command(cfg.claude_bin, url)
        self.review_checkout: Callable[[Path, str, Path, int], Path] = REVIEWS.checkout

    def dispatch(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """One request: check the Access token, run the action, audit the outcome.
        A `sessionId`, when given, must be a UUID; handlers can rely on that."""
        action = req.get("action")
        token = req.get("token")
        if not isinstance(token, str) or not token or not self.verify(token):
            self.audit("refused", None, None, False, "no valid Access token")
            return {"ok": False, "status": 403, "error": "forbidden"}
        if action not in self.ACTIONS:
            return {"ok": False, "status": 400, "error": "unknown action"}
        sid = req.get("sessionId")
        if sid is not None and (not isinstance(sid, str) or not UUID.fullmatch(sid)):
            return {"ok": False, "status": 400, "error": "bad session id"}
        client = req.get("clientId") if isinstance(req.get("clientId"), str) else ""
        handler: Callable[[Dict[str, Any]], Dict[str, Any]] = getattr(self, "_" + action)
        try:
            result = handler(req)
        except BrokerError as e:
            self.audit(action, sid, client, False, str(e))
            return {"ok": False, "status": e.status, "error": str(e)}
        self.audit(action, sid, client, True, "")
        return dict(result, ok=True)

    # Projects, todos and pull requests (DESIGN.md §12) -------------------------

    def _todo_files(self) -> Dict[str, Path]:
        if self.cfg.todos_dir is None:
            raise BrokerError("no todos directory is configured (todosDir)", 503)
        return {p.stem: p for p in TODOS.project_files(self.cfg.todos_dir)}

    def _todos(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        projects = []
        for name, path in sorted(self._todo_files().items()):
            try:
                items = TODOS.read_project(path)
            except OSError as e:
                # Surface it: the page shows the error for this project, not an empty list.
                projects.append({"name": name, "items": [], "error": f"cannot read the todo file: {e.strerror}"})
                continue
            projects.append({"name": name, "error": None, "items": [
                {"id": i.id, "state": i.state, "text": i.text, "more": i.more, "section": i.section,
                 "author": i.author, "why": i.why, "notes": i.notes} for i in items]})
        return {"projects": projects}

    def _project_path(self, req: Dict[str, Any]) -> Tuple[str, Path]:
        project = req.get("project")
        if not isinstance(project, str):
            raise BrokerError("project is needed", 400)
        files = self._todo_files()
        if project not in files:
            raise BrokerError("no such project", 404)
        return project, files[project]

    def _write(self, project: str, path: Path, change: Callable[[str], str], message: str) -> None:
        """Read, change and replace one todo file under the todos lock, then commit it.
        A TodoError (stale view, bad field) is a 409 and leaves the file alone."""
        assert self.cfg.todos_dir is not None  # _todo_files refused already
        with TODOS.locked(self.cfg.todos_dir):
            try:
                updated = change(path.read_text())
            except TODOS.TodoError as e:
                raise BrokerError(str(e), 409)
            TODOS.write_atomic(path, updated)
            if self.cfg.todos_repo is not None:
                try:
                    TODOS.commit_file(self.cfg.todos_repo, path, message)
                except TODOS.CommitError as e:
                    # The file is changed on disk; say so, so nobody assumes it was committed.
                    raise BrokerError(f"saved, but not committed: {e}", 500)

    @staticmethod
    def _state(req: Dict[str, Any], key: str) -> int:
        v = req.get(key)
        if not isinstance(v, int) or isinstance(v, bool):
            raise BrokerError(f"{key} must be an integer state", 400)
        return v

    def _todo_set(self, req: Dict[str, Any]) -> Dict[str, Any]:
        project, path = self._project_path(req)
        item_id = req.get("todoId")
        if not isinstance(item_id, str):
            raise BrokerError("todoId is needed", 400)
        expected, to = self._state(req, "expected"), self._state(req, "to")
        self._write(project, path, lambda text: TODOS.set_state(text, item_id, expected, to),
                    f"todos: {project} -> {TODOS.STATES.get(to, to)}")
        return {"project": project, "todoId": item_id, "state": to}

    def _todo_add(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """A new item from the board: not ready (0), By Matt."""
        project, path = self._project_path(req)
        new: Dict[str, str] = {}

        def change(text: str) -> str:
            out, new["id"] = TODOS.add_item(text, req.get("text"), TODOS.MATT,
                                            why=req.get("why"), notes=req.get("notes"))
            return out
        self._write(project, path, change, f"todos: {project} + new item")
        return {"project": project, "todoId": new["id"], "state": 0}

    def _todo_edit(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """New text, Why and Notes for one item. The caller names the id, text and state it
        saw; the id is a hash of the text, so the reply carries the new one."""
        project, path = self._project_path(req)
        item_id, old_text = req.get("todoId"), req.get("expectedText")
        if not (isinstance(item_id, str) and isinstance(old_text, str)):
            raise BrokerError("todoId and expectedText are needed", 400)
        expected = self._state(req, "expected")
        new: Dict[str, str] = {}

        def change(text: str) -> str:
            out, new["id"] = TODOS.edit_item(text, item_id, old_text, expected, req.get("text"),
                                             req.get("why"), req.get("notes"))
            return out
        self._write(project, path, change, f"todos: {project} edit")
        return {"project": project, "todoId": new["id"], "state": expected}

    def _usage_gate(self, what: str) -> None:
        """The tick's usage limits, for anything the board starts (Start now, a review)."""
        try:
            why = TICK.usage_block(self.usage())
        except RuntimeError as e:
            raise BrokerError(f"{what}: the usage can't be read ({e})", 503)
        if why:
            raise BrokerError(f"{what}: {why}", 409)

    def _todo_start(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Start now: the project agent on one ready item, at once, under the tick's rules
        (usage limits, MAX_RUNNING, one item in progress per project) and its code path."""
        project, _path = self._project_path(req)
        item_id = req.get("todoId")
        if not isinstance(item_id, str):
            raise BrokerError("todoId is needed", 400)
        self._usage_gate("not started")
        assert self.cfg.todos_dir is not None
        try:
            entry, commit_error = TICK.start_ready(
                project, item_id, todos_dir=self.cfg.todos_dir, todos_repo=self.cfg.todos_repo,
                state_dir=self.cfg.state_dir, claude_bin=self.cfg.claude_bin,
                project_dirs=self.cfg.project_dirs)
        except TICK.StartRefused as e:
            raise BrokerError(f"not started: {e}", 409)
        except (RuntimeError, OSError) as e:
            raise BrokerError(f"the agent could not start: {e}", 500)
        if commit_error:
            raise BrokerError(f"started, but the todo change wasn't committed: {commit_error}", 500)
        return {"project": project, "todoId": item_id, "state": 2, "branch": entry["branch"]}

    # Redirects (DESIGN.md §9d) ---------------------------------------------------

    def _redirect(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Queue Matt's message for one session. hook.py hands it over on the session's next
        tool call or stop; nothing here wakes an idle session."""
        sid = req.get("sessionId")
        if not isinstance(sid, str):   # dispatch already refused a non-UUID
            raise BrokerError("sessionId is needed", 400)
        text = req.get("text")
        if not isinstance(text, str):
            raise BrokerError("text is needed", 400)
        try:
            rec = INBOX.add_message(self.cfg.inbox_dir, sid, text)
        except ValueError as e:
            raise BrokerError(str(e), 400)
        except OSError as e:
            raise BrokerError(f"the message could not be queued: {e.strerror}", 500)
        return {"sessionId": sid, "messageId": rec["id"], "at": rec["at"], "state": INBOX.QUEUED}

    def _inbox(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Each named session's messages, with state. The text goes back only to the
        authenticated page that sent it. Sessions without an inbox are left out."""
        sids = req.get("sessionIds")
        if not isinstance(sids, list) or not all(isinstance(s, str) and UUID.fullmatch(s) for s in sids):
            raise BrokerError("sessionIds must be a list of session ids", 400)
        if len(sids) > INBOX_MAX_SESSIONS:
            raise BrokerError(f"at most {INBOX_MAX_SESSIONS} sessions", 400)
        sessions = []
        for sid in dict.fromkeys(sids):
            try:
                msgs, bad = INBOX.messages(self.cfg.inbox_dir, sid)
            except OSError as e:
                sessions.append({"sessionId": sid, "messages": [], "error": f"cannot read its inbox: {e.strerror}"})
                continue
            if msgs or bad:
                sessions.append({"sessionId": sid, "messages": msgs,
                                 "error": f"{bad} unreadable line(s) in its inbox" if bad else None})
        return {"sessions": sessions}

    # Fresh-eyes reviews (DESIGN.md §9e) ----------------------------------------

    def _review(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Start a fresh-eyes review of one of the session's open PRs (`pr`: owner/repo#n).
        The click is Matt's go-ahead, but nothing the page says is trusted: the card's flag,
        that the PR is the session's, that it's open, once per PR and the usage limits are
        all checked here. The review runs in a checkout of its own (DESIGN.md §9e)."""
        sid = req.get("sessionId")
        if not isinstance(sid, str):   # dispatch already refused a non-UUID
            raise BrokerError("sessionId is needed", 400)
        m = REVIEWS.PR_KEY.fullmatch(req.get("pr") or "") if isinstance(req.get("pr"), str) else None
        if m is None:
            raise BrokerError("pr must be owner/repo#number", 400)
        owner, repo, number = m.group(1), m.group(2), int(m.group(3))
        key = f"{owner}/{repo}#{number}"
        try:
            card = json.loads((self.cfg.cards_dir / f"{sid}.json").read_bytes())
        except FileNotFoundError:
            card = None
        except (OSError, ValueError) as e:
            raise BrokerError(f"the session's status card is unreadable ({e.__class__.__name__})", 500)
        if not (isinstance(card, dict) and card.get("readyForReview") is True):
            raise BrokerError("not started: the session hasn't said its work is ready for review", 409)
        self._check_sessions_pr(sid, key)
        url = self._open_pr_url(owner, repo, number)
        local = self._local_dir(owner, repo)
        self._check_not_reviewed(key)
        self._usage_gate("not started")
        now = int(time.time() * 1000)
        try:
            src = self.review_checkout(self.cfg.reviews_dir, key, local, now)
        except REVIEWS.ReviewError as e:
            raise BrokerError(f"not started: the PR's checkout failed: {e}", 502)
        try:
            with REVIEWS.locked(self.cfg.reviews_dir):
                # Again under the lock: another click may have started one during the checkout.
                self._check_not_reviewed(key, locked=True)
                rec = {"key": key, "url": url, "sessionId": sid, "state": REVIEWS.RUNNING,
                       "startedAt": now, "finishedAt": None, "checkout": str(src),
                       "pid": None, "pidStart": None, "findings": None, "error": None}
                # The record goes down before the launch, so a second click finds it.
                REVIEWS.write(self.cfg.reviews_dir, rec)
                try:
                    rec = REVIEWS.start(self.cfg.reviews_dir, rec, src, self.review_command(url))
                except OSError as e:
                    why = f"the review could not start: {e.strerror or e.__class__.__name__}"
                    REVIEWS.write(self.cfg.reviews_dir, dict(
                        rec, state=REVIEWS.FAILED, finishedAt=int(time.time() * 1000), error=why))
                    raise BrokerError(why, 500)
        except BaseException:
            # Nothing runs in it: a refusal or a failed launch takes the checkout away again.
            try:
                REVIEWS.remove_checkout(self.cfg.reviews_dir, str(src))
            except OSError as e:
                log.warning("review checkout removal FAILED for %s: %s", key, e.strerror)
            raise
        log.info("review started for %s (session %s, pid %s)", key, sid[:8], rec["pid"])
        return {"review": REVIEWS.view(rec)}

    def _check_not_reviewed(self, key: str, locked: bool = False) -> None:
        """Once per PR: a running or done review refuses another; a failed one may run again."""
        if not locked:
            with REVIEWS.locked(self.cfg.reviews_dir):
                return self._check_not_reviewed(key, locked=True)
        try:
            old = REVIEWS.read(self.cfg.reviews_dir, key)
        except (OSError, ValueError) as e:
            raise BrokerError(f"not started: this PR's review record is unreadable ({e.__class__.__name__})", 500)
        if old is not None:
            old = REVIEWS.finalise(self.cfg.reviews_dir, old)
            if old["state"] == REVIEWS.RUNNING:
                raise BrokerError("not started: a review of this PR is already running", 409)
            if old["state"] == REVIEWS.DONE:
                raise BrokerError("not started: this PR has been reviewed (once per PR)", 409)

    def _check_sessions_pr(self, sid: str, key: str) -> None:
        """The PR must be one of the session's, derived here as the board derives it: a PR it
        or one of its subagents opened (the collector's snapshot, `prUrls`), or an open PR
        whose head is the branch its transcript last named (gh, in its folder)."""
        if key.lower() in (k.lower() for k in self._snapshot_pr_keys(sid)):
            return
        why = ""
        try:
            cwd, branch = REVIEWS.session_place(self.cfg.projects_dir, sid)
        except OSError as e:
            cwd, branch, why = None, None, f" (its transcript is unreadable: {e.strerror})"
        if cwd is not None and os.path.isdir(cwd) and branch is not None:
            try:
                if key.lower() in (k.lower() for k in self._branch_pr_keys(Path(cwd), branch)):
                    return
            except BrokerError as e:
                why = f" ({e})"
        raise BrokerError(f"not started: {key} isn't one of this session's PRs{why}", 409)

    def _snapshot_pr_keys(self, sid: str) -> List[str]:
        if self.cfg.snapshot_file is None:
            return []
        try:
            snap = json.loads(self.cfg.snapshot_file.read_bytes())
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            raise BrokerError(f"the snapshot is unreadable ({e.__class__.__name__})", 500)
        tasks = snap.get("tasks") if isinstance(snap, dict) else None
        for t in tasks if isinstance(tasks, list) else []:
            if isinstance(t, dict) and t.get("id") == sid and isinstance(t.get("prUrls"), list):
                return [k for k in (REVIEWS.key_of(u) for u in t["prUrls"] if isinstance(u, str)) if k]
        return []

    def _branch_pr_keys(self, folder: Path, branch: str) -> List[str]:
        """The open PRs whose head is `branch`, from gh in the session's folder."""
        out = self._gh(["pr", "list", "--head", branch, "--state", "open", "--json", "number,url"], cwd=folder)
        rows = out if isinstance(out, list) else []
        return [k for k in (REVIEWS.key_of(r["url"]) for r in rows
                            if isinstance(r, dict) and isinstance(r.get("url"), str)) if k]

    def _open_pr_url(self, owner: str, repo: str, number: int) -> str:
        """The PR's URL, from GitHub, refusing unless it's open."""
        out = self._gh(["pr", "view", str(number), "--repo", f"{owner}/{repo}", "--json", "state,url"])
        url = out.get("url") if isinstance(out, dict) else None
        if not isinstance(url, str) or REVIEWS.key_of(url) is None:
            raise BrokerError("not started: gh gave a PR link that isn't GitHub's", 502)
        state = out.get("state")
        if state != "OPEN":
            raise BrokerError(f"not started: the PR is {str(state).lower()}, not open", 409)
        return url

    def _local_dir(self, owner: str, repo: str) -> Path:
        """The project folder of a configured repo (repos + projectDirs): the checkout is
        cloned from it."""
        want = f"{owner}/{repo}".lower()
        for project, r in self.cfg.repos.items():
            folder = self.cfg.project_dirs.get(project)
            if r.lower() == want and folder:
                path = Path(os.path.expanduser(folder))
                if path.is_dir():
                    return path
                raise BrokerError(f"not started: {owner}/{repo}'s project folder is missing", 409)
        raise BrokerError(f"not started: no project folder is configured for {owner}/{repo} "
                          "(the broker's repos and projectDirs)", 409)

    def _gh(self, args: List[str], cwd: Optional[Path] = None) -> Any:
        """One gh call's JSON output; a failure is a refusal with gh's first line."""
        try:
            out = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise BrokerError(f"not started: gh could not run ({e.__class__.__name__})", 502)
        if out.returncode != 0:
            first = (out.stderr.strip().splitlines() or ["gh failed"])[0]
            raise BrokerError(f"not started: gh failed: {first[:200]}", 502)
        try:
            return json.loads(out.stdout or "null")
        except ValueError:
            raise BrokerError("not started: gh returned something unreadable", 502)

    def _reviews(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """The review records of the named PRs (`owner/repo#n`), each finalised first if its
        process has ended. PRs never reviewed are left out."""
        keys = req.get("prKeys")
        if not isinstance(keys, list) or not all(isinstance(k, str) and REVIEWS.PR_KEY.fullmatch(k) for k in keys):
            raise BrokerError("prKeys must be a list of owner/repo#number", 400)
        if len(keys) > REVIEWS_MAX_KEYS:
            raise BrokerError(f"at most {REVIEWS_MAX_KEYS} PRs", 400)
        out = []
        if not self.cfg.reviews_dir.is_dir():
            return {"reviews": out}
        with REVIEWS.locked(self.cfg.reviews_dir):
            for key in dict.fromkeys(keys):
                try:
                    rec = REVIEWS.read(self.cfg.reviews_dir, key)
                except (OSError, ValueError) as e:
                    out.append({"key": key, "state": REVIEWS.FAILED, "error": f"the record is unreadable ({e.__class__.__name__})"})
                    continue
                if rec is not None:
                    out.append(REVIEWS.view(REVIEWS.finalise(self.cfg.reviews_dir, rec)))
        return {"reviews": out}

    def _prs(self, _req: Dict[str, Any]) -> Dict[str, Any]:
        """Each configured repo's pull requests, from gh as matt. Cached for PR_CACHE_S.
        A repo that fails shows its error next to its name. `folder` is the project's
        folder name (from projectDirs), or None."""
        now = time.time()
        repos = []
        for project, repo in sorted(self.cfg.repos.items()):
            cached = self.pr_cache.get(project)
            if cached and now - cached[0] < PR_CACHE_S:
                repos.append(cached[1])
                continue
            entry = self._fetch_prs(project, repo)
            # The folder lets the board join sessions (whose cwd names a folder) to this repo.
            folder = self.cfg.project_dirs.get(project)
            entry["folder"] = os.path.basename(os.path.normpath(folder)) if folder else None
            self.pr_cache[project] = (now, entry)
            repos.append(entry)
        return {"repos": repos}

    def _fetch_prs(self, project: str, repo: str) -> Dict[str, Any]:
        cmd = ["gh", "pr", "list", "--repo", repo, "--state", "all", "--limit", "40",
               "--json", "number,title,url,isDraft,state,headRefName,updatedAt,mergedAt"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"project": project, "repo": repo, "prs": [], "error": f"gh could not run: {e.__class__.__name__}"}
        if out.returncode != 0:
            first = (out.stderr.strip().splitlines() or ["gh failed"])[0]
            return {"project": project, "repo": repo, "prs": [], "error": first[:200]}
        try:
            rows = json.loads(out.stdout or "[]")
        except ValueError:
            return {"project": project, "repo": repo, "prs": [], "error": "gh returned something unreadable"}
        cutoff = time.time() - PR_MERGED_DAYS * 86400
        prs = []
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            merged = collector.iso_ms(r.get("mergedAt"))
            if r.get("state") == "MERGED" and merged is not None and merged / 1000 < cutoff:
                continue  # merged long ago: out of the board
            prs.append({"number": r.get("number"), "title": str(r.get("title", ""))[:200],
                        "url": r.get("url") if str(r.get("url", "")).startswith("https://github.com/") else None,
                        "state": r.get("state"), "draft": bool(r.get("isDraft")),
                        "branch": str(r.get("headRefName", ""))[:120], "updatedAt": collector.iso_ms(r.get("updatedAt"))})
        return {"project": project, "repo": repo, "prs": prs, "error": None}

    def audit(self, action: str, sid: Optional[str], client: Optional[str], ok: bool, reason: str) -> None:
        """One line per action: who it was for, not what was said."""
        line = "%s %s session=%s client=%s ok=%s %s\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), action, sid or "-",
            (client or "-")[:16], "yes" if ok else "no", reason.replace("\n", " ")[:120])
        try:
            with open(self.cfg.state_dir / "audit.log", "a") as f:
                f.write(line)
        except OSError as e:
            log.error("audit log write FAILED: %s", e.strerror)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        broker: Broker = self.server.broker  # type: ignore[attr-defined]
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                resp: Dict[str, Any] = {"ok": False, "status": 413, "error": "request too large"}
            else:
                req = json.loads(raw)
                resp = broker.dispatch(req) if isinstance(req, dict) else {"ok": False, "status": 400, "error": "not an object"}
        except ValueError:
            resp = {"ok": False, "status": 400, "error": "not JSON"}
        except Exception:  # surface it: one line to the journal, and an error to the caller
            log.exception("broker request FAILED")
            resp = {"ok": False, "status": 500, "error": "broker error (see its log)"}
        self.wfile.write((json.dumps(resp, separators=(",", ":")) + "\n").encode())


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _listen(path: Path, broker: "Broker") -> _Server:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    old = os.umask(0o177)  # sockets are created owner-only
    try:
        srv = _Server(str(path), _Handler)
    finally:
        os.umask(old)
    srv.broker = broker  # type: ignore[attr-defined]
    return srv


def serve(broker: Broker) -> None:
    """The one socket. The jobs container gets it alone, bind-mounted as a file."""
    srv = _listen(broker.cfg.socket_path, broker)
    log.info("broker listening")
    srv.serve_forever()


def load_settings(raw: Dict[str, Any]) -> Settings:
    state = Path(os.path.expanduser(raw.get("stateDir", "~/jobs/broker")))
    if not raw.get("aud") or not raw.get("team"):
        raise SystemExit("broker config needs aud and team (the Access app's audience and team domain)")
    todos_dir = raw.get("todosDir")
    repos = raw.get("repos", {})
    if not isinstance(repos, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in repos.items()):
        raise SystemExit("config repos must map project names to owner/repo strings")
    return Settings(
        socket_path=state / "broker.sock", state_dir=state, aud=raw["aud"], team=raw["team"],
        todos_dir=Path(os.path.expanduser(todos_dir)) if todos_dir else None,
        repos=repos,
        todos_repo=Path(os.path.expanduser(raw["todosRepo"])) if raw.get("todosRepo") else None,
        project_dirs=raw.get("projectDirs", {}),
        claude_bin=os.path.expanduser(raw.get("claudeBin", "~/.local/bin/claude")),
        cards_dir=Path(os.path.expanduser(raw.get("cardsDir", "~/jobs/cards"))),
        reviews_dir=Path(os.path.expanduser(raw.get("reviewsDir", "~/jobs/reviews"))),
        snapshot_file=Path(os.path.expanduser(raw["snapshotFile"])) if raw.get("snapshotFile") else None,
    )


def access_verifier(aud: str, team: str) -> Callable[[str], bool]:
    """The same check as jobs' auth.py: signature against Access's keys, audience, issuer, expiry."""
    import jwt
    client = jwt.PyJWKClient(f"https://{team}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600, timeout=10)

    def verify(token: str) -> bool:
        try:
            key = client.get_signing_key_from_jwt(token).key
            jwt.decode(token, key, algorithms=["RS256"], audience=aud, issuer=f"https://{team}",
                       options={"require": ["exp", "iat", "aud", "iss"]})
        except jwt.PyJWKClientError as e:
            # The key lookup failed: Access unreachable, or no key matches the token.
            # (PyJWT 2.7 on the host has no PyJWKClientConnectionError; this is its base.)
            log.warning("Access signing key lookup FAILED: %s", e.__class__.__name__)
            return False
        except jwt.PyJWTError:
            return False
        return True
    return verify


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="jobs broker")
    ap.add_argument("--config", required=True, type=Path)
    args = ap.parse_args(argv)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s broker %(message)s")
    raw = json.loads(args.config.read_text())
    cfg = load_settings(raw)
    serve(Broker(cfg, access_verifier(cfg.aud, cfg.team)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
