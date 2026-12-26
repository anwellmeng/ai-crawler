"""The hosted app's private storage against a real Postgres: two people who try to reach each
other's rows. Skipped without TEST_DATABASE_URL (see docs/WEB.md). Each class gets its own database."""

import os
import shutil
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from author_crawler.web import migrate as migrate_module  # noqa: E402
from author_crawler.web.migrate import MigrationError, migrate  # noqa: E402
from author_crawler.web.store import Store  # noqa: E402

URL = os.environ.get("TEST_DATABASE_URL", "")
DENIED = (psycopg.errors.InsufficientPrivilege,)
REFUSED = (psycopg.errors.InsufficientPrivilege, psycopg.errors.ForeignKeyViolation)


UNREADABLE = ("sessions", "job_queue", "export_digests")      # nothing granted: reached only through narrow functions
SHARED = ("award_versions", "blocks", "block_changes")   # everyone signed in reads the same rows; test_web_collect.py, test_web_blocks.py


@unittest.skipUnless(URL, "TEST_DATABASE_URL is not set")
class Base(unittest.TestCase):
    migrated = True

    @classmethod
    def setUpClass(cls):
        name = "test_" + uuid.uuid4().hex[:12]
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
        cls.addClassCleanup(cls._drop, name)
        cls.url = make_conninfo(**{**conninfo_to_dict(URL), "dbname": name})
        if cls.migrated:
            migrate(cls.url)

    @staticmethod
    def _drop(name):
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')

    def owner(self):
        return psycopg.connect(self.url, autocommit=True)


