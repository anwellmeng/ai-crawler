"""Stand-ins for the Anthropic client and for the scraper fetchers, shared by several tests."""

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


def message(text, stop_reason="end_turn", category=None, usage=None):
    """A Message whose text comes after a thinking block, as Haiku sends it."""
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    details = SimpleNamespace(category=category) if category else None
    reply = SimpleNamespace(content=content, stop_reason=stop_reason, stop_details=details)
    if usage:   # (input_tokens, output_tokens)
        reply.usage = SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1])
    return reply


def fake_anthropic(text="{}", raises=None, message_=None, side_effect=None):
    """A mock AsyncAnthropic class. The client's create is at `create_of(cls)`; `client.beta.messages` is the same object."""
    if side_effect is None:
        side_effect = raises
    cls = MagicMock()
    cls.return_value.close = AsyncMock()
    cls.return_value.messages.create = AsyncMock(
        side_effect=side_effect, return_value=message_ or message(text)
    )
    cls.return_value.beta.messages = cls.return_value.messages
    return cls


def status_error(status, headers=None, cls=None):
    """The exception the SDK raises for an HTTP error status."""
    import anthropic
    import httpx2
    response = httpx2.Response(status, headers=headers, request=httpx2.Request("POST", "https://x"))
    cls = cls or {
        400: anthropic.BadRequestError, 401: anthropic.AuthenticationError,
        402: anthropic.PaymentRequiredError, 403: anthropic.PermissionDeniedError,
        404: anthropic.NotFoundError, 429: anthropic.RateLimitError, 529: anthropic.OverloadedError,
    }[status]
    return cls(f"status {status}", response=response, body=None)


def create_of(cls):
    return cls.return_value.messages.create


class FakeFetcher:
    """A scraper `Fetcher` over a dict: url -> html, or url -> (final_url, html).

    Unknown URLs raise FetchError (HTTP 404) like a missing page. `errors` maps
    url -> FetchError to raise instead. Every request is recorded in `fetched`.
    """

    def __init__(self, pages=None, errors=None):
        self.pages = dict(pages or {})
        self.errors = dict(errors or {})
        self.fetched: list[str] = []
        self.closed = False

    async def fetch(self, url):
        from author_crawler.scrapers.fetch import FetchError, Page
        self.fetched.append(url)
        if url in self.errors:
            raise self.errors[url]
        if url not in self.pages:
            raise FetchError("HTTP 404", status=404)
        page = self.pages[url]
        final_url, html = page if isinstance(page, tuple) else (url, page)
        return Page(url=url, final_url=final_url, status=200, html=html)

    async def close(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
