"""Fresh-eyes reviews on request (DESIGN.md §9e).

A session that believes its work is finished sets `ready_for_review` on its status card.
Matt's click on the board is the go-ahead; the broker's `review` action checks everything
again and starts one detached `claude -p "/fresh-eyes-review <PR url>"` in a checkout of
the PR of its own (`checkout`), not in the session's folder. At most one review per PR: a
running or done record refuses another; a failed one (which produced no review) may be
retried.

Records live in ~/jobs/reviews (0700, never mounted), one per PR:

  <owner>_<repo>_<n>.json   {key, url, sessionId, state, startedAt, finishedAt, checkout,
                             pid, pidStart, findings, error}
  <owner>_<repo>_<n>.log    the CLI's output (--output-format json), 0600
  src/<owner>_<repo>_<n>-<ms>/   the review's checkout, removed when the record finishes

A review is finished when its process exits. `finalise` records the result from the log:
the broker calls it whenever it reads a record, and summarize.py's cron run calls
`finalise_all` every ten minutes, so a broker restart never loses one. A running record
whose process is gone and whose log has no result is failed.

Stdlib only: the broker and summarize.py import it.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

log = logging.getLogger("reviews")

RUNNING, DONE, FAILED = "running", "done", "failed"
STATES = (RUNNING, DONE, FAILED)
# GitHub owners are letters, digits and hyphens, so `_` can't be in one: the file stem
# <owner>_<repo>_<n> names exactly one PR.
PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)")
PR_KEY = re.compile(r"([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)#([0-9]+)")
SKILL = "fresh-eyes-review"
MODEL = "opus"   # the most capable model the subscription runs (DESIGN.md §12, Model)
LOG_TAIL = 1024 * 1024   # the result line is the log's last; read at most this much
GIT_TIMEOUT_S = 180      # each git step of a checkout
ORPHAN_AGE_S = 3600      # a checkout no running record names, this old, is left over
# The GitHub remote of a project's checkout: SSH or HTTPS, with or without .git.
REMOTE_RE = re.compile(r"(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
                       r"([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")

# The skill reads the diff and the code around it, runs read-only git and gh, may fetch a
# style guide, and starts its two reviewer agents. Nothing else runs without a person
# watching (-p refuses what isn't allowed); the deny list also overrides any allow rule in
# matt's own settings.
ALLOWED_TOOLS = ",".join([
    "Read", "Glob", "Grep", "Agent", "Task", "WebFetch",
    "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git status:*)",
    "Bash(git rev-parse:*)", "Bash(git merge-base:*)", "Bash(git branch:*)",
    "Bash(git ls-files:*)", "Bash(git grep:*)", "Bash(git blame:*)",
    "Bash(gh pr view:*)", "Bash(gh pr diff:*)", "Bash(gh pr list:*)", "Bash(gh pr checks:*)",
])
DISALLOWED_TOOLS = ",".join([
    "Edit", "Write", "NotebookEdit",
    "Bash(git push:*)", "Bash(git commit:*)", "Bash(git merge:*)", "Bash(git rebase:*)",
    "Bash(git reset:*)", "Bash(git checkout:*)",
    "Bash(gh pr merge:*)", "Bash(gh pr comment:*)", "Bash(gh pr review:*)",
    "Bash(gh pr edit:*)", "Bash(gh pr close:*)", "Bash(gh api:*)",
])


class ReviewError(Exception):
    """A review can't be started; nothing was launched."""


def default_dir() -> Path:
    return Path(os.path.expanduser("~/jobs/reviews"))


def key_of(url: str) -> Optional[str]:
    """`owner/repo#n` for a GitHub PR URL, or None."""
    m = PR_URL.fullmatch(url)
    return f"{m.group(1)}/{m.group(2)}#{int(m.group(3))}" if m else None


def _stem(key: str) -> str:
    m = PR_KEY.fullmatch(key)
    if not m:
        raise ValueError("not a PR key")
    return f"{m.group(1)}_{m.group(2)}_{int(m.group(3))}"


def record_path(reviews_dir: Path, key: str) -> Path:
    return reviews_dir / f"{_stem(key)}.json"


def log_path(reviews_dir: Path, key: str) -> Path:
    return reviews_dir / f"{_stem(key)}.log"


def src_dir(reviews_dir: Path) -> Path:
    return reviews_dir / "src"


def ensure_dir(reviews_dir: Path) -> None:
    reviews_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(reviews_dir, 0o700)


