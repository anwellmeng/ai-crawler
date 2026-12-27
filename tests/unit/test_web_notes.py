"""The page's plain words for a website's note (web/notes.py). Pure: no database."""

import unittest

from author_crawler import export, mail
from author_crawler.web.notes import plain


class TestPlainWords(unittest.TestCase):
    def test_each_known_part(self):
        cases = {
            "from https://a.example/contact": "",
            "a.example: does not accept mail": "Mail to a.example can't be delivered (does not accept mail).",
            "a.example: domain does not exist": "Mail to a.example can't be delivered (domain does not exist).",
            "a.example: no mail server": "Mail to a.example can't be delivered (no mail server).",
            f"a.example: {mail._UNCHECKED}": "Mail to a.example couldn't be checked yet.",
            export.removed_note(1): "1 address left out: on the do-not-email list.",
            export.removed_note(3): "3 addresses left out: on the do-not-email list.",
            "email already listed for https://b.example": "An address here is kept for https://b.example, where it was found first.",
            "rep_emails from an inner page: may be the publisher's":
                "The agent or publicist address came from an inner page and may be the publisher's.",
            "blocked: https://a.example/contact": "https://a.example/contact refused our server.",
            "out of time: https://a.example/about": "Ran out of time before https://a.example/about.",
            "blank: https://a.example/{0}": "The page at https://a.example/{0} was empty.",
            "parked: https://a.example": "The page at https://a.example is a parked domain, not an author's website.",
            "error_page: https://a.example": "The page at https://a.example showed an error.",
            "unreachable: net::ERR_NAME_NOT_RESOLVED: https://a.example": "https://a.example couldn't be reached (net::ERR_NAME_NOT_RESOLVED).",
            "unreachable: Navigation: gave up: http://a.example/x": "http://a.example/x couldn't be reached (Navigation: gave up).",
            "unreachable: https://a.example": "https://a.example couldn't be reached.",
            "unreachable: nothing to visit": "unreachable: nothing to visit",      # not a shape crawl writes: left alone
            "exported before: me@a.example": "Exported before: me@a.example.",     # addresses follow, not a date
            "not crawled yet": "Not visited yet.",
            "not analyzed yet": "Not read by Claude yet.",
            "page_status: parked": "The page looked like: parked.",
            "check_emails: not for bulk sending": "Addresses to check by hand aren't for bulk sending.",
        }
        for note, words in cases.items():
            with self.subTest(note=note):
                self.assertEqual(plain(note), words)

    def test_a_whole_note(self):
        note = "; ".join(["from https://a.example/", "a.example: no mail server", "blocked: https://a.example/contact",
                          "Refresh on 2026-12-20 failed (blocked: https://a.example; out of time); showing the result from 2026-11-01",
                          "unreachable: https://a.example/x;y"])
        self.assertEqual(plain(note), "Mail to a.example can't be delivered (no mail server). https://a.example/contact refused our server. "
                                      "Refresh on 2026-12-20 failed (blocked: https://a.example; out of time); showing the result from 2026-11-01 "
                                      "https://a.example/x;y couldn't be reached.")
        self.assertEqual(plain(""), "")
        self.assertEqual(plain(None), "")
        for raw in ("check_emails", "rep_emails", "page_status:", "removed: on your"):
            self.assertNotIn(raw, plain("; ".join(["check_emails: not for bulk sending", export.removed_note(2),
                                                     "rep_emails from an inner page: may be the publisher's", "page_status: blank"])))
