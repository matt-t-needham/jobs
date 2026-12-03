#!/usr/bin/env python3
"""Claude Code hook → jobs spool.

Installed as a user-level hook for SessionStart, UserPromptSubmit, Notification,
PostToolUse, Stop and SessionEnd:

    python3 -I /path/to/jobs/hook.py --spool ~/jobs/spool

Reads the hook's JSON on stdin and writes one small JSON file per event into the
spool, which the collector reads and deletes. Only the event name, session id,
time, and for Notification its type and message are kept: never the prompt,
tool input or transcript path.

On PostToolUse and Stop it also delivers Matt's queued redirects for the session
(DESIGN.md §9d) from `--inbox` (default: the spool's sibling `inbox`): PostToolUse as
`additionalContext`, Stop as a block whose reason carries them. The output is written
and flushed first and only then are the messages marked delivered. Subagent hooks
(`agent_id` set) deliver nothing: the message is for the main thread. No inbox file
means nothing to do, at once. Message text never goes to stderr.

Exit 1 on failure: a non-blocking hook error, so Claude Code carries on and
shows the message, rather than the event silently going missing. Claude Code reads
hook JSON only on exit 0, so a run that fails after writing it delivered nothing,
and its messages stay queued (or come again, if only the delivered record failed).
Standard library only, Python 3.9 syntax; imports inbox.py from its own checkout.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import IO, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python3 -I leaves the script dir out
import inbox as INBOX  # noqa: E402

MESSAGE_LIMIT = 300


def record(hook_input: dict, now_ms: int) -> dict:
    event = hook_input.get("hook_event_name")
    sid = hook_input.get("session_id")
    if not isinstance(event, str) or not isinstance(sid, str) or not sid:
        raise ValueError("hook input lacks hook_event_name or session_id")
    rec = {"event": event, "sessionId": sid, "at": now_ms}
    if event == "Notification":
        ntype = hook_input.get("notification_type")
        if isinstance(ntype, str):
            rec["notificationType"] = ntype
        msg = hook_input.get("message")
        if isinstance(msg, str):
            rec["message"] = msg[:MESSAGE_LIMIT]
    return rec


def write(spool: Path, rec: dict) -> Path:
    name = f"{rec['at']:015d}-{os.getpid()}"
    tmp = spool / f".{name}.tmp"
    final = spool / f"{name}.json"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, final)  # the collector only reads *.json, so never a partial file
    return final


def deliver(inbox_dir: Path, hook_input: dict, out: IO[str], now_ms: int) -> int:
    """Hand the session its queued redirects; returns how many. Raises on any failure
    before the delivered records are written, so those messages stay queued."""
    event = hook_input.get("hook_event_name")
    if event not in INBOX.VIA or hook_input.get("agent_id"):
        return 0
    sid = hook_input.get("session_id")
    if not isinstance(sid, str) or not INBOX.SESSION_ID.fullmatch(sid):
        return 0   # not a session an inbox could exist for
    path = INBOX.path_for(inbox_dir, sid)
    if not path.exists():
        return 0   # the usual case: nothing was ever sent to this session
    with INBOX.locked(path) as f:
        recs, bad = INBOX.records(f)
        if bad:
            print(f"jobs hook WARNING: {bad} unreadable inbox line(s) for {sid[:8]}", file=sys.stderr)
        queued = [m for m in INBOX.fold(recs) if m["state"] == INBOX.QUEUED]
        if not queued:
            return 0   # Stop with nothing queued never blocks, so stop_hook_active can't loop
        text = INBOX.wrap(queued)
        if event == "Stop":
            body: dict = {"decision": "block", "reason": text}
        else:
            body = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
        out.write(json.dumps(body))
        out.flush()
        # One write for all of them, so a failure can't mark some delivered and not others.
        INBOX.append(f, *({"kind": "delivered", "id": m["id"], "at": now_ms, "via": event} for m in queued))
    return len(queued)


def main(argv: Optional[List[str]] = None, out: Optional[IO[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spool", required=True)
    ap.add_argument("--inbox", help="redirect inboxes (default: the spool's sibling 'inbox')")
    args = ap.parse_args(argv)
    spool = Path(os.path.expanduser(args.spool))
    inbox_dir = Path(os.path.expanduser(args.inbox)) if args.inbox else spool.parent / "inbox"
    try:
        hook_input = json.load(sys.stdin)
        now = int(time.time() * 1000)
        write(spool, record(hook_input, now))
        # After the spool: a failed spool write exits 1 and must not have delivered.
        deliver(inbox_dir, hook_input, out if out is not None else sys.stdout, now)
    except (OSError, ValueError) as e:
        print(f"jobs hook FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
