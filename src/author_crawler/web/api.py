"""The web service: sign-in, settings, each person's Claude key, and the page.

Every /api route needs a session, and reaches the database as that person only
(store.as_user). Logs say why a sign-in was refused, never who tried, and nothing
a person typed is echoed back or logged.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import uuid
import zoneinfo
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictInt

from .. import awards
from . import auth, award_routes, block_routes, cleanup, export_routes, internal, screens, upload
from .jobs import Conflict, NotFound
from .keys import SecretManagerError
from .keys import check_key as ask_anthropic

logger = logging.getLogger(__name__)

STATIC = Path(__file__).resolve().parent / "static"
APP = STATIC / "app"          # the built page (npm run build in webui/); not in git
MAX_BODY = 64 * 1024
MAX_START_BODY = 4 * 1024 * 1024   # a start can name thousands of websites
MAX_LABELS_BODY = 2 * 1024 * 1024  # corrections name every link of every sampled page
MAX_REMOVE_BODY = 2 * 1024 * 1024  # thousands of entries to take off the do-not-email list
_UPLOAD_PATH = "/api/reviews"
_DISCOVERY_PATH = "/api/discoveries/"  # one discovery: its answers and corrections
_IMPORT_PATH = "/api/awards/import"    # an award file
_BLOCKS_IMPORT_PATH = "/api/blocks/import"  # a file of addresses not to email
_BLOCKS_REMOVE_PATH = "/api/blocks/remove"
# Acting on a search's results: thousands of addresses or websites at once.
_CHOICES_PATH = re.compile(r"/api/runs/[^/]+/(exclusions|retry|refresh|pass-preview|export-preview)")
_ASSETS = "/static/app/assets/"    # the page's scripts and styles, named after their contents
WATCHDOG_PATH = "/internal/watchdog"
CLEANUP_PATH = "/internal/cleanup"
SESSION_COOKIE = "__Host-session"
SIGNIN_COOKIE = "__Host-signin"
SESSION_LIFETIME = timedelta(days=14)
_COOKIE = {"secure": True, "httponly": True, "samesite": "lax", "path": "/"}
_HEADERS = {
    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                               "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "permissions-policy": "camera=(), geolocation=(), microphone=(), payment=(), usb=()",
}
_FIELDS = {"key", "reuse_days", "time_zone"}


class Settings(BaseModel):
    reuse_days: StrictInt
    time_zone: str


class NewKey(BaseModel):
    key: str


class _Guard:
    """Around every request, before a route sees it: the headers on every reply, a
    small body limit, and no change to anything unless our own page asked. The
    containers' routes have no cookie: a genuine token instead, and their own limits."""

    def __init__(self, app, origin: str, jobs=None, signed_in=None) -> None:
        """signed_in(scope) -> bool: asked before a large body is read."""
        self.app, self.origin, self.jobs, self.signed_in = app, origin, jobs, signed_in

    def _forged(self, method: str, headers: dict) -> bool:
        if method in ("GET", "HEAD"):
            return False
        if headers.get(b"x-requested-with") != b"author-crawler":
            return True  # another site can't add a header without being let in
        origin = headers.get(b"origin")
        if origin is not None:
            return origin.decode("latin-1") != self.origin
        return headers.get(b"sec-fetch-site", b"same-origin") != b"same-origin"

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False
        static = scope["path"].startswith("/static/")
        asset = scope["path"].startswith(_ASSETS)

        async def add_headers(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                if asset and message["status"] in (200, 304):
                    extra = dict(_HEADERS, **{"cache-control": "public, max-age=31536000, immutable"})
                else:
                    extra = dict(_HEADERS, **({} if static and not asset else {"cache-control": "no-store"}))
                kept = [(k, v) for k, v in message.get("headers", []) if k.decode("latin-1") not in extra]
                message = {**message, "headers": kept + [(k.encode(), v.encode()) for k, v in extra.items()]}
            await send(message)

        async def refuse(status: int, detail: str):
            await JSONResponse({"detail": detail}, status)(scope, receive, add_headers)

        headers = dict(scope["headers"])
        limit, too_large = MAX_BODY, "body too large"
        if self.jobs is not None and scope["path"].startswith(internal.PREFIX):
            # Before the body is read or the database asked: strangers cost nothing.
            limit = internal.admit(self.jobs, scope["path"], headers.get(b"authorization", b"").decode("latin-1"))
            if limit is None:
                return await refuse(401, "not authorized")
        # The watchdog and the clean-up are machines with tokens of their own, and use no cookie.
        elif scope["path"] not in (WATCHDOG_PATH, CLEANUP_PATH) and self._forged(scope["method"], headers):
            return await refuse(403, "request not allowed")
        elif scope["method"] == "POST" and (scope["path"].startswith((_UPLOAD_PATH, _DISCOVERY_PATH))
                                            or scope["path"] in (_IMPORT_PATH, _BLOCKS_IMPORT_PATH,
                                                                 _BLOCKS_REMOVE_PATH)
                                            or _CHOICES_PATH.fullmatch(scope["path"])):
            try:
                known = await asyncio.to_thread(self.signed_in, scope)
            except psycopg.Error:
                return await refuse(503, "the database is unavailable; try again")
            if not known:
                return await refuse(401, "not signed in")
            if scope["path"] == _IMPORT_PATH:
                limit, too_large = awards.MAX_FILE_BYTES, "That file is too big to be an award."
            elif scope["path"] in (_UPLOAD_PATH, _BLOCKS_IMPORT_PATH):
                limit, too_large = upload.MAX_UPLOAD, "That file is larger than 5 MB."
            elif scope["path"] == _BLOCKS_REMOVE_PATH:
                limit = MAX_REMOVE_BODY
            elif scope["path"].startswith((_UPLOAD_PATH, "/api/runs/")):
                limit = MAX_START_BODY
            else:
                limit = MAX_LABELS_BODY
        length = headers.get(b"content-length", b"")
        if length.isdigit() and int(length) > limit:
            return await refuse(413, too_large)
        body = bytearray()
        while True:  # counted as it arrives: the length header may be missing or wrong
            message = await receive()
            if message["type"] != "http.request":
                return
            body += message.get("body", b"")
            if len(body) > limit:
                return await refuse(413, too_large)
            if not message.get("more_body"):
                break
        replay = [{"type": "http.request", "body": bytes(body), "more_body": False}]

        async def again():
            return replay.pop() if replay else await receive()

        try:
            await self.app(scope, again, add_headers)
        except Exception as exc:  # no traceback: it can hold what a person sent
            logger.error("request failed: %s", type(exc).__name__)
            if not started:
                await refuse(500, "something went wrong")


def create_app(*, store, google, keys, cookie_secret: str, base_url: str,
               check_key=ask_anthropic, jobs=None, watchdog_caller=None,
               export_key: str | None = None, cleanup_caller=None) -> FastAPI:
    """store: web.store.Store. google: auth.Google. keys: keys.SecretManager.
    jobs: jobs.Jobs; without it nothing can be started. watchdog_caller: says
    whether an Authorization header is the watchdog's (launch.google_caller).
    export_key: of the exported addresses' fingerprints; without it nothing is exported.
    cleanup_caller: as watchdog_caller, for the daily clean-up."""
    if len(cookie_secret or "") < 32:
        raise ValueError("the cookie secret must be at least 32 characters")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def signed_in(scope) -> bool:
        hashed = session_hash(Request(scope))
        return bool(hashed) and store.session_user(hashed) is not None

    app.add_middleware(_Guard, origin=base_url.rstrip("/"), jobs=jobs, signed_in=signed_in)

    @app.exception_handler(RequestValidationError)
    def invalid(request: Request, exc: RequestValidationError):
        # FastAPI's own reply repeats what was sent, which may be a key.
        fields = sorted({part for error in exc.errors() for part in error["loc"] if part in _FIELDS})
        return JSONResponse({"detail": "invalid input", "fields": fields}, 422)

    @app.exception_handler(psycopg.OperationalError)
    def unavailable(request: Request, exc: psycopg.OperationalError):
        logger.error("database unavailable")
        return JSONResponse({"detail": "the database is unavailable; try again"}, 503)

    # ── Signing in ────────────────────────────────────────────────────────────

    def session_hash(request: Request) -> str | None:
        """What the database knows the browser's session by; None, without asking
        it, unless we signed the cookie."""
        token = auth.read_session(cookie_secret, request.cookies.get(SESSION_COOKIE, ""))
        return auth.token_hash(token) if token else None

    @app.get("/auth/start")
    def start():
        cookie, state, nonce, challenge = auth.new_signin(cookie_secret)
        reply = RedirectResponse(google.authorize_url(state, nonce, challenge), 303)
        reply.set_cookie(SIGNIN_COOKIE, cookie, max_age=auth.SIGNIN_SECONDS, **_COOKIE)
        return reply

    async def sign_in(request: Request) -> str:
        """A new session's token, or SignInRefused."""
        signin = auth.read_signin(cookie_secret, request.cookies.get(SIGNIN_COOKIE, ""))
        if signin is None:
            raise auth.SignInRefused("no sign-in cookie, or an old or altered one")
        state = request.query_params.get("state", "")
        if not hmac.compare_digest(state.encode(), signin["state"].encode()):
            raise auth.SignInRefused("wrong state")
        code = request.query_params.get("code")
        if not code:
            raise auth.SignInRefused("Google sent no code")
        who = await google.exchange(code, signin["verifier"], signin["nonce"])
        token = auth.new_token()
        if await asyncio.to_thread(store.sign_in, who.sub, who.email, who.name,
                                   auth.token_hash(token), SESSION_LIFETIME) is None:
            raise auth.SignInRefused("not an approved account")
        old = session_hash(request)
        if old:  # replaced in this browser, so nobody should hold it any more
            try:
                await asyncio.to_thread(store.end_session, old)
            except psycopg.Error as exc:  # the new session stands
                logger.error("old session not ended: %s", type(exc).__name__)
        return token

    @app.get("/auth/callback")
    async def callback(request: Request):
        token = None
        try:
            token = await sign_in(request)
        except auth.SignInRefused as exc:
            logger.warning("sign-in refused: %s", exc)
        except Exception as exc:
            logger.error("sign-in failed: %s", type(exc).__name__)
        reply = RedirectResponse("/" if token else "/?signin=refused", 303)
        reply.delete_cookie(SIGNIN_COOKIE, **_COOKIE)
        if token:
            reply.set_cookie(SESSION_COOKIE, auth.session_cookie(cookie_secret, token), max_age=int(SESSION_LIFETIME.total_seconds()), **_COOKIE)
        return reply

    @app.post("/auth/logout")
    def logout(request: Request):
        hashed = session_hash(request)
        if hashed:
            store.end_session(hashed)
        reply = Response(status_code=204)
        reply.delete_cookie(SESSION_COOKIE, **_COOKIE)
        return reply

    # ── The signed-in person ──────────────────────────────────────────────────

    def person(request: Request) -> dict:
        hashed = session_hash(request)
        found = store.session_user(hashed) if hashed else None
        if found is None:
            raise HTTPException(401, "not signed in")
        return found

    @app.get("/api/me")
    def me(who: dict = Depends(person)):
        return {"name": who["name"], "email": who["email"]}

    @app.get("/api/settings")
    def settings(who: dict = Depends(person)):
        with store.as_user(who["id"]) as conn:
            row = conn.execute("SELECT reuse_days, time_zone FROM app.user_settings").fetchone()
        return row or {"reuse_days": 180, "time_zone": "UTC"}

    @app.put("/api/settings")
    def save_settings(body: Settings, who: dict = Depends(person)):
        if not 1 <= body.reuse_days <= 3650:
            raise HTTPException(422, "reuse days must be from 1 to 3650")
        if body.time_zone not in zoneinfo.available_timezones():
            raise HTTPException(422, "unknown time zone")
        with store.as_user(who["id"]) as conn:
            conn.execute("INSERT INTO app.user_settings (owner_id, reuse_days, time_zone) VALUES (%s, %s, %s) "
                         "ON CONFLICT (owner_id) DO UPDATE SET reuse_days = excluded.reuse_days, "
                         "time_zone = excluded.time_zone", (who["id"], body.reuse_days, body.time_zone))
        return {"reuse_days": body.reuse_days, "time_zone": body.time_zone}

    # ── Their Claude key ──────────────────────────────────────────────────────

    def key_status(user_id) -> dict:
        with store.as_user(user_id) as conn:
            row = conn.execute("SELECT version, state, set_at FROM app.key_refs").fetchone()
        return {"configured": row is not None, "state": row["state"] if row else None,
                "set_at": row["set_at"].isoformat() if row else None}

    @contextmanager
    def one_key_change(user_id):
        """Two changes to one person's key take turns, on every instance: else one
        could destroy the version the other has just saved."""
        with store.as_user(user_id) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"key:{user_id}",))
            yield

    def replace_key(who: dict, key: str) -> None:
        user_id, slot = who["id"], who["key_slot"]
        with one_key_change(user_id):
            with store.as_user(user_id) as conn:
                row = conn.execute("SELECT version FROM app.key_refs").fetchone()
            version = keys.add(slot, key)
            try:
                with store.as_user(user_id) as conn:
                    conn.execute("INSERT INTO app.key_refs (owner_id, version) VALUES (%s, %s) "
                                 "ON CONFLICT (owner_id) DO UPDATE SET version = excluded.version, "
                                 "state = 'active', set_at = now()", (user_id, version))
            except Exception:
                keys.destroy_all(slot, keep=row["version"] if row else None)
                raise
            try:
                keys.destroy_all(slot, keep=version)
            except SecretManagerError as exc:  # the new key is saved; the next change tries again
                logger.error("old key versions not destroyed: %s", exc)

    def remove_key_of(who: dict) -> None:
        with one_key_change(who["id"]):
            if who["key_slot"]:
                keys.destroy_all(who["key_slot"])  # first: if it fails, the status still says it is there
            with store.as_user(who["id"]) as conn:
                conn.execute("DELETE FROM app.key_refs")

    @app.get("/api/key")
    def get_key(who: dict = Depends(person)):
        return key_status(who["id"])

    @app.put("/api/key")
    async def put_key(body: NewKey, who: dict = Depends(person)):
        key = body.key.strip()
        if not (key.startswith("sk-ant-") and 20 <= len(key) <= 300 and all("!" <= c <= "~" for c in key)):
            raise HTTPException(422, "that doesn't look like a Claude key")
        if not who["key_slot"]:
            raise HTTPException(409, "no place for a key is set up for you")
        verdict = await check_key(key)
        if verdict == "rejected":
            raise HTTPException(422, "Anthropic refused this key")
        if verdict != "ok":
            raise HTTPException(503, "Anthropic couldn't be asked about the key; nothing was stored")
        try:
            await asyncio.to_thread(replace_key, who, key)
        except SecretManagerError as exc:
            logger.error("key not stored: %s", exc)
            raise HTTPException(503, "the key couldn't be stored; try again") from None
        return await asyncio.to_thread(key_status, who["id"])

    @app.delete("/api/key")
    def delete_key(who: dict = Depends(person)):
        try:
            remove_key_of(who)
        except SecretManagerError as exc:
            logger.error("key not removed: %s", exc)
            raise HTTPException(503, "the key couldn't be removed; try again") from None
        return key_status(who["id"])

    # ── Jobs ──────────────────────────────────────────────────────────────────

    def known(text: str) -> uuid.UUID:
        """An id from the address. One that isn't an id is as unknown as anyone else's."""
        try:
            return uuid.UUID(text)
        except ValueError:
            raise HTTPException(404, "not found") from None

    @contextmanager
    def job_errors(needs_jobs: bool = True):
        if jobs is None and needs_jobs:
            raise HTTPException(503, "searches can't be run here yet")
        try:
            yield
        except NotFound:
            raise HTTPException(404, "not found") from None
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None

    def idempotency_key(request: Request) -> str | None:
        key = request.headers.get("idempotency-key")
        if key is not None and not (8 <= len(key) <= 200 and all("!" <= c <= "~" for c in key)):
            raise HTTPException(422, "the Idempotency-Key header must be 8 to 200 characters")
        return key

    @app.post("/api/runs/{run_id}/start")
    def start_run(run_id: str, request: Request, who: dict = Depends(person)):
        key = idempotency_key(request)
        if key is None:
            raise HTTPException(422, "an Idempotency-Key header is needed")
        with job_errors():
            return jobs.start(who["id"], known(run_id), key)

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str, request: Request, who: dict = Depends(person)):
        with job_errors():
            return jobs.resume(who["id"], known(run_id), idempotency_key(request))

    @app.post("/api/runs/{run_id}/retry-charged")
    def retry_charged(run_id: str, request: Request, who: dict = Depends(person)):
        """Their agreement to pay again for the sites whose answer was lost."""
        key = idempotency_key(request)
        if key is None:
            raise HTTPException(422, "an Idempotency-Key header is needed")
        with job_errors():
            return jobs.retry_unknown(who["id"], known(run_id), key)

    @app.post("/api/jobs/{job_id}/stop")
    def stop_job(job_id: str, who: dict = Depends(person)):
        with job_errors():
            return jobs.stop(who["id"], known(job_id))

    @app.get("/api/jobs")
    def list_jobs(active: bool = False, who: dict = Depends(person)):
        return {"jobs": [] if jobs is None else jobs.list(who["id"], active=active)}

    if jobs is not None and watchdog_caller is not None:
        @app.post(WATCHDOG_PATH)
        def watchdog(request: Request):
            if not watchdog_caller(request.headers.get("authorization", "")):
                raise HTTPException(401, "not authorized")
            jobs.sweep()  # a failure answers 500, and Cloud Tasks calls again
            return {"ok": True}

    if jobs is not None and cleanup_caller is not None:
        @app.post(CLEANUP_PATH)
        def clean_up(request: Request):
            if not cleanup_caller(request.headers.get("authorization", "")):
                raise HTTPException(401, "not authorized")
            return {"ok": True, **cleanup.run(jobs)}  # a failure answers 500, to be called again

    if jobs is not None:
        internal.register(app, jobs)

    screens.register(app, store=store, jobs=jobs, person=person, known=known, job_errors=job_errors,
                     idempotency_key=idempotency_key, export_key=export_key)
    award_routes.register(app, store=store, jobs=jobs, person=person, known=known, job_errors=job_errors,
                          idempotency_key=idempotency_key)
    block_routes.register(app, store=store, person=person)
    export_routes.register(app, store=store, person=person, known=known, job_errors=job_errors,
                           key=export_key)

    # ── The page ──────────────────────────────────────────────────────────────

    @app.get("/health")
    def health():
        return {"ok": True}  # no database: a health check must not wake it

    @app.get("/")
    def page():
        built = APP / "index.html"  # without it (tests, a checkout without Node) the plain page
        return FileResponse(built if built.is_file() else STATIC / "page.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
