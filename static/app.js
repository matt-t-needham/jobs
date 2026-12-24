"use strict";
// jobs UI (DESIGN.md §8): follows /api/events (SSE) and draws one card per project
// (its repo, open PRs and a Haiku roll-up) over the rows of its sessions. The selected
// session (#task=<id>) fills the viewport with its card: status, the Haiku summary, goal,
// plan, its pull requests and where it runs. The Todos view (#todos) lists every
// project's todos, and the Projects view (#projects) their counts and PRs, both from the
// broker. Above the cards, the "Needs you" queue: every task blocked on Matt, in the
// group Haiku sorted it into, then the todos ai.Bix thinks are done, then the todos not yet
// marked ready. Every string from the server goes in through textContent: names, details,
// needs and summaries are written by a model and may carry hostile text.

const LABELS = {
  "needs-you": "needs you", stalled: "stalled", working: "working",
  idle: "idle", dead: "dead", done: "done",
};
const ORDER = Object.keys(LABELS);
const BLOCKED = {
  you: { label: "Blocked on you", mark: "needs-you" },
  limit: { label: "Blocked on a usage limit", mark: "stalled" },
  other: { label: "Blocked on something else", mark: "stalled" },
};

// The "Needs you" groups, in the order Matt works through them. Each has its own shape
// as well as its label, so a group never reads by colour alone (DESIGN.md §9c).
const GROUPS = [
  { key: "hands-on", label: "Hands-on", hint: "sudo, accounts, credentials, sign-ups" },
  { key: "sign-off", label: "Sign-off", hint: "releases, emails, hard to undo" },
  { key: "taste", label: "Taste", hint: "design and product choices" },
  { key: "question", label: "Question", hint: "everything else" },
];
const SORT_NOTES = { unsorted: "not sorted yet", failed: "sorting failed" };

let state = null;
let connected = false;

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

// A status shape. `label` overrides the status word for screen readers and the tooltip,
// when the shape is borrowed (a failed summary uses the "!" ring).
function mark(status, label) {
  const m = el("span", "mark " + status);
  const words = label || LABELS[status] || status;
  m.setAttribute("role", "img");
  m.setAttribute("aria-label", words);
  m.title = words;
  return m;
}

function ago(ms) {
  if (!ms) return null;
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 86400) return Math.floor(s / 3600) + " h ago";
  return Math.floor(s / 86400) + " d ago";
}

function joined(parts) {
  const p = el("p", "meta");
  parts.filter(Boolean).forEach((part, i) => {
    if (i) p.append(el("span", "sep", "·"));
    p.append(part);
  });
  return p;
}

function selectedId() {
  const m = /^#task=([A-Za-z0-9_-]{1,64})$/.exec(location.hash);
  return m ? m[1] : null;
}

function prState(pr) {
  if (pr.state === "MERGED") return "merged";
  if (pr.state === "CLOSED") return "closed";
  if (pr.state !== "OPEN") return "state unknown";
  return pr.draft ? "draft" : "open";
}

