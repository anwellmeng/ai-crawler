"""A search's mailing list and website report, and what was exported before.

Preview, then confirm: the confirm writes the file, the record and the
fingerprints in one transaction, holding the do-not-email list's lock and the
search's row, and only if nothing has changed since the preview. No reply says
whose search an address came from, or when someone else exported it. Addresses,
file text and the key are never logged.
"""

from __future__ import annotations

import hashlib
import hmac
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from .. import eligibility, mail, suppress
from ..export import _COLUMNS, _MAIL_COLUMNS, _domain
from . import blocks, results, reviews, sheets, upload, workspace
from .common import Conflict, NotFound, iso

NOT_SET_UP = "Exporting isn't set up on this server yet."
RUNNING = "This search is still going. Export when it ends."
CHANGED = "Something changed since the preview. Check the new numbers."
EXPIRED = "This file was deleted after 7 days. Export the mailing list again."
WITHDRAWN = ("An address in this file is now on the do-not-email list, so the file was withdrawn. "
             "Preview the mailing list again.")
_CHUNK = 10_000  # fingerprints in one call; the functions take at most 50,000


class Changed(Exception):
    """A preview no longer says what an export would write; `preview` does."""

    def __init__(self, preview: dict) -> None:
        super().__init__(CHANGED)
        self.preview = preview


class Gone(Exception):
    """The file's text is no longer to be had. The message is for the person."""


def require(key: str | None) -> None:
    """Without the key there is no warning about other people's exports."""
    if not key:
        raise Conflict(NOT_SET_UP)


def _fingerprint(key: str, address: str) -> bytes:
    return hmac.new(key.encode(), address.strip().lower().encode(), hashlib.sha256).digest()


def _chunks(items: list):
    for i in range(0, len(items), _CHUNK):
        yield items[i:i + _CHUNK]


def history(conn, addresses, key: str | None) -> dict[str, dict]:
    """lower-case address -> {"date": "YYYY-MM-DD" or None} for those exported
    before: {date} by this person, {None} only by fingerprint. addresses: of the
    person's own search, never from a request."""
    addresses = sorted(addresses)
    if not addresses:
        return {}
    row = conn.execute("SELECT time_zone FROM app.user_settings").fetchone()
    zone = ZoneInfo(row["time_zone"] if row else "UTC")
    found = {r["address"]: {"date": r["created_at"].astimezone(zone).date().isoformat()} for r in conn.execute(
        "SELECT r.address, max(e.created_at) AS created_at FROM app.export_recipients r "
        "JOIN app.exports e ON e.owner_id = r.owner_id AND e.id = r.export_id "
        "WHERE r.address = ANY(%s) GROUP BY r.address", (addresses,))}
    if key:
        asked = {_fingerprint(key, a): a for a in addresses if a not in found}
        for chunk in _chunks(list(asked)):
            for r in conn.execute("SELECT app.known_digests(%s::bytea[]) AS digest", (chunk,)):
                found[asked[bytes(r["digest"])]] = {"date": None}
    return found


# ── Looking at a search ───────────────────────────────────────────────────────

def _ended(conn, run_id: UUID) -> None:
    job = conn.execute("SELECT state FROM app.jobs WHERE run_id = %s ORDER BY created_at DESC LIMIT 1",
                       (run_id,)).fetchone()
    if results._running({"job": job}):
        raise Conflict(RUNNING)


def _evaluate(conn, run_id: UUID, key: str | None) -> tuple[eligibility.Evaluation, frozenset[str]]:
    """As results evaluates it, from the stored domain checks: nothing is looked up."""
    ws, listed = results._open(conn, run_id)
    with ws:
        before = history(conn, workspace.addresses(ws, entries=listed), key)
        return workspace.evaluate_open(ws, entries=listed, history=before), listed


def _stem(conn, run_id: UUID) -> str:
    run = conn.execute("SELECT name, file_name FROM app.runs WHERE id = %s", (run_id,)).fetchone()
    if run is None:
        raise NotFound("no such search")
    return reviews.file_stem(run["name"] or run["file_name"] or "list")


# ── Preview and confirm ───────────────────────────────────────────────────────

def _summary(found: eligibility.Evaluation, wanted: list[str]) -> tuple[dict, list[str]]:
    """The desktop's summary (window_api._summary) plus `again`, and the chosen addresses."""
    chosen = eligibility.chosen(found, wanted)
    keys = {p["address"].lower() for p in chosen}
    left = {"excluded": 0, "exported_before": 0, "unticked": 0}
    for p in found.recipients:
        if p["address"].lower() not in keys:
            left["excluded" if p["excluded"] else "exported_before" if p["previously_exported"] else "unticked"] += 1
    return {"total": len(chosen), "authors": sum(p["type"] == "author" for p in chosen),
            "reps": sum(p["type"] == "rep" for p in chosen),
            "publisher_possible": sum(bool(p["publisher_possible"]) for p in chosen),
            "again": sum(bool(p["previously_exported"]) for p in chosen),
            "not_included": left, "blocked": dict(found.counts["blocked"])}, sorted(keys)


