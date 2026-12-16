import unittest

from author_crawler.config import BLOCKED_LINK_DOMAINS
from author_crawler.utils import clean_url, is_blocked_url, page_key, site


class TestCleanUrl(unittest.TestCase):
    def test_normalises_what_cannot_change_the_page(self):
        cases = {
            "HTTPS://www.JaneDoe.test./About": "https://www.janedoe.test/About",
            "http://janedoe.test:80/x": "http://janedoe.test/x",
            "https://janedoe.test:443": "https://janedoe.test",
            "https://janedoe.test:8443/": "https://janedoe.test:8443/",
            "https://janedoe.test/#about": "https://janedoe.test/",
            "https://janedoe.test/#/": "https://janedoe.test/",
            "https://janedoe.test/?utm_source=a&id=7&fbclid=x": "https://janedoe.test/?id=7",
            "https://janedoe.test/?UTM_Medium=a": "https://janedoe.test/",
            "https://janedoe.test/?q=a%20b&ref=x": "https://janedoe.test/?q=a%20b&ref=x",
            # Single-page apps put the page in the fragment.
            "https://awards.test/#!/A-Book/p/1": "https://awards.test/#!/A-Book/p/1",
            "https://awards.test/#/book/1": "https://awards.test/#/book/1",
        }
        for raw, cleaned in cases.items():
            with self.subTest(raw):
                self.assertEqual(clean_url(raw), cleaned)
                self.assertEqual(clean_url(cleaned), cleaned)

    def test_page_key_joins_spellings_of_one_page(self):
        same = ("https://janedoe.test", "http://www.janedoe.test/", "https://JaneDoe.test./#top")
        self.assertEqual({page_key(u) for u in same}, {"janedoe.test"})

    def test_page_key_keeps_different_pages_apart(self):
        urls = ["https://a.test/x", "https://a.test/y", "https://a.test/x?id=1", "https://b.a.test/x",
                "https://a.test/#!/x", "https://a.test/#!/y", "https://a.test/"]
        self.assertEqual(len({page_key(u) for u in urls}), len(urls))

    def test_site(self):
        self.assertEqual(site("https://www.JaneDoe.test.:80/x"), "janedoe.test")


class TestIsBlocked(unittest.TestCase):
    def test_bookstores_but_not_lookalikes(self):
        self.assertTrue(is_blocked_url("https://www.bookshop.org/p/1"))
        self.assertTrue(is_blocked_url("https://books.google.com/books?id=1"))
        self.assertFalse(is_blocked_url("https://docs.google.com/forms/d/1"))
        self.assertFalse(is_blocked_url("https://notarget.com/"))

    def test_newsletter_hosts_are_fine_as_an_authors_site(self):
        self.assertFalse(is_blocked_url("https://jane.substack.com/"))
        self.assertTrue(is_blocked_url("https://jane.substack.com/", BLOCKED_LINK_DOMAINS))


if __name__ == "__main__":
    unittest.main()