function outLink(cls, text, href) {
  const a = el("a", cls, text);
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function metaParts(t) {
  const where = [t.repo, t.branch].filter(Boolean).join(" · ");
  const pr = t.prs && t.prs.items.length ? t.prs.items[0] : null;
  return [
    where ? el("span", "mono", where) : null,
    pr ? el("span", null, "PR #" + pr.number + " " + prState(pr)) : null,
    t.kind === "bg" ? el("span", null, "background") : null,
    ago(t.lastActivityAt),
    typeof t.costUsd === "number" ? el("span", "mono", "$" + t.costUsd.toFixed(2)) : null,
  ];
}

function row(t) {
  const li = el("li");
  const a = el("a", "row " + t.status);
  a.href = "#task=" + encodeURIComponent(t.id);
  if (selectedId() === t.id) a.setAttribute("aria-current", "true");
  const head = el("span", "head");
  head.append(mark(t.status), el("span", "name", t.name || "untitled"));
  a.append(head);
  if (t.status === "needs-you" && t.needs) {
    a.append(el("p", "needs", t.needs));
  } else if (t.detail) {
    const d = el("p", "detail", t.detail);
    d.title = t.detail;
    a.append(d);
  }
  a.append(joined(metaParts(t)));
  li.append(a);
  return li;
}

// The breadcrumb follows the hash view: bix.computer / jobs / <view> / <item>.
// Every level but the last is a link; the crumb is the only way back.
function crumbTrail() {
  const tasks = (state && state.tasks) || [];
  const sel = selectedId();
  if (sel) {
    const t = tasks.find((x) => x.id === sel);
    return [["sessions", "#"], [t ? (t.name || "untitled") : sel]];
  }
  if (location.hash === "#todos-new") return [["todos", "#todos"], ["new"]];
  const todo = selectedTodo();
  if (todo) {
    const t = projectsData ? findTodo(todo) : null;
    return [["todos", "#todos"], [t ? t.text : todo.id]];
  }
  if (location.hash === "#todos") return [["todos"]];
  const project = selectedProject();
  if (project) return [["projects", "#projects"], [project]];
  if (location.hash === "#projects") return [["projects"]];
  return [];
}

function renderSite() {
  const nav = document.getElementById("site");
  nav.replaceChildren();
  const site = state && state.site;
  const label = site ? site.name : (state && state.machine ? state.machine.label : "");
  if (site && site.url) {
    const a = el("a", null, site.name);
    a.href = site.url;
    nav.append(a);
  } else if (label) {
    nav.append(el("span", null, label));
  }
  const levels = [["jobs", "#"], ...crumbTrail()];
  levels.forEach(([text, href], i) => {
    if (i || label) nav.append(el("span", "sep", "/"));
    const last = i === levels.length - 1;
    const node = el(last ? "span" : "a", null, text);
    if (last) node.setAttribute("aria-current", "page");
    else node.href = href;
    nav.append(node);
  });
  // Mark the tab for the current view.
  const view = inTodos() ? "#todos" : inProjects() ? "#projects" : "#";
  for (const a of document.querySelectorAll("nav.views a")) {
    if (a.getAttribute("href") === view) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  // The count of tasks blocked on Matt, so the tab says it from another tab. Not the
  // todos: there are always some, and they would swamp it.
  const n = state && state.queue ? state.queue.blocked.length : 0;
  document.title = (n ? "(" + n + ") " : "") + (label ? "Jobs · " + label : "Jobs");
}

function renderNotices() {
  const box = document.getElementById("notices");
  box.replaceChildren();
  if (!connected) {
    box.append(el("p", "notice muted", state ? "Reconnecting… tiles show the last update." : "Connecting…"));
  }
  for (const w of (state && state.warnings) || []) {
    const p = el("p", "notice");
    p.append(mark("needs-you", "warning"), el("span", null, w));
    box.append(p);
  }
}

function muted(text) {
  return el("p", "v-muted", text);
}

// A Haiku summary in one of four states. Only "current" shows its text as the summary.
// Out of date and failed each lead with a shape and words, so neither reads as current,
// and a failure's earlier text sits under its own "out of date" label.
function summaryNodes(s, noneText) {
  if (!s || s.state === "none") return [muted(noneText)];
  const written = s.at ? "written " + ago(s.at) : null;
  if (s.state === "current") {
    return [el("p", "v-text", s.text), muted(["Haiku", written].filter(Boolean).join(" · "))];
  }
  if (s.state === "out-of-date") {
    const line = el("p", "v-status");
    line.append(mark("stalled", "out of date"),
      el("span", null, ["Out of date", written, "newer activity since"].filter(Boolean).join(" · ")));
    return [line, el("p", "v-text stale", s.text)];
  }
  const line = el("p", "v-status");
  line.append(mark("needs-you", "summary failed"),
    el("span", null, ["Summary failed", s.at ? ago(s.at) : null].filter(Boolean).join(" · ")));
  const nodes = [line, muted(s.error || "unknown error")];
  if (s.earlier) {
    nodes.push(el("p", "earlier-label", ["Earlier summary · out of date",
      s.earlier.at ? "written " + ago(s.earlier.at) : null].filter(Boolean).join(" · ")));
    nodes.push(el("p", "v-text stale", s.earlier.text));
  }
  return nodes;
}

function groupMark(key, label) {
  const m = el("span", "gmark " + key);
  m.setAttribute("role", "img");
  m.setAttribute("aria-label", label);
  m.title = label;
  return m;
}

function queueGroup(key, label, hint, count, rows, error) {
  const g = el("section", "q-group");
  const h = el("h3", "q-head");
  h.append(groupMark(key, label), el("span", "q-label", label), el("span", "count mono", String(count)));
  if (hint) h.append(el("span", "q-hint", hint));
  g.append(h);
  if (error) g.append(el("p", "notice", error));
  if (rows.length) {
    const ul = el("ul", "rows");
    rows.forEach((r) => ul.append(r));
    g.append(ul);
  }
  return g;
}

// A task blocked on Matt: its name, what it needs (one line) and how long it's waited.
// A task whose sort is missing or failed sits in Question and says so.
function queueTaskRow(b) {
  const li = el("li");
  const a = el("a", "row q-row");
  a.href = "#task=" + encodeURIComponent(b.id);
  if (selectedId() === b.id) a.setAttribute("aria-current", "true");
  a.append(el("span", "head"));
  a.firstChild.append(el("span", "name", b.name || "untitled"));
  if (b.needs) {
    const n = el("p", "needs", b.needs);
    n.title = b.needs;
    a.append(n);
  }
  const note = SORT_NOTES[b.sort];
  a.append(joined([ago(b.since) ? el("span", null, "waiting since " + ago(b.since)) : null,
    note ? el("span", null, note) : null]));
  if (b.sort === "failed" && b.error) a.title = "Sorting failed: " + b.error;
  li.append(a);
  return li;
}

function queueTodoRow(t) {
  const li = el("li");
  const a = el("a", "row q-row");
  a.href = todoHash(t.project, t.id);
  a.append(el("span", "head"));
  a.firstChild.append(el("span", "name", t.text || "untitled"));
  a.append(joined([el("span", "mono", t.project), el("span", null, t.author)]));
  li.append(a);
  return li;
}

// The not-ready todos: often a hundred or more, so they start collapsed to one row (shape,
// label, count) and open in place, so they never bury the blocked tasks above. Whether
// it's open lasts for the tab's session.
const TODOS_OPEN_KEY = "jobs.queue.todosOpen";
let todosOpen = (() => {
  try { return sessionStorage.getItem(TODOS_OPEN_KEY) === "1"; } catch (err) { return false; }
})();

function todoGroup(todos, error) {
  const open = todosOpen;
  const g = el("section", "q-group");
  const toggle = el("button", "q-toggle");
  toggle.type = "button";
  toggle.setAttribute("aria-expanded", open ? "true" : "false");
  toggle.append(groupMark("todo", "Todos not ready"), el("span", "q-label", "Todos not ready"),
    el("span", "count mono", String(todos.length)), el("span", "q-chev", open ? "Hide" : "Show"));
  toggle.addEventListener("click", () => {
    todosOpen = !open;
    // Best effort: without storage (private mode) it still toggles, just not across reloads.
    try { sessionStorage.setItem(TODOS_OPEN_KEY, todosOpen ? "1" : "0"); } catch (err) { console.warn("jobs: sessionStorage unavailable", err); }
    renderList();
    const again = document.querySelector(".q-toggle");
    if (again) again.focus();   // the redraw replaced the button; keep keyboard focus on it
  });
  const h = el("h3", "q-head");
  h.append(toggle);
  g.append(h);
  if (error) g.append(el("p", "notice", "Todos: " + error));
  const body = el("div", "q-body");
  body.hidden = !open;
  const all = el("a", "q-all", "Open in Todos, filtered to not ready");
  all.href = "#todos";
  all.addEventListener("click", () => { todoFilter.state = "0"; todoFilter.project = ""; todoFilter.author = ""; });
  body.append(all);
  if (todos.length) {
    const ul = el("ul", "rows");
    todos.forEach((t) => ul.append(queueTodoRow(t)));
    body.append(ul);
  }
  g.append(body);
  return g;
}

// ai.Bix thinks a todo is done: Matt agrees (Mark done) or not (Keep open). Each row links to
// the todo and has both buttons beside it (not inside the link). A suggestion goes as soon
// as its todo changes state any other way, so every row here is still current. The broker's
// refusal, if any, shows above the rows until the next answer.
let suggestionMsg = null;

function suggestionRow(s) {
  const li = el("li", "q-suggest");
  const a = el("a", "row q-row");
  a.href = todoHash(s.project, s.id);
  a.append(el("span", "head"));
  a.firstChild.append(el("span", "name", "ai.Bix thinks this is done: " + (s.text || "untitled")));
  a.append(joined([el("span", "mono", s.project), s.actor ? el("span", null, s.actor) : null]));
  const actions = el("div", "actions");
  const act = (action, label) => button(label, action === "todo_suggestion_done" ? "bix-button" : "bix-button ghost", async () => {
    actions.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      await api(action, { suggestionId: s.suggestionId });
      suggestionMsg = null;
    } catch (err) {
      suggestionMsg = err.message;
      actions.querySelectorAll("button").forEach((b) => { b.disabled = false; });
      renderList();
    }
    projectsStamp += 1;
  });
  actions.append(act("todo_suggestion_done", "Mark done"), act("todo_suggestion_keep", "Keep open"));
  li.append(a, actions);
  return li;
}

// The "Needs you" queue: fixed group order, empty groups hidden. ai.Bix's done suggestions,
// then not-ready todos, come last; if the broker couldn't list todos, the last group shows
// the error instead.
function renderQueue(root) {
  const q = state && state.queue;
  if (!q) return;
  const groups = [];
  for (const g of GROUPS) {
    const mine = q.blocked.filter((b) => b.group === g.key);
    if (mine.length) groups.push(queueGroup(g.key, g.label, g.hint, mine.length, mine.map(queueTaskRow)));
  }
  const suggested = q.suggestions || [];
  if (suggested.length) {
    groups.push(queueGroup("done-suggested", "ai.Bix thinks these are done", "confirm or keep open",
      suggested.length, suggested.map(suggestionRow), suggestionMsg));
  }
  const todos = q.todos || [];
  if (todos.length || q.todosError) groups.push(todoGroup(todos, q.todosError));
  if (!groups.length) return;
  const sec = el("section", "queue");
  const h = el("h2", "bix-label", "Needs you");
  sec.append(h, ...groups);
  root.append(sec);
}

// One card per project: name and session count, repo link, open PRs, the roll-up, then
// its session rows. Projects sort by their most urgent session, then the latest activity.
function renderList() {
  const root = document.getElementById("projects");
  root.replaceChildren();
  renderQueue(root);
  const tasks = (state && state.tasks) || [];
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const rank = (t) => ORDER.indexOf(t.status);
  const cards = ((state && state.cards) || []).map((c) => {
    const mine = c.sessions.map((id) => byId.get(id)).filter(Boolean)
      .sort((a, b) => rank(a) - rank(b) || (b.lastActivityAt || 0) - (a.lastActivityAt || 0));
    return { c, mine };
  }).filter((x) => x.mine.length);
  cards.sort((a, b) => rank(a.mine[0]) - rank(b.mine[0])
    || Math.max(...b.mine.map((t) => t.lastActivityAt || 0)) - Math.max(...a.mine.map((t) => t.lastActivityAt || 0)));
  for (const { c, mine } of cards) {
    const sec = el("section", "card");
    const h = el("h2", "bix-label", c.name || "untitled");
    h.append(el("span", "count mono", String(mine.length)));
    sec.append(h);
    let prs = null;
    if (c.prsError) prs = el("span", null, "PRs unavailable: " + c.prsError);
    else if (typeof c.openPrs === "number") prs = el("span", null, c.openPrs + (c.openPrs === 1 ? " open PR" : " open PRs"));
    const links = joined([c.repoUrl ? outLink("repo-link mono", c.repo, c.repoUrl) : null, prs]);
    if (links.childNodes.length) sec.append(links);
    const roll = el("div", "card-summary");
    roll.append(...summaryNodes(c.summary, "No roll-up yet."));
    sec.append(roll);
    const ul = el("ul", "rows");
    mine.forEach((t) => ul.append(row(t)));
    sec.append(ul);
    root.append(sec);
  }
  document.getElementById("empty").hidden = !state || tasks.length > 0;
}

function block(label, nodes) {
  const s = el("section", "v-block");
  s.append(el("h3", "bix-label", label), ...nodes);
  return s;
}

// The plan from the session's status card. Each step has a shape and a word for
// its state, so it reads without colour.
function progressBlock(p) {
  const head = el("p", "v-status", p.done + " of " + p.total + " steps done");
  const list = el("ul", "steps");
  for (const s of p.steps) {
    const li = el("li", "step " + (s.done ? "done" : "todo"));
    li.append(el("span", "step-mark"), el("span", "step-text", s.text), el("span", "step-state", s.done ? "done" : "to do"));
    list.append(li);
  }
  return block("Progress", [head, list]);
}

// `home`: the session's own repo; a PR in another repo is named with its repo.
function prList(prs, home) {
  return prs.map((pr) => {
    const d = el("div", "turn");
    const num = (pr.repo && pr.repo !== home ? pr.repo : "") + "#" + pr.number;
    const title = pr.title ? num + " " + pr.title : num;
    d.append(pr.url ? outLink("pr-link", title, pr.url) : el("span", null, title));
    d.append(joined([el("span", null, prState(pr)), el("span", "mono", pr.branch), ago(pr.updatedAt)]));
    return d;
  });
}

// The session's PRs: its repo's PRs whose head branch is the session's branch, and the
// PRs it or its subagents opened (in any repo).
function sessionPrNodes(t) {
  const nodes = [];
  if (state.prsError) nodes.push(el("p", "notice", "Pull requests unavailable: " + state.prsError));
  else if (t.prs && t.prs.error) nodes.push(el("p", "notice", "Pull requests: " + t.prs.error));
  if (t.prs && t.prs.items.length) return nodes.concat(prList(t.prs.items, t.prs.repo));
  if (nodes.length) return nodes;
  if (!t.prs) return [muted("No GitHub repo is configured for this folder, and the session opened no PR.")];
  if (!t.branch) return [muted("No branch known, and the session opened no PR.")];
  return [muted("None from this branch (open, or merged in the last 14 days), and the session opened none.")];
}

function kv(label, value) {
  const p = el("p", "kv");
  p.append(el("span", "k", label), value);
  return p;
}

function viewport(t) {
  const v = el("div", "viewport-body");
  const head = el("header", "v-head");
  head.append(el("h2", "v-title", t.name || "untitled"));
  head.append(joined(metaParts(t)));
  v.append(head);

  const now = el("p", "v-status");
  now.append(mark(t.status), el("span", null, LABELS[t.status] || t.status));
  const nowNodes = [now];
  if (t.now) nowNodes.push(el("p", "v-text", t.now));
  v.append(block("Now", nowNodes));

  if (t.blocked) {
    const b = BLOCKED[t.blocked.on] || { label: "Blocked", mark: "stalled" };
    const line = el("p", "v-status");
    line.append(mark(b.mark), el("span", null, b.label));
    const nodes = [line];
    if (t.blocked.why) nodes.push(el("p", "v-text", t.blocked.why));
    v.append(block("Blocked", nodes));
  }

  v.append(redirectBox(t).section);

  v.append(block("Summary", summaryNodes(t.summary, t.contextHash
    ? "No summary yet. Summaries are written every 10 minutes."
    : "Nothing in the transcript to summarise yet.")));

  v.append(block("Goal", [t.goal ? el("p", "v-text", t.goal) : muted("Not known yet.")]));
  if (t.progress) v.append(progressBlock(t.progress));
  v.append(block("Pull requests", sessionPrNodes(t)));
  if (t.reviews && t.reviews.length) v.append(block("Fresh-eyes review", reviewNodes(t)));

  const where = [kv("Folder", el("span", "mono", t.folder || "unknown"))];
  if (t.prs && t.prs.url) where.push(kv("Repo", outLink("repo-link mono", t.prs.repo, t.prs.url)));
  where.push(kv("Branch", el("span", "mono", t.branch || "unknown")));
  v.append(block("Where", where));
  return v;
}

// ---------------------------------------------------------------- Fresh-eyes review
// (DESIGN.md §9e.) Offered for each of the session's open PRs that has no review, only when
// the session said its work is ready: the click is Matt's go-ahead, and the broker checks it
// all again. Once per PR:
// a running or done review offers nothing more; a failed one produced no review, so it may
// be retried. The findings are shown exactly as returned, as plain text.

const REVIEW_STATES = {
  running: { mark: "working", label: "Running" },
  done: { mark: "done", label: "Reviewed" },
  failed: { mark: "dead", label: "Failed" },
};
const reviewMsgs = new Map();   // session id + PR key -> the broker's last refusal
const reviewSending = new Set();

async function startReview(t, r) {
  const id = t.id + " " + r.key;
  if (!window.confirm("Run a fresh-eyes review of " + r.key + "? It runs once per PR, on Opus, with two reviewer agents.")) return;
  reviewSending.add(id);
  reviewMsgs.delete(id);
  renderView();
  try {
    await api("review", { sessionId: t.id, pr: r.key });
  } catch (err) {
    reviewMsgs.set(id, "Not started: " + err.message.replace(/^not started: /, ""));
  } finally {
    reviewSending.delete(id);
    renderView();
  }
}

function reviewNodes(t) {
  const nodes = [];
  if (state.reviewsError) nodes.push(el("p", "notice", "Review states may be out of date: " + state.reviewsError));
  const many = t.reviews.length > 1;
  for (const r of t.reviews) {
    const id = t.id + " " + r.key;
    if (many) nodes.push(el("p", "bix-label", r.key));
    const st = REVIEW_STATES[r.state];
    if (st) {
      const line = el("p", "v-status");
      const when = r.state === "running" ? "started " + ago(r.startedAt) : ago(r.finishedAt);
      line.append(mark(st.mark, "review " + r.state), el("span", null, st.label + (when ? " " + when : "")));
      nodes.push(line);
    }
    if (r.state === "failed") {
      nodes.push(el("p", "notice", "Review failed: " + (r.error || "no reason given") + ". A failed run produced no review, so it can be run again."));
    }
    if (r.state === "done") nodes.push(el("p", "turn-text", r.findings || "The review returned no text."));
    if (r.action) {
      if (!r.state) nodes.push(muted("The session says its work is finished. One review per PR, within the usage limits."));
      const label = r.action === "retry" ? "Retry review" : "Run fresh-eyes review";
      const b = button(many ? label + " of #" + r.pr : label, "bix-button small", () => startReview(t, r));
      b.disabled = reviewSending.has(id);
      const row = el("div", "actions");
      row.append(b);
      nodes.push(row);
    }
    if (reviewMsgs.has(id)) nodes.push(el("p", "notice form-msg", reviewMsgs.get(id)));
  }
  return nodes;
}

// ---------------------------------------------------------------- Redirects
// Matt's messages to a session (DESIGN.md §9d). The broker queues each one; the session's
// own hooks hand it over on its next tool call or stop (delivered), and the session
// acknowledges it through report_status (acknowledged). Nothing wakes an idle session, so
// a queued message on one that isn't working says it waits for the next turn. Each state
// has its own shape as well as its word. The box is kept per session across pushes, so a
// draft survives the card redrawing, and a failed send keeps the text.

const MSG_STATES = { queued: "Queued", delivered: "Delivered", acknowledged: "Acknowledged" };
const REDIRECT_MAX = 2000;
const redirects = new Map();   // session id -> { section, input, send, msg, list, sending }

function msgMark(s) {
  const m = el("span", "imark " + s);
  m.setAttribute("role", "img");
  m.setAttribute("aria-label", MSG_STATES[s] || s);
  m.title = MSG_STATES[s] || s;
  return m;
}

function messageRow(m, waiting) {
  const li = el("li", "msg");
  const head = el("p", "v-status");
  head.append(msgMark(m.state), el("span", null, MSG_STATES[m.state] || m.state));
  const when = m.state === "acknowledged" ? m.ackedAt : m.state === "delivered" ? m.deliveredAt : m.at;
  const parts = [ago(when)];
  if (m.state === "queued" && waiting) parts.push(el("span", null, "waits for the session's next turn"));
  if (m.state === "delivered" && m.via) parts.push(el("span", null, m.via === "Stop" ? "as it stopped" : "after a tool call"));
  head.append(joined(parts));
  li.append(head, el("p", "turn-text", m.text));
  return li;
}

function fillRedirect(box, t) {
  const inbox = t.inbox;
  const nodes = [];
  if (state && state.inboxError) nodes.push(el("p", "notice", "Message states may be out of date: " + state.inboxError));
  if (inbox && inbox.error) nodes.push(el("p", "notice", inbox.error));
  const msgs = (inbox && inbox.messages) || [];
  // Hooks run only while the session works. Idle, ended, dead, and needs-you (it waits on
  // Matt: a prompt to answer or a question) all mean the message waits for a turn.
  const waiting = !["working", "stalled"].includes(t.status);
  if (msgs.length) {
    const ul = el("ul", "msgs");
    msgs.slice().reverse().forEach((m) => ul.append(messageRow(m, waiting)));
    nodes.push(ul);
  }
  box.list.replaceChildren(...nodes);
}

async function sendRedirect(box, sid) {
  const text = box.input.value;
  if (!text.trim() || box.sending) return;
  box.sending = true;
  box.send.disabled = true;
  box.msg.textContent = "";
  try {
    await api("redirect", { sessionId: sid, text });
    box.input.value = "";   // only once the broker has queued it
  } catch (err) {
    box.msg.textContent = "Not sent: " + err.message;
  } finally {
    box.sending = false;
    box.send.disabled = false;
  }
}

function redirectBox(t) {
  let box = redirects.get(t.id);
  if (!box) {
    const section = el("section", "v-block redirect");
    const label = el("label", "field");
    label.append(el("span", "bix-label", "Redirect"));
    const input = el("textarea", "bix-input redirect-input");
    input.rows = 3;
    input.maxLength = REDIRECT_MAX;
    input.placeholder = "Tell this session what to change. It reads it on its next tool call or stop.";
    label.append(input);
    const send = el("button", "bix-button", "Send");
    send.type = "button";
    const msg = el("p", "notice form-msg");
    const actions = el("div", "actions");
    actions.append(send);
    const list = el("div", "redirect-msgs");
    section.append(label, actions, msg, list);
    box = { section, input, send, msg, list, sending: false };
    send.addEventListener("click", () => sendRedirect(box, t.id));
    redirects.set(t.id, box);
  }
  fillRedirect(box, t);
  return box;
}

function renderView() {
  const view = document.getElementById("view");
  const id = selectedId();
  document.body.dataset.view = id ? "task" : "list";
  if (!id) {
    view.replaceChildren(el("p", "v-muted", "Pick a session to see its card."));
    return;
  }
  const t = state && (state.tasks || []).find((x) => x.id === id);
  const box = redirects.get(id);
  if (t && box && box.section.isConnected && box.section.contains(document.activeElement)) {
    // Matt is typing a redirect: leave the card alone and update only its messages.
    fillRedirect(box, t);
    return;
  }
  view.replaceChildren();
  if (!t) {
    view.append(el("p", "v-muted", state ? "That session is no longer listed." : "Connecting…"));
    return;
  }
  view.append(viewport(t));
}


// ---------------------------------------------------------------- Todos
// Every project's todos as one list, from the broker's todo database (DESIGN.md §12). Five
// states, each with its own shape as well as a word: 0 not ready,
// 1 ready to start, 2 in progress, 3 done, 4 dismissed. The broker writes the database; this
// page asks it for one change at a time, naming what it saw, and shows the broker's reason
// when it refuses (a stale view, the usage limits, a project already busy).

const TODO_STATES = ["Not ready", "Ready to start", "In progress", "Done", "Dismissed"];
// The list's order by state: the work still open first, done last.
const STATE_ORDER = [0, 1, 2, 4, 3];
const STATE_FILTERS = [
  { value: "pending", label: "Pending", keep: (s) => s < 3 },
  { value: "0", label: "Not ready", keep: (s) => s === 0 },
  { value: "1", label: "Ready to start", keep: (s) => s === 1 },
  { value: "2", label: "In progress", keep: (s) => s === 2 },
  { value: "4", label: "Dismissed", keep: (s) => s === 4 },
  { value: "3", label: "Done", keep: (s) => s === 3 },
  { value: "all", label: "All states", keep: () => true },
];
const PROJECTS_EVERY = 20000;   // ms between refreshes while a todo or project view is open
let projectsData = null;        // { projects: [{ name, items, error }] }
let prsData = null;             // { repos: [{ project, repo, prs, error }] }
let projectsErr = null;
let projectsFetchedAt = 0;
let projectsStamp = 0;          // bumps when the todo data changes, so views redraw only then
const todoFilter = { project: "", author: "", state: "pending" };
let todoMsg = null;             // the last refusal or failure, shown above the selected todo
let formOpen = null;            // the hash whose edit/new form is open: refreshes leave it alone
let todosKey = null;

// One action on the broker, through the jobs server. A refusal throws with the
// broker's message, which the page shows.
async function api(action, body) {
  const r = await fetch("/api/broker/" + action, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  let data = {};
  try { data = await r.json(); } catch (err) { data = {}; }
  if (!r.ok || data.ok === false) {
    throw new Error(data.error || ("request failed: HTTP " + r.status));
  }
  return data;
}

function inProjects() {
  return /^#projects$|^#project=/.test(location.hash);
}

function inTodos() {
  return /^#todos$|^#todos-new$|^#todo=/.test(location.hash);
}

function selectedProject() {
  const m = /^#project=([A-Za-z0-9_.-]{1,64})$/.exec(location.hash);
  return m ? m[1] : null;
}

function selectedTodo() {
  const m = /^#todo=([A-Za-z0-9_.-]{1,64})\/([0-9a-f]{10}(?:-[0-9]+)?)$/.exec(location.hash);
  return m ? { project: m[1], id: m[2] } : null;
}

function todoHash(project, id) {
  return "#todo=" + encodeURIComponent(project) + "/" + id;
}

async function refreshProjects() {
  projectsFetchedAt = Date.now();
  try {
    const before = JSON.stringify(projectsData);
    projectsData = await api("todos", {});
    if (inProjects()) prsData = await api("prs", {});
    if (JSON.stringify(projectsData) !== before) projectsStamp += 1;
    projectsErr = null;
  } catch (err) {
    projectsErr = err.message;
    projectsStamp += 1;
  }
  render();
}

// One write; on success the page reloads the lists, on refusal it shows the reason.
async function todoWrite(action, body, after) {
  try {
    const r = await api(action, body);
    todoMsg = null;
    formOpen = null;
    if (after) after(r);
  } catch (err) {
    todoMsg = err.message;
  }
  projectsStamp += 1;
  refreshProjects();
}

function allTodos() {
  const out = [];
  for (const p of (projectsData && projectsData.projects) || []) {
    for (const it of p.items) out.push(Object.assign({ project: p.name }, it));
  }
  return out;
}

function findTodo(sel) {
  return sel && allTodos().find((t) => t.project === sel.project && t.id === sel.id);
}

function authorKind(a) {
  return a.startsWith("agent:") ? "agents" : a;
}

function stateMark(s) {
  const m = el("span", "tmark s" + s);
  m.setAttribute("role", "img");
  m.setAttribute("aria-label", TODO_STATES[s]);
  m.title = TODO_STATES[s];
  return m;
}

function select(label, value, options, onChange) {
  const wrap = el("label", "filter");
  wrap.append(el("span", "bix-label", label));
  const s = el("select", "bix-input");
  for (const [v, text] of options) {
    const o = el("option", null, text);
    o.value = v;
    s.append(o);
  }
  s.value = value;
  s.addEventListener("change", () => onChange(s.value));
  wrap.append(s);
  return wrap;
}

// The kept todos by state (STATE_ORDER), then project, then the order they were added.
function filtered() {
  const keep = (STATE_FILTERS.find((f) => f.value === todoFilter.state) || STATE_FILTERS[0]).keep;
  const rank = (s) => { const i = STATE_ORDER.indexOf(s); return i < 0 ? STATE_ORDER.length : i; };
  return allTodos().map((t, i) => [t, i]).filter(([t]) => keep(t.state)
    && (!todoFilter.project || t.project === todoFilter.project)
    && (!todoFilter.author || authorKind(t.author) === todoFilter.author))
    .sort(([a, i], [b, j]) => rank(a.state) - rank(b.state)
      || (a.project < b.project ? -1 : a.project > b.project ? 1 : 0) || i - j)
    .map(([t]) => t);
}

function todoListRow(t) {
  const li = el("li");
  const a = el("a", "row");
  a.href = todoHash(t.project, t.id);
  const sel = selectedTodo();
  if (sel && sel.project === t.project && sel.id === t.id) a.setAttribute("aria-current", "true");
  const head = el("span", "head");
  head.append(stateMark(t.state), el("span", "name", t.text));
  a.append(head, joined([el("span", "mono", t.project), el("span", null, t.author), el("span", null, TODO_STATES[t.state])]));
  li.append(a);
  return li;
}

function renderTodoList() {
  const root = document.getElementById("projects");
  root.replaceChildren();
  const projects = (projectsData && projectsData.projects) || [];
  const rows = filtered();
  const h = el("h2", "bix-label", "Todos");
  h.append(el("span", "count mono", String(rows.length)));
  root.append(h);
  const filters = el("div", "filters");
  filters.append(
    select("Project", todoFilter.project, [["", "All projects"], ...projects.map((p) => [p.name, p.name])],
      (v) => { todoFilter.project = v; render(); }),
    select("Author", todoFilter.author, [["", "Anyone"], ["Matt", "Matt"], ["agents", "Agents"], ["ai.Bix", "ai.Bix"]],
      (v) => { todoFilter.author = v; render(); }),
    select("State", todoFilter.state, STATE_FILTERS.map((f) => [f.value, f.label]),
      (v) => { todoFilter.state = v; render(); }),
  );
  root.append(filters);
  const add = el("a", "bix-button ghost new-todo", "New todo");
  add.href = "#todos-new";
  root.append(add);
  if (projectsErr) root.append(el("p", "notice", projectsErr));
  for (const p of projects) {
    if (p.error) root.append(el("p", "notice", p.name + ": " + p.error));
  }
  if (!projectsData && !projectsErr) root.append(muted("Loading…"));
  const ul = el("ul", "rows");
  rows.forEach((t) => ul.append(todoListRow(t)));
  root.append(ul);
  if (projectsData && !rows.length) root.append(muted("No todos match."));
  document.getElementById("empty").hidden = true;
}

// A multi-line field that grows with what's typed (up to a cap, then it scrolls).
function field(label, name, value, required) {
  const wrap = el("label", "field");
  wrap.append(el("span", "bix-label", label));
  const input = el("textarea", "bix-input");
  input.name = name;
  input.value = value || "";
  input.required = !!required;
  input.autocomplete = "off";
  input.rows = 2;
  const grow = () => {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight + 2, window.innerHeight * 0.6) + "px";
  };
  input.addEventListener("input", grow);
  requestAnimationFrame(grow);   // once it's in the page and has a width
  wrap.append(input);
  return wrap;
}

// A todo's whole text: its first line (the title) and any later lines.
function fullText(t) {
  return t.more ? t.text + "\n" + t.more : t.text;
}

function button(text, cls, onClick) {
  const b = el("button", cls, text);
  b.type = "button";
  b.addEventListener("click", onClick);
  return b;
}

function closeForm() {
  formOpen = null;
  todoMsg = null;
  projectsStamp += 1;
  render();
}

// The edit form for one todo, or the new-todo form when t is null.
function todoForm(t) {
  const form = el("form", "todo-form");
  if (!t) {
    const projects = ((projectsData && projectsData.projects) || []).map((p) => [p.name, p.name]);
    form.append(select("Project", todoFilter.project || (projects[0] || [""])[0], projects, () => {}));
    form.lastChild.querySelector("select").name = "project";
  }
  form.append(field("Todo", "text", t && fullText(t), true), field("Why", "why", t && t.why),
    field("Notes", "notes", t && t.notes));
  const actions = el("div", "actions");
  const save = el("button", "bix-button", t ? "Save" : "Add");
  save.type = "submit";
  actions.append(save);
  if (t) actions.append(button("Cancel", "bix-button ghost", closeForm));
  form.append(actions);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const v = (n) => form.elements[n].value;
    if (t) {
      todoWrite("todo_edit", {
        project: t.project, todoId: t.id, expectedUpdatedAt: t.updatedAt,
        text: v("text"), why: v("why"), notes: v("notes"),
      }, (r) => { location.hash = todoHash(t.project, r.todoId); });
    } else {
      const project = v("project");
      todoWrite("todo_add", { project, text: v("text"), why: v("why"), notes: v("notes") },
        (r) => { location.hash = todoHash(project, r.todoId); });
    }
  });
  return form;
}

