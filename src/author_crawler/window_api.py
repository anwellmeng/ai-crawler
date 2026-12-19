"""What the app's window can call.

Imports config (through db and runner), so app.py must call setup_environment()
before importing this module.

pywebview exposes every public attribute of the js_api object to the page and
runs each call on its own thread. So all state has an underscore name, and every
public method returns a dict and never raises: a failure is {"error": sentence}.
The technical detail goes to the log only.
"""

from __future__ import annotations

import csv
import functools
import json
import logging
import os
import re
import threading
import uuid
from collections import Counter
from pathlib import Path

from . import awards, collect, db, discovering, sharing, eligibility, history, keychain, mail, planning, runstate, suppress
from .app import install_browser
from .awake import keep_awake
from .diagnostics import DETAILS_LENGTH, redact
from .ingest import ListError, plan_from_collections, read_list
from . import config
from .config import FREE_MAIL_DOMAINS, OUTPUTS_DIR
from .runner import Run
from .utils import page_key
from .suppress import listed_in, load_do_not_email, scrub

logger = logging.getLogger(__name__)

_INPUT_TYPES = (".csv", ".xlsx")
_NAME_LENGTH = 80  # of a run's name
_TEXT_LENGTH = 200  # of a list's cell shown in the review

MISSING_KEY = "No API key is set. Add your Anthropic API key in Settings."
BAD_KEY = "Claude did not accept the API key. Check it in Settings."
KEY_NOT_ALLOWED = "This API key is not allowed to do that. Check the key in your Anthropic account."
NO_CREDIT = ("The Anthropic account has no credit left or has reached its spending limit. "
             "Check billing in your Anthropic account.")
NO_INTERNET = "Could not reach Claude. Check your internet connection and try again."
CLAUDE_UNAVAILABLE = "Claude could not be used just now. Try again in a few minutes."
BROWSER_FAILED = "The browser the app uses could not start. Quit the app, open it again and retry."
GENERIC = "Something went wrong. The details are in the log file."
BUSY = "A run is in progress. Stop it or wait for it to finish first."
COLLECTING = "A collection is in progress. Stop it or wait for it to finish first."
RUN_BUSY_ADD = "A run is in progress. Stop it or wait for it to finish before adding an award."
DISCOVERING = "An award is being added. Stop it or wait for it to finish first."
RUN_BUSY_COLLECT = "A run is in progress. Stop it or wait for it to finish before collecting."

# Sentences from runner.py and export.py that are already fit to show.
_EMAIL_COLUMNS = ("author_emails", "rep_emails", "check_emails")
_NAME_BAD = re.compile(r"[^A-Za-z0-9 _.\-]")
_ADDRESS = re.compile(r"[^\s@]+@[^\s@]+")
_DOMAIN = re.compile(r"(?:[a-z0-9\-]+\.)+[a-z0-9\-]+")
_PLAIN_STARTS = {"Claude refused the request": "claude_refused", "The file has no usable": "list_unreadable",
                 "Some steps had work": "nothing_succeeded", "The run stopped early": "run_incomplete"}
# What the page offers next, by kind of problem. The rest have no button.
_ACTIONS = {"missing_key": "open_settings", "bad_key": "open_settings", "key_not_allowed": "open_settings",
            "claude_refused": "open_settings", "export_refused": "open_settings",
            "browser_download": "retry_download", "database": "try_again"}
_EXPORT_REFUSED = "Nothing was exported."


def explain(raw: str | None) -> tuple[str, str] | None:
    """A run's stored error as (kind, sentence for someone who is not technical)."""
    if not raw:
        return None
    head, refused, tail = raw.partition(_EXPORT_REFUSED)
    if refused:  # runner appends the do-not-email reason to any earlier error
        earlier = explain(head.strip())
        return "export_refused", " ".join(filter(None, [earlier and earlier[1], refused + tail]))
    for start, kind in _PLAIN_STARTS.items():
        if raw.startswith(start):
            return kind, raw
    text = raw.lower()

    def has(*words):
        return any(w in text for w in words)

    if has("anthropic_api_key is not set"):
        return "missing_key", MISSING_KEY
    if has("headless browser", "browser failed", "browsertype.", "playwright", "browser has been closed"):
        return "browser", BROWSER_FAILED
    if has("credit balance", "billing", "error code: 402", "spend limit", "spending limit", "usage limit"):
        return "no_credit", NO_CREDIT
    if has("error code: 401", "authentication_error", "invalid x-api-key"):
        return "bad_key", BAD_KEY
    if has("error code: 403", "permission_error"):
        return "key_not_allowed", KEY_NOT_ALLOWED
    if has("connection error", "request timed out"):
        return "no_internet", NO_INTERNET
    if has("test call to"):
        return "claude_unavailable", CLAUDE_UNAVAILABLE
    return "unexpected", GENERIC


def plain_error(raw: str | None) -> str | None:
    found = explain(raw)
    return found[1] if found else None


def _problem(kind: str, message: str, raw: str | None = None, action: str | None = None) -> dict:
    """What the page shows for a failure. `details` is the raw text, redacted."""
    action = action or _ACTIONS.get(kind)
    details = redact(raw)[:DETAILS_LENGTH] if raw and raw != message else ""
    return {"kind": kind, "message": message, "action": action, "details": details or None}


class _Refused(Exception):
    """A request that can't be done; its text is for the user."""


