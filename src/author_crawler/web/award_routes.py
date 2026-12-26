"""The routes of the award library, collecting, reviews made from them, and adding an award."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from . import adding, asking, collecting, library, reviews, shelf, upload
from .common import NotFound, Unprocessable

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


class Seen(_Body):
    version: StrictInt = Field(ge=0, le=1_000_000_000)


class Restore(Seen):
    to: StrictInt = Field(ge=0, le=1_000_000_000)


class Reviewed(_Body):
    id: str = _AwardId
    editions: list[str] | None = Field(None, max_length=1_000)


class Review(_Body):
    """Editions of awards, or what one collect job found (of one award, perhaps)."""

    awards: list[Reviewed] | None = Field(None, min_length=1, max_length=collecting.MAX_AWARDS)
    job: str | None = Field(None, max_length=100)
    award: str | None = Field(None, pattern=r"^[a-z0-9_]{1,80}$")


class Discovery(_Body):
    url: str = Field(max_length=asking.MAX_ADDRESS)
    name: str = Field(max_length=500)


class Answer(_Body):
    question_id: str = Field(max_length=100)
    picks: dict[str, StrictInt] | None = Field(None, max_length=asking.ASK_PAGES)
    index: StrictInt | None = None


class Check(_Body):
    revision: StrictInt = Field(ge=0, le=1_000_000_000)
    labels: dict[str, str | None | dict[str, StrictBool]] = Field(max_length=asking.ASK_PAGES)


class Revision(_Body):
    revision: StrictInt = Field(ge=0, le=1_000_000_000)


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
        try:
            now = collecting.award(store, who["id"], exc.award_id)
        except (NotFound, library.Changed):  # it is no longer in the library
            now = None
        return JSONResponse({"detail": str(exc), "award": now}, 409)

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
            try:
                return reviews.from_collections(
                    store, who["id"], chosen=None if body.awards is None else [a.model_dump() for a in body.awards],
                    job_id=None if body.job is None else known(body.job), award_id=body.award)
            except library.Changed as exc:
                return changed(who, exc)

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

    # ── Sharing and history ───────────────────────────────────────────────────

    @app.post("/api/awards/import")
    async def import_award(request: Request, choice: str | None = None, stamp: str | None = None,
                           who: dict = Depends(person)):
        data = await request.body()  # bounded in api.py
        name = upload.safe_name(request.headers.get("x-file-name") or "award.json")

        def act():
            with errors():
                try:
                    if choice is None:
                        return shelf.preview(store, who["id"], data, name)
                    return JSONResponse({"award": shelf.bring_in(store, who["id"], data, name, choice, stamp)}, 201)
                except shelf.Moved as exc:
                    return JSONResponse({"detail": str(exc), "preview": exc.preview}, 409)
        return await asyncio.to_thread(act)

    @app.get("/api/awards/{award}/file")
    def award_file(award: str, who: dict = Depends(person)):
        with errors():
            found = award_id(award)
            text = shelf.file_text(store, who["id"], found)
        return Response(text, media_type="application/json",
                        headers={"content-disposition": f'attachment; filename="{found}.award.json"'})

    @app.get("/api/awards/{award}/versions")
    def award_versions(award: str, who: dict = Depends(person)):
        with errors():
            return shelf.versions(store, who["id"], award_id(award))

    @app.post("/api/awards/{award}/restore")
    def restore_award(award: str, body: Restore, who: dict = Depends(person)):
        with errors():
            try:
                return shelf.restore(store, who["id"], award_id(award), body.version, body.to)
            except library.Changed as exc:
                return changed(who, exc)

    @app.post("/api/awards/{award}/remove")
    def remove_award(award: str, body: Seen, who: dict = Depends(person)):
        with errors():
            try:
                return {"removed": shelf.remove(store, who["id"], award_id(award), body.version)}
            except library.Changed as exc:
                return changed(who, exc)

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

    # ── Adding an award ───────────────────────────────────────────────────────

    def needed_key(request: Request) -> str:
        key = idempotency_key(request)
        if key is None:
            raise HTTPException(422, "an Idempotency-Key header is needed")
        return key

    def current(who: dict, act):
        """act(), or what the discovery holds now when what was said no longer fits it."""
        with errors(needs_jobs=True):
            try:
                return act()
            except adding.Stale as exc:
                return JSONResponse({"detail": str(exc),
                                     "discovery": adding.view(jobs, who["id"], exc.discovery_id)}, 409)

    @app.get("/api/discoveries")
    def list_discoveries(who: dict = Depends(person)):
        with errors(needs_jobs=True):
            return adding.listing(jobs, who["id"])

    @app.post("/api/discoveries", status_code=201)
    def start_discovery(body: Discovery, request: Request, who: dict = Depends(person)):
        key = needed_key(request)
        return current(who, lambda: adding.start(jobs, who["id"], body.url, body.name, key))

    @app.get("/api/discoveries/{discovery_id}")
    def get_discovery(discovery_id: str, who: dict = Depends(person)):
        with errors(needs_jobs=True):
            return adding.view(jobs, who["id"], known(discovery_id))

    @app.post("/api/discoveries/{discovery_id}/answer")
    def answer_discovery(discovery_id: str, body: Answer, request: Request, who: dict = Depends(person)):
        key, found = needed_key(request), known(discovery_id)
        return current(who, lambda: adding.answer(jobs, who["id"], found, body.question_id, body.picks,
                                                  body.index, key))

    @app.post("/api/discoveries/{discovery_id}/check")
    def check_discovery(discovery_id: str, body: Check, request: Request, who: dict = Depends(person)):
        key, found = needed_key(request), known(discovery_id)
        return current(who, lambda: adding.check(jobs, who["id"], found, body.revision, body.labels, key))

    @app.post("/api/discoveries/{discovery_id}/again")
    def retry_discovery(discovery_id: str, request: Request, who: dict = Depends(person)):
        key, found = needed_key(request), known(discovery_id)
        return current(who, lambda: adding.again(jobs, who["id"], found, key))

    @app.post("/api/discoveries/{discovery_id}/save")
    def save_discovery(discovery_id: str, body: Revision, who: dict = Depends(person)):
        found = known(discovery_id)

        def act():
            award = adding.save(jobs, who["id"], found, body.revision)
            return {"award": collecting.award(store, who["id"], award)}
        return current(who, act)

    @app.delete("/api/discoveries/{discovery_id}", status_code=204)
    def discard_discovery(discovery_id: str, who: dict = Depends(person)):
        with errors(needs_jobs=True):
            adding.discard(jobs, who["id"], known(discovery_id))
        return Response(status_code=204)