// What Matt can do with a todo in each state.
function todoActions(t) {
  const set = (to, confirmText) => () => {
    if (confirmText && !window.confirm(confirmText)) return;
    todoWrite("todo_set", { project: t.project, todoId: t.id, expected: t.state, to });
  };
  const nodes = [];
  if (t.state === 0) nodes.push(button("Mark ready", "bix-button", set(1)));
  if (t.state === 1) {
    nodes.push(button("Start now", "bix-button", () => {
      if (!window.confirm("Start the " + t.project + " agent on this todo now?")) return;
      todoWrite("todo_start", { project: t.project, todoId: t.id });
    }));
    nodes.push(button("Not ready", "bix-button ghost", set(0)));
  }
  if (t.state === 2) {
    nodes.push(button("Release", "bix-button ghost", set(1,
      "Release this todo back to ready to start? The agent working on it stops being its owner.")));
  }
  if (t.state <= 2) {
    nodes.push(button("Edit", "bix-button ghost", () => {
      formOpen = location.hash;
      todoMsg = null;
      renderTodoView(true);
    }));
    nodes.push(button("Mark complete", "bix-button ghost", set(3, "Mark this todo done? Done can't be undone here.")));
    nodes.push(button("Dismiss", "bix-button ghost", set(4, "Dismiss this todo? It moves to Dismissed, and Restore brings it back.")));
  }
  if (t.state === 4) nodes.push(button("Restore", "bix-button", set(0)));
  const row = el("div", "actions");
  row.append(...nodes);
  return row;
}