def _shown_preview(conn, preview_id: UUID, run_id: UUID, summary: dict) -> dict:
    return {"id": str(preview_id), "file_name": f"mailing-list-{_stem(conn, run_id)}.csv", **summary}


def _store_preview(conn, run_id: UUID, wanted: list[str], summary: dict, addresses: list[str]) -> dict:
    preview_id = conn.execute(
        "INSERT INTO app.export_previews (owner_id, run_id, wanted, addresses, summary) "
        "VALUES (app.current_user_id(), %s, %s, %s, %s) RETURNING id",
        (run_id, wanted, addresses, Jsonb(summary))).fetchone()["id"]
    return _shown_preview(conn, preview_id, run_id, summary)


def preview(store, user_id: UUID, run_id: UUID, selection: list[str], key: str | None) -> dict:
    """What confirming would write. Writes only the preview."""
    require(key)
    wanted = {a.strip() for a in selection}
    wanted = sorted(a for a in wanted if a and "\x00" not in a and upload._text(a) == a)  # Postgres can't hold those
    with store.as_user(user_id) as conn:
        if conn.execute("SELECT 1 FROM app.runs WHERE id = %s", (run_id,)).fetchone() is None:
            raise NotFound("no such search")
        _ended(conn, run_id)
        found, _ = _evaluate(conn, run_id, key)
        _drop_old_previews(conn)
        return _store_preview(conn, run_id, wanted, *_summary(found, wanted))


def _preview_row(conn, preview_id: UUID) -> dict:
    row = conn.execute("SELECT * FROM app.export_previews WHERE id = %s", (preview_id,)).fetchone()
    if row is None:
        raise NotFound("no such preview")
    return row


def _settled(conn, row: dict) -> tuple[int, dict] | None:
    """The answer for a preview that was already confirmed, or None."""
    if row["export_id"] is not None:
        _drop_expired(conn)
        return 200, _view(_export_row(conn, row["export_id"]))
    if row["replaced_by"] is not None:
        newer = _preview_row(conn, row["replaced_by"])
        return 409, _shown_preview(conn, newer["id"], newer["run_id"], newer["summary"])
    return None


def _look_up(store, user_id: UUID, domains: set[str], since) -> int:
    """Ask again about domains whose stored answer is older than `since`, or
    missing; how many are left. No lock and no transaction while asking."""
    with store.as_user(user_id) as conn:
        fresh = conn.execute("SELECT domain FROM app.domain_checks WHERE domain = ANY(%s) AND checked_at >= %s",
                             (sorted(domains), since)).fetchall()
    stale = domains - {r["domain"] for r in fresh}
    if not stale:
        return 0
    answers = results._look_up(stale)  # one that doesn't answer is mail._UNCHECKED, a problem
    if answers:
        with store.as_user(user_id) as conn:
            workspace.store_domain_checks(conn, set(answers), {d: p for d, p in answers.items() if p})
    return len(stale - set(answers))


def confirm(store, user_id: UUID, preview_id: UUID, key: str | None) -> tuple[int, dict]:
    """(status, reply): 201 the export, 200 the one made before, 202 domains are
    still being checked. Changed: nothing was written."""
    require(key)
    with store.as_user(user_id) as conn:
        row = _preview_row(conn, preview_id)
        done = _settled(conn, row)
        listed = blocks.entries(conn)
    if done is None:
        # The addresses that would be written: any others mean a new preview, whatever their domains say.
        domains = {_domain(a) for a in row["addresses"] if not suppress.is_listed(a, listed)} - {""}
        left = _look_up(store, user_id, domains, row["created_at"])
        if left:
            return 202, {"checking": left}
        done = _write(store, user_id, preview_id, row["run_id"], key)
    status, reply = done
    if status == 409:
        raise Changed(reply)
    return status, reply


