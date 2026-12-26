"""The shared do-not-email list on the web: adding, importing, removing, the history with names, the masked
listing, and the list applied to every result and file. Real routes and a real Postgres; no DNS is asked.
Skipped without TEST_DATABASE_URL."""

import io
import json
import logging
import threading
import uuid
from unittest.mock import patch
from urllib.parse import quote

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
import openpyxl  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler import eligibility, export, mail  # noqa: E402
from author_crawler.web import api, auth, blocks, results, reviews, upload, workspace  # noqa: E402
from tests.unit.test_web_screens import ScreensBase, csv  # noqa: E402

DENIED = (psycopg.errors.InsufficientPrivilege,)


def xlsx(rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class BlocksBase(ScreensBase):
    def setUp(self):
        super().setUp()
        with self.owner() as conn:
            conn.execute("TRUNCATE app.blocks, app.block_changes")      # one database for the whole class
            for user, name in ((self.ann, "Ann"), (self.ben, "Ben")):
                conn.execute("UPDATE app.users SET name = %s WHERE id = %s", (name, user))

    def add(self, text, page=None):
        return (page or self.page).post("/api/blocks", json={"text": text})

    def added(self, text, page=None):
        reply = self.add(text, page)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def remove(self, *entries, page=None):
        reply = (page or self.page).post("/api/blocks/remove", json={"entries": list(entries)})
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def listing(self, page=None, show=True):
        reply = (page or self.page).get("/api/blocks" + ("?show=1" if show else ""))
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def entries(self, page=None):
        return [e["entry"] for e in self.listing(page)["entries"]]

    def send(self, data, name="list.csv", page=None, **query):
        return (page or self.page).post("/api/blocks/import", content=data, params=query,
                                        headers={"X-File-Name": quote(name), "Content-Type": "application/octet-stream"})

    def look(self, data, name="list.csv", page=None):
        reply = self.send(data, name, page)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def stored(self):
        with self.store.as_user(self.ann) as conn:
            return blocks.entries(conn)

    def history_rows(self):
        return self.rows(self.ann, "SELECT change, entries FROM app.block_changes ORDER BY id")


class TestStorage(BlocksBase):
    def test_nobody_writes_but_through_the_function(self):
        self.added("jane@site.example")
        for sql in ("INSERT INTO app.blocks (entry, added_by, added_at) VALUES ('x@site.example', app.current_user_id(), now())",
                    "UPDATE app.blocks SET entry = 'y@site.example'", "DELETE FROM app.blocks",
                    "INSERT INTO app.block_changes (change, entries, changed_by, changed_at) VALUES ('added', ARRAY['x@site.example'], app.current_user_id(), now())",
                    "UPDATE app.block_changes SET change = 'removed'", "DELETE FROM app.block_changes"):
            with self.subTest(sql), self.assertRaises(DENIED), self.store.as_user(self.ann) as conn:
                conn.execute(sql)
        self.assertEqual(self.stored(), {"jane@site.example"})
        self.assertEqual(len(self.history_rows()), 1)

    def test_with_nobody_signed_in(self):
        self.added("jane@site.example")
        with self.store.as_service() as conn:
            with self.assertRaises(Exception):
                blocks.entries(conn)
        with self.store.as_service() as conn:
            self.assertEqual(conn.execute("SELECT count(*) AS n FROM app.block_names()").fetchone()["n"], 0)
        with self.assertRaises(DENIED), self.store.as_service() as conn:
            conn.execute("SELECT * FROM app.change_blocks(ARRAY['x@site.example'], ARRAY[]::text[])")
        self.assertEqual(self.stored(), {"jane@site.example"})

    def test_everyone_reads_the_same_list(self):
        self.added("jane@site.example", self.page)
        self.added("@other.example", self.other)
        for page in (self.page, self.other):
            self.assertEqual(sorted(self.entries(page)), ["@other.example", "jane@site.example"])

    def test_the_table_refuses_what_is_not_an_entry(self):
        for bad in ("Jane@site.example", "no-at-sign", "two@@site.example", "a b@site.example", "x@\nsite.example", "@a"):
            with self.subTest(bad), self.assertRaises(psycopg.Error), self.store.as_user(self.ann) as conn:
                conn.execute("SELECT * FROM app.change_blocks(ARRAY[%s], ARRAY[]::text[])", (bad,))

    def test_one_entry_both_added_and_removed_is_an_error(self):
        with self.assertRaises(psycopg.Error), self.store.as_user(self.ann) as conn:
            conn.execute("SELECT * FROM app.change_blocks(ARRAY['a@site.example'], ARRAY['a@site.example'])")
        self.assertEqual(self.stored(), frozenset())

    def test_names_and_nothing_else(self):
        self.added("jane@site.example")
        with self.store.as_user(self.ben) as conn:
            rows = conn.execute("SELECT * FROM app.block_names()").fetchall()
        self.assertEqual([r["name"] for r in rows], ["Ann"])
        self.assertEqual(set(rows[0]), {"id", "name"})

    def test_at_most_fifty_thousand(self):
        with self.owner() as conn:
            conn.execute("ALTER TABLE app.blocks NO FORCE ROW LEVEL SECURITY")
            conn.execute("INSERT INTO app.blocks (entry, added_at) SELECT 'p' || n || '@many.example', now() FROM generate_series(1, 49999) n")
            conn.execute("ALTER TABLE app.blocks FORCE ROW LEVEL SECURITY")
        self.added("last@site.example")
        reply = self.add("one@site.example two@site.example")
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertIn("50,000", reply.json()["detail"])
        self.assertNotIn("two@site.example", self.stored())

    def test_a_change_waits_for_the_protection_lock(self):
        """Exports (4.3) hold it while they check the list, so no change can land in the middle."""
        self.assertEqual(blocks.LOCK, 781204)
        with self.owner() as holder, holder.transaction():
            holder.execute("SELECT pg_advisory_xact_lock(781204)")
            with self.assertRaises(psycopg.errors.QueryCanceled), self.store.as_user(self.ann) as conn:
                conn.execute("SET LOCAL statement_timeout = '300ms'")
                conn.execute("SELECT * FROM app.change_blocks(ARRAY['x@site.example'], ARRAY[]::text[])")
        self.assertEqual(self.stored(), frozenset())
        self.added("x@site.example")

    def test_two_people_at_the_same_moment(self):
        """The lock makes them one after the other; each history row holds what really changed."""
        go, errors = threading.Barrier(2), []

        def press(page):
            try:
                go.wait(5)
                self.added("same@site.example " + ("ann" if page is self.page else "ben") + "@site.example", page)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=press, args=(p,)) for p in (self.page, self.other)]
        [t.start() for t in threads]
        [t.join(20) for t in threads]
        self.assertEqual(errors, [])
        rows = self.history_rows()
        self.assertEqual(sorted(len(r["entries"]) for r in rows), [1, 2])
        self.assertEqual(sum(r["entries"].count("same@site.example") for r in rows), 1)


