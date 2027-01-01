"use strict";
// The person's screen. Everything a site or a model wrote is put on the page as text (never as HTML);
// the Content-Security-Policy also forbids HTML sinks (Trusted Types).

const $ = (id) => document.getElementById(id);

function h(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name === "class") node.className = value;
    else node.setAttribute(name, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

// Icons are drawn, so they do not depend on the person's fonts. They are decoration: words carry the meaning.
const ICONS = {
  ok: "M3 8.5l3.2 3.2L13 5", warn: "M8 3.5v6M8 12.5v.5", bad: "M4 4l8 8M12 4l-8 8",
  shield: "M8 1.8l5 2v4c0 3.2-2.2 5.3-5 6.4-2.8-1.1-5-3.200-5-6.4v-4z", auto: "M8 2.5a5.5 5.5 0 100 11 5.5 5.5 0 000-11zM8 2.5v11M8 5h3.500M8 8h5M8 11h3.5",
  light: "M8 5a3 3 0 100 6 3 3 0 000-6zM8 1v1.500M8 13.500V15M1 8h1.500M13.500 8H15M3 3l1.100 1.100M11.9 11.900L13 13M13 3l-1.100 1.100M4.100 11.900L3 13",
  dark: "M13 9.500A5.500 5.500 0 016.500 3a5.500 5.500 0 106.500 6.500z", goal: "M8 2a6 6 0 100 12A6 6 0 008 2zM8 6a2 2 0 100 4 2 2 0 000-4z",
  runs: "M8 2a6 6 0 100 12A6 6 0 008 2zM8 5v3.500l2.500 1.500", watch: "M13 8a5 5 0 11-1.500-3.500M12 2v3h-3",
  rows: "M2 3h12v10H2zM2 6.500h12M2 10h12M6 3v10", commands: "M3 4l4 4-4 4M8.500 12H13",
  lock: "M4 7h8v6H4zM5.500 7V5a2.500 2.500 0 015 0v2",
};
const SVG = "http://www.w3.org/2000/svg";

function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", "icon");
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

// Rebuild a section only when its data changed, so focus and typed text survive live updates.
function paint(node, data, build) {
  const signature = JSON.stringify(data);
  if (node.dataset.sig === signature) return false;
  const focused = node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  node.dataset.sig = signature;
  node.replaceChildren(...[build()].flat().filter(Boolean));
  if (focused) node.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
  return true;
}

// ---- session -----------------------------------------------------------------

let token = sessionStorage.getItem("hydra-token");

async function redeem() {
  const match = location.hash.match(/^#code=([\w-]+)$/);
  if (!match) return;
  history.replaceState(null, "", "/#/");
  const reply = await fetch("/api/session", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: match[1] }),
  });
  if (reply.ok) {
    token = (await reply.json()).token;
    sessionStorage.setItem("hydra-token", token);
  } else if (!token) {
    throw new ApiError((await reply.json()).error, reply.status);
  }
}

class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

