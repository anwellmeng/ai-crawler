"""Stand-ins for the Anthropic client, shared by the analyze and pipeline tests."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


def reply(emails=(), links=(), page_status="ok", contact_page_url=""):
    """The JSON text Haiku returns. `emails` is a list of (address, type)."""
    return json.dumps({
        "page_status": page_status,
        "contact_page_url": contact_page_url,
        "emails": [{"address": a, "type": t} for a, t in emails],
        "contact_links": list(links),
    })


def message(text, stop_reason="end_turn", category=None):
    """A Message whose text comes after a thinking block, as Haiku sends it."""
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    details = SimpleNamespace(category=category) if category else None
    return SimpleNamespace(content=content, stop_reason=stop_reason, stop_details=details)


def fake_anthropic(text="{}", raises=None, message_=None, side_effect=None):
    """A mock AsyncAnthropic class. The client's create is at `create_of(cls)`."""
    if side_effect is None:
        side_effect = raises
    cls = MagicMock()
    cls.return_value.close = AsyncMock()
    cls.return_value.messages.create = AsyncMock(
        side_effect=side_effect, return_value=message_ or message(text)
    )
    return cls


def create_of(cls):
    return cls.return_value.messages.create