class TestAdding(BlocksBase):
    def test_addresses_and_domains_and_again(self):
        made = self.added("Jane@Site.example, @other.example\nbob@site.example")
        self.assertEqual((sorted(made["added"]), made["already"]), (["@other.example", "bob@site.example", "jane@site.example"], 0))
        self.assertTrue(made["list"]["shown"])
        self.assertEqual((made["list"]["addresses"], made["list"]["domains"]), (2, 1))
        again = self.added("jane@site.example new@site.example")
        self.assertEqual((again["added"], again["already"]), (["new@site.example"], 1))
        nothing = self.added("jane@site.example")
        self.assertEqual((nothing["added"], nothing["already"]), ([], 1))
        self.assertEqual([r["change"] for r in self.history_rows()], ["added", "added"])      # nothing new, no history
        self.assertEqual(self.history_rows()[1]["entries"], ["new@site.example"])

    def test_all_of_it_or_nothing(self):
        bad = ["no-at", "x" * 300, "two@@site.example", ".dot@site.example", "five", "six", "seven"]
        reply = self.add("good@site.example " + " ".join(bad))
        self.assertEqual(reply.status_code, 422, reply.text)
        detail = reply.json()["detail"]
        self.assertIn("no-at", detail)
        self.assertNotIn("seven", detail)                     # at most 5 quoted
        self.assertNotIn("x" * 101, detail)                   # each cut to 100
        self.assertEqual(self.stored(), frozenset())
        self.assertEqual(self.add("").status_code, 422)
        self.assertEqual(self.add("x@site.example " * 2_000 + "y").status_code, 422)   # over 20,000 characters

    def test_shared_mail_services_cannot_be_blocked_whole(self):
        for text in ("@gmail.com", "@GMAIL.com", "@hotmail.co.uk", "@co.uk", "@com.au", "ok@site.example @yahoo.com"):
            with self.subTest(text):
                reply = self.add(text)
                self.assertEqual(reply.status_code, 422, reply.text)
        self.assertIn("gmail.com is shared by many people", self.add("@gmail.com").json()["detail"])
        self.assertEqual(self.stored(), frozenset())
        self.assertEqual(self.added("someone@gmail.com @sub.site.co.uk")["added"], ["@sub.site.co.uk", "someone@gmail.com"])

    def test_signed_out_and_from_another_page(self):
        app = api.create_app(store=self.store, google=None, keys=None, cookie_secret="c" * 40, base_url="https://crawler.example", jobs=self.jobs)
        stranger = TestClient(app, base_url="https://crawler.example", headers={"X-Requested-With": "author-crawler"})
        for method, path, body in (("GET", "/api/blocks", None), ("POST", "/api/blocks", {"text": "a@site.example"}),
                                   ("POST", "/api/blocks/remove", {"entries": ["a@site.example"]})):
            with self.subTest(path):
                self.assertEqual(stranger.request(method, path, json=body).status_code, 401)
        self.assertEqual(self.send(b"a@site.example\n", page=stranger).status_code, 401)
        forged = TestClient(app, base_url="https://crawler.example", cookies=self.page.cookies)
        self.assertEqual(forged.post("/api/blocks", json={"text": "a@site.example"}).status_code, 403)
        self.assertEqual(self.stored(), frozenset())


