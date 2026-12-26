"""What the service's modules share, apart from them so that any can import it."""

from __future__ import annotations

from datetime import datetime, timezone


class NotFound(Exception):
    """No such thing of this person's."""


class Conflict(Exception):
    """Can't be done as things are. The message is for the person."""


class Unprocessable(Exception):
    """What was asked makes no sense. The message is for the person."""


def iso(moment: datetime | None) -> str | None:
    """ISO 8601 in UTC, whatever zone the database's connection is in."""
    return moment.astimezone(timezone.utc).isoformat() if moment else None
