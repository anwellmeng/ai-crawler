"""Each person's Claude key, in Secret Manager. The web service can put one in and
destroy it; there is no code here to read one back, and its account may not.

The secrets claude-key-1..3 are made by deploy/pilot.sh. No key appears in an
exception, a log line or a repr.
"""

from __future__ import annotations

import base64

import httpx

_API = "https://secretmanager.googleapis.com/v1"
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
MODELS_URL = "https://api.anthropic.com/v1/models"


class SecretManagerError(Exception):
    pass


class SecretManager:
    """session: an authorised requests.Session, for tests."""

    def __init__(self, project: str, *, session=None) -> None:
        self.project = project
        self._session = session

    def _call(self, what: str, method: str, url: str, **options) -> dict:
        failure = None
        try:
            if self._session is None:
                import google.auth
                from google.auth.transport.requests import AuthorizedSession

                self._session = AuthorizedSession(google.auth.default(scopes=[_SCOPE])[0])
            reply = self._session.request(method, url, timeout=30, **options)
            if reply.status_code == 200:
                return reply.json()
            failure = f"HTTP {reply.status_code}"
        except Exception as exc:
            failure = type(exc).__name__
        # Raised out here so that no exception behind it, which may hold the request, goes along.
        raise SecretManagerError(f"Secret Manager, {what}: {failure}")

    def _secret(self, slot: int) -> str:
        if slot not in (1, 2, 3):
            raise ValueError("slot must be 1, 2 or 3")
        return f"{_API}/projects/{self.project}/secrets/claude-key-{slot}"

    def add(self, slot: int, key: str) -> str:
        """Store a new version and return its number."""
        reply = self._call("adding a version", "POST", self._secret(slot) + ":addVersion",
                           json={"payload": {"data": base64.b64encode(key.encode()).decode("ascii")}})
        return reply["name"].rsplit("/", 1)[1]

    def destroy_all(self, slot: int, keep: str | None = None) -> None:
        """Destroy every version that still holds a key, except `keep`."""
        url = self._secret(slot) + "/versions"
        names, page = [], None
        while True:
            reply = self._call("listing versions", "GET", url,
                               params={"pageSize": 100, **({"pageToken": page} if page else {})})
            names += [v["name"] for v in reply.get("versions", [])
                      if v.get("state") in ("ENABLED", "DISABLED") and v["name"].rsplit("/", 1)[1] != keep]
            page = reply.get("nextPageToken")
            if not page:
                break
        for name in names:
            self._call("destroying a version", "POST", f"{_API}/{name}:destroy", json={})


async def check_key(key: str, http: httpx.AsyncClient | None = None) -> str:
    """"ok", "rejected" or "unknown". Listing models costs nothing."""
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    try:
        if http is not None:
            status = (await http.get(MODELS_URL, headers=headers)).status_code
        else:
            async with httpx.AsyncClient(timeout=20) as client:
                status = (await client.get(MODELS_URL, headers=headers)).status_code
    except Exception:  # not passed on: it may hold the request
        return "unknown"
    return "ok" if status == 200 else "rejected" if status in (401, 403) else "unknown"
