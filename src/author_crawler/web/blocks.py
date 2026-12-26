"""The do-not-email list all the people share (migration 0009).

An entry is an address, or "@domain" for a domain and its subdomains. A wrong
email is worse than a missed one, so a list that can't be read is an error,
never an empty list. Entries and file names are never logged.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from uuid import UUID

import psycopg

from .. import suppress
from ..config import FREE_MAIL_DOMAINS
from . import upload
from .common import Unprocessable, iso

LOCK = 781204                 # change_blocks takes it; exports must too
MAX_NEW = 20_000              # from one file
MAX_ENTRY = 320
HISTORY, HISTORY_ENTRIES = 50, 20
_FULL = "AC001"               # change_blocks: more than 50,000 entries

# Two-part endings under which unrelated people and firms register: "@co.uk"
# would block all of them. Not every one there is, only the common ones.
_SHARED_ENDINGS = frozenset("""
    co.uk org.uk me.uk ac.uk ltd.uk plc.uk net.uk sch.uk gov.uk
    com.au net.au org.au edu.au gov.au id.au
    co.nz net.nz org.nz co.za org.za co.in net.in org.in co.jp or.jp ne.jp ac.jp
    com.br com.mx com.ar com.co com.pe com.cn com.hk com.tw com.sg com.my com.ph com.vn
    com.tr com.ng com.pk co.kr co.il co.id co.th co.ke
    on.ca bc.ca qc.ca ab.ca