async function api(method, path, body) {
  const reply = await fetch("/api" + path, {
    method,
    headers: { Authorization: "Bearer " + (token || ""), ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new ApiError(data.error || `Hydra answered ${reply.status}`, reply.status);
  return data;
}

// ---- words -------------------------------------------------------------------

const STATUS = {
  running: ["Working", "busy"], stopping: ["Stopping", "busy"], waiting: ["Needs you", "warn"],
  verified: ["Verified", "ok"], complete: ["Complete", "ok"], partial: ["Partly done", "warn"],
  unsure: ["Unsure", "warn"], needs_confirmation: ["Needs your yes", "warn"], needs_auth: ["Needs sign-in", "warn"],
  needs_clarification: ["Needs an answer", "warn"], blocked: ["Blocked", "bad"], failed: ["Failed", "bad"],
  error: ["Error", "bad"], interrupted: ["Interrupted", "warn"], done: ["Done", "ok"], stopped: ["Stopped", "warn"],
};
function chip(status) {
  const [words, tone] = STATUS[status] || [status.replaceAll("_", " "), "warn"];
  return h("span", { class: `chip ${tone}` },
    tone === "busy" ? h("span", { class: "spinner", "aria-hidden": "true" }) : icon(tone), " " + words);
}

const clock = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
const when = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "");

function link(url, label) {
  if (!/^https?:\/\//i.test(url || "")) return h("span", { class: "url" }, label || url || "");
  return h("a", { class: "url", href: url, target: "_blank", rel: "noopener noreferrer" }, label || url);
}

function host(url) {
  try { return new URL(url).host; } catch { return url; }
}

// The two largest parts, without the empty ones: "1 h", "1 h 5 min", "4 min 12 s".
function span(seconds) {
  const parts = [[86400, "d"], [3600, "h"], [60, "min"], [1, "s"]];
  const first = parts.findIndex(([size]) => seconds >= size);
  if (first < 0) return "0 s";
  return parts.slice(first, first + 2).map(([size, unit], i) => {
    const n = Math.floor((i ? seconds % parts[first][0] : seconds) / size);
    return n ? `${n} ${unit}` : "";
  }).filter(Boolean).join(" ");
}

// "holds 4 min more", updated every second without announcing it.
function holds(iso) {
  if (!iso) return h("span", { class: "holds muted" }, "read once; check again before relying on it");
  return h("span", { class: "holds", "data-until": iso }, holdsText(iso));
}

function holdsText(iso) {
  const left = Math.round((new Date(iso) - Date.now()) / 1000);
  return left > 0 ? `holds ${span(left)} more (until ${clock(iso)})` : `may be out of date since ${clock(iso)}`;
}

setInterval(() => {
  for (const node of document.querySelectorAll("[data-until]")) {
    const text = holdsText(node.dataset.until);
    if (node.textContent !== text) node.textContent = text;
  }
}, 1000);

function announce(text, urgent) {
  const region = $(urgent ? "alert" : "announce");
  region.textContent = "";
  setTimeout(() => { region.textContent = text; }, 30);
}

function problem(text) {
  return h("div", { class: "problem", role: "alert" }, icon("bad"), " ", text);
}

async function act(button, work, where) {
  button.disabled = true;
  where?.replaceChildren();
  try {
    await work();
  } catch (error) {
    if (where) where.replaceChildren(problem(error.message));
    else announce(error.message, true);
  } finally {
    button.disabled = false;
  }
}

// ---- cards: what only the person answers --------------------------------------

const APPROVE = {
  financial: "Approve payment", destructive: "Approve deletion", send: "Approve sending",
  identity: "Approve change", unvalidated_act: "Approve first use", admission: "Admit server",
};

function cardNode(card) {
  const id = "card-" + card.pause;
  const errors = h("div", { id: id + "-error" });
  const answer = (decision, value) => (event) =>
    act(event.currentTarget, () => api("POST", `/cards/${card.pause}/answer`,
      { version: card.version, card: card.digest, decision, value: value ? value() : "" }), errors);
  const lines = card.lines.map((line) => h("div", { class: /total|amount|price|fee/i.test(line.label) ? "line money" : "line" },
    h("dt", {}, line.label),
    h("dd", {}, h("span", { class: "value" }, line.value),
      line.previous !== null ? h("span", { class: "was" }, ` was ${line.previous}`) : null,
      line.source ? h("span", { class: "source" }, `from ${line.source}`) : null)));
  const parts = [
    h("div", { class: "card-head" },
      h("span", { class: "chip warn" }, card.label),
      h("span", { class: "muted" }, card.site),
      h("span", { class: "muted expires" }, `open until ${clock(card.expires_at)}`)),
    card.asked_by ? h("p", { class: "outside" }, `Asked by ${card.asked_by}, not by you.`) : null,
    h("h3", { id: id + "-title", tabindex: "-1" }, card.title),
    card.action ? h("p", { class: "action" }, card.action) : null,
    lines.length ? h("dl", { class: "lines" }, lines) : null,
  ];
  if (card.kind === "approve") {
    const why = h("input", { type: "text", id: id + "-why", maxlength: "500", "data-key": "why" });
    parts.push(
      card.question ? h("p", {}, card.question) : null,
      h("p", { class: "muted small" }, "Nothing is sent until you approve. Your approval covers exactly this step."),
      h("label", { class: "small", for: id + "-why" },
        "Saying no? Say why, and Hydra may show one corrected step (optional)."),
      why,
      h("div", { class: "buttons" },
        h("button", { type: "button", class: "primary", "data-key": "yes", "aria-describedby": id + "-title",
          onclick: answer("approve") }, APPROVE[card.reason] || "Approve"),
        h("button", { type: "button", "data-key": "no", "aria-describedby": id + "-title",
          onclick: answer("decline", () => why.value) }, "Don’t do it")));
  } else if (card.kind === "question") {
    const field = h("textarea", { id: id + "-answer", rows: "2", "data-key": "text" });
    const send = h("button", { type: "submit", class: "primary" }, "Send answer");
    parts.push(
      h("form", { onsubmit: (event) => { event.preventDefault(); answer("value", () => field.value)({ currentTarget: send }); } },
        h("label", { for: id + "-answer" }, card.question || "Your answer"),
        card.options.length ? h("div", { class: "options" }, card.options.map((option) =>
          h("button", { type: "button", class: "ghost", onclick: () => { field.value = option; field.focus(); } }, option))) : null,
        field,
        h("div", { class: "buttons" }, send,
          h("button", { type: "button", onclick: answer("decline") }, "Don’t answer"))));
  } else if (card.kind === "site") {
    const open = card.note === "window open";
    parts.push(
      h("p", {}, `Hydra opens ${card.site} in its own window. ${card.reason === "human_check" ? "Pass the check" : "Sign in"} there. `
        + "Hydra keeps the session the site sets, never what you type."),
      open ? h("p", { class: "waiting", role: "status" }, h("span", { class: "spinner", "aria-hidden": "true" }),
        " The window is open. Finish there; it closes once you are in.") : null,
      h("div", { class: "buttons" },
        h("button", { type: "button", class: "primary", disabled: open, "data-key": "open", onclick: (event) =>
          act(event.currentTarget, () => api("POST", `/cards/${card.pause}/signin`,
            { version: card.version, card: card.digest }), errors) },
        card.reason === "human_check" ? "Open the check" : "Open sign-in window"),
        h("button", { type: "button", "data-key": "no", onclick: answer("decline") }, "Not now")));
  } else {
    parts.push(
      h("p", {}, card.question || "This step cannot be answered here. Nothing was sent."),
      h("div", { class: "buttons" }, h("button", { type: "button", onclick: answer("decline") }, "Dismiss")));
  }
  if (card.error) errors.append(problem(card.error));
  parts.push(errors,
    h("p", { class: "small card-run" }, h("a", { href: `#/run/${card.run}` }, "Show the run: " + card.goal)));
  return h("article", { class: "card", id, "aria-labelledby": id + "-title" }, parts);
}

const known = new Map(); // pause id -> node and signature

function renderCards(cards) {
  const list = $("card-list");
  $("cards").hidden = cards.length === 0;
  const present = new Set(cards.map((c) => c.pause));
  for (const [pause, entry] of known) {
    if (!present.has(pause)) {
      const had = entry.node.contains(document.activeElement);
      entry.node.remove();
      known.delete(pause);
      if (had) $("view").focus({ preventScroll: true });
    }
  }
  for (const card of cards) {
    const signature = JSON.stringify(card);
    const entry = known.get(card.pause);
    if (entry && entry.signature === signature) continue;
    const node = cardNode(card);
    if (entry) {
      const key = entry.node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      entry.node.replaceWith(node);
      if (key) node.querySelector(`[data-key="${key}"]`)?.focus();
      if (entry.digest !== card.digest) announce(`The card for ${card.title} changed. Read it again.`, true);
    } else {
      list.append(node);
      announce(`Hydra needs you: ${card.label}. ${card.title}. Press a to go to it.`, true);
    }
    known.set(card.pause, { node, signature, digest: card.digest });
  }
  document.title = (cards.length ? `(${cards.length}) ` : "") + (viewTitle || "Hydra");
}

// ---- views -------------------------------------------------------------------

let state = null;
let current = null; // {name, id, update()}
let viewTitle = "Hydra";

function page(title, ...children) {
  viewTitle = `${title} · Hydra`;
  document.title = (state?.cards.length ? `(${state.cards.length}) ` : "") + viewTitle;
  return [h("h1", { tabindex: "-1" }, title), ...children];
}

function empty(picture, title, ...body) {
  return h("div", { class: "empty" }, h("div", { class: "empty-icon" }, icon(picture)),
    h("h2", {}, title), body);
}

function runItem(run) {
  return h("li", {}, h("a", { class: "item", href: `#/run/${run.id}`, "data-key": run.id },
    h("span", { class: "item-main" }, h("span", { class: "item-title" }, run.goal),
      h("span", { class: "muted small" }, [run.url && host(run.url), when(run.started_at),
        run.asked_by && `asked by ${run.asked_by}`].filter(Boolean).join(" · "))),
    chip(run.status)));
}

const EXAMPLES = [
  "Which is the cheapest room next weekend, and is breakfast included?",
  "Book two tickets for the cheapest jazz evening in February",
  "What is my current balance and when is it due?",
];

// New goal
function askView(root) {
  const goal = h("textarea", { id: "goal", name: "goal", rows: "3", required: true, maxlength: "2000",
    placeholder: "Say it as you would to a person", "data-key": "goal" });
  const url = h("input", { id: "url", name: "url", type: "text", inputmode: "url", required: true,
    autocomplete: "url", placeholder: "https://example.com", "data-key": "url" });
  const all = h("input", { id: "ask-all", type: "checkbox" });
  const errors = h("div", { id: "ask-error" });
  const submit = h("button", { type: "submit", class: "primary big", "aria-keyshortcuts": "Control+Enter" }, "Run");
  const form = h("form", { class: "ask", novalidate: true, "aria-describedby": "ask-error", onsubmit: (event) => {
    event.preventDefault();
    act(submit, async () => {
      if (!goal.value.trim()) { goal.focus(); throw new ApiError("Say what Hydra should do."); }
      if (!url.value.trim()) { url.focus(); throw new ApiError("Give the site’s address."); }
      const run = await api("POST", "/runs", { goal: goal.value, url: url.value, ask_all: all.checked });
      goal.value = "";
      location.hash = `#/run/${run.id}`;
    }, errors);
  } },
  h("label", { for: "goal" }, "What should Hydra do?"), goal,
  h("label", { for: "url" }, "On which site?"), url,
  h("label", { class: "check" }, all, " Ask me before every change, not only payments and first uses"),
  errors, h("div", { class: "buttons" }, submit, h("span", { class: "muted small" }, "Ctrl + Enter")));
  goal.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); form.requestSubmit(); }
  });
  const examples = h("div", { class: "examples" }, h("span", { class: "muted small" }, "For example:"),
    EXAMPLES.map((text) => h("button", { type: "button", class: "ghost small", onclick: () => { goal.value = text; goal.focus(); } }, text)));
  const runs = h("div", {});
  root.replaceChildren(...page("New goal", form, examples, runs));
  return () => {
    all.checked = all.checked || state.approvals === "all";
    all.disabled = state.approvals === "all";
    paint(runs, state.runs, () => state.runs.length
      ? [h("h2", {}, "This session"), h("ul", { class: "items" }, state.runs.map(runItem))]
      : empty("goal", "Nothing has run yet",
        h("ul", { class: "promises" },
          h("li", {}, "Hydra shows its plan and every value with where it came from."),
          h("li", {}, "It stops for you before money moves and before a new command’s first use. A step that costs nothing and can be undone, like a basket add, goes ahead."),
          h("li", {}, "You sign in on the site itself; Hydra never sees your password."))));
  };
}

