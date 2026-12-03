"use strict";
// jobs UI (DESIGN.md §8): follows /api/events (SSE) and draws every task as a
// row in a list grouped by project. The selected task (#task=<id>) fills the
// viewport: goal, now, what it is blocked on, and the last few turns. The Todos
// view (#todos) lists every project's todos, and the Projects view (#projects) their
// counts and PRs, both from the broker. Every string from the server goes in
// through textContent: names, details, needs and turns are written by a model
// and may carry hostile text.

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

let state = null;
let connected = false;
// Context slices by task id: { key, status: "loading" | "ok" | "error", turns }.
// The key is the task's last activity, so a slice is refetched only when it changes.
const contexts = new Map();

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function mark(status) {
  const m = el("span", "mark " + status);
  m.setAttribute("role", "img");
  m.setAttribute("aria-label", LABELS[status] || status);
  m.title = LABELS[status] || status;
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

function metaParts(t) {
  const where = [t.repo, t.branch].filter(Boolean).join(" · ");
  return [
    where ? el("span", "mono", where) : null,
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
    nav.append(label);
  }
  if (label) nav.append(el("span", "sep", "/"));
  nav.append("jobs");
  document.title = label ? "Jobs · " + label : "Jobs";
}

function renderNotices() {
  const box = document.getElementById("notices");
  box.replaceChildren();
  if (!connected) {
    box.append(el("p", "notice muted", state ? "Reconnecting… tiles show the last update." : "Connecting…"));
  }
  for (const w of (state && state.warnings) || []) {
    const p = el("p", "notice");
    p.append(mark("needs-you"), el("span", null, w));
    box.append(p);
  }
}

function renderList() {
  const root = document.getElementById("projects");
  root.replaceChildren();
  const tasks = (state && state.tasks) || [];
  for (const proj of (state && state.projects) || []) {
    const mine = tasks
      .filter((t) => t.projectId === proj.id)
      .sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status)
        || (b.lastActivityAt || 0) - (a.lastActivityAt || 0));
    if (!mine.length) continue;
    const sec = el("section");
    const h = el("h2", "bix-label", proj.name);
    h.append(el("span", "count mono", String(mine.length)));
    const ul = el("ul", "rows");
    mine.forEach((t) => ul.append(row(t)));
    sec.append(h, ul);
    root.append(sec);
  }
  document.getElementById("empty").hidden = !state || tasks.length > 0;
}

