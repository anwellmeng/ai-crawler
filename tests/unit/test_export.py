import csv
import hashlib
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from author_crawler import db
from author_crawler import export
from author_crawler import suppress


COLUMNS = ["url", "status", "author_emails", "rep_emails", "check_emails", "contact_links", "note",
           "source_award", "source_url"]


class TestExport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.csv_path = tmp / "export.csv"
        for p in (patch.object(db, "DB_PATH", tmp / "test.db"),
                  patch.object(export, "AUTHORS_CONTACTS_CSV", self.csv_path)):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def _insert(self, url="https://a.test/", **columns):
        row = {"url": url, "crawl_status": "crawled", "analyze_status": "done", "batch_id": 1,
               "author_emails": "", "rep_emails": "", "check_emails": "", "contact_links": "",
               "page_status": "ok", **columns}
        with db.get_conn() as conn:
            conn.execute(
                f"INSERT INTO authors ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )

    def _export(self, **kwargs):
        with redirect_stdout(StringIO()):
            self.assertEqual(export.export(**kwargs), 0)
        with self.csv_path.open() as f:
            return list(csv.DictReader(f))

    def _one(self, **columns):
        with db.get_conn() as conn:
            conn.execute("DELETE FROM authors")
        self._insert(**columns)
        (row,) = self._export()
        return row

    def test_columns(self):
        self.assertEqual(list(self._one()), COLUMNS)

    def test_emails_stay_in_their_own_columns(self):
        row = self._one(author_emails="a@b.test; c@d.test", rep_emails="sam@agency.test",
                        check_emails="x@y.test", contact_links="https://a.test/contact")
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["author_emails"], "a@b.test; c@d.test")
        self.assertEqual(row["rep_emails"], "sam@agency.test")
        self.assertEqual(row["check_emails"], "x@y.test")
        self.assertIn("not for bulk", row["note"])

    def test_status(self):
        link = "https://a.test/contact"
        cases = [
            ("ok", dict(author_emails="a@b.test")),
            ("ok", dict(rep_emails="a@b.test")),
            ("ok", dict(author_emails="a@b.test", crawl_error="blocked: https://a.test/contact")),
            ("check by hand", dict(check_emails="a@b.test", contact_links=link)),
            ("check by hand", dict(crawl_status="failed", crawl_error="blocked: x", analyze_status="pending")),
            ("check by hand", dict(crawl_status="pending", analyze_status="pending")),
            ("check by hand", dict(analyze_status="failed", analyze_error="refused: cyber")),
            ("check by hand", dict(analyze_status="skipped", analyze_error="too short")),
            ("check by hand", dict(author_emails=None)),
            ("form only", dict(contact_links=link)),
            ("check by hand", dict(page_status="blocked")),
            ("check by hand", dict(crawl_error="blocked: https://a.test/contact")),
            ("check by hand", dict(contact_links="https://facebook.com/a", page_status="parked")),
            ("nothing found", dict()),
            ("nothing found", dict(page_status=None)),
        ]
        for expected, columns in cases:
            with self.subTest(columns):
                row = self._one(**columns)
                self.assertEqual(row["status"], expected)
                if expected == "check by hand":
                    self.assertTrue(row["note"])  # always says why

    def test_notes_carry_the_reason(self):
        self.assertIn("blocked: x", self._one(crawl_status="failed", crawl_error="blocked: x")["note"])
        self.assertIn("refused", self._one(analyze_status="failed", analyze_error="refused: cyber")["note"])
        self.assertIn("parked", self._one(page_status="parked")["note"])
        self.assertEqual(self._one(author_emails="a@b.test")["note"], "")

    def test_note_says_where_the_email_was(self):
        row = self._one(author_emails="a@b.test", email_pages="https://a.test/; https://a.test/contact")
        self.assertEqual(row["note"], "from https://a.test/; from https://a.test/contact")

    def _with_dead(self, problems, **columns):
        """(row, what was printed, domains asked about) when DNS reports `problems`."""
        self._insert(**columns)
        out = StringIO()
        with patch.object(export, "check_domains", return_value=problems) as check, redirect_stdout(out):
            self.assertEqual(export.export(), 0)
        with self.csv_path.open() as f:
            (row,) = csv.DictReader(f)
        return row, out.getvalue(), check.call_args.args[0]

    def test_address_on_a_dead_domain_is_not_sendable(self):
        row, printed, asked = self._with_dead(
            {"gone.test": "domain does not exist"}, author_emails="jane@gone.test",
            contact_links="https://a.test/contact")
        self.assertEqual(asked, {"gone.test"})
        self.assertEqual((row["author_emails"], row["check_emails"]), ("", "jane@gone.test"))
        self.assertEqual(row["status"], "check by hand")
        self.assertIn("gone.test: domain does not exist", row["note"])
        self.assertIn("not for bulk", row["note"])
        self.assertIn("1 address(es) moved", printed)
        with db.get_conn() as conn:  # recomputed at every export, never stored
            self.assertEqual(conn.execute("SELECT author_emails FROM authors").fetchone()[0], "jane@gone.test")

    def test_the_other_addresses_stay_sendable(self):
        row, _, asked = self._with_dead(
            {"gone.test": "no mail server"}, author_emails="jane@ok.test; jane@gone.test",
            rep_emails="sam@gone.test", check_emails="x@y.test; jane@gone.test")
        self.assertEqual(asked, {"ok.test", "gone.test"})  # check_emails need no lookup
        self.assertEqual((row["status"], row["author_emails"], row["rep_emails"]), ("ok", "jane@ok.test", ""))
        self.assertEqual(row["check_emails"], "x@y.test; jane@gone.test; sam@gone.test")

    def test_unanswered_lookup_says_to_export_again(self):
        row, printed, _ = self._with_dead({"slow.test": "could not be checked"}, author_emails="jane@slow.test")
        self.assertEqual((row["author_emails"], row["check_emails"]), ("", "jane@slow.test"))
        self.assertIn("Run export again", printed)

    def test_never_analyzed_still_shows_as_such(self):
        self.assertIn("before the Haiku switch", self._one(author_emails=None)["note"])

    def test_source_is_exported(self):
        row = self._one(source_award="award.test", source_url="https://award.test/w")
        self.assertEqual((row["source_award"], row["source_url"]), ("award.test", "https://award.test/w"))

    def test_every_site_gets_a_row(self):
        for n, status in enumerate(("done", "failed", "pending", "skipped")):
            self._insert(f"https://{n}.test/", analyze_status=status)
        self._insert("https://dead.test/", crawl_status="failed", analyze_status="pending")
        self.assertEqual(len(self._export()), 5)

    def test_no_rows_writes_no_file(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(export.export(), 0)
        self.assertFalse(self.csv_path.exists())

    def test_rewrites_instead_of_appending(self):
        self._insert()
        self._export()
        self.assertEqual(len(self._export()), 1)

    def test_latest_batch_by_default_all_on_request(self):
        self._insert("https://old.test/", batch_id=1)
        self._insert("https://new.test/", batch_id=2)
        self.assertEqual([r["url"] for r in self._export()], ["https://new.test/"])
        self.assertEqual(len(self._export(all_batches=True)), 2)

    def test_blocked_contact_links_are_stripped(self):
        row = self._one(contact_links="https://a.test/contact; https://www.amazon.com/dp/1; "
                                      "https://a.co/x;https://a.test/form")
        self.assertEqual(row["contact_links"], "https://a.test/contact; https://a.test/form")


    def test_links_that_cannot_reach_the_author_are_stripped(self):
        keep = ["https://a.test/#contact", "https://a.test/?page=contact", "https://docs.google.com/forms/d/1",
                "https://calendly.com/jane"]
        keep += ["https://help.b.test/", "http://acontact.blogspot.test/"]  # bare, but not this site's homepage
        drop = ["https://a.test", "https://www.a.test/", "https://jane.ck.page/abc", "http://eepurl.com/x",
                "https://bookshop.org/p/1", "http://[x"]
        self.assertEqual(self._one(contact_links="; ".join(drop + keep))["contact_links"], "; ".join(keep))


    def test_an_authors_own_site_may_be_on_a_newsletter_host(self):
        own = "https://jane.substack.com/p/contact-me"
        row = self._one(url="https://jane.substack.com/", contact_links=f"{own}; https://sam.substack.com/p/hi")
        self.assertEqual((row["contact_links"], row["status"]), (own, "form only"))

    def test_malformed_site_url_does_not_stop_the_export(self):
        self.assertEqual(self._one(url="http://[x", contact_links="https://b.test/contact")["url"], "http://[x")


    # ── one address, one send ─────────────────────────────────────────────────

    def _rows(self, *specs):
        with db.get_conn() as conn:
            conn.execute("DELETE FROM authors")
        for url, columns in specs:
            self._insert(url, **columns)
        return {r["url"]: r for r in self._export()}

    def test_an_address_is_sendable_only_on_the_first_row_that_lists_it(self):
        rows = self._rows(
            ("https://a.test/", dict(author_emails="Jane@Pub.test")),
            ("https://b.test/", dict(rep_emails="jane@pub.test; sam@b.test")),
            ("https://c.test/", dict(author_emails="JANE@PUB.TEST")),
        )
        self.assertEqual((rows["https://a.test/"]["status"], rows["https://a.test/"]["author_emails"]),
                         ("ok", "Jane@Pub.test"))
        b = rows["https://b.test/"]
        self.assertEqual((b["status"], b["rep_emails"]), ("ok", "sam@b.test"))
        self.assertIn("email already listed for https://a.test/", b["note"])
        c = rows["https://c.test/"]
        self.assertEqual((c["status"], c["author_emails"]), ("repeat", ""))
        self.assertIn("email already listed for https://a.test/", c["note"])

    def test_a_repeat_with_something_else_keeps_that_status(self):
        rows = self._rows(
            ("https://a.test/", dict(author_emails="x@pub.test")),
            ("https://b.test/", dict(author_emails="x@pub.test", contact_links="https://b.test/contact")),
            ("https://c.test/", dict(author_emails="x@pub.test", check_emails="maybe@c.test")),
        )
        self.assertEqual(rows["https://b.test/"]["status"], "form only")
        self.assertEqual(rows["https://c.test/"]["status"], "check by hand")

    def test_the_summary_line_only_appears_when_something_was_dropped(self):
        for emails, expected in ((("x@pub.test", "y@pub.test"), False), (("x@pub.test", "x@pub.test"), True)):
            with db.get_conn() as conn:
                conn.execute("DELETE FROM authors")
            self._insert("https://a.test/", author_emails=emails[0])
            self._insert("https://b.test/", author_emails=emails[1])
            out = StringIO()
            with redirect_stdout(out):
                export.export()
            self.assertEqual("already listed on an earlier row" in out.getvalue(), expected)

    def test_a_dead_domain_is_reported_on_every_row_and_claims_nothing(self):
        problems = {"gone.test": "domain does not exist"}
        with patch.object(export, "check_domains", return_value=problems):
            rows = self._rows(
                ("https://a.test/", dict(author_emails="x@gone.test")),
                ("https://b.test/", dict(author_emails="x@gone.test")),
            )
        for row in rows.values():
            self.assertEqual((row["status"], row["author_emails"], row["check_emails"]),
                             ("check by hand", "", "x@gone.test"))
            self.assertIn("gone.test: domain does not exist", row["note"])
            self.assertNotIn("already listed", row["note"])

    def test_the_database_is_not_changed_by_dropping(self):
        self._rows(("https://a.test/", dict(author_emails="x@pub.test")),
                   ("https://b.test/", dict(author_emails="x@pub.test")))
        with db.get_conn() as conn:
            stored = conn.execute("SELECT author_emails FROM authors ORDER BY rowid").fetchall()
        self.assertEqual([r[0] for r in stored], ["x@pub.test", "x@pub.test"])

    # ── scope, destination, atomic write ──────────────────────────────────────

    def test_batch_id_and_out_path(self):
        self._insert("https://a.test/", batch_id=1)
        self._insert("https://b.test/", batch_id=2)
        target = Path(self._tmp.name) / "runs" / "one.csv"
        with redirect_stdout(StringIO()):
            export.export(batch_id=1, out_path=target)
        with target.open() as f:
            self.assertEqual([r["url"] for r in csv.DictReader(f)], ["https://a.test/"])
        self.assertFalse(self.csv_path.exists())
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["one-hypermail.csv", "one.csv"])

    def test_an_interrupted_export_leaves_the_old_file_whole(self):
        self._insert("https://a.test/")
        self.csv_path.write_text("old,file\n")
        with patch.object(export, "_status", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError), redirect_stdout(StringIO()):
                export.export()
        self.assertEqual(self.csv_path.read_text(), "old,file\n")
        self.assertEqual([p.name for p in self.csv_path.parent.iterdir() if p.suffix == ".tmp"], [])