// One run
function runView(root, id) {
  const head = h("div", {});
  const answer = h("div", {});
  const plan = h("section", { class: "panel", "aria-labelledby": "plan-title" });
  const values = h("section", { class: "panel", "aria-labelledby": "values-title" });
  const log = h("section", { class: "panel wide", "aria-labelledby": "log-title" });
  root.replaceChildren(...page("Run", head, answer, h("div", { class: "grid" }, plan, values, log)));
  let previous = null;
  let loading = false, again = false;
  async function update() {
    if (loading) { again = true; return; }
    loading = true;
    try {
      const run = await api("GET", `/runs/${id}`);
      if (current?.id !== id) return;
      draw(run);
    } catch (error) {
      paint(head, error.message, () => problem(error.message));
    } finally {
      loading = false;
      if (again) { again = false; update(); }
    }
  }
  function draw(run) {
    if (previous && previous !== run.status && run.state === "done") announce(`Run finished: ${(STATUS[run.status] || [run.status])[0]}.`);
    previous = run.status;
    paint(head, [run.goal, run.url, run.status, run.state, run.error, run.asked_by], () => [
      h("p", { class: "goal" }, run.goal),
      h("p", { class: "meta" }, chip(run.status),
        run.url ? link(run.url, host(run.url)) : null,
        h("span", { class: "muted" }, when(run.started_at)),
        run.asked_by ? h("span", { class: "outside" }, `asked by ${run.asked_by}`) : null,
        run.state !== "done" && run.kind !== "stored" ? h("button", { type: "button", class: "danger", "data-key": "stop",
          disabled: run.state === "stopping",
          onclick: (event) => act(event.currentTarget, () => api("POST", `/runs/${run.id}/stop`, {})) }, "Stop") : null),
      run.error ? problem(run.error) : null,
    ]);
    paint(answer, [run.result, run.collection, run.state, run.status], () => resultNodes(run));
    paint(plan, run.plan, () => [h("h2", { id: "plan-title" }, "Plan"),
      run.plan.length ? h("ol", { class: "plan" }, run.plan.map((step) =>
        h("li", { class: `depth-${Math.min(step.depth, 3)} ${step.kind}` },
          h("span", { class: "kind" }, { change: "Change", read: "Read", pick: "Pick", page: "On the page",
            if: "Check", each: "Repeat", ask: "Ask you", done: "Answer", sub: "Sub-task" }[step.kind] || step.kind),
          h("span", { class: "step" }, step.text),
          step.effect ? h("span", { class: "chip warn" }, step.effect) : null,
          step.ran ? h("span", { class: "ran" }, icon("ok"), " ran") : null)))
        : h("p", { class: "muted" }, run.state === "done" ? "No plan was needed for this run." : "Planning…")]);
    paint(values, run.values_read, () => [h("h2", { id: "values-title" }, "Values read"),
      run.values_read.length ? h("ul", { class: "values", tabindex: "0", "aria-label": "Values read" }, run.values_read.map((v) =>
        h("li", {}, h("div", { class: "value-what" }, v.what, v.kind ? h("span", { class: "source" }, v.kind) : null),
          v.preview ? h("div", { class: "preview" }, v.preview) : null,
          h("div", { class: "small muted" }, "read ", clock(v.read_at), v.url ? [" from ", link(v.url, host(v.url))] : null),
          h("div", { class: "small" }, holds(v.holds_until)))))
        : h("p", { class: "muted" }, "Nothing read yet.")]);
    paint(log, run.events, () => [h("h2", { id: "log-title" }, "Activity"),
      run.events.length ? h("ol", { class: "log" }, run.events.map((e) =>
        h("li", { class: e.kind }, h("time", { datetime: e.at }, clock(e.at)), h("span", {}, e.text))))
        : h("p", { class: "muted" }, run.kind === "stored" ? "Activity is kept only while Hydra is open." : "Starting…")]);
  }
  update();
  return update;
}

