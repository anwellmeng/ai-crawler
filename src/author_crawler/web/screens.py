"""The routes behind the app's screens: lists to review, searches and results."""

from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import results, reviews, upload

MAX_CHOSEN = 5_000

class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seen: str = Field(max_length=100)
    refresh: Literal["none", "all"] | list[str] | None = Field(None, max_length=upload.MAX_SITES)
    ask_again: StrictBool | None = None


class Exclusions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    addresses: list[str] = Field(min_length=1, max_length=MAX_CHOSEN)
    excluded: StrictBool


class Chosen(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urls: list[str] | None = Field(max_length=MAX_CHOSEN)


class Preview(Chosen):
    action: Literal["retry", "refresh"]


class Name(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(max_length=1_000)


def register(app: FastAPI, *, store, jobs, person, known, job_errors, idempotency_key, export_key=None) -> None:
    """person, known, job_errors and idempotency_key are api.create_app's own."""

    @app.post("/api/reviews", status_code=201)
    async def add_review(request: Request, who: dict = Depends(person)):
        data = await request.body()
        try:
            with job_errors(needs_jobs=False):
                return await asyncio.to_thread(reviews.create, store, who["id"], data,
                                               request.headers.get("x-file-name", ""))
        except upload.Unusable as exc:
            return JSONResponse({"detail": exc.message, "unusable": exc.unusable}, 422)
        except upload.Busy:
            raise HTTPException(503, "other files are being read; try again in a moment") from None

    @app.get("/api/reviews")
    def list_reviews(who: dict = Depends(person)):
        return {"reviews": reviews.listing(store, who["id"])}

    @app.get("/api/reviews/{review_id}")
    def get_review(review_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return reviews.get(store, who["id"], known(review_id))

    @app.delete("/api/reviews/{review_id}")
    def delete_review(review_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            reviews.delete(store, who["id"], known(review_id))
        return Response(status_code=204)

    @app.post("/api/reviews/{review_id}/start", status_code=201)
    def start_review(review_id: str, body: Start, request: Request, who: dict = Depends(person)):
        if idempotency_key(request) is None:
            raise HTTPException(422, "an Idempotency-Key header is needed")
        with job_errors():
            try:
                return reviews.start(jobs, who["id"], known(review_id), body.seen, body.refresh, body.ask_again)
            except reviews.Changed as exc:
                return JSONResponse({"detail": str(exc), "review": exc.review}, 409)
            except reviews.Incomplete as exc:
                raise HTTPException(422, str(exc)) from None

    @app.get("/api/runs")
    def list_runs(limit: int = 20, who: dict = Depends(person)):
        return {"runs": results.runs(store, who["id"], limit=min(max(limit, 1), 100))}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return results.run(store, who["id"], known(run_id))

    @app.patch("/api/runs/{run_id}")
    def rename_run(run_id: str, body: Name, who: dict = Depends(person)):
        try:
            with job_errors(needs_jobs=False):
                return results.rename(store, who["id"], known(run_id), body.name)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/runs/{run_id}/results")
    def get_results(run_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return results.results(store, who["id"], known(run_id), export_key)

    @app.get("/api/runs/{run_id}/refused.csv")
    def refused_websites(run_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            name, text = results.refused_csv(store, who["id"], known(run_id))
        return Response(text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/api/runs/{run_id}/exclusions")
    def set_exclusions(run_id: str, body: Exclusions, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return results.set_excluded(store, who["id"], known(run_id), body.addresses, body.excluded)

    @app.post("/api/runs/{run_id}/pass-preview")
    def pass_preview(run_id: str, body: Preview, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return results.pass_preview(store, who["id"], known(run_id), body.action, body.urls)

    def passing(action: str):
        def route(run_id: str, body: Chosen, request: Request, who: dict = Depends(person)):
            key = idempotency_key(request)
            if key is None:
                raise HTTPException(422, "an Idempotency-Key header is needed")
            with job_errors():
                return getattr(jobs, action)(who["id"], known(run_id), body.urls, key)
        return route

    for action in ("retry", "refresh"):
        app.post(f"/api/runs/{{run_id}}/{action}", status_code=201)(passing(action))
