# Plan: jobs as an attention-first status board (agreed 2026-12-03)

Agents are no longer the slowest part of the work; Matt's attention is. Jobs spends that
attention well: it shows what happened, what needs Matt and what is ready to start, and it
lets him redirect work asynchronously. It is not a place to chat with sessions.

Design reference: `DESIGN.md` (kept current as pieces land), `CLAUDE.md`, and the suite
rules in `/home/matt/apps/CLAUDE.md` (design system, security, logging, colourblind shapes).

**Done when** every piece below is merged into `main` and deployed, `DESIGN.md` and
`CLAUDE.md` describe the new shape, and Matt has one **Needs sudo** list for the unit
restarts and reinstalls. One PR per piece (piece 3 also needs one PR each in `bix-ai` and
`bix-infra`). Pieces 1 and 2 run in parallel; the rest follow in order.

## 1. Show every session from the last 14 days (bug fixes)

- History source: `projects/*/*.jsonl` changed in the last 14 days whose `entrypoint` is
  `cli`, each added as an ended task (`Transcripts.read` fills in the details). This leaves
  out `claude -p` runs (`sdk-cli`: the broker, the tick, summaries) and claude.ai/code cloud
  sessions. `--once` sessions are left out too.
- One retention rule replaces `doneHideMinutes` and the 7-day `jobMaxAgeHours`: an ended
  task stays listed until it has been idle for 14 days. **A merged PR does not remove it**:
  the card keeps it as a record and shows it as merged (Matt, 2026-12-03). PR state comes
  from the broker's `prs` action, joined in by the web; the collector stays offline.
- Job ↔ session matching reads `jobId` (and `parkedJobId`) from session files and matches
  on it in `snapshot()`, so a resumed session keeps its job's name and state.
- `_status`: a `done` job never hides a live process.
- The ~42 `claude -p` runs a night in `-home-matt-apps-jobs` are the tick: cron fires every
  10 minutes from 22:00 to 04:50 (42 runs) and each run calls `claude -p /usage` before it
  checks whether the window is due. Fix: remember the window's reset time and skip the
  usage check until it has passed. Correct DESIGN §12, which still says "daily at 22:30".

## 2. Remove the Open view

- Delete the in-browser chat, transcript history UI, tool approvals, take_over and release
  flows: `broker/approval.py`, `approval.sock`, the `start`, `send`, `events`, `approve`,
  `stop`, `release` and `take_over` actions, and their tests.
- The broker stays Jobs' only path for writing to the host (todo writes, redirects, Start
  now, fresh-eyes, summaries), with its socket model, JWT check and audit log.
- Update `probe.py` and `install-broker.sh` to match.

## 3. Todos: one list across projects, with author and "ready to start"

- One list of every pending item in `bix-infra/todos/*.md` (not GUIDE.md or ALL.md), each
  with a **source** tag (project file), **author** and state. Filters: project, author, state.
- States: 0 not ready, 1 ready to start, 2 in progress, 3 done. No migration: no item is at
  1 or 2 today (Matt, 2026-12-03).
- Author is a continuation line `**By:** Matt | agent:<project>/<session name> | ai.Bix`.
  Missing or unclear means Matt.
- On the board Matt can create an item, open it, edit its text and Why/Notes, and mark it
  ready. Every write goes through the broker and is compare-and-set; an edit names the old
  id and old text, because the id is derived from the text.
- Agents add items with `add_todo(project, text, why?, notes?)` beside `report_status`. It
  always writes state 0 and sets `By` from the calling session. `bix-infra/todos/GUIDE.md`
  and ai.Bix's `add_todo` write `By` too.
- **Start now** on a ready item starts the project agent at once under the tick's rules:
  usage limits, `MAX_RUNNING`, one item in progress per project. Otherwise the night tick
  picks it up.

## 4. A card per session and per project, with summaries

- A session card shows the folder, a repo link (when there is one), the branch, its PRs
  (matched by head branch, open and merged), the status shape, the report_status
  goal/steps, and a **Haiku summary**.
- Summaries run every 10 minutes, only for sessions whose transcript changed since their
  last summary: `claude -p --model haiku` on a redacted tail slice, run from
  `~/jobs/summaries`. A project card gets a roll-up of its sessions' summaries. The broker
  (or a broker-owned timer) runs them; the collector stays without network. Summaries live
  under `~/jobs/`, never in the apps tree, and their text stays out of logs.
- A failed summary shows as failed, never as an old summary passed off as current.

## 5. The "Needs you" queue

- At the top: every task blocked on Matt, plus every todo at state 0 (any author) until
  Matt marks it ready (Matt, 2026-12-03).
- Haiku sorts each blocked task into **hands-on** (sudo, accounts, credentials,
  registrations), **taste** (design, product), **sign-off** (prod releases, emails, hard to
  undo) or **question**. Not-ready todos form their own group. Each group has a shape as
  well as a label.
- The tab title carries the count of blocked tasks (not todos, which would swamp it).

## 6. Async redirects from Matt

- Each card has a Redirect box. The broker appends the message to
  `~/jobs/inbox/<sessionId>.jsonl` (matt-owned, never mounted into a container).
- `hook.py` delivers waiting messages for its session: on PostToolUse as
  `additionalContext`, on Stop as a block whose reason carries the message, and marks each
  delivered. `report_status` gains `ack: [messageId]`; an acked message is acknowledged.
  The card shows queued → delivered → acknowledged.
- A session that is idle runs no hooks, so its redirect waits for the next turn and the
  card says so (Matt, 2026-12-03: no waking sessions from the broker).
- A failed delivery stays queued and visible, never dropped.

## 7. Fresh-eyes review on request

- `report_status` gains `ready_for_review: bool`.
- Only with that flag set does the card show **Run fresh-eyes review**; the click is
  Matt's go-ahead. It obeys the tick's usage limits (Matt, 2026-12-03) and says why when
  held. The broker starts `claude -p` (main model) in the session's worktree with
  `/fresh-eyes-review` against its PR. The skill is `~/.claude/skills/fresh-eyes-review`
  (`disable-model-invocation`, so it must be the prompt's slash command: prove this first).
- Since 2026-12-03 the review runs in a checkout of its own, of the PR's head, and a
  session's PRs include those its subagents opened (DESIGN.md §9b, §9e).
- Findings appear on the card as returned; nothing is fixed automatically. At most one
  review per PR: once reviewed, the button is disabled for it.

## Out of scope (recorded in `bix-infra/todos/jobs.md`)

Hold-up metrics (DESIGN §11), the usage-limits panel, the laptop instance (broker features
simply don't appear without a broker), cloud sessions, the main agent routing requests,
limiting how often agents bother other people.

## Verify

`docker build --target test .` passes. New tests only pin rules: the 14-day boundary and
merged-PR sessions staying, `jobId` matching, a done job not hiding a live process, the
`By` default, inbox queued → delivered and failure-keeps-queued, ack, and the review
button showing only with the flag and only once per PR. After deploying, the board lists
every `cli` chat from the last 14 days, checked by count, never by printing transcript text.