function resultNodes(run) {
  if (run.collection) return collectionTable(run.collection, "This collection");
  const result = run.result;
  if (!result) {
    return run.state === "done" || run.status === "waiting" ? []
      : h("div", { class: "working", "aria-hidden": "true" }, h("div", { class: "bar" }));
  }
  const out = [];
  if (result.pauses.length) {
    out.push(h("div", { class: "panel waiting-panel" }, h("h2", {}, "Waiting for you"),
      result.pauses.map((p) => {
        const errors = h("div", {});
        return h("div", {}, h("p", {}, h("strong", {}, p.label), ": ", p.title),
          h("button", { type: "button", class: "primary", onclick: (event) => act(event.currentTarget, async () => {
            const next = await api("POST", `/cards/${p.id}/resume`, {});
            location.hash = `#/run/${next.id}`;
          }, errors) }, "Answer now"), errors);
      })));
  }
  if (result.text || result.values.length) {
    out.push(h("section", { class: "panel answer", "aria-labelledby": "answer-title" },
      h("h2", { id: "answer-title" }, "Answer"),
      result.text ? h("p", { class: "answer-text" }, result.text) : null,
      result.values.length ? h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "Values and their sources" },
        h("table", {}, h("thead", {}, h("tr", {}, ["Value", "What", "Source", "How long it holds"].map((t) => h("th", { scope: "col" }, t)))),
          h("tbody", {}, result.values.map((v) => h("tr", {},
            h("th", { scope: "row" }, v.value), h("td", {}, v.name),
            h("td", {}, v.url ? link(v.url, host(v.url)) : "your words", h("div", { class: "small muted" }, "read ", clock(v.read_at))),
            h("td", {}, v.freshness === "stale" ? "may be out of date" : holds(v.fresh_until))))))) : null));
  }
  if (result.causes.length) {
    out.push(h("section", { class: "panel notes", "aria-labelledby": "causes-title" },
      h("h2", { id: "causes-title" }, "What was not done"),
      h("ul", {}, result.causes.map((c) => h("li", {}, h("strong", {}, c.kind), c.detail ? ": " + c.detail : "")))));
  }
  const cost = result.cost;
  out.push(h("p", { class: "muted small" }, `${cost.model_calls} model call${cost.model_calls === 1 ? "" : "s"} · `
    + `${cost.input_tokens + cost.output_tokens} tokens` + (result.requests !== undefined ? ` · ${result.requests} requests · ${result.seconds} s` : "")));
  return out;
}