function renderTodoView(force) {
  const view = document.getElementById("view");
  const sel = selectedTodo();
  const isNew = location.hash === "#todos-new";
  document.body.dataset.view = sel || isNew ? "task" : "list";
  if (!force && formOpen === location.hash && view.querySelector("form")) {
    view.querySelector(".form-msg").textContent = todoMsg || "";  // keep what Matt is typing
    return;
  }
  if (formOpen && formOpen !== location.hash) formOpen = null;
  view.replaceChildren();
  if (!sel && !isNew) {
    view.append(el("p", "v-muted", "Pick a todo to see it, or add a new one."));
    return;
  }
  view.append(el("p", "notice form-msg", todoMsg || ""));
  if (isNew) {
    formOpen = location.hash;
    const head = el("header", "v-head");
    head.append(el("h2", "v-title", "New todo"));
    head.append(joined([el("span", null, "Added as not ready, by Matt")]));
    view.append(head, todoForm(null));
    return;
  }
  const t = findTodo(sel);
  if (!t) {
    view.append(el("p", "v-muted", projectsData ? "No such todo here." : "Loading…"));
    return;
  }
  const head = el("header", "v-head");
  head.append(el("h2", "v-title", t.text));
  if (t.more) head.append(el("p", "v-text todo-text", t.more));
  // Imported done items may have no date (doneAt null): then none is shown.
  head.append(joined([el("span", "mono", t.project), el("span", null, t.author),
    t.state === 3 && t.doneAt ? el("span", null, "done " + t.doneAt.slice(0, 10)) : null]));
  view.append(head);
  const status = el("p", "v-status");
  status.append(stateMark(t.state), el("span", null, TODO_STATES[t.state]));
  view.append(block("State", [status]));
  if (formOpen === location.hash) {
    view.append(block("Edit", [todoForm(t)]));
    return;
  }
  view.append(block("Why", [t.why ? el("p", "v-text todo-text", t.why) : muted("Not given.")]));
  if (t.notes) view.append(block("Notes", [el("p", "v-text todo-text", t.notes)]));
  view.append(block("Actions", [todoActions(t)]));
}

