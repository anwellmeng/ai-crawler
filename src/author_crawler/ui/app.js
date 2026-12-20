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
let review = null;     // preview_list() of the chosen list
let older = null;      // what to do with the older results: "all", "some" or "none"
let picked = new Set(); // the websites chosen under "Choose websites"
let previewing = 0;    // counts previews, so a late answer for an earlier list is ignored
let status = null;     // get_status()
let runs = [];         // list_runs()
let pending = false;   // a start, resume, retry, refresh or stop is being sent
let confirming = null; // id of the run whose "Refresh all…" is being confirmed
let polling = false;
let watchingSetup = false;

// A top-level "error" in a reply means only that the call failed. State
// (status, setup, runs) carries a "problem" instead. `bridge` marks a call that
// never reached Python.
async function call(name, ...args) {
  try {
    const reply = await window.pywebview.api[name](...args);
    return reply || { error: "Lost contact with the app.", bridge: true };
  } catch (e) {
    return { error: "Lost contact with the app.", bridge: true };
  }
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

const isBusy = () => Boolean(status && (status.busy || status.state === "running" || status.state === "stopping"));

// A failure the app understood: its sentence, the button that fixes it, and the
// technical text (already cleaned of keys and addresses) behind "Show details".
function renderProblem(container, problem) {
  const signature = JSON.stringify(problem || null);
  if (container.dataset.shown === signature) return;  // keep an opened "details" open while polling
  container.dataset.shown = signature;
  container.replaceChildren();
  if (!problem) return;
  container.append(el("p", problem.message, "error"));
  const row = el("div", undefined, "row");
  const label = PROBLEM_BUTTONS[problem.action];
  if (label) {
    const button = el("button", label);
    button.type = "button";
    button.addEventListener("click", () => PROBLEM_ACTIONS[problem.action]());
    row.append(button);
  }
  if (problem.details) {
    const toggle = el("button", "Show details");
    toggle.type = "button";
    const details = el("pre", problem.details, "details");
    details.hidden = true;
    toggle.addEventListener("click", () => {
      details.hidden = !details.hidden;
      toggle.textContent = details.hidden ? "Show details" : "Hide details";
    });
    row.append(toggle);
    container.append(row, details);
    return;
  }
  if (row.children.length) container.append(row);
}

const PROBLEM_BUTTONS = { open_settings: "Open Settings", retry_download: "Retry download", try_again: "Try again" };
const PROBLEM_ACTIONS = {
  open_settings: () => { show("settings"); $("key-input").focus(); },
  retry_download: () => retrySetup(),
  try_again: () => retrySetup(),
};

function money(cost) {
  if (!cost) return "$0.00";
  return cost < 0.01 ? "less than $0.01" : "$" + cost.toFixed(2);
}

function when(utc) {
  if (!utc) return "";
  const date = new Date(utc.replace(" ", "T") + "Z");
  return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

const runName = (run) => run.name || run.file_name || `Run ${run.id}`;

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
  if (screen === "results") {
    closeRename();
    openResults($("pick-run").value);
  }
  if (screen === "settings") {
    refreshKey();
    refreshSettings();
    $("list-message").textContent = "";
    $("list-filter").value = "";
    selected.clear();
    anchor = null;
    refreshList();
  }
}

// ── Run ──

function renderSetup() {
  const failed = Boolean(setup && setup.browser === "failed");
  $("setup").hidden = Boolean(setup && setup.ready);
  if (!setup || setup.ready) return;
  const percent = typeof setup.percent === "number" ? setup.percent : null;
  $("setup-text").textContent = failed ? ""
    : "Getting the browser the app needs. This can take a few minutes the first time."
      + (percent === null ? "" : ` ${percent}%`);
  $("setup-bar").hidden = failed;
  if (percent === null) $("setup-bar").removeAttribute("value");
  else $("setup-bar").value = percent;
  renderProblem($("setup-problem"), failed ? setup.setup_problem || FALLBACK_SETUP_PROBLEM : null);
}

const FALLBACK_SETUP_PROBLEM = {
  kind: "browser_download", message: "The browser could not be downloaded.", action: "retry_download", details: null,
};

function renderStart() {
  let why = "";
  if (isBusy()) why = "A run is in progress.";
  else if (collectionBusy()) why = "A collection is in progress.";
  else if (discoveryBusy()) why = "An award is being added.";
  else if (!setup || !setup.ready) why = "Waiting for the app to finish getting ready.";
  else if (!key || !key.set) why = "Add your API key in Settings first.";
  else if (!file) why = "Choose a list first.";
  else if (!review) why = "Reading the list…";
  else if (review.outdated.length && !older) why = "Choose what to do with the older results.";
  else if (older === "some" && picked.size === 0) why = "Tick the websites to refresh, or choose Reuse all.";
  $("start").disabled = Boolean(why) || pending;
  $("cancel-review").hidden = !file;
  $("cancel-review").disabled = pending;
  $("start-why").textContent = why;
  $("choose").disabled = isBusy();
  for (const button of document.querySelectorAll(".collect-open, .review-again")) {
    button.disabled = isBusy() || collectionBusy() || discoveryBusy();
  }
  $("add-award").disabled = isBusy() || collectionBusy() || discoveryBusy();
  if ($("collect-selected")) renderSelection();
  renderEstimate();
}

function money2(x) {
  return "$" + x.toFixed(2);
}

// The estimate follows the choice about older results: the page adds those sites itself.
function renderEstimate() {
  const line = $("review-estimate");
  if (!review || !review.estimate) { line.textContent = ""; return; }
  const e = review.estimate;
  if (e.per_site === null) { line.textContent = "No estimate yet"; return; }
  const extra = older === "all" ? review.outdated.length : older === "some" ? picked.size : 0;
  const n = e.sites + extra;
  line.textContent = n === 0
    ? "No website needs Claude, so no cost."
    : `About ${money2(n * e.low_each)}\u2013${money2(n * e.high_each)} for ${plural(n, "website", "websites")} (estimate; the run shows the actual cost).`;
}

function renderCurrent() {
  const s = status;
  $("current").hidden = !s || s.state === "idle";
  if ($("current").hidden) return;
  const busy = isBusy();
  const known = runs.find((r) => r.id === s.run_id);
  $("current-title").textContent = `${(known && known.name) || s.file_name || "Run"}: ${RUN_STATES[s.state] || s.state}`;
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
  renderProblem($("current-problem"), s.problem);
  $("stop").hidden = !busy;
  $("stop").disabled = s.state !== "running" || pending;
}

function renderRuns() {
  $("no-runs").hidden = runs.length > 0;
  $("runs").replaceChildren(...runs.map((run) => {
    const item = el("li");
    const live = isBusy() && status.run_id === run.id;
    const head = el("div");
    const source = run.name && run.file_name ? `${run.file_name} · ` : "";
    head.append(el("strong", runName(run)),
      el("span", `  ${source}${when(run.started_at)} · ${RUN_STATES[live ? status.state : run.state] || run.state}`, "muted"));
    item.append(head);
    if (!live) {
      const counts = el("ul", undefined, "counts");
      fillCounts(counts, run.counts);
      item.append(counts);
      if (run.sites) item.append(el("p", `${run.sites} websites · Claude cost: ${money(run.cost)}`, "muted"));
      if (run.history_note) item.append(el("p", run.history_note, "muted"));
      if (run.problem) {
        const problem = el("div", undefined, "problem");
        renderProblem(problem, run.problem);
        item.append(problem);
      }
      const detail = run.counts_detail || {};
      const unfinished = (detail.pending || 0) + (detail.refreshing || 0);
      const parts = [];
      if (unfinished) parts.push(`${unfinished} not finished`);
      if (detail.failed) parts.push(`${detail.failed} failed`);
      if (detail.refresh_failed) parts.push(`${detail.refresh_failed} refresh failed`);
      if (parts.length) item.append(el("p", parts.join(" · "), "sites-line"));
      const ready = !(isBusy() || pending || !(setup && setup.ready && key && key.set));
      const actions = el("div", undefined, "row");
      if (run.can_resume) {
        const resume = el("button", "Resume");
        resume.type = "button";
        resume.disabled = isBusy() || pending || !(setup && setup.ready && key && key.set);
        resume.addEventListener("click", () => resumeRun(run.id));
        actions.append(resume);
      }
      if (run.can_retry) {
        const retry = el("button", `Retry failed websites (${detail.retryable})`);
        retry.type = "button";
        retry.disabled = !ready;
        retry.addEventListener("click", () => launch("retry", run.id));
        actions.append(retry);
      }
      if (run.can_refresh) {
        const refresh = el("button", "Refresh all…");
        refresh.type = "button";
        refresh.disabled = !ready;
        refresh.addEventListener("click", () => { confirming = run.id; renderRuns(); });
        actions.append(refresh);
      }
      if (run.has_results) {
        const view = el("button", "View results");
        view.type = "button";
        view.addEventListener("click", () => { fillRunPicker(run.id); show("results"); });
        actions.append(view);
      }
      item.append(actions);
      if (confirming === run.id && run.can_refresh) {
        const sure = el("div", undefined, "row confirm");
        sure.setAttribute("role", "group");
        const total = (detail.done || 0) + (detail.refresh_failed || 0) + (detail.refreshing || 0);
        sure.append(el("span", `Fetch all ${total} websites again? Claude cost is added to this run.`));
        const yes = el("button", "Refresh", "primary");
        yes.type = "button";
        yes.disabled = !ready;
        yes.addEventListener("click", () => { confirming = null; launch("refresh", run.id); });
        const no = el("button", "Cancel");
        no.type = "button";
        no.addEventListener("click", () => { confirming = null; renderRuns(); });
        sure.append(yes, no);
        item.append(sure);
      }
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

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const BACKOFF = [700, 1000, 2000, 3000];  // waits after the 1st..4th failed call in a row; the 5th is final

// Ask `name` every `every` ms until finished(reply). Failed calls are retried
// with back-off; after BACKOFF.length + 1 in a row the engine counts as lost.
// Returns whether it ended normally.
async function watch(name, every, accept, finished) {
  let failures = 0;
  while (true) {
    const reply = await call(name);
    if (reply.error) {
      if (++failures > BACKOFF.length) {
        $("bridge-lost").hidden = false;
        return false;
      }
      await sleep(BACKOFF[failures - 1]);
      continue;
    }
    failures = 0;
    accept(reply);
    if (finished(reply)) return true;
    await sleep(every);
  }
}

async function poll() {
  if (polling) return;
  polling = true;
  const ended = await watch("get_status", 700, (reply) => {
    status = reply;
    renderStart();
    renderCurrent();
    syncRefreshButtons();  // row buttons follow the run
  }, (reply) => !reply.busy);
  polling = false;
  if (ended) await refreshRuns();
  if (ended && file && !review && !isBusy() && !collectionBusy()) {
    if (collectionIds) await previewCollection(collectionIds);
    else await previewFile(file);
  }
}

async function launch(name, ...args) {
  if (pending) return false;
  pending = true;
  $("run-error").textContent = "";
  renderRun();
  const reply = await call(name, ...args);
  pending = false;
  if (reply.error) {
    $("run-error").textContent = reply.error;
    renderRun();
    show("run");  // the message is on the Run screen
    return false;
  }
  show("run");
  status = { run_id: reply.run_id, state: "running", busy: true, stage: "", done: 0, total: 0, counts: {}, cost: 0 };
  renderRun();
  window.scrollTo(0, 0);
  await refreshRuns();
  poll();
  return true;
}

const resumeRun = (id) => launch("resume", id);

function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many}`;
}

function clearReview() {
  file = null;
  collectionIds = null;
  review = null;
  older = null;
  picked = new Set();
  previewing++;
  $("file-name").textContent = "No list chosen";
  renderReview();
  renderStart();
}

function summaryLine(r) {
  const c = r.counts;
  const parts = [];
  if (c.new) parts.push(`${c.new} new`);
  if (c.reuse) parts.push(`${c.reuse} reused`);
  if (c.outdated) parts.push(`${c.outdated} older than ${plural(r.reuse_days, "day", "days")}`);
  if (c.retry) parts.push(`${c.retry} failed or unfinished before`);
  return `${plural(r.total, "website", "websites")}: ${parts.join(", ")}`;
}

function renderOlder() {
  const list = $("older-list");
  $("older-all").setAttribute("aria-pressed", String(older === "all"));
  $("older-some").setAttribute("aria-pressed", String(older === "some"));
  $("older-none").setAttribute("aria-pressed", String(older === "none"));
  list.hidden = older !== "some";
  if (list.dataset.token === review.token) return;  // built already; keep the ticks
  list.dataset.token = review.token;
  list.replaceChildren();
  for (const site of review.outdated) {
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = false;
    box.addEventListener("change", () => {
      if (box.checked) picked.add(site.url);
      else picked.delete(site.url);
      renderStart();
    });
    const label = el("label");
    label.append(box, el("span", `${site.url} · ${site.age_days === null ? "age unknown" : plural(site.age_days, "day", "days")}`));
    const item = el("li");
    item.append(label);
    list.append(item);
  }
}

function renderReview() {
  $("review").hidden = !review;
  if (!review) return;
  $("review-summary").textContent = summaryLine(review);
  $("export-urls-message").textContent = "";
  if (review.source) {
    const blocks = review.source.awards.map((a) => {
      const parts = a.editions.map((e) =>
        `${e.label} (${e.state}, ${plural(e.sites || 0, "website", "websites")}${e.failed_pages ? `, ${plural(e.failed_pages, "page", "pages")} not read` : ""})`);
      return `${a.award}: ${parts.join("; ")}`;
    });
    $("review-from").textContent = `From: ${blocks.join(" + ")}`;
  } else {
    $("review-from").textContent = "";
  }
  const lines = $("review-lines");
  lines.replaceChildren();
  $("review-problems").hidden = review.unusable_total === 0;
  if (review.unusable_total) {
    $("review-unusable").textContent = `${plural(review.unusable_total, "line", "lines")} could not be used`;
    for (const item of review.unusable) lines.append(el("li", `Line ${item.line}: ${item.text}`));
    const more = review.unusable_total - review.unusable.length;
    $("review-more").textContent = more > 0 ? `and ${more} more` : "";
  }
  const skipped = [];
  if (review.blocked) skipped.push(`${plural(review.blocked, "website", "websites")} left out (shops, social media, bookstores)`);
  if (review.repeated) skipped.push(`${review.repeated} repeated in the file`);
  $("review-skipped").textContent = skipped.join("; ");
  $("review-older").hidden = review.outdated.length === 0;
  if (review.outdated.length) {
    $("review-older-line").textContent =
      `${plural(review.outdated.length, "website has", "websites have")} a result older than ${plural(review.reuse_days, "day", "days")}.`;
    renderOlder();
  }
}

async function previewFile(path) {
  const mine = ++previewing;
  review = null;
  older = null;
  picked = new Set();
  $("older-list").dataset.token = "";
  renderReview();
  renderStart();
  const reply = await call("preview_list", path);
  if (mine !== previewing) return;  // another list was chosen meanwhile
  if (reply.error) {
    $("run-error").textContent = reply.error;
    file = null;
    $("file-name").textContent = "No list chosen";
  } else {
    review = reply;
  }
  renderReview();
  renderStart();
}

async function chooseFile() {
  $("run-error").textContent = "";
  const reply = await call("choose_file");
  if (reply.error) $("run-error").textContent = reply.error;
  else if (reply.path) {
    file = reply.path;
    collectionIds = null;
    $("file-name").textContent = reply.name;
    await previewFile(file);
    return;
  }
  renderStart();
}

function chooseOlder(what) {
  older = what;
  renderOlder();
  renderStart();
}

async function startReviewed() {
  const refresh = older === "all" ? "all" : older === "some" ? [...picked] : "none";
  const token = review.token;
  if (await launch("start_reviewed", token, refresh)) {
    // The list is spent; the same file is read again when the run ends.
    review = null;
    older = null;
    picked = new Set();
    previewing++;
    renderReview();
    renderStart();
  } else if ($("run-error").textContent === "Choose the list again.") clearReview();
}

async function cancelReview() {
  await call("cancel_preview");
  $("run-error").textContent = "";
  clearReview();
}

async function watchSetup() {
  if (watchingSetup) return;
  watchingSetup = true;
  await watch("get_state", 1000, acceptSetup, (reply) => reply.browser !== "installing");
  watchingSetup = false;
}

function acceptSetup(reply) {
  setup = reply;
  if (reply.key && !reply.key.error) key = reply.key;
  renderRun();
  renderKey();
}

async function retrySetup() {
  const reply = await call("retry_setup");
  if (!reply.error) acceptSetup(reply);
  watchSetup();
}

function retryBridge() {
  $("bridge-lost").hidden = true;
  watchSetup();
  poll();
  if (collectionBusy()) pollCollection();
  refreshRuns();
}

// ── Results ──

function fillRunPicker(selected) {
  const usable = runs.filter((r) => r.has_results);
  $("pick-run").replaceChildren(...usable.map((r) => {
    const option = el("option", `${runName(r)} (${when(r.started_at)})`);
    option.value = r.id;
    return option;
  }));
  if (usable.some((r) => String(r.id) === String(selected))) $("pick-run").value = String(selected);
  $("rename").disabled = !usable.length;
}

function closeRename() {
  $("rename-form").hidden = true;
  $("rename-error").textContent = "";
}

let renaming = null;  // the id of the run whose name is being typed

function openRename() {
  const run = runs.find((r) => String(r.id) === $("pick-run").value);
  if (!run) return;
  renaming = run.id;
  $("rename-error").textContent = "";
  $("rename-input").value = run.name || "";
  $("rename-input").placeholder = run.file_name || `Run ${run.id}`;
  $("rename-form").hidden = false;
  $("rename-input").focus();
}

async function saveName(event) {
  event.preventDefault();
  const reply = await call("rename_run", renaming, $("rename-input").value);
  if (reply.error) {
    $("rename-error").textContent = reply.error;
    return;
  }
  closeRename();
  await refreshRuns();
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

const COLUMN_NAMES = { author_emails: "Author", rep_emails: "Agent or publicist", check_emails: "Check" };

function badge(text, kind) {
  return el("span", text, "badge" + (kind ? " " + kind : ""));
}

// One address of a website: where it was found, and what became of it.
function addressLine(entry) {
  const line = el("div", undefined, entry.state === "listed" ? "addr dne" : "addr");
  line.append(el("span", entry.address), badge(COLUMN_NAMES[entry.column] || entry.column));
  if (entry.state === "eligible") line.append(badge("Can email", "ok"));
  else if (entry.state === "listed") line.append(badge("On your do-not-email list", "bad"));
  else if (entry.state === "dead") line.append(badge("Mail domain problem: " + (entry.reason || "can't take mail"), "bad"));
  else if (entry.state === "unverified") line.append(badge("Check by hand"));
  if (entry.also_on && entry.also_on.length) line.append(badge("Also on another site", "ok"));
  if (entry.state === "repeat" && !(entry.also_on && entry.also_on.length)) line.append(badge("Also on another site", "ok"));
  if (entry.also_on && entry.also_on.length) line.append(el("div", "Also on: " + entry.also_on.join(", "), "muted"));
  if (entry.page) line.append(el("div", "Found on " + entry.page, "muted"));
  return line;
}

function lines(values) {
  const cell = el("td");
  for (const value of values) cell.append(el("div", value));
  return cell;
}

function sourceTexts(site) {
  const list = (site.sources || []).map((s) => [s.source_award, s.source_url].filter(Boolean).join(": "));
  if (!list.length) list.push([site.source_award, site.source_url].filter(Boolean).join(": "));
  return list.filter(Boolean);
}

// ── The two views ──
// The rows are built once per load. Filtering sets `hidden`; sorting moves the rows.

let rev = null;           // what review() gave (or the older rows, see olderRun)
let olderRun = false;     // the run has no list of websites: only the rows can be shown
let loadedRun = null;     // the run the views are built for
let siteEntries = [];     // { key, site, tr, text, refresh }
let mailEntries = [];     // { key, rec, tr, box, text }
const picks = new Map();  // run id -> Map(lowercase address -> ticked), kept while the app is open
let view = "sites";
let siteF = { status: "", search: "", sort: { key: "", dir: 1 } };
let mailF = { type: "", warn: "", sel: "", search: "", sort: { key: "", dir: 1 } };
let marked = { sites: new Set(), mail: new Set() };   // highlighted by a jump
let explain = { sites: "", mail: "" };                // what a jump says under the toolbar
let backStack = [];
const wrapOf = { sites: "site-wrap", mail: "mail-wrap" };

const lower = (value) => String(value || "").toLowerCase();
const pickMap = () => picks.get(loadedRun);

function exportedText(rec) {
  const before = rec.previously_exported;
  if (!before) return "";
  if (before.legacy) return `Exported before (old record, ${before.date})`;
  return `Exported before: ${before.date}` + (before.run_name ? ` (run ${before.run_name})` : "");
}

function buildSiteRow(site) {
  const tr = el("tr");
  tr.append(el("td", site.url), el("td", STATUSES[site.status] || site.status));
  const addresses = el("td");
  for (const entry of site.addresses || []) addresses.append(addressLine(entry));
  tr.append(addresses, lines(site.links ? site.links.split("; ").filter(Boolean) : []), lines(sourceTexts(site)));
  const note = el("td", site.note || "");
  if (site.refresh_error) note.append(el("div", `Refresh failed: ${site.refresh_error}`, "warn"));
  tr.append(note, el("td", site.checked_on || ""));
  const action = el("td");
  if (!olderRun) {
    const emails = el("button", "View emails");
    emails.type = "button";
    emails.setAttribute("aria-label", `View emails of ${site.url}`);
    emails.addEventListener("click", () => jumpToEmails(site));
    action.append(emails);
  }
  let refresh = null;
  if (site.refreshing) {
    action.append(el("div", "Refresh waiting", "muted"));
  } else {
    refresh = el("button", "Refresh");
    refresh.type = "button";
    refresh.setAttribute("aria-label", `Refresh ${site.url}`);
    refresh.addEventListener("click", () => launch("refresh", Number($("pick-run").value), [site.url]));
    action.append(refresh);
  }
  tr.append(action);
  const text = lower([site.url, ...(site.addresses || []).map((a) => a.address), ...sourceTexts(site)].join("\n"));
  return { key: site.url, site, tr, text, refresh };
}

function buildMailRow(rec, ticked) {
  const tr = el("tr");
  const box = el("input");
  box.type = "checkbox";
  box.checked = ticked;
  box.setAttribute("aria-label", rec.address);
  box.addEventListener("change", () => { pickMap().set(lower(rec.address), box.checked); updateCounts(); });
  const boxCell = el("td");
  boxCell.append(box);
  const warnings = el("td");
  if (rec.publisher_possible) warnings.append(badge("Possible publisher"));
  if (rec.previously_exported) warnings.append(badge(exportedText(rec)));
  if (rec.excluded) warnings.append(badge("Excluded from this run"));
  const count = el("td", String(rec.sites.length));
  const go = el("button", "View website");
  go.type = "button";
  go.setAttribute("aria-label", `View website of ${rec.address}`);
  go.addEventListener("click", () => jumpToSites(rec));
  count.append(" ", go);
  const only = el("td");
  for (const [label, kind] of [[rec.excluded ? "Undo exclude" : "Exclude", rec.excluded ? "include" : "exclude"],
                               ["Do not email", "block"], ["Block domain…", "domain"]]) {
    const button = el("button", label);
    button.type = "button";
    button.setAttribute("aria-label", `${label} ${rec.address}`);
    button.addEventListener("click", () => act(kind, [rec.address]));
    only.append(button, " ");
  }
  tr.append(boxCell, el("td", rec.address), el("td", rec.type === "author" ? "Author" : "Agent or publicist"),
            warnings, count, only);
  const text = lower([rec.address, ...rec.sites].join("\n"));
  return { key: lower(rec.address), rec, tr, box, text };
}

function siteMatches(entry) {
  return (!siteF.status || entry.site.status === siteF.status) && entry.text.includes(lower(siteF.search).trim());
}

function mailMatches(entry) {
  const rec = entry.rec;
  if (mailF.type && rec.type !== mailF.type) return false;
  if (mailF.warn === "publisher" && !rec.publisher_possible) return false;
  if (mailF.warn === "exported" && !rec.previously_exported) return false;
  if (mailF.warn === "excluded" && !rec.excluded) return false;
  if (mailF.sel === "on" && !entry.box.checked) return false;
  if (mailF.sel === "off" && entry.box.checked) return false;
  return entry.text.includes(lower(mailF.search).trim());
}

function applyFilters(which) {
  const entries = which === "sites" ? siteEntries : mailEntries;
  const matches = which === "sites" ? siteMatches : mailMatches;
  let hiddenMatches = 0;
  for (const entry of entries) {
    const pass = matches(entry);
    const hit = marked[which].has(entry.key);
    entry.tr.hidden = !pass && !hit;   // a highlighted row stays; every other row keeps its filter
    if (!pass && hit) hiddenMatches += 1;
    entry.tr.classList.toggle("hit", hit);
  }
  const note = [explain[which]];
  if (hiddenMatches) {
    note.push(hiddenMatches === 1 ? "Showing 1 match your filters hide."
      : `Showing ${hiddenMatches} matches your filters hide.`);
  }
  $(which === "sites" ? "site-note" : "mail-note").textContent = note.filter(Boolean).join(" ");
  updateCounts();
}

function updateCounts() {
  const shownSites = siteEntries.filter((e) => !e.tr.hidden).length;
  $("site-line").textContent = `${shownSites} of ${siteEntries.length} shown, ${siteEntries.length - shownSites} hidden by filters`;
  const ticked = mailEntries.filter((e) => e.box.checked).length;
  const shownMail = mailEntries.filter((e) => !e.tr.hidden).length;
  $("mail-line").textContent = `${ticked} selected of ${mailEntries.length}, ${mailEntries.length - shownMail} hidden by filters`;
  $("view-sites").textContent = `Websites (${siteEntries.length})`;
  $("view-mail").textContent = `Mailing List (${ticked} selected of ${mailEntries.length})`;
}

const SORTS = {
  sites: {
    url: (e) => e.site.url, status: (e) => STATUSES[e.site.status] || e.site.status,
    checked: (e) => e.site.checked_on || "\uffff",
  },
  mail: { address: (e) => lower(e.rec.address), type: (e) => e.rec.type, count: (e) => e.rec.sites.length },
};

function applySort(which) {
  const entries = which === "sites" ? siteEntries : mailEntries;
  const state = (which === "sites" ? siteF : mailF).sort;
  const getter = SORTS[which][state.key];
  const order = getter ? [...entries].sort((a, b) => {
    const x = getter(a), y = getter(b);
    const result = typeof x === "number" ? x - y : String(x).localeCompare(String(y));
    return result * state.dir;
  }) : entries;
  const body = $(which === "sites" ? "table" : "mail-table").querySelector("tbody");
  body.append(...order.map((e) => e.tr));  // moves the rows, builds nothing
  const head = $(which === "sites" ? "table" : "mail-table").querySelectorAll("th");
  for (const th of head) {
    const button = th.querySelector(".sort");
    if (!button) continue;
    th.setAttribute("aria-sort", button.dataset.key === state.key ? (state.dir > 0 ? "ascending" : "descending") : "none");
  }
}

function clickSort(which, key) {
  const state = (which === "sites" ? siteF : mailF).sort;
  if (state.key === key) state.dir = -state.dir;
  else { state.key = key; state.dir = 1; }
  applySort(which);
}

function syncControls() {
  $("pick-status").value = siteF.status;
  $("site-search").value = siteF.search;
  $("mail-type").value = mailF.type;
  $("mail-warn").value = mailF.warn;
  $("mail-sel").value = mailF.sel;
  $("mail-search").value = mailF.search;
}

function showView(which) {
  view = which;
  $("sites-view").hidden = which !== "sites";
  $("mail-view").hidden = which !== "mail";
  $("view-sites").setAttribute("aria-pressed", String(which === "sites"));
  $("view-mail").setAttribute("aria-pressed", String(which === "mail"));
  $("back").hidden = !backStack.length;
}

function scrollToFirst(which) {
  const first = (which === "sites" ? siteEntries : mailEntries).find((e) => marked[which].has(e.key) && !e.tr.hidden);
  const wrap = $(wrapOf[which]);
  if (!first) return;
  wrap.scrollTop = Math.max(0, first.tr.offsetTop - 40);
}

function snapshot() {
  return {
    view, siteF: { ...siteF, sort: { ...siteF.sort } }, mailF: { ...mailF, sort: { ...mailF.sort } },
    marked: { sites: new Set(marked.sites), mail: new Set(marked.mail) }, explain: { ...explain },
    scroll: { sites: $("site-wrap").scrollTop, mail: $("mail-wrap").scrollTop },
  };
}

function restore(frame) {
  siteF = frame.siteF;
  mailF = frame.mailF;
  marked = frame.marked;
  explain = frame.explain;
  syncControls();
  showView(frame.view);
  applySort("sites");
  applySort("mail");
  applyFilters("sites");
  applyFilters("mail");
  $("site-wrap").scrollTop = frame.scroll.sites;
  $("mail-wrap").scrollTop = frame.scroll.mail;
}

function jump(to, keys, why) {
  backStack.push(snapshot());
  marked = { sites: new Set(), mail: new Set() };
  explain = { sites: "", mail: "" };
  marked[to] = new Set(keys);
  explain[to] = why;
  showView(to);
  applyFilters(to);
  scrollToFirst(to);
}

function jumpToSites(rec) {
  jump("sites", rec.sites, "");
}

const COUNT_WORDS = {
  listed: ["is", "are", "on your do-not-email list"],
  dead: ["has", "have", "a mail domain that can't take mail"],
  unverified: ["needs", "need", "checking by hand"],
  repeat: ["is", "are", "listed on another site"],
};

function whyNone(site) {
  const found = site.addresses || [];
  if (!found.length) return "No address was found on this website.";
  const parts = [];
  for (const state of Object.keys(COUNT_WORDS)) {
    const n = found.filter((a) => a.state === state).length;
    if (!n) continue;
    const [one, many, text] = COUNT_WORDS[state];
    parts.push(`${n} ${n === 1 ? one : many} ${text}`);
  }
  return "No address from this website can be emailed: " + (parts.join(", ") || "none is eligible") + ".";
}

function jumpToEmails(site) {
  const keys = mailEntries.filter((e) => e.rec.sites.includes(site.url)).map((e) => e.key);
  jump("mail", keys, keys.length ? "" : whyNone(site));
}

function back() {
  const frame = backStack.pop();
  if (frame) restore(frame);
}

function clearState() {
  siteF = { status: "", search: "", sort: { key: "", dir: 1 } };
  mailF = { type: "", warn: "", sel: "", search: "", sort: { key: "", dir: 1 } };
  backStack = [];
  marked = { sites: new Set(), mail: new Set() };
  explain = { sites: "", mail: "" };
  view = "sites";
}

function buildViews(sites, recipients) {
  const map = pickMap();
  const next = new Map();
  siteEntries = sites.map(buildSiteRow);
  mailEntries = recipients.map((rec) => {
    const key = lower(rec.address);
    const ticked = map.has(key) ? map.get(key) : Boolean(rec.selected_by_default);
    next.set(key, ticked);
    return buildMailRow(rec, ticked);
  });
  picks.set(loadedRun, next);
  $("table").querySelector("tbody").replaceChildren(...siteEntries.map((e) => e.tr));
  $("mail-table").querySelector("tbody").replaceChildren(...mailEntries.map((e) => e.tr));
}

function renderViews(counts, total) {
  renderStatusPicker(counts, total);
  if (siteF.status && !counts[siteF.status]) siteF.status = "";
  syncControls();
  showView(view);
  applySort("sites");
  applySort("mail");
  applyFilters("sites");
  applyFilters("mail");
  $("table").hidden = false;
  $("views").hidden = false;
}

function syncRefreshButtons() {
  for (const entry of siteEntries) {
    if (entry.refresh) entry.refresh.disabled = isBusy() || pending;
  }
}

// A run from before lists were kept: its saved rows are all there is.
function sitesFromRows(rows) {
  return rows.map((row) => {
    const addresses = [];
    for (const column of ["author_emails", "rep_emails", "check_emails"]) {
      for (const address of (row[column] || "").split("; ").filter(Boolean)) {
        const listed = (row.do_not_email && row.do_not_email[column] || []).includes(address);
        addresses.push({ address, column, state: listed ? "listed" : "", reason: null, page: null, also_on: [] });
      }
    }
    return { url: row.url, status: row.status, note: row.note, links: row.contact_links, sources: [],
             source_award: row.source_award, source_url: row.source_url, checked_on: row.checked_on,
             refresh_error: row.refresh_error, refreshing: row.refreshing, addresses };
  });
}

let asked = 0;

async function openResults(runId, keepPlace) {
  const mine = ++asked;
  $("views").hidden = true;
  $("results-message").className = "muted";
  $("results-list-error").textContent = "";
  if (!runId) {
    $("results-message").textContent = "There are no results yet. Finish a run first.";
    return;
  }
  const same = String(loadedRun) === String(runId);
  closeExport();
  if (!keepPlace || !same) { clearState(); $("action-message").textContent = ""; }
  else { backStack = []; marked = { sites: new Set(), mail: new Set() }; explain = { sites: "", mail: "" }; }
  loadedRun = String(runId);
  if (!picks.has(loadedRun)) picks.set(loadedRun, new Map());
  $("results-message").textContent = "Loading…";
  const reply = await call("review", Number(runId));
  if (mine !== asked) return;  // another run was picked meanwhile
  if (reply.error) {
    $("results-message").className = "error";
    $("results-message").textContent = reply.error;
    // A run from before lists were kept has no review: show its saved rows.
    const old = await call("results", Number(runId));
    if (mine !== asked || old.error) return;
    olderRun = true;
    rev = { websites: sitesFromRows(old.rows), recipients: [] };
    buildViews(rev.websites, []);
    renderViews(old.counts, old.total);
    $("results-message").className = "muted";
    $("results-message").textContent = "This run is from an older version: only its saved list can be shown.";
    $("results-list-error").textContent = old.list_error || "";
    setExportable(false);
    return;
  }
  olderRun = false;
  rev = reply;
  $("results-list-error").textContent = reply.list_error || "";
  buildViews(reply.websites, reply.recipients);
  const counts = reply.counts && reply.counts.websites ? reply.counts.websites : {};
  renderViews(counts, reply.websites.length);
  setExportable(!reply.list_error);
  $("results-message").textContent = "";
}

function setExportable(on) {
  for (const id of ["export-report", "export-mail", "act-exclude", "act-include", "act-block", "act-domain"]) {
    $(id).hidden = !on;
  }
  $("view-mail").hidden = !on;
  if (!on) showView("sites");
}

const ticked = () => mailEntries.filter((e) => e.box.checked).map((e) => e.rec.address);
const runNumber = () => Number($("pick-run").value);

// ── Actions on addresses ──

const SCOPE = {
  exclude: "Left out of this run's mailing list only. Other runs and the do-not-email list are unchanged.",
  include: "Back in this run's mailing list, at its starting selection.",
  block: "Never exported again, from any run. Undo it in Settings.",
};

const domainOf = (address) => address.slice(address.lastIndexOf("@") + 1).toLowerCase();
let blocking = null;  // the domains whose block is being confirmed

async function act(kind, addresses) {
  const chosen = addresses || ticked();
  const message = $("action-message");
  message.className = "muted";
  if (!chosen.length) { message.textContent = "Tick at least one address first."; return; }
  if (kind === "domain") { askDomain(chosen); return; }
  $("domain-confirm").hidden = true;
  const reply = kind === "block" ? await call("block_addresses", chosen)
    : await call(kind, runNumber(), chosen);
  await finishAction(kind, chosen, reply, SCOPE[kind]);
}

async function finishAction(kind, chosen, reply, scope) {
  const message = $("action-message");
  if (reply.error) {
    message.className = "error";
    message.textContent = reply.error;
    return;
  }
  const map = pickMap();
  for (const address of chosen) {
    if (kind === "exclude") map.set(lower(address), false);
    else if (kind === "include") map.delete(lower(address));
  }
  await openResults($("pick-run").value, true);
  $("action-message").className = "muted";
  $("action-message").textContent = scope;
}

function askDomain(chosen) {
  const shared = [...new Set(mailEntries.filter((e) => e.rec.free_mail && chosen.includes(e.rec.address))
    .map((e) => domainOf(e.rec.address)))];
  if (shared.length) {  // refused before asking: a shared mail service can't be blocked as a whole
    $("domain-confirm").hidden = true;
    blocking = null;
    $("action-message").className = "error";
    $("action-message").textContent = shared.map(
      (d) => `${d} is shared by many people. Block single addresses instead.`).join(" ");
    return;
  }
  blocking = [...new Set(chosen.map(domainOf))];
  const counts = blocking.map((d) => mailEntries.filter((e) => domainOf(e.rec.address) === d).length);
  const total = counts.reduce((a, b) => a + b, 0);
  $("domain-question").textContent = `Block every address at ${blocking.join(", ")}? That's ${total} ` +
    `${total === 1 ? "address" : "addresses"} in this run, and it applies to every run and every future export.`;
  $("domain-confirm").hidden = false;
}

async function blockDomains() {
  const domains = blocking || [];
  $("domain-confirm").hidden = true;
  blocking = null;
  const errors = [];
  for (const domain of domains) {
    const reply = await call("block_domain", domain);
    if (reply.error) errors.push(reply.error);
  }
  if (errors.length === domains.length) {
    $("action-message").className = "error";
    $("action-message").textContent = errors.join(" ");
    return;
  }
  await finishAction("domain", [], {}, "Blocked for every run and every future export. Undo it in Settings.");
  if (errors.length) {
    $("action-message").className = "error";
    $("action-message").textContent += " " + errors.join(" ");
  }
}

// ── Exports ──

let exportToken = null;

function closeExport() {
  $("export-card").hidden = true;
  exportToken = null;
}

function showPreview(preview, changed) {
  exportToken = preview.token;
  $("export-changed").textContent = changed ? "Something changed since the preview: here are the new numbers." : "";
  $("export-total").textContent = `${preview.total} ${preview.total === 1 ? "address" : "addresses"}: ` +
    `${preview.authors} authors, ${preview.reps} agents/publicists (${preview.publisher_possible} possible publishers)`;
  const left = preview.not_included, blocked = preview.blocked;
  const part = (n, text) => (n ? [`${n} ${text}`] : []);
  const out = [...part(left.excluded, "excluded from this run"), ...part(left.exported_before, "exported before"),
               ...part(left.unticked, "not ticked")];
  const stopped = [...part(blocked.listed, "on your do-not-email list"),
                   ...part(blocked.dead, "with a mail domain that can't take mail"),
                   ...part(blocked.unverified, "to check by hand"), ...part(blocked.repeat, "listed on another site")];
  $("export-left").textContent = out.length ? "Not included: " + out.join(", ") + "." : "";
  $("export-blocked").textContent = stopped.length ? "Can't be emailed: " + stopped.join(", ") + "." : "";
  $("export-go").disabled = !preview.total;
  $("export-card").hidden = false;
}

async function openExport() {
  $("action-message").className = "muted";
  $("action-message").textContent = "";
  const reply = await call("export_preview", runNumber(), ticked());
  if (reply.error) {
    $("action-message").className = "error";
    $("action-message").textContent = reply.error;
    return;
  }
  showPreview(reply, false);
}

async function runExport() {
  const token = exportToken;
  $("export-go").disabled = true;
  const reply = await call("export_mailing_list", token);
  const message = $("action-message");
  if (reply.changed) { showPreview(reply.preview, true); return; }
  closeExport();
  if (reply.error) { message.className = "error"; message.textContent = reply.error; return; }
  if (!reply.saved) return;
  let text = `Saved ${reply.path} (${reply.written} ${reply.written === 1 ? "address" : "addresses"}).`;
  if (reply.history_pending) text += " The export will be recorded when the app next starts.";
  await openResults($("pick-run").value, true);  // "Exported before" shows at once
  $("action-message").className = "muted";
  $("action-message").textContent = text;
}

async function exportReport() {
  const message = $("action-message");
  const reply = await call("export_report", runNumber());
  message.className = reply.error ? "error" : "muted";
  if (reply.error) message.textContent = reply.error;
  else if (reply.saved) message.textContent = `Saved ${reply.path} (${reply.written} websites).`;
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

// ── Reuse age ──

async function refreshSettings() {
  $("reuse-message").textContent = "";
  const reply = await call("get_settings");
  if (reply.error) {
    $("reuse-message").className = "error";
    $("reuse-message").textContent = reply.error;
    return;
  }
  $("reuse-days").value = reply.reuse_days;
}

async function saveSettings(event) {
  event.preventDefault();
  const reply = await call("save_settings", $("reuse-days").value);
  $("reuse-message").className = reply.error ? "error" : "muted";
  $("reuse-message").textContent = reply.error || "Saved.";
  if (reply.error) return;
  $("reuse-days").value = reply.reuse_days;
  if (file && !isBusy()) await previewFile(file);  // the review follows the new age
}

// ── Do-not-email list ──

const entries = (n) => `${n} ${n === 1 ? "entry" : "entries"}`;

async function refreshList() {
  const reply = await call("get_do_not_email");
  $("list-count").className = reply.error ? "error" : "";
  $("list-count").textContent = reply.error || `The list has ${entries(reply.count)}.`;
  listed = reply.error ? [] : reply.entries;
  renderEntries();
}

let listed = [];             // every entry on the list
const selected = new Set();  // those picked for removal
let anchor = null;           // where a Shift-click range starts

const shownEntries = () => {
  const wanted = $("list-filter").value.trim().toLowerCase();
  return listed.filter((e) => e.includes(wanted));
};

// Only what is on screen stays selected, so nothing hidden is ever removed.
function renderEntries() {
  const shown = shownEntries();
  for (const entry of [...selected]) if (!shown.includes(entry)) selected.delete(entry);
  $("list-edit").hidden = !listed.length;
  $("list-entries").replaceChildren(...shown.map((entry) => {
    const item = el("li", entry);
    item.setAttribute("role", "option");
    item.addEventListener("click", (event) => pick(entry, event));
    return item;
  }));
  renderSelection();
}

// Without rebuilding the list, so it doesn't scroll away from the click.
function renderSelection() {
  for (const item of $("list-entries").children) {
    item.setAttribute("aria-selected", String(selected.has(item.textContent)));
  }
  $("list-selected").textContent = selected.size ? `${selected.size} selected` : "";
  $("list-remove").disabled = !selected.size;
  $("list-confirm").hidden = true;
}

function pick(entry, event) {
  const shown = shownEntries();
  const add = event.metaKey || event.ctrlKey;
  const from = shown.indexOf(anchor);
  if (event.shiftKey && from !== -1) {
    const to = shown.indexOf(entry);
    if (!add) selected.clear();
    for (const e of shown.slice(Math.min(from, to), Math.max(from, to) + 1)) selected.add(e);
  } else {
    if (!add) selected.clear();
    if (add && selected.has(entry)) selected.delete(entry);
    else selected.add(entry);
    anchor = entry;
  }
  renderSelection();
}

function askRemove() {
  const [only] = selected;
  $("list-question").textContent = selected.size === 1
    ? `Remove ${only} from the list?` : `Remove ${entries(selected.size)} from the list?`;
  $("list-confirm").hidden = false;
  $("list-confirm").scrollIntoView({ block: "nearest" });
}

async function removeSelected() {
  $("list-yes").disabled = true;
  const reply = await call("remove_do_not_email", [...selected]);
  $("list-yes").disabled = false;
  $("list-message").className = reply.error ? "error" : "muted";
  $("list-message").textContent = reply.error || `Removed ${entries(reply.removed)}.`;
  selected.clear();
  anchor = null;
  await refreshList();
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

// ── Award Library and collecting ──

let awardList = [];          // list_awards().awards
let awardProblems = [];
let awardsError = null;
let panel = null;            // the open Collect panel: {id, picked: Set, message, text}
let collection = null;       // get_collection()
let collecting = false;      // the poll loop is running
let collectionGroup = null;  // the finished collection as list_collections gives it
let collectionIds = null;    // the collection the review on the Run tab is of (null: a file)
let collectionNote = "";
let awardTicks = new Set(); // awards ticked in the library
let editionTicks = {};      // award id -> Set of edition keys ticked for Review selected
let multi = null;           // the Collect selected panel: {awardId: {mode, picked: Set}}
let multiMessage = "";
let discovery = null;        // get_discovery()
let discovering = false;     // its poll loop is running
let shownQuestion = null;    // the id of the question on the page, so polling doesn't redraw the choices
let discoveryOptions = null; // get_discovery_options()
let addOpen = false;
let chosen = {};             // the answer being made: {page: index} for extract, {index} for structure

const COLLECTION_STATES = { running: "Collecting", stopping: "Stopping", finished: "Finished", stopped: "Stopped", failed: "Did not finish" };
const EDITION_STATES = { waiting: "Waiting", running: "Collecting", complete: "Complete", partial: "Partial", failed: "Failed", stopped: "Stopped" };

function awardDate(iso) {
  return String(iso || "").slice(0, 10);
}

const collectionBusy = () => Boolean(collection && collection.busy);
const discoveryBusy = () => Boolean(discovery && discovery.busy);

function editionLine(edition) {
  const done = edition.collected_at ? `${awardDate(edition.collected_at)}, ${edition.sites ?? 0} websites` : "never collected";
  return `${edition.label}: ${done}`;
}

function editionItem(award, edition) {
  const item = el("li");
  const tick = document.createElement("input");
  tick.type = "checkbox";
  tick.className = "edition-pick";
  tick.checked = (editionTicks[award.id] || new Set()).has(edition.key);
  tick.addEventListener("change", () => {
    const set = editionTicks[award.id] || (editionTicks[award.id] = new Set());
    if (tick.checked) set.add(edition.key);
    else set.delete(edition.key);
    renderSelection();
  });
  item.append(tick, el("span", editionLine(edition)));
  const attempt = edition.attempt;
  if (attempt && attempt.state !== "complete") {
    const words = { partial: "partial", failed: "failed", stopped: "stopped" };
    const pages = attempt.failed_pages ? `, ${plural(attempt.failed_pages, "page", "pages")} couldn't be read` : "";
    const line = el("div", `Last try ${awardDate(attempt.date)}: ${words[attempt.state] || attempt.state}${pages}`, "muted attempt");
    if (attempt.error) line.append(" ", el("span", attempt.error, "attempt-error"));
    if (edition.retry) {
      const retry = el("button", "Retry", "retry-edition");
      retry.type = "button";
      retry.disabled = isBusy() || collectionBusy() || discoveryBusy();
      retry.addEventListener("click", () => retryEdition(award, edition));
      line.append(" ", retry);
    }
    item.append(line);
  }
  return item;
}

async function retryEdition(award, edition) {
  const reply = await call("collect", award.id, [edition.key], false);
  if (reply.error) { collectionNote = reply.error; $("collection-error").textContent = reply.error; return; }
  collectionGroup = null;
  collectionNote = "";
  pollCollection();
}

function awardRow(award) {
  const item = el("li", undefined, "award");
  const head = el("div");
  const pick = document.createElement("input");
  pick.type = "checkbox";
  pick.className = "award-pick";
  pick.checked = awardTicks.has(award.id);
  pick.setAttribute("aria-label", `Select ${award.name}`);
  pick.addEventListener("change", () => {
    if (pick.checked) awardTicks.add(award.id);
    else awardTicks.delete(award.id);
    renderSelection();
  });
  head.append(pick, el("strong", award.name), el("span", ` · ${award.site}`, "muted"), el("span", ` ${award.origin}`, "badge"));
  if (award.built_in_changed) head.append(el("span", " The app's version has changed since you copied it.", "muted"));
  item.append(head);
  const count = award.editions.length;
  let editions = "";
  if (award.needs_start_pages) editions = "Needs its start pages.";
  else if (count === 1) editions = `1 edition: ${award.editions[0].label}`;
  else if (count > 1) editions = `${count} editions: ${award.editions[0].label} to ${award.editions[count - 1].label}`;
  const collected = award.last_collected
    ? `Last collected ${awardDate(award.last_collected)}, ${award.last_yield ?? 0} websites`
    : "Never collected";
  item.append(el("div", `${award.verified ? "Sampled on the live site" : "Not checked yet"} · ${editions} · ${collected}`, "muted"));
  const buttons = el("div", undefined, "row");
  if (count > 0) {
    const more = el("button", "Editions");
    more.type = "button";
    more.setAttribute("aria-expanded", "false");
    const list = el("ul", undefined, "editions");
    list.hidden = true;
    for (const edition of award.editions) list.append(editionItem(award, edition));
    more.addEventListener("click", () => {
      list.hidden = !list.hidden;
      more.setAttribute("aria-expanded", String(!list.hidden));
    });
    buttons.append(more);
    item.append(buttons, list);
  } else {
    item.append(buttons);
  }
  const share = el("button", "Share…", "share-open");
  share.type = "button";
  share.addEventListener("click", () => shareAward(award));
  buttons.append(share);
  const collect = el("button", "Collect…", "collect-open");
  collect.type = "button";
  collect.disabled = isBusy() || collectionBusy() || discoveryBusy();
  collect.addEventListener("click", () => {
    panel = panel && panel.id === award.id ? null : { id: award.id, picked: new Set(), message: "", text: "" };
    renderAwards();
  });
  buttons.append(collect);
  if (award.discovered_from) {
    const cost = award.discovery_cost ? `; finding it cost ${money(award.discovery_cost)}` : "";
    item.append(el("div", `Added from ${award.discovered_from}${cost}`, "muted"));
  }
  if (award.last_collection) {
    const again = el("button", "Review again", "review-again");
    again.type = "button";
    again.disabled = isBusy() || collectionBusy() || discoveryBusy();
    again.title = `Last collection: ${awardDate(award.last_collection.date)}, ${award.last_collection.sites} websites`;
    again.addEventListener("click", () => previewCollection(award.last_collection.ids).then((r) => r && showReview()));
    buttons.append(again);
    item.append(el("div", `Last collection: ${awardDate(award.last_collection.date)}, ${award.last_collection.sites} websites`, "muted last-collection"));
  }
  if (panel && panel.id === award.id) item.append(collectPanel(award));
  return item;
}

function collectPanel(award) {
  const box = el("div", undefined, "collect-panel");
  box.append(el("p", "Collecting is free (no Claude cost) and may take a while for each edition.", "muted"));
  if (award.input) {
    box.append(el("label", "Start pages, one web address per line (on the award's site)"));
    const text = document.createElement("textarea");
    text.value = panel.text;
    text.addEventListener("input", () => { panel.text = text.value; });
    const add = el("button", "Add start pages");
    add.type = "button";
    add.addEventListener("click", async () => {
      const reply = await call("add_start_pages", award.id, panel.text);
      if (reply.error) panel.message = reply.error;
      else { panel.message = ""; panel.text = ""; await loadAwards(); return; }
      renderAwards();
    });
    box.append(text, add);
  }
  if (award.editions.length) {
    const all = el("button", "All");
    const none = el("button", "None");
    const list = el("ul", undefined, "choices");
    const boxes = [];
    for (const edition of award.editions) {
      const tick = document.createElement("input");
      tick.type = "checkbox";
      tick.checked = panel.picked.has(edition.key);
      tick.addEventListener("change", () => {
        if (tick.checked) panel.picked.add(edition.key);
        else panel.picked.delete(edition.key);
      });
      boxes.push([tick, edition.key]);
      const label = el("label");
      label.append(tick, el("span", edition.label));
      const li = el("li");
      li.append(label);
      list.append(li);
    }
    for (const [button, on] of [[all, true], [none, false]]) {
      button.type = "button";
      button.addEventListener("click", () => {
        for (const [tick, key] of boxes) {
          tick.checked = on;
          if (on) panel.picked.add(key);
          else panel.picked.delete(key);
        }
      });
    }
    const row = el("div", undefined, "row");
    row.append(all, none);
    box.append(row, list);
  }
  const go = el("div", undefined, "row");
  const sample = el("button", "Try a sample");
  const start = el("button", "Collect", "primary");
  const cancel = el("button", "Cancel");
  for (const button of [sample, start, cancel]) button.type = "button";
  sample.disabled = start.disabled = award.editions.length === 0 || isBusy() || collectionBusy() || discoveryBusy();
  sample.addEventListener("click", () => startCollecting(award, true));
  start.addEventListener("click", () => startCollecting(award, false));
  cancel.addEventListener("click", () => { panel = null; renderAwards(); });
  go.append(sample, start, cancel);
  box.append(go, el("p", panel.message, "error"));
  return box;
}

async function startCollecting(award, sample) {
  const keys = award.editions.map((e) => e.key).filter((k) => panel.picked.has(k));
  if (!keys.length) {
    panel.message = "Tick at least one edition.";
    renderAwards();
    return;
  }
  const reply = await call("collect", award.id, keys, sample);
  if (reply.error) {
    panel.message = reply.error;
    renderAwards();
    return;
  }
  panel = null;
  collectionGroup = null;
  collectionNote = "";
  renderAwards();
  pollCollection();
}

// ── Sharing an award by file ──

let importing = null;      // preview_import(): the award file being looked at

async function shareAward(award) {
  const reply = await call("export_award", award.id);
  if (reply.error) { $("share-note").textContent = reply.error; return; }
  if (reply.cancelled) { return; }
  const name = String(reply.saved).split(/[\\/]/).pop();
  $("share-note").textContent = `Saved ${name}. Anyone with the app can add it with Import award file….`;
}

async function importAward() {
  $("share-note").textContent = "";
  const reply = await call("preview_import");
  if (reply.error) { $("share-note").textContent = reply.error; return; }
  if (reply.cancelled) return;
  importing = reply;
  renderImport();
}

function renderImport() {
  const box = $("import-card");
  box.hidden = !importing;
  if (!importing) { box.replaceChildren(); return; }
  const r = importing, a = r.award;
  const parts = [el("h4", a.name), el("p", a.site, "muted")];
  const labels = a.first_labels.join(", ") + (a.editions > a.first_labels.length ? ", …" : "");
  parts.push(el("p", a.input
    ? `Uses start pages. ${a.editions ? plural(a.editions, "edition", "editions") + ": " + labels : "No start pages in the file."}`
    : `${plural(a.editions, "edition", "editions")}: ${labels}`));
  parts.push(el("p", r.message));
  const c = r.comparison;
  if (c) {
    const list = el("ul", undefined, "problems");
    list.append(el("li", `Only in the file (${c.only_in_file.length}): ${c.only_in_file.join(", ") || "none"}`));
    list.append(el("li", `Only in yours (${c.only_here.length}): ${c.only_here.join(", ") || "none"}`));
    list.append(el("li", `In both (${c.in_both.length}): ${c.in_both.join(", ") || "none"}`));
    list.append(el("li", `Recipe: ${c.recipe_same ? "same" : "different"}`));
    list.append(el("li", `Name: ${c.name_same ? "same" : "different"}`));
    parts.push(list);
    if (r.choices.includes("replace")) {
      if (c.only_here.length) parts.push(el("p", `${plural(c.only_here.length, "edition", "editions")} you have aren't in the file and won't be listed any more (their collected sites stay in past runs).`, "warn"));
      if (c.start_pages_kept) parts.push(el("p", "Your start pages are kept."));
    }
  }
  const row = el("div", undefined, "row");
  const NAMES = { save: "Add to library", replace: "Replace mine", keep_both: "Keep both" };
  for (const choice of r.choices.filter((x) => x !== "cancel")) {
    const button = el("button", NAMES[choice], choice === "save" ? "primary" : undefined);
    button.type = "button";
    button.dataset.choice = choice;
    button.addEventListener("click", () => confirmImport(choice));
    row.append(button);
  }
  const cancel = el("button", r.choices.length ? "Cancel" : "Close");
  cancel.type = "button";
  cancel.dataset.choice = "cancel";
  cancel.addEventListener("click", () => confirmImport("cancel"));
  row.append(cancel);
  parts.push(row, el("p", "", "error import-error"));
  box.replaceChildren(...parts);
}

async function confirmImport(choice) {
  const token = importing.token;
  const reply = choice === "cancel" && !importing.choices.length ? await call("cancel_import") : await call("confirm_import", token, choice);
  if (reply.error) {
    const line = $("import-card").querySelector(".import-error");
    if (line) line.textContent = reply.error;
    return;
  }
  importing = null;
  renderImport();
  if (reply.saved) $("share-note").textContent = `Added ${reply.saved.name} (${reply.saved.origin}).`;
  await loadAwards();
}

// ── Several awards at once: Collect selected…, Review selected… ──

const MODE_NAMES = { all: "All editions", new: "New editions only", custom: "Choose editions" };

function tickedAwards() {
  return awardList.filter((a) => awardTicks.has(a.id));
}

// The editions each mode would collect, as awards.select_editions does.
function editionsFor(award, setting) {
  if (setting.mode === "all") return award.editions;
  if (setting.mode === "new") return award.editions.filter((e) => !e.complete);
  return award.editions.filter((e) => setting.picked.has(e.key));
}

// What Review selected… would show for an award: the ticked editions, else every edition with a collection.
function reviewChoice(award) {
  const set = editionTicks[award.id] || new Set();
  const reviewable = (e) => Boolean(e.complete || (e.attempt && e.attempt.state === "partial"));
  const wanted = set.size ? award.editions.filter((e) => set.has(e.key)) : award.editions.filter(reviewable);
  return { award, wanted, missing: wanted.filter((e) => !reviewable(e)) };
}

function renderSelection() {
  const picked = tickedAwards();
  const busy = isBusy() || collectionBusy() || discoveryBusy();
  $("collect-selected").disabled = picked.length === 0 || busy;
  let why = "";
  const choices = picked.map(reviewChoice);
  const missing = choices.flatMap((c) => c.missing.map((e) => `${c.award.name} ${e.label} hasn't been collected yet.`));
  if (picked.length && missing.length) why = missing[0];
  else if (picked.length && choices.every((c) => c.wanted.length === 0)) why = "Nothing has been collected from these awards yet.";
  $("review-selected").disabled = picked.length === 0 || Boolean(why) || busy;
  $("select-note").textContent = picked.length ? (why || `${plural(picked.length, "award", "awards")} selected.`) : "";
  if (multi) renderMulti();
}

function openMulti() {
  multi = {};
  for (const award of tickedAwards()) multi[award.id] = { mode: award.needs_start_pages ? "all" : "new", picked: new Set() };
  multiMessage = "";
  renderMulti();
}

function renderMulti() {
  const box = $("multi-panel");
  box.hidden = !multi;
  if (!multi) return;
  const blocks = [];
  let blocked = false;
  for (const award of tickedAwards()) {
    const setting = multi[award.id] || (multi[award.id] = { mode: "new", picked: new Set() });
    const block = el("div", undefined, "multi-block");
    block.append(el("h4", award.name));
    if (award.needs_start_pages) {
      block.append(el("p", "Needs its start pages. Add them with Collect… on its row first.", "warn"));
      blocked = true;
      blocks.push(block);
      continue;
    }
    const modes = el("ul", undefined, "choices");
    for (const mode of ["all", "new", "custom"]) {
      modes.append(radio(`mode-${award.id}`, MODE_NAMES[mode], setting.mode === mode, () => { setting.mode = mode; renderMulti(); }));
    }
    block.append(modes);
    if (setting.mode === "custom") {
      const list = el("ul", undefined, "choices");
      for (const edition of award.editions) {
        const tick = document.createElement("input");
        tick.type = "checkbox";
        tick.checked = setting.picked.has(edition.key);
        tick.addEventListener("change", () => {
          if (tick.checked) setting.picked.add(edition.key);
          else setting.picked.delete(edition.key);
          renderMulti();
        });
        const label = el("label");
        label.append(tick, el("span", edition.label));
        const li = el("li");
        li.append(label);
        list.append(li);
      }
      block.append(list);
    }
    const chosen = editionsFor(award, setting);
    if (setting.mode === "new" && chosen.length === 0) {
      block.append(el("p", `Every edition of ${award.name} has been collected. Choose editions to collect one again.`, "warn"));
      blocked = true;
    } else if (chosen.length === 0) {
      block.append(el("p", "Choose at least one edition.", "warn"));
      blocked = true;
    } else {
      block.append(el("p", `${plural(chosen.length, "edition", "editions")} will be collected`, "muted edition-count"));
    }
    if (setting.mode !== "new") {
      const again = el("ul", undefined, "again");
      for (const edition of chosen.filter((e) => e.complete)) {
        again.append(el("li", `${edition.label}: collected on ${awardDate(edition.complete.date)} (${plural(edition.complete.sites || 0, "site", "sites")}): will be collected again`, "muted"));
      }
      block.append(again);
    }
    blocks.push(block);
  }
  const go = el("button", "Collect", "primary");
  const cancel = el("button", "Cancel");
  go.type = cancel.type = "button";
  go.id = "multi-start";
  go.disabled = blocked || blocks.length === 0 || isBusy() || collectionBusy() || discoveryBusy();
  go.addEventListener("click", startMulti);
  cancel.addEventListener("click", () => { multi = null; renderMulti(); });
  const row = el("div", undefined, "row");
  row.append(go, cancel);
  box.replaceChildren(el("p", "Collecting is free (no Claude cost) and may take a while for each edition.", "muted"), ...blocks, row,
    el("p", multiMessage, "error"));
}

async function startMulti() {
  const requests = tickedAwards().map((award) => {
    const setting = multi[award.id];
    return { award_id: award.id, mode: setting.mode, editions: setting.mode === "custom" ? [...setting.picked] : null };
  });
  const reply = await call("collect_many", requests);
  if (reply.error) { multiMessage = reply.error; renderMulti(); return; }
  multi = null;
  collectionGroup = null;
  collectionNote = "";
  renderMulti();
  pollCollection();
}

async function reviewSelected() {
  const choices = tickedAwards().map(reviewChoice).filter((c) => c.wanted.length)
    .map((c) => ({ award_id: c.award.id, editions: c.wanted.map((e) => e.key) }));
  const mine = ++previewing;
  const reply = await call("review_editions", choices);
  if (mine !== previewing) return;
  if (reply.error) { $("select-note").textContent = reply.error; return; }
  collectionIds = null;      // a review of several awards is not re-read when a run ends
  file = reply.file_name;
  $("file-name").textContent = reply.file_name;
  $("run-error").textContent = "";
  review = reply;
  older = null;
  picked = new Set();
  $("older-list").dataset.token = "";
  renderReview();
  renderStart();
  show("run");
  showReview();
}

function renderAwards() {
  const empty = $("awards-empty");
  if (awardsError) {
    empty.textContent = awardsError;
    empty.hidden = false;
  } else {
    empty.hidden = awardList.length > 0;
    empty.textContent = "No awards.";
  }
  $("award-list").replaceChildren(...awardList.map(awardRow));
  renderSelection();
  $("award-problems").replaceChildren(...awardProblems.map((p) => el("li", `${p.file}: ${p.message}`, "warn")));
}

async function loadAwards() {
  const reply = await call("list_awards");
  if (reply.error) {
    awardsError = reply.error;
  } else {
    awardsError = null;
    awardList = reply.awards;
    awardProblems = reply.problems;
  }
  renderAwards();
}

async function pollCollection() {
  if (collecting) return;
  collecting = true;
  const ended = await watch("get_collection", 700, (reply) => {
    collection = reply;
    renderCollection();
    renderStart();
  }, (reply) => !reply.busy);
  collecting = false;
  if (!ended) return;
  collectionGroup = null;
  if (collection && !collection.sample && collection.award_id) {
    const reply = await call("list_collections");
    if (!reply.error) collectionGroup = reply.collections.find((g) => g.job === collection.job) || null;
  }
  await loadAwards();
  renderCollection();
  renderStart();
}

function renderCollection() {
  const s = collection;
  $("collection").hidden = !s || s.state === "idle";
  if ($("collection").hidden) return;
  const busy = collectionBusy();
  $("collection-title").textContent =
    `${s.award_name}${s.sample ? " (sample)" : ""}: ${COLLECTION_STATES[s.state] || s.state}`;
  $("collection-progress").textContent = busy ? s.progress || "Working…" : "";
  const several = (s.awards || []).length > 1;
  if (several) $("collection-title").textContent = `${plural(s.awards.length, "award", "awards")}: ${COLLECTION_STATES[s.state] || s.state}`;
  const AWARD_STATES = { waiting: "Waiting", running: "Collecting", done: "Done", stopped: "Stopped" };
  $("collection-awards").hidden = !several;
  $("collection-awards").replaceChildren(...(several ? s.awards : []).map((a) => {
    const item = el("li");
    const now = a.state === "running" ? a.editions.find((e) => e.state === "running") : null;
    item.append(el("strong", a.name), " ", el("span", now ? `Collecting ${now.label}` : AWARD_STATES[a.state] || a.state, "badge"));
    const inner = el("ul");
    for (const e of a.editions) {
      const line = el("li");
      line.append(el("span", e.label), " ", el("span", EDITION_STATES[e.state] || e.state, "badge" + (e.state === "failed" ? " bad" : "")));
      if (e.sites !== null && e.sites !== undefined) line.append(el("span", ` ${plural(e.sites, "website", "websites")}`, "muted"));
      inner.append(line);
    }
    item.append(inner);
    return item;
  }));
  $("collection-editions").hidden = several;
  $("collection-editions").replaceChildren(...s.editions.map((e) => {
    const item = el("li");
    item.append(el("span", e.label), " ", el("span", EDITION_STATES[e.state] || e.state, "badge" + (e.state === "failed" ? " bad" : "")));
    let more = "";
    if (e.sites !== null && e.sites !== undefined) more += ` ${plural(e.sites, "website", "websites")}`;
    if (e.failed_pages) more += ` · ${plural(e.failed_pages, "page", "pages")} could not be read`;
    if (more) item.append(el("span", more, "muted"));
    return item;
  }));
  $("collection-error").textContent = s.problem || collectionNote;
  const group = collectionGroup;
  const pairs = s.sample ? s.pairs : [];
  let summary = "";
  if (!busy && s.sample) summary = `Sample: ${plural(new Set(pairs.map((p) => p.url)).size, "website", "websites")} found. Nothing was saved for review.`;
  else if (!busy && group) summary = group.reviewable.length
    ? `${plural(group.sites, "website", "websites")} found.` : "No website was found.";
  $("collection-summary").textContent = summary;
  $("collection-pairs").replaceChildren(...pairs.map((p) => el("li", `${p.url}  (found on ${p.source})`)));
  $("collection-stop").hidden = !busy;
  $("collection-stop").disabled = s.state !== "running";
  const reviewable = !busy && group && group.reviewable.length > 0;
  $("collection-review").hidden = !reviewable;
  $("collection-export").hidden = !reviewable;
}

async function stopCollection() {
  $("collection-stop").disabled = true;
  const reply = await call("stop_collection");
  if (reply.error) $("collection-error").textContent = reply.error;
}

// A review opened from a card far down the Run tab fills the card at the top:
// bring it into view and move focus there so it is also announced.
function showReview() {
  $("review").closest(".card").scrollIntoView({ block: "start", behavior: "instant" });
  $("review-summary").focus({ preventScroll: true });
}

async function previewCollection(ids) {
  const mine = ++previewing;
  const reply = await call("preview_collection", ids);
  if (mine !== previewing) return null;
  if (reply.error) {
    collectionNote = reply.error;
    $("run-error").textContent = reply.error;
    renderCollection();
    return null;
  }
  $("run-error").textContent = "";
  collectionIds = ids;
  file = reply.file_name;
  $("file-name").textContent = reply.file_name;
  review = reply;
  older = null;
  picked = new Set();
  $("older-list").dataset.token = "";
  renderReview();
  renderStart();
  show("run");
  return reply;
}

async function exportCollection() {
  const group = collectionGroup;
  if (!group) return;
  const reply = await previewCollection(group.reviewable);
  if (reply) { showReview(); await exportUrls(); }
}

async function exportUrls() {
  if (!review) return;
  const reply = await call("export_website_urls", review.token);
  const message = reply.error ? reply.error : reply.saved ? `Saved ${plural(reply.written, "row", "rows")} to ${reply.path}` : "";
  $("export-urls-message").textContent = message;
  if (reply.error) $("run-error").textContent = reply.error;
}

// ── Adding an award (guided discovery) ──

const DISCOVERY_STATES = { running: "Working it out", stopping: "Stopping", finished: "Done", stopped: "Stopped", failed: "Did not finish" };

function usd(x) {
  return "$" + x.toFixed(2);
}

async function openAdd() {
  addOpen = !addOpen;
  $("add-panel").hidden = !addOpen;
  $("add-error").textContent = "";
  if (!addOpen) return;
  const reply = await call("get_discovery_options");
  if (reply.error) { $("add-error").textContent = reply.error; return; }
  discoveryOptions = reply;
  $("add-claude").disabled = !reply.key_set;
  if (!reply.key_set) $("add-claude").checked = false;
  $("add-claude-note").textContent = reply.key_set ? "" : "Add your API key in Settings to let Claude help.";
  renderAddCost();
}

function renderAddCost() {
  const o = discoveryOptions;
  $("add-cost").textContent = o && $("add-claude").checked && !$("add-claude").disabled
    ? `Claude may be asked up to ${plural(o.questions, "question", "questions")} while working this out; each costs about ${usd(o.per_question)} (an estimate).`
    : "";
}

async function startDiscovery(name, url, useClaude) {
  $("add-error").textContent = "";
  const reply = await call("start_discovery", name, url, useClaude);
  if (reply.error) {
    $("add-error").textContent = reply.error;
    $("discovery-error").textContent = reply.error;
    return false;
  }
  addOpen = false;
  $("add-panel").hidden = true;
  $("discovery-error").textContent = "";
  shownQuestion = null;
  pollDiscovery();
  return true;
}

let repollDiscovery = false;   // a job started while the last poll loop was still finishing

async function pollDiscovery() {
  if (discovering) { repollDiscovery = true; return; }
  discovering = true;
  const ended = await watch("get_discovery", 600, (reply) => {
    discovery = reply;
    renderDiscovery();
    renderStart();
  }, (reply) => !reply.busy);
  discovering = false;
  if (repollDiscovery) { repollDiscovery = false; return pollDiscovery(); }
  if (ended) { renderDiscovery(); renderStart(); }
}

function radio(group, label, checked, onPick) {
  const input = document.createElement("input");
  input.type = "radio";
  input.name = group;
  input.checked = checked;
  input.addEventListener("change", onPick);
  const wrap = el("label");
  wrap.append(input, el("span", label));
  const item = el("li");
  item.append(wrap);
  return item;
}

function updateAnswerButton(question, button) {
  button.disabled = question.kind === "extract"
    ? question.pages.some((p) => chosen[p.page] === undefined)
    : chosen.index === undefined;
}

function renderQuestion(question) {
  const box = $("discovery-question");
  box.hidden = !question;
  if (!question) { shownQuestion = null; box.replaceChildren(); return; }
  if (shownQuestion === question.id) return;   // the choices stay as the user left them
  shownQuestion = question.id;
  chosen = {};
  box.replaceChildren();
  box.append(el("p", question.text));
  if (question.note) box.append(el("p", question.note, "warn"));
  const proposal = question.proposal;
  if (proposal) box.append(el("p", `Claude suggested the marked choices: ${proposal.reason || "no reason given"}`, "muted"));
  const go = el("button", "Use these answers", "primary");
  go.type = "button";
  if (question.kind === "extract") {
    for (const [n, page] of question.pages.entries()) {
      const suggested = proposal && proposal.picks ? (proposal.picks[page.page] ?? -1) : undefined;
      if (suggested !== undefined) chosen[page.page] = suggested;
      box.append(el("h4", page.title || page.page), el("p", page.page, "muted"));
      const list = el("ul", undefined, "choices");
      for (const [i, link] of page.links.entries()) {
        const text = [link.text, link.label, link.url, link.context].filter(Boolean).join(" · ");
        list.append(radio(`q${n}`, text, suggested === i, () => { chosen[page.page] = i; updateAnswerButton(question, go); }));
      }
      list.append(radio(`q${n}`, "None of these", suggested === -1, () => { chosen[page.page] = -1; updateAnswerButton(question, go); }));
      box.append(list);
    }
  } else {
    box.append(el("h4", question.title || question.page), el("p", question.page, "muted"));
    if (proposal) chosen.index = proposal.index;
    const list = el("ul", undefined, "choices");
    for (const [i, link] of question.links.entries()) {
      list.append(radio("q", `${link.text || "(no text)"} · ${link.url}`, proposal && proposal.index === i,
        () => { chosen.index = i; updateAnswerButton(question, go); }));
    }
    list.append(radio("q", "None of these", false, () => { chosen.index = -1; updateAnswerButton(question, go); }));
    box.append(list);
  }
  go.addEventListener("click", async () => {
    go.disabled = true;
    const reply = await call("answer_discovery", question.id, question.kind === "extract" ? { picks: { ...chosen } } : { index: chosen.index });
    if (reply.error) { $("discovery-error").textContent = reply.error; go.disabled = false; }
  });
  updateAnswerButton(question, go);
  box.append(go);
}

let corrections = {};      // the answers being made: page -> author URL or null (a detail page); page -> {link URL: true/false} (a listing)
let correctingPage = null; // the page whose candidates are open
let correctionsFor = null; // the token the answers belong to
let dismissedCheck = false;

function effectiveChoice(result, page) {
  if (page in corrections) return corrections[page];
  const row = result.sample.rows.find((r) => r.page === page);
  const entry = result.pages.find((p) => p.page === page);
  return row ? row.website : entry ? entry.current : null;
}

function candidateList(entry, current, onPick) {
  const list = el("ul", undefined, "choices");
  const group = `c-${entry.page}`;
  for (const link of entry.links) {
    const text = [link.text, link.label, link.url, link.context].filter(Boolean).join(" · ");
    list.append(radio(group, text, current === link.url, () => onPick(link.url)));
  }
  list.append(radio(group, "None of these", current === null, () => onPick(null)));
  return list;
}

function originalChoice(result, page) {
  const row = result.sample.rows.find((r) => r.page === page);
  const entry = result.pages.find((p) => p.page === page);
  return row ? row.website : entry ? entry.current : null;
}

// Choosing what the row already had is no correction: the answer is dropped.
function pickAnswer(page, value) {
  if (value === originalChoice(discovery.result, page)) delete corrections[page];
  else corrections[page] = value;
  renderDiscovery();
}

const hasCorrections = () => Object.keys(corrections).length > 0;

function changeMark(result, row) {
  const many = result.per_page === "many";
  const found = (result.changes || []).find((c) => c.page === row.page && (!many || c.new === row.website));
  if (dismissedCheck || !found) return "";
  if (found.status === "new") return "New";
  if (found.status === "changed") return `Changed from ${found.old}`;
  return "";
}

function renderResult(s) {
  const result = s.result;
  $("discovery-result").hidden = !result;
  if (!result) return;
  if (correctionsFor !== s.token) {   // a new result: its answers start from what it took
    corrections = {};
    correctingPage = null;
    correctionsFor = s.token;
    dismissedCheck = false;
  }
  const busy = discoveryBusy();
  const many = result.per_page === "many";
  const editable = !busy && Boolean(s.token) && result.pages.length > 0;
  $("discovery-findings").replaceChildren(...result.findings.map((f) =>
    el("li", `${f.step}: ${f.choice} (${f.confidence} confidence). ${f.evidence}`)));
  const sample = result.sample;
  $("discovery-counts").textContent =
    `${plural(sample.total, "author website", "author websites")} in the sample from ${plural(sample.pages_fetched, "page", "pages")}; `
    + `${sample.failed} failed, ${sample.no_match} without a link, ${sample.ambiguous} unclear.`;
  $("discovery-rule").textContent = result.rule ? `Rule: ${result.rule}${result.confidence ? ` (${result.confidence} confidence)` : ""}` : "";
  $("discovery-weak").textContent = result.confidence === "low"
    ? "Weak rule: it takes the only outside link on each page; pages with more than one are skipped." : "";
  const body = $("discovery-sample").querySelector("tbody");
  const rows = [];
  for (const r of sample.rows) {
    const tr = el("tr");
    const mine = many ? (corrections[r.page] || {})[r.website] : corrections[r.page];
    const shown = many ? r.website : (r.page in corrections ? (corrections[r.page] === null ? "(none of these)" : corrections[r.page]) : r.website);
    const mark = (many ? mine === false : r.page in corrections && corrections[r.page] !== r.website) ? "Corrected" : changeMark(result, r);
    tr.append(el("td", r.page), el("td", shown), el("td", mark));
    const cell = el("td");
    if (editable && many) {
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = mine === false;
      box.addEventListener("change", () => {
        corrections[r.page] = { ...(corrections[r.page] || {}), [r.website]: !box.checked };
        if (corrections[r.page][r.website] === true) delete corrections[r.page][r.website];
        if (!Object.keys(corrections[r.page]).length) delete corrections[r.page];
        renderDiscovery();
      });
      const label = el("label");
      label.append(box, el("span", "Not an author website"));
      cell.append(label);
    } else if (editable) {
      const open = el("button", "Correct");
      open.type = "button";
      open.addEventListener("click", () => { correctingPage = correctingPage === r.page ? null : r.page; renderDiscovery(); });
      cell.append(open);
    }
    tr.append(cell);
    rows.push(tr);
    const entry = result.pages.find((p) => p.page === r.page);
    if (editable && !many && correctingPage === r.page && entry) {
      const more = el("tr");
      const td = el("td");
      td.colSpan = 4;
      td.append(candidateList(entry, effectiveChoice(result, r.page), (value) => pickAnswer(r.page, value)));
      more.append(td);
      rows.push(more);
    }
  }
  if (!dismissedCheck) {
    for (const c of (result.changes || []).filter((x) => x.status === "removed")) {
      const tr = el("tr");
      tr.append(el("td", c.page), el("td", c.old), el("td", "Removed"), el("td"));
      rows.push(tr);
    }
  }
  body.replaceChildren(...rows);
  const untaken = many ? [] : result.pages.filter((p) => !sample.rows.some((r) => r.page === p.page));
  $("discovery-untaken-title").hidden = !editable || untaken.length === 0;
  $("discovery-untaken").replaceChildren(...(editable ? untaken : []).map((entry) => {
    const item = el("li");
    const open = el("button", "Correct");
    open.type = "button";
    open.addEventListener("click", () => { correctingPage = correctingPage === entry.page ? null : entry.page; renderDiscovery(); });
    item.append(el("span", `${entry.title || entry.page} · ${entry.page} `), open);
    if (correctingPage === entry.page) item.append(candidateList(entry, effectiveChoice(result, entry.page), (value) => pickAnswer(entry.page, value)));
    return item;
  }));
  $("discovery-warnings").replaceChildren(...(result.warnings || []).map((w) => el("li", w, "warn")));
  const problems = [
    ...result.unsettled.map((u) => `${u.message}${u.detail && u.detail !== u.message ? " " + u.detail : ""}`),
    ...sample.publishers.map((p) => `Skipped ${p.link} on ${p.page}: ${p.reason}`),
    ...result.answers.map((a) => `${a.kind}: ${a.outcome}${a.reason ? " (" + a.reason + ")" : ""}`),
  ];
  if (result.claude_error) problems.push(`Claude can't be asked: ${result.claude_error}`);
  $("discovery-problems").replaceChildren(...problems.map((p) => el("li", p)));
  $("discovery-explain").textContent = result.recipe_ready ? ""
    : (result.reason || "No way to read this site could be worked out, so nothing can be saved. Nothing is guessed.");
  const check = s.check && !dismissedCheck ? s.check : null;
  $("discovery-check-box").hidden = !check;
  if (check) {
    $("discovery-check-reason").textContent = check.reason;
    $("discovery-check-conflicts").replaceChildren(...check.conflicts.map((c) => {
      const choice = effectiveChoice(result, c.page);
      return el("li", `${c.page}: ${c.problem} Your choice: ${choice === null || choice === undefined ? "none of these" : choice}`);
    }));
    $("discovery-check-unchecked-title").hidden = check.unchecked.length === 0;
    $("discovery-check-unchecked").replaceChildren(...check.unchecked.map((u) => el("li", u)));
  }
  $("discovery-check").hidden = !editable;
  $("discovery-check").disabled = !hasCorrections();
  $("discovery-unchecked").textContent = editable && hasCorrections()
    ? "Check your corrections first, or put the rows back as they were." : "";
}

function answersToSend(result) {
  const labels = {};
  if (result.per_page === "many") {
    for (const entry of result.pages) {
      const marks = {};
      for (const link of entry.links) marks[link.url] = true;
      Object.assign(marks, corrections[entry.page] || {});
      labels[entry.page] = marks;
    }
    return labels;
  }
  for (const entry of result.pages) {
    const value = effectiveChoice(result, entry.page);
    if (value !== undefined && (value !== null || entry.page in corrections)) labels[entry.page] = value;
  }
  return labels;
}

async function checkCorrections() {
  const labels = answersToSend(discovery.result);
  $("discovery-error").textContent = "";
  const reply = await call("correct_discovery", discovery.token, labels);
  if (reply.error) { $("discovery-error").textContent = reply.error; return; }
  dismissedCheck = false;
  discovery = { ...discovery, busy: true, state: "running" };
  renderDiscovery();
  pollDiscovery();
}

function renderDiscovery() {
  const s = discovery;
  $("discovery").hidden = !s || s.state === "idle";
  if ($("discovery").hidden) { shownQuestion = null; return; }
  const busy = discoveryBusy();
  $("discovery-title").textContent = `${s.name}: ${DISCOVERY_STATES[s.state] || s.state}`;
  $("discovery-progress").replaceChildren(...s.progress.slice(-6).map((line) => el("li", line)));
  $("discovery-notice").textContent = s.notice || "";
  $("discovery-error").textContent = s.problem && !busy ? s.problem : $("discovery-error").textContent;
  renderQuestion(s.question);
  renderResult(s);
  const c = s.cost;
  $("discovery-cost").textContent = busy ? "" : c.input_tokens || c.output_tokens
    ? `Claude cost for this search: ${usd(c.usd)} (${c.input_tokens} tokens in, ${c.output_tokens} out).`
    : "Claude was not asked: no cost.";
  const ready = !busy && s.result && s.result.recipe_ready && s.token;
  const checked = !busy && s.result && ((s.result.changes && s.result.changes.length) || s.check) && !dismissedCheck;
  $("discovery-again").hidden = !checked;
  const failedOrNone = !busy && s.state !== "idle" && !ready;
  $("discovery-stop").hidden = !busy;
  $("discovery-stop").disabled = s.state !== "running";
  $("discovery-approve").hidden = !ready || hasCorrections();
  $("discovery-discard").hidden = busy || !s.token;
  const canRetry = failedOrNone && s.state !== "stopped" && !s.use_claude && discoveryOptions && discoveryOptions.key_set;
  $("discovery-retry").hidden = !canRetry;
  $("discovery-cancel").hidden = !failedOrNone || Boolean(s.token);
}

async function finishDiscovery(name) {
  const reply = await call(name, ...(name === "save_discovered" ? [discovery.token] : []));
  if (reply.error) { $("discovery-error").textContent = reply.error; return; }
  discovery = null;
  shownQuestion = null;
  $("discovery-error").textContent = "";
  renderDiscovery();
  renderStart();
  await loadAwards();
}

// ── Start ──

let started = false;

function init() {
  if (started || !(window.pywebview && window.pywebview.api && window.pywebview.api.get_state)) return;
  started = true;
  watchSetup();
  poll();
  loadAwards();
  call("get_discovery_options").then((reply) => { if (!reply.error) discoveryOptions = reply; });
  call("get_discovery").then((reply) => {
    if (!reply.error && reply.busy) pollDiscovery();
  });
  call("get_collection").then((reply) => {
    if (!reply.error && reply.busy) pollCollection();
  });
}

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => show(tab.dataset.screen));
}
$("choose").addEventListener("click", chooseFile);
$("start").addEventListener("click", startReviewed);
$("cancel-review").addEventListener("click", cancelReview);
$("older-all").addEventListener("click", () => chooseOlder("all"));
$("older-some").addEventListener("click", () => chooseOlder("some"));
$("older-none").addEventListener("click", () => chooseOlder("none"));
$("stop").addEventListener("click", async () => {
  $("stop").disabled = true;
  const reply = await call("stop");
  if (reply.error) $("run-error").textContent = reply.error;
});
$("bridge-retry").addEventListener("click", retryBridge);
$("collection-stop").addEventListener("click", stopCollection);
$("collection-review").addEventListener("click", async () => {
  if (collectionGroup && await previewCollection(collectionGroup.reviewable)) showReview();
});
$("collection-export").addEventListener("click", exportCollection);
$("export-urls").addEventListener("click", exportUrls);
$("add-award").addEventListener("click", openAdd);
$("collect-selected").addEventListener("click", openMulti);
$("import-award").addEventListener("click", importAward);
$("review-selected").addEventListener("click", reviewSelected);
$("add-cancel").addEventListener("click", () => { addOpen = false; $("add-panel").hidden = true; });
$("add-claude").addEventListener("change", renderAddCost);
$("add-start").addEventListener("click", () => startDiscovery($("add-name").value, $("add-url").value.trim(), $("add-claude").checked));
$("discovery-stop").addEventListener("click", async () => {
  $("discovery-stop").disabled = true;
  const reply = await call("stop_discovery");
  if (reply.error) $("discovery-error").textContent = reply.error;
});
$("discovery-approve").addEventListener("click", () => finishDiscovery("save_discovered"));
$("discovery-check").addEventListener("click", checkCorrections);
$("discovery-again").addEventListener("click", () => { dismissedCheck = true; renderDiscovery(); });
$("discovery-discard").addEventListener("click", () => finishDiscovery("discard_discovery"));
$("discovery-cancel").addEventListener("click", () => finishDiscovery("discard_discovery"));
$("discovery-retry").addEventListener("click", async () => {
  const { name, url } = discovery;
  $("discovery-error").textContent = "";
  await startDiscovery(name, url, true);
});
$("pick-run").addEventListener("change", () => {
  closeRename();
  openResults($("pick-run").value);
});
$("rename").addEventListener("click", openRename);
$("rename-form").addEventListener("submit", saveName);
$("rename-cancel").addEventListener("click", closeRename);
$("list-filter").addEventListener("input", renderEntries);
$("list-all").addEventListener("click", () => {
  for (const entry of shownEntries()) selected.add(entry);
  renderSelection();
});
$("list-none").addEventListener("click", () => { selected.clear(); anchor = null; renderSelection(); });
$("list-remove").addEventListener("click", askRemove);
$("list-yes").addEventListener("click", removeSelected);
$("list-no").addEventListener("click", () => { $("list-confirm").hidden = true; });
$("pick-status").addEventListener("change", () => { siteF.status = $("pick-status").value; applyFilters("sites"); });
$("site-search").addEventListener("input", () => { siteF.search = $("site-search").value; applyFilters("sites"); });
$("mail-type").addEventListener("change", () => { mailF.type = $("mail-type").value; applyFilters("mail"); });
$("mail-warn").addEventListener("change", () => { mailF.warn = $("mail-warn").value; applyFilters("mail"); });
$("mail-sel").addEventListener("change", () => { mailF.sel = $("mail-sel").value; applyFilters("mail"); });
$("mail-search").addEventListener("input", () => { mailF.search = $("mail-search").value; applyFilters("mail"); });
$("view-sites").addEventListener("click", () => { showView("sites"); });
$("view-mail").addEventListener("click", () => { showView("mail"); });
$("back").addEventListener("click", back);
function setShown(on) {
  for (const entry of mailEntries) {
    if (entry.tr.hidden) continue;
    entry.box.checked = on;
    pickMap().set(entry.key, on);
  }
  updateCounts();
}
$("mail-all").addEventListener("click", () => setShown(true));
$("mail-none").addEventListener("click", () => setShown(false));
for (const button of document.querySelectorAll("th .sort")) {
  button.addEventListener("click", () => clickSort(button.closest("table").id === "table" ? "sites" : "mail", button.dataset.key));
}
$("act-exclude").addEventListener("click", () => act("exclude"));
$("act-include").addEventListener("click", () => act("include"));
$("act-block").addEventListener("click", () => act("block"));
$("act-domain").addEventListener("click", () => act("domain"));
$("domain-yes").addEventListener("click", blockDomains);
$("domain-no").addEventListener("click", () => { $("domain-confirm").hidden = true; blocking = null; });
$("export-mail").addEventListener("click", openExport);
$("export-go").addEventListener("click", runExport);
$("export-cancel").addEventListener("click", closeExport);
$("export-report").addEventListener("click", exportReport);
$("key-form").addEventListener("submit", (event) => {
  event.preventDefault();
  changeKey("save_key", "Key saved.", $("key-input").value);
});
$("reuse-form").addEventListener("submit", saveSettings);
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