class TestMailList(unittest.TestCase):
    setUp = TestExport.setUp
    _insert = TestExport._insert
    _export = TestExport._export

    def _mail(self):
        with self.csv_path.with_name("hypermail.csv").open(newline="", encoding="utf-8") as f:
            return list(csv.reader(f))

    def test_one_row_per_sendable_address_author_wins(self):
        self._insert("https://a.test/", rep_emails="Jane@jane.test; agent@rep.test",
                     check_emails="doubt@x.test", source_award="award.test")
        self._insert("https://b.test/", author_emails="jane@jane.test", source_url="https://award.test/w")
        self._export()
        self.assertEqual(self._mail(), [
            ["email", "type", "publisher_possible", "website", "award", "award_page", "exported_before"],
            ["jane@jane.test", "author", "", "https://b.test/", "", "https://award.test/w", ""],
            ["agent@rep.test", "rep", "", "https://a.test/", "award.test", "", ""],
        ])

    def test_dead_domain_is_left_out(self):
        self._insert(author_emails="a@dead.test")
        with patch.object(export, "check_domains", return_value={"dead.test": "no such domain"}), \
             redirect_stdout(StringIO()):
            export.export()
        self.assertEqual(len(self._mail()), 1)

    def test_old_list_never_survives(self):
        self.csv_path.with_name("hypermail.csv").write_text("email\nold@x.test\n")
        with redirect_stdout(StringIO()):
            export.export()  # empty database
        self.assertEqual(len(self._mail()), 1)


