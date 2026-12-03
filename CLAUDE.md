# jobs

Jobs (jobs.bix.computer, port 3018): every running Claude Code task on this
machine, grouped by project, one tile each with a status shape. `DESIGN.md` is
the design: data sources, status rules, the two deployment shapes and the
styling. The same code runs on the work laptop as a single process, so nothing
bix-specific goes in code: it lives in `config/bix.json`, compose and the unit.

## Commands

- Tests: `docker build --target test .` (the Dockerfile's test stage gates the
  image, so `docker compose build jobs` from `bix-infra/` also runs them).
- Deploy the server: from `bix-infra/`, `docker compose build jobs && docker compose up -d jobs`.
- Deploy the collector: `sudo bash install-host.sh` (copies the unit and
  restarts it). Edits to `collector.py` or `config/bix.json` need
  `sudo systemctl restart jobs-collector`.
- One snapshot, without consuming hook events:
  `python3 -I collector.py --config config/bix.json --once`.
- Laptop (single process): a venv with `requirements.txt`, then
  `JOBS_CONFIG=<config.json> LOCAL_ONLY=1 uvicorn web:main_app --factory --host 127.0.0.1 --port 3018`.

## Modules

| File | Does |
|------|------|
| `collector.py` | Stdlib only, Python 3.9 syntax, one file (`python3 -I` can't import siblings). Reads `sessions/`, `jobs/*/state.json`, the last 14 days of `cli` transcripts (ended sessions), transcript tails (`gitBranch`, `cost-state`, the viewport's goal/now/turns), the PRs each session and its subagents opened (`PrLinks`: `gh pr create` results only → `prUrls`) and the hook spool; maps cwd → project; derives the status; writes `state.json` atomically and the per-task context slices (`contextDir`, host only: summarize.py's input), with each slice's `contextHash` (`slice_hash`) and the task's `folder` in the snapshot. Copies fields by name into `TASK_KEYS`, never whole records. Redaction for viewport text is `redact()` |
| `status_mcp.py` | The `jobs-status` MCP server (stdio, user level): `report_status` writes `cards/<sessionId>.json` (with `readyForReview` from its `ready_for_review` flag), and its `ack: [messageId]` marks this session's redirects acknowledged (an ack alone leaves the card); `add_todo` appends a state-0 item, By `agent:<project>/<session name>`, to `<todosDir>/<project>.md` and commits it (todosDir/todosRepo from `config/broker.json`). The session is the server's parent pid. Stdlib only, `python3 -I`; imports `broker/todos.py` from its own checkout, as tick.py does. Re-register after moving the checkout: `claude mcp add --scope user jobs-status -- python3 -I <path>/status_mcp.py` |
| `broker/broker.py` | The broker (host, matt, `jobs-broker.service`): Jobs' only path for writing to the host. One unix socket (`broker.sock`), Access JWT checked on every action, a fixed action list (`Broker.ACTIONS`: `todos`, `todo_set`, `todo_add`, `todo_edit`, `todo_start`, `prs`, `redirect`, `inbox`, `review`, `reviews`), one audit line per action, never todo or message text. A new action needs a `_name(req)` handler, its name in `ACTIONS`, and its name and fields in web.py's `BROKER_ACTIONS`/`BROKER_FIELDS`. Design: DESIGN.md §9a. Config `config/broker.json` (empty `aud` = refuses to start) |
| `broker/reviews.py` | Fresh-eyes reviews (DESIGN.md §9e): records in `~/jobs/reviews/<owner>_<repo>_<n>.json` + `.log`, the lock, the launch (`command`: the prompt, `ALLOWED_TOOLS`/`DISALLOWED_TOOLS`), `checkout` (the PR's own clone under `src/`, which `finalise` removes), `finalise` (pid gone → the log's JSON result → done/failed), `session_place` (cwd and branch from the transcript). Stdlib only; the broker and summarize.py import it |
| `broker/todos.py` | The todo files: parser (state 0–4, `By` author, multi-line text/Why/Notes as four-space continuations), compare-and-set writers (`set_state`, `add_item`, `edit_item`), the todos-directory `flock` every writer holds (shared with ai.Bix), `commit_file`. Stdlib only. DESIGN.md §12 |
| `broker/tick.py` | Nightly project tick (cron, every 10 min 22:00–04:50): once per usage window, starts agents on ready-to-start todos. `start_ready` is the one start path, shared with the broker's Start now (`todo_start`). Caches the window's reset in `~/jobs/broker/tick.json` and skips the `claude -p /usage` check until it passes. DESIGN.md §12 |
| `broker/summarize.py` | Haiku summaries (cron, every 10 min): `claude -p --model haiku`, no tools/MCP/user settings/CLAUDE.md, on each context slice whose `slice_hash` changed (max 15 a run, oldest first), writing `~/jobs/summaries/<sessionId>.json`; then project roll-ups `project-<key>.json`. A failure is `ok: false`, the old text only as `lastGood`. It first finalises ended fresh-eyes reviews (`reviews.finalise_all`), then sorts each task blocked on Matt (`waits_on_you`) into a "Needs you" group (`GROUPS`), re-sorting only when `needs_hash` of its needs text changes: `sorts/<sessionId>.json`. DESIGN.md §9b, §9c |
| `broker/probe.py` | Checks a running broker's front door: socket mode, refusal without a token, no other socket, no TCP listener. Run after `install-broker.sh` |
| `hook.py` | Claude Code hook → one JSON file per event in the spool. Keeps event, session id, time, and for Notification its type and message only. On PostToolUse/Stop it also delivers queued redirects from the spool's sibling `inbox/` (`additionalContext` / a Stop block), output first, then the delivered records. Exit 1 on failure (non-blocking) |
| `inbox.py` | Redirect inboxes, `~/jobs/inbox/<sessionId>.jsonl`: record format, `fold` into queued/delivered/acknowledged, the per-file `flock`, `add_message`, `ack`, `wrap` (the text a session reads). Stdlib only, imported by the broker, hook.py and status_mcp.py. DESIGN.md §9d |
| `web.py` | FastAPI: `/` + `/static/app.{js,css}`, `/api/state`, `/api/broker/<action>` (forwards to the broker), `/api/events` (SSE, full view on change, keepalive 15 s), `/healthz` (503 when the snapshot is older than `STALE_SECONDS`). Follows the snapshot file (`JOBS_SNAPSHOT`) or runs the collector in a thread (`JOBS_CONFIG`). Joins each task's summary (`JOBS_SUMMARIES`, `summary_view`) and PRs (broker `prs`, 60 s cache; `session_prs`: head branch = session branch, plus the snapshot's `prUrls` in any repo), builds the project `cards` and the `queue` (`queue_view`: blocked tasks by their sort, not-ready todos from broker `todos`). Joins each task's redirects and its PRs' fresh-eyes reviews (`BrokerLookup`: broker `inbox` for the snapshot's sessions, 3 s cache, re-asked after a `redirect`; broker `reviews` for the board's PRs, 5 s, re-asked after a `review`; `reviews_view` decides Run/Retry per PR) |
| `auth.py` | Access JWT on every route but `/healthz`; unset `ACCESS_AUD` refuses all. `LOCAL_ONLY=1` (laptop) skips it and only accepts Host `localhost`/`127.0.0.1` |
| `static/` | No build step. All server text goes in via `textContent` (a test checks there's no `innerHTML`) |
| `systemd/jobs-collector.service` | The hardened host unit; see Gotchas |

## Gotchas

- **The container never sees `~/.claude`.** Only the host unit reads it, with
  an empty `/home`, read-only binds of `sessions`, `jobs`, `projects` and no
  network.
- **Those binds pin directory inodes.** If Claude Code ever recreates one of
  the three directories, restart `jobs-collector`.
- **Names stay out of logs.** `logs/` is readable by ai-router and the agent
  sandbox: log file names and versions, never task names or `needs` text. The
  snapshot (`~/jobs/snapshot`, outside the apps tree) is the only place they are.
- **Old job files never go away.** `jobs/<id>/state.json` from months ago
  still says `working`/`blocked`. One retention rule covers them and everything
  else: a task with no live process is listed until its last activity is 14 days
  old (`RETENTION_MS`). A merged PR doesn't remove it.
- **History is `cli` transcripts only.** `sdk-cli` transcripts are `claude -p`
  runs (broker, tick, `/usage`), hundreds a fortnight; the entrypoint filter keeps
  them off the board.
- **Jobs join sessions by `jobId`.** A resumed session has a new `sessionId`;
  its session file's `jobId` (or `parkedJobId`) still names the job.
- **Session `status` lags.** On 2.1.327 a session can say `idle` mid-turn, so
  an `idle` session whose transcript was written >10 s after its status change
  counts as working. Hooks give a better signal once installed.
- **No transcript text reaches the web.** Context slices (`~/jobs/context`) stay on the
  host as summarize.py's input; the container gets only the summaries, read-only
  (`~/jobs/summaries` → `JOBS_SUMMARIES`). Create it before the compose `jobs` service
  starts with the mount: `mkdir -m 700 -p ~/jobs/summaries` (summarize.py also makes it).
- **Summaries run from matt's crontab**, not the broker unit:
  `*/10 * * * * cd /home/matt/apps/jobs && python3 -I broker/summarize.py --config config/broker.json >> /home/matt/jobs/broker/summarize.log 2>&1`.
  A trial: add `--limit 1`.
- **Summary text stays out of logs.** summarize.py logs session id prefixes, ok/`FAILED`,
  durations and counts; on failure only the CLI's stderr line, never stdout (model text).
- **A blocked task is never hidden from the queue.** The sort decides only its group: no
  sort, a failed one, or a sort of an earlier needs text puts it in Question, marked. Its
  needs text and the model's reply stay out of logs, like summaries.
- **The queue counts `blocked.on`, not just the status.** `needs-you` on a usage limit isn't
  Matt's to act on; `waits_on_you` (summarize.py) is the one rule, used by the sorter and
  the web.
- **An old summary is never shown as current.** Current means good *and* `sourceHash` ==
  the task's `contextHash`; failed shows the error, with the old text only as `lastGood`
  under an "out of date" label.
- **The broker's directory is never mounted.** `~/jobs/broker/` holds the audit log
  beside the socket. A container gets `broker.sock` alone, bind-mounted as a file, and
  `JOBS_BROKER_SOCKET` points at it.
- **Jobs is not a chat client.** The Open view (chat, transcript history, tool approvals,
  take-over) was removed on 2026-12-03; don't bring back a path that drives a session
  interactively from the web.
- **The inbox is never mounted.** `~/jobs/inbox/` holds Matt's redirect text; only host
  processes running as matt touch it (broker, hook.py, status_mcp). The web sees it only
  through the broker's `inbox` action. Its path is the spool's sibling: hook.py derives it
  from `--spool`, so moving the spool moves where hooks look.
- **Review records are never mounted.** `~/jobs/reviews/` holds each PR's record and the
  review's full output; only the broker and summarize.py (matt, host) touch it, and the web
  sees records only through the broker's `reviews` action.
- **Session PRs come from `gh pr create` results.** A main chat stays in the project's
  checkout and its subagents open the PRs, so the collector reads `<sessionId>/subagents/*.jsonl`
  too. A PR opened any other way (the GitHub site, `gh api`) attaches only by head branch.
- **Reviews run in their own clone**, `~/jobs/reviews/src/<owner>_<repo>_<n>-<ms>`, made
  from the project's local folder and fetched from GitHub (`pull/<n>/head`); finishing the
  record (done or failed) removes it, and summarize.py's `finalise_all` sweeps left-overs
  older than an hour. A repo needs both `repos` and `projectDirs` in `config/broker.json`
  to be reviewable.
- **Restarting the broker kills running reviews.** Reviews and Start now agents run in
  `jobs-broker.service`'s cgroup (default `KillMode=control-group`), so `systemctl restart
  jobs-broker` ends them; a killed review becomes failed at the next finalise and the card
  offers Retry. Check `~/jobs/reviews/*.json` for `"state":"running"` before restarting.
- **Re-test the review launch without a real review:** `reviews.start` with a scratch
  reviews dir, a scratch git dir and `claude -p --model haiku "say ok" --output-format json
  --no-session-persistence` as the command, then `reviews.finalise_all` once it exits:
  running → done. Never start a real fresh-eyes review to test (two Opus agents).
- **Hooks deliver, nothing else.** A redirect reaches a session only through its own
  PostToolUse/Stop hook; an idle session waits for its next turn (no waking, by Matt's
  call). hook.py runs from the main checkout, so a merge changes delivery for every running
  session at once; status_mcp's `ack` reaches only sessions started after the merge.
- **Re-test redirects without touching real sessions:** seed a scratch inbox with
  `inbox.add_message(Path('<scratch>/inbox'), <uuid>, '<text>')`, write a settings file whose
  PostToolUse and Stop hooks run `python3 -I <checkout>/hook.py --spool <scratch>/spool`, then
  `claude -p --model haiku --session-id <uuid> --settings <file> --strict-mcp-config
  --no-session-persistence --allowedTools 'Bash(ls)' "Run ls once, then reply briefly."` and
  check `inbox.messages(...)` states (delivered via PostToolUse; a no-tool prompt gives Stop).
  Delete the scratch directory after.
- **Broker code changes need a restart.** The unit runs `broker.py` from the main checkout:
  `sudo systemctl restart jobs-broker`, then `python3 -I broker/probe.py`.
- **`--once` doesn't drain the spool**, so it's safe while the unit runs.
- **Cost appears late on a fresh start.** `cost-state` is read only from the
  last 256 KB of a transcript and from what's appended after.
- Snapshot format is versioned (`SNAPSHOT_VERSION`); the server refuses a
  snapshot of another version and keeps the last good one.

## Deployment

Port 3018: jobs (jobs.bix.computer). Container `jobs` on its own network
`jobs` (172.30.18.0/24, egress only for Access's signing keys), Access in front
plus an in-app JWT check (`ACCESS_AUD` in compose). Host unit
`jobs-collector` (journal → `logs/jobs-collector/`) writes
`/home/matt/jobs/snapshot/state.json`; hooks write `/home/matt/jobs/spool`.