// Runs kept in the store
function historyView(root) {
  const body = h("div", {}, h("p", { class: "muted" }, "Loading…"));
  root.replaceChildren(...page("Runs", body));
  async function update() {
    try {
      const past = await api("GET", "/runs");
      const live = state?.runs || [];
      paint(body, [live, past], () => {
        const waiting = past.filter((r) => r.pause);
        return [
          waiting.length ? h("section", { class: "panel" }, h("h2", {}, "Waiting for you from before"),
            h("ul", { class: "items" }, waiting.map((r) => {
              const errors = h("div", {});
              return h("li", { class: "item" }, h("span", { class: "item-main" }, h("span", { class: "item-title" }, r.goal),
                h("span", { class: "muted small" }, r.pause_label + (r.asked_by ? ` · asked by ${r.asked_by}` : ""))),
              h("button", { type: "button", class: "primary", "data-key": r.pause, onclick: (event) => act(event.currentTarget, async () => {
                const next = await api("POST", `/cards/${r.pause}/resume`, {});
                location.hash = `#/run/${next.id}`;
              }, errors) }, "Review"), errors);
            }))) : null,
          live.length ? h("section", {}, h("h2", {}, "This session"), h("ul", { class: "items" }, live.map(runItem))) : null,
          past.length ? h("section", {}, h("h2", {}, "Earlier"), h("ul", { class: "items" }, past.map((r) => runItem({ ...r, url: "" })))) : null,
          !live.length && !past.length ? empty("runs", "No runs yet", h("p", {}, h("a", { href: "#/" }, "Give Hydra a goal"))) : null,
        ];
      });
    } catch (error) {
      paint(body, error.message, () => problem(error.message));
    }
  }
  update();
  return update;
}

const EVERY = [["15m", "every 15 minutes"], ["1h", "every hour"], ["6h", "every 6 hours"], ["1d", "once a day"]];