function renderTodos() {
  const key = location.hash + "|" + projectsStamp + "|" + JSON.stringify(todoFilter) + "|" + todoMsg;
  if (key === todosKey) return;
  todosKey = key;
  renderTodoList();
  renderTodoView(false);
}

// ---------------------------------------------------------------- Projects
// Each project's todo counts and its pull requests. A todo opens in the Todos view.

function projectCounts(p) {
  const counts = TODO_STATES.map(() => 0);
  for (const it of p.items) counts[it.state] += 1;
  return counts;
}

function renderProjectList() {
  const root = document.getElementById("projects");
  root.replaceChildren();
  const projects = (projectsData && projectsData.projects) || [];
  const h = el("h2", "bix-label", "Projects");
  h.append(el("span", "count mono", String(projects.length)));
  root.append(h);
  if (projectsErr) root.append(el("p", "notice", projectsErr));
  const ul = el("ul", "rows");
  for (const p of projects) {
    const c = projectCounts(p);
    const li = el("li");
    const a = el("a", "row");
    a.href = "#project=" + encodeURIComponent(p.name);
    if (selectedProject() === p.name) a.setAttribute("aria-current", "true");
    a.append(el("span", "head"));
    a.firstChild.append(el("span", "name", p.name));
    a.append(joined([
      el("span", null, c[0] + " not ready"),
      el("span", null, c[1] + " ready"),
      el("span", null, c[2] + " in progress"),
    ]));
    li.append(a);
    ul.append(li);
  }
  root.append(ul);
  document.getElementById("empty").hidden = true;
}

