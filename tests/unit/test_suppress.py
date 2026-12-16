import codecs
import csv
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from author_crawler import db, export, suppress


class TestSuppress(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.csv_path = self.tmp / "export.csv"
        self.list_path = self.tmp / "do_not_email.csv"
        for p in (patch.object(db, "DB_PATH", self.tmp / "t.db"),
                  patch.object(export, "AUTHORS_CONTACTS_CSV", self.csv_path),
                  patch.object(suppress, "DO_NOT_EMAIL", self.list_path)):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def _insert(self, url, batch=1, **columns):
        row = {"url": url, "crawl_status": "crawled", "analyze_status": "done", "batch_id": batch,
               "author_emails": "", "rep_emails": "", "check_emails": "", "page_status": "ok", **columns}
        with db.get_conn() as conn:
            conn.execute(f"INSERT INTO authors ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                         tuple(row.values()))

    def _export(self):
        out = StringIO()
        with redirect_stdout(out):
            code = export.export()
        read = lambda p: list(csv.DictReader(p.open(encoding="utf-8"))) if p.exists() else None
        return code, read(self.csv_path), read(self.csv_path.with_name("hypermail.csv"))

    def test_listed_addresses_and_domains_left_out(self):
        self._insert("https://a.test/", author_emails="Jane@jane.test", check_emails="x@sub.no.test")
        self._insert("https://b.test/", author_emails="bo@bo.test", rep_emails="jane@jane.test")
        self.list_path.write_text("Jane Doe <jane@JANE.test>\n@no.test\n")
        code, rows, mail = self._export()
        self.assertEqual(code, 0)
        self.assertEqual([r["status"] for r in rows], ["do not email", "ok"])
        self.assertEqual([r["author_emails"] for r in rows], ["", "bo@bo.test"])
        self.assertEqual(rows[0]["check_emails"], "")
        self.assertIn("do-not-email list", rows[0]["note"])
        self.assertEqual([m["email"] for m in mail], ["bo@bo.test"])

    def test_a_listed_address_appears_nowhere_in_either_file(self):
        """Every place an address can reach a cell from, plain and as links write it."""
        no = "no@said.test"
        self._insert("https://a.test/?to=no%40said.test", author_emails=f"ok@a.test; {no}",
                     rep_emails="No@SAID.test", check_emails="boss@gone.test",
                     contact_links=f"mailto:{no}; https://a.test/contact?email=no%2540said.test; "
                                   "https://a.test/form",
                     email_pages="https://a.test/u/no&#64;said.test",
                     crawl_error=f"blocked: https://a.test/?e={no}",
                     analyze_error=f"bad reply about <{no}>, retry",
                     source_url=f"https://award.test/w/{no}")
        self._insert("https://b.test/", contact_links="mailto:x@gone.test")
        self.list_path.write_text(f"{no}\n@gone.test\n")
        _, rows, mail = self._export()
        for name in ("export.csv", "hypermail.csv"):
            text = (self.tmp / name).read_text(encoding="utf-8").lower()
            for hidden in ("no@said", "no%40said", "no%2540said", "no&#64;said", "@gone.test"):
                self.assertNotIn(hidden, text, name)
        self.assertEqual([m["email"] for m in mail], ["ok@a.test"])
        self.assertEqual(mail[0]["website"], "https://a.test/[removed]")
        self.assertEqual(rows[0]["contact_links"], "https://a.test/form")
        self.assertIn("2 addresses removed: on your do-not-email list", rows[0]["note"])
        self.assertIn("blocked: https://a.test/[removed]", rows[0]["note"])
        self.assertEqual((rows[1]["status"], rows[1]["contact_links"]), ("do not email", ""))

    def test_rep_from_inner_page_is_flagged_not_removed(self):
        self._insert("https://press.test/books/x", rep_emails="pr@press.test; both@both.test",
                     author_emails="a@a.test")
        self._insert("https://home.test/", rep_emails="both@both.test; agent@home.test")
        _, rows, mail = self._export()
        flags = {m["email"]: m["publisher_possible"] for m in mail}
        self.assertEqual(flags, {"a@a.test": "", "pr@press.test": "yes",
                                 "both@both.test": "", "agent@home.test": ""})
        self.assertIn("publisher", rows[0]["note"])
        self.assertNotIn("publisher", rows[1]["note"])
        self.assertEqual(rows[0]["rep_emails"], "pr@press.test; both@both.test")

    def test_utf16_list_is_read(self):
        self._insert("https://a.test/", author_emails="a@a.test")
        self.list_path.write_text("a@a.test\n", encoding="utf-16")
        self.assertEqual(self._export()[2], [])

    def test_unusable_list_exports_nothing(self):
        self._insert("https://a.test/", author_emails="a@a.test")
        self._export()
        for data in (b"no addresses here", "a@a.test".encode("utf-16-le"), b"\x81\xfe\xff"):
            self.list_path.write_bytes(data)
            code, rows, mail = self._export()
            self.assertEqual((code, rows, mail), (1, None, []), data)

    def test_xlsx_list_is_refused(self):
        self._insert("https://a.test/", author_emails="a@a.test")
        self.list_path.with_suffix(".xlsx").write_bytes(b"x")
        self.assertEqual(self._export()[0], 1)

    def test_exported_before_only_for_later_batches(self):
        self._insert("https://a.test/", author_emails="a@a.test")
        self._export()
        self.assertEqual(self._export()[2][0]["exported_before"], "")  # same batch again
        self._insert("https://b.test/", batch=2, author_emails="A@a.test; new@b.test")
        _, rows, mail = self._export()
        self.assertRegex(mail[0]["exported_before"], r"^\d{4}-\d\d-\d\d$")
        self.assertEqual(mail[1]["exported_before"], "")
        self.assertIn("exported before: A@a.test", rows[0]["note"])


class TestAddToList(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.list_path = self.tmp / "inputs" / "do_not_email.csv"
        self.added = self.list_path.with_suffix(".txt")
        p = patch.object(suppress, "DO_NOT_EMAIL", self.list_path)
        p.start()
        self.addCleanup(p.stop)

    def test_only_new_entries_are_appended_and_the_old_content_stays(self):
        self.assertEqual(suppress.add_do_not_email({"a@a.test"}), {"a@a.test"})  # no folder yet
        self.list_path.write_text("name,email\nCee,C@c.test\n")
        self.added.write_bytes(b"# said no\r\nB@b.test")  # no newline at the end
        csv_before = self.list_path.read_bytes()
        new = suppress.add_do_not_email({"b@b.test", "c@c.test", "@d.test"})
        self.assertEqual(new, {"@d.test"})
        self.assertEqual(self.added.read_bytes(), b"# said no\r\nB@b.test\n@d.test\n")
        self.assertEqual(self.list_path.read_bytes(), csv_before)
        self.assertEqual(suppress.load_do_not_email(), {"b@b.test", "c@c.test", "@d.test"})

    def test_utf16_and_bom_lists_are_rewritten_as_utf8_with_their_entries(self):
        self.list_path.parent.mkdir()
        for data in ("é@a.test\n".encode("utf-16"), codecs.BOM_UTF8 + "é@a.test\n".encode()):
            self.added.write_bytes(data)
            suppress.add_do_not_email({"b@b.test"})
            self.assertEqual(self.added.read_bytes(), "é@a.test\nb@b.test\n".encode())

    def test_a_list_that_cannot_be_read_is_left_as_it_is(self):
        self.list_path.parent.mkdir()
        for path, data in ((self.added, b"\x81\xfe\xff"), (self.added, b"no addresses"),
                           (self.list_path, b"no addresses")):
            self.added.unlink(missing_ok=True)
            path.write_bytes(data)
            with self.assertRaises(ValueError):
                suppress.add_do_not_email({"a@a.test"})
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(self.added.exists(), path == self.added)

    def test_a_failed_write_keeps_the_old_list(self):
        suppress.add_do_not_email({"a@a.test"})
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(ValueError):
            suppress.add_do_not_email({"b@b.test"})
        self.assertEqual(self.added.read_text(), "a@a.test\n")
        self.assertEqual(list(self.added.parent.iterdir()), [self.added])

    def test_typed_entries_are_all_or_nothing(self):
        self.assertEqual(suppress.typed_entries(" A@a.test, @B.test\nc@c.test "),
                         {"a@a.test", "@b.test", "c@c.test"})
        for bad in ("b.test", "a@b", "<a@a.test>", "'@gmail.com", "a@b.test;"):
            with self.assertRaisesRegex(ValueError, "Nothing was added") as caught:
                suppress.typed_entries(f"ok@ok.test {bad}")
            self.assertIn(bad, str(caught.exception))
            self.assertNotIn("ok@ok.test", str(caught.exception))
        with self.assertRaises(ValueError):
            suppress.typed_entries(" , ")

    def test_import_takes_every_entry_from_text_and_from_all_sheets(self):
        source = self.tmp / "old.csv"
        source.write_text("url,author_emails,note\nhttps://a.test/,A@a.test; b@b.test,@c.test\n",
                          encoding="utf-16")
        self.assertEqual(suppress.imported_entries(source), {"a@a.test", "b@b.test", "@c.test"})
        book = Workbook()
        book.active.append(["Ann <a@a.test>", 3, None])
        sheet = book.create_sheet("more")
        sheet.append(["@c.test", "Bee"])
        sheet["B1"].hyperlink = "mailto:b%40b.test?subject=hi"
        book.save(self.tmp / "old.XLSX")
        self.assertEqual(suppress.imported_entries(self.tmp / "old.XLSX"), {"a@a.test", "b@b.test", "@c.test"})

    def test_an_import_with_nothing_usable_is_an_error(self):
        for name, data in (("a.txt", b"no one"), ("a.csv", b""), ("a.xlsx", b"junk"),
                           ("a.pdf", b"a@a.test")):
            (self.tmp / name).write_bytes(data)
            with self.assertRaises(ValueError, msg=name):
                suppress.imported_entries(self.tmp / name)
