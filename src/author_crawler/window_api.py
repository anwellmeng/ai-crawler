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

from . import db, eligibility, history, keychain, mail, planning, runstate, suppress
from .app import install_browser
from .awake import keep_awake
from .diagnostics import DETAILS_LENGTH, redact
from .ingest import ListError, read_list
from .config import OUTPUTS_DIR
from .runner import Run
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

# Sentences from runner.py and export.py that are already fit to show.
_EMAIL_COLUMNS = ("author_emails", "rep_emails", "check_emails")
_REMOVED_NOTE = re.compile(r"(\d+) address(?:es)? removed: on your do-not-email list")
_OLD_NOTE = "on your do-not-email list: "  # runs from before the note stopped naming them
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


def _mail_list(path: Path) -> Path:
    """The mailing list export writes beside a CSV."""
    return path.with_name(f"{path.stem}-hypermail.csv")


def _copy_allowed(source: Path, dest: Path, entries: set[str]) -> None:
    """Copy one of a run's CSVs without the addresses on the do-not-email list.
    A run's files keep the list as it was when the run ended."""
    from .export import _remove_listed, _replace_file

    with source.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header = list(reader.fieldnames or [])
        rows = list(reader)
    lines = []
    for row in rows:
        if "email" in header:  # the mailing list: one address a row
            if listed_in(row["email"], entries):
                continue
        else:
            row, listed = _remove_listed(row, entries)
            _unmention(row, listed, entries)
        lines.append([scrub(row[name] or "", entries) for name in header])
    _replace_file(dest, header, lines)


