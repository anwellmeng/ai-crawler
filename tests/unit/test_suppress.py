import csv
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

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
