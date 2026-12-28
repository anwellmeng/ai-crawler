"""Bringing the do-not-email list and the fingerprints forward after a restore (web/catch_up.py), between
two real databases. Skipped without TEST_DATABASE_URL."""

import contextlib
import io
import os
import uuid
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from author_crawler.web import catch_up, people  # noqa: E402
from author_crawler.web.migrate import migrate  # noqa: E402
from tests.unit.test_web_store import URL, Base  # noqa: E402


class TestCatchUp(Base):
    """self.url is the database in use now, self.old the state from before the restore."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        name = "test_" + uuid.uuid4().hex[:12]
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
        cls.addClassCleanup(cls._drop, name)
        cls.old = make_conninfo(**{**conninfo_to_dict(URL), "dbname": name})
        migrate(cls.old)

    def setUp(self):
        for url in (self.url, self.old):
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute("TRUNCATE app.blocks, app.block_changes, app.export_digests, app.users CASCADE")
                person = people.add_person(conn, "ann@people.example", "Ann")["id"]
            self.put(url, person, ["both@x.example"], [b"0" * 32])
        self.put(self.old, person, ["later@x.example", "@later.example"], [b"1" * 32, b"2" * 32])
        self.put(self.url, self.person(self.url), ["newest@x.example"], [b"3" * 32])

    def person(self, url):
        with psycopg.connect(url) as conn:
            return conn.execute("SELECT id FROM app.users").fetchone()[0]

    def put(self, url, person, entries, digests):
        with psycopg.connect(url) as conn:
            conn.execute("SELECT set_config('app.user_id', %s, true)", (str(person),))
            conn.execute("SELECT app.change_blocks(%s::text[], '{}')", (entries,))
            conn.execute("SELECT app.add_digests(%s::bytea[])", (digests,))

    def held(self, url):
        with psycopg.connect(url) as conn:
            return ({r[0] for r in conn.execute("SELECT entry FROM app.blocks")},
                    {bytes(r[0])[:1] for r in conn.execute("SELECT digest FROM app.export_digests")})

    def run_it(self, *argv, old=None, new=None):
        out = io.StringIO()
        with patch.dict(os.environ, OLD_DATABASE_URL=old or self.old, MIGRATE_DATABASE_URL=new or self.url), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = catch_up.main(list(argv))
        for private in ("x.example", "later.example", "Ann", "people.example", "postgres"):
            self.assertNotIn(private, out.getvalue())
        return code, out.getvalue()

    def test_what_is_missing_comes_back_and_nothing_goes(self):
        old = self.held(self.old)
        code, said = self.run_it("--dry-run")
        self.assertEqual((code, self.held(self.url)), (0, ({"both@x.example", "newest@x.example"}, {b"0", b"3"})))
        self.assertIn("Would add: 2 do-not-email entries, 2 export fingerprints.", said)
        code, said = self.run_it()
        self.assertEqual(code, 0, said)
        self.assertIn("Nothing is missing now.", said)
        self.assertEqual(self.held(self.url), ({"both@x.example", "newest@x.example", "later@x.example", "@later.example"}, {b"0", b"1", b"2", b"3"}))
        self.assertEqual(self.held(self.old), old)
        self.assertIn("Added: 0", self.run_it()[1])

    def test_more_than_fit_in_one_go(self):
        with patch.object(catch_up, "CHUNK", 1):
            self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(len(self.held(self.url)[0]), 4)

    def test_all_or_nothing(self):
        before = self.held(self.url)
        with psycopg.connect(self.url, autocommit=True) as conn:      # the last step fails
            conn.execute("ALTER TABLE app.export_digests ADD CONSTRAINT full_up CHECK (digest <> decode(repeat('32', 32), 'hex')) NOT VALID")
        try:
            self.assertEqual(self.run_it()[0], 1)
        finally:
            with psycopg.connect(self.url, autocommit=True) as conn:
                conn.execute("ALTER TABLE app.export_digests DROP CONSTRAINT full_up")
        self.assertEqual(self.held(self.url), before)

    def test_a_login_that_sees_nothing_never_says_nothing_is_missing(self):
        login, password = "test_blind_" + uuid.uuid4().hex[:8], uuid.uuid4().hex
        with psycopg.connect(self.old, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE crawler_app")
        try:
            code, said = self.run_it(old=make_conninfo(**{**conninfo_to_dict(self.old), "user": login, "password": password}))
            self.assertEqual(code, 1)
            self.assertIn("can't see every row", said)
        finally:
            with psycopg.connect(self.old, autocommit=True) as conn:
                conn.execute(f"DROP ROLE {login}")

    def test_refusals(self):
        self.assertIn("same database", self.run_it(old=self.url)[1])
        self.assertEqual(self.run_it(old=URL)[0], 1)      # no such tables
        self.assertEqual(self.run_it("--now")[0], 2)
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute("UPDATE app.users SET active = false")
        self.assertIn("no active person", self.run_it()[1])

    def test_a_pooled_address_is_the_same_database(self):
        a, b = "postgresql://u:p@ep-x-1.c.neon.example/d?sslmode=require", "postgresql://v:q@ep-x-1-pooler.c.neon.example:5432/d"
        self.assertEqual(catch_up._where(a), catch_up._where(b))
        self.assertNotEqual(catch_up._where(a), catch_up._where(a.replace("ep-x-1", "ep-x-2")))
