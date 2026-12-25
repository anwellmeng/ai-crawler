"""The hosted app's only way into the database: as one person, in one transaction.

Row security (web/migrations) shows that person their own rows and nothing else.
`_as_app` is the one place a connection is used, so no query runs outside the web
side's role. The other methods are for what happens before anyone is known.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import timedelta
from typing import Iterator
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

_RETRY_PAUSE = 1.0  # seconds before the second try: a sleeping database takes a moment


class Store:
    def __init__(self, url: str) -> None:
        self._url = url

    def _connect(self) -> psycopg.Connection:
        """One retry, here only: after a statement has run, trying again could do it twice."""
        for attempt in (1, 2):
            try:
                return psycopg.connect(self._url, autocommit=True, connect_timeout=15,
                                       row_factory=dict_row,
                                       prepare_threshold=None)  # works behind a transaction pooler
            except psycopg.OperationalError:
                if attempt == 1:
                    time.sleep(_RETRY_PAUSE)
            except psycopg.Error:  # a URL that can't be read
                break
        # From None: what psycopg says can quote the URL, password and all.
        raise psycopg.OperationalError("could not connect to the database") from None

    @contextmanager
    def _as_app(self, user_id: UUID | None) -> Iterator[psycopg.Connection]:
        conn = self._connect()
        try:
            with conn.transaction():
                # Both last until the transaction ends, so nothing carries over in a pool.
                if user_id is not None:
                    conn.execute("SELECT set_config('app.user_id', %s, true)", (str(user_id),))
                # Even an owner's login is held to the policies. If this fails, so does the call.
                conn.execute("SET LOCAL ROLE crawler_app")
                yield conn
        finally:
            conn.close()

    @contextmanager
    def as_user(self, user_id: UUID) -> Iterator[psycopg.Connection]:
        """A connection that sees and changes only this person's rows. Committed at
        the end of the block, rolled back if it raises; commit() inside it is refused."""
        if not isinstance(user_id, UUID):
            raise TypeError("user_id must be a UUID")
        with self._as_app(user_id) as conn:
            yield conn

    @contextmanager
    def as_service(self) -> Iterator[psycopg.Connection]:
        """A connection with nobody set, which sees no rows: only for the functions
        that say which person's job is next (web/jobs.py)."""
        with self._as_app(None) as conn:
            yield conn

    def sign_in(self, sub: str, email: str, name: str, token_hash: str,
                lifetime: timedelta) -> UUID | None:
        """A new session for an approved account, and whose; None for anyone else."""
        with self._as_app(None) as conn:
            return conn.execute("SELECT app.sign_in(%s, %s, %s, %s, %s) AS id",
                                (sub, email, name, token_hash, lifetime)).fetchone()["id"]

    def session_user(self, token_hash: str) -> dict | None:
        """id, email, name and key_slot of the session's person, or None."""
        with self._as_app(None) as conn:
            return conn.execute("SELECT * FROM app.session_user(%s)", (token_hash,)).fetchone()

    def end_session(self, token_hash: str) -> None:
        with self._as_app(None) as conn:
            conn.execute("SELECT app.end_session(%s)", (token_hash,))
