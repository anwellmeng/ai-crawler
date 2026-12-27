"""The hosted web service as deployed: settings from the environment.

    uvicorn --factory author_crawler.web.main:from_env --no-proxy-headers --no-access-log

No access log: the sign-in's address carries Google's code. Searches can be run
only when TASKS_QUEUE, WATCHDOG_ACCOUNT and CLOUD_REGION are set too. When FAKE_AUTHORS_URL
is set (the test service), the made-up sites (web/madeup.py) are served under /fake/ beside it.
"""

from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit

from . import api, madeup
from .auth import Google
from .jobs import Jobs
from .keys import SecretManager
from .launch import CloudRunJobs, CloudTasks, google_caller
from .store import Store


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
    store = Store(_env("DATABASE_URL"))
    jobs, caller, cleaner = None, None, None
    queue = os.environ.get("TASKS_QUEUE", "").strip()
    if queue:
        project, region, account = _env("GOOGLE_CLOUD_PROJECT"), _env("CLOUD_REGION"), _env("WATCHDOG_ACCOUNT")
        url = base_url + api.WATCHDOG_PATH
        jobs = Jobs(store, CloudRunJobs(project, region), CloudTasks(project, region, queue, url, account),
                    secret=_env("COOKIE_SECRET"))  # also signs attempt tokens, under another label
        caller = google_caller(url, account)
        # The same account, but Google's token is made for one address.
        cleaner = google_caller(base_url + api.CLEANUP_PATH, account)
    app = api.create_app(
        store=store, jobs=jobs, watchdog_caller=caller, cleanup_caller=cleaner,
        google=Google(_env("GOOGLE_CLIENT_ID"), _env("GOOGLE_CLIENT_SECRET"), base_url + "/auth/callback"),
        keys=SecretManager(_env("GOOGLE_CLOUD_PROJECT")),
        cookie_secret=_env("COOKIE_SECRET"), base_url=base_url,
        export_key=os.environ.get("EXPORT_DIGEST_KEY", "").strip() or None)

    if not os.environ.get("FAKE_AUTHORS_URL", "").strip():
        return app
    made_up = madeup.create_app()

    async def both(scope, receive, send):
        # Side by side, not nested: neither one's middleware or content policy applies to the other.
        fake = scope["type"] == "http" and scope["path"].startswith("/fake/")
        await (made_up if fake else app)(scope, receive, send)

    return both