@contextlib.contextmanager
def locked(reviews_dir: Path) -> Iterator[None]:
    """One lock for every check-then-write of a record: the broker's threads, and the
    cron finaliser, each take it."""
    ensure_dir(reviews_dir)
    fd = os.open(reviews_dir / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read(reviews_dir: Path, key: str) -> Optional[Dict[str, Any]]:
    try:
        rec = json.loads(record_path(reviews_dir, key).read_bytes())
    except FileNotFoundError:
        return None
    return rec if isinstance(rec, dict) and rec.get("state") in STATES else None


def write(reviews_dir: Path, rec: Dict[str, Any]) -> None:
    """Atomic and private."""
    path = record_path(reviews_dir, rec["key"])
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def proc_start(pid: Any) -> Optional[int]:
    """The process's start time (clock ticks since boot), or None when it's gone or a
    zombie. With the pid, it tells our review apart from a later process given its pid."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return None
    if fields[0] in ("Z", "X"):
        return None
    return int(fields[19])


def prompt_for(url: str) -> str:
    # The slash command must open the prompt: the skill has disable-model-invocation, so
    # only a user invocation runs it. The rest is its arguments.
    return (f"/{SKILL} {url}\n\n"
            "Review this pull request's diff (`gh pr diff`), not master...HEAD. Report the "
            "findings of both reviewers only; do not fix anything, commit, push or comment on "
            "the PR (Matt's review rule). Your final message is shown to Matt as the review.")


def command(claude_bin: str, url: str) -> List[str]:
    return [claude_bin, "-p", prompt_for(url), "--model", MODEL, "--output-format", "json",
            "--allowedTools", ALLOWED_TOOLS, "--disallowedTools", DISALLOWED_TOOLS]


def start(reviews_dir: Path, rec: Dict[str, Any], worktree: Path, cmd: List[str]) -> Dict[str, Any]:
    """Launch the review detached (its own session, so it outlives the request) with its
    output in the record's log, and record its pid. The caller holds the lock and has
    already written the running record. Raises OSError when it can't start."""
    fd = os.open(log_path(reviews_dir, rec["key"]), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        proc = subprocess.Popen(cmd, cwd=worktree, stdin=subprocess.DEVNULL, stdout=fd,
                                stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        os.close(fd)
    rec = dict(rec, pid=proc.pid, pidStart=proc_start(proc.pid))
    write(reviews_dir, rec)
    return rec


def _git(args: List[str], cwd: Optional[Path] = None) -> str:
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                             timeout=GIT_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReviewError(f"git {args[0]} could not run ({e.__class__.__name__})")
    if out.returncode != 0:
        first = (out.stderr.strip().splitlines() or ["failed"])[-1]
        raise ReviewError(f"git {args[0]} failed: {first[:200]}")
    return out.stdout


def checkout(reviews_dir: Path, key: str, local: Path, now_ms: int) -> Path:
    """A checkout of the PR of its own, for the review to run in: a fast local clone of the
    project's folder (`local`), its origin set to that folder's GitHub remote, then the PR's
    head fetched from GitHub and checked out detached. The session's folder is never
    touched. `local`'s origin must be the PR's repo. Raises ReviewError (and leaves nothing
    behind) when any step fails."""
    m = PR_KEY.fullmatch(key)
    if not m:
        raise ReviewError("not a PR key")
    owner, repo, number = m.group(1), m.group(2), int(m.group(3))
    remote = _git(["remote", "get-url", "origin"], cwd=local).strip()
    rm = REMOTE_RE.fullmatch(remote)
    if not rm or (rm.group(1).lower(), rm.group(2).lower()) != (owner.lower(), repo.lower()):
        raise ReviewError(f"the project folder's origin isn't github.com/{owner}/{repo}")
    ensure_dir(reviews_dir)
    src_dir(reviews_dir).mkdir(mode=0o700, exist_ok=True)
    dest = src_dir(reviews_dir) / f"{_stem(key)}-{now_ms}"
    try:
        _git(["clone", "--quiet", "--no-checkout", "--", str(local), str(dest)])
        _git(["remote", "set-url", "origin", remote], cwd=dest)
        _git(["fetch", "--quiet", "origin", f"pull/{number}/head"], cwd=dest)
        _git(["checkout", "--quiet", "--detach", "FETCH_HEAD"], cwd=dest)
    except BaseException:
        remove_checkout(reviews_dir, str(dest))
        raise
    return dest


def remove_checkout(reviews_dir: Path, path: Any) -> None:
    """Delete a review's checkout. Only a directory directly under src/ is ever removed."""
    if not isinstance(path, str) or not path:
        return
    p = Path(path)
    if p.parent != src_dir(reviews_dir) or p.is_symlink():
        return
    if p.is_dir():
        shutil.rmtree(p)


def result_of(log: Path) -> Optional[Tuple[bool, str]]:
    """The CLI's final result from the log: (ok, text). None when there is none (the
    process died first). The JSON result is the last line the CLI writes."""
    try:
        with log.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - LOG_TAIL))
            tail = f.read()
    except FileNotFoundError:
        return None
    for line in reversed(tail.split(b"\n")):
        line = line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "result":
            continue
        text = d.get("result")
        if d.get("subtype") == "success" and d.get("is_error") is not True and isinstance(text, str):
            return True, text
        why = str(d.get("subtype") or "error")
        if isinstance(text, str) and text:
            why += ": " + " ".join(text.split())[:200]
        return False, why
    return None


def finalise(reviews_dir: Path, rec: Dict[str, Any], now_ms: Optional[int] = None) -> Dict[str, Any]:
    """A running record whose process has exited becomes done (the findings, verbatim) or
    failed. The caller holds the lock. Returns the record as it now stands."""
    if rec.get("state") != RUNNING:
        return rec
    pid_start = proc_start(rec.get("pid"))
    if rec.get("pid") is not None and pid_start is not None and pid_start == rec.get("pidStart"):
        return rec   # still reviewing
    if rec.get("pid") is None:
        # Written just before the launch; the launcher holds the lock until it records the
        # pid, so a pid-less record seen under the lock is a launch that never happened.
        result: Optional[Tuple[bool, str]] = (False, "the review never started")
    else:
        result = result_of(log_path(reviews_dir, rec["key"]))
    done = dict(rec, finishedAt=now_ms if now_ms is not None else int(time.time() * 1000))
    if result is None:
        done.update(state=FAILED, error="the review process ended without a result")
    elif result[0]:
        done.update(state=DONE, findings=result[1], error=None)
    else:
        done.update(state=FAILED, error=result[1])
    write(reviews_dir, done)
    _drop_checkout(reviews_dir, done)
    return done


def _drop_checkout(reviews_dir: Path, rec: Dict[str, Any]) -> None:
    """A finished review's checkout goes. A failed removal is a WARNING, never allowed to
    hide the result; `finalise_all`'s sweep tries again later."""
    try:
        remove_checkout(reviews_dir, rec.get("checkout"))
    except OSError as e:
        log.warning("review checkout removal FAILED for %s: %s", rec.get("key"), e.strerror)


def finalise_all(reviews_dir: Path) -> Tuple[int, int, int]:
    """Finalise every running record: (still running, done, failed) counts of the ones
    looked at. For summarize.py's cron run."""
    counts = {RUNNING: 0, DONE: 0, FAILED: 0}
    if not reviews_dir.is_dir():
        return 0, 0, 0
    with locked(reviews_dir):
        for path in sorted(reviews_dir.glob("*.json")):
            try:
                rec = json.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or rec.get("state") != RUNNING or not isinstance(rec.get("key"), str):
                continue
            counts[finalise(reviews_dir, rec)["state"]] += 1
        _sweep(reviews_dir)
    return counts[RUNNING], counts[DONE], counts[FAILED]


def _sweep(reviews_dir: Path) -> None:
    """Remove left-over checkouts: older than ORPHAN_AGE_S and named by no running record
    (a broker that died mid-clone, or a removal that failed). The caller holds the lock."""
    src = src_dir(reviews_dir)
    if not src.is_dir():
        return
    keep = set()
    for path in reviews_dir.glob("*.json"):
        try:
            rec = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("state") == RUNNING and isinstance(rec.get("checkout"), str):
            keep.add(rec["checkout"])
    now = time.time()
    for entry in os.scandir(src):
        try:
            if entry.path in keep or now - entry.stat(follow_symlinks=False).st_mtime < ORPHAN_AGE_S:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
        except OSError as e:
            log.warning("left-over review checkout removal FAILED: %s", e.strerror)


def session_place(projects_dir: Path, sid: str) -> Tuple[Optional[str], Optional[str]]:
    """Where the session last worked: (cwd, git branch) from the last record of its
    transcript that names them. The collector reads the branch from the same field."""
    path = next(iter(projects_dir.glob(f"*/{sid}.jsonl")), None)
    if path is None:
        return None, None
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 256 * 1024))
        tail = f.read()
    cwd = branch = None
    for line in reversed(tail.split(b"\n")):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if cwd is None and isinstance(d.get("cwd"), str):
            cwd = d["cwd"]
        if cwd is not None and d.get("cwd") == cwd and "gitBranch" in d:
            b = d["gitBranch"]
            branch = b if isinstance(b, str) and b and b != "HEAD" else None
            break
    return cwd, branch


def view(rec: Dict[str, Any]) -> Dict[str, Any]:
    """What the board gets: no pid, no paths."""
    return {k: rec.get(k) for k in ("key", "url", "sessionId", "state", "startedAt", "finishedAt",
                                    "findings", "error")}
