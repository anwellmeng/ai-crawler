"""The hosted web service as deployed: settings from the environment.

    uvicorn --factory author_crawler.web.main:from_env --no-proxy-headers --no-access-log

No access log: the sign-in's address carries Google's code. Until the crawl jobs
move to the app's own storage, the pilot's routes are served beside it when
PILOT_ADMIN_TOKEN and PILOT_DATABASE_URL are set.
"""

from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit

from . import api, pilot
from .auth import Google
from .keys import SecretManager
from .store import Store

_PILOT_PATHS = ("/internal/", "/pilot/", "/fake/")


def _env(name: str) -> str:
    """A secret pasted into a prompt often ends in a newline."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} is not set")
    return value


def from_env():
    base_url = _env("BASE_URL").rstrip("/")
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.netloc or parts.path or parts.query:
        raise ValueError("BASE_URL must be an https address with no path")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    app = api.create_app(
        store=Store(_env("DATABASE_URL")),
        google=Google(_env("GOOGLE_CLIENT_ID"), _env("GOOGLE_CLIENT_SECRET"), base_url + "/auth/callback"),
        keys=SecretManager(_env("GOOGLE_CLOUD_PROJECT")),
        cookie_secret=_env("COOKIE_SECRET"), base_url=base_url)

    token = os.environ.get("PILOT_ADMIN_TOKEN", "").strip()
    database = os.environ.get("PILOT_DATABASE_URL", "").strip()
    if not (token and database):
        return app
    attempts = pilot.create_app(database, token)

    async def both(scope, receive, send):
        # Side by side, not nested: the pilot's callers send tokens, not cookies, and larger bodies.
        ours = not (scope["type"] == "http" and scope["path"].startswith(_PILOT_PATHS))
        await (app if ours else attempts)(scope, receive, send)

    return both
