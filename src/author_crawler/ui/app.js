"use strict";

// Everything that comes from Python (addresses, website names, notes, errors)
// is put on the page with textContent only, never as HTML.

const $ = (id) => document.getElementById(id);

const STAGES = {
  "": "Getting ready",
  "ingest": "Reading your list",
  "crawl": "Visiting websites",
  "analyze": "Looking for email addresses",
  "rescan": "Checking extra contact pages",
  "analyze (rescanned pages)": "Looking through the extra pages",
  "export": "Writing your files",
};
const STATUSES = {
  "ok": "Ready to email",
  "form only": "Contact form only",
  "check by hand": "Check by hand",
  "nothing found": "Nothing found",
  "repeat": "Listed on another site",
  "do not email": "Do not email",
};
const RUN_STATES = {
  running: "Running", stopping: "Stopping", finished: "Finished", stopped: "Stopped", failed: "Did not finish",
};
const COLUMNS = ["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note"];

let setup = null;      // get_state()
let key = null;        // get_key()
let file = null;       // the chosen list
let status = null;     // get_status()
let runs = [];         // list_runs()
let rows = [];         // the results on screen
let pending = false;   // a start, resume or stop is being sent
let polling = false;

async function call(name, ...args) {
  try {
    const reply = await window.pywebview.api[name](...args);
    return reply || { error: "Something went wrong." };
  } catch (e) {
    return { error: "Something went wrong." };
  }
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

const isBusy = () => Boolean(status && (status.busy || status.state === "running" || status.state === "stopping"));

function money(cost) {
  if (!cost) return "$0.00";
  return cost < 0.01 ? "less than $0.01" : "$" + cost.toFixed(2);
}

function when(utc) {
  if (!utc) return "";
  const date = new Date(utc.replace(" ", "T") + "Z");
  return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function fillCounts(list, counts) {
  list.replaceChildren(...Object.keys(STATUSES)
    .filter((s) => counts[s])
    .map((s) => el("li", `${STATUSES[s]}: ${counts[s]}`)));
}

// ── Screens ──

function show(screen) {
  for (const tab of document.querySelectorAll(".tab")) {
    const on = tab.dataset.screen === screen;
    if (on) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
    $("screen-" + tab.dataset.screen).hidden = !on;
  }
  if (screen === "results") openResults($("pick-run").value);
  if (screen === "settings") {
    refreshKey();
    $("list-message").textContent = "";
    refreshList();
  }
}

// ── Run ──

function renderSetup() {
  const failed = setup && setup.browser === "failed";
  $("setup").hidden = Boolean(setup && setup.ready);
  if (!setup || setup.ready) return;
  const percent = typeof setup.percent === "number" ? setup.percent : null;
  $("setup-text").textContent = failed
    ? setup.error || "The browser could not be downloaded."
    : "Getting the browser the app needs. This can take a few minutes the first time."
      + (percent === null ? "" : ` ${percent}%`);
  $("setup-bar").hidden = failed;
  if (percent === null) $("setup-bar").removeAttribute("value");
  else $("setup-bar").value = percent;
  $("setup-retry").hidden = !failed;
}

function renderStart() {
  let why = "";
  if (isBusy()) why = "A run is in progress.";
  else if (!setup || !setup.ready) why = "Waiting for the app to finish getting ready.";
  else if (!key || !key.set) why = "Add your API key in Settings first.";
  else if (!file) why = "Choose a list first.";
  $("start").disabled = Boolean(why) || pending;
  $("start-why").textContent = why;
  $("choose").disabled = isBusy();
}

function renderCurrent() {
  const s = status;
  $("current").hidden = !s || s.state === "idle";
  if ($("current").hidden) return;
  const busy = isBusy();
  $("current-title").textContent = `${s.file_name || "Run"}: ${RUN_STATES[s.state] || s.state}`;
  $("current-stage").hidden = !busy;
  $("current-stage").textContent = s.state === "stopping"
    ? "Stopping and saving what is finished…" : (STAGES[s.stage] || "Working") + "…";
  $("current-bar").hidden = !busy;
  if (s.total > 0) {
    $("current-bar").max = s.total;
    $("current-bar").value = s.done;
  } else {
    $("current-bar").removeAttribute("value");
  }
  $("current-count").textContent = busy && s.total > 0 ? `${s.done} of ${s.total} websites` : "";
  fillCounts($("current-counts"), s.counts || {});
  $("current-cost").textContent = `Claude cost${busy ? " so far" : ""}: ${money(s.cost)}`;
  $("current-error").textContent = s.error || "";
  $("stop").hidden = !busy;
  $("stop").disabled = s.state !== "running" || pending;
}

function renderRuns() {
  $("no-runs").hidden = runs.length > 0;
  $("runs").replaceChildren(...runs.map((run) => {
    const item = el("li");
    const live = isBusy() && status.run_id === run.id;
    const head = el("div");
    head.append(el("strong", run.file_name || `Run ${run.id}`),
      el("span", `  ${when(run.started_at)} · ${RUN_STATES[live ? status.state : run.state] || run.state}`, "muted"));
    item.append(head);
    if (!live) {
      const counts = el("ul", undefined, "counts");
      fillCounts(counts, run.counts);
      item.append(counts);
      if (run.sites) item.append(el("p", `${run.sites} websites · Claude cost: ${money(run.cost)}`, "muted"));
      if (run.error) item.append(el("p", run.error, "error"));
      const actions = el("div", undefined, "row");
      if (run.can_resume) {
        const resume = el("button", "Resume");
        resume.type = "button";
        resume.disabled = isBusy() || pending || !(setup && setup.ready && key && key.set);
        resume.addEventListener("click", () => resumeRun(run.id));
        actions.append(resume);
      }
      if (run.has_results) {
        const view = el("button", "View results");
        view.type = "button";
        view.addEventListener("click", () => { fillRunPicker(run.id); show("results"); });
        actions.append(view);
      }
      item.append(actions);
    }
    return item;
  }));
}

function renderRun() {
  renderSetup();
  renderStart();
  renderCurrent();
  renderRuns();
}

async function refreshRuns() {
  const reply = await call("list_runs");
  if (reply.error) {
    $("run-error").textContent = reply.error;
    return;
  }
  runs = reply.runs;
  fillRunPicker($("pick-run").value);
  renderRun();
}

async function poll() {
  if (polling) return;
  polling = true;
  while (true) {
    const reply = await call("get_status");
    if (!reply.error) status = reply;
    renderStart();
    renderCurrent();
    if (!reply.error && !reply.busy) break;
    await new Promise((done) => setTimeout(done, 700));
  }
  polling = false;
  await refreshRuns();
}

async function launch(name, argument) {
  if (pending) return;
  pending = true;
  $("run-error").textContent = "";
  renderRun();
  const reply = await call(name, argument);
  pending = false;
  if (reply.error) {
    $("run-error").textContent = reply.error;
    renderRun();
    return;
  }
  status = { run_id: reply.run_id, state: "running", busy: true, stage: "", done: 0, total: 0, counts: {}, cost: 0 };
  renderRun();
  window.scrollTo(0, 0);
  await refreshRuns();
  poll();
}

const resumeRun = (id) => launch("resume", id);

async function chooseFile() {
  $("run-error").textContent = "";
  const reply = await call("choose_file");
  if (reply.error) $("run-error").textContent = reply.error;
  else if (reply.path) {
    file = reply.path;
    $("file-name").textContent = reply.name;
  }
  renderStart();
}

async function watchSetup() {
  while (true) {
    const reply = await call("get_state");
    if (!reply.error) {
      setup = reply;
      if (reply.key && !reply.key.error) key = reply.key;
    } else {
      $("run-error").textContent = reply.error;
    }
    renderRun();
    renderKey();
    if (setup && setup.browser !== "installing") break;
    await new Promise((done) => setTimeout(done, 1000));
  }
}

// ── Results ──

function fillRunPicker(selected) {
  const usable = runs.filter((r) => r.has_results);
  $("pick-run").replaceChildren(...usable.map((r) => {
    const option = el("option", `${r.file_name || "Run " + r.id} (${when(r.started_at)})`);
    option.value = r.id;
    return option;
  }));
  if (usable.some((r) => String(r.id) === String(selected))) $("pick-run").value = String(selected);
}

function renderStatusPicker(counts, total) {
  const all = el("option", `All (${total})`);
  all.value = "";
  $("pick-status").replaceChildren(all, ...Object.keys(STATUSES).filter((s) => counts[s]).map((s) => {
    const option = el("option", `${STATUSES[s]} (${counts[s]})`);
    option.value = s;
    return option;
  }));
}

// One address a line; those on the do-not-email list are coloured and say so.
function addressCell(value, listed) {
  const cell = el("td");
  for (const address of value.split("; ")) {
    const line = el("div");
    if (listed.includes(address)) {
      line.className = "dne";
      line.append(el("span", address), " ", el("strong", "Do not email"));
    } else {
      line.textContent = address;
    }
    cell.append(line);
  }
  return cell;
}

function renderTable() {
  const wanted = $("pick-status").value;
  const body = document.createDocumentFragment();
  for (const row of rows) {
    if (wanted && row.status !== wanted) continue;
    const tr = el("tr");
    for (const column of COLUMNS) {
      const value = row[column] || "";
      const listed = row.do_not_email && row.do_not_email[column];
      if (listed) tr.append(addressCell(value, listed));
      else tr.append(el("td", column === "status" ? STATUSES[value] || value : value));
    }
    body.append(tr);
  }
  $("table").querySelector("tbody").replaceChildren(body);
}

let asked = 0;

async function openResults(runId) {
  const mine = ++asked;
  rows = [];
  $("table").hidden = true;
  $("save").disabled = true;
  renderStatusPicker({}, 0);
  $("results-message").className = "muted";
  $("results-list-error").textContent = "";
  if (!runId) {
    $("results-message").textContent = "There are no results yet. Finish a run first.";
    return;
  }
  $("results-message").textContent = "Loading…";
  const reply = await call("results", Number(runId));
  if (mine !== asked) return;  // another run was picked meanwhile
  if (reply.error) {
    $("results-message").className = "error";
    $("results-message").textContent = reply.error;
    return;
  }
  rows = reply.rows;
  $("results-list-error").textContent = reply.list_error || "";
  renderStatusPicker(reply.counts, reply.total);
  renderTable();
  $("table").hidden = false;
  $("save").disabled = false;
  $("results-message").textContent = "Save CSV saves every website, plus a mailing list beside it.";
}

async function save() {
  $("save").disabled = true;
  const reply = await call("save_results", Number($("pick-run").value));
  $("save").disabled = false;
  $("results-message").className = reply.error ? "error" : "muted";
  if (reply.error) $("results-message").textContent = reply.error;
  else if (reply.saved) {
    $("results-message").textContent = `Saved ${reply.csv_path} and the mailing list ${reply.mail_list_path}`;
  }
}

// ── Settings ──

function renderKey() {
  if (!key) return;
  $("key-status").textContent = !key.set ? "No key is saved yet."
    : key.source === "keychain" ? `A key is saved. It ends in ${key.last4}.`
      : `Using a key already set on this computer. It ends in ${key.last4}.`;
  $("key-save").textContent = key.set ? "Replace key" : "Save key";
  $("key-remove").hidden = key.source !== "keychain" || !$("key-confirm").hidden;
  $("key-save").disabled = isBusy();
  $("key-remove").disabled = isBusy();
}

async function refreshKey() {
  $("key-message").textContent = "";
  $("key-confirm").hidden = true;
  const reply = await call("get_key");
  if (reply.error) {
    $("key-message").className = "error";
    $("key-message").textContent = reply.error;
    return;
  }
  key = reply;
  renderKey();
  renderRun();
}

async function changeKey(name, done, ...args) {
  const reply = await call(name, ...args);
  $("key-confirm").hidden = true;
  $("key-message").className = reply.error ? "error" : "muted";
  $("key-message").textContent = reply.error || done;
  if (!reply.error) {
    key = reply;
    $("key-input").value = "";
  }
  renderKey();
  renderRun();
}

// ── Do-not-email list ──

const entries = (n) => `${n} ${n === 1 ? "entry" : "entries"}`;

async function refreshList() {
  const reply = await call("get_do_not_email");
  $("list-count").className = reply.error ? "error" : "";
  $("list-count").textContent = reply.error || `The list has ${entries(reply.count)}.`;
}

async function addToList(name, ...args) {
  $("list-import").disabled = $("list-add").disabled = true;
  $("list-message").textContent = "";
  const reply = await call(name, ...args);
  $("list-import").disabled = $("list-add").disabled = false;
  if (reply.cancelled) return;
  $("list-message").className = reply.error ? "error" : "muted";
  if (reply.error) {
    $("list-message").textContent = reply.error;
  } else {
    const domains = reply.domains === 1 ? " (1 is a whole domain)"
      : reply.domains ? ` (${reply.domains} are whole domains)` : "";
    $("list-message").textContent = reply.added
      ? `Added ${reply.added} new ${reply.added === 1 ? "entry" : "entries"}${domains}.`
      : "Nothing new: all of it is already on the list.";
    if (name === "add_do_not_email") $("list-input").value = "";
  }
  await refreshList();
}

// ── Start ──

let started = false;

function init() {
  if (started || !(window.pywebview && window.pywebview.api && window.pywebview.api.get_state)) return;
  started = true;
  watchSetup();
  poll();
}

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => show(tab.dataset.screen));
}
$("choose").addEventListener("click", chooseFile);
$("start").addEventListener("click", () => launch("start", file));
$("stop").addEventListener("click", async () => {
  $("stop").disabled = true;
  const reply = await call("stop");
  if (reply.error) $("run-error").textContent = reply.error;
});
$("setup-retry").addEventListener("click", async () => {
  await call("retry_setup");
  watchSetup();
});
$("pick-run").addEventListener("change", () => openResults($("pick-run").value));
$("pick-status").addEventListener("change", renderTable);
$("save").addEventListener("click", save);
$("key-form").addEventListener("submit", (event) => {
  event.preventDefault();
  changeKey("save_key", "Key saved.", $("key-input").value);
});
$("key-remove").addEventListener("click", () => { $("key-confirm").hidden = false; renderKey(); });
$("key-no").addEventListener("click", () => { $("key-confirm").hidden = true; renderKey(); });
$("key-yes").addEventListener("click", () => changeKey("delete_key", "Key removed."));
$("list-import").addEventListener("click", () => addToList("import_do_not_email"));
$("list-form").addEventListener("submit", (event) => {
  event.preventDefault();
  addToList("add_do_not_email", $("list-input").value);
});
// A file dropped on the window must not replace the page with it.
for (const type of ["dragover", "drop"]) {
  window.addEventListener(type, (event) => event.preventDefault());
}

window.addEventListener("pywebviewready", init);
init();
