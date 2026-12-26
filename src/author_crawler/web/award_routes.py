"""The routes of the award library, collecting, and reviews made from them."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from . import collecting, library, reviews
from .common import Unprocessable

_AwardId = Field(pattern=r"^[a-z0-9_]{1,80}$")
_Keys = Field(default_factory=list, max_length=collecting.MAX_EDITIONS)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Choice(_Body):
    id: str = _AwardId
    version: StrictInt = Field(ge=0, le=1_000_000_000)
    mode: Literal["all", "new", "custom"]
    editions: list[str] = _Keys


class Collect(_Body):
    awards: list[Choice] = Field(min_length=1, max_length=collecting.MAX_AWARDS)
    sample: StrictBool = False


class StartPages(_Body):
    version: StrictInt = Field(ge=0, le=1_000_000_000)
    text: str = Field(max_length=50_000)


class Reviewed(_Body):
    id: str = _AwardId
    editions: list[str] | None = Field(None, max_length=1_000)


class Review(_Body):
    """Editions of awards, or what one collect job found (of one award, perhaps)."""

    awards: list[Reviewed] | None = Field(None, min_length=1, max_length=collecting.MAX_AWARDS)
    job: str | None = Field(None, max_length=100)
    award: str | None = Field(None, pattern=r"^[a-z0-9_]{1,80}$")


def register(app: FastAPI, *, store, jobs, person, known, job_errors, idempotency_key) -> None:
    """The arguments are screens.register's."""

    @contextmanager
    def errors(needs_jobs: bool = False):
        with job_errors(needs_jobs=needs_jobs):
            try:
                yield
            except Unprocessable as exc:
                raise HTTPException(422, str(exc)) from None

    def award_id(text: str) -> str:
        if not (0 < len(text) <= 80 and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in text)):
            raise HTTPException(404, "not found")
        return text

    def changed(who: dict, exc: library.Changed) -> JSONResponse:
        return JSONResponse({"detail": str(exc), "award": collecting.award(store, who["id"], exc.award_id)}, 409)

    @app.get("/api/awards")
    def list_awards(who: dict = Depends(person)):
        return collecting.listing(store, who["id"])

    @app.post("/api/awards/collect", status_code=201)
    def collect_awards(body: Collect, request: Request, who: dict = Depends(person)):
        key = idempotency_key(request)
        if key is None:
            raise HTTPException(422, "an Idempotency-Key header is needed")
        with errors(needs_jobs=True):
            try:
                return collecting.start(jobs, who["id"], [c.model_dump() for c in body.awards], body.sample, key)
            except library.Changed as exc:
                return changed(who, exc)

    @app.post("/api/awards/review", status_code=201)
    def review_awards(body: Review, who: dict = Depends(person)):
        if (body.awards is None) == (body.job is None) or (body.award is not None and body.job is None):
            raise HTTPException(422, "name the awards, or a collection")
        with errors():
            return reviews.from_collections(
                store, who["id"], chosen=None if body.awards is None else [a.model_dump() for a in body.awards],
                job_id=None if body.job is None else known(body.job), award_id=body.award)

    @app.get("/api/awards/{award}/collections")
    def award_collections(award: str, who: dict = Depends(person)):
        with errors():
            return {"collections": collecting.history(store, who["id"], award_id(award))}

    @app.post("/api/awards/{award}/start-pages")
    def add_start_pages(award: str, body: StartPages, who: dict = Depends(person)):
        with errors():
            try:
                library.add_start_pages(store, who["id"], award_id(award), body.version, body.text)
            except library.Changed as exc:
                return changed(who, exc)
            return collecting.award(store, who["id"], award)

    @app.get("/api/collections/{job_id}")
    def get_collection(job_id: str, who: dict = Depends(person)):
        with errors(needs_jobs=True):
            return collecting.outcome(jobs, who["id"], known(job_id))

    @app.get("/api/reviews/{review_id}/websites.csv")
    def review_websites(review_id: str, who: dict = Depends(person)):
        with errors():
            name, text = reviews.websites_csv(store, who["id"], known(review_id))
        return Response(text, media_type="text/csv; charset=utf-8",
                        headers={"content-disposition": f'attachment; filename="{name}"'})
