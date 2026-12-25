"""The hosted app's only way into the database: as one person, in one transaction.

Row security (web/migrations) shows that person their own rows and nothing else.
`as_user` is the one place a connection is made, so no query can run without it.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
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
    def as_user(self, user_id: UUID) -> Iterator[psycopg.Connection]:
        """A connection that sees and changes only this person's rows. Committed at
        the end of the block, rolled back if it raises; commit() inside it is refused."""
        if not isinstance(user_id, UUID):
            raise TypeError("user_id must be a UUID")
        conn = self._connect()
        try:
            with conn.transaction():
                # Both last until the transaction ends, so nothing carries over in a pool.
                conn.execute("SELECT set_config('app.user_id', %s, true)", (str(user_id),))
                # Even an owner's login is held to the policies. If this fails, so does the call.
                conn.execute("SET LOCAL ROLE crawler_app")
                yield conn
        finally:
            conn.close()
