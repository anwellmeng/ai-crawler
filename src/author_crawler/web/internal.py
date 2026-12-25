"""The containers' routes: POST /internal/work/{attempt}/{call}.

No cookie and no session: the attempt's own token, which is checked against its
signature before the body is read or the database asked, and then against the
database (web/jobs.py). web/api.py's guard does the first check.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..config import HOSTED_CRAWL_CONCURRENCY, LLM_CONCURRENCY
from . import work
from .jobs import OUTCOMES, Jobs, Refused

PREFIX = "/internal/work/"
BODY_LIMITS = {"claim": 1_024, "sites": 1_024, "sending": 64 * 1024, "results": 12_000_000,
               "heartbeat": 4_096, "finish": 16 * 1024}
_PATH = re.compile(r"/internal/work/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/(" + "|".join(BODY_LIMITS) + ")")
MAX_BYTES = 200_000_000         # of page traffic for a crawl attempt, plus this much per site:
MAX_BYTES_PER_SITE = 10_000_000


def _token(header: str) -> str:
    scheme, _, token = header.partition(" ")
    return token if scheme.lower() == "bearer" else ""


def admit(jobs: Jobs, path: str, authorization: str) -> int | None:
    """For a path under PREFIX: the body it may send, or None to refuse it."""
    found = _PATH.fullmatch(path)
    if not found or not jobs.genuine(UUID(found[1]), _token(authorization)):
        return None
    return BODY_LIMITS[found[2]]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(_Body):
    pass


class Holder(_Body):
    generation: int = Field(ge=1)


class From(Holder):
    after: int = Field(0, ge=0)


class Send(_Body):
    n: int = Field(ge=0)
    tries: int = Field(ge=1, le=100)


class Sending(Holder):
    sites: list[Send] = Field([], max_length=work.RESULTS_LIMIT)
    probes: int = Field(0, ge=0, le=work.RESULTS_LIMIT)


class Results(Holder):
    results: list[dict] = Field([], max_length=work.RESULTS_LIMIT)
    released: list[int] = Field([], max_length=work.RESULTS_LIMIT)
    probes: list[work.Probe] = Field([], max_length=work.RESULTS_LIMIT)


class Beat(Holder):
    done: int | None = Field(None, ge=0, le=1_000_000)
    total: int | None = Field(None, ge=0, le=1_000_000)


class End(Holder):
    outcome: Literal[OUTCOMES]
    error: str | None = Field(None, max_length=2_000)


@contextmanager
def _errors():
    try:
        yield
    except Refused as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:  # work.Invalid, or an outcome the phase can't have
        raise HTTPException(422, str(exc)) from None


def register(app: FastAPI, jobs: Jobs) -> None:
    def token(request: Request) -> str:
        return _token(request.headers.get("authorization", ""))

    @app.post(PREFIX + "{attempt}/claim")
    def claim(attempt: UUID, body: Empty, request: Request):
        with _errors():
            found = jobs.claim(attempt, token(request))
        total = found.pop("sites")
        crawling = found["phase"] != "analyze"
        return {**found, "total": total,
                "concurrency": HOSTED_CRAWL_CONCURRENCY if crawling else LLM_CONCURRENCY,
                "max_bytes": MAX_BYTES + MAX_BYTES_PER_SITE * total if crawling else None}

    @app.post(PREFIX + "{attempt}/sites")
    def sites(attempt: UUID, body: From, request: Request):
        with _errors():
            return work.pages(jobs, attempt, token(request), body.generation, body.after)

    @app.post(PREFIX + "{attempt}/sending")
    def sending(attempt: UUID, body: Sending, request: Request):
        with _errors():
            return work.sending(jobs, attempt, token(request), body.generation,
                                [s.model_dump() for s in body.sites], body.probes)

    @app.post(PREFIX + "{attempt}/results")
    def results(attempt: UUID, body: Results, request: Request):
        with _errors():
            return work.results(jobs, attempt, token(request), body.generation, body.results,
                                body.released, body.probes)

    @app.post(PREFIX + "{attempt}/heartbeat")
    def heartbeat(attempt: UUID, body: Beat, request: Request):
        with _errors():
            return jobs.heartbeat(attempt, token(request), body.generation, done=body.done, total=body.total)

    @app.post(PREFIX + "{attempt}/finish")
    def finish(attempt: UUID, body: End, request: Request):
        with _errors():
            jobs.finish(attempt, token(request), body.generation, body.outcome, body.error)
        return {"ok": True}