def _safe(method):
    @functools.wraps(method)
    def call(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except (_Refused, keychain.KeychainError) as exc:
            return {"error": str(exc)}
        except Exception:
            logger.exception("%s failed", method.__name__)
            return {"error": GENERIC}

    return call


def _first(chosen) -> str | None:
    """pywebview's dialogs return a tuple, a string or None."""
    if isinstance(chosen, (list, tuple)):
        chosen = chosen[0] if chosen else None
    return str(chosen) if chosen else None


def _mark_listed(rows: list[dict], entries: set[str], run_id: int | None = None) -> None:
    """For the screen only: give each row "do_not_email" (column -> the listed
    addresses in it). Ones export left out of the CSV are put back in the column
    the run's own result has them in (the pinned one, not whatever a later run
    found); anything else it left out stays out. A run with no stored list (one
    from before the list was kept) falls back to the site's current row."""
    if run_id is not None and runstate.has_list(run_id):
        stored = runstate.run_rows(run_id)
    else:
        with db.get_conn() as conn:
            stored = conn.execute(f"SELECT url, {', '.join(_EMAIL_COLUMNS)} FROM authors").fetchall()
    by_url = {scrub(r["url"], entries): r for r in stored}  # as export wrote the url
    for row in rows:
        values = {c: [a for a in (row.get(c) or "").split("; ") if a] for c in _EMAIL_COLUMNS}
        shown = {a.lower() for column in values.values() for a in column}
        record = by_url.get(scrub(row["url"], entries))
        marked = {}
        for column, addresses in values.items():
            for address in ((record[column] or "").split(";") if record else []):
                address = address.strip()
                if address and address.lower() not in shown and listed_in(address, entries):
                    addresses.append(address)
                    shown.add(address.lower())
            listed = [a for a in addresses if listed_in(a, entries)]
            if listed:
                row[column] = "; ".join(addresses)
                marked[column] = listed
        row["do_not_email"] = marked


def _load_env_file() -> None:
    """analyze.py loads .env on import. Do that before changing the key, so a
    later first import can't bring a deleted key back."""
    from . import analyze  # noqa: F401


class Api:
    def __init__(self, pick_file=lambda: None, pick_save=lambda name: None, *,
                 pick_list=lambda: None, pick_award=lambda: None, install=install_browser, awake=keep_awake):
        """pick_file(), pick_save(suggested_name) and pick_list() (a do-not-email
        list to import) show the file dialogs and return a path, or None if
        cancelled."""
        self._pick_file = pick_file
        self._pick_save = pick_save
        self._pick_list = pick_list
        self._pick_award = pick_award
        self._install = install
        self._awake = awake
        self._run = Run()
        self._collector = collect.Collector()
        self._discoverer = discovering.Discoverer()
        self._lock = threading.Lock()  # start, resume and key changes, one at a time
        self._setup_lock = threading.Lock()
        self._setup = {"browser": "installing", "percent": None, "problem": None}
        self._setup_thread: threading.Thread | None = None
        self._logged: set[tuple] = set()
        self._export_preview: dict | None = None   # the mailing-list export being reviewed
        self._import_preview: dict | None = None   # the award file being previewed: {token, award, case, signature}
        self._preview: dict | None = None   # {token, path, file_name, plan} of the list being reviewed

    # ── For app.py, not the page ──────────────────────────────────────────────

    def _startup(self) -> None:
        """Call once, after setup_environment(). The browser installs in the background."""
        from .pipeline import _configure_logging

        _configure_logging()
        with self._setup_lock:
            if self._setup_thread and self._setup_thread.is_alive():
                return
            self._setup = {"browser": "installing", "percent": None, "problem": None}
        try:
            db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)  # nothing else creates it
            db.init_db()
            db.stop_orphaned_runs()
            db.stop_orphaned_collections()
            history.recover_exports()
        except Exception as exc:
            logger.exception("Could not open the database")
            self._set_setup(browser="failed", problem=_problem(
                "database", "The app's saved data could not be opened. The details are in the log file.",
                f"{type(exc).__name__}: {exc}"))
            return
        with self._setup_lock:
            self._setup_thread = threading.Thread(target=self._install_browser, name="setup", daemon=True)
            self._setup_thread.start()

    def _set_setup(self, **fields) -> None:
        with self._setup_lock:
            self._setup.update(fields)

    def _install_browser(self) -> None:
        def progress(line: str) -> None:
            found = re.search(r"(\d{1,3})%", line)
            if found:
                self._set_setup(percent=int(found.group(1)))

        try:
            self._install(progress)
        except Exception as exc:
            logger.exception("Browser install failed")
            offline = any(w in str(exc) for w in ("ENOTFOUND", "EAI_AGAIN", "ECONN", "ETIMEDOUT", "ENETUNREACH"))
            why = " Check your internet connection." if offline else " The details are in the log file."
            self._set_setup(browser="failed", problem=_problem(
                "browser_download", "The browser could not be downloaded." + why, f"{type(exc).__name__}: {exc}"))
        else:
            self._set_setup(browser="ready", percent=None, problem=None)

    def _is_busy(self) -> bool:
        return self._run.busy or self._collector.busy or self._discoverer.busy

    def _shutdown(self, timeout: float = 60.0) -> bool:
        """Before quitting: stop any run and wait for its CSV. False if it is
        still going after `timeout` seconds (the next start marks it stopped)."""
        self._run.stop()
        self._collector.stop()
        self._discoverer.stop()
        self._run.join(timeout)
        self._collector.join(timeout)
        self._discoverer.join(timeout)
        return not (self._run.busy or self._collector.busy or self._discoverer.busy)

    # ── Startup state ─────────────────────────────────────────────────────────

    @_safe
    def get_state(self) -> dict:
        with self._setup_lock:
            setup = dict(self._setup)
        problem = setup.pop("problem")  # not "error": that key means the call itself failed
        return dict(setup, setup_problem=problem, ready=setup["browser"] == "ready", key=self.get_key())

    @_safe
    def retry_setup(self) -> dict:
        """After a failed browser install."""
        with self._setup_lock:
            failed = self._setup["browser"] == "failed"
        if failed:
            self._startup()
        return self.get_state()

    # ── Runs ──────────────────────────────────────────────────────────────────

    def _run_problem(self, run_id, raw: str | None) -> dict | None:
        if not raw:
            return None
        if (run_id, raw) not in self._logged:  # the page polls; log once
            self._logged.add((run_id, raw))
            logger.error("Run %s: %s", run_id, raw)
        kind, message = explain(raw)
        return _problem(kind, message, raw)

    @_safe
    def get_status(self) -> dict:
        state = self._run.snapshot()
        state["problem"] = self._run_problem(state["run_id"], state.pop("error"))
        state["busy"] = self._run.busy
        return state

    def _ready_to_run(self) -> None:
        with self._setup_lock:
            if self._setup["browser"] != "ready":
                problem = self._setup["problem"]
                raise _Refused(problem["message"] if problem else "The app is still getting ready. Try again shortly.")
        if self._run.busy:
            raise _Refused(BUSY)
        if self._collector.busy:
            raise _Refused(COLLECTING)
        if self._discoverer.busy:
            raise _Refused(DISCOVERING)
        _load_env_file()
        if not keychain.apply_key():
            raise _Refused(MISSING_KEY)

    def _watch(self) -> None:
        """Keep the computer awake until the run that just started ends."""
        def wait():
            with self._awake():
                self._run.join()

        threading.Thread(target=wait, name="keep-awake", daemon=True).start()

    @_safe
    def choose_file(self) -> dict:
        path = _first(self._pick_file())
        return {"path": path, "name": Path(path).name if path else None}

    def _read_checked(self, path):
        """The list in the file at `path`, as start has always checked it."""
        file = Path(str(path or ""))
        if file.suffix.lower() not in _INPUT_TYPES:
            raise _Refused("Choose a .csv or .xlsx file.")
        if not file.is_file():
            raise _Refused("That file could not be found. Choose it again.")
        try:
            return file, read_list(file)  # here, so a list that can't be used creates no run
        except ListError as exc:
            raise _Refused(exc.message) from None

    def _begin(self, plan, file_name: str, review, refresh) -> dict:
        with self._lock:
            self._ready_to_run()
            run_id = self._run.start(plan, file_name,
                                     kinds={s.key: s.kind for s in review.sites}, refresh=refresh)
            self._preview = None
            self._watch()
        return {"run_id": run_id}

    def _remember_plan(self, plan, file_name: str, path: str | None, source: dict | None = None) -> dict:
        """Classify `plan`, keep it as the one list being reviewed and describe it for the page."""
        review = planning.classify(plan, planning.reuse_days())
        token = uuid.uuid4().hex
        with self._lock:
            self._preview = {"token": token, "path": path, "file_name": file_name, "plan": plan,
                             "outdated": {s.url for s in review.outdated()}}
        reply = {"token": token, "file_name": file_name, "total": len(review.sites), "counts": dict(review.counts),
                 "unusable": [{"line": line, "text": text[:_TEXT_LENGTH]} for line, text in review.unusable[:10]],
                 "unusable_total": len(review.unusable), "blocked": review.blocked, "repeated": review.repeated,
                 "outdated": [{"url": s.url, "age_days": s.age_days} for s in review.outdated()],
                 "reuse_days": review.reuse_days, "estimate": planning.estimate(review, "none")}
        if source is not None:
            reply["source"] = source
        return reply

    @_safe
    def preview_list(self, path: str) -> dict:
        """Read a list and say what a run on it would do. Writes nothing; keeps
        the list in memory (one at a time) for start_reviewed."""
        file, plan = self._read_checked(path)
        return self._remember_plan(plan, file.name, str(file))

    @_safe
    def preview_collection(self, collection_ids) -> dict:
        """The same review for collected editions (complete or partial, not a sample), without
        collecting again. Shares preview_list's one slot, so start_reviewed works on it."""
        try:
            ids = [int(i) for i in (collection_ids or [])]
        except (TypeError, ValueError):
            raise _Refused("Choose a collection from the list.") from None
        try:
            plan = plan_from_collections(ids)
        except ListError as exc:
            raise _Refused(exc.message) from None
        with db.get_conn() as conn:
            rows = {r["id"]: r for r in conn.execute(
                f"SELECT * FROM collections WHERE id IN ({','.join('?' * len(ids))})", ids)}
            library = {a.id: a for a in awards.library().awards}
            source_awards: dict[str, dict] = {}
            for cid in dict.fromkeys(ids):
                row = rows[cid]
                award = library.get(row["award_id"])
                labels = {e.key: e.label for e in award.editions} if award else {}
                block = source_awards.setdefault(row["award_id"], {"award_id": row["award_id"],
                                                                   "award": award.name if award else row["award_id"],
                                                                   "editions": {}})
                edition = block["editions"].setdefault(row["edition_key"], {
                    "label": labels.get(row["edition_key"], row["edition_key"]), "ids": [], "keys": set()})
                edition["ids"].append(cid)
                edition["state"], edition["failed_pages"] = row["state"], collect._failed_pages(row["error"])
                edition["keys"] |= {page_key(r["url"]) for r in conn.execute(
                    "SELECT url FROM collection_sites WHERE collection_id = ?", (cid,))}
        source = {"awards": [
            {"award_id": b["award_id"], "award": b["award"],
             "editions": [{"label": e["label"], "state": e["state"], "sites": len(e["keys"]),
                           "failed_pages": e["failed_pages"], "ids": e["ids"]} for e in b["editions"].values()]}
            for b in source_awards.values()]}
        return self._remember_plan(plan, plan.file_name, None, source)

    @_safe
    def cancel_preview(self) -> dict:
        with self._lock:
            self._preview = None
        return {}

    @_safe
    def start_reviewed(self, token: str, refresh) -> dict:
        """Start the run for the previewed list. `refresh`: "all", "none" or a
        list of the preview's outdated urls to fetch again; the rest are reused."""
        with self._lock:
            preview = self._preview
        if preview is None or token != preview["token"]:
            raise _Refused("Choose the list again.")
        plan = preview["plan"]
        review = planning.classify(plan, planning.reuse_days())  # the database as it is now
        if refresh == "all":
            chosen = [s.url for s in review.outdated()]
        elif refresh == "none":
            chosen = []
        elif isinstance(refresh, (list, tuple)) and all(isinstance(u, str) for u in refresh):
            chosen = list(refresh)
        else:
            raise _Refused("Choose websites from the list.")
        if not set(chosen) <= preview["outdated"]:   # the list as the user saw it
            raise _Refused("Choose websites from the list.")
        now = {s.url for s in review.outdated()}
        chosen = [u for u in chosen if u in now]     # one refreshed meanwhile is reused
        return self._begin(plan, preview["file_name"], review, chosen)

    @_safe
    def start(self, path: str) -> dict:
        """A preview and a start that reuses every older result."""
        file, plan = self._read_checked(path)
        review = planning.classify(plan, planning.reuse_days())
        return self._begin(plan, file.name, review, [])

    @_safe
    def stop(self) -> dict:
        self._run.stop()
        return {"state": self._run.snapshot()["state"]}

    @_safe
    def resume(self, run_id: int) -> dict:
        run_id = int(run_id)
        with self._lock:
            row = db.get_run(run_id)
            if row is None:
                raise _Refused("That run no longer exists.")
            if row["state"] not in ("stopped", "failed"):
                raise _Refused("Only a stopped or failed run can be resumed.")
            if not runstate.has_list(run_id):
                raise _Refused("This run stopped before its list was read. Start it again with the file.")
            self._ready_to_run()
            self._continue(run_id, "resume")
        return {"run_id": run_id}

    def _continue(self, run_id: int, action: str, urls=None) -> None:
        """Start another pass over a run's list; the caller holds the lock and has checked readiness."""
        try:
            self._run.continue_run(run_id, action, urls)
        except ValueError as exc:
            raise _Refused(self._pass_refusal(str(exc))) from None
        self._watch()

    @staticmethod
    def _pass_refusal(text: str) -> str:
        """The runner's refusal as a sentence for the page."""
        text = text[:1].upper() + text[1:]
        return text if text.endswith(".") else text + "."

    def _urls_arg(self, urls) -> list[str] | None:
        if urls is None:
            return None
        if not isinstance(urls, (list, tuple)) or not all(isinstance(u, str) for u in urls):
            raise _Refused("Choose websites from the list.")
        return list(urls)

    def _start_pass(self, run_id, action: str, urls) -> dict:
        run_id = int(run_id)
        urls = self._urls_arg(urls)
        with self._lock:
            row = db.get_run(run_id)
            if row is None:
                raise _Refused("That run no longer exists.")
            if self._is_active(run_id) or row["state"] in ("running", "stopping"):
                raise _Refused("This run is still going.")
            if not runstate.has_list(run_id):
                raise _Refused("This run stopped before its list was read. Start it again with the file.")
            self._ready_to_run()
            self._continue(run_id, action, urls)
        return {"run_id": run_id}

    def _is_active(self, run_id: int) -> bool:
        state = self._run.snapshot()
        return state["run_id"] == run_id and state["state"] in ("running", "stopping")

    @_safe
    def retry(self, run_id: int, urls: list | None = None) -> dict:
        """Try the run's failed websites again (or those of `urls` among them)."""
        return self._start_pass(run_id, "retry", urls)

    @_safe
    def refresh(self, run_id: int, urls: list | None = None) -> dict:
        """Fetch the run's websites again (or those of `urls`), to get a newer result."""
        return self._start_pass(run_id, "refresh", urls)

    @_safe
    def list_runs(self) -> dict:
        runs = []
        for row in db.list_runs():
            run = {k: row[k] for k in ("id", "name", "file_name", "state", "started_at", "ended_at", "sites",
                                       "input_tokens", "output_tokens", "cost")}
            run["counts"] = json.loads(row["counts"]) if row["counts"] else {}
            run["problem"] = self._run_problem(row["id"], row["error"])
            have = runstate.counts(row["id"])
            listed = have["total"] > 0
            active = self._is_active(row["id"]) or row["state"] in ("running", "stopping")
            csv_missing = not row["csv_path"] or not Path(row["csv_path"]).is_file()
            run["counts_detail"] = have
            # A stopped run can always be resumed (it has pending sites, or at least a final export to write).
            run["can_resume"] = listed and (row["state"] == "stopped" or (
                row["state"] == "failed" and (have["pending"] + have["refreshing"] > 0 or csv_missing)))
            run["can_retry"] = (listed and not active and row["state"] in ("finished", "stopped", "failed")
                                and have["retryable"] > 0)
            run["can_refresh"] = (listed and not active and row["state"] in ("finished", "stopped", "failed")
                                  and have["done"] + have["refresh_failed"] > 0)
            run["history_note"] = row["history_note"]
            run["has_results"] = bool(row["csv_path"]) and Path(row["csv_path"]).is_file()
            runs.append(run)
        return {"runs": runs}

    @staticmethod
    def _award_dict(award, done: dict, last: dict | None, tried: dict | None = None, complete: dict | None = None) -> dict:
        tried, complete = tried or {}, complete or {}
        editions = []
        for e in award.editions:
            finished = done.get(e.key)
            attempt = tried.get(e.key)
            editions.append({
                "key": e.key, "label": e.label,
                "collected_at": done.get(e.key, {}).get("collected_at"), "sites": done.get(e.key, {}).get("sites"),
                "complete": {"date": finished["collected_at"], "sites": finished["sites"]} if finished else None,
                "attempt": attempt,
                # a partial, failed or stopped try newer than the complete collection can be tried again
                "retry": bool(attempt and attempt["state"] in ("partial", "failed", "stopped")
                              and attempt["id"] > complete.get(e.key, 0))})
        latest = max((e for e in editions if e["collected_at"]), key=lambda e: e["collected_at"], default=None)
        return {
            "id": award.id, "name": award.name, "site": award.site, "origin": award.origin,
            "built_in_changed": award.built_in_changed, "verified": award.verified,
            "needs_start_pages": award.needs_start_pages, "editions": editions,
            "input": award.recipe.seeds.input,
            "last_collected": latest["collected_at"] if latest else None,
            "last_yield": latest["sites"] if latest else None,
            "last_collection": last,   # {date, sites, ids}: what Review again previews
            "discovered_from": None, "discovery_cost": None,   # for an award made in the window
        }

    @_safe
    def list_awards(self) -> dict:
        """The Award Library: every award with its editions and what was last collected. Reads only."""
        found = awards.library()
        collected = awards.history([a.id for a in found.awards])
        tried = awards.attempts([a.id for a in found.awards])
        complete = awards.complete_ids([a.id for a in found.awards])
        newest: dict[str, dict] = {}
        for group in collect.past_collections(None, limit=100):
            if group["sample"]:
                continue
            for award_id, mine in group["by_award"].items():
                newest.setdefault(award_id, {"date": group["date"], "sites": mine["sites"], "ids": mine["ids"]})
        meta = discovering.award_meta([a.id for a in found.awards])
        listed = [self._award_dict(a, collected.get(a.id, {}), newest.get(a.id), tried.get(a.id), complete.get(a.id))
                  for a in found.awards]
        for item in listed:
            item.update(meta.get(item["id"], {}))
        return {"awards": listed, "problems": [dict(p) for p in found.problems]}

    # ── Collecting ────────────────────────────────────────────────────────────

    def _award(self, award_id) -> awards.Award:
        found = next((a for a in awards.library().awards if a.id == str(award_id)), None)
        if found is None:
            raise _Refused("That award is no longer in the library.")
        return found

    @_safe
    def collect(self, award_id: str, editions: list, sample: bool = False) -> dict:
        """Collect the chosen editions of an award (or, with `sample`, the first one a few pages deep).
        Free: no Claude call and no key. Needs the app's browser for a recipe that uses one."""
        award = self._award(award_id)
        with self._lock:
            with self._setup_lock:
                setup = dict(self._setup)
            if award.recipe.fetcher == "browser" and setup["browser"] != "ready":
                problem = setup["problem"]
                raise _Refused(problem["message"] if problem else "The app is still getting ready. Try again shortly.")
            if self._run.busy:
                raise _Refused(RUN_BUSY_COLLECT)
            if self._discoverer.busy:
                raise _Refused(DISCOVERING)
            if not isinstance(editions, (list, tuple)) or not all(isinstance(k, str) for k in editions):
                raise _Refused("Choose editions from the list.")
            try:
                self._collector.start(award, list(editions), sample=bool(sample))
            except collect.CollectError as exc:
                raise _Refused(str(exc)) from None
            threading.Thread(target=self._keep_awake_for_collection, name="keep-awake", daemon=True).start()
        return {"started": True}

    @_safe
    def collect_many(self, requests) -> dict:
        """Collect several awards one after the other. `requests` is [{award_id, mode, editions}], `mode` being
        "all", "custom" (with `editions`) or "new" (every edition with no complete collection). Everything is
        checked before anything starts. Free: no Claude call and no key."""
        if not isinstance(requests, (list, tuple)) or not requests:
            raise _Refused("Choose at least one award.")
        library = {a.id: a for a in awards.library().awards}
        wanted = [r.get("award_id") if isinstance(r, dict) else None for r in requests]
        if any(w not in library for w in wanted):
            raise _Refused("One of the awards is no longer in the library.")
        done = awards.history(wanted)
        resolved = []
        for r in requests:
            award = library[r["award_id"]]
            editions = r.get("editions")
            if editions is not None and (not isinstance(editions, (list, tuple)) or not all(isinstance(k, str) for k in editions)):
                raise _Refused("Choose editions from the list.")
            try:
                keys = awards.select_editions(award, r.get("mode"), editions, done)
            except awards.AwardError as exc:
                raise _Refused(str(exc)) from None
            if not keys:
                raise _Refused(awards.all_collected_message(award))
            resolved.append((award, keys))
        with self._lock:
            with self._setup_lock:
                setup = dict(self._setup)
            if any(a.recipe.fetcher == "browser" for a, _ in resolved) and setup["browser"] != "ready":
                problem = setup["problem"]
                raise _Refused(problem["message"] if problem else "The app is still getting ready. Try again shortly.")
            if self._run.busy:
                raise _Refused(RUN_BUSY_COLLECT)
            if self._discoverer.busy:
                raise _Refused(DISCOVERING)
            try:
                self._collector.start_many(resolved)
            except collect.CollectError as exc:
                raise _Refused(str(exc)) from None
            threading.Thread(target=self._keep_awake_for_collection, name="keep-awake", daemon=True).start()
        return {"started": True, "awards": [{"award_id": a.id, "editions": keys} for a, keys in resolved]}

    @_safe
    def review_editions(self, choices) -> dict:
        """The one review for the ticked editions of one or several awards. `choices` is [{award_id, editions}].
        Each edition is reviewed from its newest complete collection plus any later partial ones
        (awards.review_ids); one with nothing to review is refused by name."""
        if not isinstance(choices, (list, tuple)) or not choices:
            raise _Refused("Choose at least one edition to review.")
        library = {a.id: a for a in awards.library().awards}
        ids: list[int] = []
        for choice in choices:
            award = library.get(choice.get("award_id")) if isinstance(choice, dict) else None
            keys = choice.get("editions") if isinstance(choice, dict) else None
            if award is None or not isinstance(keys, (list, tuple)) or not keys or not all(isinstance(k, str) for k in keys):
                raise _Refused("Choose editions from the list.")
            labels = {e.key: e.label for e in award.editions}
            for key in keys:
                if key not in labels:
                    raise _Refused(f"{award.name} has no edition {key!r}.")
                found = awards.review_ids(award.id, key)
                if not found:
                    raise _Refused(f"{award.name} {labels[key]} hasn't been collected yet.")
                ids.extend(found)
        return self.preview_collection(ids)

    def _keep_awake_for_collection(self) -> None:
        with self._awake():
            self._collector.join()

    @_safe
    def stop_collection(self) -> dict:
        self._collector.stop()
        return {"state": self._collector.snapshot()["state"]}

    @_safe
    def get_collection(self) -> dict:
        state = self._collector.snapshot()
        state["busy"] = self._collector.busy
        return state

    @_safe
    def add_start_pages(self, award_id: str, text: str) -> dict:
        """Save typed start pages for an input award as a local copy; returns the award as listed."""
        award = self._award(award_id)
        try:
            saved = collect.add_start_pages(award, text)
        except (collect.CollectError, awards.AwardError) as exc:
            raise _Refused(str(exc)) from None
        except OSError:
            logger.exception("Could not save the start pages of %s", award_id)
            raise _Refused("The start pages could not be saved. The details are in the log file.") from None
        again = self._award(saved.id)
        return {"award": self._award_dict(again, awards.history([again.id]).get(again.id, {}), None)}

    # ── Adding an award ───────────────────────────────────────────────────────

    @_safe
    def get_discovery_options(self) -> dict:
        """What the Add panel needs: whether Claude can be allowed, and what a question costs."""
        _load_env_file()
        return {"key_set": bool(self.get_key().get("set")), "questions": config.DISCOVER_QUESTIONS,
                "per_question": discovering.question_cost()}

    @_safe
    def start_discovery(self, name: str, url: str, use_claude: bool = False) -> dict:
        """Work out how to read the winners page at `url`. Needs the app's browser to be ready, and a key
        only when Claude is allowed to help. Saves nothing: Approve does."""
        from .scrapers import discover_llm
        with self._lock:
            with self._setup_lock:
                setup = dict(self._setup)
            if setup["browser"] != "ready":
                problem = setup["problem"]
                raise _Refused(problem["message"] if problem else "The app is still getting ready. Try again shortly.")
            if self._run.busy:
                raise _Refused(RUN_BUSY_ADD)
            if self._collector.busy:
                raise _Refused(COLLECTING)
            if use_claude:
                _load_env_file()
                if not keychain.apply_key():
                    raise _Refused(MISSING_KEY)
            try:
                award_id = self._discoverer.start(url, name, bool(use_claude), claude_factory=discover_llm.make_asker)
            except discovering.DiscoverError as exc:
                raise _Refused(str(exc)) from None
            threading.Thread(target=self._keep_awake_for_discovery, name="keep-awake", daemon=True).start()
        return {"started": True, "award_id": award_id}

    def _keep_awake_for_discovery(self) -> None:
        with self._awake():
            self._discoverer.join()

    @_safe
    def get_discovery(self) -> dict:
        state = self._discoverer.snapshot()
        state["busy"] = self._discoverer.busy
        return state

    @_safe
    def answer_discovery(self, question_id: str, answer) -> dict:
        try:
            self._discoverer.answer(question_id, answer)
        except discovering.DiscoverError as exc:
            raise _Refused(str(exc)) from None
        return {}

    @_safe
    def correct_discovery(self, token: str, labels) -> dict:
        """Check the user's corrections of a discovered sample: every answer (changed or not) is a label.
        Starts a job like a discovery (needs the browser and an idle app); asks nothing of Claude."""
        with self._lock:
            with self._setup_lock:
                setup = dict(self._setup)
            if setup["browser"] != "ready":
                problem = setup["problem"]
                raise _Refused(problem["message"] if problem else "The app is still getting ready. Try again shortly.")
            if self._run.busy:
                raise _Refused(RUN_BUSY_ADD)
            if self._collector.busy:
                raise _Refused(COLLECTING)
            try:
                self._discoverer.check(str(token), labels)
            except discovering.DiscoverError as exc:
                raise _Refused(str(exc)) from None
            threading.Thread(target=self._keep_awake_for_discovery, name="keep-awake", daemon=True).start()
        return {"started": True}

    @_safe
    def stop_discovery(self) -> dict:
        self._discoverer.stop()
        return {"state": self._discoverer.snapshot()["state"]}

    @_safe
    def save_discovered(self, token: str) -> dict:
        """Approve: save the discovered award. Only a result with a working sample can be saved."""
        with self._lock:
            if self._discoverer.busy:
                raise _Refused(DISCOVERING)
            try:
                saved = discovering.save_discovered(self._discoverer.pending, str(token))
            except discovering.DiscoverError as exc:
                raise _Refused(str(exc)) from None
            except OSError:
                logger.exception("Could not save the new award")
                raise _Refused("The award could not be saved. The details are in the log file.") from None
            self._discoverer.reset()
        return {"saved": True, "award_id": saved.id}

    @_safe
    def discard_discovery(self) -> dict:
        """Forget a finished (or stopped, or failed) discovery. Saves nothing."""
        with self._lock:
            if self._discoverer.busy:
                raise _Refused(DISCOVERING)
            self._discoverer.reset()
        return {}

    # ── Sharing an award by file ──────────────────────────────────────────────

    @_safe
    def export_award(self, award_id: str, dest_path: str | None = None) -> dict:
        """Save one award's definition (name, site, editions, recipe: nothing local) as an `.award.json` file.
        One file, through a temp file of its own beside it, mode 0644; never into the app's own folders."""
        award = self._award(award_id)
        try:
            text = sharing.export_text(award)
        except awards.AwardError as exc:
            raise _Refused(str(exc)) from None
        chosen = dest_path or _first(self._pick_save(f"{award.id}.award.json"))
        if not chosen:
            return {"cancelled": True}
        dest = Path(chosen)
        if not dest.name.lower().endswith(".json"):
            dest = dest.with_name(dest.name + ".award.json")
        own = {(OUTPUTS_DIR / "runs").resolve(), awards.local_dir().resolve(), db.DB_PATH.parent.resolve()}
        if dest.parent.resolve() in own:
            raise _Refused("Choose a folder outside the app's own data.")
        self._write_text(dest, text)
        return {"saved": str(dest)}

    @staticmethod
    def _write_text(dest: Path, text: str) -> None:
        import tempfile
        temp = None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".award-", suffix=".tmp")
            temp = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.chmod(temp, 0o644)  # mkstemp makes it private
            os.replace(temp, dest)
        except OSError:
            logger.exception("Could not save the award file to %s", dest)
            raise _Refused("The file could not be saved there. Choose another folder.") from None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    @_safe
    def preview_import(self, path: str | None = None) -> dict:
        """Read an award file and say what importing it would do. Writes nothing; keeps the award in memory
        (one at a time) for confirm_import."""
        chosen = path or _first(self._pick_award())
        if not chosen:
            return {"cancelled": True}
        file = Path(str(chosen))
        try:
            award = sharing.read_award_file(file)
        except awards.AwardError as exc:
            raise _Refused(str(exc)) from None
        found = sharing.compare(award)
        token = uuid.uuid4().hex
        with self._lock:
            self._import_preview = {"token": token, "award": award, "case": found["case"],
                                    "signature": sharing._signature(award.id)}
        return {"token": token, "file_name": file.name, "award": sharing.describe(award, found), "case": found["case"],
                "message": found["message"], "choices": found["choices"], "comparison": found.get("comparison")}

    @_safe
    def cancel_import(self) -> dict:
        with self._lock:
            self._import_preview = None
        return {}

    @_safe
    def confirm_import(self, token: str, choice: str) -> dict:
        """Save the previewed award as the user chose ("save", "replace", "keep_both" or "cancel"). The token is
        used once; the library must still be as the preview saw it. Only `awards.local_dir()` is written."""
        with self._lock:
            preview = self._import_preview
            if preview is None or token != preview["token"]:
                raise _Refused("Choose the file again.")      # a wrong token never throws the current preview away
            wrong = sharing.choice_error(preview["case"], str(choice))
            if wrong:
                raise _Refused(wrong)                          # nor does a choice that doesn't fit: choose again
            self._import_preview = None
        if choice == "cancel":
            return {"cancelled": True}
        try:
            saved = sharing.apply(preview["award"], preview["case"], str(choice), preview["signature"])
        except awards.AwardError as exc:
            raise _Refused(str(exc)) from None
        except OSError:
            logger.exception("Could not save the imported award")
            raise _Refused("The award could not be saved. The details are in the log file.") from None
        origin = next((a.origin for a in awards.library().awards if a.id == saved.id), awards.ORIGIN_YOURS)
        return {"saved": {"id": saved.id, "name": saved.name, "origin": origin}}

    @_safe
    def list_collections(self, award_id: str | None = None) -> dict:
        """The newest 20 collections (of one award, or all), each with its editions."""
        return {"collections": collect.past_collections(str(award_id) if award_id else None, 20)}

    @_safe
    def rename_run(self, run_id: int, name: str) -> dict:
        """An empty name goes back to the list's file name."""
        run_id = int(run_id)
        name = " ".join(str(name or "").split())
        if len(name) > _NAME_LENGTH:
            raise _Refused(f"Use a name of {_NAME_LENGTH} characters or fewer.")
        if db.get_run(run_id) is None:
            raise _Refused("That run no longer exists.")
        db.update_run(run_id, name=name or None)
        return {"name": name or None}

    # ── Results ───────────────────────────────────────────────────────────────

    def _csv_of(self, run_id: int) -> Path:
        state = self._run.snapshot()
        if state["run_id"] == run_id and state["state"] in ("running", "stopping"):
            raise _Refused("This run is still going. Its results are ready when it ends.")
        row = db.get_run(run_id)
        if row is None:
            raise _Refused("That run no longer exists.")
        if not row["csv_path"] or not Path(row["csv_path"]).is_file():
            raise _Refused("This run has no results file.")
        return Path(row["csv_path"])

    def _idle_run(self, run_id: int):
        """The run's row, refused while it is going or if there is none."""
        state = self._run.snapshot()
        if state["run_id"] == run_id and state["state"] in ("running", "stopping"):
            raise _Refused("This run is still going. Its results are ready when it ends.")
        row = db.get_run(run_id)
        if row is None:
            raise _Refused("That run no longer exists.")
        return row

    @_safe
    def results(self, run_id: int, status: str | None = None) -> dict:
        run_id = int(run_id)
        self._idle_run(run_id)
        if runstate.has_list(run_id):
            return self._results_from_list(run_id, status)
        with self._csv_of(run_id).open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        counts = dict(Counter(r["status"] for r in rows))
        total = len(rows)
        if status:
            rows = [r for r in rows if r["status"] == status]
        list_error = None
        try:
            entries = load_do_not_email()
        except ValueError as exc:
            entries, list_error = None, f"Listed addresses are not marked. {exc}"
        if entries:
            _mark_listed(rows, entries, run_id)
        self._add_site_facts(rows, run_id, entries or set())
        return {"run_id": run_id, "rows": rows, "counts": counts, "total": total, "list_error": list_error}

    def _results_from_list(self, run_id: int, status: str | None) -> dict:
        """A run with a stored list: the rows are the evaluation's, so a site's status here
        is the status the saved report gives it."""
        list_error = None
        try:
            entries = load_do_not_email() or set()
        except ValueError as exc:
            entries, list_error = set(), f"Listed addresses are not marked. {exc}"
        evaluation = eligibility.load(run_id, entries=entries)
        rows = []
        for site in evaluation.websites:
            columns = {c: [a for a in (site[c] or "").split("; ") if a] for c in _EMAIL_COLUMNS}
            marked: dict[str, list[str]] = {}
            for entry in site["addresses"]:  # listed addresses are shown, marked, on screen only
                if entry["state"] == "listed":
                    columns[entry["column"]].append(entry["address"])
                    marked.setdefault(entry["column"], []).append(entry["address"])
            row = {"url": site["url"], "status": site["status"],
                   **{c: "; ".join(v) for c, v in columns.items()},
                   "contact_links": site["links"], "note": site["note"],
                   "source_award": site["source_award"], "source_url": site["source_url"]}
            for name in ("url", "contact_links", "note", "source_award", "source_url"):
                row[name] = scrub(row[name], entries)
            row.update(do_not_email=marked, checked_on=site["checked_on"],
                       refresh_error=site["refresh_error"], refreshing=site["refreshing"])
            rows.append(row)
        total = len(rows)
        if status:
            rows = [r for r in rows if r["status"] == status]
        return {"run_id": run_id, "rows": rows, "counts": evaluation.counts["websites"], "total": total,
                "list_error": list_error, "recipient_counts": evaluation.counts["recipients"]}

    @_safe
    def review(self, run_id: int) -> dict:
        """What the review views show: every site with its addresses, every recipient who can be
        emailed, the counts, and when the mail domains were last checked."""
        run_id = int(run_id)
        self._idle_run(run_id)
        if not runstate.has_list(run_id):
            raise _Refused("This run has no list of websites to review.")
        try:
            entries = load_do_not_email() or set()
        except ValueError as exc:
            # Without the list the statuses could be wrong (a listed address would look fine).
            return {"websites": [], "recipients": [], "counts": {}, "checked_domains_at": None,
                    "list_error": f"Nothing can be reviewed. {exc}"}
        evaluation = eligibility.load(run_id, entries=entries)
        domains = {a.rpartition("@")[2].lower() for p in evaluation.recipients for a in [p["address"]]}
        return {"websites": evaluation.websites, "recipients": evaluation.recipients,
                "counts": evaluation.counts, "list_error": None,
                "checked_domains_at": mail.checked_at(domains)}

    @staticmethod
    def _addresses_arg(addresses) -> list[str]:
        if not isinstance(addresses, (list, tuple)):
            raise _Refused("No addresses were given.")
        return sorted({a.strip().lower() for a in addresses if isinstance(a, str) and "@" in a})

    def _change_exclusions(self, run_id, addresses, add: bool) -> dict:
        run_id = int(run_id)
        self._idle_run(run_id)
        chosen = self._addresses_arg(addresses)
        with db.get_conn() as conn:
            if add:
                conn.executemany("INSERT OR IGNORE INTO run_exclusions (run_id, address) VALUES (?, ?)",
                                 [(run_id, a) for a in chosen])
            else:
                conn.executemany("DELETE FROM run_exclusions WHERE run_id = ? AND address = ?",
                                 [(run_id, a) for a in chosen])
        reply: dict = {"run_id": run_id, "changed": len(chosen), "counts": None, "list_error": None}
        if runstate.has_list(run_id):
            try:
                reply["counts"] = eligibility.load(run_id).counts
            except ValueError as exc:  # saved, but the numbers can't be shown
                reply["list_error"] = f"Nothing can be reviewed. {exc}"
        return reply

    @_safe
    def exclude(self, run_id: int, addresses: list) -> dict:
        """Leave these addresses out of this run's mailing list by default. Lasts."""
        return self._change_exclusions(run_id, addresses, True)

    @_safe
    def include(self, run_id: int, addresses: list) -> dict:
        """Undo exclude."""
        return self._change_exclusions(run_id, addresses, False)

    @staticmethod
    def _add_site_facts(rows: list[dict], run_id: int, entries: set[str]) -> None:
        """checked_on, refresh_error and refreshing for each row, from the run's own
        sites; rows are matched as _mark_listed does, by the scrubbed URL."""
        dates = runstate.snapshot_dates(run_id)
        info = runstate.refresh_info(run_id)
        by_url = {scrub(u, entries): u for u in dates}
        for row in rows:
            url = by_url.get(scrub(row["url"], entries))
            facts = info.get(url, {})
            row["checked_on"] = dates.get(url)
            row["refresh_error"] = facts.get("refresh_error")
            row["refreshing"] = bool(facts.get("refreshing"))

    # ── Exports ───────────────────────────────────────────────────────────────
    # Each export writes one file and nothing else. Only export_mailing_list adds history.

    @staticmethod
    def _file_name(row, run_id: int) -> str:
        name = row["name"] or (Path(row["file_name"]).stem if row["file_name"] else "") or f"run-{run_id}"
        return _NAME_BAD.sub("-", name)[:80] or f"run-{run_id}"

    def _export_target(self, run_id: int, row, dest_path, suggested: str) -> Path | None:
        """Where to write: the chosen path (a .csv), or None if the dialog was cancelled."""
        chosen = dest_path or _first(self._pick_save(suggested))
        if not chosen:
            return None
        dest = Path(chosen)
        if dest.suffix.lower() != ".csv":
            dest = dest.with_name(dest.name + ".csv")
        own = {(Path(row["csv_path"]).parent if row["csv_path"] else OUTPUTS_DIR / "runs").resolve()}
        if dest.parent.resolve() in own:
            raise _Refused("Choose a folder outside the app's own data.")
        return dest

    def _export_run(self, run_id: int):
        run_id = int(run_id)
        row = self._idle_run(run_id)
        if not runstate.has_list(run_id):
            raise _Refused("This run has no list of websites to export.")
        return run_id, row

    @staticmethod
    def _entries_for_export() -> set[str]:
        try:
            return load_do_not_email() or set()
        except ValueError as exc:
            raise _Refused(f"Nothing was exported. {exc}") from None

    @staticmethod
    def _summary(evaluation, wanted) -> dict:
        chosen = eligibility.chosen(evaluation, wanted)
        keys = {p["address"].lower() for p in chosen}
        left = {"excluded": 0, "exported_before": 0, "unticked": 0}
        for p in evaluation.recipients:
            if p["address"].lower() in keys:
                continue
            left["excluded" if p["excluded"] else "exported_before" if p["previously_exported"] else "unticked"] += 1
        return {"total": len(chosen), "authors": sum(p["type"] == "author" for p in chosen),
                "reps": sum(p["type"] == "rep" for p in chosen),
                "publisher_possible": sum(bool(p["publisher_possible"]) for p in chosen),
                "not_included": left, "blocked": dict(evaluation.counts["blocked"])}

    def _remember_preview(self, run_id: int, wanted: list[str], summary: dict, evaluation) -> dict:
        token = uuid.uuid4().hex
        addresses = sorted(p["address"].lower() for p in eligibility.chosen(evaluation, wanted))
        with self._lock:
            self._export_preview = {"token": token, "run_id": run_id, "wanted": wanted,
                                    "summary": summary, "addresses": addresses}
        return {"token": token, **summary}

    @_safe
    def export_preview(self, run_id: int, selection: list) -> dict:
        """What export_mailing_list would write for this selection, from the cached domain checks.
        Writes nothing. Keeps one preview; a new one replaces it."""
        run_id, _ = self._export_run(run_id)
        if not isinstance(selection, (list, tuple)):
            raise _Refused("The selection must be a list of addresses.")
        wanted = sorted({str(a).strip() for a in selection if isinstance(a, str) and a.strip()})
        evaluation = eligibility.load(run_id, entries=self._entries_for_export())
        return self._remember_preview(run_id, wanted, self._summary(evaluation, wanted), evaluation)

    @_safe
    def export_mailing_list(self, token: str, dest_path: str | None = None) -> dict:
        """Write the previewed mailing list, if nothing changed since the preview: the do-not-email
        list is read again and the domains of the addresses to write are checked again. If
        anything differs, nothing is written and the new preview comes back."""
        with self._lock:
            preview = self._export_preview
            if preview is None or token != preview["token"]:
                raise _Refused("Preview the mailing list again.")
            self._export_preview = None  # a token is used once
        run_id, row = self._export_run(preview["run_id"])
        entries = self._entries_for_export()
        wanted = preview["wanted"]
        first = eligibility.load(run_id, entries=entries)
        domains = {a.rpartition("@")[2].lower() for a in (p["address"] for p in eligibility.chosen(first, wanted))}
        final = eligibility.load(run_id, recheck_domains=domains, entries=entries)
        summary = self._summary(final, wanted)
        addresses = sorted(p["address"].lower() for p in eligibility.chosen(final, wanted))
        if summary != preview["summary"] or addresses != preview["addresses"]:
            return {"changed": True, "preview": self._remember_preview(run_id, wanted, summary, final)}
        dest = self._export_target(run_id, row, dest_path, f"mailing-list-{self._file_name(row, run_id)}.csv")
        if dest is None:
            return {"saved": False}
        from .export import _MAIL_COLUMNS
        mail_rows = eligibility.mailing_rows(final, wanted)
        cells = [[scrub(c, entries) for c in r] for r in mail_rows]
        recipients = [(r[0], r[1], r[3]) for r in mail_rows]
        recorded = self._write_recorded(run_id, dest, _MAIL_COLUMNS, cells, recipients)
        reply = {"saved": True, "path": str(dest), "written": len(cells)}
        if not recorded:  # the file is in place; the app records the export when it next starts
            reply["history_pending"] = True
        return reply

    @_safe
    def export_report(self, run_id: int, dest_path: str | None = None) -> dict:
        """Write the website report, every site, and nothing else. Records nothing."""
        run_id, row = self._export_run(run_id)
        entries = self._entries_for_export()
        dest = self._export_target(run_id, row, dest_path, f"websites-{self._file_name(row, run_id)}.csv")
        if dest is None:
            return {"saved": False}
        from .export import _COLUMNS
        final = eligibility.load(run_id, entries=entries)
        cells = [[scrub(c, entries) for c in r] for r in eligibility.report_rows(final)]
        self._write_recorded(run_id, dest, _COLUMNS, cells, None)
        return {"saved": True, "path": str(dest), "written": len(cells)}

    @_safe
    def export_website_urls(self, token: str, dest_path: str | None = None) -> dict:
        """Write the previewed list as an ingest CSV (author_website_url, source_url, source_award):
        one row per site and page it came from. Not a mailing list: it records nothing, writes one
        file and leaves the preview in place."""
        with self._lock:
            preview = self._preview
        if preview is None or token != preview["token"]:
            raise _Refused("Choose the list again.")
        plan = preview["plan"]
        entries = self._entries_for_export()
        stem = _NAME_BAD.sub("-", Path(preview["file_name"]).stem if preview["path"] else preview["file_name"])[:80]
        chosen = dest_path or _first(self._pick_save(f"websites-{stem or 'list'}.csv"))
        if not chosen:
            return {"saved": False}
        dest = Path(chosen)
        if dest.suffix.lower() != ".csv":
            dest = dest.with_name(dest.name + ".csv")
        if dest.parent.resolve() == (OUTPUTS_DIR / "runs").resolve():
            raise _Refused("Choose a folder outside the app's own data.")
        cells = []
        for planned in plan.sites:
            pairs = [(src, award) for src, award in planned.sources if src] or [("", "")]
            for src, award in pairs:
                cells.append([scrub(c, entries) for c in (planned.url, src, award)])
        self._write_recorded(0, dest, ["author_website_url", "source_url", "source_award"], cells, None)
        return {"saved": True, "path": str(dest), "written": len(cells)}

    @staticmethod
    def _write_recorded(run_id, dest: Path, header, cells, recipients) -> bool:
        """One file through a temp file of its own beside it, then os.replace. With `recipients`
        the export is recorded: begin before the replace, finish after it. Returns False if the
        file is in place but the record could not be finished (recover_exports puts it right)."""
        import tempfile
        event, replaced, temp = None, False, None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".export-", suffix=".tmp")
            temp = Path(name)
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(header)
                writer.writerows(cells)
            if recipients is not None:
                try:
                    event = history.begin_export(run_id, dest, recipients)
                except Exception:
                    logger.exception("Could not record the export of run %s", run_id)
                    raise _Refused("Nothing was saved: the app could not record which addresses were exported. "
                                   "The details are in the log file.") from None
            os.chmod(temp, 0o644)  # mkstemp makes it private; every other file the app writes is not
            os.replace(temp, dest)
            replaced = True
            if event is None:
                return True
            try:
                history.finish_export(event)
            except Exception:
                logger.exception("Export %s is saved but could not be recorded yet", event)
                return False
            return True
        except OSError:
            logger.exception("Could not save the export to %s", dest)
            raise _Refused("The file could not be saved there. Close it if it is open, "
                           "or choose another folder.") from None
        finally:
            if event is not None and not replaced:
                history.drop_export(event)
            if temp is not None:
                temp.unlink(missing_ok=True)

    # ── Do-not-email list ─────────────────────────────────────────────────────
    # Allowed during a run: the file is replaced whole, and export reads it at the end.

    @_safe
    def get_do_not_email(self) -> dict:
        try:
            entries = load_do_not_email() or set()
        except ValueError as exc:
            raise _Refused(f"The list can't be used, and no run can export until it is fixed. {exc}") from None
        ordered = sorted(entries, key=lambda e: (not e.startswith("@"), e))  # domains first
        return {"count": len(ordered), "entries": ordered}

    @_safe
    def remove_do_not_email(self, chosen: list) -> dict:
        try:
            gone = suppress.remove_do_not_email({str(e) for e in chosen or []})
            total = len(load_do_not_email() or set())
        except ValueError as exc:
            raise _Refused(f"Nothing was removed. {exc}") from None
        except Exception as exc:  # not through _safe's log: the text could hold an address
            logger.error("Removing from the do-not-email list failed: %s", type(exc).__name__)
            raise _Refused(GENERIC) from None
        return {"removed": len(gone), "count": total}

    def _add_to_list(self, read) -> dict:
        try:
            new = suppress.add_do_not_email(read())
            total = len(load_do_not_email() or set())
        except ValueError as exc:
            message = str(exc)
            if not message.startswith(("Nothing was added.", "Type ")):
                message = f"Nothing was added. {message}"
            raise _Refused(message) from None
        except Exception as exc:  # not through _safe's log: the text could hold an address
            logger.error("Adding to the do-not-email list failed: %s", type(exc).__name__)
            raise _Refused(GENERIC) from None
        return {"added": len(new), "domains": sum(e.startswith("@") for e in new), "count": total}

    @_safe
    def add_do_not_email(self, text: str) -> dict:
        return self._add_to_list(lambda: suppress.typed_entries(str(text or "")))

    @_safe
    def block_addresses(self, addresses: list) -> dict:
        """Put exact addresses on the do-not-email list. Writes nothing if the list can't be read."""
        if not isinstance(addresses, (list, tuple)):
            raise _Refused("No addresses were given.")
        chosen = [a for a in addresses if isinstance(a, str) and a.strip()]
        refusal = _Refused("Nothing was added. Give email addresses.")
        # each element is exactly one plain address: no spaces, no @domain
        if not chosen or any(a != a.strip() or not _ADDRESS.fullmatch(a) for a in chosen):
            raise refusal

        def read():
            entries = suppress.typed_entries(" ".join(chosen))
            if len(entries) != len({a.lower() for a in chosen}) or any(e.startswith("@") for e in entries):
                raise ValueError("Nothing was added. Give email addresses.")
            return entries
        return self._add_to_list(read)

    @_safe
    def block_domain(self, domain: str) -> dict:
        """Put @domain on the do-not-email list. Refuses a shared mail service."""
        name = str(domain or "").strip().lower().lstrip("@")
        if not _DOMAIN.fullmatch(name):
            raise _Refused("Nothing was added. Give a domain such as example.com.")
        if name in FREE_MAIL_DOMAINS:
            raise _Refused(f"{name} is shared by many people. Block single addresses instead.")
        return self._add_to_list(lambda: suppress.typed_entries("@" + name))

    @_safe
    def import_do_not_email(self) -> dict:
        path = _first(self._pick_list())
        if not path:
            return {"cancelled": True}
        return self._add_to_list(lambda: suppress.imported_entries(Path(path)))

    # ── Settings ──────────────────────────────────────────────────────────────

    @_safe
    def get_settings(self) -> dict:
        from .planning import reuse_days
        return {"reuse_days": reuse_days()}

    @_safe
    def save_settings(self, reuse_days) -> dict:
        from .planning import MAX_REUSE_DAYS, MIN_REUSE_DAYS
        text = f"Use a whole number of days from {MIN_REUSE_DAYS} to {MAX_REUSE_DAYS}."
        if isinstance(reuse_days, bool) or not isinstance(reuse_days, (int, str)):
            raise _Refused(text)
        try:
            days = int(str(reuse_days).strip())
        except ValueError:
            raise _Refused(text) from None
        if not MIN_REUSE_DAYS <= days <= MAX_REUSE_DAYS:
            raise _Refused(text)
        db.set_setting("reuse_days", days)
        return {"reuse_days": days}

    @_safe
    def get_key(self) -> dict:
        _load_env_file()
        stored = keychain.get_key()
        key = stored or os.environ.get(keychain.ENV_VAR)
        return {"set": bool(key), "last4": key[-4:] if key else None,
                "source": "keychain" if stored else "environment" if key else None}

    @_safe
    def save_key(self, key: str) -> dict:
        key = str(key or "").strip()
        if len(key) < 20 or any(c.isspace() for c in key):  # short: last 4 would give too much away
            raise _Refused("That does not look like an API key. Paste the whole key.")
        with self._lock:
            if self._run.busy:  # each stage reads the key anew
                raise _Refused(BUSY)
            _load_env_file()
            keychain.save_key(key)
            keychain.apply_key()
        return self.get_key()

    @_safe
    def delete_key(self) -> dict:
        with self._lock:
            if self._run.busy:
                raise _Refused(BUSY)
            _load_env_file()
            keychain.delete_key()
        return self.get_key()
