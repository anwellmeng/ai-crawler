"""Signing in with Google: authorization code flow with PKCE, and the two cookies.

Which accounts are let in is decided by the database (app.sign_in). This module
decides only that Google really says who it is, and that the answer belongs to a
sign-in this browser started.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
_GOOGLE_MAIL = ("gmail.com", "googlemail.com")
_CLOCK_SKEW = 10      # seconds
SIGNIN_SECONDS = 600  # how long a started sign-in stays good


class SignInRefused(Exception):
    """Why, for the log only. Never holds an address, a code or a token."""


@dataclass(frozen=True)
class Identity:
    sub: str
    email: str
    name: str


def _verify_with_google(token: str, audience: str) -> dict:
    """The claims, once Google's signature, the audience and the expiry check out."""
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(token, Request(), audience=audience,
                                        clock_skew_in_seconds=_CLOCK_SKEW)


class Google:
    """http: an httpx.AsyncClient. verify(token, audience) -> claims. Both for tests."""

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, *,
                 http: httpx.AsyncClient | None = None, verify=None) -> None:
        self.client_id = client_id
        self._secret = client_secret
        self.redirect_uri = redirect_uri
        self._http = http
        self._verify = verify or _verify_with_google

    def authorize_url(self, state: str, nonce: str, challenge: str) -> str:
        return AUTH_URL + "?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "response_type": "code", "scope": "openid email profile", "prompt": "select_account",
            "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256"})

    async def _token(self, form: dict) -> str:
        try:
            if self._http is not None:
                reply = await self._http.post(TOKEN_URL, data=form)
            else:
                async with httpx.AsyncClient(timeout=20) as http:
                    reply = await http.post(TOKEN_URL, data=form)
            if reply.status_code != 200:
                raise SignInRefused(f"token exchange: HTTP {reply.status_code}")
            token = reply.json()["id_token"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise SignInRefused(f"token exchange: {type(exc).__name__}") from None
        if not isinstance(token, str):
            raise SignInRefused("token exchange: no ID token")
        return token

    async def exchange(self, code: str, verifier: str, nonce: str) -> Identity:
        token = await self._token({
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "client_id": self.client_id, "client_secret": self._secret,
            "redirect_uri": self.redirect_uri})
        try:  # it may fetch Google's certificates, so not on the event loop
            claims = await asyncio.to_thread(self._verify, token, self.client_id)
        except Exception as exc:  # its message can quote the token
            raise SignInRefused(f"ID token not valid: {type(exc).__name__}") from None
        return self._identity(claims, nonce)

    @staticmethod
    def _identity(claims: dict, nonce: str) -> Identity:
        if claims.get("iss") not in ISSUERS:
            raise SignInRefused("wrong issuer")
        if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
            raise SignInRefused("wrong nonce")
        if claims.get("email_verified") is not True:
            raise SignInRefused("address not verified")
        email = str(claims.get("email", "")).strip().lower()
        sub = str(claims.get("sub") or "")
        domain = email.rpartition("@")[2]
        if not sub or "@" not in email:
            raise SignInRefused("no subject or address")
        # Google vouches for its own mail and for its customers' own domains. For
        # any other address it only once saw that someone could read it.
        if domain not in _GOOGLE_MAIL and str(claims.get("hd", "")).lower() != domain:
            raise SignInRefused("Google is not authoritative for the address")
        return Identity(sub=sub, email=email, name=str(claims.get("name", "")))


# ── Cookies ───────────────────────────────────────────────────────────────────

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign(secret: str, purpose: str, payload: str) -> str:
    """The purpose is signed too, so one cookie's signature is no good on the other."""
    return _b64(hmac.new(secret.encode(), f"{purpose}:{payload}".encode(), hashlib.sha256).digest())


def _signed(secret: str, purpose: str, cookie: str) -> str | None:
    """The part of the cookie we signed for this purpose, else None."""
    payload, _, signature = cookie.rpartition(".")
    if payload and hmac.compare_digest(signature.encode(), _sign(secret, purpose, payload).encode()):
        return payload
    return None


def challenge_for(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode("ascii")).digest())


def new_signin(secret: str) -> tuple[str, str, str, str]:
    """(cookie value, state, nonce, PKCE challenge). The cookie also holds the verifier."""
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    payload = _b64(json.dumps({"state": state, "nonce": nonce, "verifier": verifier,
                               "expires": int(time.time()) + SIGNIN_SECONDS}).encode())
    return f"{payload}.{_sign(secret, 'signin', payload)}", state, nonce, challenge_for(verifier)


def read_signin(secret: str, cookie: str) -> dict | None:
    """state, nonce and verifier of a cookie we signed that hasn't expired, else None."""
    payload = _signed(secret, "signin", cookie)
    if payload is None:
        return None
    data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return data if data["expires"] > time.time() else None


def new_token() -> str:
    """A session token: it goes in the cookie, and only its hash in the database."""
    return secrets.token_urlsafe(32)


def session_cookie(secret: str, token: str) -> str:
    return f"{token}.{_sign(secret, 'session', token)}"


def read_session(secret: str, cookie: str) -> str | None:
    """The token of a session cookie we signed, else None. Checked before the
    database is asked: a made-up cookie mustn't wake it, which costs money."""
    return _signed(secret, "session", cookie)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
