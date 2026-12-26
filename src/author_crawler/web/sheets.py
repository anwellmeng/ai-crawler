"""Every CSV the web side writes: blocked addresses taken out, and no cell a
spreadsheet could run as a formula."""

from __future__ import annotations

import csv
import io

from .. import suppress

_FORMULA = ("=", "+", "-", "@", "\t", "\r", "\n")


def guard(cell: str) -> str:
    return "'" + cell if cell.startswith(_FORMULA) else cell


def csv_text(header, rows, entries, *, keep=()) -> str:
    """entries: the do-not-email list, as blocks.entries read it. keep: columns
    that are scrubbed but never given a leading quote."""
    if entries is None:  # the do-not-email list wasn't read: that is not an empty one
        raise TypeError("entries is needed")

    def clean(row) -> list[str]:
        cells = [suppress.scrub(cell or "", entries) for cell in row]
        return [cell if i in keep else guard(cell) for i, cell in enumerate(cells)]

    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(header)
    writer.writerows(clean(row) for row in rows)
    return text.getvalue()