function watchesView(root) {
  const what = h("textarea", { id: "watch-what", rows: "2", required: true, maxlength: "2000", "data-key": "what" });
  const url = h("input", { id: "watch-url", type: "text", inputmode: "url", required: true, placeholder: "https://example.com" });
  const every = h("select", { id: "watch-every" }, EVERY.map(([v, t]) => h("option", { value: v, selected: v === "1h" }, t)));
  const rows = h("input", { id: "watch-collect", type: "checkbox" });
  const errors = h("div", {});
  const submit = h("button", { type: "submit", class: "primary" }, "Add watch");
  const form = h("form", { class: "panel", novalidate: true, "aria-labelledby": "watch-new", onsubmit: (event) => {
    event.preventDefault();
    act(submit, async () => {
      await api("POST", "/watches", { what: what.value, url: url.value, every: every.value, collection: rows.checked });
      what.value = "";
      announce("Watch added.");
    }, errors);
  } },
  h("h2", { id: "watch-new" }, "New watch"),
  h("label", { for: "watch-what" }, "What should Hydra check?"), what,
  h("div", { class: "row" }, h("div", {}, h("label", { for: "watch-url" }, "Site"), url),
    h("div", {}, h("label", { for: "watch-every" }, "How often"), every)),
  h("label", { class: "check" }, rows, " Watch a list of records (a collection)"),
  errors, h("div", { class: "buttons" }, submit));
  const list = h("div", {});
  root.replaceChildren(...page("Watches",
    h("p", { class: "muted" }, "Watches only read: they never send or buy anything. They run while this screen or ",
      h("code", {}, "hydra watch"), " is running."), form, list));
  async function update() {
    try {
      const watches = await api("GET", "/watches");
      paint(list, [watches, state?.watch_checks], () => watches.length
        ? h("ul", { class: "watches" }, watches.map(watchItem))
        : empty("watch", "No watches", h("p", {}, "Add one above to hear only what changed.")));
    } catch (error) {
      paint(list, error.message, () => problem(error.message));
    }
  }
  function watchItem(w) {
    const errors = h("div", {});
    const last = w.last;
    return h("li", { class: "panel" },
      h("div", { class: "watch-head" }, h("h2", {}, w.what), last ? chip(last.status) : null),
      h("p", { class: "muted small" }, link(w.url, host(w.url)), ` · every ${span(w.every_s)} · checked ${w.runs} time${w.runs === 1 ? "" : "s"}`,
        ` · next ${when(w.next_due)}`),
      last ? h("div", {}, h("p", { class: "small" }, `Last check ${when(last.at)}`, last.detail ? `: ${last.detail}` : ""),
        last.first ? h("p", { class: "muted small" }, "First result stored; changes show from the next check.")
          : last.changes.length ? h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": "What changed" },
            h("table", {}, h("thead", {}, h("tr", {}, ["Change", "Name", "Now", "Was", "Source"].map((t) => h("th", { scope: "col" }, t)))),
              h("tbody", {}, last.changes.map((c) => h("tr", {}, h("td", {}, c.kind), h("th", { scope: "row" }, c.name),
                h("td", {}, c.value), h("td", {}, c.was || ""), h("td", {}, link(c.source, host(c.source))))))))
            : h("p", { class: "muted small" }, "Nothing changed.")) : null,
      errors,
      h("div", { class: "buttons" },
        h("button", { type: "button", "data-key": "check-" + w.id, disabled: w.checking,
          onclick: (event) => act(event.currentTarget, () => api("POST", `/watches/${w.id}/check`, {}), errors) },
        w.checking ? "Checking…" : "Check now"),
        h("button", { type: "button", class: "ghost", "data-key": "remove-" + w.id, onclick: (event) => {
          if (!window.confirm("Remove this watch and its results?")) return;
          act(event.currentTarget, () => api("POST", `/watches/${w.id}/remove`, {}), errors);
        } }, "Remove")));
  }
  update();
  return update;
}

function collectionTable(found, title) {
  const head = h("p", { class: "meta" }, chip(found.status),
    h("span", {}, `${found.count} record${found.count === 1 ? "" : "s"}`), found.reason ? h("span", { class: "muted" }, found.reason) : null);
  const changes = found.changes ? h("p", { class: "small" }, "Since the last time: " +
    Object.entries(found.changes).map(([k, n]) => `${n} ${k}`).join(", ")) : null;
  // A kept collection has each row's read time; one just collected also has each value's page.
  const sourced = found.rows.some((row) => row.sources.some(Boolean));
  const table = found.rows.length ? h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": title },
    h("table", {}, h("thead", {}, h("tr", {}, found.fields.map((f) => h("th", { scope: "col" }, f)),
      h("th", { scope: "col" }, sourced ? "Source" : "Read"))),
      h("tbody", {}, found.rows.map((row) => {
        const source = row.sources.find(Boolean) || "";
        return h("tr", {}, row.values.map((v, i) => (i === 0 ? h("th", { scope: "row" }, v) : h("td", {}, v))),
          h("td", {}, source ? link(source, host(source)) : "",
            row.read_at ? h("div", { class: "small muted" }, sourced ? "read " : "", when(row.read_at)) : null));
      })))) : null;
  const more = found.count > found.rows.length ? h("p", { class: "muted small" }, `Showing ${found.rows.length}; export for all.`) : null;
  return h("section", { class: "panel" }, h("h2", {}, title), head, changes, table, more);
}

