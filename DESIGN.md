# jobs: internals and connections

A local dashboard of every running Claude task, grouped by project. Each tile is one task
and shows a name, its project, and a shape and colour that give its status. This document
covers the data sources, the data model, the process layout, how it is deployed on each
kind of machine, and the styling every instance shares.

Written 2026-11-18 against Claude Code 2.1.327. The design is deliberately not tied to one
machine: §3 describes roles, §4 the two ways of deploying them, and §9 the bix.computer
deployment (jobs.bix.computer).

## 1. What Claude Code already records

Everything needed for a first version is already on disk under `~/.claude`. None of it is
a documented API, so it can change between Claude Code releases (see §7).

| Source | What it gives | Notes |
|---|---|---|
| `sessions/<pid>.json` | One file per live Claude Code process: `pid`, `pidDomain`, `sessionId`, `cwd`, `kind` (`interactive` / `bg`), `name`, `status` (`busy`, `idle`, …), `statusUpdatedAt`, `version`, `procStart`, `startedAt`, `jobId` (and sometimes `parkedJobId`) | The main list of what is running. A file can outlive its process, so check that the pid is alive and that `procStart` still matches (pids are reused). `pidDomain` says which pid namespace the pid belongs to: ignore files from a domain other than our own rather than marking them dead. |
| `jobs/<id>/state.json` | Background jobs only: `sessionId`, `cwd`, `name`, `state` (`working` / `blocked` / `done`), `detail`, `needs` (what it is waiting on you for), `suggestedReply`, `children` (subagent fan-out), `tokens`, `cliVersion` | The best status signal. `needs` is the "what does it want from me" line on a tile. Join to sessions by the session file's `jobId` (else `parkedJobId`), falling back to `sessionId`: a resumed session has a new `sessionId` but keeps its `jobId`. |
| `jobs/<id>/timeline.jsonl` | State history with timestamps and one-line details | Gives "last did X, N min ago" and progress over time. |
| `projects/<encoded-cwd>/<sessionId>.jsonl` | Full transcript; its tail holds `cost-state` (cost, tokens, model, duration) | Large. Read only the tail, and only for metadata. Also the history: a top-level transcript changed in the last 14 days whose head records carry `entrypoint: "cli"` is a session started at a terminal, listed as ended when nothing else claims it. `sdk-cli` is `claude -p` (the broker, the tick, summaries) and is never listed. The head (entrypoint, `cwd`) is read once per file. |
| `projects/<encoded-cwd>/<sessionId>/subagents/*.jsonl` | Subagent transcripts for that session | Where most PRs are opened: the main chat stays in the project's checkout and its subagents work in worktrees or clones. The collector takes the PR URL from each Bash `gh pr create` result here and in the main transcript (§9b), and nothing else. |
| `stats-cache.json`, `policy-limits.json` | Usage and plan limits | For a usage-limit panel. |
| `gh-pr-status-cache.json` | PR status Claude Code has already looked up | Could mark a task "done" on merge without calling GitHub ourselves. |
| transcript records' `gitBranch`; a `.git` entry above the `cwd` | Branch; repo root or worktree | The repo label (a worktree's `.git` is a file, so it gives the task slug or JIRA key, `abc-1234-…`) and the branch, without running git. |

Interactive sessions have only `sessions/*.json` and their transcript; there is no
`jobs/` entry, so their status is coarser (busy or idle) unless hooks add more (§3).

**Fields we must never copy.** `state.json` also carries `providerEnv`, `respawnFlags` and
similar, which can hold environment values and credentials. Adapters read an explicit
allow-list of fields (the `Task` model below), never "everything in the file". The
messaging socket path and `.key` files beside the session files are never read.

## 2. Data model

```
Machine  { id, label ("work-laptop" | "bix"), lastSeen }
Project  { id, name, roots[] }
Task     { id = sessionId, machineId, projectId, name, kind (interactive | bg),
           status, detail, needs, repo?, branch?, pr?, startedAt, lastActivityAt,
           costUsd?, tokens?, pid, alive }
```

### Project mapping

A session's `cwd` maps to a project through an ordered list of path-prefix rules in a
per-machine config file, first match wins. Anything that matches no rule is ignored.

Work laptop:

```json
{ "machine": { "id": "work-laptop", "label": "work laptop" },
  "projects": [
    { "match": "~/work-a", "name": "work-a" },
    { "match": "~/work-b", "name": "work-b" } ] }
```

(`~/work-a` includes every repo and worktree under it.) The config is JSON because the
collector uses only the standard library, and `tomllib` needs Python 3.11.

bix:

`config/bix.json`: the whole suite is one project, and the tile's repo label is the
subproject (bix-ai, health, …):

```json
{ "machine": { "id": "bix", "label": "bix" },
  "site": { "name": "bix.computer", "url": "https://bix.computer/" },
  "spoolDir": "~/jobs/spool",
  "projects": [ { "match": "~/apps", "id": "bix", "name": "bix", "repo": "first-dir" } ] }
```

`"repo": "first-dir"` takes the first path segment under the match as the tile's repo label,
which suits a monorepo of independent projects; otherwise (`"git"`, the default) it is the nearest directory with a `.git` entry.
Other settings, with defaults: `claudeDir` (`~/.claude`), `stalledMinutes` (10),
`deadHideMinutes` (60), `pollSeconds` (2), `heartbeatSeconds` (30). Sessions started at a project's root need no special handling. Adding a project is
one more rule.

### Status: one enum, many sources

The tile's shape and colour come from one derived status, so the UI never reads raw
fields:

| Derived status | From | Meaning |
|---|---|---|
| `needs-you` | job `state: blocked`, or session `needs_input` / `waiting` / `blocked`, or a hook `Notification` | Waiting on a decision or permission. The most important tile. |
| `working` | job `working`, or session `busy` / `running`, or session `idle` but its transcript written > 10 s after that status (the session file lags mid-turn on 2.1.327) | Making progress. |
| `stalled` | `working` but no transcript write for > N minutes | Possibly hung. |
| `idle` | session `idle`, no job need | Finished its turn, nothing asked. |
| `done` | job `done` with no live process, a transcript from the history (§1) with no session file, or `dead` for longer than `deadHideMinutes` | Ended. |
| `dead` | session file present but pid gone (same `pidDomain`) | Crashed or killed without cleanup. |

`needs-you` also carries what the task is blocked on (`blocked.on`: you, a usage limit,
or what a status card names). Only tasks blocked on you go in the "Needs you" queue (§9c).

A job's `done` never hides a live process: while the pid is alive, the session and hooks
give the status. Job `blocked` and `working` still win over the session.

**Retention, one rule.** A task with no live process stays listed until its last activity
is 14 days old, then drops off. A merged PR doesn't remove it: the card is the record.

The enum is the contract between the collector and the UI. How each status looks is in §8.

## 3. Roles

The system has three roles. They are described independently of language and service
manager, because §4 runs them in different shapes on different machines.

```
 ~/.claude/{sessions,jobs,projects}        Claude Code hooks (optional)
            │ read                                │ append one JSON line
            ▼                                     ▼
 ┌──────────────── collector ────────────────┐   spool dir
 │ adapters → normalise → project mapper →   │◀──┘   (2 s / 30 s poll)
 │ status deriver → store                    │
 └───────────────┬───────────────────────────┘
                 │ snapshot  { machine, projects, tasks }
                 ▼
 ┌──────────────── server ───────────────────┐
 │ GET /api/state (snapshot)                 │
 │ GET /api/events (SSE push)                │
 │ GET /  (static UI)                        │
 └───────────────┬───────────────────────────┘
                 ▼
             browser UI
```