class TestMailListWithRepeats(unittest.TestCase):
    """The mailing list, the do-not-email list and one-address-one-send together."""

    setUp = TestExport.setUp
    _insert = TestExport._insert
    _export = TestExport._export
    _mail = TestMailList._mail

    def _list(self, text):
        path = Path(self._tmp.name) / "do_not_email.csv"
        path.write_text(text)
        p = patch.object(suppress, "DO_NOT_EMAIL", path)
        p.start()
        self.addCleanup(p.stop)

    def test_a_listed_address_is_removed_before_repeats_are_counted(self):
        self._list("no@pub.test\n")
        self._insert("https://a.test/", author_emails="no@pub.test; yes@pub.test")
        self._insert("https://b.test/", author_emails="no@pub.test")
        self._insert("https://c.test/", author_emails="no@pub.test; yes@pub.test")
        a, b, c = self._export()
        self.assertEqual((a["status"], a["author_emails"]), ("ok", "yes@pub.test"))
        for row in (b, c):
            self.assertIn("1 address removed: on your do-not-email list", row["note"])
        self.assertEqual(b["status"], "do not email")
        self.assertNotIn("already listed", b["note"])
        # Something was listed and something repeated: the list is the reason given.
        self.assertEqual(c["status"], "do not email")
        self.assertIn("email already listed for https://a.test/", c["note"])
        self.assertEqual([line[0] for line in self._mail()[1:]], ["yes@pub.test"])

    def test_a_dropped_homepage_repeat_still_clears_the_publisher_flag(self):
        self._insert("https://pub.test/books/1", rep_emails="pr@pub.test")
        self._insert("https://jane.test/", rep_emails="pr@pub.test")
        first, second = self._export()
        self.assertEqual((second["status"], second["rep_emails"]), ("repeat", ""))
        self.assertEqual(self._mail()[1][:4], ["pr@pub.test", "rep", "", "https://pub.test/books/1"])

    def test_a_later_author_row_still_wins_in_the_mailing_list(self):
        self._insert("https://a.test/", rep_emails="jane@jane.test")
        self._insert("https://b.test/", author_emails="jane@jane.test")
        self._export()
        self.assertEqual(self._mail()[1][:4], ["jane@jane.test", "author", "", "https://b.test/"])

    def test_exported_before_is_noted_on_the_deduplicated_row_only(self):
        self._insert("https://old.test/", author_emails="x@pub.test", batch_id=1)
        self._export()
        self._insert("https://a.test/", author_emails="x@pub.test", batch_id=2)
        self._insert("https://b.test/", author_emails="x@pub.test", batch_id=2)
        a, b = self._export()
        self.assertIn("exported before: x@pub.test", a["note"])
        self.assertNotIn("exported before", b["note"])
        self.assertTrue(self._mail()[1][-1])

    def test_a_custom_out_path_gets_its_own_mailing_list(self):
        self._insert(author_emails="a@pub.test")
        default = self.csv_path.with_name("hypermail.csv")
        default.write_text("untouched")
        target = Path(self._tmp.name) / "runs" / "run-1.csv"
        with redirect_stdout(StringIO()):
            self.assertEqual(export.export(batch_id=1, out_path=target), 0)
        with target.with_name("run-1-hypermail.csv").open(newline="") as f:
            self.assertEqual([line[0] for line in csv.reader(f)], ["email", "a@pub.test"])
        self.assertEqual(default.read_text(), "untouched")

    def test_a_bad_list_removes_only_the_target_csv(self):
        self._insert(author_emails="a@pub.test")
        self._export()
        target = Path(self._tmp.name) / "run-1.csv"
        target.write_text("old")
        self._list("no address here\n")
        with redirect_stdout(StringIO()):
            self.assertEqual(export.export(batch_id=1, out_path=target), 1)
        self.assertFalse(target.exists())
        self.assertTrue(self.csv_path.exists())
        with target.with_name("run-1-hypermail.csv").open(newline="") as f:
            self.assertEqual(len(list(csv.reader(f))), 1)

    def test_nothing_is_recorded_as_exported_if_a_file_could_not_be_written(self):
        self._insert(author_emails="a@pub.test")
        real = export._replace_file

        def fail_on_full_list(path, header, lines):
            if path.name == "hypermail.csv" and lines:
                raise OSError("disk full")
            real(path, header, lines)

        with patch.object(export, "_replace_file", fail_on_full_list), \
             self.assertRaises(OSError), redirect_stdout(StringIO()):
            export.export()
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM exported").fetchone()[0], 0)
        self.assertEqual(len(self._mail()), 1)