function prNodes(repo) {
  if (!repo) return [muted("Loading…")];
  if (repo.error) return [el("p", "notice", "Pull requests: " + repo.error)];
  if (!repo.prs.length) return [muted("No open pull requests, and none merged in the last 14 days.")];
  return prList(repo.prs);
}

function todoRow(project, it) {
  const li = el("li", "step");
  li.append(stateMark(it.state));
  const a = el("a", "step-text todo-link", it.text);
  a.href = todoHash(project, it.id);
  li.append(a, el("span", "step-state", TODO_STATES[it.state]));
  return li;
}

function renderProjectView(name) {
  const view = document.getElementById("view");
  view.replaceChildren();
  const p = projectsData && projectsData.projects.find((x) => x.name === name);
  if (!p) {
    view.append(el("p", "v-muted", projectsData ? "No todo file for this project." : "Loading…"));
    return;
  }
  const repoEntry = prsData && prsData.repos.find((r) => r.project === name);
  // A project with no GitHub repo in the broker's config has no PRs to list.
  const noRepo = !!prsData && !repoEntry;
  const head = el("header", "v-head");
  head.append(el("h2", "v-title", name));
  head.append(joined([repoEntry ? el("span", "mono", repoEntry.repo) : null]));
  view.append(head);

  if (p.error) view.append(el("p", "notice", p.error));
  for (const s of STATE_ORDER) {
    const items = p.items.filter((it) => it.state === s);
    const list = el("ul", "steps");
    for (const it of items) list.append(todoRow(name, it));
    const nodes = items.length ? [list] : [muted("None.")];
    view.append(block(TODO_STATES[s] + " · " + items.length, nodes));
  }
  view.append(block("Pull requests", noRepo
    ? [muted("No GitHub repo is configured for this project.")]
    : prNodes(repoEntry)));
}

