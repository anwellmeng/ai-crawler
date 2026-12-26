"""The routes of the shared do-not-email list."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import blocks, upload
from .common import Unprocessable

MAX_TEXT = 20_000
MAX_REMOVED = 5_000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Add(_Body):
    text: str = Field(max_length=MAX_TEXT)


class Remove(_Body):
    entries: list[str] = Field(min_length=1, max_length=MAX_REMOVED)


def register(app: FastAPI, *, store, person) -> None:
    """person is api.create_app's own."""

    @contextmanager
    def errors():
        try:
            yield
        except Unprocessable as exc:
            raise HTTPException(422, str(exc)) from None
        except upload.Unusable as exc:
            raise HTTPException(422, exc.message) from None
        except upload.Busy:
            raise HTTPException(503, "other files are being read; try again in a moment") from None

    @app.get("/api/blocks")
    def list_blocks(show: str = "", who: dict = Depends(person)):
        return blocks.listing(store, who["id"], show == "1")

    @app.post("/api/blocks")
    def add_blocks(body: Add, who: dict = Depends(person)):
        with errors():
            return blocks.add(store, who["id"], body.text)

    @app.post("/api/blocks/remove")
    def remove_blocks(body: Remove, who: dict = Depends(person)):
        with errors():
            return blocks.remove(store, who["id"], body.entries)

    @app.post("/api/blocks/import")
    async def import_blocks(request: Request, stamp: str | None = None, who: dict = Depends(person)):
        data = await request.body()  # bounded in api.py
        name = upload.safe_name(request.headers.get("x-file-name", ""))

        def act():
            with errors():
                try:
                    if stamp is None:
                        return blocks.preview_file(store, who["id"], data, name)
                    return blocks.add_file(store, who["id"], data, name, stamp)
                except blocks.Changed as exc:
                    return JSONResponse({"detail": str(exc), "preview": exc.preview}, 409)
        return await asyncio.to_thread(act)