class TestDumpMarkdown(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        self.outputs_dir = self.tmp / "outputs"
        with patch.object(db, "DB_PATH", self.db_path):
            db.init_db()

    def tearDown(self):
        self._tmp.cleanup()

    def _insert_row(self, url, markdown=None):
        with patch.object(db, "DB_PATH", self.db_path):
            with db.get_conn() as conn:
                conn.execute(
                    "INSERT INTO authors (url, markdown) VALUES (?, ?)",
                    (url, markdown),
                )

    def _run_dump(self, url=None):
        with patch.object(db, "DB_PATH", self.db_path), \
             patch.object(export, "OUTPUTS_DIR", self.outputs_dir):
            return export.dump_markdown(url)

    def test_dump_all_creates_file_per_author(self):
        self._insert_row("https://a.com/", markdown="# A")
        self._insert_row("https://b.com/", markdown="# B")
        self._run_dump()
        files = list((self.outputs_dir / "md_dumps").iterdir())
        self.assertEqual(len(files), 2)

    def test_dump_single_url_creates_one_file(self):
        self._insert_row("https://a.com/", markdown="# A")
        self._insert_row("https://b.com/", markdown="# B")
        self._run_dump("https://a.com/")
        files = list((self.outputs_dir / "md_dumps").iterdir())
        self.assertEqual(len(files), 1)

    def test_file_content_matches_markdown(self):
        self._insert_row("https://a.com/", markdown="# Hello World")
        self._run_dump("https://a.com/")
        files = list((self.outputs_dir / "md_dumps").iterdir())
        self.assertEqual(files[0].read_text(encoding="utf-8"), "# Hello World")

    def test_filename_is_deterministic(self):
        url = "https://a.com/"
        self._insert_row(url, markdown="content")
        self._run_dump(url)
        slug = hashlib.md5(url.encode()).hexdigest()[:12]
        expected = self.outputs_dir / "md_dumps" / f"{slug}.md"
        self.assertTrue(expected.exists())

    def test_no_matching_url_returns_one(self):
        result = self._run_dump("https://notexist.com/")
        self.assertEqual(result, 1)

    def test_null_markdown_rows_are_skipped(self):
        self._insert_row("https://a.com/", markdown=None)
        result = self._run_dump()
        self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()