def _unmention(row: dict, listed: list[str], entries: set[str]) -> None:
    """Keep the note and status of a row truthful: a count of what was removed,
    never the addresses, also for the note an older run wrote."""
    from .export import removed_note

    removed = len(listed)
    notes = []
    for note in (row.get("note") or "").split("; "):
        counted = _REMOVED_NOTE.fullmatch(note)
        if counted:
            removed += int(counted[1])
            continue
        if note.startswith(_OLD_NOTE):
            removed += len(note.removeprefix(_OLD_NOTE).split(", "))
            continue
        if note.startswith("exported before: "):  # one note, addresses joined with ", "
            addresses = note.removeprefix("exported before: ").split(", ")
            kept = [a for a in addresses if not listed_in(a, entries)]
            note = f"exported before: {', '.join(kept)}" if kept else ""
        if note:
            notes.append(note)
    if removed:
        notes.append(removed_note(removed))
    row["note"] = "; ".join(notes)
    if listed and row["status"] in ("ok", "form only") \
            and not (row.get("author_emails") or row.get("rep_emails")):
        row["status"] = "check by hand" if row.get("check_emails") else "do not email"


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
                 pick_list=lambda: None, install=install_browser, awake=keep_awake):
        """pick_file(), pick_save(suggested_name) and pick_list() (a do-not-email
        list to import) show the file dialogs and return a path, or None if
        cancelled."""
        self._pick_file = pick_file
        self._pick_save = pick_save
        self._pick_list = pick_list
        self._install = install
        self._awake = awake
        self._run = Run()
        self._lock = threading.Lock()  # start, resume and key changes, one at a time
        self._setup_lock = threading.Lock()
        self._setup = {"browser": "installing", "percent": None, "problem": None}
        self._setup_thread: threading.Thread | None = None
        self._logged: set[tuple] = set()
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
        return self._run.busy

    def _shutdown(self, timeout: float = 60.0) -> bool:
        """Before quitting: stop any run and wait for its CSV. False if it is
        still going after `timeout` seconds (the next start marks it stopped)."""
        self._run.stop()
        self._run.join(timeout)
        return not self._run.busy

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

    @_safe
    def preview_list(self, path: str) -> dict:
        """Read a list and say what a run on it would do. Writes nothing; keeps
        the list in memory (one at a time) for start_reviewed."""
        file, plan = self._read_checked(path)
        review = planning.classify(plan, planning.reuse_days())
        token = uuid.uuid4().hex
        with self._lock:
            self._preview = {"token": token, "path": str(file), "file_name": file.name, "plan": plan,
                             "outdated": {s.url for s in review.outdated()}}
        return {"token": token, "file_name": file.name, "total": len(review.sites), "counts": dict(review.counts),
                "unusable": [{"line": line, "text": text[:_TEXT_LENGTH]} for line, text in review.unusable[:10]],
                "unusable_total": len(review.unusable), "blocked": review.blocked, "repeated": review.repeated,
                "outdated": [{"url": s.url, "age_days": s.age_days} for s in review.outdated()],
                "reuse_days": review.reuse_days}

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

    @_safe
    def save_results(self, run_id: int, dest_path: str | None = None, selection: list | None = None) -> dict:
        """Write the website report and the mailing list. For a run with a stored list both come
        from one evaluation of the database as it is now (and record the export); `selection`
        names the addresses to mail (None: the default selection). A run from before lists were
        kept copies its older files, which can't take a selection."""
        run_id = int(run_id)
        row = self._idle_run(run_id)
        if selection is not None and not isinstance(selection, (list, tuple)):
            raise _Refused("The selection must be a list of addresses.")
        if not runstate.has_list(run_id):
            if selection is not None:
                raise _Refused("This run has no list of websites, so a selection can't be saved.")
            return self._save_files(run_id, dest_path)
        chosen = dest_path or _first(self._pick_save(f"contacts-{run_id}.csv"))
        if not chosen:
            return {"saved": False}
        dest = Path(chosen)
        if dest.suffix.lower() != ".csv":
            dest = dest.with_name(dest.name + ".csv")
        mail_path = _mail_list(dest)
        own = {(Path(row["csv_path"]).parent if row["csv_path"] else OUTPUTS_DIR / "runs").resolve()}
        if dest.parent.resolve() in own:
            raise _Refused("Choose a folder outside the app's own data.")
        try:
            entries = load_do_not_email() or set()  # as it is now
        except ValueError as exc:
            raise _Refused(f"Nothing was saved. {exc}") from None

        preview = eligibility.load(run_id, entries=entries)
        wanted = ([p["address"] for p in eligibility.chosen(preview)] if selection is None
                  else sorted({str(a).strip() for a in selection if isinstance(a, str) and a.strip()}))
        domains = {a.rpartition("@")[2].lower() for p in eligibility.chosen(preview, wanted) for a in [p["address"]]}
        final = eligibility.load(run_id, recheck_domains=domains, entries=entries)  # the files come from this
        mail_rows = eligibility.mailing_rows(final, wanted)
        written = {r[0].lower() for r in mail_rows}
        dropped = {"dead": 0, "listed": 0}
        for name in wanted:
            if name.lower() not in written:
                states = final.states(name)
                for reason in dropped:
                    if reason in states:
                        dropped[reason] += 1
                        break

        def clean(cells):
            return [scrub(c, entries) for c in cells]

        recipients = [(r[0], r[1], r[3]) for r in mail_rows]
        report = [clean(c) for c in eligibility.report_rows(final)]
        mail_cells = [clean(c) for c in mail_rows]
        recorded = self._write_and_record(run_id, dest, mail_path, report, mail_cells, recipients)
        reply = {"saved": True, "csv_path": str(dest), "mail_list_path": str(mail_path),
                 "written": len(mail_rows), "dropped": dropped}
        if not recorded:  # the files are in place; the app records the export when it next starts
            reply["history_pending"] = True
        return reply

    @staticmethod
    def _write_and_record(run_id, dest: Path, mail_path: Path, report, mail_cells, recipients) -> bool:
        """Both files through temp files, then the export is recorded: begin, replace both, finish.
        Nothing is recorded unless both files are in place. Returns False if they are in place but
        the record could not be finished: the event stays pending for recover_exports."""
        from .export import _COLUMNS, _MAIL_COLUMNS

        temps = [dest.with_name(dest.name + ".tmp"), mail_path.with_name(mail_path.name + ".tmp")]
        event, replaced = None, False
        try:
            for path, header, lines in ((temps[0], _COLUMNS, report), (temps[1], _MAIL_COLUMNS, mail_cells)):
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(header)
                    writer.writerows(lines)
            try:
                event = history.begin_export(run_id, mail_path, recipients)
            except Exception:
                logger.exception("Could not record the export of run %s", run_id)
                raise _Refused("Nothing was saved: the app could not record which addresses were exported. "
                               "The details are in the log file.") from None
            # An older list at this path must not survive a failed save.
            mail_path.unlink(missing_ok=True)
            os.replace(temps[0], dest)
            os.replace(temps[1], mail_path)
            replaced = True
            try:
                history.finish_export(event)
            except Exception:
                logger.exception("Export %s is saved but could not be recorded yet", event)
                return False
            return True
        except OSError:
            logger.exception("Could not save results to %s", dest)
            raise _Refused("The files could not be saved there. Close them if they are open, "
                           "or choose another folder.") from None
        finally:
            if event is not None and not replaced:
                history.drop_export(event)
            for path in temps:
                path.unlink(missing_ok=True)

    def _save_files(self, run_id: int, dest_path: str | None) -> dict:
        """A run with no stored list: copy its two files, without listed addresses."""
        source = self._csv_of(run_id)
        if not _mail_list(source).is_file():
            raise _Refused("This run has no mailing list to save.")
        chosen = dest_path or _first(self._pick_save(f"contacts-{run_id}.csv"))
        if not chosen:
            return {"saved": False}
        dest = Path(chosen)
        if dest.suffix.lower() != ".csv":
            dest = dest.with_name(dest.name + ".csv")
        mail_path = _mail_list(dest)
        if dest.parent.resolve() == source.parent.resolve():
            raise _Refused("Choose a folder outside the app's own data.")
        try:
            entries = load_do_not_email() or set()  # as it is now, not as at the run
        except ValueError as exc:
            raise _Refused(f"Nothing was saved. {exc}") from None
        try:
            # First, so a failed save can't leave an older list to be sent.
            mail_path.unlink(missing_ok=True)
            _copy_allowed(source, dest, entries)
            _copy_allowed(_mail_list(source), mail_path, entries)
        except OSError:
            logger.exception("Could not save results to %s", dest)
            raise _Refused("The files could not be saved there. Close them if they are open, "
                           "or choose another folder.") from None
        return {"saved": True, "csv_path": str(dest), "mail_list_path": str(mail_path)}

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