class TestListing(BlocksBase):
    def test_masked_until_asked(self):
        self.added("jane@site.example @other.example", self.other)
        self.added("zed@site.example")
        masked = self.listing(show=False)
        text = json.dumps(masked)
        self.assertNotIn("jane@site.example", text)
        self.assertNotIn("zed@site.example", text)
        self.assertFalse(masked["shown"])
        self.assertEqual({e["entry"] for e in masked["entries"]}, {"j•••@site.example", "z•••@site.example", "@other.example"})
        self.assertEqual((masked["addresses"], masked["domains"]), (2, 1))
        for change in masked["history"]:
            self.assertTrue(all("•••" in e or e.startswith("@") for e in change["entries"]), change)
        full = self.listing()
        self.assertTrue(full["shown"])
        self.assertEqual(full["entries"][0]["entry"], "zed@site.example")      # newest first
        self.assertEqual([e["entry"] for e in full["entries"][1:]], ["@other.example", "jane@site.example"])   # then A to Z
        newest = full["entries"][0]
        self.assertEqual((newest["by"], newest["you"], newest["domain"]), ("Ann", True, False))
        self.assertEqual((full["entries"][1]["by"], full["entries"][1]["you"], full["entries"][1]["domain"]), ("Ben", False, True))
        self.assertEqual([(h["change"], h["count"], h["by"], h["you"]) for h in full["history"]], [("added", 1, "Ann", True), ("added", 2, "Ben", False)])

    def test_a_person_who_has_gone(self):
        self.added("jane@site.example", self.other)
        with self.owner() as conn:
            conn.execute("DELETE FROM app.sessions WHERE owner_id = %s", (self.ben,))
            conn.execute("DELETE FROM app.key_refs WHERE owner_id = %s", (self.ben,))
            conn.execute("UPDATE app.users SET name = NULL WHERE id = %s", (self.ben,))
        shown = self.listing()
        self.assertEqual((shown["entries"][0]["by"], shown["entries"][0]["you"]), (None, False))

    def test_history_is_at_most_fifty_and_twenty_entries_each(self):
        self.added(" ".join(f"p{n}@site.example" for n in range(30)))
        for n in range(55):
            self.added(f"q{n}@site.example")
        history = self.listing()["history"]
        self.assertEqual(len(history), 50)
        oldest = self.listing()["history"]
        self.assertTrue(all(len(h["entries"]) <= 20 for h in oldest))