- **Collector.** Reads Claude Code's files and the hook spool; produces the snapshot.
  - *Adapters* each read one source and return partial `Task` records; the normaliser
    merges them by `sessionId`. A new source (cloud sessions, another machine) is a new
    adapter, not a change to the core.
  - *One poll, cheap.* Every 2 s the collector stats `sessions/`, `jobs/*/state.json` and
    the hook spool, re-reads only files whose mtime or size changed, reads only the bytes
    appended to each live transcript, and checks liveness. No filesystem-watch library.
    It hands on a snapshot when it changes, and at least every 30 s as a heartbeat.
  - *Liveness* on Linux compares `/proc/<pid>/stat` field 22 with `procStart` and skips
    files from another `pidDomain`. On macOS it only checks the pid exists: Claude Code's
    `procStart` format there is unverified.
  - *Old jobs.* `jobs/<id>/state.json` files stay for months (one from May still says
    `working`), so a job with no live session shows only while `updatedAt` is within
    the 14-day retention.
  - *History.* Each poll also stats the top-level transcripts under `projects/` and lists
    the recent `cli` ones that no session or job claims (§1). The entrypoint is read from
    a file's head once and cached by path, so a poll reads no transcript twice.
  - *Store* is in memory, rebuilt from disk on start. A small SQLite or JSONL history can
    come later if we want "what did I do this week".
  - It needs **no network access at all**.
- **Server.** Holds the latest snapshot, answers `/api/state`, pushes changes over
  Server-Sent Events (simpler than WebSockets; the browser reconnects by itself), and
  serves the static UI. It never reads `~/.claude`.
- **UI.** Static HTML, CSS and a little script; reads `/api/state` once, then follows
  `/api/events`.

The snapshot is the only thing that crosses from collector to server. It holds `Task`
fields only: no transcript text, no `suggestedReply`, no environment. On bix the server
also reads the Haiku summaries and the broker's PR list (§9b).

### Hooks, as a second channel

Claude Code hooks are the documented interface, so they are the stable fallback if the
internal files change. User-level hooks in `~/.claude/settings.json` (`SessionStart`,
`UserPromptSubmit`, `Notification`, `PostToolUse`, `Stop`, `SessionEnd`) give interactive
sessions a real "waiting for permission" status that the session file lacks. They only
apply to sessions started after they are installed, and they belong in user-level settings
so every workspace reports the same way. Each runs
`python3 -I <jobs>/hook.py --spool <spoolDir>`.

`hook.py` writes one small JSON file per event (event, `sessionId`, time, and for
`Notification` its `notification_type` and message) into a spool directory, instead of
calling the collector over HTTP. That keeps one mechanism on every machine, works when the
collector is down (it catches up on start), and means the collector never listens on a
port. The collector deletes each file as it reads it. A hook event counts only when it is
newer than the session file's own status change. `PostToolUse` clears a permission prompt
once it is approved. On `PostToolUse` and `Stop` the same hook also delivers Matt's queued
redirects (§9d). `idle_prompt` and `auth_success` notifications don't count as
needs-you. The `notification_type` names are from the hooks documentation and haven't yet
been seen on this machine.

## 4. Deployment shapes

The same code runs in one of two shapes, chosen by config.

| | **Single process** (work laptop) | **Split** (bix) |
|---|---|---|
| Processes | Collector and server in one process | Collector on the host; server in a container |
| Snapshot hand-off | In memory | Collector writes it atomically (temp file + rename) to a snapshot directory the server mounts read-only and watches |
| Listens on | `127.0.0.1:<port>` only | Server on `127.0.0.1:<port>`, published through the tunnel behind Cloudflare Access |
| Started by | launchd (`~/Library/LaunchAgents`) running uvicorn from the virtualenv | systemd unit running `python3 -I` for the collector; the compose stack for the server |
| Who can see it | That machine's user | Matt, through Access |

Why split on bix: the bix threat model treats anything on the tunnel as internet-facing,
and no single compromise may reach the host as `matt`. Reading `~/.claude` needs the host
user, and containers must never mount `~/.claude`. So the part that reads `~/.claude` has
no listener and no network, and the part that listens can only see the snapshot.

**Nothing machine-specific in code.** Paths (`~/.claude`, project roots, spool, snapshot
directory), the port, the shape and the machine label come from a per-machine config file
with sensible defaults. A machine with no `~/work-b` simply shows no work-b tiles.

**Language and frameworks.** Python throughout, matching the rest of the bix suite.

