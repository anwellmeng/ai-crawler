"""The award library everyone shares.

The built-in awards are in the image; what people add or change is in
app.award_versions, one row per version, written only through app.save_award.
The rules stay awards', collect's and sharing's: the stored definitions are
written to a throwaway folder that stands in for the desktop's local one.

No crawler dependency is imported.
"""

from __future__ import annotations

import json
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from uuid import UUID

from .. import awards, collect, sharing
from .common import Conflict, NotFound, Unprocessable


class Changed(Conflict):
    """Somebody changed the award since it was looked at."""

    def __init__(self, award_id: str) -> None:
        super().__init__("Somebody has changed this award since you looked at it. Check it again.")
        self.award_id = award_id


@dataclass
class Opened:
    library: awards.Library
    versions: dict[str, int]

    def version(self, award_id: str) -> int:
        """0 for a built-in nobody has changed."""
        return self.versions.get(award_id, 0)

    def award(self, award_id: str) -> awards.Award:
        for award in self.library.awards:
            if award.id == award_id:
                return award
        raise NotFound("no such award")


@contextmanager
def opened(conn) -> Iterator[Opened]:
    """The library as it is now, for as long as the block lasts. A definition
    that can't be loaded is in library.problems and the rest still list."""
    rows = conn.execute("SELECT DISTINCT ON (award_id) award_id, version, definition FROM app.award_versions "
                        "ORDER BY award_id, version DESC").fetchall()
    with tempfile.TemporaryDirectory(prefix="awards-") as folder:
        for row in rows:
            if row["definition"] is not None:
                path = Path(folder) / f"{row['award_id']}{awards.LOCAL_SUFFIX}"
                path.write_text(json.dumps(row["definition"]), encoding="utf-8")
        with awards.using(folder):
            yield Opened(awards.library(), {r["award_id"]: r["version"] for r in rows})


def save(conn, current: Opened, award: awards.Award, change: str) -> int:
    """A new version of `award`, if it is still at the version `current` saw.
    AwardError if it can't be shared: everyone would see it."""
    checked = awards.load_award(awards.award_to_dict(award))
    text = sharing.export_text(checked)
    version = conn.execute("SELECT app.save_award(%s, %s, %s::jsonb, %s) AS version",
                           (checked.id, current.version(checked.id), text, change)).fetchone()["version"]
    if version is None:
        raise Changed(checked.id)
    return version


def add_start_pages(store, user_id: UUID, award_id: str, version: int, text: str) -> None:
    """Add start pages to an input award, for everyone."""
    with store.as_user(user_id) as conn, opened(conn) as current:
        award = current.award(award_id)
        if version != current.version(award_id):
            raise Changed(award_id)
        if "\x00" in text:
            raise Unprocessable("That isn't a list of web addresses.")
        try:
            saved = collect.add_start_pages(award, text)  # into the throwaway folder
            save(conn, current, saved, "start pages")
        except ValueError as exc:  # CollectError, AwardError: the desktop's own messages
            raise Unprocessable(str(exc)) from None
