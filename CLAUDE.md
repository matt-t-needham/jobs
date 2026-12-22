# jobs

Jobs (jobs.bix.computer, port 3018): every running Claude Code task on this
machine, grouped by project. `DESIGN.md` is the design (data sources, status
rules, deployment, broker §9a, summaries §9b–c, redirects §9d, reviews
§9e, todos/tick §12). It runs on bix only: the host units `jobs-collector`
and `jobs-broker`, the `jobs` container serving `web.py`, and cron jobs. Paths
and the machine label live in `config/bix.json` and `config/broker.json`.

## Commands

- Tests: `docker build --target test .` (the Dockerfile's test stage gates the
  image, so `docker compose build jobs` from `bix-infra/` also runs them).
- Deploy the server: from `bix-infra/`, `docker compose build jobs && docker compose up -d jobs`.
- Deploy the collector: `sudo bash install-host.sh` (copies the unit and
  restarts it). Edits to `collector.py` or `config/bix.json` need
  `sudo systemctl restart jobs-collector`.
- Broker code changes: the unit runs `broker.py` from the main checkout, so
  `sudo systemctl restart jobs-broker`, wait a few seconds, then
  `python3 -I broker/probe.py`. Then `docker compose restart jobs` from
  `bix-infra/`: the container binds `broker.sock` as a single file, so a new
  socket from the restart is invisible to it ("the broker isn't reachable").
- One snapshot, without consuming hook events (safe while the unit runs):
  `python3 -I collector.py --config config/bix.json --once`.
- Todos from a terminal: `python3 -I broker/todos_cli.py list [--project P] [--all]`,
  `show ID`, `add PROJECT TEXT [--why] [--notes]`. Agents use `add_todo`/`list_todos`.
- `status_mcp.py` is the user-level `jobs-status` MCP server. Re-register after
  moving the checkout: `claude mcp add --scope user jobs-status -- python3 -I <path>/status_mcp.py`.
  Every tool call passes the mcp.bix.computer gate first (bix-infra
  `mcp/capabilities.py`, paths under `capabilities` in `config/broker.json`). If the
  gate can't load, only `report_status` stays on. A new tool needs a
  `capabilities.toml` entry in bix-infra, or it's refused. Each call also appends one
  line to `capabilities.usage_log` for metrics.bix: tool, result and ms, never arguments.

## Code rules

- `collector.py`, `status_mcp.py`, `hook.py`, `inbox.py` and `broker/` are
  stdlib only, run as `python3 -I`. The collector is Python 3.9 syntax and one
  file, because `python3 -I` can't import siblings.
- The collector copies fields by name (`TASK_KEYS`), never whole records.
- A new broker action needs a `_name(req)` handler, its name in
  `Broker.ACTIONS`, and its name and fields in web.py's
  `BROKER_ACTIONS`/`BROKER_FIELDS`.
- Changing the snapshot format means bumping `SNAPSHOT_VERSION`; the server
  refuses another version and keeps the last good snapshot.

## Gotchas

- **The container never sees `~/.claude`.** Only the host unit reads it, with
  an empty `/home`, read-only binds of `sessions`, `jobs`, `projects` and no
  network.
- **Those binds pin directory inodes.** If Claude Code ever recreates one of
  the three directories, restart `jobs-collector`.
- **Names stay out of logs.** `logs/` is readable by ai-router and the agent
  sandbox: log file names and versions, never task names or `needs` text. The
  snapshot (`~/jobs/snapshot`, outside the apps tree) is the only place they are.
  The same goes for summary text and the sorter's input and reply: log ids,
  ok/`FAILED`, durations, counts, and on failure only the CLI's stderr line.
- **Old job files never go away.** `jobs/<id>/state.json` from months ago
  still says `working`/`blocked`. One retention rule covers everything: a task
  with no live process is listed until its last activity is 14 days old. A
  merged PR doesn't remove it.
- **History is `cli` transcripts only.** `sdk-cli` transcripts are `claude -p`
  runs (broker, tick, `/usage`), hundreds a fortnight.
- **Jobs join sessions by `jobId`.** A resumed session has a new `sessionId`;
  its session file's `jobId` (or `parkedJobId`) still names the job.
- **Session `status` lags.** A session can say `idle` mid-turn, so an `idle`
  session whose transcript was written >10 s after its status change counts as
  working.
- **No transcript text reaches the web.** Context slices (`~/jobs/context`) stay
  on the host as summarize.py's input; the container gets only the summaries,
  read-only. Create the mount before the compose service starts:
  `mkdir -m 700 -p ~/jobs/summaries`.