""".split())


class NobodySignedIn(RuntimeError):
    """Row security would show an empty list, which reads as nobody blocked."""


class Changed(Exception):
    """A file no longer adds what its preview said; `preview` is what it adds now."""

    def __init__(self, preview: dict) -> None:
        super().__init__("The list has changed since you looked. Nothing was added. Check the file again.")
        self.preview = preview


def entries(conn) -> frozenset[str]:
    """THE way to read the list. conn: one from store.as_user."""
    row = conn.execute("SELECT app.current_user_id() AS me, array_agg(entry) AS entries FROM app.blocks").fetchone()
    if row["me"] is None:
        raise NobodySignedIn("the do-not-email list can't be read with nobody signed in")
    return frozenset(row["entries"] or ())


def _shared(entry: str) -> bool:
    """A whole domain that many unrelated people share."""
    return entry.startswith("@") and (entry[1:] in FREE_MAIL_DOMAINS or entry[1:] in _SHARED_ENDINGS)


def _shared_note(entry: str) -> str:
    return f"{entry[1:]} is shared by many people. Block single addresses instead."


def check(texts) -> set[str]:
    """The entries these pieces make, lower case. All of them must be usable."""
    found, bad = set(), []
    for text in texts:
        try:
            made = suppress.typed_entries(text)
        except ValueError:
            bad.append(text)
            continue
        if any(len(entry) > MAX_ENTRY for entry in made):
            bad.append(text)
        else:
            found |= made
    if bad:
        quoted = ", ".join(upload._text(piece[:100]) for piece in bad[:5])
        raise Unprocessable(f"Nothing was added. Not an email address or @domain.com: {quoted}")
    if not found:
        raise Unprocessable("Type an email address or @domain.com first.")
    shared = sorted(entry for entry in found if _shared(entry))
    if shared:
        raise Unprocessable(_shared_note(shared[0]))
    return found


def _mask(entry: str) -> str:
    local, _, domain = entry.partition("@")
    return f"{local[0]}•••@{domain}" if local else entry


def listing(store, user_id: UUID, show: bool) -> dict:
    with store.as_user(user_id) as conn:
        rows = conn.execute("SELECT entry, added_by, added_at FROM app.blocks "
                            'ORDER BY added_at DESC, entry COLLATE "C"').fetchall()
        changes = conn.execute(
            "SELECT change, cardinality(entries) AS count, entries[1:%s] AS entries, changed_by, changed_at "
            "FROM app.block_changes ORDER BY id DESC LIMIT %s", (HISTORY_ENTRIES, HISTORY)).fetchall()
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM app.block_names()")}
    shown = (lambda entry: entry) if show else _mask
    domains = sum(r["entry"].startswith("@") for r in rows)
    return {
        "addresses": len(rows) - domains, "domains": domains, "shown": show,
        "entries": [{"entry": shown(r["entry"]), "domain": r["entry"].startswith("@"),
                     "by": names.get(r["added_by"]) or None, "you": r["added_by"] == user_id,
                     "at": iso(r["added_at"])} for r in rows],
        "history": [{"change": c["change"], "count": c["count"], "entries": [shown(e) for e in c["entries"]],
                     "by": names.get(c["changed_by"]) or None, "you": c["changed_by"] == user_id,
                     "at": iso(c["changed_at"])} for c in changes],
    }


def _change(conn, add=(), remove=()) -> dict:
    """{"added", "removed"}: what really changed."""
    try:
        return conn.execute("SELECT added, removed FROM app.change_blocks(%s::text[], %s::text[])",
                            (sorted(add), sorted(remove))).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate != _FULL:
            raise
        raise Unprocessable("The list can hold at most 50,000 entries. Nothing was added.") from None


def add(store, user_id: UUID, text: str) -> dict:
    wanted = check(t for t in re.split(r"[\s,]+", text) if t)
    with store.as_user(user_id) as conn:
        added = _change(conn, add=wanted)["added"]
    return {"added": added, "already": len(wanted) - len(added), "list": listing(store, user_id, True)}


def remove(store, user_id: UUID, chosen: list[str]) -> dict:
    wanted = {e.strip().lower() for e in chosen}
    wanted = {e for e in wanted if len(e) <= MAX_ENTRY and "\x00" not in e and upload._text(e) == e}
    with store.as_user(user_id) as conn:
        removed = _change(conn, remove=wanted)["removed"]
        left = entries(conn)
    covered = [e for e in removed if suppress.is_listed(e, left)]
    return {"removed": removed, "covered": covered, "list": listing(store, user_id, True)}


# ── From a file ───────────────────────────────────────────────────────────────

def _read(data: bytes, name: str) -> tuple[set[str], list[str]]:
    """What a file would add, and the shared domains left out of it. name: from
    upload.safe_name."""
    suffix = Path(name).suffix.lower()
    if suffix not in suppress.IMPORT_TYPES:
        raise Unprocessable("Choose a .csv, .txt or .xlsx file.")
    with upload.one_at_a_time():
        if suffix == ".xlsx":
            upload._check_workbook(data, name)
        with upload.as_file(data, name) as path:
            try:
                found = suppress.imported_entries(path)
            except ValueError as exc:
                raise Unprocessable(str(exc).replace(str(path), name)) from None
    found = {e for e in found if len(e) <= MAX_ENTRY}
    shared = sorted(e for e in found if _shared(e))
    usable = found.difference(shared)
    if not usable:
        if shared:
            raise Unprocessable(f"{name} has nothing that can be added. {_shared_note(shared[0])}")
        raise Unprocessable(f"{name} has no email address or @domain.com entry in it.")
    return usable, [e[1:] for e in shared]


def _preview(store, user_id: UUID, data: bytes, name: str) -> tuple[dict, set[str]]:
    usable, shared = _read(data, name)
    with store.as_user(user_id) as conn:
        current = entries(conn)
    new = usable - current
    if len(new) > MAX_NEW:
        raise Unprocessable(f"{name} has {len(new):,} new entries. At most {MAX_NEW:,} can be added at once: "
                            "split the file. Nothing was added.")
    domains = sum(e.startswith("@") for e in new)
    return {"file_name": name, "addresses": len(new) - domains, "domains": domains,
            "already": len(usable) - len(new), "shared": shared[:10], "examples": sorted(new)[:5],
            "stamp": hashlib.sha256("\n".join(sorted(new)).encode()).hexdigest()}, new


def preview_file(store, user_id: UUID, data: bytes, name: str) -> dict:
    """What adding the file would do. Nothing is stored."""
    return _preview(store, user_id, data, name)[0]


def add_file(store, user_id: UUID, data: bytes, name: str, stamp: str) -> dict:
    """Add what the preview with `stamp` showed, or raise Changed."""
    shown, new = _preview(store, user_id, data, name)
    if stamp != shown["stamp"]:
        raise Changed(shown)
    with store.as_user(user_id) as conn:
        added = _change(conn, add=new)["added"]
    return {"added": len(added), "list": listing(store, user_id, True)}