def _write(store, user_id: UUID, preview_id: UUID, run_id: UUID, key: str) -> tuple[int, dict]:
    """The one transaction. It returns rather than raises for a changed preview,
    so that the new preview is committed."""
    with store.as_user(user_id) as conn:
        # Never the jobs' lock in here. A retry or refresh updates the run's row, so it waits.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (blocks.LOCK,))
        conn.execute("SELECT 1 FROM app.runs WHERE id = %s FOR UPDATE", (run_id,))
        row = _preview_row(conn, preview_id)  # again: another confirm may have got there first
        done = _settled(conn, row)
        if done is not None:
            return done
        _ended(conn, run_id)
        found, listed = _evaluate(conn, run_id, key)
        summary, addresses = _summary(found, row["wanted"])
        if summary != row["summary"] or addresses != row["addresses"]:
            newer = _store_preview(conn, run_id, row["wanted"], summary, addresses)
            conn.execute("UPDATE app.export_previews SET used_at = now(), replaced_by = %s WHERE id = %s",
                         (newer["id"], preview_id))
            return 409, newer
        rows = eligibility.mailing_rows(found, row["wanted"])
        text = sheets.csv_text(_MAIL_COLUMNS, rows, listed, keep=(0,))  # HyperMail reads the address as it is
        export = conn.execute(
            "INSERT INTO app.exports (owner_id, run_id, preview_id, file_name, written, text) "
            "VALUES (app.current_user_id(), %s, %s, %s, %s, %s) "
            "RETURNING id, file_name, written, created_at, true AS available",
            (run_id, preview_id, f"mailing-list-{_stem(conn, run_id)}.csv", len(rows), text)).fetchone()
        conn.execute(
            "INSERT INTO app.export_recipients (owner_id, export_id, address, type, site_url) "
            "SELECT app.current_user_id(), %s, address, type, site_url "
            "FROM unnest(%s::text[], %s::text[], %s::text[]) AS t(address, type, site_url)",
            (export["id"], [r[0].lower() for r in rows], [r[1] for r in rows], [r[3] for r in rows]))
        for chunk in _chunks([_fingerprint(key, r[0]) for r in rows]):
            conn.execute("SELECT app.add_digests(%s::bytea[])", (chunk,))
        conn.execute("UPDATE app.export_previews SET used_at = now(), export_id = %s WHERE id = %s",
                     (export["id"], preview_id))
        return 201, _view(export)


# ── The saved files ───────────────────────────────────────────────────────────

def _view(row: dict) -> dict:
    return {"id": str(row["id"]), "file_name": row["file_name"], "written": row["written"],
            "created_at": iso(row["created_at"]), "available": row["available"]}


def _export_row(conn, export_id: UUID) -> dict:
    row = conn.execute("SELECT id, file_name, written, created_at, text IS NOT NULL AS available "
                       "FROM app.exports WHERE id = %s", (export_id,)).fetchone()
    if row is None:
        raise NotFound("no such export")
    return row


def _drop_expired(conn) -> int:
    return conn.execute("UPDATE app.exports SET text = NULL WHERE expires_at < now() AND text IS NOT NULL").rowcount


def _drop_old_previews(conn) -> int:
    return conn.execute("DELETE FROM app.export_previews WHERE created_at < now() - interval '1 day'").rowcount


def listing(store, user_id: UUID, run_id: UUID) -> list[dict]:
    with store.as_user(user_id) as conn:
        if conn.execute("SELECT 1 FROM app.runs WHERE id = %s", (run_id,)).fetchone() is None:
            raise NotFound("no such search")
        _drop_expired(conn)
        rows = conn.execute(
            "SELECT id, file_name, written, created_at, text IS NOT NULL AS available FROM app.exports "
            "WHERE run_id = %s ORDER BY created_at DESC, id", (run_id,)).fetchall()
    return [_view(r) for r in rows]


def file(store, user_id: UUID, export_id: UUID, key: str | None) -> tuple[str, str]:
    """(file name, text), unless the do-not-email list now covers anything in it:
    then the file is withdrawn for good. Downloading records nothing."""
    require(key)
    gone = None
    with store.as_user(user_id) as conn:
        _drop_expired(conn)
        row = conn.execute("SELECT file_name, text, withdrawn_at FROM app.exports WHERE id = %s",
                           (export_id,)).fetchone()
        if row is None:
            raise NotFound("no such export")
        if row["text"] is None:
            gone = WITHDRAWN if row["withdrawn_at"] else EXPIRED
        elif suppress.scrub(row["text"], blocks.entries(conn)) != row["text"]:
            conn.execute("UPDATE app.exports SET text = NULL, withdrawn_at = now() WHERE id = %s", (export_id,))
            gone = WITHDRAWN
    if gone:  # raised here, so that what was dropped stays dropped
        raise Gone(gone)
    return row["file_name"], row["text"]


def report(store, user_id: UUID, run_id: UUID, key: str | None) -> tuple[str, str]:
    """(file name, text) of the website report, every site. Records nothing."""
    with store.as_user(user_id) as conn:
        name = f"websites-{_stem(conn, run_id)}.csv"
        _ended(conn, run_id)
        found, listed = _evaluate(conn, run_id, key)
    return name, sheets.csv_text(_COLUMNS, eligibility.report_rows(found), listed)
