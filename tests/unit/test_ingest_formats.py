import csv
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from author_crawler import db, ingest


class TestInputFormats(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        patcher = patch.object(db, "DB_PATH", self.tmp / "test.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _csv(self, rows, name="in.csv"):
        path = self.tmp / name
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
        return path

    def _ingest(self, path):
        out = StringIO()
        with redirect_stdout(out):
            code = ingest.ingest(path)
        db.init_db()
        with db.get_conn() as conn:
            rows = conn.execute("SELECT url, source_url, source_award FROM authors ORDER BY rowid").fetchall()
        return code, out.getvalue(), [tuple(r) for r in rows]

    def test_xlsx_with_hyperlink_and_numbers(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["Name", "Year", "Website"])
        sheet.append(["Jane Doe", 2024, "https://janedoe.example"])
        sheet.append(["John Roe", 2025, "my site"])
        sheet["C3"].hyperlink = "https://johnroe.example/#!/contact"
        path = self.tmp / "in.xlsx"
        book.save(path)
        code, out, rows = self._ingest(path)
        self.assertEqual(code, 0)
        self.assertEqual([r[0] for r in rows],
                         ["https://janedoe.example", "https://johnroe.example/#!/contact"])
        self.assertNotIn("not ingested", out)

    def test_named_column_wins_over_other_links(self):
        code, _, rows = self._ingest(self._csv([
            ["Name", "Award page", "Website"],
            ["Jane", "https://award.example/w", "https://jane.example"],
        ]))
        self.assertEqual(code, 0)
        self.assertEqual(rows, [("https://jane.example", None, "in")])

    def test_source_url_column_is_kept(self):
        _, _, rows = self._ingest(self._csv([
            ["Name", "Website", "source_url"],
            ["Jane", "https://jane.example", "https://award.example/w"],
        ]))
        self.assertEqual(rows, [("https://jane.example", "https://award.example/w", "award.example")])

    def test_only_column_with_links_is_used(self):
        code, _, rows = self._ingest(self._csv([["Name", "Homepage?"], ["Jane", "https://jane.example"]]))
        self.assertEqual((code, len(rows)), (0, 1))

    def test_first_column_unchanged(self):
        _, _, rows = self._ingest(self._csv([
            ["author_website_url", "ibpa_category_url"],
            ["https://jane.example", "https://award.example/w"],
        ]))
        self.assertEqual(rows, [("https://jane.example", "https://award.example/w", "award.example")])

    def test_two_possible_columns_ingests_nothing(self):
        code, out, rows = self._ingest(self._csv([
            ["Name", "A", "B"], ["Jane", "https://a.example", "https://b.example"],
        ]))
        self.assertEqual((code, rows), (1, []))
        self.assertIn('"url"', out)

    def test_bare_domains_beside_links_ingests_nothing(self):
        code, _, rows = self._ingest(self._csv([
            ["Name", "Site", "Award page"], ["Jane", "janedoe.example", "https://award.example/w"],
        ]))
        self.assertEqual((code, rows), (1, []))

    def test_export_with_reordered_columns_rejected(self):
        code, _, rows = self._ingest(self._csv([
            ["status", "url", "contact_links"], ["ok", "https://a.example", ""],
        ]))
        self.assertEqual((code, rows), (1, []))

    def test_unreadable_files_ingest_nothing(self):
        for name, data in (("a.xlsx", b"not a zip"), ("a.xls", b"old"), ("a.csv", b"\xff\xfe\x00bad")):
            path = self.tmp / name
            path.write_bytes(data)
            code, out, rows = self._ingest(path)
            self.assertEqual((code, rows), (1, []), name)
            self.assertIn("Nothing was ingested", out)


if __name__ == "__main__":
    unittest.main()