function loadContext(t) {
  const key = String(t.lastActivityAt);
  const cached = contexts.get(t.id);
  if (cached && cached.key === key) return;
  contexts.set(t.id, { key, status: "loading", turns: [] });
  fetch("/api/tasks/" + encodeURIComponent(t.id) + "/context", { cache: "no-store" })
    .then((r) => {
      if (!r.ok) throw new Error("context request failed: HTTP " + r.status);
      return r.json();
    })
    .then((body) => {
      contexts.set(t.id, { key, status: "ok", turns: Array.isArray(body.turns) ? body.turns : [] });
    })
    .catch((err) => {
      console.error("jobs: context", err);
      contexts.set(t.id, { key, status: "error", turns: [] });
    })
    .finally(() => {
      if (selectedId() === t.id) renderView();
    });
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

function muted(text) {
  return el("p", "v-muted", text);
}

function turn(x) {
  const d = el("div", "turn");
  d.append(el("span", "who", x.role === "user" ? "You" : "Claude"));
  d.append(el("p", "turn-text", x.text));
  return d;
}

function contextNodes(t) {
  const c = contexts.get(t.id);
  if (!c || c.status === "loading") return [muted("Loading…")];
  if (c.status === "error") return [muted("Context is unavailable right now.")];
  if (!c.turns.length) return [muted("No messages in the transcript yet.")];
  return c.turns.map(turn);
}

function viewport(t) {
  const v = el("div", "viewport-body");
  const head = el("header", "v-head");
  head.append(el("h2", "v-title", t.name || "untitled"));
  head.append(joined(metaParts(t)));
  v.append(head);

  v.append(block("Goal", [t.goal ? el("p", "v-text", t.goal) : muted("Not known yet.")]));

  const now = el("p", "v-status");
  now.append(mark(t.status), el("span", null, LABELS[t.status] || t.status));
  const nowNodes = [now];
  if (t.now) nowNodes.push(el("p", "v-text", t.now));
  v.append(block("Now", nowNodes));

  if (t.progress) v.append(progressBlock(t.progress));

  if (t.blocked) {
    const b = BLOCKED[t.blocked.on] || { label: "Blocked", mark: "stalled" };
    const line = el("p", "v-status");
    line.append(mark(b.mark), el("span", null, b.label));
    const nodes = [line];
    if (t.blocked.why) nodes.push(el("p", "v-text", t.blocked.why));
    v.append(block("Blocked", nodes));
  }

  v.append(block("Context", contextNodes(t)));
  return v;
}

function renderView() {
  const view = document.getElementById("view");
  const id = selectedId();
  document.body.dataset.view = id ? "task" : "list";
  view.replaceChildren();
  if (!id) {
    view.append(el("p", "v-muted", "Pick a task to see what it is doing."));
    return;
  }
  const t = state && (state.tasks || []).find((x) => x.id === id);
  if (!t) {
    view.append(el("p", "v-muted", state ? "That task is no longer running." : "Connecting…"));
    return;
  }
  loadContext(t);
  const back = el("a", "back", "All tasks");
  back.href = "#";
  view.append(back, viewport(t));
}

// ---------------------------------------------------------------- Todos
// Every project's todo file (bix-infra/todos/<project>.md) as one list, from the broker
// (DESIGN.md §12). Four states, each with its own shape as well as a word: 0 not ready,
// 1 ready to start, 2 in progress, 3 done. The broker writes the files; this page asks it
// for one change at a time, naming what it saw, and shows the broker's reason when it
// refuses (a stale view, the usage limits, a project already busy).

const TODO_STATES = ["Not ready", "Ready to start", "In progress", "Done"];
const STATE_FILTERS = [
  { value: "pending", label: "Pending", keep: (s) => s < 3 },
  { value: "0", label: "Not ready", keep: (s) => s === 0 },
  { value: "1", label: "Ready to start", keep: (s) => s === 1 },
  { value: "2", label: "In progress", keep: (s) => s === 2 },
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
  const s = el("select");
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

function filtered() {
  const keep = (STATE_FILTERS.find((f) => f.value === todoFilter.state) || STATE_FILTERS[0]).keep;
  return allTodos().filter((t) => keep(t.state)
    && (!todoFilter.project || t.project === todoFilter.project)
    && (!todoFilter.author || authorKind(t.author) === todoFilter.author));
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
  const add = el("a", "btn quiet new-todo", "New todo");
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

function field(label, name, value, required) {
  const wrap = el("label", "field");
  wrap.append(el("span", "bix-label", label));
  const input = el("input");
  input.type = "text";
  input.name = name;
  input.value = value || "";
  input.required = !!required;
  input.autocomplete = "off";
  wrap.append(input);
  return wrap;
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
  form.append(field("Todo", "text", t && t.text, true), field("Why", "why", t && t.why),
    field("Notes", "notes", t && t.notes));
  const actions = el("div", "actions");
  const save = el("button", "btn", t ? "Save" : "Add");
  save.type = "submit";
  actions.append(save);
  if (t) actions.append(button("Cancel", "btn quiet", closeForm));
  form.append(actions);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const v = (n) => form.elements[n].value;
    if (t) {
      todoWrite("todo_edit", {
        project: t.project, todoId: t.id, expected: t.state, expectedText: t.text,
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
  if (t.state === 0) nodes.push(button("Mark ready", "btn", set(1)));
  if (t.state === 1) {
    nodes.push(button("Start now", "btn", () => {
      if (!window.confirm("Start the " + t.project + " agent on this todo now?")) return;
      todoWrite("todo_start", { project: t.project, todoId: t.id });
    }));
    nodes.push(button("Not ready", "btn quiet", set(0)));
  }
  if (t.state === 2) {
    nodes.push(button("Release", "btn quiet", set(1,
      "Release this todo back to ready to start? The agent working on it stops being its owner.")));
  }
  if (t.state !== 3) {
    nodes.push(button("Edit", "btn quiet", () => {
      formOpen = location.hash;
      todoMsg = null;
      renderTodoView(true);
    }));
  }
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
  const back = el("a", "back", "All todos");
  back.href = "#todos";
  view.append(back);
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
    view.append(el("p", "v-muted", projectsData ? "That todo is gone; it may have been edited elsewhere." : "Loading…"));
    return;
  }
  const head = el("header", "v-head");
  head.append(el("h2", "v-title", t.text));
  head.append(joined([el("span", "mono", t.project), el("span", null, t.author), t.section ? el("span", null, t.section) : null]));
  view.append(head);
  const status = el("p", "v-status");
  status.append(stateMark(t.state), el("span", null, TODO_STATES[t.state]));
  view.append(block("State", [status]));
  if (formOpen === location.hash) {
    view.append(block("Edit", [todoForm(t)]));
    return;
  }
  view.append(block("Why", [t.why ? el("p", "v-text", t.why) : muted("Not given.")]));
  if (t.notes) view.append(block("Notes", [el("p", "v-text", t.notes)]));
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
  const counts = [0, 0, 0, 0];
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

function prState(pr) {
  if (pr.state === "MERGED") return "merged";
  if (pr.state === "CLOSED") return "closed";
  return pr.draft ? "draft" : "open";
}

function prNodes(repo) {
  if (!repo) return [muted("Loading…")];
  if (repo.error) return [el("p", "notice", "Pull requests: " + repo.error)];
  if (!repo.prs.length) return [muted("No open pull requests, and none merged in the last 14 days.")];
  return repo.prs.map((pr) => {
    const d = el("div", "turn");
    const title = "#" + pr.number + " " + pr.title;
    if (pr.url) {
      const a = el("a", "pr-link", title);
      a.href = pr.url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      d.append(a);
    } else {
      d.append(el("span", null, title));
    }
    d.append(joined([el("span", null, prState(pr)), el("span", "mono", pr.branch), ago(pr.updatedAt)]));
    return d;
  });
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
  const back = el("a", "back", "All projects");
  back.href = "#projects";
  view.append(back);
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
  for (let s = 0; s < 4; s += 1) {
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