- **Cron, not units:** summaries run from matt's crontab:
  `*/10 * * * * cd /home/matt/apps/jobs && python3 -I broker/summarize.py --config config/broker.json >> /home/matt/jobs/broker/summarize.log 2>&1`
  (a trial: add `--limit 1`). `broker/tick.py` also runs from cron, every 10 min
  22:00–04:50.
- **A blocked task is never hidden from the queue.** The sort decides only its
  group; no sort, a failed one, or a stale one puts it in Question, marked.
- **The queue counts `blocked.on`, not just the status.** `needs-you` on a usage
  limit isn't Matt's to act on; `waits_on_you` (summarize.py) is the one rule.
- **An old summary is never shown as current.** Current means good *and*
  `sourceHash` == the task's `contextHash`; otherwise show the error, old text
  only under "out of date".
- **Host-only state is never mounted.** `~/jobs/broker/` (audit log beside the
  socket), `~/jobs/inbox/` (Matt's redirect text), `~/jobs/reviews/` and
  `~/jobs/todos.db` are touched only by host processes running as matt. (The todo
  inbox and export under `~/jobs/todos/` are ai-router's two exceptions.) A container gets
  `broker.sock` alone, bind-mounted as a file, and sees the rest only through
  broker actions.
- **Todos live in `~/jobs/todos.db`** (`broker/todos_db.py`, DESIGN.md §12), not in
  markdown and not in git. Every write goes through `todos_db` and is followed by
  `export_json`; a schema change is a new entry in `MIGRATIONS`, never an edit of an old one.
- **The todo inbox is a security boundary.** `~/jobs/todos/inbox/` is rw in ai-router;
  `broker/todos_inbox.py` runs as matt and treats every file as hostile (O_NOFOLLOW,
  one link, 64 KiB, strict v1 keys). Don't loosen it, and never give a container the
  database or `export/` write access. ai.Bix can add state-0 items and suggest "done";
  nothing more.
- **The inbox is the spool's sibling:** hook.py derives it from `--spool`, so
  moving the spool moves where hooks look.
- **Jobs is not a chat client.** The Open view (chat, transcript history, tool
  approvals, take-over) was removed on purpose; don't bring back a path that
  drives a session interactively from the web.
- **Session PRs come from `gh pr create` results.** A main chat's subagents
  open the PRs, so the collector reads `<sessionId>/subagents/*.jsonl` too. A PR
  opened any other way attaches only by head branch.
- **Reviews run in their own clone** under `~/jobs/reviews/src/`, removed when
  the record finishes. A repo needs both `repos` and `projectDirs` in
  `config/broker.json` to be reviewable.
- **Restarting the broker kills running reviews** and Start now agents (they
  run in `jobs-broker.service`'s cgroup). Check `~/jobs/reviews/*.json` for
  `"state":"running"` before restarting.
- **Re-test the review launch without a real review:** `reviews.start` with a
  scratch reviews dir, a scratch git dir and `claude -p --model haiku "say ok"
  --output-format json --no-session-persistence` as the command, then
  `reviews.finalise_all` once it exits: running → done. Never start a real
  fresh-eyes review to test (two Opus agents).
- **Hooks deliver, nothing else.** A redirect reaches a session only through its
  own PostToolUse/Stop hook; an idle session waits for its next turn (no
  waking, by Matt's call). hook.py runs from the main checkout, so a merge
  changes delivery for every running session at once; status_mcp changes reach
  only sessions started after the merge.
- **Re-test redirects without touching real sessions:** seed a scratch inbox with
  `inbox.add_message(Path('<scratch>/inbox'), <uuid>, '<text>')`, write a settings file whose
  PostToolUse and Stop hooks run `python3 -I <checkout>/hook.py --spool <scratch>/spool`, then
  `claude -p --model haiku --session-id <uuid> --settings <file> --strict-mcp-config
  --no-session-persistence --allowedTools 'Bash(ls)' "Run ls once, then reply briefly."` and
  check `inbox.messages(...)` states (delivered via PostToolUse; a no-tool prompt gives Stop).
  Delete the scratch directory after.
- **Cost appears late on a fresh start.** `cost-state` is read only from the
  last 256 KB of a transcript and from what's appended after.

## Deployment

Container `jobs` on its own network (egress only for Access's signing keys),
Access in front plus the in-app JWT check. Host units `jobs-collector`
(writes `/home/matt/jobs/snapshot/state.json`, journal → `logs/jobs-collector/`)
and `jobs-broker`; hooks write `/home/matt/jobs/spool`.