function collectionsView(root, job) {
  if (job) return collectionView(root, job);
  const what = h("input", { id: "c-what", type: "text", required: true, maxlength: "2000",
    placeholder: "books with title, price and availability", "data-key": "what" });
  const url = h("input", { id: "c-url", type: "text", inputmode: "url", required: true, placeholder: "https://example.com" });
  const limit = h("input", { id: "c-limit", type: "number", min: "1", inputmode: "numeric" });
  const errors = h("div", {});
  const submit = h("button", { type: "submit", class: "primary" }, "Collect");
  const form = h("form", { class: "panel", novalidate: true, "aria-labelledby": "c-new", onsubmit: (event) => {
    event.preventDefault();
    act(submit, async () => {
      const run = await api("POST", "/collections", { what: what.value, url: url.value, limit: limit.value ? Number(limit.value) : null });
      location.hash = `#/run/${run.id}`;
    }, errors);
  } },
  h("h2", { id: "c-new" }, "Collect every record of a kind"),
  h("label", { for: "c-what" }, "Which records, with which fields?"), what,
  h("div", { class: "row" }, h("div", {}, h("label", { for: "c-url" }, "Site"), url),
    h("div", {}, h("label", { for: "c-limit" }, "At most (optional)"), limit)),
  errors, h("div", { class: "buttons" }, submit));
  const list = h("div", {});
  root.replaceChildren(...page("Collections", form, list));
  async function update() {
    try {
      const found = await api("GET", "/collections");
      paint(list, found, () => found.length
        ? [h("h2", {}, "Kept collections"), h("ul", { class: "items" }, found.map((c) => h("li", {},
          h("a", { class: "item", href: `#/collection/${c.job}`, "data-key": c.job },
            h("span", { class: "item-main" }, h("span", { class: "item-title" }, c.what),
              h("span", { class: "muted small" }, `${host(c.url)} · ${c.count} records · ${when(c.at)}`)), chip(c.status)))))]
        : empty("rows", "No collections yet", h("p", {}, "Hydra finds the site’s best source and reads only what serves the request.")));
    } catch (error) {
      paint(list, error.message, () => problem(error.message));
    }
  }
  update();
  return update;
}

function collectionView(root, job) {
  const body = h("div", {}, h("p", { class: "muted" }, "Loading…"));
  root.replaceChildren(...page("Collection", h("p", {}, h("a", { href: "#/collections" }, "All collections")), body));
  async function download(kind) {
    const file = await api("GET", `/collections/${job}/export?format=${kind}`);
    const blob = new Blob([file.text], { type: kind === "csv" ? "text/csv" : "application/json" });
    const anchor = h("a", { href: URL.createObjectURL(blob), download: file.filename });
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
  }
  async function update() {
    try {
      const found = await api("GET", `/collections/${job}`);
      paint(body, found, () => {
        const errors = h("div", {});
        return [h("p", { class: "goal" }, found.what), h("p", { class: "meta" }, link(found.url, host(found.url)), h("span", { class: "muted" }, "collected " + when(found.at))),
          h("div", { class: "buttons" }, ["csv", "json"].map((kind) => h("button", { type: "button",
            onclick: (event) => act(event.currentTarget, () => download(kind), errors) }, "Export " + kind.toUpperCase()))),
          errors, collectionTable(found, "Records")];
      });
    } catch (error) {
      paint(body, error.message, () => problem(error.message));
    }
  }
  update();
  return null;
}

function commandsView(root) {
  const filter = h("input", { id: "cmd-filter", type: "search", placeholder: "Filter by name, site or description", "data-key": "filter" });
  const count = h("p", { class: "muted small", role: "status" });
  const list = h("div", {});
  let sites = [];
  function draw() {
    const query = filter.value.trim().toLowerCase();
    const shown = sites.map((s) => ({ ...s, commands: s.commands.filter((c) =>
      !query || `${s.site} ${c.name} ${c.description}`.toLowerCase().includes(query)) })).filter((s) => s.commands.length);
    const total = shown.reduce((n, s) => n + s.commands.length, 0);
    const words = sites.length ? `${total} command${total === 1 ? "" : "s"}` : "";
    if (count.textContent !== words) count.textContent = words;
    paint(list, shown, () => shown.length ? shown.map((s, i) => h("section", { class: "panel", "aria-labelledby": `site-${i}` },
      h("h2", { id: `site-${i}` }, s.site),
      h("div", { class: "table-wrap", tabindex: "0", role: "region", "aria-label": `Commands on ${s.site}` },
        h("table", {}, h("thead", {}, h("tr", {}, ["Command", "What it does", "Kind", "State", "Learned from"].map((t) => h("th", { scope: "col" }, t)))),
          h("tbody", {}, s.commands.map((c) => h("tr", {},
            h("th", { scope: "row" }, h("code", {}, `${c.name}(${c.params.join(", ")})`)),
            h("td", {}, c.description),
            h("td", {}, h("span", { class: `chip ${c.changes ? "warn" : "ok"}` }, c.changes ? c.effect : "reads")),
            h("td", {}, c.usable ? c.state : "retired", h("div", { class: "small muted" }, c.checked_at ? "checked " + when(c.checked_at) : "not checked yet")),
            h("td", {}, c.published ? `${c.source} (published)` : c.source))))))))
      : empty("commands", query ? "No command matches" : "No commands yet",
        h("p", {}, "Hydra keeps the commands it learns from a site, and a repeated goal then needs no model call.")));
  }
  filter.addEventListener("input", draw);
  root.replaceChildren(...page("Commands", h("label", { for: "cmd-filter" }, "Find a command"), filter, count, list));
  async function update() {
    try {
      sites = await api("GET", "/commands");
      draw();
    } catch (error) {
      paint(list, error.message, () => problem(error.message));
    }
  }
  update();
  return update;
}