class TestRemoving(BlocksBase):
    def test_removed_covered_and_gone_already(self):
        self.added("jane@site.example @site.example @news.site.example bob@other.example")
        done = self.remove("jane@site.example", "@news.site.example", "bob@other.example", "never@there.example")
        self.assertEqual(sorted(done["removed"]), ["@news.site.example", "bob@other.example", "jane@site.example"])
        self.assertEqual(sorted(done["covered"]), ["@news.site.example", "jane@site.example"])
        self.assertEqual(self.stored(), {"@site.example"})
        self.assertEqual(self.history_rows()[-1], {"change": "removed", "entries": sorted(done["removed"])})
        again = self.remove("jane@site.example")
        self.assertEqual((again["removed"], len(self.history_rows())), ([], 2))

    def test_how_many(self):
        self.assertEqual(self.page.post("/api/blocks/remove", json={"entries": []}).status_code, 422)
        self.assertEqual(self.page.post("/api/blocks/remove", json={"entries": ["a@site.example"] * 5_001}).status_code, 422)


class TestImport(BlocksBase):
    def test_preview_then_add(self):
        self.added("old@site.example")
        data = ("name,email,notes\nJane,jane@site.example,\nOld,OLD@site.example,\n,@other.example,\n"
                "Gee,someone@gmail.com,@gmail.com\nCo,@co.uk,\n").encode()
        shown = self.look(data, "Opt outs.csv")
        self.assertEqual((shown["file_name"], shown["addresses"], shown["domains"], shown["already"]), ("Opt outs.csv", 2, 1, 1))
        self.assertEqual(sorted(shown["shared"]), ["co.uk", "gmail.com"])
        self.assertEqual(sorted(shown["examples"]), ["@other.example", "jane@site.example", "someone@gmail.com"])
        self.assertEqual(self.stored(), {"old@site.example"})                   # nothing yet
        done = self.send(data, "Opt outs.csv", stamp=shown["stamp"])
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["added"], 3)
        self.assertEqual(self.stored(), {"old@site.example", "jane@site.example", "someone@gmail.com", "@other.example"})

    def test_the_list_changed_since_the_look(self):
        data = b"jane@site.example\nbob@site.example\n"
        shown = self.look(data, "list.txt")
        self.added("bob@site.example", self.other)
        moved = self.send(data, "list.txt", stamp=shown["stamp"])
        self.assertEqual(moved.status_code, 409, moved.text)
        self.assertEqual(moved.json()["detail"], "The list has changed since you looked. Nothing was added. Check the file again.")
        self.assertEqual(moved.json()["preview"]["addresses"], 1)
        self.assertNotIn("jane@site.example", self.stored())
        self.assertEqual(self.send(data, "list.txt", stamp=moved.json()["preview"]["stamp"]).json()["added"], 1)

    def test_a_workbook(self):
        shown = self.look(xlsx([["Who", "Email"], ["Jane", "jane@site.example"], ["Dom", "@other.example"]]), "list.xlsx")
        self.assertEqual((shown["addresses"], shown["domains"]), (1, 1))

    def test_what_is_refused(self):
        for data, name, words in ((b"no addresses here\n", "empty.csv", "empty.csv"), (b"x@site.example", "list.pdf", ".csv"),
                                  (b"PK\x03\x04broken", "broken.xlsx", "broken.xlsx"), (b"\xff\xfe\x00\x00junk", "odd.csv", "odd.csv")):
            with self.subTest(name):
                reply = self.send(data, name)
                self.assertEqual(reply.status_code, 422, reply.text)
                detail = reply.json()["detail"]
                self.assertIn(words, detail)
                self.assertNotIn("/tmp", detail)
                self.assertNotIn("upload-", detail)
        many = "".join(f"p{n}@site.example\n" for n in range(20_001)).encode()
        self.assertEqual(self.send(many, "many.txt").status_code, 422)
        self.assertEqual(self.send(b"x" * (upload.MAX_UPLOAD + 1), "big.csv").status_code, 413)
        self.assertEqual(self.stored(), frozenset())

    def test_a_workbook_made_to_hurt_is_refused_before_it_is_opened(self):
        """upload.py's checks come first: openpyxl would walk a far corner cell by cell."""
        import time
        import zipfile
        real = zipfile.ZipFile(io.BytesIO(xlsx([["email"], ["jane@site.example"]])))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for info in real.infolist():
                data = real.read(info)
                z.writestr(info.filename, data.replace(b'r="A2"', b'r="XFD1048576"') if info.filename.endswith("sheet1.xml") else data)
        began = time.monotonic()
        reply = self.send(out.getvalue(), "far.xlsx")
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertIn("too large", reply.json()["detail"])
        self.assertLess(time.monotonic() - began, 5)

    def test_nothing_new(self):
        self.added("jane@site.example")
        shown = self.look(b"jane@site.example\n@gmail.com\n", "list.txt")
        self.assertEqual((shown["addresses"], shown["domains"], shown["already"], shown["shared"]), (0, 0, 1, ["gmail.com"]))

    def test_nothing_is_logged(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("author_crawler").debug("start")
            self.look(b"secret@hidden.example\n", "Private name.csv")
            self.send(b"nothing", "Other private.csv")
            self.added("typed@hidden.example")
        text = "\n".join(logs.output)
        for word in ("secret@hidden.example", "Private name", "Other private", "typed@hidden.example", "hidden.example"):
            self.assertNotIn(word, text)


class TestApplied(BlocksBase):
    def results_of(self, run):
        reply = self.page.get(f"/api/runs/{run}/results")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def test_every_search_of_everyone(self):
        mine, theirs = self.finish_search("a", "b")["run_id"], None
        self.added("me@a.example", self.other)                 # Ben blocks an address in Ann's search
        found = self.results_of(mine)
        states = {w["url"]: [a["state"] for a in w["addresses"]] for w in found["websites"]}
        self.assertEqual(states, {"https://a.example": ["listed"], "https://b.example": ["eligible"]})
        self.assertEqual(found["counts"]["recipients"]["eligible"], 1)
        self.added("@b.example")
        self.assertEqual([a["state"] for w in self.results_of(mine)["websites"] for a in w["addresses"]], ["listed", "listed"])
        self.remove("me@a.example", "@b.example")
        self.assertEqual([a["state"] for w in self.results_of(mine)["websites"] for a in w["addresses"]], ["eligible", "eligible"])
        del theirs

    def test_a_subdomain_entry_and_a_parent_domain(self):
        run = self.finish_search("news.a")["run_id"]          # me@news.a.example
        self.added("@a.example")
        self.assertEqual(self.results_of(run)["websites"][0]["addresses"][0]["state"], "listed")

    def test_a_block_added_while_mail_servers_are_asked(self):
        run = self.finish_search("a")["run_id"]
        real = mail.check_domains

        def slow(domains):
            self.added("me@a.example", self.other)
            return real(domains)
        with patch.object(mail, "check_domains", slow):
            found = self.results_of(run)
        self.assertEqual(found["websites"][0]["addresses"][0]["state"], "listed")

    def test_blocked_addresses_are_not_looked_up(self):
        run = self.finish_search("a", "b")["run_id"]
        self.added("me@a.example")
        asked = []
        with patch.object(mail, "check_domains", lambda d: asked.extend(d) or {}):
            self.results_of(run)
        self.assertEqual(asked, ["b.example"])

    def test_without_the_list_there_are_no_results(self):
        run = self.finish_search("a")["run_id"]
        review = self.upload(csv("x", extra="https://y.example,https://awards.example/?who=me%40a.example\n")).json()

        def broken(conn):
            raise psycopg.OperationalError("could not read")
        app = api.create_app(store=self.store, google=None, keys=None, cookie_secret="c" * 40, base_url="https://crawler.example", jobs=self.jobs)
        client = TestClient(app, base_url="https://crawler.example", headers={"X-Requested-With": "author-crawler"},
                            cookies=self.page.cookies, raise_server_exceptions=False)
        with patch.object(blocks, "entries", broken):
            for path in (f"/api/runs/{run}/results", f"/api/reviews/{review['id']}/websites.csv"):
                with self.subTest(path):
                    reply = client.get(path)
                    self.assertGreaterEqual(reply.status_code, 500, reply.text)
                    self.assertNotIn("me@a.example", reply.text)

    def test_every_result_and_file_is_given_the_list(self):
        """Spies on what decides: the list each path gets must be the one blocks.entries read."""
        run = self.finish_search("a")["run_id"]
        review = self.upload(csv("x")).json()
        self.added("someone@site.example")
        given, read = [], []
        real_entries, real_evaluate, real_rows = blocks.entries, eligibility.evaluate, export.website_url_rows

        def entries(conn):
            found = real_entries(conn)
            read.append(found)
            return found

        def evaluate(run_id, *, entries, **rest):
            given.append(entries)
            return real_evaluate(run_id, entries=entries, **rest)

        def rows(plan, entries):
            given.append(entries)
            return real_rows(plan, entries)
        with patch.object(blocks, "entries", entries), patch.object(eligibility, "evaluate", evaluate), \
                patch.object(reviews, "website_url_rows", rows), patch.object(workspace.eligibility, "evaluate", evaluate):
            self.results_of(run)
            self.assertEqual(self.page.get(f"/api/reviews/{review['id']}/websites.csv").status_code, 200)
        self.assertEqual(len(given), 2)
        for entries in given:
            self.assertIn("someone@site.example", entries)
            self.assertTrue(any(entries is r for r in read), "not the list blocks.entries read")

    def test_a_file_of_websites_leaves_blocked_addresses_out(self):
        self.added("me@a.example")
        review = self.upload(csv("x", extra="https://y.example,https://awards.example/winners?who=me%40a.example\n")).json()
        reply = self.page.get(f"/api/reviews/{review['id']}/websites.csv")
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertNotIn("me%40a.example", reply.text)
        self.assertNotIn("me@a.example", reply.text)
        self.assertIn("[removed]", reply.text)

    def test_a_blocked_persons_website_is_still_read(self):
        self.added("@a.example")
        review = self.upload(csv("a")).json()
        self.assertEqual(review["total"], 1)
        started = self.begin(review, refresh="none")
        self.assertEqual(started.status_code, 201, started.text)


class TestNoEmptyListInTheCode(BlocksBase):
    def test_nobody_passes_an_empty_list(self):
        """A literal empty list anywhere the web side evaluates or writes would mean 'nobody is blocked'."""
        import re
        from pathlib import Path
        web = Path(blocks.__file__).parent
        pattern = re.compile(r"entries\s*=\s*(set\(\)|frozenset\(\)|\{\}|None)|website_url_rows\([^)]*,\s*(set\(\)|frozenset\(\))|entries or set\(\)")
        for path in [*web.glob("*.py"), web.parent / "eligibility.py"]:
            with self.subTest(path.name):
                self.assertIsNone(pattern.search(path.read_text()), path.name)
