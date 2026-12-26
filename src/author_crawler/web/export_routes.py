"""The routes that save a search's mailing list and website report."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from . import exports

MAX_SELECTION = 20_000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Selection(_Body):
    selection: list[Annotated[str, Field(max_length=320)]] = Field(max_length=MAX_SELECTION)


class Confirm(_Body):
    preview: str = Field(max_length=100)


def _attachment(name: str, text: str) -> Response:
    return Response(text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def register(app: FastAPI, *, store, person, known, job_errors, key: str | None) -> None:
    """person, known and job_errors are api.create_app's own. key: of the
    fingerprints; without it nothing is exported."""

    @app.post("/api/runs/{run_id}/export-preview")
    def preview(run_id: str, body: Selection, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            exports.require(key)
            return exports.preview(store, who["id"], known(run_id), body.selection, key)

    @app.post("/api/exports")
    def confirm(body: Confirm, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            exports.require(key)
            try:
                status, reply = exports.confirm(store, who["id"], known(body.preview), key)
            except exports.Changed as exc:
                return JSONResponse({"detail": str(exc), "preview": exc.preview}, 409)
        return JSONResponse(reply, status)

    @app.get("/api/exports/{export_id}/file")
    def download(export_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            exports.require(key)
            try:
                name, text = exports.file(store, who["id"], known(export_id), key)
            except exports.Gone as exc:
                raise HTTPException(410, str(exc)) from None
        return _attachment(name, text)

    @app.get("/api/runs/{run_id}/exports")
    def list_exports(run_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return {"exports": exports.listing(store, who["id"], known(run_id))}

    @app.get("/api/runs/{run_id}/report.csv")
    def report(run_id: str, who: dict = Depends(person)):
        with job_errors(needs_jobs=False):
            return _attachment(*exports.report(store, who["id"], known(run_id), key))