class TestPrivacy(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # As deployed: a login of its own that is only a member of crawler_app.
        login, password = "test_web_" + uuid.uuid4().hex[:12], uuid.uuid4().hex + "Aa1"
        with psycopg.connect(cls.url, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE crawler_app")
            # Not every administrator may act as a role it made (Neon's may not); these tests do.
            conn.execute("GRANT crawler_app TO CURRENT_USER WITH SET TRUE")
        cls.addClassCleanup(cls._drop_role, login)
        cls.login_url = make_conninfo(**{**conninfo_to_dict(cls.url), "user": login, "password": password})
        cls.store = Store(cls.login_url)
        cls.a, cls.b = uuid.uuid4(), uuid.uuid4()
        with psycopg.connect(cls.url, autocommit=True) as conn:
            for user, email in ((cls.a, "ann@people.example"), (cls.b, "ben@people.example")):
                conn.execute("INSERT INTO app.users (id, email) VALUES (%s, %s)", (user, email))
        cls.site_a, cls.result_a, cls.run_a = cls.fill(cls.a)
        cls.site_b, cls.result_b, cls.run_b = cls.fill(cls.b)

    @staticmethod
    def _drop_role(login):
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f"DROP ROLE {login}")

    @classmethod
    def fill(cls, user):
        run = uuid.uuid4()
        with cls.store.as_user(user) as conn:
            site = conn.execute("INSERT INTO app.sites (owner_id, page_key, url) VALUES (%s, 'jane.example', "
                                "'https://jane.example') RETURNING id", (user,)).fetchone()["id"]
            result = conn.execute("INSERT INTO app.site_results (owner_id, site_id, crawled_at, analyzed_at, author_emails) "
                                  "VALUES (%s, %s, now(), now(), 'jane@jane.example') RETURNING id", (user, site)).fetchone()["id"]
            conn.execute("INSERT INTO app.runs (owner_id, id, file_name, state) VALUES (%s, %s, 'list.csv', 'finished')", (user, run))
            conn.execute("INSERT INTO app.run_sites (owner_id, run_id, site_id, position, result_id) VALUES (%s, %s, %s, 0, %s)",
                         (user, run, site, result))
        return site, result, run

    def tables(self):
        with self.owner() as conn:
            return [r[0] for r in conn.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'app' AND c.relkind IN ('r', 'p') ORDER BY 1")]

    def readable(self):
        """All but those the app reaches only through functions."""
        return [t for t in self.tables() if t not in UNREADABLE]

    def test_the_app_cannot_read_the_queue(self):
        for sql in ("SELECT * FROM app.job_queue", "UPDATE app.job_queue SET slot = NULL", "DELETE FROM app.job_queue"):
            with self.subTest(sql), self.assertRaises(DENIED), self.store.as_user(self.a) as conn:
                conn.execute(sql)

    def test_the_app_cannot_read_sessions(self):
        for sql in ("SELECT * FROM app.sessions", "DELETE FROM app.sessions",
                    "INSERT INTO app.sessions (token_hash, owner_id, expires_at) SELECT 'x', app.current_user_id(), now()"):
            with self.subTest(sql), self.assertRaises(DENIED), self.store.as_user(self.a) as conn:
                conn.execute(sql)

    def test_the_same_site_can_belong_to_both(self):
        for user in (self.a, self.b):
            with self.store.as_user(user) as conn:
                rows = conn.execute("SELECT owner_id FROM app.sites").fetchall()
            self.assertEqual([r["owner_id"] for r in rows], [user])

    def test_every_table_is_protected(self):
        """Also the ones added later: a new table without a policy fails here."""
        with self.owner() as conn:
            for table in self.tables():
                with self.subTest(table):
                    enabled, forced = conn.execute(
                        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = %s::regclass", (f"app.{table}",)).fetchone()
                    self.assertTrue(enabled)
                    # Forced: also for the tables' owner. Not where sign-in must look before anyone is signed in.
                    self.assertEqual(forced, table not in ("users", "sessions", "job_queue"))
                    policies = conn.execute("SELECT qual, with_check FROM pg_policies WHERE schemaname = 'app' AND tablename = %s", (table,)).fetchall()
                    self.assertTrue(policies)
                    for qual, check in policies:
                        self.assertIn("current_user_id()", qual or check)

    def test_exported_fingerprints_only_through_the_two_functions(self):
        """Not even the functions' owner reaches them with nobody signed in; the app never reads them."""
        with self.owner() as conn:
            conn.execute("SET ROLE crawler_app")
            for sql in ("SELECT app.known_digests(ARRAY[sha256('x')])", "SELECT app.add_digests(ARRAY[sha256('x')])"):
                with self.subTest(sql), self.assertRaises(DENIED):
                    conn.execute(sql)
        with self.store.as_user(self.a) as conn:
            conn.execute("SELECT app.add_digests(ARRAY[sha256('x'), sha256('x')])")
            self.assertEqual(len(conn.execute("SELECT app.known_digests(ARRAY[sha256('x'), sha256('y')]) AS d").fetchall()), 1)
            with self.assertRaises(psycopg.errors.CheckViolation):
                conn.execute("SELECT app.add_digests(ARRAY['short'::bytea])")
        with self.store.as_user(self.b) as conn, self.assertRaises(psycopg.errors.ProgramLimitExceeded):
            conn.execute("SELECT app.known_digests(array_fill(sha256('x'), ARRAY[50001]))")
        with self.owner() as conn:
            conn.execute("DELETE FROM app.export_digests")

    def test_nobody_sees_anothers_rows_in_any_table(self):
        with self.store.as_user(self.b) as conn:
            for table in self.readable():
                if table in SHARED:
                    continue
                column = "id" if table == "users" else "owner_id"
                with self.subTest(table):
                    self.assertEqual(conn.execute(f"SELECT count(*) AS n FROM app.{table} WHERE {column} <> %s", (self.b,)).fetchone()["n"], 0)

    def test_changing_or_deleting_anothers_rows_does_nothing(self):
        with self.store.as_user(self.b) as conn:
            self.assertEqual(conn.execute("UPDATE app.runs SET name = 'mine' WHERE id = %s", (self.run_a,)).rowcount, 0)
            self.assertEqual(conn.execute("DELETE FROM app.sites WHERE id = %s AND owner_id = %s", (self.site_a, self.a)).rowcount, 0)
        with self.store.as_user(self.a) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM app.runs").fetchone()["name"])

    def test_nothing_can_be_written_in_anothers_name(self):
        with self.assertRaises(DENIED), self.store.as_user(self.b) as conn:
            conn.execute("INSERT INTO app.sites (owner_id, page_key, url) VALUES (%s, 'x.example', 'https://x.example')", (self.a,))
        with self.assertRaises(DENIED), self.store.as_user(self.b) as conn:
            conn.execute("UPDATE app.sites SET owner_id = %s", (self.a,))

    def test_a_row_cannot_point_at_anothers_row(self):
        for name, sql, values in (
            ("site", "INSERT INTO app.site_results (owner_id, site_id, crawled_at, analyzed_at) VALUES (%s, %s, now(), now())", (self.b, self.site_a)),
            ("run", "INSERT INTO app.run_sites (owner_id, run_id, site_id, position) VALUES (%s, %s, %s, 1)", (self.b, self.run_a, self.site_b)),
            ("result", "UPDATE app.run_sites SET result_id = %s WHERE owner_id = %s", (self.result_a, self.b)),
        ):
            with self.subTest(name), self.assertRaises(REFUSED), self.store.as_user(self.b) as conn:
                conn.execute(sql, values)

    def test_a_run_cannot_show_the_result_of_another_site(self):
        with self.assertRaises(psycopg.errors.ForeignKeyViolation), self.store.as_user(self.a) as conn:
            other = conn.execute("INSERT INTO app.sites (owner_id, page_key, url) VALUES (%s, 'other.example', 'https://other.example') "
                                 "RETURNING id", (self.a,)).fetchone()["id"]
            conn.execute("INSERT INTO app.run_sites (owner_id, run_id, site_id, position, result_id) VALUES (%s, %s, %s, 1, %s)",
                         (self.a, self.run_a, other, self.result_a))

    def test_results_are_never_edited(self):
        with self.assertRaises(DENIED), self.store.as_user(self.a) as conn:
            conn.execute("UPDATE app.site_results SET author_emails = 'other@jane.example'")

    def test_no_user_no_rows(self):
        with self.owner() as conn, conn.transaction():
            conn.execute("SET LOCAL ROLE crawler_app")
            for table in self.readable():
                with self.subTest(table):
                    self.assertEqual(conn.execute(f"SELECT count(*) FROM app.{table}").fetchone()[0], 0)

    def test_the_user_does_not_leak_into_the_next_transaction(self):
        with self.owner() as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('app.user_id', %s, true)", (str(self.a),))
            with conn.transaction():
                conn.execute("SET LOCAL ROLE crawler_app")
                self.assertEqual(conn.execute("SELECT count(*) FROM app.sites").fetchone()[0], 0)

    def test_the_app_cannot_change_who_the_people_are(self):
        for sql in ("UPDATE app.users SET email = 'x@people.example'", "DELETE FROM app.users",
                    "INSERT INTO app.users (email) VALUES ('fourth@people.example')",
                    "CREATE TABLE app.extra (id int)", "CREATE TABLE public.extra (id int)",
                    "ALTER TABLE app.sites DISABLE ROW LEVEL SECURITY"):
            with self.subTest(sql), self.assertRaises(DENIED), self.store.as_user(self.a) as conn:
                conn.execute(sql)

    def test_the_apps_login_is_held_to_the_rules_without_the_store(self):
        with psycopg.connect(self.login_url, autocommit=True) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM app.sites").fetchone()[0], 0)
            for sql in ("SELECT * FROM public.schema_migrations", "SET ROLE neondb_owner", "SET ROLE postgres",
                        "INSERT INTO app.users (email) VALUES ('fourth@people.example')"):
                with self.subTest(sql), self.assertRaises((*DENIED, psycopg.errors.InvalidParameterValue)):
                    conn.execute(sql)

    def test_the_role_has_no_special_powers(self):
        with self.owner() as conn:
            row = conn.execute("SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolcanlogin FROM pg_roles WHERE rolname = 'crawler_app'").fetchone()
        self.assertEqual(row, (False,) * 5)

    def test_an_error_rolls_everything_back(self):
        with self.assertRaises(RuntimeError), self.store.as_user(self.a) as conn:
            conn.execute("UPDATE app.runs SET name = 'half done'")
            raise RuntimeError("stop")
        with self.store.as_user(self.a) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM app.runs").fetchone()["name"])

    def test_not_analysed_and_nothing_found_stay_different(self):
        with self.store.as_user(self.a) as conn:
            self.assertIsNone(conn.execute("SELECT author_emails FROM app.sites WHERE id = %s", (self.site_a,)).fetchone()["author_emails"])
            conn.execute("UPDATE app.sites SET author_emails = '' WHERE id = %s", (self.site_a,))
            self.assertEqual(conn.execute("SELECT author_emails FROM app.sites WHERE id = %s", (self.site_a,)).fetchone()["author_emails"], "")
            conn.execute("UPDATE app.sites SET author_emails = NULL WHERE id = %s", (self.site_a,))


class TestMigrations(Base):
    migrated = False

    def folder(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        for f in migrate_module.MIGRATIONS.glob("*.sql"):
            shutil.copy(f, folder)
        return folder

    def test_1_two_at_once_apply_each_once(self):
        done, errors = [], []

        def go():
            try:
                done.append(migrate(self.url))
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=go) for _ in range(3)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(errors, [])
        applied = [v for d in done for v in d]
        self.assertTrue(applied)
        self.assertEqual(len(applied), len(set(applied)))
        self.assertEqual(migrate(self.url), [])

    def test_2_a_changed_file_is_refused(self):
        folder = self.folder()
        first = sorted(folder.glob("*.sql"))[0]
        first.write_text(first.read_text() + "\n-- edited later\n")
        with patch.object(migrate_module, "MIGRATIONS", folder), self.assertRaises(MigrationError):
            migrate(self.url)

    def test_3_older_code_refuses_a_newer_database(self):
        folder = self.folder()
        (folder / "9999_future.sql").write_text("CREATE TABLE app.future (id int);")
        with patch.object(migrate_module, "MIGRATIONS", folder):
            self.assertEqual(len(migrate(self.url)), 1)
        with self.assertRaises(MigrationError):
            migrate(self.url)

    def test_4_a_failing_migration_leaves_nothing_behind(self):
        with self.owner() as conn:
            conn.execute("DELETE FROM public.schema_migrations WHERE version LIKE '9999%'")
        folder = self.folder()
        (folder / "9998_broken.sql").write_text("CREATE TABLE app.half (id int); SELECT 1/0;")
        with patch.object(migrate_module, "MIGRATIONS", folder), self.assertRaises(Exception):
            migrate(self.url)
        with self.owner() as conn:
            self.assertIsNone(conn.execute("SELECT to_regclass('app.half')").fetchone()[0])


class TestErrors(unittest.TestCase):
    def test_a_failed_connection_does_not_show_the_password(self):
        with self.assertRaises(Exception) as caught, \
                Store("postgresql://someone:s3cret-pw@127.0.0.1:1/none").as_user(uuid.uuid4()):
            pass
        self.assertNotIn("s3cret-pw", str(caught.exception) + repr(caught.exception))