function renderProjectsView() {
  const view = document.getElementById("view");
  const name = selectedProject();
  document.body.dataset.view = name ? "task" : "list";
  if (!name) {
    view.replaceChildren(el("p", "v-muted", "Pick a project to see its todos and pull requests."));
    return;
  }
  renderProjectView(name);
}

function render() {
  renderSite();
  renderNotices();
  if (inTodos() || inProjects()) {
    if (Date.now() - projectsFetchedAt > PROJECTS_EVERY) refreshProjects();
  }
  if (!inTodos()) todosKey = null;
  if (inTodos()) {
    renderTodos();
    return;
  }
  if (inProjects()) {
    renderProjectList();
    renderProjectsView();
    return;
  }
  renderList();
  renderView();
}

// Latte when the system asks for light; bix.css switches on [data-theme].
const light = window.matchMedia("(prefers-color-scheme: light)");
function applyTheme() {
  if (light.matches) document.documentElement.dataset.theme = "light";
  else delete document.documentElement.dataset.theme;
}
light.addEventListener("change", applyTheme);
applyTheme();

const events = new EventSource("/api/events");
events.onopen = () => { connected = true; renderNotices(); };
events.onmessage = (e) => {
  try {
    state = JSON.parse(e.data);
  } catch (err) {
    console.error("jobs: bad event", err);
    return;
  }
  connected = true;
  render();
};
events.onerror = () => { connected = false; renderNotices(); };
window.addEventListener("hashchange", () => { todoMsg = null; render(); });

setInterval(render, 30000);  // keep "N min ago" current
render();
