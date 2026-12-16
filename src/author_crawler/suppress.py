"""
Who export must not mail, and who it has mailed before.

The do-not-email list is a file the user keeps: every address anywhere in it
counts (so an old export.csv works as it is), and "@domain.com" covers a
domain and its subdomains. It is applied to what export writes, never to the
database. The exported table remembers which addresses have been written to a
mailing list, so a later batch can point them out. A stopped app run writes its
list but is not remembered.
"""

from __future__ import annotations

import codecs
import re

from .config import DO_NOT_EMAIL
from .db import get_conn

# An empty local part is a whole-domain entry: "@janedoe.com".
_ENTRY_RE = re.compile(r"([\w.%+'\-]*)@((?:[\w\-]+\.)+[\w\-]+)")


# ── Do-not-email list ─────────────────────────────────────────────────────────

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
        try:
            data = path.read_bytes()
            utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
            text = data.decode("utf-16" if utf16 else "utf-8-sig")
        except (OSError, UnicodeError):
            text = None
        if text is None or "\0" in text:  # NULs: UTF-16 without a BOM, or not text
            raise ValueError(f"{path} could not be read. Save it as a UTF-8 CSV or text file.")
        found = set()
        for local, domain in _ENTRY_RE.findall(text.lower()):
            found.add(f"{local.lstrip(chr(39) + '.')}@{domain}")
        if text.strip() and not found:
            raise ValueError(f"{path} has no email address or @domain.com entry in it.")
        entries = (entries or set()) | found
    return entries


def is_listed(address: str, entries: set[str]) -> bool:
    address = address.strip().lower()
    labels = address.rpartition("@")[2].split(".")
    return address in entries or any("@" + ".".join(labels[i:]) in entries for i in range(len(labels)))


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