// ---- routing and live updates ------------------------------------------------

const ROUTES = { "": ["ask", askView], history: ["history", historyView], run: ["history", runView],
  watches: ["watches", watchesView], collections: ["collections", collectionsView],
  collection: ["collections", collectionView], commands: ["commands", commandsView] };

function route(initial) {
  const [, name = "", id = ""] = location.hash.match(/^#\/([^/]*)\/?([\w-]*)/) || [];
  const [nav, view] = ROUTES[name] || ROUTES[""];
  for (const a of document.querySelectorAll("[data-nav]")) {
    if (a.dataset.nav === nav) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  const root = h("div", { class: "page" });
  $("view").replaceChildren(root);
  current = { name, id };
  current.update = view(root, id);
  if (state && current.update) current.update();
  if (!initial) {
    window.scrollTo(0, 0); // the cards that need the person stay in view
    root.querySelector("h1")?.focus({ preventScroll: true });
  }
}

function applyState(next) {
  state = next;
  const rules = next.approvals === "all"
    ? "Hydra asks before every change."
    : "Hydra asks before payments and before a new command’s first use. Free steps that can be undone, like a basket add, go ahead.";
  paint($("rules"), [next.approvals, next.model, next.scripted], () => [
    h("span", {}, icon("shield"), " ", rules),
    h("span", { class: "muted" }, next.scripted ? "Scripted plan: a wiring check, not a model."
      : next.model ? `Model: ${next.model}` : "No model is configured (set HYDRA_LLM_BASE_URL)."),
  ]);
  renderCards(next.cards);
  current?.update?.();
}

async function poll() {
  let revision = 0, failures = 0;
  for (;;) {
    try {
      const next = await api("GET", `/state?since=${revision}`);
      failures = 0;
      $("offline").hidden = true;
      if (next.revision !== revision) {
        revision = next.revision;
        applyState(next);
      }
    } catch (error) {
      if (error.status === 401) return locked(error.message);
      failures += 1;
      if (failures > 1) $("offline").hidden = false;
      await new Promise((resolve) => setTimeout(resolve, Math.min(5000, 500 * failures)));
    }
  }
}

function locked(message) {
  $("cards").hidden = true;
  $("rules").replaceChildren();
  $("view").replaceChildren(...page("Not connected",
    empty("lock", "Open Hydra from your terminal", h("p", {}, message),
      h("p", {}, "Run ", h("code", {}, "hydra ui"), ", or press Enter in the terminal where it runs."))));
}

// ---- theme and keys -------------------------------------------------------------

const THEMES = { auto: ["Auto", "follow system"], light: ["Light", "light"], dark: ["Dark", "dark"] };

function setTheme(name) {
  const [short, long] = THEMES[name] || THEMES.auto;
  if (name === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = name;
  localStorage.setItem("hydra-theme", name);
  $("theme-icon").replaceChildren(icon(THEMES[name] ? name : "auto"));
  $("theme-name").textContent = short;
  $("theme").setAttribute("aria-label", `Theme: ${long}`);
}

function nextTheme() {
  const order = Object.keys(THEMES);
  setTheme(order[(order.indexOf(localStorage.getItem("hydra-theme") || "auto") + 1) % order.length]);
}

function keys(event) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
  const target = event.target;
  if (target.closest("input, textarea, select, [contenteditable]") || $("help").open) return;
  if (!$("single-keys").checked) return;
  const go = (hash) => {
    event.preventDefault();
    if (location.hash === hash) route();
    else location.hash = hash;
  };
  switch (event.key) {
    case "n": go("#/"); break;
    case "r": go("#/history"); break;
    case "w": go("#/watches"); break;
    case "c": go("#/collections"); break;
    case "m": go("#/commands"); break;
    case "t": event.preventDefault(); nextTheme(); break;
    case "?": event.preventDefault(); $("help").showModal(); break;
    case "a": {
      const card = document.querySelector("#card-list .card h3");
      if (card) { event.preventDefault(); card.focus(); card.scrollIntoView({ block: "start" }); }
      break;
    }
    default:
  }
}

async function start() {
  setTheme(localStorage.getItem("hydra-theme") || "auto");
  $("single-keys").checked = localStorage.getItem("hydra-keys") !== "off";
  $("single-keys").addEventListener("change", (e) => localStorage.setItem("hydra-keys", e.target.checked ? "on" : "off"));
  $("theme").addEventListener("click", nextTheme);
  $("help-open").addEventListener("click", () => $("help").showModal());
  $("skip").addEventListener("click", (event) => { event.preventDefault(); $("view").focus(); });
  document.addEventListener("keydown", keys);
  try {
    await redeem();
  } catch (error) {
    return locked(error.message);
  }
  if (!token) return locked("This tab has no session.");
  window.addEventListener("hashchange", () => route());
  route(true);
  poll();
}

start();
