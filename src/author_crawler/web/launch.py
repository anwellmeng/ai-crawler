"""Starting containers and the watchdog on Google Cloud, over their REST APIs.

Both classes fit the protocols in web/jobs.py. An attempt's token goes to its
container as an override of the execution's environment: people with access to
the project can read it there, so it is only good while its attempt is live.
No token or key appears in an exception or a log line.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_RUN = "https://run.googleapis.com/v2"
_TASKS = "https://cloudtasks.googleapis.com/v2"
_SLOT = 30  # seconds; sweeps asked for within one slot are one task


class LaunchError(Exception):
    pass


class _Google:
    """session: an authorised requests.Session, for tests."""

    def __init__(self, session=None) -> None:
        self._session = session

    def _post(self, what: str, url: str, body: dict, ok: tuple[int, ...] = (200,)) -> dict:
        failure = None
        try:
            if self._session is None:
                import google.auth
                from google.auth.transport.requests import AuthorizedSession

                self._session = AuthorizedSession(google.auth.default(scopes=[_SCOPE])[0])
            reply = self._session.request("POST", url, json=body, timeout=30)
            if reply.status_code in ok:
                return reply.json()
            failure = f"HTTP {reply.status_code}"
        except Exception as exc:
            failure = type(exc).__name__
        # Raised out here so no exception behind it, which may hold the request, goes along.
        raise LaunchError(f"{what}: {failure}")


class CloudRunJobs(_Google):
    """The crawl job, and one analyze job per key slot (each can read only its own key)."""

    def __init__(self, project: str, region: str, *, crawl_job: str = "crawl",
                 analyze_job: str = "analyze", session=None) -> None:
        super().__init__(session)
        self._jobs = f"{_RUN}/projects/{project}/locations/{region}/jobs"
        self.crawl_job, self.analyze_job = crawl_job, analyze_job

    def launch(self, kind: str, attempt_id: str, token: str, key_slot: int | None) -> str:
        if kind == "analyze" and key_slot not in (1, 2, 3):
            raise LaunchError("launch: no key slot")
        job = self.crawl_job if kind == "crawl" else f"{self.analyze_job}-{key_slot}"
        env = [{"name": "ATTEMPT_ID", "value": attempt_id}, {"name": "ATTEMPT_TOKEN", "value": token}]
        reply = self._post("launch", f"{self._jobs}/{job}:run",
                           {"overrides": {"containerOverrides": [{"env": env}], "taskCount": 1}})
        # A long-running operation; its metadata is the execution.
        return str((reply.get("metadata") or {}).get("name") or reply.get("name") or "")

    def cancel(self, reference: str) -> None:
        if "/executions/" in reference:
            self._post("cancel", f"{_RUN}/{reference}:cancel", {})


class CloudTasks(_Google):
    """A delayed call of POST {url} with a Google identity token of `account`."""

    def __init__(self, project: str, region: str, queue: str, url: str, account: str, *, session=None) -> None:
        super().__init__(session)
        self._queue = f"projects/{project}/locations/{region}/queues/{queue}"
        self.url, self.account = url, account

    def schedule(self, key: str, delay: float) -> None:
        # One task per key and slot of time: however many ask, one chain of sweeps.
        at = math.ceil((time.time() + delay) / _SLOT) * _SLOT
        task = {"name": f"{self._queue}/tasks/{key}-{at}",
                "scheduleTime": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "httpRequest": {"url": self.url, "httpMethod": "POST",
                                "oidcToken": {"serviceAccountEmail": self.account, "audience": self.url}}}
        self._post("schedule", f"{_TASKS}/{self._queue}/tasks", {"task": task}, ok=(200, 409))


def google_caller(audience: str, account: str, *, verify=None):
    """check(authorization header) -> bool: is it Google's token for `account`,
    made for this address? verify(token, audience) -> claims, for tests."""
    def _verify(token: str, expected: str) -> dict:
        from google.auth.transport.requests import Request
        from google.oauth2 import id_token

        return id_token.verify_oauth2_token(token, Request(), audience=expected, clock_skew_in_seconds=10)

    def check(header: str) -> bool:
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        try:
            claims = (verify or _verify)(token, audience)
        except Exception as exc:  # its message can quote the token
            logger.warning("watchdog token not valid: %s", type(exc).__name__)
            return False
        return (claims.get("iss") in ("https://accounts.google.com", "accounts.google.com")
                and claims.get("email") == account and claims.get("email_verified") is True)

    return check
