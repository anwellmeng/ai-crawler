"""
Who export must not mail, and who it has mailed before.

The do-not-email list is a file the user keeps: every address anywhere in it
counts (so an old export.csv works as it is), and "@domain.com" covers a
domain and its subdomains. It is applied to what export writes, never to the
database. The app can only add to it (add_do_not_email). The exported table
remembers which addresses have been written to a mailing list, so a later batch
can point them out. A stopped app run writes its
list but is not remembered.
"""

from __future__ import annotations

import codecs
import html
import os
import re
import threading
from pathlib import Path
from urllib.parse import unquote, urlsplit

from openpyxl import load_workbook

from .config import DO_NOT_EMAIL
from .db import get_conn

# An empty local part is a whole-domain entry: "@janedoe.com".
_ENTRY_RE = re.compile(r"([\w.%+'\-]*)@((?:[\w\-]+\.)+[\w\-]+)")
# A stretch of a cell that can hold one address or URL.
_TOKEN_RE = re.compile(r'[^\s;,<>()"]+')
REMOVED = "[removed]"
IMPORT_TYPES = (".csv", ".txt", ".xlsx")

_adding = threading.Lock()  # the app calls from several threads


# ── Do-not-email list ─────────────────────────────────────────────────────────

def _read_text(path: Path) -> str:
    try:
        data = path.read_bytes()
        utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
        text = data.decode("utf-16" if utf16 else "utf-8-sig")
    except (OSError, UnicodeError):
        text = None
    if text is None or "\0" in text:  # NULs: UTF-16 without a BOM, or not text
        raise ValueError(f"{path} could not be read. Save it as a UTF-8 CSV or text file.")
    return text


def _find_entries(text: str) -> set[str]:
    return {f"{local.lstrip(chr(39) + '.')}@{domain}" for local, domain in _ENTRY_RE.findall(text.lower())}


def load_do_not_email() -> set[str] | None:
    """The lowercased addresses and "@domain" entries, or None without a list.

    Raises ValueError, with a message for the user, when there is a list that
    can't be honoured: sending without it would mail people who said no.
    """
    xlsx = DO_NOT_EMAIL.with_suffix(".xlsx")
    if xlsx.exists():
        raise ValueError(f"{xlsx} can't be read. Save it as CSV ({DO_NOT_EMAIL.name}) "
                         "and remove the .xlsx file.")
    entries: set[str] | None = None
    for path in (DO_NOT_EMAIL, DO_NOT_EMAIL.with_suffix(".txt")):
        if not path.exists():
            continue
        text = _read_text(path)
        found = _find_entries(text)
        if text.strip() and not found:
            raise ValueError(f"{path} has no email address or @domain.com entry in it.")
        entries = (entries or set()) | found
    return entries


def is_listed(address: str, entries: set[str]) -> bool:
    address = address.strip().lower()
    labels = address.rpartition("@")[2].split(".")
    return address in entries or any("@" + ".".join(labels[i:]) in entries for i in range(len(labels)))


def listed_in(text: str, entries: set[str]) -> list[str]:
    """The addresses on the list that appear anywhere in text, also as a link
    would write them (mailto:, %40, &#64;)."""
    decoded, previous = text, None
    while decoded != previous:  # each round only shortens it
        previous, decoded = decoded, unquote(html.unescape(decoded))
    found = _find_entries(text) | _find_entries(decoded)
    return sorted(a for a in found if not a.startswith("@") and is_listed(a, entries))


def scrub(text: str, entries: set[str]) -> str:
    """text with every listed address taken out. The whole word or link that
    holds one goes; of a web link, the site is kept."""
    def clean(match: re.Match) -> str:
        token = match[0]
        if not listed_in(token, entries):
            return token
        try:
            parts = urlsplit(token)
            if parts.scheme in ("http", "https") and parts.hostname and not listed_in(parts.hostname, entries):
                return f"{parts.scheme}://{parts.hostname}/{REMOVED}"
        except ValueError:
            pass
        return REMOVED

    return _TOKEN_RE.sub(clean, text) if entries else text


# ── Adding to the list ────────────────────────────────────────────────────────

def typed_entries(text: str) -> set[str]:
    """What the user typed, separated by spaces, commas or newlines. All of it
    must be addresses or @domain.com entries, or none of it is taken."""
    tokens = [t for t in re.split(r"[\s,]+", text) if t]
    if not tokens:
        raise ValueError("Type an email address or @domain.com first.")
    bad = [t for t in tokens if t.startswith((".", "'")) or not _ENTRY_RE.fullmatch(t)]
    if bad:
        raise ValueError("Nothing was added. Not an email address or @domain.com: " + ", ".join(bad))
    return {t.lower() for t in tokens}


def imported_entries(path: Path) -> set[str]:
    """Every address and @domain.com entry in a .csv, .txt or .xlsx file (all sheets)."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in IMPORT_TYPES:
        raise ValueError("Choose a .csv, .txt or .xlsx file.")
    if suffix == ".xlsx":
        try:
            book = load_workbook(path, data_only=True)  # not read_only: that drops hyperlinks
            cells = []
            for sheet in book.worksheets:
                for row in sheet.iter_rows():
                    for cell in row:
                        if cell.value is not None:
                            cells.append(str(cell.value))
                        target = cell.hyperlink.target if cell.hyperlink else None
                        if target and target.lower().startswith("mailto:"):
                            cells.append(unquote(target))
        except Exception:  # openpyxl raises many unrelated types for a bad file
            raise ValueError(f"{path.name} could not be read. It may be damaged or not really "
                             "an .xlsx file.") from None
        text = "\n".join(cells)
    else:
        text = _read_text(path)
    found = _find_entries(text)
    if not found:
        raise ValueError(f"{path.name} has no email address or @domain.com entry in it.")
    return found


def add_do_not_email(entries: set[str]) -> set[str]:
    """Append the entries that are new to do_not_email.txt and return them.
    Nothing is ever removed. Raises ValueError, changing nothing, if the list
    as it stands can't be read or written."""
    path = DO_NOT_EMAIL.with_suffix(".txt")
    with _adding:
        new = entries - (load_do_not_email() or set())
        if not new:
            return new
        if path.is_symlink():
            path = path.resolve()
        old = _read_text(path) if path.exists() else ""
        if old and not old.endswith(("\n", "\r")):
            old += "\n"
        temp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                temp.write_bytes((old + "".join(f"{e}\n" for e in sorted(new))).encode("utf-8"))
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
        except (OSError, UnicodeError):
            raise ValueError(f"{path} could not be written.") from None
        return new


# ── Exported before ───────────────────────────────────────────────────────────

def exported_before(batch_id: int) -> dict[str, str]:
    """address -> date it was first exported, for those first exported by an
    earlier batch than this one."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT address, date(first_exported_at, 'localtime') AS day
               FROM exported WHERE batch_id < ?""",
            (batch_id,),
        ).fetchall()
    return {r["address"]: r["day"] for r in rows}


def record_exported(addresses: list[str], batch_id: int) -> None:
    """Remember lowercased addresses; the first record of each one is kept."""
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO exported (address, batch_id, first_exported_at)
               VALUES (?, ?, datetime('now'))""",
            [(a, batch_id) for a in addresses],
        )