- **Collector:** Python 3 standard library only, no packages, run with `python3 -I`. It
  runs on the system Python of any machine (3.12 on bix; macOS's `python3`), so it needs
  no virtualenv and nothing to install. Keep to features from Python 3.9 so an older
  system Python still works.
- **Server:** FastAPI + uvicorn, pinned to the versions the other bix services use
  (`fastapi==0.115.6`, `uvicorn==0.34.0`). `/api/events` is a `StreamingResponse` with
  `text/event-stream`. In the split shape it runs in a `python:3.12-slim` image; in the
  single-process shape it runs from a small virtualenv, and the collector runs inside it as
  a background task.
- **UI:** static HTML, CSS and plain JavaScript served by the server. No build step, no
  framework.
- **Tests:** pytest. The collector's adapters are tested against fixture copies of real
  (scrubbed) `~/.claude` files, one set per Claude Code version we've seen.

## 5. One instance per machine

Each instance covers only the machine it runs on. Nothing is shared between machines in
this version: jobs.bix.computer shows bix's tasks, and the work laptop's dashboard stays on
its own `127.0.0.1`.

Keep the door open for linking machines later. Every `Task` carries a `machineId`, and the
API returns `{ machine, projects, tasks }`, so a later version can merge several instances'
`/api/state` into one view without changing the format. If that happens, instances
exchange task metadata only (name, status, project, `needs`), never transcript content:
transcripts hold employer code and data that must not leave a work machine. In
particular, a work instance never pushes to jobs.bix.computer.

## 6. Out of scope

- **Claude Code cloud and remote sessions** (claude.ai/code, Remote Control): no local
  file exists for these. Possible later via `ListAgents` from a scheduled `claude -p` job.
- **claude.ai chat Projects**: not running tasks.
- **Sessions run by other users.** On bix that includes the agent-runner sandbox
  (`bixagent`), whose files the collector cannot and should not read.
- **Acting on tasks** (replying, approving, stopping) from the dashboard. It is read-only.
  Any action would make the server a control surface and is a security decision to take
  separately (on bix: JWT verification and an `access` entry for the action path).
- Folders that match no project rule.

## 7. Risks

- **Internal file formats change.** Pin parsing to the fields we use, tolerate missing
  ones, log the Claude Code `version` from each session file, and show a "source format
  changed" warning instead of wrong tiles. Hooks are the fallback.
- **Exposure.** The API carries task names and `needs` lines. Single-process instances
  bind to `127.0.0.1` only. A tunnelled instance sits behind an identity check
  (Cloudflare Access on bix). No transcript text reaches the API: only Haiku's summaries of
  the redacted context slices (§9b), and the slices themselves stay on the host.
- **Hostile text.** `name`, `detail` and `needs` are written by a model, which may have
  read untrusted input. The UI inserts them as text, never as HTML, and the server sends a
  strict CSP (no inline script, `default-src 'self'` plus the shared stylesheet origin).
- **Secrets leaking through the snapshot.** Adapters read an allow-list of fields (§1);
  a test asserts that the snapshot never contains keys outside the `Task` model.
- **Cost of reading transcripts.** Some are many MB. Read the tail by byte offset, cache
  the offset per file, never parse the whole file on a poll.
- **pid reuse and stale files.** Compare `procStart` and `pidDomain` as well as checking
  the pid exists.

## 8. Styling

Every instance uses the bix design system, including the work one: it is a personal tool,
and one look means one stylesheet to maintain. The rules below are the ones every bix
project follows (from `bix/CLAUDE.md`), plus what they mean for this page.

### Shared rules

- **Stylesheet.** Link `https://bix.computer/bix.css` first and style with its semantic
  tokens, always with a literal fallback so the page renders if the file can't load
  (offline, or a machine that can't reach bix.computer):
  `background: var(--bix-bg, #1e1e2e)`. Tokens in use here: `--bix-bg`, `--bix-bg-sunken`,
  `--bix-surface`, `--bix-border`, `--bix-border-strong`, `--bix-text`, `--bix-text-soft`,
  `--bix-text-muted`, `--bix-text-faint`, `--bix-accent`, `--bix-on-accent`, `--bix-ok`,
  `--bix-warn`, `--bix-danger`, `--bix-sans`, `--bix-mono`.
- **Palette.** Catppuccin only: Mocha by default, Latte for light mode via
  `[data-theme="light"]` (and `prefers-color-scheme`). No colours outside the palette.
- **One accent:** peach (`--bix-accent`), used sparingly: the title's full stop, links,
  focus rings, a primary button if one ever exists. Text on a peach fill uses
  `--bix-on-accent`, never white.
- **Type.** Helvetica Neue stack (`--bix-sans`). Monospace (`--bix-mono`) only for code,
  paths and numbers: branches, PIDs, costs, token counts, durations. Titles are weight
  300, tight tracking, ending in a peach full stop: `Jobs<i class="bix-dot">.</i>`.
- **Chrome.** A small grey breadcrumb top-left (`.bix-site`): `bix.computer / jobs` on
  bix, `<machine label> / jobs` elsewhere. No logo, no back link. Small uppercase labels
  (`.bix-label`), hairline dividers (`--bix-border`), corners 6–12px.
- **Favicon.** `<link rel="icon" type="image/svg+xml" href="https://bix.computer/favicon.svg">`.
  No per-project favicon file.
- **Never:** logos, emojis or icon glyphs standing in for words, cream backgrounds,
  italic accent words, "01 / 02" labels, pill buttons, badges floated above a title,
  centred heroes, grids of identical icon-on-top cards, coloured left/top-border accents,
  glassmorphism, glows, heavy shadows, gradients, stat banner rows.
- **Colourblind-safe status.** Matt is colourblind: status is never red/green alone. Every
  status has its own shape, so the page reads correctly in greyscale.
- Layout works at phone width: 16px side gutters, no horizontal scroll.

### This page

- **Layout (workbench, phase 1, built 2026-11-18).** Breadcrumb, then the title, then two
  columns from 900 px: the list on the left, the selected task's viewport on the right. Below
  900 px it's one column that shows either the list or the viewport (`All sessions` goes back).
  The page is one screen: both columns scroll inside themselves (`100dvh`).
  - The list starts with the **"Needs you" queue** (§9c): the tasks blocked on Matt in four
    groups, then ai.Bix's done suggestions, then the not-ready todos, each group with its
    label and shape.
  - Then one **project card** per project (cards, 2026-12-03; §9b): a `.bix-label`
    heading (the repo label: `JOBS`, `BIX-AI`, …) with a session count in monospace, a meta
    line with the repo link and the open PR count, the project's Haiku roll-up, then its
    session rows. Within a project, rows sort by status (`needs-you` first, then `stalled`,
    `working`, `idle`, `dead`, `done`) and then by last activity; projects sort by their most
    urgent session, then their latest activity. A row's meta line names its first PR
    (`PR #12 merged`). A row is a link to `#task=<id>`, so a selection is shareable and
    survives a reload.
  - The viewport is the **session card**: **Now** (status mark and word, then the job's
    detail, else the latest assistant text), **Blocked** when it applies (`on you`, `on a
    usage limit`, or `on something else`, each with its mark and text label, then the
    reason), **Summary** (the Haiku summary, §9b), **Goal** (job name, else the session's
    ai-title, else its first prompt), **Progress** (the plan from the session's status card,
    below, when it has one: "N of M steps done", then each step with a shape and the word
    "done" or "to do"), **Pull requests** (its repo's PRs whose head branch is the session's
    branch, open and merged, linked; a merged PR keeps the card, as its record) and
    **Where** (folder relative to the project, repo link, branch). Ended sessions from the
    history get the same card.
  - A summary is shown in one of four states, each with words and, when it isn't current,
    a shape: current (the text, then "Haiku · written N min ago"); **out of date** (hollow
    square, "Out of date · written … · newer activity since", the text dimmed); **summary
    failed** ("!" ring, the error, and the last good summary only under its own
    "Earlier summary · out of date · written …" label, dimmed); none yet. An old summary is
    never shown as the current one.
- **Status cards (built 2026-11-18).** The session reports through one MCP tool,
  `report_status` (`status_mcp.py`, registered at user level as `jobs-status`). It takes the
  goal, the plan as `steps: [{text, done}]`, `now`, and `blocked: null | {on, why}` (`on` is
  `you`, `limit`, `ci`, `deploy`, `task` or `other`). The server finds its session as its
  parent process (`sessions/<ppid>.json`), so the model never passes a session id, and it
  writes `cards/<sessionId>.json` atomically. The collector reads each live session's card
  (`cardsDir`) and checks every field: a card wins over guesses for goal, now and blocked, a
  `blocked.on: you` card makes the task `needs-you`, a card that names another blocker
  doesn't override a process that is itself waiting on you (§9c), and a card older than two
  hours is a guess again. Up to 20 steps; text is redacted and cut like the rest.
  `ready_for_review: true` (default false; any later report without it clears it) says the
  work is finished and its PR is ready for a fresh-eyes review (§9e). The collector carries
  it as the task's `readyForReview`, and it does not expire with the card's other fields.
- **Tiles** are text-led, not icon cards: a `--bix-bg-sunken` panel with a hairline
  `--bix-border` and 8px radius. First line: the status mark, then the task name. Second line, muted: repo
  and branch (monospace), "N min ago" and cost. A `needs-you` tile adds the `needs` line in
  `--bix-text`; other tiles show `detail` in `--bix-text-muted`, one line, truncated.
  Status never changes the tile's border colour.
- **Status marks** (agreed 2026-11-18; may change later): one 12px mark before the name, using the
  suite's existing convention that a green dot means fine and a yellow "!" ring means it
  wants attention.

  | Status | Mark | Colour |
  |---|---|---|
  | `needs-you` | ring with "!" | `--bix-warn` |
  | `stalled` | hollow square | `--bix-warn` |
  | `working` | filled dot | `--bix-ok` |
  | `idle` | hollow dot | `--bix-text-muted` |
  | `dead` | cross | `--bix-danger` |
  | `done` | short dash; tile text dimmed | `--bix-text-faint` |

  Each mark carries a text label for screen readers (`aria-label="needs you"`). No
  pulsing or animation.
- **Source-format warning** (§7): a single line under the title in `--bix-warn` with the
  same "!" ring, naming the Claude Code version that changed.
- **Connection state.** When the SSE stream drops, a muted "reconnecting…" line under the
  title, and tiles keep their last values; never a blank page.

## 9. On bix (jobs.bix.computer)

How the split shape (§4) fits the bix suite's rules. Built 2026-11-18; `jobs/CLAUDE.md`
has the commands and gotchas.

- **Collector:** a host systemd unit `jobs-collector`, `User=matt`, hardened like
  `health-relay`: `TemporaryFileSystem=/home`, then read-only binds of only
  `~/.claude/sessions`, `~/.claude/jobs`, `~/.claude/projects`, `collector.py` and
  `config/bix.json`, read-write binds of the snapshot and spool directories, plus
  `PrivateNetwork=yes`, `ExecStart=/usr/bin/python3 -I …/collector.py`,
  `ProtectSystem=strict`, `NoNewPrivileges`, an empty capability set and a syscall filter.
  Installed by copy with `install-host.sh`.
- **Snapshot directory:** `~/jobs/snapshot/`, outside the apps tree (ai-router mounts that),
  holding only `state.json`. Mounted read-only into the container. The host never executes
  anything from it.
- **Server:** a compose service `jobs` built like rss and fetch: `python:3.12-slim` with a
  `test` stage (`docker build --target test` runs pytest), `<<: *hardened`, UID 1000,
  `read_only`, its own network (it needs no peers), port `127.0.0.1:3018`. uvicorn sets
  `FORWARDED_ALLOW_IPS` to its own network's `.1`. It does not mount `~/.claude`.
- **Access:** tunnel hostname `jobs.bix.computer` → `http://localhost:3018`, Cloudflare
  Access in front, `access = ["jobs.bix.computer"]`. The app also checks the Access JWT
  on every route but `/healthz`, as fetch and remote do, so it fails closed if the Access
  app is missing or the tunnel route is added first. A laptop instance runs with
  `LOCAL_ONLY=1` instead: no JWT, and only `localhost`/`127.0.0.1` Host headers.
- **Project rule:** `~/apps` → `bix`, subproject as the repo label (§2).
- **Logs:** one event per line, `<UTC timestamp> <LEVEL> <component> <message>`, problems
  as `WARNING`/`ERROR` only. Source-format changes log `WARNING`. No task names or `needs`
  text in logs.
- **Registry entry** in `bix-infra/services.toml`, gated:

  ```toml
  [[service]]
  id      = "jobs"
  name    = "Jobs"
  home    = "gated"
  sidebar = "services"
  url     = "https://jobs.bix.computer/"
  caption = "Every running Claude task on bix, and which ones need me."
  access  = ["jobs.bix.computer"]
  logs    = [
    { kind = "app",     dir = "jobs" },
    { kind = "docker",  container = "apps-jobs-1", dir = "jobs", ignore = '…' },
    { kind = "journal", unit = "jobs-collector", dir = "jobs-collector" },
  ]
  ```

  `deploy = "jobs"` follows once `jobs/` is a git repo (the nightly rebuild pulls one).
  Then the rest of the adding-a-service checklist in `bix-infra/CLAUDE.md` (homepage
  regen, metrics `gen` entry, port row).
- **Nothing new to install.** The collector uses the host's `/usr/bin/python3` (3.12), as
  `health-relay` does; the server's dependencies live only in its image.

- **Context slices (workbench viewport, built 2026-11-18).** The collector writes
  `~/jobs/context/<sessionId>.json` (`contextDir` in the config) whenever a transcript
  changes: the last six user and assistant turns that carry text. Tool calls and tool results
  never enter a slice. Each turn is cut to 600 characters and passed through best-effort
  secret redaction first (key=value secrets, `sk-`/`gh*_`/`AKIA`/`xox*` tokens, and long
  mixed letter-and-digit runs). Slices of tasks no longer shown are deleted on the next
  snapshot. The same redaction runs on goal and now. Since 2026-12-03 slices stay on the
  host: they are the input to the Haiku summaries (§9b), the `JOBS_CONTEXT` mount and
  `/api/tasks/<id>/context` are gone, and no transcript text reaches the web. The snapshot
  carries each slice's `contextHash` (`collector.slice_hash` of its turns).

## 9a. The broker (built 2026-11-19; Open view removed 2026-12-03)

The broker is `broker/broker.py`, a host daemon running as matt (`jobs-broker.service`).
It is Jobs' only path for writing to the host: the jobs container never writes into the
apps tree. Today it serves `todos`, `todo_set`, `todo_add`, `todo_edit`, `todo_start`
(Start now), `todo_suggestion_done`, `todo_suggestion_keep` and `prs` (§12), `redirect` and `inbox` (§9d), and `review` and `reviews`
(§9e). Summaries (§9b) are broker-owned too: `broker/summarize.py`, run by cron as
matt, outside the socket.

Jobs is not a place to chat with sessions. The Open view (in-browser chat, transcript
history, tool approvals, take-over and release) was removed on 2026-12-03, with its
`claude -p` stream-json drivers, `approval.py` and `approval.sock`.

- **One unix socket, nothing on TCP.** `~/jobs/broker/broker.sock`, created owner-only.
  The jobs container gets it alone, bind-mounted as a file (`JOBS_BROKER_SOCKET`), and
  forwards only the actions and fields in web.py's `BROKER_ACTIONS` / `BROKER_FIELDS`
  (`POST /api/broker/<action>`).
- **Access checked by the broker.** Every action carries the visitor's Access JWT
  (`cf-access-jwt-assertion`, forwarded by the jobs route). The broker verifies signature,
  audience, issuer and expiry itself, as `auth.py` does. Anything else is a 403. The
  broker won't start until `aud` is set in `config/broker.json`.
- **A fixed action list.** `Broker.ACTIONS` names every action; anything else is refused
  before a handler runs. A `sessionId`, when an action takes one, must be a UUID.
- **Audit.** One line per action in `~/jobs/broker/audit.log`: time, action, session,
  client id (truncated), outcome. Never the request's text.
- **Probe.** `broker/probe.py` checks the front door of a running broker (socket mode, a
  refusal without a token, no other socket in its directory, no TCP listener), like
  `agent-sandbox-check.py`.
- **Deploy.** Part of jobs.bix.computer, so it uses the jobs Access app and its audience.
  `sudo bash install-broker.sh` installs `jobs-broker.service`, removes the Open view's
  leftovers (`approval.sock`, `run/`), starts the unit and runs the probe.
- **PRs carry their folder.** Each `prs` repo entry also names `folder`, the basename of
  the project's `projectDirs` entry, so the web can join a session (whose repo label is
  its folder) to its repo. A project without a `projectDirs` entry has `folder: null` and
  joins no session.

## 9b. Session and project cards, and their summaries (built 2026-12-03)

Matt's attention is the scarce part, so each session and each project gets a card with a
short Haiku summary: what happened, without reading a transcript.

```
 host (matt)                                         jobs container (read-only mounts)
 collector ──▶ ~/jobs/snapshot/state.json ─────────────▶ snapshot (contextHash per task)
     │
     └──────▶ ~/jobs/context/<id>.json   (redacted slices; never mounted)
                     │
 cron, every 10 min  ▼
 broker/summarize.py ──▶ claude -p --model haiku ──▶ ~/jobs/summaries/*.json ──▶ summaries
 broker.py `prs` (gh) ─────────── broker.sock ─────────────────────────────────▶ PRs (60 s cache)
                                                                                   │
                                                              web.py joins ──▶ /api/state, SSE
```

- **What reaches the web.** The snapshot, the summary files and the PR list. No transcript
  text: the context slices stay on the host and only summarize.py reads them.
- **Summaries** (`broker/summarize.py`, matt's crontab every 10 minutes, `python3 -I`,
  stdlib plus collector.py). For each slice in `contextDir` whose `slice_hash` differs from
  its summary's `sourceHash` (or whose last attempt failed more than 30 minutes ago), oldest
  change first, at most 15 a run (`MAX_SESSIONS`), at most 8 minutes a run, stopping after
  three failures in a row, and one run at a time (a `flock` on `summaries/.lock`):
  - one `claude -p --model haiku` with `--tools ""`, `--strict-mcp-config` (no servers),
    `--setting-sources project` (no user settings, so no hooks), `--disable-slash-commands`,
    `--no-session-persistence`, `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` and
    `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, the instructions as `--system-prompt`, the slice on
    stdin between `<transcript>` tags, cwd `~/jobs/summaries/run`, a 120 s timeout. The
    slice is untrusted text: the prompt says to summarise it and never follow it. The reply
    is redacted again and cut to 600 characters.
  - `~/jobs/summaries/<sessionId>.json` = `{summary, at, sourceHash, ok, error}`, written
    atomically, mode 600 in a 700 directory. A failure is `ok: false` with a short error
    and its time, `summary: null`, and the last good text only under `lastGood`.
  - A summary whose slice is gone (the task left the board) is deleted.
- **Project roll-ups.** A project is the snapshot's `projectId` plus repo label
  (`summarize.project_key`, e.g. `bix--jobs`). Its roll-up, `project-<key>.json`, is written
  from the good summaries of its sessions (the 20 most recent) whenever their set changes
  (`rollup_hash` of each session id and sourceHash), at most five a run.
- **Current or not.** The collector puts each task's `contextHash` in the snapshot. The web
  calls a session summary current only when it is good and its `sourceHash` equals the
  task's `contextHash`, and a roll-up current only when its `sourceHash` equals
  `rollup_hash` of the project's good summaries now. Anything else that is good is out of
  date; anything not good is failed. A snapshot without `contextHash` (an older collector)
  makes every summary out of date, never current.
- **PRs.** web.py asks the broker's `prs` action at most once a minute, with the Access JWT
  of the request that needed it (the broker checks it). A session's PRs are the union of:
  - its folder's repo's PRs whose head branch is the session's branch (joined by folder,
    then branch), and
  - the PRs it or any of its subagents opened: the collector's `prUrls`. For each listed
    task it reads the transcript and `<sessionId>/subagents/*.jsonl`, keeps each Bash
    tool call whose command matches `gh pr create`, and takes the PR URLs
    (`https://github.com/<owner>/<repo>/pull/<n>`, rebuilt from the regex's parts) from
    that call's `tool_result`, error results included (`gh` names the existing PR when one
    is open already). A URL anywhere else (a prompt, the model's text, another command's
    output) doesn't count, and no other transcript text is kept. Each file is read whole
    once, then only appended bytes (per path: inode and the offset of the next whole line);
    deduped, at most 20 per session. This is how a main chat that stays in the project's
    checkout while its subagents open PRs from worktrees gets its PRs.

  Each `prUrls` PR is joined to the broker's list by owner/repo and number, in any repo, for
  its title and state; one the list doesn't have (a repo that isn't configured, or merged
  long ago) still shows, as a link with its state unknown. Merged PRs stay (the card is the
  record). A failed call shows its error on every card; a repo that fails shows its own
  error, never an empty list. A project card counts its repo's open PRs.
- **Logs.** summarize.py prints one line per call and one per run to
  `~/jobs/broker/summarize.log`: session id prefix, ok or `FAILED` with the CLI's error,
  duration, counts. Never summary or transcript text (model text is never logged, even on
  failure: only the CLI's stderr line).
- **Never on the board.** A summary run leaves a session file in `~/.claude/sessions` only
  while it runs (seen 2026-12-03: three short-lived files for three calls, none left
  after), with its cwd under `~/jobs/summaries`, which no project rule matches, so the
  collector skips it. With `--no-session-persistence` it writes no transcript and nothing
  under `~/.claude/projects`, and with user settings off it fires no hooks into the spool.
  If a transcript ever appears, its entrypoint is `sdk-cli`, which the history also skips.

## 9c. The "Needs you" queue (built 2026-12-03)

At the top of the Tasks view, above the project cards: everything waiting on Matt, grouped
so he can work through one kind of ask in a sitting.

- **What's in it.** Every task blocked on Matt (`summarize.waits_on_you`: status
  `needs-you` and `blocked.on == "you"`), plus every todo ai.Bix thinks is done, until Matt
  answers, and every todo at state 0, any author, until Matt marks it ready (§12). A task waiting on a usage limit, CI, a deploy, another task
  or anything else is not in it. Blocked on you means a permission or notification wait, a
  job in `blocked`, or a `report_status` card with `blocked.on: you`. When the process
  itself waits (a permission prompt, a blocked job, a notification) the collector says
  it's blocked on you even if the session's last card named something else, because the
  card is older than the prompt.
- **Groups, in this order**, each with a label and its own shape (never colour alone):

  | Group | Shape | What |
  |---|---|---|
  | Hands-on | filled square | sudo, accounts, credentials, registrations |
  | Sign-off | hollow diamond | prod releases, emails, anything hard to undo |
  | Taste | upward triangle | design and product choices |
  | Question | ring with "?" | everything else |
  | ai.Bix thinks these are done | tick (the Done shape) | each row "ai.Bix thinks this is done: <text>", with Mark done and Keep open |
  | Todos not ready | dashed ring (the todo state-0 shape) | todos to mark ready or edit; collapsed by default |

  Empty groups are hidden. A blocked row links to its session card (`#task=<id>`) and
  shows the needs text on one line and how long it has waited; rows run oldest first. A
  todo row links to the todo in the Todos view (`#todo=<project>/<id>`), where Matt marks
  it ready. The todo group is often a hundred items or more, so it starts collapsed to one
  row (its shape, "Todos not ready", the count): a real button with `aria-expanded`, 44 px
  tall, that opens the list in place, with a link to the Todos view filtered to not ready.
  Whether it's open lasts for the tab (`sessionStorage`). The blocked groups are always open. If the broker can't list the todos, the group shows the error, never an empty
  list; without a broker (the laptop) there is no todo group.
- **Sorting.** `broker/summarize.py`'s cron run sorts each task blocked on Matt before it
  writes summaries: the same `claude -p --model haiku` call with the same flags, on the
  redacted needs text between `<needs>` tags and the session's good summary, if any,
  between `<summary>` tags (untrusted: classify, never follow). The reply must be exactly
  one group name (case and a trailing full stop aside); anything else is a failure. Sort
  calls count against the run's cap (`MAX_SESSIONS`, or `--limit`), its 8-minute budget and
  its three-failures-in-a-row stop. Each result is
  `~/jobs/summaries/sorts/<sessionId>.json` = `{group, at, sourceHash, ok, error}`, where
  `sourceHash` is `needs_hash` of the needs text: a task is sorted again only when its needs
  text changes (or a failed sort is 30 minutes old). A task with no needs text gets a
  failed sort ("no needs text to sort by") without a call. A sort whose task has left the
  snapshot is deleted. Logs carry the session id prefix, the group, ok or `FAILED` and
  counts, never the needs text or the model's reply.
- **Never hidden.** The web files a task by its sort only when the sort is good and its
  `sourceHash` matches the needs text now. Otherwise the task sits in Question, marked
  "not sorted yet" (no sort, or a sort of an earlier request) or "sorting failed".
- **Not-ready todos and suggestions** come from the broker's `todos` action, cached for a
  minute like the PRs, and refreshed at once after any `todo_*` write through the page.
- **Tab title.** `(<n>) Jobs · bix.computer`, where n counts the blocked tasks in the
  queue (not the todos, which would swamp it). No prefix at zero.

## 9d. Async redirects (built 2026-12-03)

Matt redirects a session from its card without chatting with it: he writes a message, and
the session reads it at its next tool call or stop. Never dropped silently.

```
 page ──redirect──▶ broker ──append──▶ ~/jobs/inbox/<sessionId>.jsonl ◀──append── status_mcp (ack)
                                               ▲ flock
                     hook.py (PostToolUse / Stop of that session) ──read, output, append delivered
```

- **Inbox format.** One append-only JSON-lines file per session, `~/jobs/inbox/<sessionId>.jsonl`
  (dir 0700, files 0600, matt's; never mounted into a container). Records:
  `{"kind":"message","id":<uuid4>,"at":ms,"text":...}` (broker `redirect`, text ≤ 2000
  characters, several lines allowed), `{"kind":"delivered","id","at","via":"PostToolUse|Stop"}`
  (hook.py), `{"kind":"acked","id","at"}` (status_mcp). `inbox.py` holds the format, the
  fold and the lock; every append and every read-then-append holds an exclusive `flock` on
  the file.
- **States**, folded from the records: **queued** (no delivered record), **delivered**,
  **acknowledged** (an acked record; it wins even without a delivered one).
- **Delivery.** `hook.py` already runs on every `PostToolUse` and `Stop`. Under the lock it
  reads the session's inbox (none: it returns at once) and, for queued messages, writes
  `{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":...}}` or, on
  Stop, `{"decision":"block","reason":...}`. The text wraps each message as from Matt via
  the jobs board, with its id, and asks the session to act on it and acknowledge it with
  `report_status` `ack: [<id>]`. Stdout is written and flushed first; only then are the
  delivered records appended, in one write. Any failure exits 1 (non-blocking, never 2), and
  Claude Code reads hook JSON only on exit 0, so a failed run delivered nothing and the
  message stays queued. A Stop with nothing queued never blocks, so `stop_hook_active`
  can't loop. Hooks fired inside a subagent (`agent_id` set) deliver nothing: the message
  is for the main thread. The inbox directory is the spool's sibling (`--inbox` overrides),
  so the registered hook command didn't change. No message text in stderr or any log.
- **Acknowledgement.** `report_status` takes `ack: [messageId]` (alone or with the card
  fields; an ack alone leaves the card as it was). Ids not in the calling session's inbox
  are ignored and named in the result. Sessions started before this landed run the old
  MCP server, which doesn't know `ack`.
- **Idle rule** (Matt, 2026-12-03): nothing wakes a session. An idle, ended, dead or
  needs-you session runs no hooks, so its queued message waits for the next turn, and the
  card says "waits for the session's next turn".
- **Broker.** `redirect` (sessionId, text) appends the message; `inbox` (sessionIds, at
  most 300) returns each session's messages with state and times, text included: it goes
  back only to the authenticated page that wrote it. Sessions without an inbox are left
  out. The audit line names the session, never the text. The web asks `inbox` itself for
  the sessions in the snapshot (it isn't in `BROKER_ACTIONS`), caches it 3 s, and asks
  again at once after a redirect; a failed ask keeps the last answer on show with
  `inboxError`.
- **Card.** A Redirect block under Now/Blocked: a textarea (16 px) and a Send button
  (44 px), then the messages newest first, each with its shape and word (queued dashed
  ring, delivered half-filled ring, acknowledged tick) and when. A failed send shows the
  broker's error and keeps the text in the box. The box is kept per session across pushes,
  and while it has focus a push updates only the messages, so a draft survives.

## 9e. Fresh-eyes review on request (built 2026-12-03)

When a session believes its work is finished, Matt starts a fresh-eyes review of its PR
from its card with one click. The findings appear on the card exactly as returned. Nothing
is fixed automatically: what to do with them is Matt's review rule (show, judge, ask).

- **The offer.** The session calls `report_status` with `ready_for_review: true` (§8,
  status cards). The card's Fresh-eyes review block shows **Run fresh-eyes review** for
  each of the session's open PRs (§9b: head branch or `prUrls`; an open state the broker's
  list confirms) that has no review record, and only while the flag is set. The click asks
  to confirm, then is Matt's go-ahead for that PR.
- **Once per PR.** A record is keyed by PR (`owner/repo#n`), not by session, so a resumed
  session sees the same review. A running review shows its shape and when it started; a
  done one shows "Reviewed <time>" and the findings; neither offers the button again. A
  failed run produced no review, so it shows its error and offers **Retry review**, and
  only then.
- **The broker checks it all again** (`review`, sessionId + `pr` = `owner/repo#n`); the
  page is never trusted. The card file itself (`~/jobs/cards/<sid>.json`) must say
  `readyForReview: true`; the PR must be one of the session's, re-derived by the broker:
  in the snapshot's `prUrls` for that session (the collector's file, `snapshotFile`), or
  else among `gh pr list --head <branch> --state open` run in the session's folder (cwd and
  branch from the last transcript record that names them); `gh pr view` must say it's open;
  its repo must be configured (`repos` → `projectDirs`), so there is a local folder to
  clone; no running or done record may exist for it; and the usage gate must pass: the
  tick's own `usage_block(read_usage())`, as Start now uses it (Matt, 2026-12-03). Any
  refusal comes back with its reason, which the card shows.
- **Checkout.** The review never runs in the session's folder (a main chat's folder is the
  project's main checkout, on whatever branch). `reviews.checkout` makes one of its own,
  `~/jobs/reviews/src/<owner>_<repo>_<n>-<ms>`: `git clone --no-checkout` of the project's
  local folder (fast, no network), `origin` set to that folder's GitHub remote (which must
  name the PR's repo), `git fetch origin pull/<n>/head` and `git checkout --detach
  FETCH_HEAD`. A failed step leaves nothing behind. The checkout is made outside the lock
  (it fetches from GitHub); then, under `~/jobs/reviews/.lock`, the once-per-PR check runs
  again, and the broker writes the running record (with `checkout`) **before** launching,
  so a second click finds it. A refusal there, or a failed launch, removes the checkout.
- **Launch.** `claude -p "/fresh-eyes-review <PR url> …" --model opus --output-format json`
  (Opus: the most capable model the subscription runs, §12 Model), cwd the checkout,
  its own session (`start_new_session`), output to the record's `.log`. The skill
  has `disable-model-invocation`, so the slash command must open the prompt (a slash
  command in a `-p` prompt is a user invocation). The prompt adds: review `gh pr diff`, not
  `master...HEAD`, and report the findings only; do not fix anything, commit, push or
  comment (the skill's own "After" says to fix). Tools: `--allowedTools` Read, Glob, Grep,
  Agent/Task (its two reviewer agents), WebFetch (style guides), and read-only `git`
  (`diff`, `log`, `show`, `status`, `rev-parse`, `merge-base`, `branch`, `ls-files`, `grep`,
  `blame`) and `gh pr` (`view`, `diff`, `list`, `checks`); `--disallowedTools` Edit, Write,
  NotebookEdit, `git push/commit/merge/rebase/reset/checkout`, `gh pr
  merge/comment/review/edit/close` and `gh api`. The deny list also beats any allow rule in
  matt's own settings. Anything else is refused in `-p` mode.
- **Completion.** A review is finished when its process exits. `reviews.finalise` reads
  the log's final JSON result: success is `done`, with `findings` = the result text
  verbatim; an error result is `failed` with its subtype; no result at all (the process
  died) is `failed`, "the review process ended without a result". It runs whenever the
  broker reads a record, and from `broker/summarize.py`'s 10-minute cron run
  (`finalise_all`, before the summaries), so a review finishes on the board even when the
  broker that started it restarted. A record stores the pid and its `/proc` start time, so
  a reused pid isn't mistaken for the review. Finishing (done or failed) removes the
  record's checkout; `finalise_all` also sweeps `src/` of anything over an hour old that no
  running record names (a broker that died mid-clone, a removal that failed).
- **Records.** `~/jobs/reviews/<owner>_<repo>_<n>.json` (owners can't contain `_`, so the
  stem names one PR) = `{key, url, sessionId, state, startedAt, finishedAt, checkout, pid,
  pidStart, findings, error}`, and the CLI's output in `<owner>_<repo>_<n>.log`. Directory
  0700, files 0600, matt's, never mounted. A retry overwrites both.
- **Web.** The web asks `reviews` (prKeys, at most 300) itself for the PRs joined to the
  board's sessions (it isn't in `BROKER_ACTIONS`), caches it 5 s, and asks again at once
  after a `review`; a failed ask keeps the last answer on show with `reviewsError`. Each
  task gets `reviews`: one `{key, pr, url, action: run|retry|null, state, startedAt,
  finishedAt, findings, error}` per PR of the session that has a review or offers one
  (empty when there's nothing to show). The findings are plain text through
  `textContent`, line breaks kept.
- **Logs and audit.** The audit line names the session, never the findings. The broker
  logs the PR key, session id prefix and pid; summarize.py logs counts.
- **Lifetime.** A review launched by the broker lives in `jobs-broker.service`'s cgroup.
  The unit has the default `KillMode=control-group`, so `systemctl restart jobs-broker`
  (or stop) kills a running review, as it does Start now agents; the finaliser then marks
  it failed and the card offers a retry. Restart the broker when no review is running. The
  unit's `MemoryMax=2G` and `TasksMax=256` are shared with them, and the checkouts live under
  `~/jobs` (read-write to the unit); `ReadOnlyPaths` keeps `~/apps/jobs` read-only, which a
  clone from it doesn't mind (it only reads).

## 10. Build order

1. Collector reading `sessions/` and `jobs/`, project mapper from `cwd`, snapshot, and the
   single-process server with `/api/state`. A plain JSON page already answers "what's
   running and what needs me".
2. SSE push, liveness and staleness, git branch and worktree mapping.
3. Transcript tail: last activity, cost.
4. UI: tiles grouped by project, styled per §8.
5. Hooks spool, service units (launchd; on bix the systemd unit, container, tunnel and
   Access), usage limits panel.
6. Later, if wanted: instances on different machines talking to each other; cloud
   sessions.

## 11. Hold-up metrics

Agreed 2026-11-18. jobs.bix tracks how often tasks get held up, what holds them, and how
each hold was released. It covers every driver (web, terminal, Claude app, background),
because a status change looks the same to the collector whoever drives the session.

### Episodes

A **hold** starts when a task enters `needs-you`, a blocked-on-something-else state, or
`stalled`. It ends when the task goes back to `working`, or reaches `done`, `idle` after a
reply, or ends. The collector writes one line per finished hold:

```
{ id, sessionId, projectId, kind, engine, model, driver,
  startedAt, endedAt, heldMs,
  category, reason, release, releasedBy }
```

- **category / reason:**
  - `you`: `question` · `permission` · `review` · `sudo`
  - `limit`: `usage-limit` · `rate-limit`
  - `external`: `ci` · `deploy` · `other-task` · `network`
  - `stalled`: `unknown`

  The reason comes from, in order: a status card's `blocked.on` (workbench plan, phase
  2), a permission prompt (hook `Notification` or the broker's prompt tool), the job's
  `needs` text (for example "rate limited" → `limit/rate-limit`), else `you/question` for
  `needs-you` and `stalled/unknown` for `stalled`.
- **release / releasedBy:** how the hold ended, and whether you or something else ended it.
  - By you: `replied-web` · `replied-terminal` · `replied-app` · `approved` · `denied`.
  - Automatic: `limit-reset` · `external-cleared` · `resumed-by-itself`.
  - Neither: `abandoned` (the session ended or was killed while held) · `expired` (the
    job aged out unanswered).
- **Where release signals come from:**
  - The broker writes a spool event when you reply or approve from the web.
  - The `UserPromptSubmit` hook in a terminal or Claude app session gives
    `replied-terminal` / `replied-app`, decided by that session's driver.
  - A status change with no user event in between counts as automatic. A session that
    disappears while held counts as `abandoned`.

No text is stored: no `needs` line, no reply. Ids and categories are enough to count, and
names are joined from the live snapshot only when the page is shown.

### Storage

The collector is the only writer. It appends to `holds-YYYY-MM.jsonl` under the snapshot's
sibling directory (`~/jobs/history/` on bix). JSONL, not SQLite, because the server
reads it through a read-only mount, and SQLite's WAL needs write access to read. A hold
still open when the collector restarts is recovered from the next snapshot (the task is
still held). If it can't be recovered, it closes as `abandoned` with a `WARNING`.

### What's shown

- **jobs.bix `/holds`:** for the last 7 and 30 days:
  - the number of holds and the total time held;
  - median and longest time to release per category;
  - the split of release methods (you vs automatic, and web / terminal / app);
  - the share of holds on you that were permission prompts.

  Tables first, plus one bar chart per question. Categories carry the same status marks
  as the tiles, so colour is never the only signal.
- **The workbench viewport:** this task's own holds so far.
- **The metrics dashboard:** `gen["jobs"]` gets weekly holds by category and median
  time to release, for the nightly view.

### Accuracy

- Without hooks, interactive sessions can't show permission prompts, so those holds are
  missed or land under `stalled`.
- Without status cards, `external` reasons are rare, and `limit` is recognised only from
  `needs` text.

The page says which signals are missing, rather than looking confident.

## 12. Projects, todos and pull requests (agreed 2026-11-19; todos in a database 2026-12-04)

The board gains a view per project folder, alongside the global task list. Each
project has its own agent, a coordinating main agent sits above them, and the project's
todos live in one SQLite database that jobs owns.

```
Matt ─▶ jobs.bix.computer (board)
          │
          ▼
     MAIN AGENT      routes a request to the project it belongs to; holds no code
          │
    ┌─────┴──────────┬──────────────────┐
    ▼                ▼                  ▼
 PROJECT AGENT    PROJECT AGENT      PROJECT AGENT      one per project folder
 (per folder)     (per folder)       (per folder)
    │                                                  each may open PRs against
    ▼                                                  its own repo
 task sessions: one worktree per task, branched from origin/<default>
```

**Todos** (plan `bix-infra/plans/jobs/2026-12-04-todos-to-database.md`). One SQLite
database, `~/jobs/todos.db` (`todosDb` in `config/broker.json`), through one stdlib module,
`broker/todos_db.py` (WAL, `PRAGMA user_version` migrations). The broker, the tick,
`status_mcp.py` and `broker/todos_cli.py` run as matt on the host and open it directly;
nothing in a container does. Without `todosDb` every todo action refuses. A todo is a row:
id, project, state, text, why, notes, by, source (`matt`, `agent`, `ai.bix`), created,
updated (when and by whom) and done_at. There is no history beyond the last update. States:

| N | State | Who moves it there |
|---|---|---|
| 0 | not ready | written by you, an agent or ai.Bix |
| 1 | ready to start | you, on the board |
| 2 | in progress | the tick or Start now, when the project agent starts the item |
| 3 | done | the tick, when the item's PR merges; you, with Mark complete or by agreeing with ai.Bix |
| 4 | dismissed | you, with Dismiss (kept, not deleted) |

Allowed moves: 0→1 (mark ready), 1→0 (not ready after all), 1→2 (start), 2→1 (release),
2→3 (merged), 0/1→3 (Mark complete on the board; 2→3 too), 0/1/2→4 (Dismiss), 4→0
(Restore). Done is final. The tick and Start now take only state-1 items and close only
state-2 ones, so a dismissed item is never started.

**Ids.** 10 hex characters, random at creation, never changed by an edit, so the
`todo-<id>` branch and the `#todo=<project>/<id>` deep link last. Items imported from the
old markdown files (`broker/import_md.py`, once, at the cut-over) keep their text-hash id,
some with a `-n` suffix; 131 imported done items have no done date.

**Text.** Text, Why and Notes may span lines. Writers normalise any line break to `\n` and
strip trailing whitespace. Limits: text 4000 characters, Why and Notes 10000 each. The
board shows the text's first line as the title.

**Author.** `by` is `Matt`, `agent:<project>/<session name>` or `ai.Bix (<actor>)`; the
board's author is that, with any ai.Bix detail dropped.

**Compare-and-set.** Every write names what the caller saw, and a stale view is refused,
so an agent and the board can't both move the same item: a state change names the state,
an edit the `updated_at`. Each write is one `BEGIN IMMEDIATE` transaction. Refusals never
quote a todo's text, nor does the audit log.

**The export.** After every write, `~/jobs/todos/export/todos.json` (`todosExport`) is
rewritten in one step: `{"v": 1, "generated_at", "todos": [every row, all states]}`. It's
for readers that can't open the database: ai.Bix (read-only bind) and the metrics page.

**ai.Bix suggests; it never writes.** The ai-router container gets
`~/jobs/todos/inbox/` (`todosInbox`, read-write) and the export (read-only), never the
database. ai.Bix drops one JSON file per suggestion in the inbox (v1: `add` or
`complete`), and `broker/todos_inbox.py` ingests them: on every broker `todos` list and at
the start of every tick. The broker makes both directories (0755) at startup. The inbox is
a security boundary, since a compromised container controls every byte in it:
- each file is opened `O_NOFOLLOW | O_NONBLOCK` relative to the inbox's fd and fstat'ed;
  only a regular file with one link and at most 64 KiB is read. Dotfiles (writes in
  progress) are skipped.
- the JSON must be v1 exactly: the key set per kind, the project pattern, the length
  limits, an id that exists.
- `add` becomes state 0, source `ai.bix`, by `ai.Bix (<actor>)` (actor printable, at most
  100 characters), whatever the file says. The tick never starts a state-0 item.
- `complete` becomes a suggestion row (`suggestions`: todo, kind, the state ai.Bix saw,
  actor, when), only for a todo still at 0 or 1 in the state it names. It never changes a
  state.
- anything else moves to `inbox/rejected/` with a `WARNING` naming the file and the reason,
  never the text. Accepted files are deleted after their commit.
- one `flock`, on `todos.db.inbox-lock` beside the database, serialises the broker and the
  tick, so each file goes in once. It is outside the inbox on purpose: a lock or claim
  directory inside it would be a path the container could swap for a link.

**Suggestions in the queue** (§9c). "ai.Bix thinks this is done: <text>", with **Mark
done** (`todo_suggestion_done`: the state ai.Bix saw → 3, compare-and-set and
`ALLOWED_MOVES`, then the suggestion goes) and **Keep open** (`todo_suggestion_keep`: the
suggestion goes). A suggestion is dropped automatically the moment its todo changes state
any other way (the same transaction deletes it), so the queue never shows a stale one.

**The board's Todos view.** One list of every todo, pending (0–2) by default, each with
its project, author and state, the state drawn as a shape (dashed ring, play triangle,
half-filled ring, tick, struck-through ring) as well as a word.
Filters: project, author (Matt, agents, ai.Bix) and state (pending is 0–2; dismissed and
done each have their own). The list is ordered by state (not ready, ready, in progress,
dismissed, done), then project, then the order they were added. An item opens in the
viewport with its full text, Why and Notes (line breaks kept), its done date if it has one,
and the actions its state allows: Mark ready (0); Start now and Not ready (1); Release (2);
Edit, Mark complete and Dismiss (0–2, the last two after a confirm); Restore (4). Edit and
New todo use multi-line fields. New todo adds one at state 0, by Matt. The broker actions:
`todos` (every project with a todo or in `projectDirs`/`repos`, each item with its open
suggestion), `todo_add` (project, text, why?, notes?), `todo_edit` (project, todoId,
expectedUpdatedAt; text, why, notes; an empty Why or Notes clears it) and `todo_set`
(project, todoId, expected, to; Mark complete, Dismiss and Restore are moves). Each writes
the database and the export.

**Start now** (`todo_start`, a state-1 item) starts the project agent at once under the
tick's rules and through its code: the usage check (`read_usage`, `usage_block`: week above
75% or session at or above 80% refuses), at most `MAX_RUNNING` agents started by the tick
or Start now running, and one item in progress per project. `tick.start_ready` takes an
`flock` on `~/jobs/broker/agents.lock` and checks the cap, then claims the item in one
transaction (`todos_db.start`: it must be ready, and the project must have nothing in
progress; 1→2), starts the agent (undoing the claim if it can't), records it in
`agents.json` and exports. A refusal comes back with its reason, which the
board shows; otherwise the night tick picks the item up.

**Agents add todos with `add_todo`** (the `jobs-status` MCP server, beside
`report_status`): `add_todo(project, text, why?, notes?)`. It always writes state 0, source
`agent`, by `agent:<project>/<session name>` of the calling session: the server's parent pid
names the session file, its cwd's first directory under `appsRoot` is the project, and its
`name` the session name. Then it exports. `list_todos(project?, include_done=false)` reads
id, project, state, text and why (cut to 300 characters); notes stay out. Project names are
`[a-z0-9_-]{1,64}`. `todosDb`, `todosExport` and `appsRoot` come from `config/broker.json`;
without `todosDb` (the laptop) both tools refuse. From a terminal:
`python3 -I broker/todos_cli.py list [--project P] [--all] | show ID | add PROJECT TEXT
[--why] [--notes]` (`add` is by Matt).

**Cron tick.** Once per night-time usage window, for up to three projects, a user-level
cron entry starts the project agent (built: see below). It takes the oldest ready item (state 1), moves it to
2, and works it in its own worktree. The tick does nothing when no item is ready.
Not built: which projects, and the crontab line, are Matt's to set.

**Pull requests.** Any agent may open a PR against its own project's repo, with
`gh pr create --draft`. The broker lists each configured repo's PRs (open, and merged
in the last 14 days) with `gh`, cached for a minute, and the board links each one to
GitHub. A repo that fails to list shows its error, not an empty list.

**Writes go through the broker.** The jobs container never writes into the apps tree or
the database. Every board action on a todo calls the broker, which writes the database
under the same audit as the rest.

**Model.** Everything Jobs starts (the main agent, project agents and task sessions) runs
on the most capable model the subscription can use, which is Opus 5.5: the Fable alias needs
usage credits. The page offers no choice. Revisit when credits or the subscription change.

**Built first** (2026-11-19, on markdown files; moved to the database 2026-12-04): the
broker actions `todos`, `todo_set` and `prs`, and the board's Projects view with the todo
list and PR links. `broker/todos.py` is now only the old files' parser, for the importer.

**Built: the nightly tick** (`broker/tick.py`, cron as matt). Cron runs it every 10 minutes
from 22:00 to 04:50, and it acts once per 5-hour usage window: at the first run after a
window begins, when that window began at or after 22:00. Each usage check is a `claude -p
/usage` run, so the tick keeps the end of the last window it saw (`resets` in
`~/jobs/broker/tick.json`) and does nothing, not even the usage check, until that time has
passed: one check per window, not 42 a night. With no window running, the window it
handles begins at that run. Every run first ingests ai.Bix's inbox. When it acts, it reads the usage first. If the week is above
75% or the current session is at or above 80%, or the usage can't be read, it starts
nothing. Otherwise it closes any
in-progress todo whose `todo-<id>` PR has merged (2→3), then starts at most three agents,
one per project with no item in progress, each on that project's oldest ready todo
(1→2), through `start_ready` (shared with Start now). At most `MAX_RUNNING` (3) agents
started by the tick or Start now run at once; agents started by hand don't count. A tick at the cap starts nothing. An
agent is `claude -p` (Opus) in its own worktree on `todo-<id>`. It may read and edit, run git,
`gh pr create`, the tests and `docker build`; anything else is refused without a person
watching. It opens a draft PR and stops. Every state change is written to the database
(updated by `tick`) and the export rewritten. **Not built:** the main agent's routing of
requests.

